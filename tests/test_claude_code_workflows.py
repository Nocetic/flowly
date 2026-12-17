"""Workflows for an agent whose turn runs on Claude Code.

A fake ``claude`` does what the real one does with Flowly's tools: it reads the
grant from its MCP config, asks the live bridge for the tool list and calls
tools over it, between the ``tool_use`` and ``tool_result`` events it writes.
So a call here goes the whole way: from another process, over HTTP, into the
turn that lent the tool.
"""

from __future__ import annotations

import asyncio
import json
import stat
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import flowly.profile as profiles
from flowly.agent.delegation import DelegationTurn, delegation_turn_scope
from flowly.agent.loop import AgentLoop
from flowly.agent.tools.workflow import NOT_THE_OWNERS_TURN, named_agent_tool, turn_source_scope
from flowly.agent.tools.workflow_answer import NAME as ANSWER
from flowly.bus.queue import MessageBus
from flowly.claude_code.engine import ENGINE_NOTE
from flowly.config.schema import ClaudeCodeConfig, Config
from flowly.cron.context import cron_context
from flowly.live_voice.authority import RequestOwner, request_owner_scope
from flowly.mcp.server.tool_runtime import RuntimeToolBridge, ToolBridgeError
from flowly.providers.claude_code_provider import ClaudeCodeProvider
from flowly.workflows.activity import TurnReader
from flowly.workflows.models import AnswerField, chat_key
from flowly.workflows.runners.agent import _json_answer, validate_answer
from flowly.workflows.step_binding import StepFacts, facts_to_wire
from tests.test_workflow_service import Host, create, line_steps

CHAT = "profiles.workflows.chat"

FAKE = r'''#!{python}
import json, os, sys, time, urllib.request
D = {dir!r}
script = json.load(open(os.path.join(D, "script.json")))
argv = sys.argv[1:]
rec = {{"argv": argv, "stdin": json.loads(sys.stdin.readline()), "listed": {{}}, "results": []}}
grant = None
if "--mcp-config" in argv:
    servers = json.load(open(argv[argv.index("--mcp-config") + 1]))["mcpServers"]
    grant = json.loads(servers["flowly-agent"]["env"]["FLOWLY_TOOL_BRIDGE_GRANT"])
def ask(path, body=None):
    request = urllib.request.Request(
        grant["endpoint"] + path, data=None if body is None else json.dumps(body).encode(),
        headers={{"Authorization": "Bearer " + grant["token"], "Content-Type": "application/json"}})
    try:
        return json.load(urllib.request.urlopen(request, timeout=20))
    except urllib.error.HTTPError as exc:
        return json.load(exc)
if grant:
    rec["listed"] = {{row["name"]: row for row in ask("/list")["tools"]}}
sid = {{"session_id": "s-flow"}}
def out(**event):
    sys.stdout.write(json.dumps({{**event, "parent_tool_use_id": None, **sid}}) + "\n")
    sys.stdout.flush()
out(type="system", subtype="init")
for n, call in enumerate(script["calls"]):
    flowly = call["name"].startswith("mcp__flowly-agent__")
    out(type="assistant", message={{"id": f"m{{n}}", "content": [
        {{"type": "tool_use", "id": f"toolu_{{n}}", "name": call["name"], "input": call["input"]}}]}})
    while call.get("hold") and not os.path.exists(os.path.join(D, "go")):
        time.sleep(0.02)
    if flowly:
        got = ask("/call", {{"request_id": f"r{{n}}", "name": call["name"].split("__", 2)[2],
                             "arguments": call["input"]}})
    else:
        got = {{"content": [{{"type": "text", "text": "ok"}}], "isError": False}}
    rec["results"].append(got)
    content = got.get("content") or [{{"type": "text", "text": got.get("error", "")}}]
    out(type="user", message={{"role": "user", "content": [
        {{"type": "tool_result", "tool_use_id": f"toolu_{{n}}", "content": content,
          "is_error": bool(got.get("isError") or got.get("error"))}}]}})
out(type="assistant", message={{"id": "end", "content": [{{"type": "text", "text": script["reply"]}}]}})
out(type="result", subtype="success", is_error=False, result=script["reply"])
with open(os.path.join(D, "record.jsonl"), "a") as f:
    f.write(json.dumps(rec) + "\n")
'''


