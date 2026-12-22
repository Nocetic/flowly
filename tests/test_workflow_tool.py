"""The agent's ``workflow`` tool: it reads flows in any turn and makes, changes, runs
or deletes them only in a turn the owner wrote.

The main agent calls the host's ``WorkflowService`` in this process; a named
agent reaches it through the profile host's own connection to its gateway
(``workflow_request`` / ``workflow_result``), which no app, relay or other
client can use. Either way the service hears ``by="agent"``, and the call runs
under no turn, step or account of the agent's own.
"""

from __future__ import annotations

import asyncio
import contextvars
import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest

import flowly.profile as profiles
from flowly.agent.delegation import DelegationTurn, current_turn, delegation_turn_scope
from flowly.agent.tools.registry import ToolRegistry
from flowly.agent.tools.workflow import (
    AGENT_METHODS,
    NAME,
    OUTSIDE_TEXT,
    WorkflowTool,
    default_agent_tool,
    named_agent_tool,
    turn_source_scope,
    workflows_switch_on,
)
from flowly.bus.events import InboundMessage
from flowly.channels.web import WebChannel
from flowly.config.schema import WebChannelConfig
from flowly.cron.context import cron_context
from flowly.gateway.server import GatewayServer
from flowly.live_voice.authority import (
    RequestOwner,
    current_request_owner,
    request_owner_scope,
    sign_profile_hop,
)
from flowly.profile_host import ProfileHost
from flowly.workflows.models import parse_graph
from flowly.workflows.service import WorkflowError
from flowly.workflows.step_binding import WORKFLOW_STEP, StepFacts

MAIL_STEPS = [
    {"ref": "monday", "kind": "when", "config": {"schedule": {"kind": "cron", "expr": "0 9 * * 1"}}},
    {"ref": "read", "kind": "agent", "config": {"profile": "default", "task": "Read this week's mail.",
                                                "answer": [{"name": "urgent", "type": "yes_no"}]}},
    {"ref": "urgent", "kind": "check", "config": {"ref": "read", "field": "urgent", "is": True}},
    {"ref": "tell", "kind": "send", "after": ["urgent"], "port": "yes",
     "config": {"target": {"kind": "devices"}, "text": "{{read}}"}},
]

VIEW = {"id": "wf1", "name": "Monday mail", "state": "draft", "revision": 1, "nodes": [], "edges": [],
        "triggers": [], "problems": [{"level": "warning", "nodeId": "n4", "code": "UNREACHABLE", "message": "m"}],
        "lastRun": None}
RUN = {"id": "r1", "workflowId": "wf1", "revision": 1, "mode": "trial", "status": "running", "trigger": {},
       "startedAt": 1.0, "endedAt": None, "error": "", "steps": [], "waits": []}


def answers(method: str, params: dict[str, Any]) -> dict[str, Any]:
    """What a host answers each call the tool makes."""
    if method == "profiles.workflows.list":
        return {"workflows": [VIEW]}
    if method in ("profiles.workflows.get", "profiles.workflows.create"):
        return {"workflow": VIEW}
    if method == "profiles.workflows.edit":
        return {"workflow": {**VIEW, "revision": 2}}
    if method == "profiles.workflows.run":
        return {"run": RUN}
    if method == "profiles.workflows.runs.list":
        return {"runs": [RUN]}
    if method == "profiles.workflows.runs.get":
        return {"run": RUN}
    if method == "profiles.workflows.runs.step":
        return {"step": {"nodeId": "n2", "output": {"text": "all of it"}}}
    if method == "profiles.workflows.delete":
        return {"deleted": True}
    raise AssertionError(method)


def a_tool(*, enabled: bool = True) -> tuple[WorkflowTool, AsyncMock]:
    call = AsyncMock(side_effect=answers)
    return WorkflowTool(call, is_enabled=lambda: enabled), call


def owner_turn(text: str = "Make this a workflow: every Monday read my mail and tell me if it's urgent",
               *, earlier: tuple[str, ...] = ()) -> DelegationTurn:
    conversation = tuple(("user", line) for line in earlier)
    return DelegationTurn(owner_text=text, conversation=conversation, owner_authored=True)


async def run_as(source: str, turn: DelegationTurn | None, tool: WorkflowTool, **arguments: Any) -> dict[str, Any]:
    """Execute in a turn of ``source`` (what the agent loop binds beside its turn)."""
    if turn is None:
        with turn_source_scope(source):
            return json.loads(await tool.execute(**arguments))
    with delegation_turn_scope(turn), turn_source_scope(source):
        return json.loads(await tool.execute(**arguments))


async def as_owner(tool: WorkflowTool, **arguments: Any) -> dict[str, Any]:
    return await run_as("owner", owner_turn(), tool, **arguments)


# ── what it is ──────────────────────────────────────────────────────


def test_the_tool_is_offered_only_while_the_feature_is_on() -> None:
    tool, _call = a_tool(enabled=False)
    assert tool.name == NAME == "workflow"
    assert tool.is_available() is False
    assert a_tool(enabled=True)[0].is_available() is True
    registry = ToolRegistry()
    registry.register(tool)
    assert "workflow" not in registry.get_available_names()


def test_a_switch_that_cannot_be_read_is_off() -> None:
    def broken() -> bool:
        raise OSError("disk")

    assert WorkflowTool(AsyncMock(), is_enabled=broken).is_available() is False


