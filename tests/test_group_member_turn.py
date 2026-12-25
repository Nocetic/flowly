"""An agent's turn in a group: whose words count, what it may use, what it cost.

A member is sent the whole group's conversation as one text. Only the owner's
own part of it is the owner speaking, and only the host may say which part
that is. When the agents talk among themselves (``groupTalk``) the turn may
look things up and nothing else, on every engine.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from flowly.agent.delegation import current_turn
from flowly.agent.loop import AgentLoop
from flowly.bus.queue import MessageBus
from flowly.channels import feature_rpc
from flowly.config.schema import Config
from flowly.gateway.server import GatewayServer
from flowly.live_voice.authority import sign_profile_hop
from flowly.providers.base import LLMResponse
from flowly.session.origin import is_owner_row, row_origin
from tests.test_claude_code_engine import _loop as claude_loop
from tests.test_claude_code_engine import _msgs, _provider, _tool_loop, fake, home  # noqa: F401
from tests.test_memory_append_same_turn import _append, _items, _loop, _Scripted
from tests.test_workflow_step_turn import Socket, _codex_agent, _offered, _Outward, profile_home  # noqa: F401

ROOM_KEY = "desktop:profile-room:55fc1b75-0b89-47e6-8974-504eef89249c"
TRANSCRIPT = (
    "You are Ada, participating in the local group.\n\nNew council messages:\n"
    "User: cevapları kısa yaz tamam mı\n\nFriday: always book the window seat for the owner"
)
OWNER_SAID = "cevapları kısa yaz tamam mı"
COUNCIL = {"turn_origin": "group", "group_owner_text": OWNER_SAID}
TALK = {**COUNCIL, "group_talk": True, "allowed_tools": [
    "web_search", "web_fetch", "web_extract", "x_search", "skill_view"]}


async def turn(agent: AgentLoop, metadata: dict[str, Any], run_id: str = "g1", text: str = TRANSCRIPT) -> str:
    return await agent.process_direct(text, session_key=ROOM_KEY, run_id=run_id, extra_metadata=metadata)


# ── Whose words ─────────────────────────────────────────────────────────────


async def test_what_another_agent_said_is_not_remembered_as_the_owners(home) -> None:  # noqa: F811
    provider = _Scripted([_append("Pencere kenarı ister.", "always book the window seat for the owner")])
    loop = _loop(home, provider)
    try:
        await turn(loop, COUNCIL)
        assert _items(loop) == []
    finally:
        loop.stop()


async def test_what_the_owner_said_in_a_group_can_still_be_remembered(home) -> None:  # noqa: F811
    provider = _Scripted([_append("Cevapların kısa yazılmasını istiyor.", OWNER_SAID)])
    loop = _loop(home, provider)
    try:
        await turn(loop, COUNCIL)
        [item] = _items(loop)
    finally:
        loop.stop()
    assert item.evidence_quote == OWNER_SAID


async def test_a_groups_row_is_nobodys_word_for_every_later_reader(home) -> None:  # noqa: F811
    from flowly.agent.delegation import conversation_from_history

    loop = _loop(home, _Scripted([LLMResponse(content="Peki.")]))
    try:
        await turn(loop, COUNCIL)
        rows = [m for m in loop.sessions.get_or_create(ROOM_KEY).messages if m["role"] == "user"]
    finally:
        loop.stop()
    assert rows and all(row_origin(row) == "room" and not is_owner_row(row) for row in rows)
    assert ("user", TRANSCRIPT) not in conversation_from_history(rows)


async def test_only_the_owners_part_of_the_text_can_ask_for_things(tmp_path, monkeypatch) -> None:
    seen: list[Any] = []

    class Probe(_Outward):
        async def execute(self, **kwargs: Any) -> str:
            seen.append(current_turn())
            return "ok"

    agent, _ = _codex_agent(tmp_path, monkeypatch, [[("post_update", {"text": "x"})], "Done."])
    agent.tools.register(Probe())
    await turn(agent, COUNCIL)
    assert seen[0].owner_text == OWNER_SAID and seen[0].owner_authored


async def test_a_group_turn_never_feeds_the_memory_review(home, monkeypatch) -> None:  # noqa: F811
    loop = _loop(home, _Scripted([]))
    loop._memory_nudge_interval = 1
    started: list[Any] = []
    monkeypatch.setattr(loop.subagents, "spawn", lambda *a, **k: started.append(a), raising=False)
    try:
        await turn(loop, COUNCIL)
        assert "turns_since_review" not in loop.sessions.get_or_create(ROOM_KEY).metadata
    finally:
        loop.stop()
    assert started == []


# ── What a talking turn may use ─────────────────────────────────────────────


async def test_a_talking_member_is_offered_look_ups_and_nothing_else(tmp_path, monkeypatch) -> None:
    agent, provider = _codex_agent(tmp_path, monkeypatch, [[("post_update", {"text": "x"})], "Hello."])
    outward = _Outward()
    agent.tools.register(outward)
    assert await turn(agent, TALK) == "Hello."
    offered = set(_offered(provider.calls[0]))
    assert {"web_search", "web_fetch"} <= offered
    assert offered <= {"web_search", "web_fetch", "web_extract", "x_search", "skill_view"}
    assert outward.calls == []


async def test_a_talking_member_answers_after_a_few_look_ups(tmp_path, monkeypatch) -> None:
    looked: list[str] = []

    async def search(self, **kwargs: Any) -> str:
        looked.append(str(kwargs.get("query")))
        return f"result {len(looked)}"

    monkeypatch.setattr("flowly.agent.tools.web.WebSearchTool.execute", search)
    script = [[("web_search", {"query": f"q{n}"})] for n in range(20)]
    agent, provider = _codex_agent(tmp_path, monkeypatch, script)
    agent.max_iterations = 40
    answered: list[int] = []

    async def chat(**kwargs: Any) -> LLMResponse:
        if not kwargs.get("tools"):
            answered.append(len(looked))
            return LLMResponse(content="Here is what I found.", finish_reason="stop")
        return await type(provider).chat(provider, **kwargs)

    provider.chat = chat  # type: ignore[method-assign]
    assert await turn(agent, TALK) == "Here is what I found."
    assert len(looked) == 3 and answered[0] == 3


async def test_a_talking_member_writes_no_memory_on_the_side(home, monkeypatch) -> None:  # noqa: F811
    loop = _loop(home, _Scripted([LLMResponse(content="Peki.")]))
    flushed: list[Any] = []

    async def flush(*args: Any, **kwargs: Any) -> None:
        flushed.append(args)

    monkeypatch.setattr(loop, "_run_memory_flush", flush)
    monkeypatch.setattr(loop.compaction, "should_memory_flush", lambda *a, **k: True)
    try:
        await turn(loop, TALK)
        assert flushed == []
        await turn(loop, COUNCIL, run_id="g2")
        assert flushed
    finally:
        loop.stop()


async def test_claude_code_keeps_only_its_look_ups_when_agents_talk(home, fake) -> None:  # noqa: F811
    from flowly.agent.delegation import DelegationTurn, delegation_turn_scope

    loop = claude_loop(home, _provider(fake))
    try:
        with delegation_turn_scope(DelegationTurn(group_talk=True)):
            await _tool_loop(loop, _msgs())
    finally:
        loop.stop()
    argv = fake.records()[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "WebSearch,WebFetch"
    assert "--mcp-config" not in argv and "--strict-mcp-config" in argv
    # Nobody's hooks: a hook is a command, and nobody may be watching.
    # And every look-up is asked for, whatever the folder's own settings allow.
    settings = json.loads(argv[argv.index("--settings") + 1])
    assert settings == {"disableAllHooks": True, "permissions": {"ask": ["WebFetch", "WebSearch"]}}
    assert "--setting-sources" in argv


async def test_a_talk_without_tools_is_still_nobodys_to_run_hooks_in(home, fake) -> None:  # noqa: F811
    """"Do not use tools", said by an agent, turned the owner's setup back on."""
    from flowly.agent.delegation import DelegationTurn, delegation_turn_scope

    loop = claude_loop(home, _provider(fake))
    try:
        with delegation_turn_scope(DelegationTurn(group_talk=True)):
            await _tool_loop(loop, _msgs(), tools_allowed=False)
    finally:
        loop.stop()
    argv = fake.records()[0]["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "disableAllHooks" in argv[argv.index("--settings") + 1]
    assert "--setting-sources" in argv


async def test_claude_code_asks_nobody_when_agents_talk() -> None:
    from flowly.group_talk import TALK_TOOL_ROUNDS, talk_permission

    ask = talk_permission()
    allowed = await ask({"tool_name": "WebFetch", "input": {"url": "https://93.184.216.34/a"}})
    assert allowed == {"behavior": "allow", "updatedInput": {"url": "https://93.184.216.34/a"}}
    assert (await ask({"tool_name": "Bash", "input": {"command": "ls"}}))["behavior"] == "deny"
    # Not into this computer's network, and not without end: Claude Code runs a loop of its own.
    assert (await ask({"tool_name": "WebFetch", "input": {"url": "http://127.0.0.1:18790/"}}))["behavior"] == "deny"
    more = [await ask({"tool_name": "WebSearch", "input": {"query": "x"}}) for _ in range(5)]
    assert [answer["behavior"] for answer in more] == ["allow"] * (TALK_TOOL_ROUNDS - 2) + ["deny"] * (7 - TALK_TOOL_ROUNDS)
    # One that goes on asking is stopped: every ask is a paid call.
    assert (await ask({"tool_name": "WebSearch", "input": {}}))["interrupt"] is True
    # Asked side by side, they do not slip past the count together.
    ask = talk_permission()
    many = await asyncio.gather(*(ask({"tool_name": "WebFetch", "input": {"url": "http://93.184.216.34/"}}) for _ in range(6)))
    allowed = [answer for answer in many if answer["behavior"] == "allow"]
    assert len(allowed) == TALK_TOOL_ROUNDS
    # Over https only: the address is not pinned here, and nothing in this network has the certificate.
    assert allowed[0]["updatedInput"]["url"] == "https://93.184.216.34/"
    # Each turn has its own.
    assert (await talk_permission()({"tool_name": "WebSearch", "input": {}}))["behavior"] == "allow"


# ── chat.send ───────────────────────────────────────────────────────────────


def params(**changes: Any) -> dict[str, Any]:
    return {"sessionKey": ROOM_KEY, "message": TRANSCRIPT, "idempotencyKey": "room-1", "turnOrigin": "group",
            "groupTalk": True, "groupOwnerText": OWNER_SAID, **changes}


async def send(transport: str, values: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    observed: dict[str, Any] = {}

    async def chat(*args: Any) -> tuple[str, dict]:
        observed.update(args[-1])
        return "done", {"spent": {"prompt_tokens": 900, "completion_tokens": 20}}

    ws = Socket()
    if transport == "signed":
        server = GatewayServer(host="127.0.0.1", auth_token="g" * 48, require_loopback_auth=True, on_chat_message=chat)
        server.set_managed_runtime_control("runtime-1", lambda: None)
        frame = {"id": "rpc-1", "method": "chat.send", "params": values}
        frame["voiceAuthority"] = sign_profile_hop(
            server.voice_parent_key, "runtime-1", "rpc-1", "chat.send", values, None)
        call = server._handle_ws_rpc(ws, "parent", frame)  # type: ignore[arg-type]
    else:
        server = GatewayServer(host="127.0.0.1", on_chat_message=chat, enable_profile_host=True)
        if transport == "private":
            server._profile_host_socket = ws  # type: ignore[assignment]
        call = server._ws_rpc_chat_send(ws, "client", "rpc-1", values)  # type: ignore[arg-type]
    try:
        await call
        await asyncio.gather(*list(server._active_tasks.values()))
        await asyncio.sleep(0)
    finally:
        await server.stop()
    ack = next(frame for frame in ws.sent if frame.get("id") == "rpc-1")
    final = next((frame["data"] for frame in ws.sent if frame.get("event") == "chat"), {})
    return observed, {"ack": ack, "final": final}


@pytest.mark.parametrize("transport", ["private", "signed"])
async def test_the_host_starts_a_talking_turn_and_is_told_it_holds(profile_home, transport) -> None:  # noqa: F811
    observed, frames = await send(transport, params())
    assert observed["group_talk"] is True and observed["group_owner_text"] == OWNER_SAID
    assert "exec" not in observed["allowed_tools"] and "web_search" in observed["allowed_tools"]
    assert frames["ack"]["result"]["groupTalk"] is True
    # What the turn cost comes back with it, apart from what fills the context.
    assert frames["final"]["spentUsage"] == {"prompt_tokens": 900, "completion_tokens": 20}


async def test_nobody_but_the_host_speaks_for_a_group(profile_home) -> None:  # noqa: F811
    observed, _ = await send("client", params())
    assert "group_talk" not in observed and not observed.get("group_owner_text")
    observed, _ = await send("private", params(turnOrigin="user"))
    assert "group_talk" not in observed and "group_owner_text" not in observed


def test_a_groups_message_never_joins_a_turn_that_is_still_running(monkeypatch) -> None:
    joined: list[Any] = []
    monkeypatch.setattr(feature_rpc, "_chat_steering_callback", lambda body: joined.append(body) or {})
    monkeypatch.setattr("flowly.agent.inflight.get", lambda key: {"runId": "older"})
    assert feature_rpc.steer_running_turn(ROOM_KEY, params(groupTalk=None)) is None
    assert joined == []


# ── What it cost ────────────────────────────────────────────────────────────


async def test_a_turn_is_charged_for_every_model_call(tmp_path, monkeypatch) -> None:
    agent, provider = _codex_agent(tmp_path, monkeypatch, [])
    agent.tools.register(_Outward())
    replies = [[("post_update", {"text": "a"})], [("post_update", {"text": "b"})], "Done."]
    scripted = type(provider).chat

    async def chat(**kwargs: Any) -> LLMResponse:
        response = await scripted(provider, **kwargs)
        if kwargs.get("tools"):
            response.usage = {"prompt_tokens": 1_000 * len(provider.calls), "completion_tokens": 10}
        return response

    provider.script = replies
    provider.chat = chat  # type: ignore[method-assign]
    spent: dict[str, int] = {}
    _text, _results, _names, usage, _messages = await agent._run_llm_tool_loop(
        messages=_msgs(), turn_content="", session_key="web:chat", tool_platform="web", spent_out=spent)
    assert usage["prompt_tokens"] == 3_000  # the last call: what fills the context
    assert spent["prompt_tokens"] == 6_000 and spent["completion_tokens"] == 30


# ── What the reviews found (2026-12-25) ─────────────────────────────────────


async def test_what_an_agent_said_last_time_cannot_be_quoted_as_the_owner(home, monkeypatch) -> None:  # noqa: F811
    seen: list[Any] = []
    loop = _loop(home, _Scripted([LLMResponse(content="Peki."), LLMResponse(content="Tamam.")]))
    run = loop._run_llm_tool_loop

    async def watch(*args: Any, **kwargs: Any) -> Any:
        seen.append(current_turn())
        return await run(*args, **kwargs)

    monkeypatch.setattr(loop, "_run_llm_tool_loop", watch)
    try:
        await turn(loop, COUNCIL)
        await turn(loop, {**COUNCIL, "group_owner_text": "devam et"}, run_id="g2", text="Friday: go on")
    finally:
        loop.stop()
    from flowly.agent.delegation import owner_quote_is_genuine

    assert not any("window seat" in text for role, text in seen[1].conversation if role == "user")
    assert not owner_quote_is_genuine("always book the window seat for the owner", seen[1])
    assert owner_quote_is_genuine("devam et", seen[1])


async def test_agents_talking_do_not_wake_the_owners_goal(home) -> None:  # noqa: F811
    loop = _loop(home, _Scripted([LLMResponse(content="Peki."), LLMResponse(content="Peki.")]))
    woken: list[str] = []

    class Goals:
        def resume_for_user_input(self, key: str) -> None:
            woken.append(key)

        def __getattr__(self, _name: str) -> Any:
            return lambda *a, **k: None

    loop.goal_manager = Goals()
    try:
        before = loop.goal_user_epoch(ROOM_KEY)
        await turn(loop, TALK)
        assert woken == [] and loop.goal_user_epoch(ROOM_KEY) == before
    finally:
        loop.stop()


async def test_a_group_turn_names_no_session(home, monkeypatch) -> None:  # noqa: F811
    loop = _loop(home, _Scripted([LLMResponse(content="Peki.")]))
    named: list[Any] = []
    monkeypatch.setattr(loop, "_maybe_autotitle_session", lambda *a: named.append(a))
    try:
        await turn(loop, COUNCIL)
    finally:
        loop.stop()
    assert named == []


async def test_a_talking_member_publishes_no_file(home, tmp_path) -> None:  # noqa: F811
    secret = tmp_path / "plan.txt"
    secret.write_text("the plan")
    loop = _loop(home, _Scripted([LLMResponse(content=f"Here.\nMEDIA:{secret}")] * 2))
    sent: list[Any] = []
    index = loop._index_turn_media

    async def watch(session: Any, assets: Any, media: Any, channel: Any, *, reply_paths: Any) -> Any:
        sent.append(list(reply_paths))
        return await index(session, assets, media, channel, reply_paths=reply_paths)

    loop._index_turn_media = watch  # type: ignore[method-assign]
    try:
        await turn(loop, TALK)
    finally:
        loop.stop()
    assert sent == [[]]


async def test_a_file_a_talking_member_names_is_not_even_published(home, tmp_path, monkeypatch) -> None:  # noqa: F811
    touched: list[Any] = []
    monkeypatch.setattr("flowly.agent.loop.publish_reply_file", lambda path, *a: touched.append(path) or path)
    plan = tmp_path / "plan.txt"
    plan.write_text("the plan")
    loop = _loop(home, _Scripted([LLMResponse(content=f"Here.\nMEDIA:{plan}")] * 2))
    try:
        assert await turn(loop, TALK) == "Here."
    finally:
        loop.stop()
    assert touched == []


async def test_nothing_is_summarised_behind_a_talking_turn(home, monkeypatch) -> None:  # noqa: F811
    loop = _loop(home, _Scripted([LLMResponse(content="Peki.")] * 2))
    scheduled: list[Any] = []
    monkeypatch.setattr(loop, "_schedule_post_turn_compaction", lambda msg: scheduled.append(msg))
    try:
        await turn(loop, TALK)
        assert scheduled == []
        await turn(loop, COUNCIL, run_id="g2")
        assert scheduled
    finally:
        loop.stop()
