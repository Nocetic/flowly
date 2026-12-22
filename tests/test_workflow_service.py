"""The workflow service: RPC dispatch, events, schedules and the profile events of step turns.

A real ``WorkflowStore`` and ``WorkflowEngine`` on ``tmp_path``, a real
``CronService`` that is never started, a fake ``target_rpc`` that records
calls, and fake step runners injected through the ``runners=`` hook.
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import sqlite3
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flowly.cron.service import CronService
from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.models import (
    MAX_OUTPUT_CHARS,
    OUTPUT_PREVIEW_CHARS,
    Run,
    Step,
    StepOutput,
    Wait,
    session_key,
)
from flowly.workflows.runners.ask import AskRunner
from flowly.workflows.runners.base import StepContext
from flowly.workflows.service import (
    APPROVAL_CHOICES,
    MAX_FILE_WINDOW,
    WORKFLOW_ERROR_CODES,
    WORKFLOW_EVENT,
    WORKFLOW_METHODS,
    WorkflowError,
    WorkflowService,
)
from flowly.workflows.store import WorkflowStore
from flowly.workflows.validate import CheckEnv

AGENTS = ("default", "mira")
CRON_9 = {"kind": "cron", "expr": "0 9 * * *", "tz": "Europe/Istanbul"}


# ── fakes ───────────────────────────────────────────────────────────


class FakeRunner:
    """Returns ``"<ref> said"``; a node listed in ``block`` waits on its gate first.

    ``outputs`` gives a node a fixed output. ``claims`` makes ``handle_event``
    claim every event (the code runner claims ``subagent.*`` of its runs).
    """

    def __init__(self, *, block: tuple[str, ...] = (), outputs: dict[str, StepOutput] | None = None,
                 claims: bool = False) -> None:
        self.block = set(block)
        self.outputs = dict(outputs or {})
        self.claims = claims
        self.gates: dict[str, asyncio.Event] = {}
        self.started: dict[str, asyncio.Event] = {}
        self.events: list[tuple[str, str, dict[str, Any]]] = []
        self.calls: list[StepContext] = []

    def gate(self, node_id: str) -> asyncio.Event:
        return self.gates.setdefault(node_id, asyncio.Event())

    def began(self, node_id: str) -> asyncio.Event:
        return self.started.setdefault(node_id, asyncio.Event())

    async def run(self, ctx: StepContext) -> StepOutput:
        self.calls.append(ctx)
        self.began(ctx.node.id).set()
        if ctx.node.id in self.block:
            await self.gate(ctx.node.id).wait()
        if ctx.node.id in self.outputs:
            return self.outputs[ctx.node.id]
        return StepOutput(text=f"{ctx.node.ref} said")

    async def stop(self, step: Step) -> None:
        self.gate(step.node_id).set()

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        return None

    def handle_event(self, profile: str, event: str, payload: dict[str, Any]) -> bool:
        self.events.append((profile, event, payload))
        return self.claims


class Rpc:
    """A fake ``target_rpc``: records every call; ``answers`` by method, an exception is raised."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.answers: dict[str, Any] = {}

    async def __call__(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        self.calls.append((profile, method, dict(params)))
        answer = self.answers.get(method, {"ok": True})
        if isinstance(answer, BaseException):
            raise answer
        return answer

    def of(self, method: str) -> list[tuple[str, dict[str, Any]]]:
        return [(profile, params) for profile, name, params in self.calls if name == method]


class Host:
    """Everything the host gives the service, recorded."""

    def __init__(self, tmp_path: Path, *, enabled: bool = True) -> None:
        self.tmp_path = tmp_path
        self.enabled = enabled
        self.events: list[dict[str, Any]] = []
        self.notices: list[tuple[str, str, str, str]] = []
        self.delivered: list[tuple[dict[str, Any], str, list[str]]] = []
        self.rpc = Rpc()
        self.cron = CronService(tmp_path / "cron" / "jobs.json")
        self.store_path = tmp_path / "home" / "workflows" / "workflows.sqlite3"

    async def on_event(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    async def deliver(self, target: dict[str, Any], text: str, files: list[str]) -> dict[str, Any]:
        self.delivered.append((target, text, files))
        return {"delivered": True, "where": "the owner's devices"}

    async def notify(self, kind: str, run: Run, wait: Wait | None, flow_name: str) -> None:
        self.notices.append((kind, run.id, wait.id if wait is not None else "", flow_name))

    def set_enabled(self, value: bool) -> None:
        self.enabled = value

    def env(self) -> CheckEnv:
        return CheckEnv(
            profiles=frozenset(AGENTS),
            code_ready=lambda profile: "",
            folder_allowed=lambda profile, folder: "",
            channel_connected=lambda profile, channel: True,
            scan=lambda text: "",
        )

    def service(self, runner: FakeRunner | None = None, **extra: Any) -> WorkflowService:
        runner = runner or FakeRunner()
        runners = {"agent": runner, "check": runner, "ask": AskRunner(), "send": runner, "code": runner}
        return WorkflowService(
            target_rpc=self.rpc,
            profile_directory=lambda: list(AGENTS),
            on_event=self.on_event,
            store_path=self.store_path,
            cron=self.cron,
            deliver=self.deliver,
            notify=self.notify,
            is_enabled=lambda: self.enabled,
            set_enabled=self.set_enabled,
            check_env=self.env,
            runners=extra.pop("runners", runners),
            **extra,
        )

    def jobs(self) -> list[Any]:
        return [job for job in self.cron.list_jobs(lifecycles={"scheduled", "paused", "completed", "archived"})
                if job.source == "workflow"]

    def scheduled(self) -> list[Any]:
        return [job for job in self.jobs() if job.lifecycle == "scheduled" and job.enabled]


def line_steps(*, profile: str = "mira", schedule: dict[str, Any] | None = None) -> list[dict[str, Any]]:
    """when → read (agent) → ok (ask)."""
    when: dict[str, Any] = {"ref": "start", "kind": "when", "config": {}}
    if schedule is not None:
        when["config"]["schedule"] = schedule
    return [
        when,
        {"ref": "read", "kind": "agent", "name": "Read mail", "config": {"profile": profile, "task": "Read my mail."}},
        {"ref": "ok", "kind": "ask", "config": {"question": "Send {{read}}?"}},
    ]


def code_steps() -> list[dict[str, Any]]:
    """when → build (code) → ok (ask)."""
    return [
        {"ref": "start", "kind": "when", "config": {}},
        {"ref": "build", "kind": "code", "config": {
            "profile": "mira", "engine": "codex", "folder": "/tmp/project", "task": "Build it.",
            "permission": "auto"}},
        {"ref": "ok", "kind": "ask", "config": {"question": "Keep {{build}}?"}},
    ]


def send_steps(*, ask: bool = False) -> list[dict[str, Any]]:
    """when → read (agent) or ok (ask) → tell (send to the owner's devices)."""
    middle: dict[str, Any] = (
        {"ref": "ok", "kind": "ask", "config": {"question": "Send it?"}}
        if ask
        else {"ref": "read", "kind": "agent", "config": {"profile": "mira", "task": "Read my mail."}}
    )
    tell: dict[str, Any] = {"ref": "tell", "kind": "send", "config": {"target": {"kind": "devices"}, "text": "Done."}}
    if ask:
        tell["port"] = "approve"
    return [{"ref": "start", "kind": "when", "config": {}}, middle, tell]


async def refused(call: Any) -> ProfileHostError:
    with pytest.raises(ProfileHostError) as caught:
        await call
    return caught.value


async def until(predicate: Callable[[], Any], *, timeout: float = 3.0) -> Any:
    deadline = asyncio.get_running_loop().time() + timeout
    while True:
        value = predicate()
        if value:
            return value
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the condition")
        await asyncio.sleep(0.01)


async def run_status(service: WorkflowService, run_id: str, *statuses: str) -> dict[str, Any]:
    async def read() -> dict[str, Any]:
        return (await service.dispatch("profiles.workflows.runs.get", {"runId": run_id}))["run"]

    deadline = asyncio.get_running_loop().time() + 3.0
    while True:
        view = await read()
        if view["status"] in statuses:
            return view
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError(f"run is {view['status']}, not {statuses}")
        await asyncio.sleep(0.01)


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


async def create(service: WorkflowService, *, by: str = "owner", **params: Any) -> dict[str, Any]:
    params.setdefault("name", "Morning mail")
    if "graph" not in params:
        params.setdefault("steps", line_steps())
    return (await service.dispatch("profiles.workflows.create", params, by=by))["workflow"]


# ── the surface ─────────────────────────────────────────────────────


def test_methods_and_capabilities_name_every_call_and_the_event(host: Host) -> None:
    assert "profiles.workflows.runs.file" in WORKFLOW_METHODS
    assert len(set(WORKFLOW_METHODS)) == len(WORKFLOW_METHODS) == 22
    assert "profiles.workflows.templates" in WORKFLOW_METHODS
    service = host.service()
    assert service.methods == WORKFLOW_METHODS
    capabilities = WorkflowService.capabilities()
    assert capabilities["version"] == 1
    assert capabilities["methods"] == list(WORKFLOW_METHODS)
    assert capabilities["events"] == [WORKFLOW_EVENT] == ["profile.workflow"]
    assert "DISABLED" in capabilities["errorCodes"]
    assert capabilities["starts"] == ["message", "email", "webhook", "github"]
    assert capabilities["sendEmail"] is True


CHANGING = ("create", "edit", "delete", "run", "retry", "versions.restore", "chat", "sources", "hook")


async def test_while_disabled_only_the_calls_that_change_or_start_answer_disabled(host: Host) -> None:
    host.enabled = False
    service = host.service()
    await service.start()
    params = {"id": "x", "runId": "x", "nodeId": "x", "waitId": "x", "choice": "approve",
              "path": "/x", "name": "x", "steps": line_steps(), "baseRevision": 1, "revision": 1}
    for method in WORKFLOW_METHODS:
        if method.startswith("profiles.workflows.settings."):
            continue
        if method.removeprefix("profiles.workflows.") in CHANGING:
            error = await refused(service.dispatch(method, dict(params)))
            assert error.code == "DISABLED", method
            assert "turned off" in error.message
        elif method == "profiles.workflows.list":
            assert await service.dispatch(method, {}) == {"workflows": []}
        elif method == "profiles.workflows.runs.list":
            assert await service.dispatch(method, dict(params)) == {"runs": []}
        elif method == "profiles.workflows.templates":
            # Reading what to start from works while off; making the flow does not.
            assert len((await service.dispatch(method, {}))["templates"]) == 6
        else:
            # Read, stop and answer work while off: here they find nothing.
            error = await refused(service.dispatch(method, dict(params)))
            assert error.code == "NOT_FOUND", method
    assert await service.dispatch("profiles.workflows.settings.get", {}) == {"enabled": False}
    assert await service.dispatch("profiles.workflows.settings.set", {"enabled": True}) == {"enabled": True}
    assert host.enabled is True
    assert await service.dispatch("profiles.workflows.list", {}) == {"workflows": []}
    error = await refused(service.dispatch("profiles.workflows.settings.set", {"enabled": "yes"}))
    assert error.code == "INVALID"
    await service.shutdown()


async def test_an_unknown_method_or_caller_is_refused(host: Host) -> None:
    service = host.service()
    error = await refused(service.dispatch("profiles.workflows.nope", {}))
    assert error.code == "METHOD_NOT_ALLOWED"
    error = await refused(service.dispatch("profiles.workflows.list", {}, by="stranger"))
    assert error.code == "INVALID"
    error = await refused(service.dispatch("profiles.workflows.list", "not an object"))  # type: ignore[arg-type]
    assert error.code == "INVALID"
    await service.shutdown()


# ── create, edit, delete ────────────────────────────────────────────


async def test_create_from_steps_returns_the_full_view_and_announces_it(host: Host) -> None:
    service = host.service()
    view = await create(service)
    assert view["state"] == "draft" and view["revision"] == 1 and view["name"] == "Morning mail"
    assert [(n["ref"], n["col"], n["row"]) for n in view["nodes"]] == [("start", 0, 0), ("read", 1, 0), ("ok", 2, 0)]
    assert view["problems"] == [] and view["lastRun"] is None and view["liveRun"] is None
    assert view["triggers"] == [{"nodeId": view["nodes"][0]["id"], "kind": "manual", "nextRunAt": None}]
    assert host.events[-1] == {"type": "updated", "workflowId": view["id"], "by": "owner", "workflow": view}
    assert (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"] == view
    assert (await service.dispatch("profiles.workflows.list", {}))["workflows"] == [view]
    await service.shutdown()


async def test_create_by_the_agent_is_a_draft(host: Host) -> None:
    service = host.service()
    view = await create(service, by="agent", state="on")
    assert view["state"] == "draft"
    assert host.scheduled() == []
    await service.shutdown()


async def test_templates_come_in_the_asked_language_and_each_makes_a_draft(host: Host) -> None:
    service = host.service()
    listed = (await service.dispatch(
        "profiles.workflows.templates", {"locale": "tr", "timeZone": "Europe/Istanbul"}))["templates"]
    assert [item["id"] for item in listed] == [
        "morning-brief", "important-mail", "chat-summary", "github-issues", "web-form", "weekly-review"]
    brief = listed[0]
    assert brief["name"] == "Sabah özeti"
    assert brief["needs"] == ["calendar", "gmail"]
    assert brief["graph"]["nodes"][0]["config"]["schedule"]["tz"] == "Europe/Istanbul"
    for item in listed:
        made = await create(service, name=item["name"], graph=item["graph"], requestId=f"t-{item['id']}")
        assert made["state"] == "draft"
        assert [node["ref"] for node in made["nodes"]] == [node["ref"] for node in item["graph"]["nodes"]]
    by_agent = await service.dispatch("profiles.workflows.templates", {"locale": "en"}, by="agent")
    assert by_agent["templates"][0]["name"] == "Morning brief"


async def test_templates_refuse_a_zone_that_is_not_one(host: Host) -> None:
    service = host.service()
    error = await refused(service.dispatch("profiles.workflows.templates", {"timeZone": "Mars/Olympus"}))
    assert error.code == "INVALID"
    assert "Mars/Olympus" in error.message
    error = await refused(service.dispatch("profiles.workflows.templates", {"locale": 5}))
    assert error.code == "INVALID"


async def test_create_takes_a_graph_or_steps_never_both_or_neither(host: Host) -> None:
    service = host.service()
    graph = {"formatVersion": 1, "nodes": [{"id": "a", "ref": "start", "kind": "when", "config": {}}], "edges": []}
    view = await create(service, graph=graph)
    assert [n["id"] for n in view["nodes"]] == ["a"]
    for params in ({"name": "x"}, {"name": "x", "graph": graph, "steps": line_steps()}):
        error = await refused(service.dispatch("profiles.workflows.create", params))
        assert error.code == "INVALID"
    error = await refused(service.dispatch("profiles.workflows.create", {"name": " ", "steps": line_steps()}))
    assert error.code == "INVALID"
    bad = await refused(service.dispatch("profiles.workflows.create", {"name": "x", "graph": {"formatVersion": 2}}))
    assert bad.code == "FORMAT_NEWER"
    bad = await refused(service.dispatch("profiles.workflows.create", {"name": "x", "steps": [{"ref": "a"}]}))
    assert bad.code not in ("INTERNAL", "") and bad.message
    await service.shutdown()


async def test_a_graph_with_bare_choices_gets_short_choice_ids(host: Host) -> None:
    service = host.service()
    graph = {
        "formatVersion": 1,
        "nodes": [
            {"id": "a", "ref": "start", "kind": "when", "config": {}},
            {"id": "b", "ref": "ask", "kind": "ask", "config": {"question": "Send?", "choices": ["Yes, send it", "Not now"]}},
        ],
        "edges": [{"id": "e1", "from": "a", "to": "b"}],
    }
    view = await create(service, graph=graph)
    ask = next(n for n in view["nodes"] if n["id"] == "b")
    assert [c["id"] for c in ask["config"]["choices"]] == ["yes-send-it", "not-now"]
    assert [c["label"] for c in ask["config"]["choices"]] == ["Yes, send it", "Not now"]
    assert not [p for p in view["problems"] if p["code"] == "CHOICES_INVALID"]
    await service.shutdown()


async def test_an_agents_edit_says_which_conversation_it_came_from(host: Host) -> None:
    service = host.service()
    view = await create(service)
    edit = {"id": view["id"], "name": "Evening mail", "session": "web:0f3c"}
    await service.dispatch("profiles.workflows.edit", {**edit, "baseRevision": 1}, by="agent")
    assert (host.events[-1]["by"], host.events[-1]["bySession"]) == ("agent", "web:0f3c")
    # Not a key: nothing is claimed, and the edit still goes through.
    for odd in (7, "x" * 300):
        base = host.events[-1]["workflow"]["revision"]
        await service.dispatch("profiles.workflows.edit", {**edit, "baseRevision": base, "session": odd}, by="agent")
        assert host.events[-1]["bySession"] == ""
    # The owner's own edit comes from no conversation, whatever it says.
    base = host.events[-1]["workflow"]["revision"]
    await service.dispatch("profiles.workflows.edit", {**edit, "baseRevision": base})
    assert host.events[-1]["by"] == "owner" and "bySession" not in host.events[-1]
    await service.shutdown()


async def test_the_agents_edit_of_a_flow_that_is_on_makes_it_a_draft_again(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))["workflow"]
    assert view["state"] == "on" and len(host.scheduled()) == 1
    result = await service.dispatch(
        "profiles.workflows.edit",
        {"id": view["id"], "baseRevision": view["revision"], "name": "Evening mail"},
        by="agent",
    )
    assert result["workflow"]["state"] == "draft"
    assert result["workflow"]["name"] == "Evening mail"
    assert "owner" in result["next"] and "turn" in result["next"]
    assert host.scheduled() == []
    assert host.events[-1] == {
        "type": "updated", "workflowId": view["id"], "by": "agent", "bySession": "", "workflow": result["workflow"],
    }
    # The agent never sets the state.
    error = await refused(service.dispatch(
        "profiles.workflows.edit",
        {"id": view["id"], "baseRevision": result["workflow"]["revision"], "state": "on"},
        by="agent",
    ))
    assert error.code == "NOT_ALLOWED"
    await service.shutdown()


async def test_a_stale_edit_answers_conflict_with_the_current_revision(host: Host) -> None:
    service = host.service()
    view = await create(service)
    await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "name": "Two"})
    error = await refused(service.dispatch(
        "profiles.workflows.edit",
        {"id": view["id"], "baseRevision": 1, "ops": [{"op": "update", "step": "read", "name": "Late"}]},
    ))
    assert error.code == "CONFLICT"
    assert isinstance(error, WorkflowError) and error.details["currentRevision"] == 2
    assert "revision 2" in error.message
    current = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert current["revision"] == 2 and current["nodes"][1]["name"] == "Read mail"
    await service.shutdown()


