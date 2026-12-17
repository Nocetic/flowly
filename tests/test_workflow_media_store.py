"""The store's ledger of pictures and videos a flow made (the daily guard's count)."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

import flowly.workflows.store as store_module
from flowly.workflows.models import MEDIA_WINDOW_SECONDS
from flowly.workflows.store import APPLICATION_ID, SCHEMA_VERSION, WorkflowStore
from tests.test_workflow_store import new_run, new_wf

DAY = MEDIA_WINDOW_SECONDS
NOW = 10_000_000.0


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "workflows" / "workflows.sqlite3"


@pytest.fixture
def store(path: Path) -> WorkflowStore:
    made = WorkflowStore(path)
    made.put_workflow(new_wf("wf1"), base_revision=None, by="owner")
    made.put_workflow(new_wf("wf2", "Other"), base_revision=None, by="owner")
    return made


def reserve(store: WorkflowStore, run: str, *, asked: int = 1, kind: str = "image", at: float = NOW,
            limit: int = 20, workflow: str = "wf1", node: str = "p", attempt: int = 1):
    return store.reserve_media(
        workflow_id=workflow, run_id=run, node_id=node, attempt=attempt, kind=kind, asked=asked, limit=limit, at=at,
    )


def rows(path: Path) -> list[tuple]:
    connection = sqlite3.connect(path)
    try:
        return connection.execute(
            "SELECT workflow_id, run_id, node_id, attempt, kind, asked, made FROM media_spends ORDER BY at"
        ).fetchall()
    finally:
        connection.close()


def test_a_reservation_under_the_limit_is_granted_and_counted(store: WorkflowStore) -> None:
    first = reserve(store, "r1", asked=4)
    assert (first.granted, first.used) == (True, 0)
    second = reserve(store, "r2", asked=4)
    assert (second.granted, second.used) == (True, 4)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 8


def test_a_reservation_over_the_limit_is_refused_with_when_it_frees(store: WorkflowStore) -> None:
    reserve(store, "r1", asked=4, at=NOW - 5000)
    reserve(store, "r2", asked=4, at=NOW - 3000)
    reserve(store, "r3", asked=4, at=NOW - 1000)
    refused = reserve(store, "r4", asked=4, limit=12)
    assert refused.granted is False
    assert refused.used == 12
    # Four must free: the oldest reservation leaves the window first.
    assert refused.frees_at == NOW - 5000 + DAY
    # Asking for more needs more to leave.
    assert reserve(store, "r5", asked=8, limit=12).frees_at == NOW - 3000 + DAY
    # Nothing of the refused tries was written.
    assert store.media_made("wf1", "image", since=NOW - DAY) == 12


def test_exactly_the_limit_is_allowed(store: WorkflowStore) -> None:
    for number in range(5):
        assert reserve(store, f"r{number}", asked=4).granted
    assert not reserve(store, "r9", asked=1).granted


def test_each_flow_and_each_kind_has_its_own_count(store: WorkflowStore) -> None:
    reserve(store, "r1", asked=3, kind="video", limit=3)
    assert reserve(store, "r2", asked=1, kind="video", limit=3).granted is False
    assert reserve(store, "r3", asked=4, kind="image").granted is True
    assert reserve(store, "r4", asked=1, kind="video", limit=3, workflow="wf2").granted is True


def test_a_try_sent_to_the_provider_counts_at_least_what_it_asked_for(store: WorkflowStore) -> None:
    reserve(store, "r1", asked=4)
    store.settle_media("r1", "p", 1, made=2, at=NOW + 1)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 4
    reserve(store, "r2", asked=1)
    store.settle_media("r2", "p", 1, made=3, at=NOW + 2, submitted=True)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 7


def test_a_try_that_never_reached_the_provider_counts_nothing(store: WorkflowStore) -> None:
    reserve(store, "r1", asked=4)
    store.settle_media("r1", "p", 1, made=0, at=NOW + 1, submitted=False)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 0


def test_each_try_of_a_retried_step_is_counted_apart(store: WorkflowStore) -> None:
    reserve(store, "r1", asked=2, attempt=1)
    store.settle_media("r1", "p", 1, made=2, at=NOW)
    reserve(store, "r1", asked=2, attempt=2)
    store.settle_media("r1", "p", 2, made=2, at=NOW)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 4


def test_a_reservation_never_settled_counts_what_was_asked_after_a_crash(path: Path, store: WorkflowStore) -> None:
    reserve(store, "r1", asked=4)
    # The process ends between the reservation and its settling; the next one opens the file.
    again = WorkflowStore(path)
    assert again.media_made("wf1", "image", since=NOW - DAY) == 4
    assert reserve(again, "r2", asked=4, limit=6).granted is False


def test_settling_twice_or_settling_nothing_changes_nothing_else(store: WorkflowStore) -> None:
    store.settle_media("nobody", "p", 1, made=3, at=NOW)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 0
    reserve(store, "r1", asked=4)
    store.settle_media("r1", "p", 1, made=1, at=NOW, submitted=False)
    store.settle_media("r1", "p", 1, made=1, at=NOW, submitted=False)
    assert store.media_made("wf1", "image", since=NOW - DAY) == 1


def test_rows_older_than_two_days_that_count_nothing_are_deleted_on_reserve_and_on_settle(
    path: Path, store: WorkflowStore,
) -> None:
    reserve(store, "old1", at=NOW - 2 * DAY - 10)
    store.settle_media("old1", "p", 1, made=0, at=NOW - 2 * DAY - 10, submitted=False)
    reserve(store, "kept", at=NOW - DAY - 10)
    assert len(rows(path)) == 2
    reserve(store, "r1", at=NOW)
    assert [row[1] for row in rows(path)] == ["kept", "r1"]
    reserve(store, "late", at=NOW)  # stays: it is new
    store.settle_media("late", "p", 1, made=0, at=NOW + 2 * DAY + 20, submitted=False)
    # "late" counts nothing and is old by then; the others count, and are among the newest that do.
    assert sorted(row[1] for row in rows(path)) == ["kept", "r1"]


def test_outside_the_window_nothing_counts(store: WorkflowStore) -> None:
    reserve(store, "r1", asked=4, at=NOW - DAY - 1)
    assert reserve(store, "r2", asked=4, limit=4).granted is True


def test_deleting_a_flow_deletes_its_ledger(path: Path, store: WorkflowStore) -> None:
    reserve(store, "r1", asked=2)
    reserve(store, "r2", asked=2, workflow="wf2")
    assert store.delete_workflow("wf1") is True
    assert [row[0] for row in rows(path)] == ["wf2"]


@pytest.mark.parametrize("bad", [
    {"kind": "audio"}, {"asked": -1}, {"attempt": 0}, {"limit": -1}, {"asked": True},
])
def test_a_reservation_that_makes_no_sense_is_refused(store: WorkflowStore, bad: dict) -> None:
    arguments = {"workflow_id": "wf1", "run_id": "r1", "node_id": "p", "attempt": 1, "kind": "image",
                 "asked": 1, "limit": 20, "at": NOW, **bad}
    with pytest.raises(ValueError):
        store.reserve_media(**arguments)


# ── the upgrade from schema 3 ───────────────────────────────────────


def schema_3_store(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A file as the store at schema 3 wrote it: the same statements, stopped at 3."""
    monkeypatch.setattr(store_module, "SCHEMA_VERSION", 3)
    old = WorkflowStore(path)
    old.put_workflow(new_wf("wf1"), base_revision=None, by="owner")
    old.create_run(new_run("r1"), [])
    monkeypatch.undo()


