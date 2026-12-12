"""A turn the owner waits on looks back a few steps, then answers.

One remark took 82 past-conversation searches, each with a new query, so the
repetition guard never fired. In an owner's turn, memory and past-conversation
lookups get RECALL_STEPS steps; further lookups return a note to answer with
what was found. Other tools keep working, and turns the owner did not write
are unchanged.
"""

from __future__ import annotations

from typing import Any

import pytest

from flowly.agent.delegation import DelegationTurn, delegation_turn_scope
from flowly.agent.loop import AgentLoop
from flowly.agent.repetition import RECALL_STEPS, RecallBudget
from flowly.agent.tools.base import Tool
from flowly.bus.queue import MessageBus
from flowly.config.schema import Config
from flowly.providers.base import LLMProvider, LLMResponse, ToolCallRequest


@pytest.fixture(autouse=True)
def isolated_home(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))


class _PastChats(Tool):
    """Stands in for session_search: a new hit every time, never the answer."""

    def __init__(self) -> None:
        self.runs = 0

    @property
    def name(self) -> str:
        return "session_search"

    @property
    def description(self) -> str:
        return "Search past conversations."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"query": {"type": "string"}}}

    async def execute(self, query: str = "", **kwargs: Any) -> str:
        self.runs += 1
        return f"Hit {self.runs} for {query!r}: an unrelated chat."


class _Searcher(LLMProvider):
    """Searches past chats with a new query each step until told to answer."""

    def __init__(self, per_step: int = 1) -> None:
        super().__init__(api_key="unused")
        self.calls: list[dict[str, Any]] = []
        self.per_step = per_step

    def get_default_model(self) -> str:
        return "m"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        last = kwargs["messages"][-1]
        if not kwargs.get("tools") or "Not run: you have already searched" in str(last.get("content")):
            return LLMResponse(content="Güzel fikir!")
        n = len(self.calls)
        return LLMResponse(content=None, tool_calls=[
            ToolCallRequest(id=f"c{n}-{i}", name="session_search", arguments={"query": f"reklam {n}-{i}"})
            for i in range(self.per_step)
        ])


async def _turn(tmp_path, provider: _Searcher, turn: DelegationTurn | None) -> tuple[str, _PastChats]:
    tool = _PastChats()
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path,
                     main_config=Config(), max_iterations=12, soft_warn_at_iteration=0)
    loop.tools.register(tool, toolset="test")
    run = loop._run_llm_tool_loop(
        messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "fikir çok iyi"}],
        turn_content="fikir çok iyi", session_key="web:r", tool_platform="web",
    )
    try:
        if turn is None:
            final, *_ = await run
        else:
            with delegation_turn_scope(turn):
                final, *_ = await run
    finally:
        loop.stop()
    return final, tool


OWNER = DelegationTurn(owner_text="tek cümlelik reklam fikri bence çok iyi", owner_authored=True)


@pytest.mark.asyncio
async def test_an_owner_turn_stops_looking_back_after_the_budget(tmp_path):
    provider = _Searcher()
    final, tool = await _turn(tmp_path, provider, OWNER)
    assert final == "Güzel fikir!"
    assert tool.runs == RECALL_STEPS
    # RECALL_STEPS searches, one refused, then the answer.
    assert len(provider.calls) == RECALL_STEPS + 2


@pytest.mark.asyncio
async def test_parallel_searches_in_one_step_count_once(tmp_path):
    provider = _Searcher(per_step=3)
    _, tool = await _turn(tmp_path, provider, OWNER)
    assert tool.runs == RECALL_STEPS * 3


@pytest.mark.asyncio
async def test_turns_the_owner_did_not_write_are_unchanged(tmp_path):
    provider = _Searcher()
    _, tool = await _turn(tmp_path, provider, DelegationTurn(owner_authored=False))
    assert tool.runs > RECALL_STEPS