async def test_edit_applies_ops_by_ref(host: Host) -> None:
    service = host.service()
    view = await create(service)
    result = await service.dispatch(
        "profiles.workflows.edit",
        {"id": view["id"], "baseRevision": 1, "ops": [{"op": "update", "step": "read", "config": {"task": "Read twice."}}]},
    )
    assert result["workflow"]["nodes"][1]["config"]["task"] == "Read twice."
    assert "next" not in result
    error = await refused(service.dispatch(
        "profiles.workflows.edit", {"id": view["id"], "baseRevision": 2, "ops": [{"op": "remove", "step": "ghost"}]},
    ))
    assert error.code == "INVALID_FLOW"
    assert isinstance(error, WorkflowError) and error.details["reason"] == "STEP_UNKNOWN"
    error = await refused(service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 2}))
    assert error.code == "INVALID"
    error = await refused(service.dispatch("profiles.workflows.edit", {"id": "ghost", "baseRevision": 1, "name": "x"}))
    assert error.code == "NOT_FOUND"
    await service.shutdown()


async def test_turning_on_a_flow_with_an_error_answers_not_runnable_and_leaves_it_a_draft(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(profile="ghost", schedule=CRON_9))
    assert [p["code"] for p in view["problems"]] == ["AGENT_MISSING"]
    error = await refused(service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))
    assert error.code == "NOT_RUNNABLE"
    assert "no longer exists" in error.message
    assert isinstance(error, WorkflowError) and error.details["problems"][0]["code"] == "AGENT_MISSING"
    current = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert current["state"] == "draft" and current["revision"] == 1
    assert host.jobs() == []
    # Created on straight away: refused the same way, nothing saved.
    error = await refused(service.dispatch(
        "profiles.workflows.create", {"name": "x", "steps": line_steps(profile="ghost"), "state": "on"},
    ))
    assert error.code == "NOT_RUNNABLE"
    assert len((await service.dispatch("profiles.workflows.list", {}))["workflows"]) == 1
    await service.shutdown()


