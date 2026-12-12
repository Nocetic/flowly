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