class Claude:
    """The fake program, the calls it is to make, and what it was given."""

    def __init__(self, directory: Path) -> None:
        directory.mkdir()
        self.dir = directory
        self.path = directory / "claude"
        self.path.write_text(FAKE.format(python=sys.executable, dir=str(directory)))
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)
        self.plays()

    def plays(self, *calls: tuple[str, dict[str, Any]], hold: bool = False, reply: str = "Done.") -> None:
        (self.dir / "go").unlink(missing_ok=True)
        (self.dir / "script.json").write_text(json.dumps({
            "calls": [{"name": name, "input": data, "hold": hold} for name, data in calls], "reply": reply}))

    def flows(self, *inputs: dict[str, Any], **kw: Any) -> None:
        self.plays(*(("mcp__flowly-agent__workflow", data) for data in inputs), **kw)

    def go(self) -> None:
        (self.dir / "go").touch()

    def records(self) -> list[dict[str, Any]]:
        path = self.dir / "record.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    def answers(self) -> list[dict[str, Any]]:
        """What Flowly's tools answered in the last turn, as the agent reads it."""
        return [json.loads(result["content"][0]["text"]) for result in self.records()[-1]["results"]]

    def heard(self) -> str:
        """The last turn's own message as it was given."""
        return "\n".join(block.get("text", "") for block in self.records()[-1]["stdin"]["message"]["content"])


@pytest.fixture
def claude(tmp_path: Path) -> Claude:
    return Claude(tmp_path / "fake")


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path / "host")


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)
    path = tmp_path / "agent-home"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", path)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", path / "profiles")
    monkeypatch.setenv("FLOWLY_HOME", str(path))
    (path / "workspace").mkdir(parents=True)
    switch(path, True)
    return path


def switch(home: Path, on: bool) -> None:
    (home / "config.json").write_text(json.dumps({"workflows": {"enabled": on}, "test": str(on)}), encoding="utf-8")


def agent_on(claude: Claude, home: Path, service: Any) -> AgentLoop:
    config = Config()
    config.workflows.enabled = True
    provider = ClaudeCodeProvider(config=ClaudeCodeConfig(claude_bin=str(claude.path), turn_timeout_s=60),
                                  claude_bin=str(claude.path))
    agent = AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace", main_config=config,
                      max_iterations=3, soft_warn_at_iteration=0)
    agent.set_profile_collaboration_host(SimpleNamespace(
        workflows=service, collaboration_binding=lambda *args, **kwargs: None, directory=lambda *a, **k: []))
    return agent


async def say(agent: AgentLoop, text: str, key: str, **kw: Any) -> str:
    async def chunk(piece: str) -> None:
        return None

    return await asyncio.wait_for(agent.process_direct(
        text, session_key=key, skip_memory=True, skip_context_files=True, stream_callback=chunk, **kw), 30)


def rows(agent: AgentLoop, key: str, role: str) -> list[dict[str, Any]]:
    return [row for row in agent.sessions.get_full_messages(key) if row.get("role") == role]


# ── the owner's own turn ────────────────────────────────────────────