async def test_turning_on_syncs_the_schedule_and_turning_off_takes_it_away(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    assert host.jobs() == []
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))["workflow"]
    [job] = host.scheduled()
    assert job.payload.kind == "workflow" and job.payload.workflow_id == view["id"]
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 2, "state": "paused"}))["workflow"]
    assert host.scheduled() == []
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 3, "state": "on"}))["workflow"]
    assert [j.id for j in host.scheduled()] == [job.id]
    await service.dispatch("profiles.workflows.delete", {"id": view["id"]})
    assert host.jobs() == []
    await service.shutdown()


async def test_switching_the_feature_off_stops_schedules_but_keeps_flows_and_runs(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"})
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    [job] = host.scheduled()
    assert await service.dispatch("profiles.workflows.settings.set", {"enabled": False}) == {"enabled": False}
    assert host.scheduled() == []
    [off] = (await service.dispatch("profiles.workflows.list", {}))["workflows"]
    assert off["state"] == "on" and off["triggers"][0]["nextRunAt"] is None
    assert off["liveRun"]["id"] == run["id"]
    await service.dispatch("profiles.workflows.settings.set", {"enabled": True})
    assert [j.id for j in host.scheduled()] == [job.id]
    listed = (await service.dispatch("profiles.workflows.list", {}))["workflows"]
    assert [w["id"] for w in listed] == [view["id"]] and listed[0]["state"] == "on"
    assert (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["status"] == "waiting"
    await service.shutdown()


async def test_delete_announces_it_and_drops_its_runs(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    assert await service.dispatch("profiles.workflows.delete", {"id": view["id"]}) == {"deleted": True}
    assert host.events[-1] == {
        "type": "updated", "workflowId": view["id"], "by": "owner", "deleted": True,
        "sessionKey": f"web:flow-{view['id']}",
    }
    # Its open run was stopped first, and said so before the flow went.
    stopped = host.events[-2]
    assert stopped["type"] == "run" and stopped["runId"] == run["id"] and stopped["run"]["status"] == "stopped"
    assert (await refused(service.dispatch("profiles.workflows.get", {"id": view["id"]}))).code == "NOT_FOUND"
    assert (await refused(service.dispatch("profiles.workflows.delete", {"id": view["id"]}))).code == "NOT_FOUND"
    # Its runs go with it: what they read (a mail's text, say) is seen nowhere any more.
    runs = (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"]
    assert runs == []
    await service.shutdown()


# ── the canvas: places, marks, half-made steps ─────────────────────


NOTE = {"id": "m1", "kind": "note", "x": 10.0, "y": -80.0, "text": "Ask Ayşe first"}
GHOST = {"op": "update", "step": "read", "config": {"profile": "ghost"}}


async def edit(service: WorkflowService, view: dict[str, Any], *, by: str = "owner", **change: Any) -> dict[str, Any]:
    return await service.dispatch(
        "profiles.workflows.edit", {"id": view["id"], "baseRevision": view["revision"], **change}, by=by)


async def turned_on(service: WorkflowService) -> dict[str, Any]:
    view = await create(service, steps=line_steps(schedule=CRON_9))
    return (await edit(service, view, state="on"))["workflow"]


async def test_every_view_carries_points_marks_and_the_content_revision(host: Host) -> None:
    service = host.service()
    view = await create(service)
    assert [node["at"] for node in view["nodes"]] == [{"x": 292 * col, "y": 0} for col in range(3)]
    assert view["marks"] == [] and view["contentRevision"] == 1
    moved = (await edit(service, view, ops=[
        {"op": "move", "step": "read", "x": 400.0, "y": 64.0}, {"op": "mark.put", "mark": NOTE},
    ]))["workflow"]
    assert moved["revision"] == 2 and moved["contentRevision"] == 1
    assert moved["nodes"][1]["at"] == {"x": 400.0, "y": 64.0}
    assert moved["marks"] == [NOTE]
    assert host.events[-1]["workflow"] == moved
    assert (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"] == moved
    assert (await service.dispatch("profiles.workflows.list", {}))["workflows"] == [moved]
    changed = (await edit(service, moved, ops=[{"op": "update", "step": "read", "config": {"task": "Twice."}}]))["workflow"]
    assert changed["contentRevision"] == changed["revision"] == 3
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    flow = [e for e in host.events if e["type"] in ("run", "step")][-1]["workflow"]
    assert flow["marks"] == [NOTE] and flow["contentRevision"] == 3 and all("at" in n for n in flow["nodes"])
    await service.shutdown()


async def test_the_agents_edit_leaves_the_owners_places_and_marks(host: Host) -> None:
    service = host.service()
    view = await create(service)
    view = (await edit(service, view, ops=[
        {"op": "move", "step": "read", "x": 400.0, "y": 64.0}, {"op": "mark.put", "mark": NOTE},
    ]))["workflow"]
    after = (await edit(service, view, by="agent", ops=[
        {"op": "update", "step": "read", "config": {"task": "Read it twice."}},
        {"op": "add", "ref": "more", "kind": "agent", "config": {"profile": "mira", "task": "Sum up."}, "after": "read"},
    ]))["workflow"]
    assert after["marks"] == [NOTE]
    read = after["nodes"][1]
    assert (read["x"], read["y"], read["at"]) == (400.0, 64.0, {"x": 400.0, "y": 64.0})
    assert [n["ref"] for n in after["nodes"] if "x" in n] == ["read"]
    for op in ({"op": "move", "step": "read", "x": 0, "y": 0}, {"op": "mark.remove", "mark": "m1"},
               {"op": "mark.put", "mark": {**NOTE, "text": "x"}}, {"op": "arrange"}):
        error = await refused(edit(service, after, by="agent", ops=[op]))
        assert error.code == "INVALID_FLOW", op
    await service.shutdown()


async def test_a_flow_that_is_full_says_which_limit_it_met_by_its_code(host: Host) -> None:
    """The wire carries the code and not ``details``: an app could only say that the change was not saved."""
    service = host.service()
    view = await create(service)
    words = "x" * (60 * 1024)
    steps = [{"op": "add", "kind": "send", "config": {"target": {"kind": "devices"}}}] * 100
    large = [{**steps[0], "config": {"target": {"kind": "devices"}, "text": words}}] * 18
    marks = [{"op": "mark.put", "mark": {**NOTE, "id": f"m{i}"}} for i in range(501)]
    for code, ops in {
        "TOO_MANY_NODES": steps,
        "GRAPH_TOO_LARGE": large,
        "TOO_MANY_OPS": marks,
        "TASK_TOO_LONG": [{"op": "update", "step": "read", "config": {"task": words * 2}}],
    }.items():
        error = await refused(edit(service, view, ops=ops))
        assert error.code == code and error.code in WORKFLOW_ERROR_CODES
        assert isinstance(error, WorkflowError) and error.details["reason"] == code
    for start in (0, 200):
        view = (await edit(service, view, ops=marks[start:start + 200]))["workflow"]
    error = await refused(edit(service, view, ops=marks[400:]))
    assert error.code == "TOO_MANY_MARKS" and error.code in WORKFLOW_ERROR_CODES
    await service.shutdown()


async def test_a_half_made_step_on_a_flow_that_is_on_is_kept_and_makes_it_a_draft(host: Host) -> None:
    service = host.service()
    view = await turned_on(service)
    assert len(host.scheduled()) == 1
    result = await edit(service, view, ops=[GHOST], ifBlocked="draft")
    saved = result["workflow"]
    assert result["drafted"] is True and "next" not in result
    assert saved["state"] == "draft" and saved["revision"] == view["revision"] + 1
    assert saved["nodes"][1]["config"]["profile"] == "ghost"
    assert saved["problems"][0]["code"] == "AGENT_MISSING"
    assert host.scheduled() == []
    assert host.events[-1] == {"type": "updated", "workflowId": view["id"], "by": "owner", "workflow": saved}
    # A draft stays one, and nothing was turned back: no word of it.
    again = await edit(service, saved, ops=[{"op": "update", "step": "read", "name": "Mail"}], ifBlocked="draft")
    assert again["workflow"]["state"] == "draft" and "drafted" not in again
    await service.shutdown()


async def test_an_edit_that_still_runs_leaves_the_flow_on(host: Host) -> None:
    service = host.service()
    view = await turned_on(service)
    result = await edit(service, view, ops=[{"op": "update", "step": "read", "config": {"task": "Twice."}}],
                        ifBlocked="draft")
    assert result["workflow"]["state"] == "on" and "drafted" not in result
    assert len(host.scheduled()) == 1
    await service.shutdown()


async def test_without_if_blocked_or_with_state_on_a_broken_result_is_refused(host: Host) -> None:
    service = host.service()
    view = await turned_on(service)
    for change in ({"ops": [GHOST]}, {"ops": [GHOST], "state": "on", "ifBlocked": "draft"}):
        error = await refused(edit(service, view, **change))
        assert error.code == "NOT_RUNNABLE"
    broken = await create(service, steps=line_steps(profile="ghost"))
    assert (await refused(edit(service, broken, state="on", ifBlocked="draft"))).code == "NOT_RUNNABLE"
    current = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert current == view
    await service.shutdown()


async def test_if_blocked_is_the_owners_and_says_only_draft(host: Host) -> None:
    service = host.service()
    view = await turned_on(service)
    rename = [{"op": "update", "step": "read", "name": "Mail"}]
    for value in ("keep", "on", "", True, {}):
        assert (await refused(edit(service, view, ops=rename, ifBlocked=value))).code == "INVALID", value
    assert (await refused(edit(service, view, by="agent", ops=rename, ifBlocked="draft"))).code == "NOT_ALLOWED"
    await service.shutdown()


async def test_a_new_step_never_gets_the_id_of_a_step_of_the_newest_run(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    last = view["nodes"][-1]["id"]
    view = (await edit(service, view, ops=[{"op": "remove", "step": "ok"}]))["workflow"]
    view = (await edit(service, view, by="agent", ops=[
        {"op": "add", "ref": "again", "kind": "ask", "config": {"question": "Sure?"}}]))["workflow"]
    assert last not in [node["id"] for node in view["nodes"]]
    # The one the owner takes back keeps its own id, and its outcome with it.
    view = (await edit(service, view, ops=[
        {"op": "add", "id": last, "ref": "ok", "kind": "ask", "config": {"question": "Send {{read}}?"}}]))["workflow"]
    assert last in [node["id"] for node in view["nodes"]]
    await service.shutdown()


async def test_the_live_runs_steps_count_when_a_newer_run_was_skipped(host: Host) -> None:
    service = host.service()
    view = await turned_on(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    last, start = view["nodes"][-1]["id"], view["nodes"][0]["id"]
    view = (await edit(service, view, ops=[{"op": "remove", "step": "ok"}]))["workflow"]
    await service.fire(view["id"], start)
    newest = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert newest["lastRun"]["status"] == "skipped" and newest["liveRun"]["id"] == run["id"]
    view = (await edit(service, newest, ops=[
        {"op": "add", "ref": "again", "kind": "ask", "config": {"question": "Sure?"}}]))["workflow"]
    assert last not in [node["id"] for node in view["nodes"]]
    await service.shutdown()


# ── versions ────────────────────────────────────────────────────────


class Clock:
    """Stands still until a test moves it."""

    def __init__(self) -> None:
        self.now = 1_000_000.0

    def __call__(self) -> float:
        return self.now


async def versions(service: WorkflowService, view: dict[str, Any], **how: Any) -> list[dict[str, Any]]:
    return (await service.dispatch("profiles.workflows.versions.list", {"id": view["id"]}, **how))["versions"]


async def restore(service: WorkflowService, view: dict[str, Any], revision: int, **how: Any) -> dict[str, Any]:
    return await service.dispatch(
        "profiles.workflows.versions.restore",
        {"id": view["id"], "revision": revision, "baseRevision": view["revision"]}, **how)


async def test_earlier_versions_are_listed_shown_and_brought_back(host: Host) -> None:
    clock = Clock()
    service = host.service(now=clock)
    first = await create(service)
    assert await versions(service, first) == []
    marked = (await edit(service, first, ops=[
        {"op": "move", "step": "read", "x": 400.0, "y": 64.0}, {"op": "mark.put", "mark": NOTE}]))["workflow"]
    clock.now += 3600
    second = (await edit(service, marked, by="agent", name="Evening mail", ops=[{"op": "remove", "step": "ok"}]))["workflow"]
    clock.now += 3600
    third = (await edit(service, second, ops=[{"op": "update", "step": "read", "config": {"task": "Twice."}}]))["workflow"]
    run = (await service.dispatch("profiles.workflows.run", {"id": first["id"]}))["run"]
    await run_status(service, run["id"], "done")

    assert await versions(service, third) == [
        {"revision": 3, "name": "Evening mail", "at": 1_003_600.0, "by": "agent", "steps": 2},
        {"revision": 2, "name": "Morning mail", "at": 1_000_000.0, "by": "owner", "steps": 3},
    ]
    shown = (await service.dispatch("profiles.workflows.versions.get", {"id": first["id"], "revision": 2}))["workflow"]
    assert shown == {**marked, "contentRevision": 2, "problems": [], "lastRun": None, "liveRun": None}
    assert shown["nodes"][1]["at"] == {"x": 400.0, "y": 64.0} and shown["marks"] == [NOTE]

    events = len(host.events)
    result = await restore(service, third, 2)
    back = result["workflow"]
    assert "drafted" not in result
    assert back["revision"] == back["contentRevision"] == 5 and back["name"] == "Morning mail"
    for key in ("nodes", "edges", "marks", "triggers"):
        assert back[key] == shown[key], key
    assert back["lastRun"]["id"] == run["id"]
    assert host.events[events:] == [{"type": "updated", "workflowId": first["id"], "by": "owner", "workflow": back}]
    assert [v["revision"] for v in await versions(service, back)] == [4, 3, 2]
    # The flow it replaces was saved this very moment, inside a burst, and is
    # kept all the same: going back can always be gone back on.
    again = (await restore(service, back, 4))["workflow"]
    assert again["nodes"] == third["nodes"] and again["name"] == "Evening mail"
    assert [v["revision"] for v in await versions(service, again)] == [5, 4, 3, 2]
    await service.shutdown()


@pytest.mark.parametrize("schedule", [
    {"kind": "cron", "expr": "0 9 * * *"}, {"kind": "at", "at": "2030-01-05T09:00"},
])
async def test_a_schedule_without_a_time_zone_gets_the_owners(host: Host, schedule: dict[str, Any]) -> None:
    """On a cloud computer nine o'clock is not the owner's."""
    service = host.service(owner_zone=lambda: "Asia/Tokyo")
    view = await create(service, by="agent", steps=line_steps(schedule=schedule))
    start = view["nodes"][0]
    assert start["config"]["schedule"] == {**schedule, "tz": "Asia/Tokyo"}
    # One that names its own keeps it, on an edit too.
    kept = await edit(service, view, ops=[{"op": "update", "step": start["ref"], "config": {"schedule": CRON_9}}])
    assert kept["workflow"]["nodes"][0]["config"]["schedule"]["tz"] == "Europe/Istanbul"
    await service.shutdown()


async def test_the_open_questions_are_looked_at_in_the_background(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    from flowly.workflows import service as service_module

    monkeypatch.setattr(service_module, "_WAITS_LOOK_SECONDS", 0.01)
    service = host.service()
    await service.start()
    looked = asyncio.Event()

    async def look() -> None:
        looked.set()

    service._engine.look_at_waits = look  # type: ignore[method-assign,union-attr]
    await asyncio.wait_for(looked.wait(), 2)
    await service.shutdown()
    assert service._waits_task.done()  # type: ignore[union-attr]


async def test_a_deleted_flows_step_conversations_are_deleted_with_it(host: Host) -> None:
    swept: list[set[str]] = []
    service = host.service(forget_sessions=lambda run_ids: swept.append(run_ids()))
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    await until(lambda: len(swept) == 1)  # on start
    await service.dispatch("profiles.workflows.delete", {"id": view["id"]})
    await until(lambda: len(swept) == 2)
    assert run["id"] not in swept[-1]
    await service.shutdown()


async def test_a_step_at_work_keeps_a_cloud_computer_up_and_a_question_does_not(host: Host) -> None:
    from flowly.power.monitor import workflow_running

    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    gateway = SimpleNamespace(profile_host=SimpleNamespace(workflows=service))
    assert workflow_running(gateway) is False and workflow_running(SimpleNamespace()) is False
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await runner.began("n2").wait()
    assert workflow_running(gateway) is True
    runner.gate("n2").set()
    await run_status(service, run["id"], "waiting")
    await until(lambda: workflow_running(gateway) is False)
    await service.shutdown()


async def test_an_agent_tries_only_its_own_steps_until_the_owner_turns_the_flow_on(host: Host) -> None:
    """A step reads what its agent can: a trial would hand another agent's files to the one that asks."""
    service = host.service()
    view = await create(service, by="agent", steps=line_steps(profile="mira"))
    run = {"id": view["id"], "mode": "trial"}

    async def asked_by(agent: str, **more: Any) -> Any:
        return await service.dispatch("profiles.workflows.run", {**run, **more}, by="agent", agent=agent)

    for agent in ("ozan", ""):  # "": an agent that is not known is no one's
        error = await refused(asked_by(agent))
        assert error.code == "NOT_ALLOWED" and "mira" in error.message
        assert (await refused(asked_by(agent, **{"from": view["nodes"][1]["id"], "only": True}))).code == "NOT_ALLOWED"
    assert (await asked_by("mira"))["run"]["mode"] == "trial"
    await service.shutdown()


async def test_a_flow_the_owner_turned_on_may_be_run_by_any_agent(host: Host) -> None:
    service = host.service()
    view = await create(service, by="agent", steps=line_steps(profile="mira"))
    await edit(service, view, state="on")
    started = await service.dispatch("profiles.workflows.run", {"id": view["id"]}, by="agent", agent="ozan")
    assert started["run"]["mode"] == "live"
    await service.shutdown()


async def test_each_request_of_the_owner_to_the_agent_can_be_taken_back(host: Host) -> None:
    clock = Clock()
    service = host.service(now=clock)
    view = await create(service, by="agent")

    async def task(text: str, **extra: Any) -> None:
        nonlocal view
        clock.now += 10
        ops = [{"op": "update", "step": "read", "config": {"task": text}}]
        view = (await edit(service, view, by="agent", ops=ops, **extra))["workflow"]

    await task("First ask.", keepPrevious=True)
    await task("First ask, finished.")
    await task("Second ask, seconds later.", keepPrevious=True)
    assert [version["revision"] for version in await versions(service, view)] == [3, 1]


async def test_a_restored_version_that_cannot_run_makes_a_flow_that_is_on_a_draft(host: Host) -> None:
    clock = Clock()
    service = host.service(now=clock)
    view = await create(service, steps=line_steps(profile="ghost", schedule=CRON_9))
    clock.now += 3600
    view = (await edit(service, view, ops=[{"op": "update", "step": "read", "config": {"profile": "mira"}}]))["workflow"]
    clock.now += 3600
    view = (await edit(service, view, ops=[{"op": "update", "step": "read", "config": {"task": "Twice."}}]))["workflow"]
    view = (await edit(service, view, state="on"))["workflow"]
    kept = await restore(service, view, 2)
    assert kept["workflow"]["state"] == "on" and "drafted" not in kept and len(host.scheduled()) == 1
    result = await restore(service, kept["workflow"], 1)
    assert result["drafted"] is True and result["workflow"]["state"] == "draft"
    assert host.scheduled() == []
    await service.shutdown()


async def test_versions_that_cannot_be_had_are_refused_by_code(host: Host) -> None:
    clock = Clock()
    service = host.service(now=clock)
    view = await create(service)
    clock.now += 3600
    view = (await edit(service, view, name="Two"))["workflow"]
    get, put = "profiles.workflows.versions.get", "profiles.workflows.versions.restore"
    for method in (get, put):
        here = {"id": view["id"], "baseRevision": 2}
        for bad in (None, 0, -1, "1", True, 1.0):
            assert (await refused(service.dispatch(method, {**here, "revision": bad}))).code == "INVALID", (method, bad)
        for gone in (2, 9, 2**70):
            assert (await refused(service.dispatch(method, {**here, "revision": gone}))).code == "NOT_FOUND", gone
        assert (await refused(service.dispatch(method, {**here, "id": "ghost", "revision": 1}))).code == "NOT_FOUND"
    assert (await refused(service.dispatch("profiles.workflows.versions.list", {"id": "ghost"}))).code == "NOT_FOUND"
    assert (await refused(service.dispatch(put, {"id": view["id"], "revision": 1}))).code == "INVALID"
    stale = await refused(service.dispatch(put, {"id": view["id"], "revision": 1, "baseRevision": 1}))
    assert stale.code == "CONFLICT" and isinstance(stale, WorkflowError) and stale.details["currentRevision"] == 2
    assert (await refused(restore(service, view, 1, by="agent"))).code == "NOT_ALLOWED"

    connection = sqlite3.connect(host.store_path)
    connection.execute("UPDATE versions SET graph_json = ?, format_version = 2",
                       (json.dumps({"formatVersion": 2, "nodes": [], "edges": []}),))
    connection.commit()
    connection.close()
    assert [v["revision"] for v in await versions(service, view)] == [1]
    for method in (get, put):
        error = await refused(service.dispatch(method, {"id": view["id"], "revision": 1, "baseRevision": 2}))
        assert error.code == "FORMAT_NEWER", method
    current = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert current == view
    await service.shutdown()


# ── runs ────────────────────────────────────────────────────────────


async def test_a_manual_run_says_who_started_it_and_events_carry_saved_views(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"], "mode": "trial"}))["run"]
    assert run["mode"] == "trial" and run["trigger"] == {"kind": "manual", "by": "owner"}
    waiting = await run_status(service, run["id"], "waiting")
    run_events = [e for e in host.events if e["type"] in ("run", "step") and e["runId"] == run["id"]]
    assert run_events and run_events[-1]["run"] == waiting
    assert run_events[-1]["workflowId"] == view["id"]
    by_agent = await create(service, name="Other")
    started = (await service.dispatch(
        "profiles.workflows.run", {"id": by_agent["id"], "mode": "trial"}, by="agent", agent="mira"))["run"]
    assert started["trigger"] == {"kind": "agent", "by": "agent"}
    assert (await refused(service.dispatch("profiles.workflows.run", {"id": view["id"], "mode": "dry"}))).code == "INVALID"
    assert (await refused(service.dispatch("profiles.workflows.run", {"id": view["id"]}))).code == "BUSY"
    await service.shutdown()


async def test_a_flow_with_an_error_is_not_run(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(profile="ghost"))
    error = await refused(service.dispatch("profiles.workflows.run", {"id": view["id"]}))
    assert error.code == "NOT_RUNNABLE" and "no longer exists" in error.message
    await service.shutdown()


async def test_an_ask_is_answered_once_and_the_run_finishes(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    waiting = await run_status(service, run["id"], "waiting")
    [wait] = waiting["waits"]
    assert wait["kind"] == "ask"
    done = (await service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "approve", "text": "fine"}))["run"]
    assert done["status"] == "done" and done["waits"] == []
    error = await refused(service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "reject"}))
    assert error.code == "ALREADY_ANSWERED"
    assert (await refused(service.dispatch("profiles.workflows.answer", {"waitId": "nope", "choice": "x"}))).code == "NOT_FOUND"
    await service.shutdown()


async def test_an_answer_after_the_run_ended_and_a_restart_is_already_answered(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    [wait] = (await run_status(service, run["id"], "waiting"))["waits"]
    await service.dispatch("profiles.workflows.stop", {"runId": run["id"]})
    await service.shutdown()

    again = host.service()
    await again.start()
    error = await refused(again.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "approve"}))
    assert error.code == "ALREADY_ANSWERED"
    await again.shutdown()


async def test_stop_and_retry_go_through_the_engine(host: Host) -> None:
    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(runner.began("n2").wait(), 3)
    stopped = (await service.dispatch("profiles.workflows.stop", {"runId": run["id"]}))["run"]
    assert stopped["status"] == "stopped"
    runner.block.clear()
    retried = (await service.dispatch("profiles.workflows.retry", {"runId": run["id"], "nodeId": "n2"}))["run"]
    assert retried["status"] in ("running", "waiting")
    await run_status(service, run["id"], "waiting")
    assert (await refused(service.dispatch("profiles.workflows.stop", {"runId": "nope"}))).code == "NOT_FOUND"
    await service.shutdown()


async def test_a_run_starts_at_a_step_alone_or_goes_on_from_it(host: Host) -> None:
    runner = FakeRunner()
    service = host.service(runner)
    view = await create(service)
    alone = (await service.dispatch("profiles.workflows.run", {"id": view["id"], "from": "n2", "only": True}))["run"]
    done = await run_status(service, alone["id"], "done")
    assert {step["nodeId"]: step["status"] for step in done["steps"]} == {
        "n1": "done", "n2": "done", "n3": "skipped"}
    assert done["trigger"] == {"kind": "manual", "by": "owner", "from": "n2", "only": True}

    onward = (await service.dispatch("profiles.workflows.run", {"id": view["id"], "from": "n3"}))["run"]
    waiting = await run_status(service, onward["id"], "waiting")
    assert waiting["trigger"]["reused"] == alone["id"]
    assert [call.node.id for call in runner.calls] == ["n2"]
    await service.dispatch("profiles.workflows.stop", {"runId": onward["id"]})

    for params, code in (
        ({"from": "n2", "nodeId": "n1"}, "INVALID"),
        ({"from": "n2", "values": {"text": "x", "fields": {}}}, "INVALID"),
        ({"from": "n2", "only": "yes"}, "INVALID"),
        ({"from": 7}, "INVALID"),
        ({"from": "ghost"}, "NOT_FOUND"),
        ({"from": "n1"}, "NOT_RUNNABLE"),
    ):
        assert (await refused(service.dispatch("profiles.workflows.run", {"id": view["id"], **params}))).code == code, params
    assert "NO_EARLIER_RESULT" in WORKFLOW_ERROR_CODES
    await service.shutdown()


async def test_runs_step_returns_the_full_output_while_runs_get_carries_previews(host: Host) -> None:
    long_text = "x" * 5_000
    runner = FakeRunner(outputs={"n2": StepOutput(text=long_text, fields={"urgent": True})})
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    got = await run_status(service, run["id"], "waiting")
    row = next(step for step in got["steps"] if step["nodeId"] == "n2")
    assert row["preview"] == long_text[:OUTPUT_PREVIEW_CHARS] and "output" not in row
    step = (await service.dispatch("profiles.workflows.runs.step", {"runId": run["id"], "nodeId": "n2"}))["step"]
    assert step["output"]["text"] == long_text and step["output"]["fields"] == {"urgent": True}
    assert step["attempt"] == 1 and "input" in step
    first = (await service.dispatch("profiles.workflows.runs.step", {"runId": run["id"], "nodeId": "n2", "attempt": 1}))["step"]
    assert first == step
    for params in ({"runId": run["id"], "nodeId": "ghost"}, {"runId": run["id"], "nodeId": "n2", "attempt": 9}):
        assert (await refused(service.dispatch("profiles.workflows.runs.step", params))).code == "NOT_FOUND"
    assert (await refused(service.dispatch("profiles.workflows.runs.step", {"runId": run["id"], "nodeId": "n2", "attempt": 0}))).code == "INVALID"
    await service.shutdown()


async def test_runs_list_honours_its_limit(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[int] = []
    list_runs = WorkflowStore.list_runs

    def recording(self: WorkflowStore, workflow_id: str, limit: int = 20) -> list[Run]:
        asked.append(limit)
        return list_runs(self, workflow_id, limit)

    monkeypatch.setattr(WorkflowStore, "list_runs", recording)
    service = host.service()
    view = await create(service)
    store = WorkflowStore(host.store_path)
    graph = store.get_workflow(view["id"]).graph
    for index in range(25):
        store.create_run(Run(id=f"r{index}", workflow_id=view["id"], revision=1, graph=graph,
                             trigger={"kind": "manual"}, mode="live", status="done",
                             started_at=float(index), ended_at=float(index) + 1), [])
    runs = (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"]
    assert [r["id"] for r in runs] == [f"r{i}" for i in range(24, 4, -1)]
    assert runs[0]["steps"] == [] and runs[0]["status"] == "done"
    assert len((await service.dispatch("profiles.workflows.runs.list", {"id": view["id"], "limit": 3}))["runs"]) == 3
    asked.clear()
    assert len((await service.dispatch("profiles.workflows.runs.list", {"id": view["id"], "limit": 5000}))["runs"]) == 25
    assert asked == [200]  # at most 200 a call, whatever is asked
    for bad in (0, -1, "3", True, 2.5):
        error = await refused(service.dispatch("profiles.workflows.runs.list", {"id": view["id"], "limit": bad}))
        assert error.code == "INVALID", bad
    # The view of a flow names its newest run.
    assert (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]["lastRun"]["id"] == "r24"
    await service.shutdown()


# ── runs.file ───────────────────────────────────────────────────────


async def spilled(host: Host, runner: FakeRunner) -> tuple[WorkflowService, str, str, str]:
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "waiting")
    step = (await service.dispatch("profiles.workflows.runs.step", {"runId": run["id"], "nodeId": "n2"}))["step"]
    path = step["output"]["files"][-1]  # the spilled text comes after any file the step named
    return service, run["id"], path, step["output"]["text"]


async def test_runs_file_reads_a_window_of_a_spilled_output(host: Host) -> None:
    text = "".join(chr(ord("a") + i % 26) for i in range(MAX_OUTPUT_CHARS + 5_000))
    service, run_id, path, kept = await spilled(host, FakeRunner(outputs={"n2": StepOutput(text=text)}))
    assert kept.endswith(f"is in the file {path}]")
    whole = (await service.dispatch("profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": path}))["file"]
    assert whole["path"] == path and whole["size"] == len(text) and whole["offset"] == 0
    assert whole["eof"] is True and base64.b64decode(whole["data"]).decode() == text
    window = (await service.dispatch(
        "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "attempt": 1, "path": path, "offset": 10, "length": 5},
    ))["file"]
    assert base64.b64decode(window["data"]) == text[10:15].encode()
    assert window["length"] == 5 and window["offset"] == 10 and window["eof"] is False
    past = (await service.dispatch(
        "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": path, "offset": len(text) + 7},
    ))["file"]
    assert past["data"] == "" and past["length"] == 0 and past["eof"] is True
    for bad in ({"offset": -1}, {"offset": "0"}, {"length": 0}, {"length": True}, {"attempt": 0}):
        error = await refused(service.dispatch(
            "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": path, **bad},
        ))
        assert error.code == "INVALID", bad
    await service.shutdown()


async def test_runs_file_caps_one_read_at_one_mebibyte(host: Host) -> None:
    text = "y" * (MAX_FILE_WINDOW + 10)
    service, run_id, path, _kept = await spilled(host, FakeRunner(outputs={"n2": StepOutput(text=text)}))
    window = (await service.dispatch(
        "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": path, "length": 10 * MAX_FILE_WINDOW},
    ))["file"]
    assert window["length"] == MAX_FILE_WINDOW == 1024 * 1024 and window["eof"] is False
    await service.shutdown()


async def test_runs_file_refuses_any_path_the_step_did_not_name(host: Host, tmp_path: Path) -> None:
    outside = tmp_path / "secret.txt"
    outside.write_text("secret")
    service, run_id, path, _kept = await spilled(host, FakeRunner(outputs={
        "n2": StepOutput(text="z" * (MAX_OUTPUT_CHARS + 1), files=[str(outside)]),
    }))
    spill = Path(path).parent
    beside = spill / "beside.txt"
    beside.write_text("not this step's")
    escape = spill / "escape.txt"
    os.symlink(outside, escape)
    for candidate in (str(outside), str(beside), str(escape), path + "x", "relative.txt", ""):
        error = await refused(service.dispatch(
            "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": candidate},
        ))
        assert error.code in ("NOT_FOUND", "INVALID"), candidate
        assert "secret" not in error.message
    # A file named by the step but outside the step outputs folder is not served either.
    error = await refused(service.dispatch(
        "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": str(outside)},
    ))
    assert error.code == "NOT_FOUND"
    # A named file swapped for a link that leads out is not followed.
    target = Path(path)
    target.unlink()
    os.symlink(outside, target)
    error = await refused(service.dispatch(
        "profiles.workflows.runs.file", {"runId": run_id, "nodeId": "n2", "path": path},
    ))
    assert error.code == "NOT_FOUND"
    error = await refused(service.dispatch(
        "profiles.workflows.runs.file", {"runId": "ghost", "nodeId": "n2", "path": path},
    ))
    assert error.code == "NOT_FOUND"
    await service.shutdown()