def test_only_looking_back_counts():
    budget = RecallBudget(steps=1)
    assert budget.allow(1, "memory_search")
    assert not budget.allow(2, "session_search")
    assert budget.allow(2, "web_search")
    assert budget.allow(2, "knowledge_graph", {"action": "add"})
    assert not budget.allow(3, "knowledge_graph", {"action": "query"})
    assert budget.allow(1, "memory_get")  # same step as the first look


# --- The same hits again ---------------------------------------------------------

import json  # noqa: E402

from flowly.agent.repetition import SearchHits, mark_same_hits  # noqa: E402


def _memory_hits(*hits: tuple[str, str], query: str = "q", score: float = 0.5) -> str:
    return json.dumps({"query": query, "results": [
        {"path": path, "lines": lines, "score": score, "snippet": "…"} for path, lines in hits
    ]})


def test_a_search_that_only_brings_back_hits_already_seen_is_marked():
    """MEMORY.md L1-28 came back for every query, each with another score, so
    the repetition guard never saw a repeat and the agent kept checking."""
    seen = SearchHits()
    assert not seen.all_seen("memory_search", _memory_hits(("memory/MEMORY.md", "L1-28"), query="a"))
    assert seen.all_seen("memory_search", _memory_hits(("memory/MEMORY.md", "L1-28"), query="b", score=0.7))
    assert not seen.all_seen("memory_search", _memory_hits(("memory/MEMORY.md", "L1-28"), ("memory/2026-12-01.md", "L1-5")))


def test_past_conversation_hits_count_by_session_and_message():
    seen = SearchHits()
    hit = json.dumps({"results": [{"session_key": "web:ad", "anchor_id": 7, "snippet": "x"}]})
    other = json.dumps({"results": [{"session_key": "web:ad", "anchor_id": 9, "snippet": "x"}]})
    assert not seen.all_seen("session_search", hit)
    assert seen.all_seen("session_search", hit.replace('"x"', '"y"'))
    assert not seen.all_seen("session_search", other)


def test_empty_results_and_other_tools_are_never_marked():
    seen = SearchHits()
    empty = json.dumps({"results": []})
    assert not seen.all_seen("memory_search", empty)
    assert not seen.all_seen("memory_search", empty)
    assert not seen.all_seen("web_search", _memory_hits(("a", "b")))
    assert not seen.all_seen("web_search", _memory_hits(("a", "b")))
    assert not seen.all_seen("memory_search", "not json")


def test_the_mark_tells_the_agent_to_stop_looking():
    marked = mark_same_hits("memory_search", "{}")
    assert "nothing new" in marked and marked.endswith("{}")


def test_the_budget_matches_one_look_and_one_retry():
    assert RECALL_STEPS == 2


class _SameNote(Tool):
    """Stands in for memory_search: the same chunk for every query, a new score each time."""

    def __init__(self) -> None:
        self.runs = 0

    @property
    def name(self) -> str:
        return "memory_search"

    @property
    def description(self) -> str:
        return "Search memory."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"query": {"type": "string"}}}

    async def execute(self, query: str = "", **kwargs: Any) -> str:
        self.runs += 1
        return _memory_hits(("memory/MEMORY.md", "L1-28"), query=query, score=0.5 + self.runs / 100)


class _Checker(LLMProvider):
    def __init__(self) -> None:
        super().__init__(api_key="unused")
        self.calls: list[dict[str, Any]] = []

    def get_default_model(self) -> str:
        return "m"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        if len(self.calls) > 2:
            return LLMResponse(content="Sokakta, 15 saniye.")
        return LLMResponse(content=None, tool_calls=[
            ToolCallRequest(id=f"m{len(self.calls)}", name="memory_search",
                            arguments={"query": f"reklam kararı {len(self.calls)}"}),
        ])