def test_the_switch_is_read_from_the_hosts_config(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    assert workflows_switch_on(config) is False
    config.write_text(json.dumps({"workflows": {"enabled": True}}), encoding="utf-8")
    assert workflows_switch_on(config) is True
    config.write_text(json.dumps({"workflows": {"enabled": "yes"}}), encoding="utf-8")
    assert workflows_switch_on(config) is False
    config.write_text("{not json", encoding="utf-8")
    assert workflows_switch_on(config) is False


def test_it_is_a_scheduling_tool_so_scheduled_and_agenda_turns_never_see_it() -> None:
    from flowly.agent.tools.routing import resolve_toolset_filters

    tool, _call = a_tool()
    assert tool.toolset == "scheduling"
    registry = ToolRegistry()
    registry.register(tool)
    assert "workflow" in registry.get_available_names()
    for platform in ("cron", "agenda"):
        enabled, disabled = resolve_toolset_filters(platform)
        assert "workflow" not in registry.get_available_names(
            platform=platform, enabled_toolsets=enabled, disabled_toolsets=disabled)
    enabled, disabled = resolve_toolset_filters("desktop")
    assert "workflow" in registry.get_available_names(
        platform="desktop", enabled_toolsets=enabled, disabled_toolsets=disabled)


@pytest.mark.parametrize(("action", "effect"), [
    ("list", "read"), ("read", "read"), ("runs", "read"), ("suggest", "read"),
    ("create", "local"), ("edit", "local"), ("delete", "local"),
    ("run", "outward"), ("explode", "outward"), (None, "outward"),
])
def test_each_action_has_its_effect(action: str | None, effect: str) -> None:
    tool, _call = a_tool()
    arguments = {} if action is None else {"action": action}
    assert tool.effect_of(arguments) == effect


def test_the_description_says_what_a_workflow_costs_and_when_to_offer_one() -> None:
    tool, _call = a_tool()
    text = tool.description
    assert "each agent step" in text.lower()
    assert "every week" in text and "from now on" in text
    assert "saves nothing" in text
    assert "draft" in text
    assert "what you actually did" in text
    words = text.lower().replace("-", " ").split()
    for forbidden in ("bot", "ai", "assistant", "hermes"):
        assert forbidden not in words
    schema = tool.parameters
    assert schema["properties"]["action"]["enum"] == ["list", "read", "runs", "create", "edit", "run", "delete",
                                                      "suggest"]
    assert "confirmed_by_owner" in schema["properties"]
    assert schema["required"] == ["action"]


# ── create, edit, run and delete: only on the owner's word ───────────


async def test_create_in_a_turn_the_owner_wrote_saves_a_draft_from_the_steps() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="create", name="Monday mail", steps=MAIL_STEPS)
    call.assert_awaited_once_with("profiles.workflows.create", {"name": "Monday mail", "steps": MAIL_STEPS})
    assert result["status"] == "draft"
    assert result["workflow"] == VIEW
    assert result["problems"] == VIEW["problems"]
    assert result["next"] == "The owner turns it on from the card."


async def test_create_with_a_flows_id_makes_nothing_and_says_to_edit_that_flow() -> None:
    # Asked beside an open flow, a create would leave a second flow next to it.
    tool, call = a_tool()
    result = await as_owner(tool, action="create", workflow_id="wf_open", name="Monday mail", steps=MAIL_STEPS)
    call.assert_not_awaited()
    assert result["status"] == "refused"
    assert "edit" in result["error"] and "wf_open" in result["error"]


async def test_steps_sent_as_json_text_are_read_as_steps() -> None:
    tool, call = a_tool()
    await as_owner(tool, action="create", name="Monday mail", steps=json.dumps(MAIL_STEPS))
    assert call.await_args.args[1]["steps"] == MAIL_STEPS


@pytest.mark.parametrize("source", ["goal", "profile", "group", "routine", "task", "agent", ""])
async def test_create_in_a_turn_the_owner_did_not_write_is_refused_and_calls_nothing(source: str) -> None:
    tool, call = a_tool()
    # A goal's turn carries the objective as owner_authored text; it is still not the owner writing now.
    result = await run_as(source, owner_turn(), tool, action="create", name="Monday mail", steps=MAIL_STEPS)
    assert result == {"status": "refused",
                      "error": "A workflow is made, changed, run or deleted only in a turn the owner wrote."}
    call.assert_not_awaited()


@pytest.mark.parametrize("arguments", [
    {"action": "create", "name": "Monday mail", "steps": MAIL_STEPS},
    {"action": "edit", "workflow_id": "wf1", "base_revision": 1, "ops": [{"op": "remove", "step": "tell"}]},
    {"action": "run", "workflow_id": "wf1"},
    {"action": "delete", "workflow_id": "wf1", "confirmed_by_owner": "delete the Monday mail flow"},
])
async def test_an_accounts_turn_is_refused_and_calls_nothing(arguments: dict[str, Any]) -> None:
    # An account given chat access through the relay writes a turn that reads as
    # the owner's (owner_authored, source "owner"); its scope names the account.
    tool, call = a_tool()
    with request_owner_scope(RequestOwner("account-uid-1")):
        result = await run_as("owner", owner_turn("delete the Monday mail flow"), tool, **arguments)
    assert result == {"status": "refused",
                      "error": "A workflow is made, changed, run or deleted only in a turn the owner wrote."}
    call.assert_not_awaited()


def test_an_accounts_relay_turn_reads_as_the_owners_to_the_loop() -> None:
    # Why the tool checks the account itself: the loop's own marks cannot tell.
    from flowly.agent.loop import AgentLoop, _workflow_turn_source

    msg = InboundMessage(channel="web", sender_id="user", chat_id="c1", content="make a flow",
                         metadata={"turn_origin": "user"})
    _text, authored = AgentLoop._delegation_owner_text(object.__new__(AgentLoop), msg)
    assert authored is True and _workflow_turn_source(msg, authored) == "owner"