# ── profile events of step turns ────────────────────────────────────


async def test_events_of_other_conversations_return_false(host: Host) -> None:
    runner = FakeRunner()
    service = host.service(runner)
    assert await service.handle_profile_event("mira", "chat", {"sessionKey": "desktop:profile-room:r:mira", "state": "final"}) is False
    assert await service.handle_profile_event("mira", "chat", {"sessionKey": "agent:main", "runId": "x"}) is False
    assert await service.handle_profile_event("mira", "chat", "not a dict") is False  # type: ignore[arg-type]
    # Every event still reaches the runners, which may know the run.
    assert [event for _p, event, _d in runner.events] == ["chat", "chat"]
    step_key = session_key("r1", "n2")
    assert await service.handle_profile_event("mira", "chat", {"sessionKey": step_key, "state": "delta"}) is True
    await service.shutdown()


async def test_a_run_a_runner_claims_is_claimed_but_subagent_events_are_never_withheld(host: Host) -> None:
    runner = FakeRunner(claims=True)
    service = host.service(runner)
    assert await service.handle_profile_event("mira", "chat", {"runId": "turn-1", "state": "final"}) is True
    payload = {"runId": "code-1", "parentSessionKey": session_key("r1", "n5"), "status": "ok"}
    assert await service.handle_profile_event("mira", "subagent.completed", payload) is False
    assert ("mira", "subagent.completed", payload) in runner.events
    stepped = {"runId": "code-1", "sessionKey": session_key("r1", "n5")}
    assert await service.handle_profile_event("mira", "subagent.updated", stepped) is False
    await service.shutdown()


