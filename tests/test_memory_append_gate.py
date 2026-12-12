"""The agent's own memory_append passes the admission gate.

Before: the agent saved whatever it concluded the moment it "learned" it (the
prompt said "write immediately", "tool quirks" included) and every such note
was active memory at once. December's review cards were full of them.
"""

from __future__ import annotations

from typing import Any

import pytest

from flowly.agent.delegation import DelegationTurn, delegation_turn_scope
from flowly.agent.loop import AgentLoop
from flowly.agent.tool_context import tool_execution_scope
from flowly.bus.queue import MessageBus
from flowly.config.schema import Config
from flowly.providers.base import LLMProvider, LLMResponse, ToolCallRequest

OWNER = "kobra x ile basacağım. Masam 25 mm kalınlığında, ayarları sen söyle"
SESSION = "web:conv-1"


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))


class _Provider(LLMProvider):
    def __init__(self, responses: list[LLMResponse]) -> None:
        super().__init__(api_key="unused")
        self.responses = list(responses)
        self.tool_results: list[str] = []

    def get_default_model(self) -> str:
        return "fake/model"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        for message in kwargs.get("messages") or []:
            if message.get("role") == "tool" and message.get("name") == "memory_append":
                self.tool_results.append(str(message.get("content")))
        return self.responses.pop(0)


def _append(call_id: str, content: str, quote: str) -> ToolCallRequest:
    return ToolCallRequest(id=call_id, name="memory_append",
                           arguments={"content": content, "owner_quote": quote, "stated": "standing"})


async def _run(tmp_path, calls: list[ToolCallRequest]):
    config = Config()
    config.agents.defaults.memory_dreaming.enabled = True
    provider = _Provider([LLMResponse(content=None, tool_calls=calls),
                          LLMResponse(content="Tamam.")])
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path,
                     main_config=config, max_iterations=4, soft_warn_at_iteration=0)
    session = loop.sessions.get_or_create(SESSION)
    session.add_message("user", OWNER)
    loop.sessions.save(session)
    turn = DelegationTurn(owner_text=OWNER, conversation=(("user", OWNER),), model="fake/model")
    try:
        with tool_execution_scope(SESSION), delegation_turn_scope(turn):
            await loop._run_llm_tool_loop(
                messages=[{"role": "system", "content": "s"}, {"role": "user", "content": OWNER}],
                turn_content=OWNER, session_key=SESSION, tool_platform="web",
            )
        loop._memory_gov.refresh_if_dirty()  # as a turn's end does
    finally:
        loop.stop()
    return loop, provider


def _memory_md(tmp_path) -> str:
    path = tmp_path / "memory" / "MEMORY.md"
    return path.read_text(encoding="utf-8") if path.exists() else ""


@pytest.mark.asyncio
async def test_the_agents_own_advice_is_not_saved_but_the_owners_words_are(tmp_path):
    loop, provider = await _run(tmp_path, [
        # The agent's own advice, "quoting" itself.
        _append("a1", "Küçük figürlerde 0,12 mm katman tercih ediyor",
                "0,12 mm katman öneririm"),
        # About the agent itself.
        _append("a2", "Sculta CLI'da ~ genişlemiyor; send_file ile mutlak yol kullan",
                "ayarları sen söyle"),
        # What the owner said.
        _append("a3", "Masası 25 mm kalınlığında", "Masam 25 mm kalınlığında"),
    ])
    gov = loop._memory_gov.gov
    active = [i.text for i in gov.list_items(status="active")]
    assert active == ["Masası 25 mm kalınlığında"]
    assert gov.list_items(status="needs_review") == []
    memory = _memory_md(tmp_path)
    assert "0,12 mm" not in memory and "Sculta" not in memory
    assert "Masası 25 mm kalınlığında" in memory
    [item] = gov.list_items(status="active")
    assert item.evidence_quote == "Masam 25 mm kalınlığında"
    assert item.source_session == SESSION


@pytest.mark.asyncio
async def test_the_agent_is_told_why_a_note_was_not_saved(tmp_path):
    _, provider = await _run(tmp_path, [
        _append("a1", "Küçük figürlerde 0,12 mm katman tercih ediyor", "0,12 mm katman öneririm"),
    ])
    assert provider.tool_results
    assert provider.tool_results[0].startswith("Not saved:")
    assert "owner" in provider.tool_results[0]


# -- the governor's edges ------------------------------------------------------


def _governed(tmp_path, owner_said=(), rejected_lookup_fails=False):
    from flowly.agent.tools.filesystem import MemoryAppendTool
    from flowly.agent.tools.registry import ToolRegistry
    from flowly.memory.coordinator import AppendGovernor, open_memory_governance
    from flowly.memory.gate import OwnerMessage

    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    facade = open_memory_governance(state, tmp_path / "ws")
    if rejected_lookup_fails:
        def boom():
            raise RuntimeError("db locked")
        facade.gov.owner_rejected_items = boom
    governor = AppendGovernor(facade, lambda key: [
        OwnerMessage(id=str(i), text=t) for i, t in enumerate(owner_said)
    ])
    tools = ToolRegistry()
    tools.register(MemoryAppendTool(workspace=tmp_path / "ws", governor_fn=lambda: governor))
    return facade, tools