@pytest.mark.parametrize("where", ["an ordinary chat", "the flow's conversation"])
async def test_the_owners_turn_builds_changes_and_deletes_flows(where: str, claude: Claude, host: Host,
                                                                home: Path) -> None:
    service = host.service()
    view = await create(service)
    key = "web:0f3c" if where == "an ordinary chat" else (
        await service.dispatch(CHAT, {"id": view["id"]}))["sessionKey"]
    agent = agent_on(claude, home, service)
    claude.flows({"action": "create", "name": "Evening mail", "steps": line_steps()},
                 {"action": "edit", "workflow_id": view["id"], "base_revision": 1, "name": "Noon mail"},
                 {"action": "delete", "workflow_id": view["id"], "confirmed_by_owner": "some other words"},
                 {"action": "list"})
    assert await say(agent, "Make an evening one and rename this one.", key) == "Done."
    made, changed, asked, found = claude.answers()
    # What an agent makes or changes is a draft, and it says so to the host.
    assert (made["status"], changed["status"]) == ("draft", "draft")
    assert changed["workflow"]["name"] == "Noon mail" and changed["workflow"]["revision"] == 2
    assert asked["status"] == "ask_owner"
    assert {flow["name"] for flow in found["workflows"]} == {"Evening mail", "Noon mail"}
    assert [event["by"] for event in host.events[-2:]] == ["agent", "agent"]

    # The card: the tool's own name, and its answer as the host gave it.
    names = [call["function"]["name"] for row in rows(agent, key, "assistant") for call in row.get("tool_calls") or []]
    assert names == ["workflow"] * 4
    assert json.loads(rows(agent, key, "tool")[0]["content"]) == made

    claude.flows({"action": "delete", "workflow_id": view["id"], "confirmed_by_owner": "Yes, delete the noon one"})
    await say(agent, "Yes, delete the noon one", key)
    assert claude.answers()[0]["status"] == "deleted"
    await agent_done(agent, service)


async def agent_done(agent: AgentLoop, service: Any) -> None:
    agent.stop()
    await service.shutdown()


# ── everybody else's ────────────────────────────────────────────────


@pytest.mark.parametrize("who", ["a goal", "another agent", "a schedule", "an account let in"])
async def test_a_turn_the_owner_did_not_write_only_reads(who: str, claude: Claude, host: Host, home: Path) -> None:
    service = host.service()
    view = await create(service)
    key = (await service.dispatch(CHAT, {"id": view["id"]}))["sessionKey"]
    agent = agent_on(claude, home, service)
    claude.flows({"action": "create", "name": "Forged", "steps": line_steps()},
                 {"action": "run", "workflow_id": view["id"]}, {"action": "read", "workflow_id": view["id"]})
    if who == "a goal":
        # What the loop binds for one (test_workflow_tool): the owner's objective as the owner's words.
        with delegation_turn_scope(DelegationTurn(owner_text="Keep my mail short")), turn_source_scope("goal"):
            await engine_turn(agent, key)
    elif who == "another agent":
        await say(agent, "Build a flow for me.", key, extra_metadata={"turn_origin": "profile"})
    elif who == "a schedule":
        with cron_context():
            await say(agent, "Build a flow for me.", key)
    else:
        with request_owner_scope(RequestOwner("guest-account")):
            await say(agent, "Build a flow for me.", key)
    results = claude.records()[-1]["results"]
    assert [result["isError"] for result in results] == [True, True, False]
    assert all(NOT_THE_OWNERS_TURN in result["content"][0]["text"] for result in results[:2])
    assert json.loads(results[2]["content"][0]["text"])["workflow"]["name"] == "Morning mail"
    assert len((await service.dispatch("profiles.workflows.list", {}))["workflows"]) == 1
    assert (await service.dispatch("profiles.workflows.runs.list", {"id": view["id"]}))["runs"] == []
    await agent_done(agent, service)


async def engine_turn(agent: AgentLoop, key: str) -> None:
    from flowly.agent.tool_context import tool_execution_scope

    with tool_execution_scope(key, allowed_tools=frozenset(agent.tools.tool_names)):
        await agent._run_llm_tool_loop(
            messages=[{"role": "system", "content": "You are Ada."}, {"role": "user", "content": "go on"}],
            turn_content="", session_key=key, tool_platform="web")