async def test_an_approval_in_a_step_shows_as_a_wait_and_answering_it_resolves_on_that_agent(host: Host) -> None:
    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(runner.began("n2").wait(), 3)
    key = session_key(run["id"], "n2")
    claimed = await service.handle_profile_event(
        "mira", "exec.approval.requested", {"id": "ap-1", "command": "rm -rf build", "sessionKey": key},
    )
    assert claimed is True
    await service.drain()
    got = (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]
    [wait] = got["waits"]
    assert wait["kind"] == "approval" and wait["nodeId"] == "n2"
    assert "rm -rf build" in wait["question"]
    assert wait["choices"] == [dict(choice) for choice in APPROVAL_CHOICES]
    assert [c["id"] for c in wait["choices"]] == ["allow-once", "deny"]
    assert host.notices and host.notices[-1][0] == "waiting" and host.notices[-1][3] == "Morning mail"
    # The same request again changes nothing.
    await service.handle_profile_event("mira", "exec.approval.requested", {"id": "ap-1", "command": "rm -rf build", "sessionKey": key})
    await service.drain()
    assert len((await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"]) == 1

    answered = (await service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "allow-once"}))["run"]
    assert host.rpc.of("exec.approval.resolve") == [("mira", {"id": "ap-1", "decision": "allow-once"})]
    assert answered["waits"] == [] and answered["status"] == "running"
    error = await refused(service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "deny"}))
    assert error.code == "ALREADY_ANSWERED"
    assert len(host.rpc.of("exec.approval.resolve")) == 1
    runner.gate("n2").set()
    await run_status(service, run["id"], "waiting")
    await service.shutdown()