async def test_an_accounts_whole_turn_cannot_create_a_flow(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.test_workflow_step_turn import _codex_agent

    agent, provider = _codex_agent(tmp_path, monkeypatch, [
        [("workflow", {"action": "create", "name": "Monday mail", "steps": MAIL_STEPS})],
        "I could not make it.",
    ])
    tool, call = a_tool()
    agent.tools.register(tool, toolset="web")
    try:
        with request_owner_scope(RequestOwner("account-uid-1")):
            await agent.process_direct("Make this a workflow: every Monday read my mail.", session_key="web:c1",
                                       run_id="run-1", skip_memory=True, skip_context_files=True)
    finally:
        agent.stop()
    call.assert_not_awaited()
    answered = [m for m in provider.calls[1]["messages"] if m.get("role") == "tool"]
    assert json.loads(answered[-1]["content"])["status"] == "refused"


async def test_a_report_turn_is_refused() -> None:
    tool, call = a_tool()
    report = DelegationTurn(owner_text="[subagent finished]", owner_authored=False)
    result = await run_as("owner", report, tool, action="run", workflow_id="wf1")
    assert result["status"] == "refused"
    call.assert_not_awaited()


async def test_a_workflow_steps_turn_is_refused() -> None:
    tool, call = a_tool()
    token = WORKFLOW_STEP.set(StepFacts(run_id="r1", node_id="n2"))
    try:
        result = await as_owner(tool, action="edit", workflow_id="wf1", base_revision=1,
                                ops=[{"op": "remove", "step": "tell"}])
    finally:
        WORKFLOW_STEP.reset(token)
    assert result["status"] == "refused"
    call.assert_not_awaited()


async def test_a_scheduled_turn_is_refused() -> None:
    tool, call = a_tool()
    with cron_context():
        result = await as_owner(tool, action="create", name="Monday mail", steps=MAIL_STEPS)
    assert result["status"] == "refused"
    call.assert_not_awaited()


async def test_no_turn_at_all_is_refused() -> None:
    tool, call = a_tool()
    result = await run_as("owner", None, tool, action="delete", workflow_id="wf1",
                          confirmed_by_owner="delete the Monday mail flow")
    assert result["status"] == "refused"
    call.assert_not_awaited()


async def test_an_edit_sends_its_ops_on_the_revision_it_read() -> None:
    tool, call = a_tool()
    ops = [{"op": "update", "step": "read", "config": {"task": "Read today's mail."}}]
    result = await as_owner(tool, action="edit", workflow_id="wf1", base_revision="1", ops=ops, name="Daily mail")
    call.assert_awaited_once_with("profiles.workflows.edit",
                                  {"id": "wf1", "baseRevision": 1, "session": owner_turn().session_key,
                                   "keepPrevious": True, "ops": ops, "name": "Daily mail"})
    assert result["status"] == "draft"
    assert result["workflow"]["revision"] == 2
    assert result["next"] == "The owner turns it on from the card."


async def test_the_first_edit_of_each_turn_keeps_the_flow_as_it_was() -> None:
    tool, call = a_tool()

    async def edits(*flows: str) -> None:
        with delegation_turn_scope(owner_turn()), turn_source_scope("owner"):
            for flow in flows:
                # Each tool call runs in its own copy of the turn's context.
                await asyncio.create_task(tool.execute(action="edit", workflow_id=flow, base_revision=1, name="Mail"))

    def kept() -> list[bool]:
        return [sent.args[1].get("keepPrevious", False) for sent in call.await_args_list]

    await edits("wf1", "wf1", "wf2")
    assert kept() == [True, False, True]
    await edits("wf1")
    assert kept() == [True, False, True, True]


async def test_a_refused_edit_leaves_the_turns_first_one_to_come() -> None:
    from flowly.profile_host_contract import ProfileHostError

    tool, call = a_tool()
    call.side_effect = [ProfileHostError("CONFLICT", "Changed elsewhere."), answers("profiles.workflows.edit", {})]
    with delegation_turn_scope(owner_turn()), turn_source_scope("owner"):
        await tool.execute(action="edit", workflow_id="wf1", base_revision=1, name="Mail")
        await tool.execute(action="edit", workflow_id="wf1", base_revision=2, name="Mail")
    assert [sent.args[1].get("keepPrevious") for sent in call.await_args_list] == [True, True]


async def test_an_edit_that_returns_an_on_flow_to_a_draft_passes_the_hosts_words_on() -> None:
    async def edited(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"workflow": {**VIEW, "state": "draft"}, "next": "The flow was on, so the agent's change "
                "returned it to a draft. The owner turns it on again from the card."}

    tool = WorkflowTool(AsyncMock(side_effect=edited), is_enabled=lambda: True)
    result = await as_owner(tool, action="edit", workflow_id="wf1", base_revision=3, ops=[])
    assert result["status"] == "draft"
    assert result["next"].startswith("The flow was on")


async def test_an_edit_of_a_paused_flow_is_ok_and_names_no_next_step() -> None:
    async def edited(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"workflow": {**VIEW, "state": "paused"}}

    tool = WorkflowTool(AsyncMock(side_effect=edited), is_enabled=lambda: True)
    result = await as_owner(tool, action="edit", workflow_id="wf1", base_revision=3, name="Mail")
    assert result["status"] == "ok"
    assert "next" not in result


async def test_a_stale_edit_says_the_current_revision() -> None:
    call = AsyncMock(side_effect=WorkflowError(
        "CONFLICT", "The flow changed since it was read; read it again.", details={"currentRevision": 4}))
    tool = WorkflowTool(call, is_enabled=lambda: True)
    result = await as_owner(tool, action="edit", workflow_id="wf1", base_revision=3, ops=[])
    assert result == {"status": "refused", "error": "The flow changed since it was read; read it again.",
                      "code": "CONFLICT", "currentRevision": 4}


async def test_an_edit_needs_the_revision_it_was_made_on() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="edit", workflow_id="wf1", ops=[])
    assert result["status"] == "refused"
    assert "base_revision" in result["error"]
    call.assert_not_awaited()