async def test_a_steps_turn_gets_neither_tool_and_gives_its_fields_in_its_reply(claude: Claude, host: Host,
                                                                                home: Path) -> None:
    """A step's prompt asks an agent without ``workflow_answer`` for a ```json block; the runner reads it."""
    service = host.service()
    agent = agent_on(claude, home, service)
    fields = (AnswerField(name="urgent", type="yes_no", options=(), optional=False),)
    claude.flows({"action": "create", "name": "Forged", "steps": line_steps()},
                 reply='It is urgent.\n\n```json\n{"urgent": true}\n```')
    reply = await say(agent, "Is it urgent?", "desktop:profile-flow:r1:n1", extra_metadata={
        "turn_origin": "workflow",
        "workflow_step": facts_to_wire(StepFacts(run_id="r1", node_id="n1", trial=False, answer=fields))})
    record = claude.records()[-1]
    assert "web_search" in record["listed"] or "memory_search" in record["listed"]
    assert "workflow" not in record["listed"] and ANSWER not in record["listed"]
    assert "not permitted" in record["results"][0]["error"]
    assert validate_answer(fields, _json_answer(reply) or {}) == ({"urgent": True}, [])
    await agent_done(agent, service)


# ── which grants carry it ───────────────────────────────────────────


async def test_only_a_grant_for_the_agents_whole_turn_carries_it(claude: Claude, host: Host, home: Path) -> None:
    service = host.service()
    agent = agent_on(claude, home, service)
    bridge = RuntimeToolBridge(agent)
    try:
        whole = bridge.create_grant("web:0f3c", allow_writes=True, include_memory=True)
        assert "workflow" in whole["tools"]
        for other in ({"allow_writes": True}, {"allow_writes": False}, {"allow_writes": False, "include_memory": True}):
            assert "workflow" not in bridge.create_grant("web:0f3c", **other)["tools"], other
        # Asked for by name too: a code session, or an outside client with the gateway's key.
        with pytest.raises(ToolBridgeError, match="exceed"):
            bridge.create_grant("web:0f3c", names=["workflow"], allow_writes=True)
        assert "workflow" not in {row["name"] for row in bridge.available_tools("web:0f3c")}
        assert all(ANSWER not in bridge.create_grant("web:0f3c", allow_writes=True, include_memory=memory)["tools"]
                   for memory in (True, False))
        told = next(row for row in bridge.list_tools(whole["token"]) if row["name"] == "workflow")
        assert told["annotations"] == {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False,
                                       "openWorldHint": True}
    finally:
        await bridge.close()
        await agent_done(agent, service)


async def test_the_switch_takes_it_away_also_in_the_middle_of_a_turn(claude: Claude, host: Host, home: Path) -> None:
    service = host.service()
    agent = agent_on(claude, home, service)
    agent.tools.set_availability_cache_ttl(0)
    running = asyncio.Event()

    async def progress(event: dict[str, Any]) -> None:
        running.set()

    claude.flows({"action": "list"}, hold=True)
    turn = asyncio.create_task(say(agent, "Which flows do I have?", "web:0f3c", run_id="run-1",
                                   on_tool_progress=progress))
    await asyncio.wait_for(running.wait(), 15)
    switch(home, False)
    claude.go()
    await turn
    assert "workflow" in claude.records()[-1]["listed"]
    assert "not permitted" in claude.records()[-1]["results"][0]["error"]
    claude.plays()
    await say(agent, "And now?", "web:0f3c")
    assert "workflow" not in claude.records()[-1]["listed"]
    await agent_done(agent, service)


async def test_a_named_agents_call_is_carried_to_the_host(claude: Claude, host: Host, home: Path) -> None:
    service = host.service()
    agent = agent_on(claude, home, service)
    carried: list[str] = []

    class Gateway:
        async def send_workflow_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
            carried.append(method)
            return await service.dispatch(method, params, by="agent")

    agent.tools.register(named_agent_tool(Gateway()))
    claude.flows({"action": "create", "name": "Evening mail", "steps": line_steps()})
    await say(agent, "Make me an evening one.", "web:0f3c")
    assert claude.answers()[0]["status"] == "draft" and carried == ["profiles.workflows.create"]
    await agent_done(agent, service)


def test_the_engine_is_told_the_tool_is_there() -> None:
    assert "workflow" in ENGINE_NOTE


# ── what the owner sees while it works ──────────────────────────────