async def test_an_approval_closed_on_the_agent_closes_its_wait(host: Host) -> None:
    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(runner.began("n2").wait(), 3)
    key = session_key(run["id"], "n2")
    await service.handle_profile_event("mira", "exec.approval.requested", {"id": "ap-2", "command": "ls", "sessionKey": key})
    await service.handle_profile_event("mira", "exec.approval.closed", {"id": "ap-2", "reason": "timeout", "sessionKey": key})
    await service.drain()
    assert (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"] == []
    assert host.rpc.of("exec.approval.resolve") == []
    runner.gate("n2").set()
    await service.shutdown()


async def test_answering_an_approval_the_agent_forgot_closes_it_as_already_answered(host: Host) -> None:
    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(runner.began("n2").wait(), 3)
    key = session_key(run["id"], "n2")
    await service.handle_profile_event("mira", "exec.approval.requested", {"id": "ap-3", "command": "ls", "sessionKey": key})
    await service.drain()
    [wait] = (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"]
    host.rpc.answers["exec.approval.resolve"] = ProfileHostError("NOT_FOUND", "Approval not found or expired")
    error = await refused(service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "deny"}))
    assert error.code == "ALREADY_ANSWERED"
    assert (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"] == []
    # An agent that cannot be reached keeps the approval open to try again.
    await service.handle_profile_event("mira", "exec.approval.requested", {"id": "ap-4", "command": "ls", "sessionKey": key})
    await service.drain()
    [wait] = (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"]
    host.rpc.answers["exec.approval.resolve"] = ProfileHostError("PROFILE_OFFLINE", "gone", retryable=True)
    error = await refused(service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "deny"}))
    assert error.code == "AGENT_UNREACHABLE" and error.retryable is True
    assert len((await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"]) == 1
    error = await refused(service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "allow-always"}))
    assert error.code == "NOT_FOUND"
    runner.gate("n2").set()
    await service.shutdown()