async def test_a_run_starts_and_returns_the_flow_and_the_run() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="run", workflow_id="wf1", mode="trial")
    assert call.await_args_list[0].args == ("profiles.workflows.run", {"id": "wf1", "mode": "trial"})
    assert call.await_args_list[1].args == ("profiles.workflows.get", {"id": "wf1"})
    assert result == {"status": "started", "workflow": VIEW, "run": RUN}


async def test_a_run_starts_at_a_step_named_by_its_ref_alone_or_onward() -> None:
    view = {**VIEW, "nodes": [{"id": "n1", "ref": "start", "kind": "when"}, {"id": "n2", "ref": "read", "kind": "agent"}]}

    def host(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return {"workflow": view} if method == "profiles.workflows.get" else answers(method, params)

    call = AsyncMock(side_effect=host)
    tool = WorkflowTool(call, is_enabled=lambda: True)
    await as_owner(tool, action="run", workflow_id="wf1", mode="trial", from_step="read", only=True)
    assert ("profiles.workflows.run", {"id": "wf1", "mode": "trial", "from": "n2", "only": True}) in [
        found.args for found in call.await_args_list]
    await as_owner(tool, action="run", workflow_id="wf1", from_step="read")
    assert ("profiles.workflows.run", {"id": "wf1", "from": "n2"}) in [found.args for found in call.await_args_list]
    refused = await as_owner(tool, action="run", workflow_id="wf1", from_step="ghost")
    assert refused["status"] == "refused" and "ghost" in refused["error"]


async def test_a_run_of_a_flow_with_errors_is_refused_with_its_problems() -> None:
    problems = [{"level": "error", "nodeId": "n2", "code": "AGENT_MISSING", "message": "Choose the agent."}]
    call = AsyncMock(side_effect=WorkflowError("NOT_RUNNABLE", "This flow cannot be run until it is fixed.",
                                               details={"problems": problems}))
    tool = WorkflowTool(call, is_enabled=lambda: True)
    result = await as_owner(tool, action="run", workflow_id="wf1")
    assert result["status"] == "refused"
    assert result["code"] == "NOT_RUNNABLE"
    assert result["problems"] == problems


async def test_delete_without_the_owners_words_asks_the_owner_and_deletes_nothing() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="delete", workflow_id="wf1")
    assert result["status"] == "ask_owner"
    assert result["workflowId"] == "wf1"
    call.assert_not_awaited()


async def test_delete_with_words_the_owner_never_wrote_asks_the_owner() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="delete", workflow_id="wf1",
                            confirmed_by_owner="yes, delete every workflow I have")
    assert result["status"] == "ask_owner"
    call.assert_not_awaited()


async def test_delete_with_the_owners_own_words_deletes() -> None:
    tool, call = a_tool()
    turn = owner_turn("Evet, sil onu", earlier=("Monday mail akışını silebilir misin?",))
    result = await run_as("owner", turn, tool, action="delete", workflow_id="wf1",
                          confirmed_by_owner="Monday mail akışını silebilir misin")
    call.assert_awaited_once_with("profiles.workflows.delete", {"id": "wf1"})
    assert result == {"status": "deleted", "workflowId": "wf1"}


# ── read, list, runs and suggest: any turn ──────────────────────────


@pytest.mark.parametrize("source", ["owner", "goal", "agent", ""])
async def test_read_works_in_any_turn(source: str) -> None:
    tool, call = a_tool()
    report = DelegationTurn(owner_text="", owner_authored=source == "owner")
    result = await run_as(source, report, tool, action="read", workflow_id="wf1")
    call.assert_awaited_once_with("profiles.workflows.get", {"id": "wf1"})
    assert result == {"status": "ok", "workflow": VIEW}


MARKS = [
    {"id": "m1", "kind": "note", "x": 0, "y": 0, "text": "Ask Ayşe first,\n  she knows the list", "tone": "yellow"},
    {"id": "m2", "kind": "pen", "x": 0, "y": 0, "points": [[0.5, 1.5]] * 2_000},
    {"id": "m3", "kind": "text", "x": 5, "y": 5, "text": "Mondays"},
    {"id": "m4", "kind": "note", "x": 5, "y": 5, "text": "  "},
    {"id": "m5", "kind": "shape", "x": 5, "y": 5, "shape": "rect", "text": "a box"},
    {"id": "m6", "kind": "hologram", "text": "from a newer Flowly"},
]


def a_marked_tool(marks: list[dict[str, Any]]) -> WorkflowTool:
    def marked(method: str, params: dict[str, Any]) -> dict[str, Any]:
        answer = answers(method, params)
        if "workflow" in answer:
            return {**answer, "workflow": {**answer["workflow"], "marks": marks}}
        if "workflows" in answer:
            return {**answer, "workflows": [{**view, "marks": marks} for view in answer["workflows"]]}
        return answer

    return WorkflowTool(AsyncMock(side_effect=marked), is_enabled=lambda: True)


async def test_read_gives_what_the_owner_wrote_on_the_canvas_as_plain_lines() -> None:
    result = await run_as("agent", None, a_marked_tool(MARKS), action="read", workflow_id="wf1")
    assert result["workflow"] == VIEW
    label, *lines = result["owner_notes"].splitlines()
    assert "owner's own notes" in label
    assert lines == ["- Ask Ayşe first, she knows the list", "- Mondays"]


