"""``google_calendar`` list for a day or any stretch of time.

Live, 2026-12-23: asked for today, the agent could only list what comes from
now on. Birthdays up to 2029 filled the list, it asked three times and then
said today's events could not be read. A meeting earlier today was not there
at all.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from flowly.agent.tools import google_calendar
from flowly.agent.tools.google_calendar import GoogleCalendarTool


class _Calendar:
    """Google's side: what was asked, and what it answers."""

    def __init__(self, items: list[dict[str, Any]], more: bool = False) -> None:
        self.items, self.more, self.asked = items, more, []

    async def __aenter__(self) -> _Calendar:
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def get(self, _url: str, *, params: dict[str, str], **_kwargs: Any) -> SimpleNamespace:
        self.asked.append(params)
        body = {"items": self.items, **({"nextPageToken": "x"} if self.more else {})}
        return SimpleNamespace(status_code=200, json=lambda: body)


@pytest.fixture
def calendar(monkeypatch):
    def use(items: list[dict[str, Any]] | None = None, more: bool = False) -> _Calendar:
        fake = _Calendar(items or [], more)
        monkeypatch.setattr(google_calendar.httpx, "AsyncClient", lambda: fake)
        monkeypatch.setattr(google_calendar.gmail_auth, "get_valid_access_token", lambda _service: ("token", None))
        monkeypatch.setattr(google_calendar.gmail_auth, "load_credentials", lambda _service: None)
        return fake

    return use


MEETING = {"id": "e1", "summary": "Standup", "start": {"dateTime": "2026-12-23T09:00:00+03:00"}, "end": {"dateTime": "2026-12-23T09:15:00+03:00"}}


async def test_a_day_is_asked_whole_from_its_first_minute(calendar):
    asked = calendar([MEETING])
    said = await GoogleCalendarTool().execute("list", start="2026-12-23", end="2026-12-23")
    params = asked.asked[0]
    first, last = datetime.fromisoformat(params["timeMin"]), datetime.fromisoformat(params["timeMax"])
    assert first == datetime(2026, 12, 23).astimezone() and last - first == timedelta(days=1)
    assert "Standup" in said and "2026-12-23T09:15:00+03:00" in said


async def test_an_empty_day_is_said_to_be_empty_and_which(calendar):
    calendar()
    said = await GoogleCalendarTool().execute("list", start="2026-12-23", end="2026-12-23")
    assert said == "No events from 2026-12-23 to 2026-12-23."


async def test_times_with_their_zone_are_kept(calendar):
    asked = calendar()
    await GoogleCalendarTool().execute("list", start="2026-12-23T08:00:00+03:00", end="2026-12-23T12:00:00Z")
    assert asked.asked[0]["timeMin"] == "2026-12-23T08:00:00+03:00"
    assert datetime.fromisoformat(asked.asked[0]["timeMax"]) == datetime.fromisoformat("2026-12-23T12:00:00+00:00")


async def test_a_start_alone_lists_on_from_there(calendar):
    asked = calendar([MEETING])
    said = await GoogleCalendarTool().execute("list", start="2026-12-23")
    assert "timeMax" not in asked.asked[0] and said.startswith("Events from 2026-12-23 (1):")


async def test_without_a_time_it_lists_what_is_coming_as_before(calendar):
    asked = calendar([MEETING])
    said = await GoogleCalendarTool().execute("list")
    assert "timeMax" not in asked.asked[0] and said.startswith("Upcoming events (1):")
    assert abs(datetime.fromisoformat(asked.asked[0]["timeMin"]) - datetime.now().astimezone()) < timedelta(minutes=1)


async def test_a_list_that_was_cut_says_so(calendar):
    calendar([MEETING], more=True)
    assert "There are more events" in await GoogleCalendarTool().execute("list", start="2026-12-23", end="2026-12-23")


@pytest.mark.parametrize("window, said", [
    ({"start": "today"}, "start"), ({"end": "soon"}, "end"), ({"start": "2026-12-24", "end": "2026-12-23"}, "before"),
])
async def test_a_time_it_cannot_read_is_refused_not_ignored(calendar, window, said):
    asked = calendar([MEETING])
    answer = await GoogleCalendarTool().execute("list", **window)
    assert answer.startswith("Error") and said in answer and asked.asked == []


def test_the_agent_is_told_how_to_ask_for_a_day():
    tool = GoogleCalendarTool()
    assert "start and end" in tool.description and "list" in tool.parameters["properties"]["start"]["description"]