async def test_an_approval_for_a_step_that_is_not_running_is_denied_on_the_agent(host: Host) -> None:
    service = host.service()
    key = session_key("ghostrun", "n2")
    assert await service.handle_profile_event("mira", "exec.approval.requested", {"id": "ap-9", "command": "ls", "sessionKey": key}) is True
    await service.drain()
    assert host.rpc.of("exec.approval.resolve") == [("mira", {"id": "ap-9", "decision": "deny"})]
    await service.shutdown()


async def test_an_approval_from_another_agent_never_opens_a_wait_on_the_step(host: Host) -> None:
    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(runner.began("n2").wait(), 3)
    key = session_key(run["id"], "n2")  # step n2 runs on "mira"
    await service.handle_profile_event("default", "exec.approval.requested", {"id": "ap-x", "command": "ls", "sessionKey": key})
    await service.drain()
    assert (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"] == []
    assert host.rpc.of("exec.approval.resolve") == [("default", {"id": "ap-x", "decision": "deny"})]
    runner.gate("n2").set()
    await service.shutdown()


async def test_a_question_inside_a_step_is_answered_at_once(host: Host) -> None:
    service = host.service()
    key = session_key("r1", "n2")
    assert await service.handle_profile_event("mira", "agent.clarify.requested", {"id": "q-1", "question": "Which?", "sessionKey": key}) is True
    await service.drain()
    [(profile, params)] = host.rpc.of("agent.clarify.resolve")
    assert profile == "mira" and params["id"] == "q-1" and params["answer"]
    await service.shutdown()


# ── start, fire, restart ────────────────────────────────────────────


async def test_start_resumes_and_syncs_only_when_enabled(host: Host) -> None:
    runner = FakeRunner(block=("n2",))
    service = host.service(runner)
    view = await create(service, steps=line_steps(schedule=CRON_9))
    await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"})
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(runner.began("n2").wait(), 3)
    await service.shutdown()  # the step stays running, tied, for the next start
    host.cron.remove_job(host.jobs()[0].id, purge=True)
    assert host.jobs() == []

    def step_status() -> str:
        _run, steps, _waits = WorkflowStore(host.store_path).get_run(run["id"])
        return max((s for s in steps if s.node_id == "n2"), key=lambda s: s.attempt).status

    host.enabled = False
    off = host.service()
    await off.start()
    await asyncio.sleep(0.2)  # long past what a reattach of the fake runner takes
    assert host.jobs() == []
    assert step_status() == "running"  # not resumed while the feature is off
    await off.shutdown()

    host.enabled = True
    on = host.service()
    await on.start()
    assert len(host.scheduled()) == 1
    # Resumed: the fake runner cannot follow a cut turn, so the owner is asked.
    await until(lambda: step_status() == "interrupted")  # reattach goes on in its own task
    [wait] = (await on.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]["waits"]
    assert wait["kind"] == "interrupted"
    await on.shutdown()


async def test_restart_follows_a_waiting_run(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    [wait] = (await run_status(service, run["id"], "waiting"))["waits"]
    await service.shutdown()
    again = host.service()
    await again.start()
    done = (await again.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "reject"}))["run"]
    assert done["status"] == "done"
    await again.shutdown()


async def test_fire_runs_an_on_flow_and_nothing_while_the_feature_is_off(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))["workflow"]
    trigger = view["nodes"][0]["id"]
    host.enabled = False
    await service.fire(view["id"], trigger)
    host.enabled = True
    assert (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"] == []
    await service.fire(view["id"], trigger)
    [run] = (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"]
    assert run["trigger"]["kind"] == "schedule"
    await service.fire("ghost", "n1")  # a stale job never raises
    await service.shutdown()


async def test_a_broken_listener_never_breaks_a_call(host: Host) -> None:
    async def broken(event: dict[str, Any]) -> None:
        raise RuntimeError("socket closed")

    host.on_event = broken  # type: ignore[method-assign]
    service = host.service()
    view = await create(service)
    assert view["state"] == "draft"
    await service.shutdown()


# ── review fixes: the wire additions ────────────────────────────────


async def test_the_view_names_the_live_run_beside_a_newer_skipped_last_run(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))["workflow"]
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    waiting = await run_status(service, run["id"], "waiting")
    await service.fire(view["id"], view["nodes"][0]["id"])  # still going: a skipped run
    got = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert got["lastRun"]["status"] == "skipped" and got["lastRun"]["id"] != run["id"]
    assert got["liveRun"] == waiting
    [wait] = waiting["waits"]
    await service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "approve"})
    got = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
    assert got["liveRun"] is None
    await service.shutdown()


async def test_every_run_event_carries_a_rising_seq_and_the_fresh_flow(host: Host) -> None:
    service = host.service()
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    [wait] = (await run_status(service, run["id"], "waiting"))["waits"]
    done = (await service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "approve"}))["run"]
    events = [e for e in host.events if e["type"] in ("run", "step") and e["runId"] == run["id"]]
    seqs = [e["run"]["seq"] for e in events]
    assert seqs == sorted(set(seqs)) and seqs[0] == 1, seqs  # strictly rising
    assert done["seq"] == seqs[-1]
    for event in events:
        flow = event["workflow"]
        assert flow["id"] == view["id"] and flow["revision"] == view["revision"]
        if event["run"]["status"] in ("running", "waiting"):
            assert flow["liveRun"] == event["run"]
        else:
            assert flow["liveRun"] is None
        assert flow["lastRun"]["id"] == run["id"] and flow["lastRun"]["status"] == event["run"]["status"]
    await service.shutdown()


async def test_a_trigger_view_names_its_next_fire_only_while_the_flow_is_on(host: Host) -> None:
    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    assert view["triggers"][0]["nextRunAt"] is None  # a draft fires never
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))["workflow"]
    [job] = host.scheduled()
    assert isinstance(job.state.next_run_at_ms, int)
    assert view["triggers"][0]["nextRunAt"] == job.state.next_run_at_ms
    listed = (await service.dispatch("profiles.workflows.list", {}))["workflows"]
    assert listed[0]["triggers"][0]["nextRunAt"] == job.state.next_run_at_ms
    manual = await create(service, name="By hand")
    assert manual["triggers"][0]["nextRunAt"] is None
    paused = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 2, "state": "paused"}))["workflow"]
    assert paused["triggers"][0]["nextRunAt"] is None
    await service.shutdown()


async def test_create_with_a_request_id_makes_one_flow_even_after_a_restart(host: Host) -> None:
    service = host.service()
    first = await create(service, requestId="toolu_01-call")
    created = len(host.events)
    again = await create(service, name="Pressed twice", requestId="toolu_01-call")
    assert again == first
    assert len(host.events) == created  # nothing new to announce
    other = await create(service, requestId="toolu_02-call")
    assert other["id"] != first["id"]
    await service.shutdown()

    restarted = host.service()
    await restarted.start()
    assert (await create(restarted, requestId="toolu_01-call"))["id"] == first["id"]
    listed = (await restarted.dispatch("profiles.workflows.list", {}))["workflows"]
    assert sorted(w["id"] for w in listed) == sorted([first["id"], other["id"]])
    for bad in ("has space", "x" * 65, 7, ""):
        error = await refused(restarted.dispatch(
            "profiles.workflows.create", {"name": "x", "steps": line_steps(), "requestId": bad}))
        assert error.code == "INVALID", bad
    await restarted.shutdown()