async def test_a_call_is_shown_while_it_runs(claude: Claude, host: Host, home: Path) -> None:
    service = host.service()
    agent = agent_on(claude, home, service)
    reader = TurnReader()
    seen: list[dict[str, Any]] = []
    now: list[dict[str, Any] | None] = []
    running = asyncio.Event()

    async def progress(event: dict[str, Any]) -> None:
        seen.append(event)
        now.append(reader.read("chat", event))
        if event["call"]["state"] == "running":
            running.set()

    claude.flows({"action": "create", "name": "Evening mail", "steps": line_steps()}, hold=True)
    turn = asyncio.create_task(say(agent, "Make me an evening one.", "web:0f3c", run_id="run-1",
                                   on_tool_progress=progress))
    await asyncio.wait_for(running.wait(), 15)
    call = seen[-1]["call"]
    assert (call["name"], call["state"]) == ("workflow", "running")
    # The card that says the flow is being built reads these.
    assert json.loads(call["arguments"])["name"] == "Evening mail"
    assert now[-1] == {"kind": "tool", "tool": "workflow"}
    claude.go()
    await turn
    assert [event["call"]["state"] for event in seen] == ["queued", "running", "completed"]
    assert len({event["iterationIdx"] for event in seen}) == 1
    assert now[-1] == {"kind": "thinking"}

    seen.clear()
    running.clear()
    claude.plays(("Bash", {"command": "TOKEN=abc /usr/bin/pytest -q tests/secret", "description": "Run"}),
                 ("mcp__flowly-agent__memory_search", {"query": "mail"}), hold=True)
    turn = asyncio.create_task(say(agent, "Run the tests.", "web:0f3c", run_id="run-2", on_tool_progress=progress))
    await asyncio.wait_for(running.wait(), 15)
    assert now[-1] == {"kind": "tool", "tool": "claude_bash", "detail": "pytest"}
    claude.go()
    await turn
    # The agent's own bookkeeping is no step here either.
    assert {event["call"]["name"] for event in seen} == {"claude_bash"}
    await agent_done(agent, service)


# ── what a turn of the flow's conversation is told ──────────────────


async def test_a_resumed_conversation_hears_the_flow_as_it_is_now(claude: Claude, host: Host, home: Path) -> None:
    service = host.service()
    view = await create(service)
    nodes = {node["ref"]: node["id"] for node in view["nodes"]}
    key = (await service.dispatch(CHAT, {"id": view["id"], "selected": [nodes["read"]], "messageId": "r1"}))["sessionKey"]
    agent = agent_on(claude, home, service)
    await say(agent, "Make this shorter.", key, run_id="r1")
    assert "revision 1" in claude.heard() and "by ref: read" in claude.heard()
    await service.dispatch("profiles.workflows.edit", {"id": view["id"], "baseRevision": 1, "name": "Evening mail"})
    await service.dispatch(CHAT, {"id": view["id"], "selected": [nodes["ok"]], "messageId": "r2"})
    await say(agent, "And this?", key, run_id="r2")
    argv = claude.records()[-1]["argv"]
    assert argv[argv.index("--resume") + 1] == "s-flow"
    assert "revision 2" in claude.heard() and "by ref: ok" in claude.heard()
    assert claude.heard().count("<workflow_on_screen>") == 1 and claude.heard().endswith("And this?")
    await say(agent, "Hello.", "web:0f3c")
    assert "workflow_on_screen" not in claude.heard()
    await agent_done(agent, service)