async def test_the_owners_notes_are_cut_to_what_an_agent_needs() -> None:
    marks = [{"id": f"m{i}", "kind": "note", "x": 0, "y": 0, "text": f"{i} " + "x" * 4_000} for i in range(500)]
    result = await run_as("agent", None, a_marked_tool(marks), action="read", workflow_id="wf1")
    _label, *lines = result["owner_notes"].splitlines()
    assert len(lines) == 31 and lines[-1] == "(and 470 more)"
    assert all(len(line) <= 302 for line in lines) and lines[0].endswith("…")


async def test_no_other_answer_carries_what_is_drawn_on_the_canvas() -> None:
    tool = a_marked_tool(MARKS)
    edit = {"action": "edit", "workflow_id": "wf1", "base_revision": 1, "ops": []}
    for arguments in ({"action": "list"}, {"action": "create", "name": "Mail", "steps": MAIL_STEPS}, edit,
                      {"action": "run", "workflow_id": "wf1"}):
        result = await as_owner(tool, **arguments)
        flows = result["workflows"] if "workflows" in result else [result["workflow"]]
        assert flows and not any("marks" in flow for flow in flows), arguments
        assert "owner_notes" not in result


def test_versions_are_the_apps_not_the_agents() -> None:
    assert not [method for method in AGENT_METHODS if ".versions." in method]


async def test_list_works_in_a_scheduled_turn() -> None:
    tool, call = a_tool()
    with cron_context():
        result = await run_as("", None, tool, action="list")
    call.assert_awaited_once_with("profiles.workflows.list", {})
    assert result == {"status": "ok", "workflows": [VIEW]}


@pytest.mark.parametrize("source", ["owner", "goal", "agent", "schedule", ""])
async def test_what_a_run_read_is_shown_only_in_a_turn_the_owner_wrote(source: str) -> None:
    tool, call = a_tool()
    # Marked as the owner's, but written by an account given access: the case no mark tells.
    with request_owner_scope(RequestOwner("account-uid-1")):
        for more in ({"workflow_id": "wf1"}, {"run_id": "r1"}, {"run_id": "r1", "step": "n2"}):
            result = await run_as(source, owner_turn(), tool, action="runs", **more)
            assert result["status"] == "refused"
    if source != "owner":
        assert (await run_as(source, None, tool, action="runs", run_id="r1"))["status"] == "refused"
    call.assert_not_awaited()


async def test_an_open_run_is_only_named_in_a_turn_the_owner_did_not_write() -> None:
    live = {**RUN, "steps": [{"nodeId": "n1", "status": "done", "preview": "Salary: 100"}]}

    def with_live(method: str, params: dict[str, Any]) -> dict[str, Any]:
        view = {**VIEW, "liveRun": live}
        return {"workflows": [view]} if method == "profiles.workflows.list" else {"workflow": view}

    tool = WorkflowTool(AsyncMock(side_effect=with_live), is_enabled=lambda: True)
    for arguments in ({"action": "list"}, {"action": "read", "workflow_id": "wf1"}):
        said = json.dumps(await run_as("goal", None, tool, **arguments))
        assert "Salary" not in said and '"status": "running"' in said
        assert "Salary" in json.dumps(await as_owner(tool, **arguments))


async def test_runs_lists_a_flows_recent_runs() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="runs", workflow_id="wf1", limit=3)
    call.assert_awaited_once_with("profiles.workflows.runs.list", {"id": "wf1", "limit": 3})
    assert result == {"status": "ok", "runs": [RUN]}


async def test_runs_reads_one_run_and_one_steps_whole_output() -> None:
    tool, call = a_tool()
    one = await as_owner(tool, action="runs", run_id="r1")
    assert call.await_args.args == ("profiles.workflows.runs.get", {"runId": "r1"})
    assert one == {"status": "ok", "runs": [RUN]}
    step = await as_owner(tool, action="runs", run_id="r1", step="n2")
    assert call.await_args.args == ("profiles.workflows.runs.step", {"runId": "r1", "nodeId": "n2"})
    assert step == {"status": "ok", "notice": OUTSIDE_TEXT, "step": {"nodeId": "n2", "output": {"text": "all of it"}}}


async def test_suggest_saves_nothing_and_returns_a_card_the_app_can_set_up() -> None:
    tool, call = a_tool()
    # The agent may suggest in any turn the owner wrote; nothing is saved either way.
    result = await as_owner(tool, action="suggest", name="Monday mail", steps=MAIL_STEPS)
    call.assert_not_awaited()
    assert result["status"] == "suggested"
    assert result["name"] == "Monday mail"
    view = result["workflow"]
    assert view["id"] == "" and view["state"] == "draft" and view["name"] == "Monday mail"
    assert [node["ref"] for node in view["nodes"]] == ["monday", "read", "urgent", "tell"]
    assert all(isinstance(node["col"], int) and isinstance(node["row"], int) for node in view["nodes"])
    assert all(set(node["at"]) == {"x", "y"} for node in view["nodes"])
    assert view["triggers"][0]["kind"] == "cron"
    graph = parse_graph(result["graph"])  # what "set up" hands to profiles.workflows.create
    assert [edge.port for edge in graph.edges] == ["out", "out", "yes"]


async def test_a_suggestion_that_cannot_be_built_says_why() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="suggest", name="Broken", steps=[{"ref": "x", "kind": "hologram"}])
    assert result["status"] == "refused"
    assert result["code"] == "INVALID_FLOW" and result["reason"] == "KIND_UNKNOWN"
    call.assert_not_awaited()


async def test_an_unknown_action_is_refused() -> None:
    tool, call = a_tool()
    result = await as_owner(tool, action="explode")
    assert result["status"] == "refused"
    call.assert_not_awaited()


async def test_a_host_that_cannot_be_reached_is_a_refusal_not_a_crash() -> None:
    call = AsyncMock(side_effect=ConnectionResetError("gone"))
    tool = WorkflowTool(call, is_enabled=lambda: True)
    result = await as_owner(tool, action="list")
    assert result["status"] == "refused"
    assert result["code"] == "UNAVAILABLE"