async def test_while_off_reading_stopping_and_answering_still_work(host: Host) -> None:
    service = host.service()
    asked = await create(service)
    stoppable = await create(service, name="Other")
    first = (await service.dispatch("profiles.workflows.run", {"id": asked["id"]}))["run"]
    second = (await service.dispatch("profiles.workflows.run", {"id": stoppable["id"]}))["run"]
    [wait] = (await run_status(service, first["id"], "waiting"))["waits"]
    await run_status(service, second["id"], "waiting")
    await service.dispatch("profiles.workflows.settings.set", {"enabled": False})

    assert len((await service.dispatch("profiles.workflows.list", {}))["workflows"]) == 2
    assert (await service.dispatch("profiles.workflows.get", {"id": asked["id"]}))["workflow"]["liveRun"]["id"] == first["id"]
    assert [r["id"] for r in (await service.dispatch("profiles.workflows.runs.list", {"id": asked["id"]}))["runs"]] == [first["id"]]
    assert (await service.dispatch("profiles.workflows.runs.step", {"runId": first["id"], "nodeId": "n2"}))["step"]["status"] == "done"
    done = (await service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "approve"}))["run"]
    assert done["status"] == "done"
    stopped = (await service.dispatch("profiles.workflows.stop", {"runId": second["id"]}))["run"]
    assert stopped["status"] == "stopped"
    for method, params in (
        ("run", {"id": asked["id"]}),
        ("retry", {"runId": first["id"], "nodeId": "n2"}),
        ("create", {"name": "x", "steps": line_steps()}),
        ("edit", {"id": asked["id"], "baseRevision": 1, "name": "x"}),
        ("delete", {"id": asked["id"]}),
    ):
        error = await refused(service.dispatch(f"profiles.workflows.{method}", params))
        assert error.code == "DISABLED", method
    assert len((await service.dispatch("profiles.workflows.list", {}))["workflows"]) == 2
    await service.shutdown()


async def test_a_live_run_of_a_flow_that_is_not_on_never_starts_a_code_step(host: Host) -> None:
    runner = FakeRunner()
    service = host.service(runner)
    view = await create(service, steps=code_steps())
    assert view["problems"] == []
    for state in ("draft", "paused"):
        if state == "paused":
            view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": view["revision"], "state": "paused"}))["workflow"]
        error = await refused(service.dispatch("profiles.workflows.run", {"id": view["id"]}))
        assert error.code == "CODE_NEEDS_ON", state
        assert "code step" in error.message and "turn" in error.message
    assert runner.calls == []
    assert (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"] == []
    # A trial is fine: code steps do not run in a trial.
    trial = (await service.dispatch("profiles.workflows.run", {"id": view["id"], "mode": "trial"}))["run"]
    await run_status(service, trial["id"], "waiting", "done", "failed")
    await service.dispatch("profiles.workflows.stop", {"runId": trial["id"]})
    # Turned on by the owner: it runs for real.
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": view["revision"], "state": "on"}))["workflow"]
    live = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, live["id"], "waiting")
    assert [ctx.node.ref for ctx in runner.calls if ctx.run.mode == "live"] == ["build"]
    await service.dispatch("profiles.workflows.stop", {"runId": live["id"]})
    # Run again from the code step once the flow is no longer on: refused too.
    await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": view["revision"], "state": "paused"})
    calls = len(runner.calls)
    error = await refused(service.dispatch("profiles.workflows.retry", {"runId": live["id"], "nodeId": "n2"}))
    assert error.code == "CODE_NEEDS_ON" and "code step" in error.message
    assert len(runner.calls) == calls
    await service.shutdown()


async def test_the_agent_runs_a_flow_for_real_only_once_the_owner_turned_it_on(host: Host) -> None:
    service = host.service()
    view = await create(service, by="agent")
    error = await refused(service.dispatch("profiles.workflows.run", {"id": view["id"]}, by="agent"))
    assert error.code == "NOT_RUNNABLE" and "trial" in error.message
    assert (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"] == []
    trial = (await service.dispatch("profiles.workflows.run", {"id": view["id"], "mode": "trial"}, by="agent", agent="mira"))["run"]
    await run_status(service, trial["id"], "waiting")
    await service.dispatch("profiles.workflows.stop", {"runId": trial["id"]})
    # The owner may run a draft by hand.
    owner = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, owner["id"], "waiting")
    await service.dispatch("profiles.workflows.stop", {"runId": owner["id"]})
    view = (await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"}))["workflow"]
    live = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}, by="agent"))["run"]
    assert live["mode"] == "live" and live["trigger"] == {"kind": "agent", "by": "agent"}
    await service.shutdown()


async def test_deleting_a_flow_stops_its_run_so_a_send_never_goes_out(host: Host) -> None:
    reader, sender = FakeRunner(block=("n2",)), FakeRunner()
    runners = {"agent": reader, "check": reader, "ask": AskRunner(), "send": sender, "code": reader}
    service = host.service(runners=runners)
    view = await create(service, steps=send_steps())
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await asyncio.wait_for(reader.began("n2").wait(), 3)
    assert await service.dispatch("profiles.workflows.delete", {"id": view["id"]}) == {"deleted": True}
    reader.gate("n2").set()  # the agent's turn ends after all
    await asyncio.sleep(0.2)
    assert sender.calls == []
    # It was stopped before the flow went, and went with it.
    stopped = [e for e in host.events if e.get("type") == "run" and e.get("runId") == run["id"]][-1]
    assert stopped["run"]["status"] == "stopped"
    assert {s["nodeId"]: s["status"] for s in stopped["run"]["steps"]}["n3"] == "pending"
    assert (await refused(service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))).code == "NOT_FOUND"
    await service.shutdown()


async def test_deleting_a_flow_closes_its_question_so_an_answer_sends_nothing(host: Host) -> None:
    sender = FakeRunner()
    runners = {"agent": sender, "check": sender, "ask": AskRunner(), "send": sender, "code": sender}
    service = host.service(runners=runners)
    view = await create(service, steps=send_steps(ask=True))
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    [wait] = (await run_status(service, run["id"], "waiting"))["waits"]
    await service.dispatch("profiles.workflows.delete", {"id": view["id"]})
    error = await refused(service.dispatch("profiles.workflows.answer", {"waitId": wait["id"], "choice": "approve"}))
    assert error.code == "NOT_FOUND"  # its run went with the flow
    await asyncio.sleep(0.1)
    assert sender.calls == []
    await service.shutdown()


async def test_a_flow_held_in_a_newer_format_keeps_its_schedule(host: Host) -> None:
    import json
    import sqlite3

    service = host.service()
    view = await create(service, steps=line_steps(schedule=CRON_9))
    await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "state": "on"})
    [job] = host.scheduled()
    connection = sqlite3.connect(host.store_path)
    record = json.loads(connection.execute("SELECT record_json FROM workflows WHERE id = ?", (view["id"],)).fetchone()[0])
    record["graph"]["formatVersion"] = 99
    connection.execute("UPDATE workflows SET record_json = ?, format_version = 99 WHERE id = ?",
                       (json.dumps(record), view["id"]))
    connection.commit()
    connection.close()
    await create(service, name="Another")  # any change brings the schedules in step
    assert [j.id for j in host.scheduled()] == [job.id]
    await service.shutdown()


# ── what a step does right now ──────────────────────────────────────


async def test_a_running_step_says_what_it_does_in_events_and_run_views(host: Host) -> None:
    """The whole way: an agent's events in, ``activity`` events and run views out."""
    from flowly.workflows.runners.agent import AgentRunner

    async def rpc(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "chat.send":
            return {"runId": params["idempotencyKey"], "status": "accepted"}
        return {"ok": True}

    host.rpc = rpc  # type: ignore[assignment]
    service = host.service(runners={})
    agent = AgentRunner(service._turns, spill_dir=host.tmp_path)
    service._runners.update({"agent": agent, "ask": AskRunner()})
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    step_id = run["steps"][1]["nodeId"]
    key, turn = session_key(run["id"], step_id), f"wf-{run['id']}-{step_id}-1"

    async def rows() -> list[dict[str, Any]]:
        got = (await service.dispatch("profiles.workflows.runs.get", {"runId": run["id"]}))["run"]
        [listed] = (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"]
        flow = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
        if got["status"] == "running":
            assert flow["liveRun"] == got
        assert listed == got
        return got["steps"]

    await until(lambda: any(event["type"] == "activity" for event in host.events))
    assert (await rows())[1]["activity"] == {"kind": "thinking"}
    progress = {"state": "tool_progress", "runId": turn, "sessionKey": key,
                "call": {"id": "c1", "name": "web_search", "state": "running", "arguments": '{"query": "mails", "key": "sk-secret"}'}}
    assert await service.handle_profile_event("mira", "chat", progress) is True
    steps = await rows()
    assert steps[1]["activity"] == {"kind": "tool", "tool": "web_search", "detail": "mails"}
    assert "activity" not in steps[0]
    await until(lambda: host.events[-1].get("activity") == {"kind": "tool", "tool": "web_search", "detail": "mails"})
    assert host.events[-1] == {
        "type": "activity", "workflowId": view["id"], "runId": run["id"], "nodeId": step_id, "attempt": 1,
        "activity": {"kind": "tool", "tool": "web_search", "detail": "mails"},
    }
    final = {"state": "final", "runId": turn, "sessionKey": key,
             "message": {"role": "assistant", "content": [{"type": "text", "text": "Two mails."}]}}
    await service.handle_profile_event("mira", "chat", final)
    done = await run_status(service, run["id"], "waiting")
    assert "activity" not in json.dumps(done)
    assert "sk-secret" not in json.dumps(host.events)
    await service.shutdown()


async def test_an_event_listener_that_fails_on_activity_does_not_disturb_the_run(host: Host) -> None:
    class Reporting(FakeRunner):
        async def run(self, ctx: StepContext) -> StepOutput:
            ctx.report({"kind": "thinking"})
            await asyncio.sleep(0.02)
            return await super().run(ctx)

    async def broken(event: dict[str, Any]) -> None:
        if event["type"] == "activity":
            raise RuntimeError("a transport went away")
        host.events.append(event)

    host.on_event = broken  # type: ignore[method-assign]
    service = host.service(Reporting())
    view = await create(service)
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    assert (await run_status(service, run["id"], "waiting"))["steps"][1]["status"] == "done"
    await service.shutdown()
