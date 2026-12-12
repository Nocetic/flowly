"""The agent's own memory_append, through the real agent loop, can stand on
what the owner said in the turn it is answering.

The owner's message of the running turn is stored in the session only when
the turn ends, so the admission gate looked for the quote among earlier turns
and dropped the most common save of all: "remember this" / "always answer
short", said and saved in the same turn (2026-12-11)."""

from __future__ import annotations

from typing import Any

import pytest

import flowly.profile as profiles
from flowly.agent.loop import AgentLoop
from flowly.bus.queue import MessageBus
from flowly.config.schema import Config
from flowly.providers.base import LLMProvider, LLMResponse, ToolCallRequest


class _Scripted(LLMProvider):
    def __init__(self, script: list[LLMResponse]) -> None:
        super().__init__(api_key="test")
        self.script = list(script)
        self.tool_results: list[str] = []

    def get_default_model(self) -> str:
        return "test/model"

    async def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        for message in kwargs.get("messages") or []:
            if message.get("role") == "tool":
                self.tool_results.append(str(message.get("content")))
        return self.script.pop(0) if self.script else LLMResponse(content="Tamam.")


def _append(content: str, quote: str, call: str = "mem-1") -> LLMResponse:
    return LLMResponse(content=None, tool_calls=[ToolCallRequest(
        id=call, name="memory_append",
        arguments={"content": content, "owner_quote": quote, "kind": "preference",
                   "stated": "standing"})])


@pytest.fixture
def home(tmp_path, monkeypatch):
    default = tmp_path / "flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    home = profiles.create_profile("helper", description="test")
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    return home


def _loop(home, provider) -> AgentLoop:
    config = Config()
    config.agents.defaults.memory_dreaming.enabled = True
    return AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                     main_config=config, max_iterations=4, soft_warn_at_iteration=0)


def _items(loop: AgentLoop):
    return loop._memory_gov.gov.list_items()


@pytest.mark.asyncio
async def test_a_save_stands_on_the_owners_message_of_the_same_turn(home):
    provider = _Scripted([_append("Cevapların kısa yazılmasını istiyor.", "cevapları kısa yaz tamam mı")])
    loop = _loop(home, provider)
    try:
        await loop.process_direct("cevapları kısa yaz tamam mı", session_key="web:same-turn")
        [item] = _items(loop)
    finally:
        loop.stop()
    assert item.status == "active"
    assert item.evidence_quote == "cevapları kısa yaz tamam mı"
    assert any(r.startswith("Remembered") for r in provider.tool_results)
    assert loop._memory_gov.gov.gate_log() == []


@pytest.mark.asyncio
async def test_a_quote_the_owner_never_said_is_still_dropped(home):
    provider = _Scripted([_append("Kısa cevap istiyor.", "hep kısa yaz")])
    loop = _loop(home, provider)
    try:
        await loop.process_direct("bugün hava nasıl", session_key="web:not-said")
        assert _items(loop) == []
        assert loop._memory_gov.gov.gate_log()[0]["reason"] == "no_owner_evidence"
    finally:
        loop.stop()


@pytest.mark.asyncio
async def test_the_next_turn_does_not_see_a_message_from_another_conversation(home):
    """The running turn's message counts for its own conversation only."""
    provider = _Scripted([
        LLMResponse(content="Tamam."),
        _append("Kısa cevap istiyor.", "cevapları kısa yaz"),
    ])
    loop = _loop(home, provider)
    try:
        await loop.process_direct("cevapları kısa yaz", session_key="web:a")
        await loop.process_direct("merhaba", session_key="web:b")
        assert _items(loop) == []
    finally:
        loop.stop()