# ── the main agent: the host's service in this process ──────────────


class FakeService:
    """Records each dispatch and what the caller's context looked like inside it."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.seen: list[dict[str, Any]] = []
        self.agents: list[str] = []

    async def start(self) -> None:
        return None

    async def shutdown(self) -> None:
        return None

    async def dispatch(self, method: str, params: dict[str, Any], *, by: str = "owner",
                       agent: str = "") -> dict[str, Any]:
        from flowly.agent.tools.workflow import _TURN_SOURCE
        from flowly.profile_collaboration import PROFILE_RUN_BINDING
        from flowly.workflows.step_binding import current_step

        self.calls.append((method, params, by))
        self.agents.append(agent)
        self.seen.append({"owner": current_request_owner(), "turn": current_turn(), "step": current_step(),
                          "source": _TURN_SOURCE.get(), "binding": PROFILE_RUN_BINDING.get()})
        return answers(method, params)


async def test_the_main_agent_calls_the_hosts_service_as_the_agent_under_no_account() -> None:
    service = FakeService()
    host = SimpleNamespace(workflows=service)
    tool = default_agent_tool(lambda: host, config_path=lambda: Path("/nowhere/config.json"))
    # A turn under an account's scope (a phone call through the relay) reads flows without carrying the uid in.
    with request_owner_scope(RequestOwner("account-uid-1")):
        listed = await as_owner(tool, action="list")
    assert listed["status"] == "ok"
    result = await as_owner(tool, action="create", name="Monday mail", steps=MAIL_STEPS)
    assert result["status"] == "draft"
    assert service.calls == [("profiles.workflows.list", {}, "agent"),
                             ("profiles.workflows.create", {"name": "Monday mail", "steps": MAIL_STEPS}, "agent")]
    assert service.seen == [{"owner": None, "turn": None, "step": None, "source": "", "binding": None}] * 2
    assert service.agents == ["default"] * 2


async def test_the_main_agent_without_a_service_is_refused_plainly_and_unavailable(tmp_path: Path) -> None:
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"workflows": {"enabled": True}}), encoding="utf-8")
    host = SimpleNamespace(workflows=None)
    tool = default_agent_tool(lambda: host, config_path=lambda: config)
    assert tool.is_available() is False
    result = await as_owner(tool, action="list")
    assert result["status"] == "refused"
    assert result["code"] == "UNAVAILABLE"
    host.workflows = FakeService()
    assert tool.is_available() is True
    config.write_text(json.dumps({"workflows": {"enabled": False}}), encoding="utf-8")
    assert tool.is_available() is False
    assert default_agent_tool(lambda: None, config_path=lambda: config).is_available() is False


def test_the_main_agents_loop_registers_the_tool_on_its_collaboration_host() -> None:
    from flowly.agent import loop

    source = inspect.getsource(loop.AgentLoop._register_default_tools)
    assert "default_agent_tool(" in source
    assert "_profile_collaboration_host" in source


# ── a named agent: through the host's own connection ────────────────


class GatewaySocket:
    """The named agent's end of the host's connection: frames go to the host's reader."""

    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []
        self.deliver: Any = None

    async def send_json(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)
        if frame.get("type") == "workflow_request" and self.deliver is not None:
            asyncio.get_running_loop().create_task(self.deliver(frame))


class HostSocket:
    """The host's end: what the host sends back reaches the gateway as that client."""

    closed = False

    def __init__(self, server: GatewayServer, client_id: str) -> None:
        self.server, self.client_id, self.sent = server, client_id, []

    async def send_json(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)
        if frame.get("type") == "workflow_result":
            self.server._handle_workflow_result(frame, self.client_id)


async def mark_as_the_hosts(server: GatewayServer, ws: Any, client_id: str) -> None:
    """The host's signed call marks its socket as the parent, exactly as in production."""
    server._ws_clients[client_id] = ws
    server.on_workflow_deliver = AsyncMock(return_value={"delivered": True, "where": "Telegram 42"})
    params = {"channel": "telegram", "to": "42", "text": "Hi", "files": []}
    frame = {"id": "mark-1", "method": "runtime.workflow.deliver", "params": params}
    frame["voiceAuthority"] = sign_profile_hop(server.voice_parent_key, "runtime-1", "mark-1",
                                               "runtime.workflow.deliver", params, None)
    await server._handle_ws_rpc(ws, client_id, frame)
    assert server.event_recipients.get(ws).parent is True


def a_named_gateway() -> GatewayServer:
    server = GatewayServer(host="127.0.0.1", auth_token="g" * 48, require_loopback_auth=True)
    server.set_managed_runtime_control("runtime-1", lambda: None)
    return server


async def test_a_named_agents_call_reaches_the_host_as_the_agent() -> None:
    server = a_named_gateway()
    service = FakeService()
    host = ProfileHost()
    host._workflows = service  # type: ignore[assignment]
    gateway_end = GatewaySocket()
    runtime = SimpleNamespace(profile="writer", ws=HostSocket(server, "host-link"))
    gateway_end.deliver = lambda frame: host._handle_workflow_request(runtime, frame)
    await mark_as_the_hosts(server, gateway_end, "host-link")

    tool = named_agent_tool(server, config_path=lambda: Path("/nowhere/config.json"))
    # An account's turn reads flows; the account never reaches the host.
    with request_owner_scope(RequestOwner("account-uid-1")):
        listed = await as_owner(tool, action="list")
    assert listed["status"] == "ok"
    assert service.seen[0]["owner"] is None and service.seen[0]["turn"] is None
    result = await as_owner(tool, action="create", name="Monday mail", steps=MAIL_STEPS)

    assert result["status"] == "draft"
    assert service.calls == [("profiles.workflows.list", {}, "agent"),
                             ("profiles.workflows.create", {"name": "Monday mail", "steps": MAIL_STEPS}, "agent")]
    assert service.seen[1]["owner"] is None and service.seen[1]["turn"] is None
    assert service.agents == ["writer"] * 2  # which agent it is, the host knows from its connection
    request = [frame for frame in gateway_end.sent if frame.get("type") == "workflow_request"][-1]
    assert request["params"] == {"method": "profiles.workflows.create",
                                 "params": {"name": "Monday mail", "steps": MAIL_STEPS}}
    assert not server._workflow_pending and not server._workflow_pending_clients


