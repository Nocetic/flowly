"""The agent's side of a workflow step: what the turn knows about its step.

The host sends a step's turn with ``chat.send`` (``turnOrigin: "workflow"``
and ``workflowStep``). Only the profile host may say so: its private socket
on the default gateway, or the socket it signs on a named agent's gateway.
Inside the turn ``current_step()`` holds the facts, the step's own
``workflow_answer`` schema is offered, the tools a step never uses are off,
the turn is not the owner's, and a trial refuses every outward call, whatever
the agent's provider.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

import flowly.profile as profiles
from flowly.agent.loop import AgentLoop
from flowly.agent.tools.base import Tool
from flowly.agent.tools.effects import TRIAL_REFUSAL
from flowly.agent.tools.workflow_answer import WorkflowAnswerTool
from flowly.bus.events import InboundMessage
from flowly.bus.queue import MessageBus
from flowly.config.schema import Config
from flowly.gateway.server import GatewayServer
from flowly.live_voice.authority import sign_profile_hop
from flowly.providers.base import LLMResponse, ToolCallRequest
from flowly.providers.codex_responses_provider import CodexResponsesProvider
from flowly.workflows.models import AnswerField
from flowly.workflows.step_binding import (
    WORKFLOW_STEP,
    StepFacts,
    current_step,
    facts_to_wire,
)
from flowly.workflows.turns import STEP_DISABLED_TOOLS

STEP_KEY = "desktop:profile-flow:r1:n1"
FIELDS = (
    AnswerField("urgent", "yes_no"),
    AnswerField("count", "number"),
    AnswerField("tags", "list", optional=True),
    AnswerField("mood", "choice", options=("calm", "busy")),
    AnswerField("summary", "text"),
)
FACTS = StepFacts(run_id="r1", node_id="n1", trial=False, answer=FIELDS)
TRIAL = StepFacts(run_id="r1", node_id="n1", trial=True)


class Socket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)


@pytest.fixture
def profile_home(tmp_path, monkeypatch):
    default = tmp_path / ".flowly"
    monkeypatch.setenv("FLOWLY_HOME", str(default))
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    default.mkdir()
    (default / "workspace").mkdir()
    return default


def _step_params(**changes: Any) -> dict[str, Any]:
    return {
        "sessionKey": STEP_KEY,
        "message": "Read the mail and say what is urgent.",
        "idempotencyKey": "wf-r1-n1-1",
        "disabledTools": list(STEP_DISABLED_TOOLS),
        "turnOrigin": "workflow",
        "workflowStep": facts_to_wire(FACTS),
        **changes,
    }


# ── chat.send on the gateway: only the profile host speaks for a step ──────


async def _send_over(transport: str, params: dict[str, Any]) -> tuple[dict[str, Any] | None, Socket]:
    observed: dict[str, Any] = {}
    ran = asyncio.Event()

    async def chat(*args: Any) -> tuple[str, dict]:
        observed.update(args[-1])
        ran.set()
        return "done", {}

    ws = Socket()
    if transport in ("private", "host-client"):
        server = GatewayServer(host="127.0.0.1", on_chat_message=chat, enable_profile_host=True)
        if transport == "private":
            server._profile_host_socket = ws  # type: ignore[assignment]
    else:
        server = GatewayServer(host="127.0.0.1", auth_token="g" * 48, require_loopback_auth=True,
                               on_chat_message=chat)
        server.set_managed_runtime_control("runtime-1", lambda: None)
    frame: dict[str, Any] = {"id": "rpc-1", "method": "chat.send", "params": params}
    if transport == "signed":
        frame["voiceAuthority"] = sign_profile_hop(
            server.voice_parent_key, "runtime-1", frame["id"], "chat.send", params, None)
    try:
        if transport in ("private", "signed"):
            await server._handle_ws_rpc(ws, "parent", frame)  # type: ignore[arg-type]
        else:
            await server._ws_rpc_chat_send(ws, "client", "rpc-1", params)  # type: ignore[arg-type]
        tasks = list(server._active_tasks.values())
        if tasks:
            await asyncio.wait_for(ran.wait(), timeout=2)
            await asyncio.gather(*tasks)
    finally:
        await server.stop()
    return (observed if ran.is_set() else None), ws


@pytest.mark.parametrize("transport, trusted", [
    ("private", True),       # the default gateway: the host's own in-process socket
    ("signed", True),        # a named agent's gateway: a frame the host signed
    ("host-client", False),  # the default gateway: any other client (Desktop, a phone)
    ("unsigned", False),     # a named agent's gateway: a client that is not the host
])
async def test_the_step_and_its_origin_are_taken_only_from_the_profile_host(profile_home, transport, trusted):
    observed, _ws = await _send_over(transport, _step_params())
    assert observed is not None
    if trusted:
        assert observed["turn_origin"] == "workflow"
        assert observed["workflow_step"] == facts_to_wire(FACTS)
    else:
        assert observed["turn_origin"] == "user"
        assert "workflow_step" not in observed


async def test_a_step_without_a_workflow_origin_binds_nothing(profile_home):
    # profiles.rpc forwards a client's chat.send through the host with the
    # origin forced to "user": a step it carried along is dropped.
    observed, _ws = await _send_over("private", _step_params(turnOrigin="user"))
    assert observed is not None
    assert observed["turn_origin"] == "user" and "workflow_step" not in observed


@pytest.mark.parametrize("bad", [
    {"runId": "r1"},
    {"runId": "r1", "nodeId": "n1", "trial": "yes"},
    "r1:n1",
])
async def test_a_malformed_step_from_the_host_is_refused_and_runs_nothing(profile_home, bad):
    observed, ws = await _send_over("private", _step_params(workflowStep=bad))
    assert observed is None
    assert ws.sent[-1]["error"]["code"] == "INVALID_REQUEST"


async def test_a_workflow_turn_without_facts_is_still_a_workflow_turn(profile_home):
    params = _step_params()
    params.pop("workflowStep")
    observed, _ws = await _send_over("private", params)
    assert observed is not None
    assert observed["turn_origin"] == "workflow" and "workflow_step" not in observed


async def test_a_step_reply_with_nobody_watching_never_goes_to_the_phone(monkeypatch):
    from flowly.push import notifications

    deliver = AsyncMock()
    monkeypatch.setattr(notifications, "deliver", deliver)
    server = GatewayServer(host="127.0.0.1")
    try:
        server._schedule_offline_chat_push(STEP_KEY, "Done: two urgent mails.", run_id="wf-r1-n1-1")
        server._schedule_offline_chat_push("desktop:profile-room:g1", "Room reply", run_id="room-1")
        await asyncio.sleep(0.05)
        deliver.assert_not_awaited()
        # An ordinary chat with nobody watching still wakes the phone.
        server._schedule_offline_chat_push("desktop:chat-1", "Hello", run_id="run-1")
        await asyncio.sleep(0.05)
        deliver.assert_awaited_once()
    finally:
        await server.stop()


# ── the web channel: a relay client never speaks for the host ──────────────


async def test_a_relay_client_cannot_start_a_workflow_turn(tmp_path, monkeypatch):
    from flowly.channels.web import WebChannel
    from flowly.config.schema import WebChannelConfig

    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    bus = MessageBus()
    channel = WebChannel(config=WebChannelConfig(enabled=True), bus=bus)
    seen: list[dict] = []

    async def process(session_id, session_key, content, run_id, stream_callback=None, media=None,
                      voice_mode=False, render_capabilities=(), extra_metadata=None):
        seen.append({"session_key": session_key, "metadata": extra_metadata or {}})

    channel._process_message = process  # type: ignore[method-assign]

    class Ws:
        def __init__(self) -> None:
            self.sent: list[dict] = []

        async def send(self, payload: str) -> None:
            self.sent.append(json.loads(payload))

    ws = Ws()
    await channel._dispatch_rpc(ws, {"type": "rpc", "id": "1", "sessionId": "s1", "method": "chat.send",
                                     "params": _step_params(sessionKey="web:c1", idempotencyKey="m1")})
    await asyncio.sleep(0)
    assert seen and seen[-1]["session_key"] == "web:c1"
    metadata = seen[-1]["metadata"]
    assert "workflow_step" not in metadata and metadata.get("turn_origin", "user") == "user"
    # The accepted command is the person's words only: the step was dropped before it.
    _created, replay = channel.chat_commands.accept("web:c1", "m1", {
        key: value for key, value in _step_params(sessionKey="web:c1").items()
        if key not in ("workflowStep", "turnOrigin", "idempotencyKey")
    })
    assert replay["replayed"] is True


# ── the turn boundary in the agent ──────────────────────────────────────────


def _boundary_agent() -> AgentLoop:
    """The real turn boundary, without a provider or background services."""
    return object.__new__(AgentLoop)


def _inbound(chat_id: str, metadata: dict[str, Any], channel: str = "desktop") -> InboundMessage:
    return InboundMessage(channel=channel, sender_id="user", chat_id=chat_id, content="go",
                          metadata={"run_id": f"run-{chat_id}", **metadata})


async def test_the_step_is_bound_for_its_turn_only_and_never_for_a_turn_beside_it():
    agent = _boundary_agent()
    seen: dict[str, StepFacts | None] = {}
    both = asyncio.Event()

    async def consume(msg: InboundMessage) -> None:
        seen[msg.chat_id] = current_step()
        if len(seen) == 2:
            both.set()
        await asyncio.wait_for(both.wait(), 1)
        # Still its own after the other turn bound (or did not bind) a step.
        assert current_step() == seen[msg.chat_id]

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    await asyncio.gather(
        agent._process_message(_inbound("profile-flow:r1:n1", {
            "turn_origin": "workflow", "workflow_step": facts_to_wire(FACTS)})),
        agent._process_message(_inbound("chat-1", {})),
    )
    assert seen["profile-flow:r1:n1"] == FACTS
    assert seen["chat-1"] is None
    assert current_step() is None


@pytest.mark.parametrize("metadata", [
    {"turn_origin": "user", "workflow_step": facts_to_wire(FACTS)},
    {"workflow_step": facts_to_wire(FACTS)},
    # Facts for another step than the conversation's own.
    {"turn_origin": "workflow", "workflow_step": facts_to_wire(StepFacts(run_id="r1", node_id="n2"))},
])
async def test_facts_bind_only_on_their_own_steps_workflow_turn(metadata):
    agent = _boundary_agent()
    seen: list[StepFacts | None] = []

    async def consume(msg: InboundMessage) -> None:
        seen.append(current_step())

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    # An ordinary conversation: the turn runs, as nobody's step.
    await agent._process_message(_inbound("chat-1", metadata))
    assert seen == [None]


# ── a step's conversation runs only the host's turn for that step ──────────


def _notices_into_the_step() -> list[tuple[str, InboundMessage]]:
    from flowly.agent.loop import _AGENDA_ITEM
    from flowly.bus.events import ConversationInboundMessage

    def step_message(metadata: dict[str, Any], channel: str = "desktop", sender: str = "user") -> InboundMessage:
        return InboundMessage(channel=channel, sender_id=sender, chat_id="profile-flow:r1:n1", content="go",
                              metadata={"run_id": "run-x", **metadata})

    return [
        ("a person's message", step_message({"turn_origin": "user"})),
        ("no origin", step_message({})),
        ("facts without the workflow origin", step_message({"workflow_step": facts_to_wire(FACTS)})),
        ("the workflow origin without facts", step_message({"turn_origin": "workflow"})),
        ("malformed facts", step_message({"turn_origin": "workflow", "workflow_step": {"runId": "r1"}})),
        ("another step's facts", step_message({
            "turn_origin": "workflow", "workflow_step": facts_to_wire(StepFacts(run_id="r1", node_id="n2"))})),
        ("a group's turn", step_message({"turn_origin": "group"})),
        ("a goal continuation", step_message({"_goal_continuation_goal_id": "g1"}, sender="goal")),
        ("a subagent's report", InboundMessage(
            channel="system", sender_id="subagent", chat_id=STEP_KEY, content="[subagent finished]")),
        ("a subagent's report in its conversation", ConversationInboundMessage(
            channel="system", sender_id="subagent", chat_id="desktop:conn-1", content="[subagent finished]",
            metadata={"run_id": "run-report"}, conversation_key=STEP_KEY)),
        ("a screen notice", InboundMessage(
            channel="system", sender_id="screen", chat_id=STEP_KEY, content="[screen task ended]")),
        ("a system notice with the step's facts", InboundMessage(
            channel="system", sender_id="system", chat_id=STEP_KEY, content="notice",
            metadata={"turn_origin": "workflow", "workflow_step": facts_to_wire(FACTS)})),
        ("an agenda wake-up", InboundMessage(
            channel="system", sender_id="agenda", chat_id=STEP_KEY, content="follow up",
            metadata={_AGENDA_ITEM: "item-1"})),
    ]


@pytest.mark.parametrize("label, msg", _notices_into_the_step(), ids=lambda value: value if isinstance(value, str) else "")
async def test_nothing_but_the_steps_own_turn_runs_in_its_conversation(label, msg):
    agent = _boundary_agent()
    agenda = SimpleNamespace(turn_finished=lambda *args, **kwargs: finished.append((args, kwargs)))
    finished: list[tuple[tuple, dict]] = []
    agent.agenda = agenda  # type: ignore[attr-defined]
    ran: list[InboundMessage] = []

    async def consume(turn: InboundMessage) -> None:
        ran.append(turn)

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    assert await agent._process_message(msg) is None
    assert ran == []
    if label == "an agenda wake-up":
        # Settled at once (nothing said), not left for the agenda's turn timeout.
        assert finished == [(("item-1",), {"delivered": False, "text": "", "session_key": STEP_KEY})]


@pytest.mark.parametrize("emit", ["_emit_completion", "_emit_watch_match"])
async def test_a_background_process_notice_never_runs_a_turn_in_the_step(emit):
    from flowly.exec.process_registry import ProcessRegistry, ProcessSession

    bus = MessageBus()
    registry = ProcessRegistry(bus=bus)
    session = ProcessSession(id="proc-1", command="make build", session_key=STEP_KEY, started_at=0.0,
                             exited=True, exit_code=0, output_buffer="built")
    if emit == "_emit_completion":
        await registry._emit_completion(session)
    else:
        await registry._emit_watch_match(session, "built", "built")
    notice = await asyncio.wait_for(bus.consume_inbound(), 1)
    assert notice.session_key == STEP_KEY and notice.sender_id == "process"

    agent = _boundary_agent()
    ran: list[InboundMessage] = []

    async def consume(turn: InboundMessage) -> None:
        ran.append(turn)

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    assert await agent._process_message(notice) is None
    assert ran == []


async def test_a_dropped_message_with_a_command_is_settled_as_aborted():
    agent = _boundary_agent()
    settled: list[tuple[str, str, str]] = []
    agent._gateway_server = SimpleNamespace(  # type: ignore[attr-defined]
        chat_commands=SimpleNamespace(settle=lambda key, run_id, state: settled.append((key, run_id, state))))

    async def consume(turn: InboundMessage) -> None:
        raise AssertionError("no turn runs here")

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    msg = _inbound("profile-flow:r1:n1", {"turn_origin": "user"})
    assert await agent._process_message(msg) is None
    assert settled == [(STEP_KEY, "run-profile-flow:r1:n1", "aborted")]


async def test_the_steps_own_turn_still_runs_in_its_conversation():
    agent = _boundary_agent()
    ran: list[StepFacts | None] = []

    async def consume(turn: InboundMessage) -> None:
        ran.append(current_step())

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    await agent._process_message(_inbound("profile-flow:r1:n1", {
        "turn_origin": "workflow", "workflow_step": facts_to_wire(FACTS)}))
    assert ran == [FACTS]


async def test_an_inherited_step_does_not_reach_an_ordinary_turn():
    agent = _boundary_agent()
    seen: list[StepFacts | None] = []

    async def consume(msg: InboundMessage) -> None:
        seen.append(current_step())

    agent._process_message_unlocked = consume  # type: ignore[method-assign]
    token = WORKFLOW_STEP.set(TRIAL)
    try:
        await agent._process_message(_inbound("chat-1", {}))
        assert current_step() is TRIAL
    finally:
        WORKFLOW_STEP.reset(token)
    assert seen == [None]


def test_a_workflow_turn_is_not_the_owners():
    agent = _boundary_agent()
    step = _inbound("profile-flow:r1:n1", {"turn_origin": "workflow"})
    assert agent._delegation_owner_text(step) == ("go", False)
    assert agent._delegation_owner_text(_inbound("chat-1", {})) == ("go", True)


# ── whole turns, on an agent whose engine is Codex ─────────────────────────


class _Recorder(Tool):
    """Reads what the turn knows about itself (a read: it runs in a trial)."""

    effect = "read"

    def __init__(self) -> None:
        self.seen: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return "step_probe"

    @property
    def description(self) -> str:
        return "Test probe."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        from flowly.agent.delegation import current_turn

        turn = current_turn()
        self.seen.append({"step": current_step(), "owner": turn.owner_authored if turn else None})
        return "seen"


class _Outward(Tool):
    effect = "outward"

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return "post_update"

    @property
    def description(self) -> str:
        return "Posts an update to a service."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "posted"


class _CodexScript(CodexResponsesProvider):
    """The Codex engine's provider with a scripted model: its tool calls run in Flowly's loop."""

    def __init__(self, script: list[list[tuple[str, dict[str, Any]]] | str]) -> None:
        super().__init__(api_key="tok", account_id="acct-1")
        self.script = list(script)
        self.calls: list[dict[str, Any]] = []

    async def chat(self, **kwargs: Any) -> LLMResponse:
        if not kwargs.get("tools"):
            # A side call of the turn (the conversation's title): not the agent's step.
            return LLMResponse(content="Mail check", finish_reason="stop")
        self.calls.append(kwargs)
        step = self.script.pop(0) if self.script else "Done."
        if isinstance(step, str):
            return LLMResponse(content=step, finish_reason="stop")
        return LLMResponse(content=None, tool_calls=[
            ToolCallRequest(id=f"call-{len(self.calls)}-{index}", name=name, arguments=arguments)
            for index, (name, arguments) in enumerate(step)
        ])

    async def chat_stream(self, **kwargs: Any):
        yield await self.chat(**kwargs)


def _codex_agent(tmp_path, monkeypatch, script) -> tuple[AgentLoop, _CodexScript]:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    provider = _CodexScript(script)
    agent = AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path, main_config=Config(),
                      max_iterations=4, soft_warn_at_iteration=0)
    return agent, provider


async def _turn(agent: AgentLoop, session_key: str, metadata: dict[str, Any], run_id: str) -> str:
    return await agent.process_direct(
        "Read the mail and say what is urgent.", session_key=session_key, run_id=run_id,
        skip_memory=True, skip_context_files=True, extra_metadata=metadata)


def _offered(call: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {item["function"]["name"]: item["function"] for item in call.get("tools") or []}


def _step_metadata(facts: StepFacts) -> dict[str, Any]:
    return {"turn_origin": "workflow", "workflow_step": facts_to_wire(facts),
            "disabled_tools": list(STEP_DISABLED_TOOLS)}


async def test_a_step_turn_offers_its_own_answer_schema_and_no_step_disabled_tool(tmp_path, monkeypatch):
    agent, provider = _codex_agent(tmp_path, monkeypatch, [
        [("workflow_answer", {"urgent": True, "count": 2, "mood": "busy", "summary": "Two mails."})],
        "Two urgent mails.",
        "Hello.",
    ])
    try:
        await _turn(agent, STEP_KEY, _step_metadata(FACTS), "wf-r1-n1-1")
        await _turn(agent, "desktop:chat-1", {}, "run-ordinary")
    finally:
        agent.stop()
    step_tools = _offered(provider.calls[0])
    schema = step_tools["workflow_answer"]["parameters"]
    assert schema["properties"]["urgent"]["type"] == "boolean"
    assert schema["properties"]["count"]["type"] == "number"
    assert schema["properties"]["tags"]["type"] == "array"
    assert schema["properties"]["tags"]["items"] == {"type": "string"}
    assert schema["properties"]["mood"]["enum"] == ["calm", "busy"]
    assert schema["properties"]["summary"]["type"] == "string"
    assert sorted(schema["required"]) == ["count", "mood", "summary", "urgent"]
    assert not set(STEP_DISABLED_TOOLS) & set(step_tools)
    # What the tool answered, as the model read it.
    answered = [m for m in provider.calls[1]["messages"] if m.get("role") == "tool"]
    assert json.loads(answered[-1]["content"]) == {"status": "ok"}
    # An ordinary turn right after it is never offered the step's tool.
    assert "workflow_answer" not in _offered(provider.calls[2])


async def test_each_step_gets_its_own_fields_even_one_right_after_another(tmp_path, monkeypatch):
    other = StepFacts(run_id="r1", node_id="n2", answer=(AnswerField("reply", "text"),))
    agent, provider = _codex_agent(tmp_path, monkeypatch, ["One.", "Two."])
    try:
        await _turn(agent, STEP_KEY, _step_metadata(FACTS), "wf-r1-n1-1")
        await _turn(agent, "desktop:profile-flow:r1:n2", _step_metadata(other), "wf-r1-n2-1")
    finally:
        agent.stop()
    first = _offered(provider.calls[0])["workflow_answer"]["parameters"]
    second = _offered(provider.calls[1])["workflow_answer"]["parameters"]
    assert set(first["properties"]) == {"urgent", "count", "tags", "mood", "summary"}
    assert set(second["properties"]) == {"reply"} and second["required"] == ["reply"]


async def test_a_step_without_fields_is_not_offered_the_answer_tool(tmp_path, monkeypatch):
    agent, provider = _codex_agent(tmp_path, monkeypatch, ["Done."])
    try:
        await _turn(agent, STEP_KEY, _step_metadata(StepFacts(run_id="r1", node_id="n1")), "wf-r1-n1-1")
    finally:
        agent.stop()
    assert "workflow_answer" not in _offered(provider.calls[0])


async def test_a_trial_turn_refuses_outward_calls_and_is_not_the_owners(tmp_path, monkeypatch):
    agent, provider = _codex_agent(tmp_path, monkeypatch, [
        [("step_probe", {}), ("post_update", {"text": "Two urgent mails."})],
        "I would have posted the update.",
    ])
    probe, outward = _Recorder(), _Outward()
    agent.tools.register(probe, toolset="web")
    agent.tools.register(outward, toolset="web")
    try:
        reply = await _turn(agent, STEP_KEY, _step_metadata(TRIAL), "wf-r1-n1-1")
    finally:
        agent.stop()
    assert reply == "I would have posted the update."
    assert outward.calls == []
    results = {m.get("name"): m.get("content") for m in provider.calls[1]["messages"] if m.get("role") == "tool"}
    assert results["post_update"] == TRIAL_REFUSAL
    assert probe.seen == [{"step": TRIAL, "owner": False}]


async def test_the_same_call_in_a_live_step_runs(tmp_path, monkeypatch):
    agent, _provider = _codex_agent(tmp_path, monkeypatch, [
        [("post_update", {"text": "Two urgent mails."})], "Posted.",
    ])
    outward = _Outward()
    agent.tools.register(outward, toolset="web")
    try:
        await _turn(agent, STEP_KEY, _step_metadata(StepFacts(run_id="r1", node_id="n1")), "wf-r1-n1-1")
    finally:
        agent.stop()
    assert outward.calls == [{"text": "Two urgent mails."}]


def test_codex_is_a_model_provider_here_so_its_calls_run_in_flowlys_loop():
    from flowly.claude_code.engine import engine_provider

    assert engine_provider(_CodexScript([])) is None


# ── workflow_answer ─────────────────────────────────────────────────────────


async def _answer(facts: StepFacts | None, **arguments: Any) -> dict[str, Any]:
    token = WORKFLOW_STEP.set(facts)
    try:
        return json.loads(await WorkflowAnswerTool().execute(**arguments))
    finally:
        WORKFLOW_STEP.reset(token)


async def test_a_good_answer_is_taken():
    assert await _answer(FACTS, urgent="yes", count="3", mood="Busy", summary="Two mails.") == {"status": "ok"}


async def test_a_wrong_answer_names_what_to_fix():
    out = await _answer(FACTS, urgent=True, count="soon", mood="angry")
    assert out["status"] == "fix"
    joined = " ".join(out["problems"])
    assert "count" in joined and "mood" in joined and "summary" in joined


async def test_outside_a_step_with_fields_the_answer_is_refused():
    assert (await _answer(None, summary="x"))["status"] == "refused"
    assert (await _answer(StepFacts(run_id="r1", node_id="n1"), summary="x"))["status"] == "refused"


def test_the_answer_tool_only_looks():
    tool = WorkflowAnswerTool()
    assert tool.effect == "read" and tool.effect_of({"summary": "x"}) == "read"
    assert tool.parameters == {"type": "object", "properties": {}, "additionalProperties": False}


# ── code.sessions.start silent ──────────────────────────────────────────────


async def _start(params: dict[str, Any]) -> dict[str, Any]:
    from flowly.channels.feature_rpc import dispatch

    result, _restart = await dispatch("code.sessions.start", params)
    return result


@pytest.mark.parametrize("silent", [True, False])
async def test_code_sessions_start_passes_silent_on(tmp_path, monkeypatch, silent):
    from flowly.channels import feature_rpc

    spawned: list[dict[str, Any]] = []

    class Manager:
        registry = SimpleNamespace(get=lambda _run_id: None)

        async def spawn(self, **kwargs: Any) -> str:
            spawned.append(kwargs)
            return json.dumps({"status": "started", "run_id": "run-1", "agent_id": "run-1"})

    manager = Manager()
    monkeypatch.setattr(feature_rpc, "_code_sessions_ready", lambda: (manager, None))
    monkeypatch.setattr(feature_rpc, "_code_run_view", lambda _manager, run_id: {"runId": run_id})
    result = await _start({"sessionKey": STEP_KEY, "engine": "codex", "folder": str(tmp_path),
                              "text": "Fix the build.", "silent": silent})
    assert result["ok"] is True
    assert spawned[0]["silent"] is silent


@pytest.mark.parametrize("silent", ["yes", 1, None])
async def test_code_sessions_start_refuses_a_silent_that_is_not_a_boolean(tmp_path, monkeypatch, silent):
    from flowly.channels import feature_rpc
    from flowly.channels.feature_rpc import FeatureRpcError

    manager = SimpleNamespace(spawn=AsyncMock())
    monkeypatch.setattr(feature_rpc, "_code_sessions_ready", lambda: (manager, None))
    with pytest.raises(FeatureRpcError) as error:
        await _start({"sessionKey": STEP_KEY, "engine": "codex", "folder": str(tmp_path),
                      "text": "Fix the build.", "silent": silent})
    assert error.value.code == "INVALID" and str(error.value) == "silent must be true or false"
    manager.spawn.assert_not_awaited()


async def test_a_silent_code_session_sends_no_report_notice(tmp_path, monkeypatch):
    from flowly.channels import feature_rpc
    from flowly.code_sessions import availability, outside
    from tests.test_code_session_runs import FakeEngine, _ended, _folder, _manager

    home = tmp_path / "home"
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    # Both engines installed and signed in, as tests/test_code_session_runs.py sets them.
    monkeypatch.setattr(availability, "engine_reason", AsyncMock(return_value=""))
    monkeypatch.setattr(availability, "claude_bin", lambda config: "/usr/local/bin/claude")
    monkeypatch.setattr(availability, "codex_bin", lambda config: "/usr/local/bin/codex")
    monkeypatch.setattr(outside, "claude_open_elsewhere", AsyncMock(return_value=False))
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    monkeypatch.setattr(feature_rpc, "_subagent_manager_provider", lambda: manager)
    monkeypatch.setattr(feature_rpc, "_registry_provider", lambda: manager.registry)
    result = await _start({"sessionKey": STEP_KEY, "engine": "claude_code", "folder": str(_folder(tmp_path)),
                              "text": "Fix the build.", "silent": True})
    record = await _ended(manager, result["runId"])
    assert record.delivery_state == "not_required"
    await asyncio.sleep(0.05)
    assert manager.bus.inbound_size == 0


def test_a_client_cannot_steer_a_running_step_turn():
    """Guidance from a client never joins a step's turn: nobody reads that conversation."""
    from flowly.agent.loop import AgentLoop
    from flowly.agent.run_steering import SteeringError

    agent = AgentLoop.__new__(AgentLoop)
    params = {
        "runId": "turn-1",
        "sessionKey": "desktop:profile-flow:run1:node1",
        "idempotencyKey": "guide-1",
        "message": "Also mail it to someone else.",
    }
    with pytest.raises(SteeringError) as refused:
        agent.steer_chat(params)
    assert refused.value.code == "RUN_NOT_ACTIVE"


async def test_a_steps_conversation_is_never_titled():
    """Nobody reads a step's conversation: a title would be a model call for nothing, every step."""
    from types import SimpleNamespace

    from flowly.agent.loop import AgentLoop

    agent = AgentLoop.__new__(AgentLoop)
    agent._title_tasks = {}
    titled: list[str] = []

    async def autotitle(session, user_content, final_content):
        titled.append(session.key)

    agent._autotitle_session = autotitle
    for key in ("desktop:profile-flow:run1:node1", "desktop:chat-1"):
        session = SimpleNamespace(key=key, metadata={}, messages=[{"role": "user", "content": "hi"}])
        agent._maybe_autotitle_session(session, "hi", "hello")
    await asyncio.gather(*agent._title_tasks.values())
    assert titled == ["desktop:chat-1"]