@pytest.mark.asyncio
async def test_the_loop_tells_the_agent_when_a_search_found_nothing_new(tmp_path):
    provider = _Checker()
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=tmp_path,
                     main_config=Config(), max_iterations=12, soft_warn_at_iteration=0)
    loop.tools.register(_SameNote(), toolset="test")
    try:
        await loop._run_llm_tool_loop(
            messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "karar neydi?"}],
            turn_content="karar neydi?", session_key="web:r", tool_platform="web",
        )
    finally:
        loop.stop()
    tool_messages = [m for m in provider.calls[-1]["messages"] if m.get("role") == "tool"]
    assert not str(tool_messages[0]["content"]).startswith("[memory_search found nothing new")
    assert str(tool_messages[1]["content"]).startswith("[memory_search found nothing new")


# --- Looking back through other tools ------------------------------------------
#
# With the searches capped, the same look back can go round them: read_file on a
# dated note, list_dir over the memory folder, `cat MEMORY.md` or a grep over the
# session files through exec. Those count when they reach memory or past
# conversations; the same tools on anything else are work and stay unlimited.

from flowly.agent.repetition import lookback_roots  # noqa: E402


def test_reads_of_memory_and_past_conversations_count_as_looking_back(tmp_path, monkeypatch):
    home = tmp_path / "home"
    workspace = home / "workspace"
    budget = RecallBudget(steps=1, roots=lookback_roots(workspace), workspace=workspace)
    assert budget.allow(1, "read_file", {"path": "memory/2026-12-01.md"})
    assert not budget.allow(2, "list_dir", {"path": str(home / "sessions")})
    assert not budget.allow(3, "exec", {"command": "grep -i reklam MEMORY.md"})
    assert not budget.allow(4, "exec", {"command": f"cat {workspace}/memory/2026-11-30.md"})
    assert not budget.allow(5, "exec", {"command": f"sqlite3 {home}/session_index.sqlite 'select 1'"})
    assert not budget.allow(6, "read_file", {"path": str(home / "session_index.sqlite")})


def test_the_same_tools_on_other_files_are_work(tmp_path):
    home = tmp_path / "home"
    workspace = home / "workspace"
    budget = RecallBudget(steps=1, roots=lookback_roots(workspace), workspace=workspace)
    assert budget.allow(1, "memory_search")
    assert budget.allow(2, "read_file", {"path": "notes/plan.md"})
    assert budget.allow(3, "read_file", {"path": str(tmp_path / "project" / "memory.py")})
    assert budget.allow(4, "list_dir", {"path": "."})
    assert budget.allow(5, "exec", {"command": "ls -la && git status"})
    assert budget.allow(6, "exec", {})
    assert budget.allow(7, "read_file", {})


class _NoteReader(LLMProvider):
    """Reads one dated note after another with read_file until told to answer."""

    def __init__(self) -> None:
        super().__init__(api_key="unused")
        self.calls: list[dict[str, Any]] = []

    def get_default_model(self) -> str:
        return "m"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        last = kwargs["messages"][-1]
        if not kwargs.get("tools") or "Not run: you have already searched" in str(last.get("content")):
            return LLMResponse(content="Güzel fikir!")
        n = len(self.calls)
        return LLMResponse(content=None, tool_calls=[
            ToolCallRequest(id=f"r{n}", name="read_file", arguments={"path": f"memory/2026-12-0{n}.md"}),
        ])


@pytest.mark.asyncio
async def test_an_owner_turn_stops_reading_memory_files_after_the_budget(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "memory").mkdir(parents=True)
    for n in range(1, 10):
        (workspace / "memory" / f"2026-12-0{n}.md").write_text(f"note {n}")
    provider = _NoteReader()
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=workspace,
                     main_config=Config(), max_iterations=12, soft_warn_at_iteration=0)
    try:
        with delegation_turn_scope(OWNER):
            final, *_ = await loop._run_llm_tool_loop(
                messages=[{"role": "system", "content": "s"}, {"role": "user", "content": "fikir çok iyi"}],
                turn_content="fikir çok iyi", session_key="web:r", tool_platform="web",
            )
    finally:
        loop.stop()
    assert final == "Güzel fikir!"
    # RECALL_STEPS reads, one refused, then the answer.
    assert len(provider.calls) == RECALL_STEPS + 2