async def test_a_refusal_crosses_the_connection_with_its_code_and_details() -> None:
    server = a_named_gateway()
    host = ProfileHost()
    host._workflows = SimpleNamespace(dispatch=AsyncMock(side_effect=WorkflowError(
        "CONFLICT", "The flow changed since it was read.", details={"currentRevision": 7})))
    gateway_end = GatewaySocket()
    runtime = SimpleNamespace(profile="writer", ws=HostSocket(server, "host-link"))
    gateway_end.deliver = lambda frame: host._handle_workflow_request(runtime, frame)
    await mark_as_the_hosts(server, gateway_end, "host-link")

    tool = named_agent_tool(server, config_path=lambda: Path("/nowhere/config.json"))
    result = await as_owner(tool, action="edit", workflow_id="wf1", base_revision=6, ops=[])
    assert result == {"status": "refused", "error": "The flow changed since it was read.",
                      "code": "CONFLICT", "currentRevision": 7}


async def test_only_the_host_socket_can_answer_a_request() -> None:
    server = a_named_gateway()
    gateway_end = GatewaySocket()
    await mark_as_the_hosts(server, gateway_end, "host-link")
    intruder = GatewaySocket()
    server._ws_clients["phone"] = intruder

    pending = asyncio.create_task(server.send_workflow_request("profiles.workflows.list", {}))
    while not any(frame.get("type") == "workflow_request" for frame in gateway_end.sent):
        await asyncio.sleep(0)
    request = next(frame for frame in gateway_end.sent if frame.get("type") == "workflow_request")
    assert not intruder.sent  # the request goes to the host alone

    server._handle_workflow_result({"type": "workflow_result", "id": request["id"],
                                    "result": {"workflows": ["forged"]}}, "phone")
    await asyncio.sleep(0)
    assert not pending.done()
    server._handle_workflow_result({"type": "workflow_result", "id": request["id"],
                                    "result": {"workflows": []}}, "host-link")
    assert await pending == {"workflows": []}


async def test_a_named_agent_without_its_host_connected_is_refused_plainly() -> None:
    server = a_named_gateway()
    ordinary = GatewaySocket()
    server._ws_clients["desktop"] = ordinary  # connected, but never signed as the host
    with pytest.raises(WorkflowError) as refused:
        await server.send_workflow_request("profiles.workflows.list", {})
    assert refused.value.code == "UNAVAILABLE"
    assert ordinary.sent == []


async def test_the_hosts_link_dropping_ends_the_wait() -> None:
    server = a_named_gateway()
    gateway_end = GatewaySocket()
    await mark_as_the_hosts(server, gateway_end, "host-link")
    pending = asyncio.create_task(server.send_workflow_request("profiles.workflows.list", {}))
    while not any(frame.get("type") == "workflow_request" for frame in gateway_end.sent):
        await asyncio.sleep(0)
    server._fail_workflow_requests("host-link")
    with pytest.raises(WorkflowError) as refused:
        await pending
    assert refused.value.code == "UNAVAILABLE"


async def test_the_host_answers_only_the_agents_own_methods() -> None:
    service = FakeService()
    host = ProfileHost()
    host._workflows = service  # type: ignore[assignment]
    ws = HostSocket(a_named_gateway(), "host-link")
    runtime = SimpleNamespace(profile="writer", ws=ws)
    for method in ("profiles.workflows.settings.set", "profiles.workflows.answer", "profiles.rooms.list"):
        await host._handle_workflow_request(runtime, {"type": "workflow_request", "id": "q1",
                                                      "params": {"method": method, "params": {"enabled": True}}})
        assert ws.sent[-1]["error"]["code"] == "METHOD_NOT_ALLOWED"
    await host._handle_workflow_request(runtime, {"type": "workflow_request", "id": "q2",
                                                  "params": {"method": "profiles.workflows.list", "params": "x"}})
    assert ws.sent[-1]["error"]["code"] == "INVALID"
    assert service.calls == []
    assert set(AGENT_METHODS) == {
        "profiles.workflows.list", "profiles.workflows.get", "profiles.workflows.create",
        "profiles.workflows.edit", "profiles.workflows.delete", "profiles.workflows.run",
        "profiles.workflows.runs.list", "profiles.workflows.runs.get", "profiles.workflows.runs.step",
    }


async def test_a_host_without_workflows_says_so() -> None:
    host = ProfileHost()
    ws = HostSocket(a_named_gateway(), "host-link")
    await host._handle_workflow_request(SimpleNamespace(profile="writer", ws=ws), {
        "type": "workflow_request", "id": "q1", "params": {"method": "profiles.workflows.list", "params": {}}})
    assert ws.sent[-1] == {"type": "workflow_result", "id": "q1", "error": {
        "code": "UNAVAILABLE", "message": "Workflows are not served on this computer yet. Try again in a moment.",
        "retryable": True, "details": {}}}


def test_the_hosts_reader_routes_the_agents_requests_from_its_own_connection_only() -> None:
    from flowly import profile_host

    reader = inspect.getsource(profile_host.ProfileHost._read_runtime)
    assert '"workflow_request"' in reader and "_handle_workflow_request(runtime, frame)" in reader


