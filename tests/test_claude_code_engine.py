"""An agent's turn runs on Claude Code: the seam, the context, the result."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import flowly.profile as profiles
from flowly.agent.loop import AgentLoop
from flowly.agent.tool_context import tool_execution_scope
from flowly.bus.events import InboundMessage
from flowly.bus.queue import MessageBus
from flowly.claude_code import engine as engine_mod
from flowly.claude_code.engine import (
    ENGINE_NOTE,
    SEED_CHARS,
    engine_effort,
    engine_model,
    resume_id,
    seed_text,
    system_prompt,
    user_blocks,
)
from flowly.config.schema import ClaudeCodeConfig, Config
from flowly.mcp.server.tool_runtime import RuntimeToolBridge
from flowly.providers.base import LLMProvider, LLMResponse
from flowly.providers.claude_code_provider import NO_BACKGROUND_REPLY, ClaudeCodeProvider
from tests.test_claude_code_session import Fake

TEXT_SID = "00000000-0000-4000-8000-000000000001"
TOOL_SID = "00000000-0000-4000-8000-000000000005"
PNG = "iVBORw0KGgo="


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)
    default = tmp_path / "flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    path = profiles.create_profile("ada")
    monkeypatch.setenv("FLOWLY_HOME", str(path))
    return path


@pytest.fixture
def fake(tmp_path):
    directory = tmp_path / "fake"
    directory.mkdir()
    return Fake(directory)


def _provider(fake: Fake, **cfg) -> ClaudeCodeProvider:
    config = ClaudeCodeConfig(claude_bin=str(fake.path), turn_timeout_s=60, **cfg)
    return ClaudeCodeProvider(config=config, claude_bin=str(fake.path))


def _loop(home, provider) -> AgentLoop:
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                     main_config=Config(), max_iterations=3, soft_warn_at_iteration=0)


async def _tool_loop(loop: AgentLoop, messages: list[dict], *, scoped=True, **kw):
    session_key = kw.pop("session_key", "web:chat")
    out: dict[str, Any] = {"state": {}, "journal": [], "error": {}}

    async def go():
        return await loop._run_llm_tool_loop(
            messages=messages, turn_content="", session_key=session_key, tool_platform="web",
            provider_state=kw.pop("provider_state", {}), provider_state_out=out["state"],
            turn_messages_out=out["journal"], error_out=out["error"], **kw)

    if scoped:
        with tool_execution_scope(session_key, allowed_tools=frozenset(loop.tools.tool_names)):
            result = await go()
    else:
        result = await go()
    return result, out


def _msgs(content: Any = "hello") -> list[dict]:
    return [{"role": "system", "content": "You are Ada, Hakan's personal agent."},
            {"role": "user", "content": "earlier question"},
            {"role": "assistant", "content": "earlier answer"},
            {"role": "user", "content": content}]


# ── the whole turn ────────────────────────────────────────────────────────


async def test_turn_runs_on_claude_code_and_saves_pairs(home, fake):
    fake.play("replay:tool_turn")
    loop = _loop(home, _provider(fake))
    try:
        out = await loop._process_message(InboundMessage(channel="web", sender_id="owner", chat_id="chat",
                                                         content="print probe"))
        session = loop.sessions.get_or_create("web:chat")
        saved = session.messages
        continuity = dict(session.metadata.get("provider_continuity") or {})
        fake.play("replay:text_turn")
        await loop._process_message(InboundMessage(channel="web", sender_id="owner", chat_id="chat",
                                                   content="again"))
    finally:
        loop.stop()
    assert out is not None and out.content == "probe"
    calls = [m for m in saved if m.get("role") == "assistant" and m.get("tool_calls")]
    results = [m for m in saved if m.get("role") == "tool"]
    assert calls[0]["tool_calls"][0]["function"]["name"] == "claude_bash"
    assert results[0]["tool_call_id"] == calls[0]["tool_calls"][0]["id"]
    assert continuity == {"provider": "claude_code", "continuity_id": TOOL_SID}
    first, second = (r["argv"] for r in fake.records())
    assert "--session-id" in first
    assert second[second.index("--resume") + 1] == TOOL_SID
    # An ordinary turn (no allowlist) lends Flowly's tools too.
    assert "flowly-agent" in fake.records()[0]["mcp"]["mcpServers"]


async def test_seam_untouched_for_other_providers(home, monkeypatch):
    class Plain(LLMProvider):
        def __init__(self):
            super().__init__(api_key="test")

        def get_default_model(self):
            return "test/model"

        async def chat(self, *args, **kwargs):
            return LLMResponse(content="plain answer")

    async def tripwire(*args, **kwargs):
        raise AssertionError("the engine ran for a model provider")

    monkeypatch.setattr(engine_mod, "run_engine_turn", tripwire)
    loop = _loop(home, Plain())
    try:
        (final, *_rest), _out = await _tool_loop(loop, _msgs())
    finally:
        loop.stop()
    assert final == "plain answer"


async def test_system_messages_go_to_prompt_file_not_stdin(home, fake):
    loop = _loop(home, _provider(fake))
    messages = _msgs("what now?")
    messages.insert(1, {"role": "system", "content": "GUIDANCE-FOR-THIS-TURN"})
    try:
        (final, *_rest), out = await _tool_loop(loop, messages)
    finally:
        loop.stop()
    rec = fake.records()[0]
    assert rec["prompt"].startswith("You are Ada, Hakan's personal agent.\n\nGUIDANCE-FOR-THIS-TURN")
    assert rec["prompt"].endswith(ENGINE_NOTE)
    sent = str(rec["stdin"])
    assert "GUIDANCE" not in sent and "personal agent" not in sent
    blocks = rec["stdin"]["message"]["content"]
    assert blocks[0]["text"].startswith("<earlier_conversation>")  # a new conversation is seeded
    assert "Owner: earlier question" in blocks[0]["text"] and "You: earlier answer" in blocks[0]["text"]
    assert blocks[-1] == {"type": "text", "text": "what now?"}
    assert final == "ready"
    assert out["state"] == {"provider": "claude_code", "continuity_id": TEXT_SID}


async def test_image_part_becomes_anthropic_block(home, fake):
    loop = _loop(home, _provider(fake))
    content = [{"type": "text", "text": "what is this?"},
               {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{PNG}"}}]
    try:
        await _tool_loop(loop, _msgs(content))
    finally:
        loop.stop()
    blocks = fake.records()[0]["stdin"]["message"]["content"]
    assert blocks[-1] == {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": PNG}}
    assert user_blocks([{"type": "image_url", "image_url": {"url": "https://x.test/a.png"}}]) == [
        {"type": "image", "source": {"type": "url", "url": "https://x.test/a.png"}}]


async def test_auth_error_reply_text(home, fake):
    fake.play("replay:signed_out")
    loop = _loop(home, _provider(fake))
    try:
        (final, *_rest), out = await _tool_loop(loop, _msgs())
    finally:
        loop.stop()
    assert final == ("Claude Code is signed out on this computer\n\n"
                     "Sign in again from Providers, then try again.")
    assert out["error"]["code"] == "CLAUDE_CODE_SIGNED_OUT"
    assert out["error"]["category"] == "auth" and out["error"]["retryable"] is False


async def test_turn_inside_the_sandbox_says_to_restart_and_starts_nothing(home, fake, monkeypatch):
    monkeypatch.setenv("FLOWLY_SANDBOX_WRAPPED", "1")
    loop = _loop(home, _provider(fake))
    steering = loop._steering()
    try:
        with steering.register("run-1", "web:chat", lambda message, receipt: None):
            steering.runs["run-1"].pending.append({"role": "user", "content": "also check the logs"})
            (final, *_rest), out = await _tool_loop(loop, _msgs(), outbound_run_id="run-1")
            waiting = list(steering.runs["run-1"].pending)
    finally:
        loop.stop()
    assert final.startswith("Claude Code can't run inside Flowly's sandbox\n\n")
    assert "Restart the agent" in final
    assert out["error"]["code"] == "CLAUDE_CODE_SANDBOXED" and out["error"]["retryable"] is False
    assert out["state"] == {}
    assert fake.records() == []
    assert waiting == [{"role": "user", "content": "also check the logs"}]


async def test_resumes_only_its_own_conversation(home, fake):
    loop = _loop(home, _provider(fake))
    try:
        await _tool_loop(loop, _msgs(), provider_state={"provider": "claude_code", "continuity_id": "abc"})
        await _tool_loop(loop, _msgs(), provider_state={"provider": "openai_codex", "continuity_id": "zzz"})
    finally:
        loop.stop()
    first, second = (r["argv"] for r in fake.records())
    assert first[first.index("--resume") + 1] == "abc"
    assert "--resume" not in second and "zzz" not in second


# ── tools ─────────────────────────────────────────────────────────────────


async def test_memory_tools_in_grant(home):
    loop = _loop(home, _provider_stub())
    try:
        assert {"memory_search", "memory_get", "memory_append"} <= set(loop.tools.tool_names)
        bridge = RuntimeToolBridge(loop)
        with_memory = bridge.create_grant("web:chat", allow_writes=True, include_memory=True, allow_empty=True)
        read_only = bridge.create_grant("web:chat", allow_writes=False, include_memory=True, allow_empty=True)
        without = bridge.create_grant("web:chat", allow_writes=True, allow_empty=True)
    finally:
        loop.stop()
    assert {"memory_search", "memory_get", "memory_append"} <= set(with_memory["tools"])
    assert "memory_search" in read_only["tools"] and "memory_append" not in read_only["tools"]
    assert not {"memory_search", "memory_get", "memory_append"} & set(without["tools"])


async def test_flowly_tools_reach_claude_code_through_the_grant(home, fake, monkeypatch):
    granted = _grant_spy(monkeypatch)
    loop = _loop(home, _provider(fake))
    try:
        await _tool_loop(loop, _msgs())
    finally:
        loop.stop()
    server = fake.records()[0]["mcp"]["mcpServers"]["flowly-agent"]
    assert server["type"] == "stdio" and "FLOWLY_TOOL_BRIDGE_GRANT" in server["env"]
    assert {"memory_search", "memory_get", "memory_append", "web_search"} <= set(granted[0])


async def test_turn_without_tools_runs_with_none(home, fake):
    loop = _loop(home, _provider(fake))
    try:
        await _tool_loop(loop, _msgs(), tools_allowed=False)
    finally:
        loop.stop()
    argv = fake.records()[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "--mcp-config" not in argv


def _grant_spy(monkeypatch) -> list:
    granted = []
    create = RuntimeToolBridge.create_grant

    def spy(self, *args, **kwargs):
        grant = create(self, *args, **kwargs)
        granted.append(set(grant["tools"]))
        return grant

    monkeypatch.setattr(RuntimeToolBridge, "create_grant", spy)
    return granted


async def test_system_turn_gets_the_tools_flowly_would_offer(home, fake, monkeypatch):
    granted = _grant_spy(monkeypatch)
    loop = _loop(home, _provider(fake))
    try:
        (final, *_rest), _out = await _tool_loop(loop, _msgs(), scoped=False)
    finally:
        loop.stop()
    assert "flowly-agent" in fake.records()[0]["mcp"]["mcpServers"]
    assert "web_search" in granted[0] and final == "ready"


async def test_turn_runs_without_flowly_tools_when_the_bridge_fails(home, fake, monkeypatch):
    from flowly.mcp.server import managed_tools
    from flowly.mcp.server.tool_runtime import ToolBridgeError

    def refuse(*args, **kwargs):
        raise ToolBridgeError("Too many active tool grants")

    monkeypatch.setattr(managed_tools, "managed_tool_launch", refuse)
    loop = _loop(home, _provider(fake))
    try:
        (final, *_rest), out = await _tool_loop(loop, _msgs())
    finally:
        loop.stop()
    assert "--mcp-config" not in fake.records()[0]["argv"]
    assert final == "ready" and out["error"] == {}


async def test_allowlist_and_disabled_tools_narrow_the_grant(home, fake, monkeypatch):
    granted = _grant_spy(monkeypatch)
    loop = _loop(home, _provider(fake))
    try:
        with tool_execution_scope("web:chat", allowed_tools=frozenset({"web_search", "memory_search"})):
            await _tool_loop(loop, _msgs(), scoped=False, disabled_tools=["memory_search"])
    finally:
        loop.stop()
    assert granted == [{"web_search"}]


# ── workflow steps ────────────────────────────────────────────────────────
#
# Claude Code runs its own tools (Bash, Write, WebFetch…) without passing them
# through Flowly's registry, so a trial cannot hold them back: a trial step on
# a Claude Code agent with tools is refused before anything starts. Flowly's
# own tools reach Claude Code through a grant made inside the turn, and the
# step travels with that grant: a trial refuses them as Flowly's loop does.


def _bound(facts):
    from flowly.workflows.step_binding import WORKFLOW_STEP

    class Bound:
        def __enter__(self):
            self.token = WORKFLOW_STEP.set(facts)

        def __exit__(self, *exc):
            WORKFLOW_STEP.reset(self.token)

    return Bound()


TRIAL_STEP_KEY = "desktop:profile-flow:r1:n1"


async def test_a_trial_step_is_refused_before_claude_code_starts(home, fake):
    from flowly.workflows.step_binding import StepFacts

    loop = _loop(home, _provider(fake))
    try:
        with _bound(StepFacts(run_id="r1", node_id="n1", trial=True)):
            (final, results, names, _usage, _messages), out = await _tool_loop(
                loop, _msgs(), session_key=TRIAL_STEP_KEY)
    finally:
        loop.stop()
    assert fake.records() == []
    assert out["error"]["code"] == "CLAUDE_CODE_NO_TRIAL" and out["error"]["retryable"] is False
    assert out["error"]["message"] == engine_mod.NO_TRIAL_MESSAGE
    assert final == f"{engine_mod.NO_TRIAL_TITLE}\n\n{engine_mod.NO_TRIAL_MESSAGE}"
    assert results == [] and names == [] and out["state"] == {}


async def test_a_trial_step_without_tools_and_a_live_step_run(home, fake):
    from flowly.workflows.step_binding import StepFacts

    loop = _loop(home, _provider(fake))
    try:
        with _bound(StepFacts(run_id="r1", node_id="n1", trial=True)):
            (no_tools, *_rest), _out = await _tool_loop(loop, _msgs(), session_key=TRIAL_STEP_KEY,
                                                        tools_allowed=False)
        with _bound(StepFacts(run_id="r1", node_id="n1", trial=False)):
            (live, *_rest), out = await _tool_loop(loop, _msgs(), session_key=TRIAL_STEP_KEY)
    finally:
        loop.stop()
    assert no_tools == "ready" and live == "ready" and out["error"] == {}
    first, second = (record["argv"] for record in fake.records())
    assert first[first.index("--tools") + 1] == ""
    assert "--mcp-config" in second


async def test_a_grant_made_in_a_trial_step_refuses_outward_flowly_tools(home):
    from flowly.agent.tools.effects import TRIAL_REFUSAL
    from flowly.workflows.step_binding import StepFacts, current_step

    loop = _loop(home, _provider_stub())
    sent = home / "workspace" / "report.txt"
    sent.parent.mkdir(parents=True, exist_ok=True)
    sent.write_text("report")
    tool = loop.tools.get("send_file")
    ran: list[dict] = []

    async def execute(**kwargs):
        ran.append(kwargs)
        return "sent"

    tool.execute = execute
    bridge = RuntimeToolBridge(loop)
    try:
        with tool_execution_scope(TRIAL_STEP_KEY, allowed_tools=frozenset(loop.tools.tool_names)):
            with _bound(StepFacts(run_id="r1", node_id="n1", trial=True)):
                grant = bridge.create_grant(TRIAL_STEP_KEY, allow_writes=True, include_memory=True)
        # Claude Code's call arrives over HTTP, outside the turn's own task.
        assert current_step() is None and "send_file" in grant["tools"]
        refused = await bridge.call(grant["token"], "call-1", "send_file", {"paths": [str(sent)]})
    finally:
        await bridge.close()
        loop.stop()
    assert ran == []
    assert refused["content"][0]["text"] == TRIAL_REFUSAL


# ── messages sent meanwhile, stopping ─────────────────────────────────────


async def test_guidance_taken_before_start_joins_the_turn_and_later_waits(home, fake):
    loop = _loop(home, _provider(fake))
    steering = loop._steering()
    try:
        with steering.register("run-1", "web:chat", lambda message, receipt: None):
            steering.runs["run-1"].pending.append({"role": "user", "content": "also check the logs"})
            await _tool_loop(loop, _msgs(), outbound_run_id="run-1")
            accepting = steering.runs["run-1"].accepting
    finally:
        loop.stop()
    blocks = fake.records()[0]["stdin"]["message"]["content"]
    assert blocks[-1]["text"].endswith("also check the logs")
    assert accepting is False


async def test_stopped_turn_returns_no_error(home, fake):
    fake.play("slow")
    loop = _loop(home, _provider(fake))

    async def stop_soon():
        await asyncio.sleep(0.5)
        loop._run_aborts.request("run-2")

    try:
        stopper = asyncio.create_task(stop_soon())
        (final, *_rest), out = await asyncio.wait_for(
            _tool_loop(loop, _msgs(), outbound_run_id="run-2"), timeout=20)
        await stopper
    finally:
        loop.stop()
    assert final == "" and out["error"] == {}
    # Claude Code kept the conversation it started; the next turn resumes it.
    assert out["state"] == {"provider": "claude_code", "continuity_id": "s-fake"}


# ── background work, mapping ──────────────────────────────────────────────


async def test_background_call_without_another_provider_is_an_error_reply(home, fake):
    provider = _provider(fake)
    response = await provider.chat(messages=[{"role": "user", "content": "title?"}])
    assert response.finish_reason == "error" and response.content == NO_BACKGROUND_REPLY


def test_model_and_effort_mapping(fake):
    provider = _provider(fake, model="sonnet")
    assert engine_model("opus", provider) == "opus"
    assert engine_model("gpt-5.5", provider) == "sonnet"  # a cron job's other model
    assert engine_model("gpt-5.5", _provider(fake)) == ""
    for asked, sent in (("", ""), ("none", "low"), ("minimal", "low"), ("high", "high"), ("ultra", "max")):
        provider.reasoning_effort = asked
        assert engine_effort(provider) == sent


def test_seed_keeps_the_latest_words_only():
    history = [{"role": "system", "content": "prompt"}]
    history += [{"role": "user" if i % 2 == 0 else "assistant", "content": f"m{i} " + "x" * 2000}
                for i in range(60)]
    history += [{"role": "tool", "tool_call_id": "t", "content": "secret tool output"},
                {"role": "user", "content": "now"}]
    seed = seed_text(history)
    assert len(seed) <= SEED_CHARS
    assert "m59 " in seed and "m0 " not in seed
    assert "secret tool output" not in seed
    assert seed.split("\n\n")[-1].startswith("You: m59 ")  # the turn's own message is not history
    assert system_prompt(history).startswith("prompt\n\n")


def test_resume_id_needs_claude_codes_own_state():
    assert resume_id({"provider": "claude_code", "continuity_id": "s"}) == "s"
    assert resume_id({"provider": "claude_code", "continuity_id": ""}) is None
    assert resume_id({"provider": "openai_codex", "continuity_id": "s"}) is None
    assert resume_id(None) is None


def _provider_stub() -> ClaudeCodeProvider:
    return ClaudeCodeProvider(config=ClaudeCodeConfig(), claude_bin="/nonexistent/claude")
