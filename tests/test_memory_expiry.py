"""A memory that holds for a season ends when its season ends.

The gate gives "this month he is in Berlin" an end date. Voice already drops
it after that date; the chat prompt kept it for good, since nothing retired
it and MEMORY.md rendered every active item. Now it leaves as stale (not
rejected: the owner never said no), wherever MEMORY.md is written from."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flowly.memory.coordinator import open_memory_governance
from flowly.memory.dreamer import MemoryDreamerService as Dreamer

PAST = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat(timespec="seconds")
FUTURE = (datetime.now(timezone.utc) + timedelta(days=30)).isoformat(timespec="seconds")


@pytest.fixture
def mg(tmp_path):
    (tmp_path / "workspace" / "memory").mkdir(parents=True)
    return open_memory_governance(tmp_path, tmp_path / "workspace")


def _seed(mg):
    ended = mg.gov.add_item(kind="fact", text="Is in Berlin this month.", status="active", valid_to=PAST).id
    running = mg.gov.add_item(kind="fact", text="Is in Lisbon until spring.", status="active", valid_to=FUTURE).id
    lasting = mg.gov.add_item(kind="preference", text="Prefers short answers.", status="active").id
    return ended, running, lasting


def test_memory_md_never_states_a_memory_whose_season_ended(mg):
    _seed(mg)
    mg.refresh()
    text = mg.memory_store.read_long_term()
    assert "Berlin" not in text
    assert "Lisbon" in text and "short answers" in text


def test_an_ended_memory_goes_stale_once_and_is_not_a_no(mg):
    ended, running, lasting = _seed(mg)

    assert [i.id for i in mg.retire_expired()] == [ended]

    assert mg.gov.get_item(ended).status == "stale"
    assert mg.gov.get_item(running).status == "active"
    assert mg.gov.get_item(lasting).status == "active"
    assert mg.gov.audit_log(ended)[-1].reason == "expired"
    assert mg.gov.owner_rejected_items() == []
    assert mg.retire_expired() == []


class _NoDelta:
    def read_since(self, watermark, limit):
        return []


class _Nothing:
    def extract(self, *args, **kwargs):
        return []


def test_a_dreamer_pass_with_nothing_new_still_ends_a_season(mg):
    ended, _, _ = _seed(mg)
    refreshed = []
    dreamer = Dreamer(mg.gov, _NoDelta(), _Nothing(), on_committed=lambda: refreshed.append(1))

    dreamer.run()

    assert mg.gov.get_item(ended).status == "stale"
    assert refreshed  # MEMORY.md is written again without it