def test_named_agents_register_the_tool_beside_message_profile() -> None:
    from flowly.cli import gateway_cmd

    source = inspect.getsource(gateway_cmd)
    assert "named_agent_tool(gateway_server" in source
    named = source.index('if current_profile_name() != "default":', source.index("MessageProfileTool(gateway_server)"))
    assert source.index("named_agent_tool(gateway_server") > named


# ── no app, relay or other client can use the agent's lane ──────────


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    default = tmp_path / ".flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    monkeypatch.setenv("FLOWLY_HOME", str(default))
    default.mkdir(parents=True)
    (default / "workspace").mkdir()
    return default


async def test_a_client_socket_cannot_send_the_agents_requests(home: Path) -> None:
    chat = AsyncMock(return_value=("", {}))  # the socket endpoint is served beside chat
    server = GatewayServer(host="127.0.0.1", port=0, auth_token="test-token", require_loopback_auth=True,
                           advertise_control=False, enable_profile_host=True, on_chat_message=chat)
    service = FakeService()
    server.profile_host._workflows = service
    await server.start()
    try:
        async with aiohttp.ClientSession() as client:
            base = f"http://127.0.0.1:{server.port}"
            async with client.post(base + "/api/auth/ws-ticket",
                                   headers={"Authorization": "Bearer test-token"}) as response:
                ticket = (await response.json())["ticket"]
            async with client.ws_connect(base + "/ws?ticket=" + ticket) as socket:
                await socket.send_json({"type": "workflow_request", "id": "x1", "params": {
                    "method": "profiles.workflows.create", "params": {"name": "Forged", "steps": MAIL_STEPS}}})
                await socket.send_json({"type": "workflow_result", "id": "x1", "result": {"deleted": True}})
                await socket.send_json({"type": "ping", "timestamp": 1})
                while (await socket.receive_json(timeout=10)).get("type") != "pong":
                    pass
    finally:
        await server.stop()
    assert service.calls == []


async def test_the_relay_cannot_send_the_agents_requests(home: Path) -> None:
    host = ProfileHost()
    service = FakeService()
    host._workflows = service  # type: ignore[assignment]
    channel = WebChannel(config=WebChannelConfig(enabled=True), bus=AsyncMock())
    channel.set_profile_host(host)
    sent: list[dict[str, Any]] = []

    class RelaySocket:
        async def send(self, frame: str) -> None:
            sent.append(json.loads(frame))

    await channel._handle_rpc(RelaySocket(), {"type": "rpc", "id": "x1", "method": "workflow_request",
                                              "sessionId": "phone",
                                              "params": {"method": "profiles.workflows.list", "params": {}}})
    assert service.calls == []
    assert sent and sent[-1].get("error")


# ── the turn the loop binds ─────────────────────────────────────────


@pytest.mark.parametrize(("metadata", "authored", "source"), [
    ({}, True, "owner"),
    ({"turn_origin": "user"}, True, "owner"),
    ({"_goal_continuation_goal_id": "g1"}, True, "goal"),
    ({"turn_origin": "profile"}, True, "profile"),
    ({"turn_origin": "group"}, True, "group"),
    ({"turn_origin": "workflow"}, False, "agent"),
    ({}, False, "agent"),
])
def test_the_loop_names_who_started_the_turn(metadata: dict[str, Any], authored: bool, source: str) -> None:
    from flowly.agent.loop import _workflow_turn_source

    msg = InboundMessage(channel="desktop", sender_id="owner", chat_id="c1", content="hi", metadata=metadata)
    assert _workflow_turn_source(msg, authored) == source


def test_the_loop_binds_the_turn_source_beside_the_owners_turn() -> None:
    from flowly.agent import loop

    source = inspect.getsource(loop.AgentLoop)
    assert "delegation_turn_scope(delegation_turn), turn_source_scope(" in source


async def test_the_source_is_reset_after_the_turn() -> None:
    from flowly.agent.tools.workflow import _TURN_SOURCE

    with turn_source_scope("owner"):
        assert _TURN_SOURCE.get() == "owner"
        # A task started inside the turn sees it; one the tool detaches does not.
        assert await asyncio.create_task(_read_source()) == "owner"
        assert await asyncio.create_task(_read_source(), context=contextvars.Context()) == ""
    assert _TURN_SOURCE.get() == ""


async def _read_source() -> str:
    from flowly.agent.tools.workflow import _TURN_SOURCE

    return _TURN_SOURCE.get()


def test_a_flow_of_many_steps_reaches_the_chat_whole() -> None:
    """A suggested flow is in no store: cut in the middle, it has no card."""
    from flowly.agent.loop import _sanitize_tool_result

    answer = json.dumps({"status": "suggested", "workflow": {"steps": [{"task": "x" * 1_000}] * 20}})
    assert 20_000 < len(answer) < 32_000
    assert json.loads(_sanitize_tool_result(answer, "workflow")) == json.loads(answer)


def test_the_steps_offer_every_kind_and_say_how_pictures_and_videos_work() -> None:
    from flowly.workflows.models import KINDS

    tool, _call = a_tool()
    schema = tool.parameters
    step = schema["properties"]["steps"]["items"]
    assert step["properties"]["kind"]["enum"] == list(KINDS)
    text = schema["properties"]["steps"]["description"]
    assert "image: {" in text and "video: {" in text
    assert "landscape_4_3" in text and "20 pictures and 3 videos in 24 hours" in text
    assert "a trial makes none" in text
    words = text.lower().replace("-", " ").split()
    for forbidden in ("bot", "ai", "assistant", "hermes"):
        assert forbidden not in words
