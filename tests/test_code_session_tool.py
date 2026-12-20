"""The agent starts a code session only on the owner's own words.

``code_session`` and ``agent_followup`` to a code session check the owner's
quoted words against what the owner wrote (flowly.agent.delegation); a turn
the owner did not write never starts one. The result notice names the
engine and folder and asks the agent to pass a question on.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flowly.bus.events import InboundMessage
from flowly.bus.queue import MessageBus
from flowly.providers.base import LLMProvider, LLMResponse, ToolCallRequest

from flowly.agent.delegation import DelegationTurn, delegation_turn_scope
from flowly.agent.loop import _GOAL_BASE_USER_EPOCH, _GOAL_CONTINUATION_ID, AgentLoop
from flowly.agent.subagent import notice_run_ids
from flowly.agent.tools.agent_tools import AgentCloseTool, AgentFollowupTool
from flowly.agent.tools.code_session import NOT_ASKED, NOT_IN_GOAL, OWNER_ONLY, CodeSessionTool
from flowly.agent.tools.registry import ToolRegistry

from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    CHAT,
    FakeEngine,
    _config,
    _ended,
    _folder,
    _idle,
    _manager,
    _spawn,
    engines_here,
    home,
)

ASK = "Claude Code'a söyle, flowly-bots-desktop'ta video önizleme hatasını düzeltsin"


def _turn(owner_text: str = ASK, *, owner_authored: bool = True) -> DelegationTurn:
    return DelegationTurn(owner_text=owner_text, owner_authored=owner_authored, session_key=CHAT,
                          origin_channel="desktop", origin_chat_id="chat-1")


async def _call(tool, turn: DelegationTurn, **arguments) -> dict:
    with delegation_turn_scope(turn):
        return json.loads(await tool.execute(**arguments))


def _arguments(folder: Path, **changes) -> dict:
    return {"title": "Video preview fix", "task": "Fix the video preview in the media panel.",
            "engine": "claude_code", "folder": str(folder), "owner_request": ASK, **changes}


# ── code_session ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_refused_without_the_owners_words(tmp_path, home):
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    tool = CodeSessionTool(manager)
    for request in ("Use Claude Code for the bug", "", None):
        out = await _call(tool, _turn("can you look at the video preview?"),
                          **_arguments(_folder(tmp_path), owner_request=request))
        assert out == {"status": "refused", "error": NOT_ASKED}
    assert manager.registry.all() == [] and engine.calls == []


@pytest.mark.asyncio
async def test_refused_in_a_turn_the_owner_did_not_write(tmp_path, home):
    manager = _manager(home, tmp_path)
    tool = CodeSessionTool(manager)
    # A result arriving, a goal, a scheduled run: the quote matches, but nobody asked.
    out = await _call(tool, _turn(owner_authored=False), **_arguments(_folder(tmp_path)))
    assert out["status"] == "refused" and manager.registry.all() == []
    # No turn at all (a call from outside a conversation turn).
    out = json.loads(await tool.execute(**_arguments(_folder(tmp_path))))
    assert out["status"] == "refused"


@pytest.mark.asyncio
async def test_starts_with_the_owners_words(tmp_path, home):
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    folder = _folder(tmp_path)
    out = await _call(CodeSessionTool(manager), _turn(),
                      **_arguments(folder, permission="ask", model="opus", effort="high"))
    assert out["status"] == "started" and out["engine"] == "claude_code" and out["cwd"] == str(folder)
    record = await _ended(manager, out["run_id"])
    assert record.origin == "owner" and record.outcome == "ok" and record.display_name == "Video preview fix"
    thread = manager.registry.get_thread(out["agent_id"])
    assert (thread.permission, thread.engine_model, thread.engine_effort) == ("ask", "opus", "high")
    assert engine.calls[0]["text"] == "Fix the video preview in the media panel."


@pytest.mark.asyncio
async def test_a_short_yes_to_the_agents_offer_counts(tmp_path, home):
    manager = _manager(home, tmp_path)
    turn = DelegationTurn(owner_text="evet", owner_authored=True, session_key=CHAT,
                          conversation=(("user", "video önizleme bozuk"),
                                        ("assistant", "Claude Code'a vereyim mi?")))
    out = await _call(CodeSessionTool(manager), turn, **_arguments(_folder(tmp_path), owner_request="evet"))
    assert out["status"] == "started"
    await _idle(manager)


@pytest.mark.asyncio
async def test_an_offer_starts_nothing_and_needs_no_owner_words(tmp_path, home):
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    folder = _folder(tmp_path)
    # The owner asked for the fix, not for Claude Code: the agent may offer, never start.
    out = await _call(CodeSessionTool(manager), _turn("flowly-app'te fiyat sayfası bozuk, düzeltir misin?"),
                      **_arguments(folder, owner_request=None, offer=True))
    assert out["status"] == "offered" and out["engine"] == "claude_code"
    assert out["folder"] == str(folder.resolve()) and out["title"] == "Video preview fix"
    assert manager.registry.all() == [] and engine.calls == []


@pytest.mark.asyncio
async def test_an_offer_only_in_a_turn_the_owner_wrote(tmp_path, home):
    manager = _manager(home, tmp_path)
    tool = CodeSessionTool(manager)
    out = await _call(tool, _turn(owner_authored=False), **_arguments(_folder(tmp_path), offer=True))
    assert out["status"] == "refused"
    out = json.loads(await tool.execute(**_arguments(_folder(tmp_path), offer=True)))
    assert out["status"] == "refused"


@pytest.mark.asyncio
async def test_an_offer_the_owner_could_not_take_is_refused(tmp_path, home, monkeypatch):
    from flowly.code_sessions import availability

    manager = _manager(home, tmp_path)
    tool = CodeSessionTool(manager)
    turn = _turn("fiyat sayfasını düzelt")
    # A folder the session may not use: refused now, so no button is ever shown for it.
    out = await _call(tool, turn, **_arguments(Path.home(), offer=True))
    assert out["status"] == "refused" and out["code"] == "folder_too_broad"
    out = await _call(tool, turn, **_arguments(tmp_path / "missing", offer=True))
    assert out["status"] == "refused" and out["code"] == "folder_missing"

    async def signed_out(config, engine):
        return "signed_out"

    monkeypatch.setattr(availability, "engine_reason", signed_out)
    out = await _call(tool, turn, **_arguments(_folder(tmp_path), offer=True))
    assert out["status"] == "refused" and out["code"] == "signed_out"


def test_the_offer_costs_little_in_the_tool_schema():
    tool = CodeSessionTool(SimpleNamespace(code_config=lambda: None))
    schema = json.dumps({"description": tool.description, "parameters": tool.parameters})
    # The whole tool stays small: it rides on every request while code sessions are on.
    assert len(schema) < 2300
    assert "offer" in tool.parameters["properties"] and "owner_request" not in tool.parameters["required"]


@pytest.mark.asyncio
async def test_a_bad_folder_is_refused_with_its_reason(tmp_path, home):
    manager = _manager(home, tmp_path)
    tool = CodeSessionTool(manager)
    out = await _call(tool, _turn(), **_arguments(Path.home()))
    assert out["status"] == "refused" and out["code"] == "folder_too_broad"
    out = await _call(tool, _turn(), **_arguments(tmp_path / "missing"))
    assert out["status"] == "refused" and out["code"] == "folder_missing"
    assert manager.registry.all() == []


@pytest.mark.asyncio
async def test_an_engine_that_cannot_run_is_refused_with_why(tmp_path, home, monkeypatch):
    from flowly.code_sessions import availability

    async def signed_out(config, engine):
        return "signed_out"

    monkeypatch.setattr(availability, "engine_reason", signed_out)
    manager = _manager(home, tmp_path)
    out = await _call(CodeSessionTool(manager), _turn(), **_arguments(_folder(tmp_path), engine="codex"))
    assert out == {"status": "refused", "code": "signed_out",
                   "error": "Codex is not signed in on this computer. Sign in to Codex, then try again."}


@pytest.mark.asyncio
async def test_bad_effort_or_permission_is_refused(tmp_path, home):
    manager = _manager(home, tmp_path)
    tool = CodeSessionTool(manager)
    assert (await _call(tool, _turn(), **_arguments(_folder(tmp_path), effort="ultra", engine="codex")))[
        "error"] == "Codex takes effort none, minimal, low, medium, high, xhigh, max."
    assert (await _call(tool, _turn(), **_arguments(_folder(tmp_path), permission="never")))[
        "status"] == "refused"


# ── Registration ─────────────────────────────────────────────────────────────

def _registry(config, monkeypatch, *, cloud: bool = False) -> ToolRegistry:
    if cloud:
        monkeypatch.setenv("FLY_APP_NAME", "flowly-cloud")
    # The manager reads the switch live (code_config), as in production.
    stub = SimpleNamespace(_main_config=config, tools=ToolRegistry(),
                           subagents=SimpleNamespace(code_config=lambda: config))
    AgentLoop._register_code_session_tool(stub)
    return stub.tools


def test_registered_wherever_it_can_run_and_offered_only_while_on(monkeypatch):
    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)
    config = _config()
    tools = _registry(config, monkeypatch)
    assert tools.has("code_session") and tools.is_available("code_session")
    # Turned off from the app: still registered, no longer offered; on again, offered again.
    config.tools.code_sessions.enabled = False
    tools.invalidate_availability("code_session")
    assert tools.has("code_session") and not tools.is_available("code_session")
    config.tools.code_sessions.enabled = True
    tools.invalidate_availability("code_session")
    assert tools.is_available("code_session")
    off = _config()
    off.tools.code_sessions.enabled = False
    assert _registry(off, monkeypatch).has("code_session")
    assert not _registry(off, monkeypatch).is_available("code_session")
    assert not _registry(None, monkeypatch).has("code_session")
    assert not _registry(_config(), monkeypatch, cloud=True).has("code_session")


# ── agent_followup to a code session ────────────────────────────────────────

@pytest.mark.asyncio
async def test_agent_followup_to_an_engine_thread_needs_the_owners_words(tmp_path, home):
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, out["run_id"])
    tool = AgentFollowupTool(manager)

    refused = await _call(tool, _turn("thanks, looks good"), to=out["agent_id"], task="Also add a test")
    assert refused["status"] == "refused" and refused["error"] == NOT_ASKED
    refused = await _call(tool, _turn("Claude Code'a bir test de yazdır", owner_authored=False),
                          to=out["agent_id"], task="Also add a test",
                          owner_request="Claude Code'a bir test de yazdır")
    assert refused["status"] == "refused"
    # A goal turn quoting the objective the owner set: still not the owner here.
    goal_turn = DelegationTurn(owner_text="Claude Code'a bir test de yazdır", session_key=CHAT, goal=True,
                               origin_channel="desktop", origin_chat_id="chat-1")
    refused = await _call(tool, goal_turn, to=out["agent_id"], task="Also add a test",
                          owner_request="Claude Code'a bir test de yazdır")
    assert refused["status"] == "refused" and refused["error"] == NOT_IN_GOAL
    assert len(engine.calls) == 1

    started = await _call(tool, _turn("Claude Code'a bir test de yazdır"), to=out["agent_id"],
                          task="Also add a test", owner_request="Claude Code'a bir test de yazdır",
                          model="some-flowly-model")
    assert started["status"] == "started"
    record = await _ended(manager, started["run_id"])
    assert record.origin == "owner" and record.engine == "claude_code"
    assert engine.calls[1]["session_id"] == "S1" and engine.calls[1]["model"] == ""


@pytest.mark.asyncio
async def test_agent_followup_to_a_flowly_subagent_is_unchanged(tmp_path, home):
    manager = _manager(home, tmp_path)
    out = json.loads(await manager.spawn(task="Look into it", origin="agent", parent_session_key=CHAT))
    await _ended(manager, out["run_id"])
    started = await _call(AgentFollowupTool(manager), _turn("thanks"), to=out["agent_id"], task="Look again")
    assert started["status"] == "started"
    await _ended(manager, started["run_id"])


@pytest.mark.asyncio
async def test_agent_close_leaves_code_sessions_to_the_owner(tmp_path, home):
    manager = _manager(home, tmp_path)
    code = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, code["run_id"])
    sub = json.loads(await manager.spawn(task="Look", origin="agent", parent_session_key=CHAT))
    await _ended(manager, sub["run_id"])
    tool = AgentCloseTool(manager)

    with delegation_turn_scope(_turn("close them")):
        everything = json.loads(await tool.execute(to="all"))
        one = json.loads(await tool.execute(to=[code["agent_id"]]))
    assert [c["agent_id"] for c in everything["closed"]] == [sub["agent_id"]]
    assert one["closed"][0]["status"] == "not_closed"
    assert manager.registry.get_thread(code["agent_id"]).status == "open"


# ── The notice ───────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_notice_names_the_engine_and_folder_and_asks_for_the_question(tmp_path, home):
    manager = _manager(home, tmp_path)
    folder = _folder(tmp_path)
    out = await _spawn(manager, folder)
    record = await _ended(manager, out["run_id"])
    section = manager._notice_section(record, "Fixed it. Should I also update the docs?", "ok", 4000)
    assert section.startswith(f"[Code session 'Fix the media preview bug' (Claude Code in {folder}) "
                              "completed successfully")
    assert "what changed and what is left" in section
    assert "If it ended with a question, put the question to the owner" in section
    assert "Fixed it. Should I also update the docs?" in section


@pytest.mark.asyncio
async def test_a_code_session_notice_is_read_like_a_subagent_notice(tmp_path, home):
    # The report turn and agent_wait find the run in the notice by its
    # opening line. Missed, the result is never recorded delivered and
    # every restart announces it again.
    manager = _manager(home, tmp_path)
    out = await _spawn(manager, _folder(tmp_path))
    record = await _ended(manager, out["run_id"])
    section = manager._notice_section(record, "Done.", "ok", 4000)
    assert notice_run_ids(section) == [out["run_id"]]
    manager.registry.update(out["run_id"], delivery_state="pending")
    assert manager.notice_already_handled(section) is False
    manager.registry.update(out["run_id"], delivery_state="delivered")
    assert manager.notice_already_handled(section) is True


# ── A goal never starts one ──────────────────────────────────────────────────

class _GoalAgent(LLMProvider):
    """The main agent in a goal turn: calls code_session once, quoting the goal."""

    def __init__(self, folder: Path, **extra: Any) -> None:
        super().__init__(api_key="unused")
        self.folder = folder
        self.extra = extra
        self.results: list[dict] = []

    def get_default_model(self) -> str:
        return "m"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        messages = kwargs["messages"]
        tool_rows = [m for m in messages if m.get("role") == "tool"]
        if tool_rows:
            self.results.append(json.loads(tool_rows[-1]["content"]))
            return LLMResponse(content="ok")
        return LLMResponse(content=None, tool_calls=[ToolCallRequest(
            id="c1", name="code_session", arguments=_arguments(self.folder, **self.extra),
        )])


@pytest.mark.asyncio
@pytest.mark.parametrize("extra", [{}, {"offer": True}])
async def test_a_goal_turn_never_starts_or_offers_a_code_session(tmp_path, home, extra):
    # A goal continuation carries the objective the owner once set, and
    # counts as their words for subagents. A code session needs the owner
    # here now: a goal whose text names Claude Code must not start one.
    folder = _folder(tmp_path)
    provider = _GoalAgent(folder, **extra)
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path,
                     main_config=_config(), max_iterations=4, soft_warn_at_iteration=0)
    try:
        loop.subagents.app_config = _config()  # the switch as the owner set it
        loop.subagents.engine_runners = {"claude_code": FakeEngine(), "codex": FakeEngine("T1")}
        loop.tools.invalidate_availability("code_session")
        # A live goal whose objective names Claude Code (what the goal runtime holds).
        goal = SimpleNamespace(goal=ASK, is_active=True, goal_id="g1", to_public_dict=lambda: {})
        loop.goal_runtime = SimpleNamespace(cancel=lambda *_a, **_k: None)
        loop.goal_manager = SimpleNamespace(get=lambda _key: goal,
                                            continuation_prompt=lambda _state: "Continue with the next step.")
        msg = InboundMessage(channel="web", sender_id="goal", chat_id="c", content="",
                             metadata={_GOAL_CONTINUATION_ID: "g1",
                                       _GOAL_BASE_USER_EPOCH: loop.goal_user_epoch("web:c")})
        assert loop._delegation_owner_text(msg) == (ASK, True)  # subagents may still be spawned
        await loop._process_message_in_environment(msg)
        assert provider.results and provider.results[0]["status"] == "refused"
        assert "goal" in provider.results[0]["error"]
        assert not [r for r in loop.subagents.registry.all() if r.engine]
    finally:
        loop.stop()


@pytest.mark.asyncio
async def test_a_turn_for_a_shared_account_never_starts_or_offers_one(tmp_path, home):
    # The account's own words are not the owner's: no code session from them.
    from flowly.live_voice.authority import RequestOwner, request_owner_scope

    manager = _manager(home, tmp_path)
    tool = CodeSessionTool(manager)
    with request_owner_scope(RequestOwner("voice-account")):
        started = await _call(tool, _turn(), **_arguments(_folder(tmp_path)))
        offered = await _call(tool, _turn(), **_arguments(_folder(tmp_path), offer=True))
    assert started["status"] == offered["status"] == "refused"
    assert started["error"] == offered["error"] == OWNER_ONLY
    assert not manager.registry.all()