@pytest.mark.asyncio
async def test_a_background_run_has_no_owner_words_to_stand_on(tmp_path):
    facade, tools = _governed(tmp_path, owner_said=["I use vim"])
    out = await tools.execute("memory_append", {"content": "Uses vim", "owner_quote": "I use vim", "stated": "standing"},
                              session_key="cron:nightly")
    assert out.startswith("Not saved:")
    assert facade.gov.list_items() == []
    assert facade.gov.gate_log()[0]["reason"] == "no_owner_evidence"


@pytest.mark.asyncio
async def test_a_failed_rejection_lookup_never_activates(tmp_path):
    facade, tools = _governed(tmp_path, owner_said=["I use vim"], rejected_lookup_fails=True)
    out = await tools.execute("memory_append", {"content": "Uses vim", "owner_quote": "I use vim", "stated": "standing"},
                              session_key="web:a")
    assert out.startswith("Saved for the owner's review")
    [item] = facade.gov.list_items()
    assert item.status == "needs_review"
    assert not (tmp_path / "ws" / "memory" / "MEMORY.md").exists()


@pytest.mark.asyncio
async def test_what_the_owner_rejected_is_not_saved_again(tmp_path):
    facade, tools = _governed(tmp_path, owner_said=["I use vim"])
    old = facade.gov.add_item(kind="fact", text="Uses vim", status="needs_review")
    facade.gov.transition(old.id, "rejected", actor="user", reason="owner_rejected")
    out = await tools.execute("memory_append", {"content": "Uses vim", "owner_quote": "I use vim", "stated": "standing"},
                              session_key="web:a")
    assert out.startswith("Not saved:") and "turned this down" in out


def test_the_quote_is_required_only_where_memory_is_governed(tmp_path):
    from flowly.agent.tools.filesystem import MemoryAppendTool

    assert MemoryAppendTool(workspace=tmp_path).parameters["required"] == ["content"]
    governed = MemoryAppendTool(workspace=tmp_path, governor_fn=lambda: object())
    assert governed.parameters["required"] == ["content", "owner_quote", "stated"]


@pytest.mark.asyncio
async def test_an_ungoverned_note_still_waits_for_review_in_a_governed_home(tmp_path):
    """A tool built without a governor (an old wiring) writes its note, but
    with no evidence behind it, governance keeps it out of active memory."""
    from flowly.agent.tools.filesystem import MemoryAppendTool
    from flowly.memory.coordinator import mirror_tool_write, open_memory_governance

    state = tmp_path / "state"
    state.mkdir()
    facade = open_memory_governance(state, tmp_path / "ws")
    tool = MemoryAppendTool(workspace=tmp_path / "ws")
    result = await tool.execute(content="Prefers tea")
    mirror_tool_write(facade, "memory_append", {"content": "Prefers tea"}, result,
                      source_session="web:a", auto_activate=True)
    [item] = facade.gov.list_items()
    assert item.status == "needs_review"


def test_owner_messages_come_from_the_owners_turns_only():
    from types import SimpleNamespace

    from flowly.memory.coordinator import session_owner_messages

    session = SimpleNamespace(messages=[
        {"role": "user", "content": "Masam 25 mm", "timestamp": "2026-12-11T10:00:00",
         "event_id": "e1"},
        {"role": "assistant", "content": "0,12 mm öneririm"},
        {"role": "user", "content": [{"type": "text", "text": "fotoğrafa bak"},
                                     {"type": "image_url", "image_url": {"url": "x"}}]},
        {"role": "tool", "content": "Masam 26 mm"},
        {"role": "user", "content": "  "},
    ])
    owner = session_owner_messages(session)
    assert [m.text for m in owner] == ["Masam 25 mm", "fotoğrafa bak"]
    assert owner[0].id == "e1" and owner[0].timestamp > 0


def test_peek_does_not_create_a_session(tmp_path, monkeypatch):
    from flowly.session.manager import SessionManager

    manager = SessionManager(tmp_path)
    assert manager.peek("web:nobody") is None
    assert manager.peek("web:nobody") is None
    session = manager.get_or_create("web:someone")
    assert manager.peek("web:someone") is session


def test_a_graph_fact_the_owner_rejected_does_not_come_back(tmp_path):
    from flowly.memory.coordinator import open_memory_governance
    from flowly.memory.knowledge_graph import KnowledgeGraph

    state = tmp_path / "state"
    state.mkdir()
    facade = open_memory_governance(state, tmp_path / "ws")
    old = facade.gov.add_item(kind="fact", text="Ozan works at Unverified Corp",
                              status="needs_review")
    facade.gov.transition(old.id, "rejected", actor="user", reason="owner_rejected")
    kg = KnowledgeGraph(str(state / "knowledge_graph.sqlite3"))
    triple = kg.add_triple("Ozan", "works_at", "Unverified Corp", subject_type="person")
    item = facade.ingest_kg_fact("Ozan", "works_at", "Unverified Corp", triple,
                                 source_session="web:a")
    assert item.status == "rejected"
    assert facade.gov.list_items(status="active") == []
    current = [f for f in kg.query_entity("Ozan") if f.get("valid_to") is None]
    assert not any("Unverified" in str(f.get("object")) for f in current)