def test_a_schema_3_store_is_upgraded_in_place_and_keeps_everything(path: Path, monkeypatch) -> None:
    schema_3_store(path, monkeypatch)
    connection = sqlite3.connect(path)
    tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
    connection.close()
    assert "media_spends" not in tables

    store = WorkflowStore(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 4
        assert connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID
        assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
    finally:
        connection.close()
    assert [wf.id for wf in store.list_workflows()] == ["wf1"]
    assert store.get_run("r1")[0].id == "r1"
    assert reserve(store, "r1", asked=2).granted
    before = path.read_bytes()
    # A second open finds it upgraded and changes nothing.
    again = WorkflowStore(path)
    assert again.media_made("wf1", "image", since=NOW - DAY) == 2
    assert path.read_bytes() == before


def test_the_upgrade_to_4_is_whole_or_not_at_all(path: Path, monkeypatch) -> None:
    schema_3_store(path, monkeypatch)
    steps = dict(store_module._MIGRATIONS)
    steps[4] = (*steps[4], "CREATE TABLE broken (")
    monkeypatch.setattr(store_module, "_MIGRATIONS", steps)
    with pytest.raises(store_module.StoreError):
        WorkflowStore(path)
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 3
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    assert "media_spends" not in tables
    monkeypatch.undo()
    assert [wf.id for wf in WorkflowStore(path).list_workflows()] == ["wf1"]


# ── a wrong clock ───────────────────────────────────────────────────


def test_a_clock_that_jumps_ahead_does_not_forget_what_was_made(store: WorkflowStore) -> None:
    for index in range(5):
        assert reserve(store, f"r{index}", asked=4).granted
        store.settle_media(f"r{index}", "p", 1, made=4, at=NOW)
    assert not reserve(store, "r5", at=NOW + 60).granted
    # One settle (any flow's step) while the clock is three days ahead, and a reservation then too:
    store.settle_media("nobody", "p", 1, made=0, at=NOW + 3 * DAY)
    reserve(store, "ahead", asked=1, at=NOW + 3 * DAY, workflow="wf2")
    # The clock is corrected an hour later: the day is still full.
    assert not reserve(store, "r6", at=NOW + 3600).granted
    assert store.media_made("wf1", "image", since=NOW - DAY) == 20


def test_what_was_made_while_the_clock_was_ahead_still_counts_after_it_is_set_back(store: WorkflowStore) -> None:
    for index in range(5):
        assert reserve(store, f"r{index}", asked=4, at=NOW + 2 * DAY).granted
    # Set back two days: the rows dated ahead count, they are not forgiven.
    assert not reserve(store, "back", asked=1, at=NOW).granted


def test_old_rows_are_still_dropped_but_never_the_ones_that_could_fill_a_day(path: Path, store: WorkflowStore) -> None:
    for index in range(30):
        reserve(store, f"old{index}", asked=1, at=NOW - 10 * DAY + index, limit=100)
    reserve(store, "zero", asked=3, at=NOW - 10 * DAY, limit=100)
    store.settle_media("zero", "p", 1, made=0, at=NOW - 10 * DAY, submitted=False)
    reserve(store, "now", asked=1, at=NOW)
    kept = sorted(row[1] for row in rows(path))
    # The newest 20 that count stay (a day's limit of pictures); one that counted nothing goes.
    assert kept == sorted([f"old{index}" for index in range(10, 30)] + ["now"])