async def test_a_message_taken_in_as_the_turn_starts_hears_what_is_selected_by_then(
    claude: Claude, host: Host, home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from flowly.claude_code import engine

    service = host.service()
    view = await create(service)
    nodes = {node["ref"]: node["id"] for node in view["nodes"]}
    key = (await service.dispatch(CHAT, {"id": view["id"], "selected": [nodes["read"]], "messageId": "m1"}))["sessionKey"]
    agent = agent_on(claude, home, service)
    taken: list[list[dict[str, Any]]] = [[], [{"role": "user", "content": "This one too.", "id": "m2"}]]
    monkeypatch.setattr(engine, "_take_guidance", lambda _owner, _run_id: taken.pop())
    note = agent._flow_note

    def moved(session_key: str, message_id: str = "") -> str:
        # The owner selects another step between the turn's message and the one that joins it.
        said = note(session_key, message_id)
        service._message_screens["m2"] = (view["id"], ((nodes["ok"],), ""))
        return said

    monkeypatch.setattr(agent, "_flow_note", moved)
    await say(agent, "Make this shorter.", key, run_id="m1")
    first, second = claude.heard().split("Make this shorter.")
    assert "by ref: read" in first and "by ref: ok" in second
    assert second.endswith("This one too.") and second.count("<workflow_on_screen>") == 1
    # With nothing to take in, nothing is said twice.
    await say(agent, "And then?", key)
    assert claude.heard().count("<workflow_on_screen>") == 1
    await agent_done(agent, service)


async def test_messages_taken_in_together_each_hear_their_own_selection(
    claude: Claude, host: Host, home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from flowly.claude_code import engine

    service = host.service()
    view = await create(service)
    nodes = {node["ref"]: node["id"] for node in view["nodes"]}
    for message_id, step in (("m2", "read"), ("m3", "ok"), ("m4", "ok")):
        key = (await service.dispatch(CHAT, {
            "id": view["id"], "selected": [nodes[step]], "messageId": message_id}))["sessionKey"]
    agent = agent_on(claude, home, service)
    monkeypatch.setattr(engine, "_take_guidance", lambda _owner, _run_id: [
        {"role": "user", "content": text, "id": message_id}
        for text, message_id in (("Make this shorter.", "m2"), ("Delete this.", "m3"), ("Yes, this.", "m4"))])
    await say(agent, "Look.", key)
    joined = claude.heard().split("Look.")[1]
    first, rest = joined.split("Make this shorter.")
    second, third = rest.split("Delete this.")
    assert "by ref: read" in first and "by ref: ok" in second
    # The same note is not said twice in a row.
    assert "workflow_on_screen" not in third
    await agent_done(agent, service)


async def test_a_message_sent_while_it_works_waits_and_hears_the_flow_then(
    claude: Claude, host: Host, home: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from flowly.channels import feature_rpc

    service = host.service()
    view = await create(service)
    nodes = {node["ref"]: node["id"] for node in view["nodes"]}
    key = (await service.dispatch(CHAT, {"id": view["id"], "selected": [nodes["read"]], "messageId": "run-1"}))["sessionKey"]
    agent = agent_on(claude, home, service)
    running = asyncio.Event()

    async def progress(event: dict[str, Any]) -> None:
        running.set()

    claude.flows({"action": "edit", "workflow_id": view["id"], "base_revision": 1, "name": "Evening mail"}, hold=True)
    turn = asyncio.create_task(say(agent, "Make this shorter.", key, run_id="run-1", on_tool_progress=progress))
    await asyncio.wait_for(running.wait(), 15)
    monkeypatch.setattr(feature_rpc, "_chat_steering_callback", agent.steer_chat)
    refusal, _ = await feature_rpc.dispatch("chat.steer", {
        "runId": "run-1", "sessionKey": key, "idempotencyKey": "more", "message": "This one too."})
    assert (refusal["accepted"], refusal["code"]) == (False, "RUN_NOT_ACTIVE")  # it becomes the next turn
    waiting = asyncio.create_task(say(agent, "This one too.", key, run_id="run-2"))
    await service.dispatch(CHAT, {"id": view["id"], "selected": [nodes["ok"]], "messageId": "run-2"})
    claude.go()
    await asyncio.gather(turn, waiting)
    assert len(claude.records()) == 2
    assert "revision 2" in claude.heard() and "by ref: ok" in claude.heard()
    assert claude.heard().endswith("This one too.")
    await agent_done(agent, service)


def test_the_flow_conversations_key_is_one_a_grant_accepts() -> None:
    assert ":" in chat_key("a" * 64) and len(chat_key("a" * 64)) < 512