@pytest.mark.asyncio
async def test_saying_it_twice_in_other_words_keeps_one_memory(home):
    """Seen live: the agent saved "always answer short" twice, worded two ways,
    and the dreamer would have added a third."""
    provider = _Scripted([
        _append("Cevapların kısa yazılmasını istiyor.", "cevapları kısa yaz tamam mı"),
        _append("Kısa cevaplar istiyor; uzun açıklama yerine kısa yanıt tercih ediyor.",
                "cevapları kısa yaz tamam mı", call="mem-2"),
    ])
    loop = _loop(home, provider)
    try:
        await loop.process_direct("cevapları kısa yaz tamam mı", session_key="web:twice")
        items = _items(loop)
    finally:
        loop.stop()
    assert [i.text for i in items] == ["Cevapların kısa yazılmasını istiyor."]
    memory_md = (home / "workspace" / "memory" / "MEMORY.md").read_text(encoding="utf-8")
    assert "uzun açıklama" not in memory_md
    assert any("already" in r for r in provider.tool_results)


@pytest.mark.asyncio
async def test_what_memory_already_says_is_not_asked_again(home):
    line = "cevapları kısa yaz, yazıcım kobra x"
    provider = _Scripted([_append("Cevapların kısa yazılmasını istiyor.", line)])
    loop = _loop(home, provider)
    try:
        await loop.process_direct(line, session_key="web:asked")
        gov = loop._memory_gov.gov
        [saved] = gov.list_items()
        governor = loop._append_governor
        assert governor.already_known("Kısa cevap tercih ediyor", line) == saved.id
        assert governor.already_known("Kobra X yazıcısı var", line) is None
    finally:
        loop.stop()


@pytest.mark.asyncio
async def test_a_voice_calls_note_to_the_agent_is_not_the_owners_word(home):
    """In a call the voice assistant writes the agent a note; it is a user row
    with origin "voice", not the owner speaking."""
    note = "Hakan cevapların kısa yazılmasını istiyor, ona göre yaz"
    provider = _Scripted([_append("Cevapların kısa yazılmasını istiyor.", note)])
    loop = _loop(home, provider)
    try:
        await loop.process_direct(note, session_key="web:voice-note", extra_metadata={
            "_user_extras": {"origin": "voice", "voiceCallId": "call-1"}})
        items = _items(loop)
    finally:
        loop.stop()
    assert items == []
    assert [e["reason"] for e in loop._memory_gov.gov.gate_log()] == ["no_owner_evidence"]


async def _turn(loop: AgentLoop, content: str, *, channel: str = "telegram", sender: str = "42",
                chat: str = "1", **metadata):
    from flowly.bus.events import InboundMessage

    await loop._process_message(InboundMessage(channel=channel, sender_id=sender, chat_id=chat,
                                               content=content, metadata=metadata))
    return loop.sessions.peek(f"{channel}:{chat}").messages


@pytest.mark.asyncio
async def test_rows_the_owner_did_not_write_are_stored_with_who_wrote_them(home):
    """A process notice and a group chat line are kept with an origin, so no
    later reader takes them for the owner's words; the owner's own row has none."""
    loop = _loop(home, _Scripted([]))
    try:
        notice = await _turn(loop, "server ready on port 8080", sender="process", chat="p")
        group = await _turn(loop, "ben kahveyi şekersiz içerim", chat="g", is_group=True)
        own = await _turn(loop, "cevapları kısa yaz", chat="o")
    finally:
        loop.stop()
    first_user = lambda rows: next(m for m in rows if m.get("role") == "user")  # noqa: E731
    assert first_user(notice).get("origin") == "system"
    assert first_user(group).get("origin") == "group"
    assert "origin" not in first_user(own)


@pytest.mark.asyncio
async def test_a_group_members_words_are_not_the_owners(home):
    provider = _Scripted([_append("Kahveyi şekersiz içiyor.", "ben kahveyi şekersiz içerim")])
    loop = _loop(home, provider)
    try:
        await _turn(loop, "ben kahveyi şekersiz içerim", chat="g", is_group=True)
        items = _items(loop)
    finally:
        loop.stop()
    assert items == []
