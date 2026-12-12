"""A reminder is scheduled only when the owner asked for one.

The owner wrote one line of news ("yarın reklam çekeceğiz!") and the agent
scheduled a morning reminder nobody asked for. In an owner's turn, ``cron``
``add`` now needs the owner's own words asking for it, quoted from what they
actually wrote; a guess, a paraphrase or the agent's own idea is refused, and
nothing is scheduled. Turns the owner did not write (a scheduled run, a
subagent's report) and callers outside a turn are unchanged.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flowly.agent.delegation import DelegationTurn, delegation_turn_scope
from flowly.agent.tools.cron import CronTool
from flowly.cron.service import CronService


def _tool(tmp_path: Path) -> tuple[CronTool, CronService]:
    service = CronService(store_path=tmp_path / "jobs.json")  # never started: nothing fires
    return CronTool(cron_service=service), service


def _owner_turn(text: str, earlier: tuple[tuple[str, str], ...] = ()) -> DelegationTurn:
    return DelegationTurn(owner_text=text, conversation=(*earlier, ("user", text)), owner_authored=True)


async def _add(tool: CronTool, **extra) -> str:
    return await tool.execute(
        action="add", name="Reklam çekimi", message="Deniz'e reklam çekimini hatırlat.",
        schedule="at tomorrow 09:00", deliver=True, **extra,
    )


@pytest.mark.asyncio
async def test_news_without_a_request_schedules_nothing(tmp_path):
    tool, service = _tool(tmp_path)
    with delegation_turn_scope(_owner_turn("yarın reklam çekeceğiz!")):
        result = await _add(tool)
    assert service.list_jobs(include_disabled=True) == []
    assert "owner_request" in result


@pytest.mark.asyncio
async def test_a_quote_the_owner_never_wrote_schedules_nothing(tmp_path):
    tool, service = _tool(tmp_path)
    with delegation_turn_scope(_owner_turn("yarın reklam çekeceğiz!")):
        result = await _add(tool, owner_request="sabah bana hatırlat")
    assert service.list_jobs(include_disabled=True) == []
    assert "owner_request" in result
    # (Quoting the news itself as the request would pass this words check: whether the
    # model does that is measured by tests/test_agent_turn_scope_real.py.)


@pytest.mark.asyncio
async def test_the_owners_request_this_turn_schedules_it(tmp_path):
    tool, service = _tool(tmp_path)
    with delegation_turn_scope(_owner_turn("Yarın sabah 9'da reklam çekimini bana hatırlat")):
        result = await _add(tool, owner_request="“yarın sabah 9'da reklam çekimini bana hatırlat”")
    assert len(service.list_jobs(include_disabled=True)) == 1, result


@pytest.mark.asyncio
async def test_a_request_from_a_recent_owner_message_counts(tmp_path):
    """Owner: "remind me tomorrow"; agent: "what time?"; owner: "sabah 9"."""
    tool, service = _tool(tmp_path)
    earlier = (("user", "yarın reklam çekimini hatırlatır mısın"), ("assistant", "Saat kaçta?"))
    with delegation_turn_scope(_owner_turn("sabah 9", earlier)):
        result = await _add(tool, owner_request="yarın reklam çekimini hatırlatır mısın")
    assert len(service.list_jobs(include_disabled=True)) == 1, result


@pytest.mark.asyncio
async def test_a_short_yes_to_the_agents_offer_counts(tmp_path):
    tool, service = _tool(tmp_path)
    earlier = (("user", "yarın reklam çekeceğiz!"), ("assistant", "Sabah 9'da hatırlatayım mı?"))
    with delegation_turn_scope(_owner_turn("evet", earlier)):
        result = await _add(tool, owner_request="evet")
    assert len(service.list_jobs(include_disabled=True)) == 1, result


@pytest.mark.asyncio
async def test_turns_the_owner_did_not_write_are_unchanged(tmp_path):
    tool, service = _tool(tmp_path)
    system = DelegationTurn(owner_text="", owner_authored=False)
    with delegation_turn_scope(system):
        await _add(tool)
    await _add(tool)  # no turn bound: not an agent turn
    assert len(service.list_jobs(include_disabled=True)) == 2


@pytest.mark.asyncio
async def test_reading_reminders_needs_no_request(tmp_path):
    tool, _ = _tool(tmp_path)
    with delegation_turn_scope(_owner_turn("yarın reklam çekeceğiz!")):
        assert not (await tool.execute(action="list")).startswith("Error")
        assert not (await tool.execute(action="status")).startswith("Error")


def test_the_schema_asks_for_the_owners_words():
    tool = CronTool()
    assert "owner_request" in tool.parameters["properties"]
    assert "owner" in tool.description.lower()
