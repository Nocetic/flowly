"""The workflows store: flows, versions, runs, steps and waits in SQLite."""

from __future__ import annotations

import json
import sqlite3
import stat
from dataclasses import replace
from itertools import count
from pathlib import Path

import pytest

from flowly.workflows.models import (
    FORMAT_VERSION,
    GraphError,
    Run,
    Step,
    StepOutput,
    Wait,
    Workflow,
    parse_graph,
)
from flowly.workflows.store import (
    APPLICATION_ID,
    MAX_VERSIONS,
    SCHEMA_VERSION,
    NotFoundError,
    RevisionConflict,
    StoreError,
    WorkflowStore,
)

GRAPH = {
    "formatVersion": 1,
    "nodes": [
        {"id": "n1", "ref": "start", "kind": "when", "name": "", "config": {}},
        {"id": "n2", "ref": "read", "kind": "agent", "name": "Read", "config": {"profile": "mira", "task": "Read"}},
        {"id": "n3", "ref": "ok", "kind": "ask", "name": "", "config": {}},
    ],
    "edges": [
        {"id": "e1", "from": "n1", "port": "out", "to": "n2"},
        {"id": "e2", "from": "n2", "port": "out", "to": "n3"},
    ],
    "marks": [{"type": "note", "text": "hi"}],
}


def new_wf(workflow_id: str = "wf1", name: str = "Morning mail") -> Workflow:
    return Workflow(
        id=workflow_id,
        name=name,
        state="draft",
        graph=parse_graph(GRAPH),
        revision=0,
        created_at=0.0,
        updated_at=0.0,
    )


def new_run(run_id: str, workflow_id: str = "wf1", *, status: str = "running", started_at: float = 100.0) -> Run:
    return Run(
        id=run_id,
        workflow_id=workflow_id,
        revision=1,
        graph=parse_graph(GRAPH),
        trigger={"kind": "manual"},
        mode="live",
        status=status,
        started_at=started_at,
        ended_at=None if status in ("running", "waiting") else started_at + 5,
    )


def new_wait(wait_id: str = "w1", run_id: str = "r1") -> Wait:
    return Wait(
        id=wait_id,
        run_id=run_id,
        node_id="n3",
        kind="ask",
        question="Send it?",
        choices=[{"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"}],
        asked_at=110.0,
        ref={"conversation": "x"},
    )


class Clock:
    def __init__(self) -> None:
        self._ticks = count(1000)

    def __call__(self) -> float:
        return float(next(self._ticks))


@pytest.fixture
def path(tmp_path: Path) -> Path:
    return tmp_path / "workflows" / "workflows.sqlite3"


@pytest.fixture
def store(path: Path) -> WorkflowStore:
    return WorkflowStore(path, clock=Clock())


# ── the file ────────────────────────────────────────────────────────


def test_a_new_file_is_private_and_stamped(path: Path) -> None:
    WorkflowStore(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    connection = sqlite3.connect(path)
    try:
        assert connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID == 0x464C5946
        assert connection.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 1
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    finally:
        connection.close()
    assert {"workflows", "versions", "runs", "steps", "waits"} <= tables


def test_an_empty_file_gets_the_schema(path: Path) -> None:
    path.parent.mkdir(parents=True)
    path.write_bytes(b"")
    store = WorkflowStore(path)
    assert store.list_workflows() == []
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_opening_twice_keeps_what_is_there(path: Path) -> None:
    WorkflowStore(path).put_workflow(new_wf(), base_revision=None, by="owner")
    assert [wf.id for wf in WorkflowStore(path).list_workflows()] == ["wf1"]


def test_a_file_of_another_application_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "other.sqlite3"
    connection = sqlite3.connect(other)
    connection.executescript("PRAGMA application_id = 1234; CREATE TABLE notes (body TEXT); INSERT INTO notes VALUES ('x');")
    connection.close()
    before = other.read_bytes()
    with pytest.raises(StoreError):
        WorkflowStore(other)
    assert other.read_bytes() == before


def test_a_database_without_an_application_id_but_with_tables_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "plain.sqlite3"
    connection = sqlite3.connect(other)
    connection.executescript("CREATE TABLE notes (body TEXT);")
    connection.close()
    before = other.read_bytes()
    with pytest.raises(StoreError):
        WorkflowStore(other)
    assert other.read_bytes() == before


def test_a_file_that_is_not_a_database_is_refused(tmp_path: Path) -> None:
    other = tmp_path / "text.sqlite3"
    other.write_bytes(b"this is a text file, not a database at all" * 20)
    before = other.read_bytes()
    with pytest.raises(StoreError):
        WorkflowStore(other)
    assert other.read_bytes() == before


def test_a_store_from_a_newer_flowly_is_refused(path: Path) -> None:
    WorkflowStore(path)
    connection = sqlite3.connect(path)
    connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    connection.close()
    before = path.read_bytes()
    with pytest.raises(StoreError):
        WorkflowStore(path)
    assert path.read_bytes() == before


# ── workflows and versions ──────────────────────────────────────────


def test_create_then_edit_bumps_the_revision_and_keeps_a_version(store: WorkflowStore) -> None:
    wf = store.put_workflow(new_wf(), base_revision=None, by="owner")
    assert wf.revision == 1
    assert wf.created_at == wf.updated_at

    edited_graph = parse_graph({**GRAPH, "marks": []})
    edited = store.put_workflow(replace(wf, name="Evening mail", graph=edited_graph), base_revision=1, by="agent")
    assert edited.revision == 2
    assert edited.created_at == wf.created_at
    assert edited.updated_at > wf.updated_at

    saved = store.get_workflow("wf1")
    assert saved == edited
    versions = store.list_versions("wf1")
    assert [(v.revision, v.name, v.by, v.at) for v in versions] == [(1, "Morning mail", "owner", wf.updated_at)]
    assert versions[0].graph == wf.graph


def test_creating_an_existing_id_is_refused(store: WorkflowStore) -> None:
    wf = store.put_workflow(new_wf(), base_revision=None, by="owner")
    with pytest.raises(RevisionConflict) as caught:
        store.put_workflow(new_wf(name="Other"), base_revision=None, by="agent")
    assert caught.value.current == wf.revision
    assert store.get_workflow("wf1").name == "Morning mail"


def test_a_stale_base_revision_is_refused(store: WorkflowStore) -> None:
    wf = store.put_workflow(new_wf(), base_revision=None, by="owner")
    store.put_workflow(replace(wf, name="b"), base_revision=wf.revision, by="owner")
    with pytest.raises(RevisionConflict) as caught:
        store.put_workflow(replace(wf, name="c"), base_revision=wf.revision, by="agent")
    assert caught.value.current == wf.revision + 1
    assert store.get_workflow("wf1").name == "b"
    assert len(store.list_versions("wf1")) == 1


def test_editing_a_missing_flow_is_not_found(store: WorkflowStore) -> None:
    with pytest.raises(NotFoundError):
        store.put_workflow(new_wf(), base_revision=3, by="owner")
    assert store.get_workflow("wf1") is None


def test_a_bad_state_or_id_is_refused_before_writing(store: WorkflowStore) -> None:
    with pytest.raises(ValueError):
        store.put_workflow(replace(new_wf(), state="running"), base_revision=None, by="owner")
    with pytest.raises(ValueError):
        store.put_workflow(new_wf(workflow_id="no spaces"), base_revision=None, by="owner")
    assert store.list_workflows() == []


def test_versions_keep_the_newest_fifty(store: WorkflowStore) -> None:
    wf = store.put_workflow(new_wf(), base_revision=None, by="owner")
    for index in range(MAX_VERSIONS + 5):
        wf = store.put_workflow(replace(wf, name=f"v{index}"), base_revision=wf.revision, by="owner")
    versions = store.list_versions("wf1")
    assert len(versions) == MAX_VERSIONS == 50
    assert [v.revision for v in versions] == list(range(wf.revision - MAX_VERSIONS, wf.revision))


def test_list_workflows_is_oldest_first(store: WorkflowStore) -> None:
    store.put_workflow(new_wf("b"), base_revision=None, by="owner")
    store.put_workflow(new_wf("a"), base_revision=None, by="owner")
    assert [wf.id for wf in store.list_workflows()] == ["b", "a"]


def test_delete_workflow_drops_its_versions(store: WorkflowStore) -> None:
    wf = store.put_workflow(new_wf(), base_revision=None, by="owner")
    store.put_workflow(replace(wf, name="b"), base_revision=1, by="owner")
    assert store.delete_workflow("wf1") is True
    assert store.delete_workflow("wf1") is False
    assert store.get_workflow("wf1") is None
    assert store.list_versions("wf1") == []
    again = store.put_workflow(new_wf(), base_revision=None, by="owner")
    assert again.revision == 1


def test_a_flow_from_a_newer_format_is_left_untouched(store: WorkflowStore, path: Path) -> None:
    store.put_workflow(new_wf("old"), base_revision=None, by="owner")
    wf = store.put_workflow(new_wf("new"), base_revision=None, by="owner")
    newer = wf.to_json()
    newer["graph"]["formatVersion"] = FORMAT_VERSION + 1
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE workflows SET record_json = ?, format_version = ? WHERE id = 'new'",
        (json.dumps(newer), FORMAT_VERSION + 1),
    )
    connection.commit()
    connection.close()

    assert [item.id for item in store.list_workflows()] == ["old"]
    with pytest.raises(GraphError) as caught:
        store.get_workflow("new")
    assert caught.value.code == "FORMAT_NEWER"
    with pytest.raises(GraphError) as caught:
        store.put_workflow(replace(wf, name="x"), base_revision=wf.revision, by="owner")
    assert caught.value.code == "FORMAT_NEWER"

    connection = sqlite3.connect(path)
    row = connection.execute("SELECT record_json, revision FROM workflows WHERE id = 'new'").fetchone()
    connection.close()
    assert json.loads(row[0]) == newer
    assert row[1] == wf.revision


# ── runs, steps, waits ──────────────────────────────────────────────


def test_create_run_and_read_it_back(store: WorkflowStore) -> None:
    run = new_run("r1")
    steps = [Step(run_id="r1", node_id="n1", status="done", output=StepOutput(text="go")), Step(run_id="r1", node_id="n2")]
    store.create_run(run, steps)
    loaded = store.get_run("r1")
    assert loaded is not None
    got_run, got_steps, got_waits = loaded
    assert got_run == run
    assert got_steps == steps
    assert got_waits == []
    assert store.get_run("nope") is None


def test_a_run_id_is_created_once(store: WorkflowStore) -> None:
    store.create_run(new_run("r1"), [])
    with pytest.raises(StoreError):
        store.create_run(new_run("r1", status="done"), [])
    assert store.get_run("r1")[0].status == "running"


def test_save_progress_upserts_steps_by_attempt_and_waits_by_id(store: WorkflowStore) -> None:
    run = new_run("r1")
    store.create_run(run, [Step(run_id="r1", node_id="n2"), Step(run_id="r1", node_id="n1", status="done")])

    first = Step(run_id="r1", node_id="n2", attempt=1, status="failed", error="timed out", started_at=101.0, ended_at=102.0)
    second = Step(run_id="r1", node_id="n2", attempt=2, status="running", started_at=103.0)
    store.save_progress(run, [first, second])
    third_view = Step(
        run_id="r1", node_id="n2", attempt=2, status="done", started_at=103.0, ended_at=104.0,
        output=StepOutput(text="digest", fields={"urgent": True}, files=["/tmp/a.txt"], detail={"turns": 1}),
        tie={"sessionKey": "desktop:profile-flow:r1:n2"},
    )
    wait = new_wait()
    waiting = replace(run, status="waiting")
    store.save_progress(waiting, [third_view, Step(run_id="r1", node_id="n3", status="waiting")], [wait])
    store.save_progress(waiting, (), [replace(wait, question="Send the digest?")])

    got_run, got_steps, got_waits = store.get_run("r1")
    assert got_run.status == "waiting"
    assert [(s.node_id, s.attempt, s.status) for s in got_steps] == [
        ("n1", 1, "done"), ("n2", 1, "failed"), ("n2", 2, "done"), ("n3", 1, "waiting"),
    ]
    assert got_steps[2] == third_view
    assert got_waits == [replace(wait, question="Send the digest?")]


def test_progress_is_one_transaction(store: WorkflowStore, monkeypatch: pytest.MonkeyPatch) -> None:
    run = new_run("r1")
    store.create_run(run, [Step(run_id="r1", node_id="n2")])

    def broken(connection: sqlite3.Connection, wait: Wait) -> None:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(store, "_write_wait", broken)
    with pytest.raises(StoreError):
        store.save_progress(
            replace(run, status="waiting"),
            [Step(run_id="r1", node_id="n2", status="waiting")],
            [new_wait()],
        )
    got_run, got_steps, got_waits = store.get_run("r1")
    assert got_run.status == "running"
    assert [s.status for s in got_steps] == ["pending"]
    assert got_waits == []


def test_progress_for_an_unknown_run_or_a_foreign_record_is_refused(store: WorkflowStore) -> None:
    with pytest.raises(NotFoundError):
        store.save_progress(new_run("ghost"), [])
    store.create_run(new_run("r1"), [])
    store.create_run(new_run("r2"), [])
    with pytest.raises(ValueError):
        store.save_progress(new_run("r1"), [Step(run_id="r2", node_id="n1")])
    with pytest.raises(ValueError):
        store.save_progress(new_run("r1"), (), [new_wait(run_id="r2")])
    assert store.get_run("r1")[1] == []
    assert store.get_run("r2")[1] == []


def test_answer_wait_answers_once(store: WorkflowStore) -> None:
    run = new_run("r1", status="waiting")
    store.create_run(run, [])
    store.save_progress(run, (), [new_wait()])
    answered = store.answer_wait("w1", answer="approve", text="ok", by="desktop", at=200.0)
    assert answered == replace(new_wait(), answered_at=200.0, answer="approve", text="ok", by="desktop")
    assert store.answer_wait("w1", answer="reject", text="", by="phone", at=201.0) is None
    assert store.get_run("r1")[2] == [answered]
    assert store.answer_wait("missing", answer="approve", text="", by="phone", at=201.0) is None


def test_two_stores_answering_one_wait_settle_on_the_first(path: Path) -> None:
    desktop = WorkflowStore(path)
    phone = WorkflowStore(path)
    run = new_run("r1", status="waiting")
    desktop.create_run(run, [])
    desktop.save_progress(run, (), [new_wait()])
    first = phone.answer_wait("w1", answer="reject", text="", by="phone", at=300.0)
    second = desktop.answer_wait("w1", answer="approve", text="", by="desktop", at=300.5)
    assert first is not None and first.answer == "reject"
    assert second is None
    assert desktop.get_run("r1")[2][0].answer == "reject"


def test_saving_an_unanswered_copy_never_clears_an_answer(store: WorkflowStore) -> None:
    run = new_run("r1", status="waiting")
    store.create_run(run, [])
    store.save_progress(run, (), [new_wait()])
    store.answer_wait("w1", answer="approve", text="", by="phone", at=200.0)
    store.save_progress(run, (), [new_wait()])
    wait = store.get_run("r1")[2][0]
    assert wait.answered_at == 200.0
    assert wait.answer == "approve"
    assert store.answer_wait("w1", answer="reject", text="", by="desktop", at=201.0) is None


def test_find_wait_reads_one_wait_of_any_run(store: WorkflowStore) -> None:
    run = new_run("r1", status="waiting")
    store.create_run(run, [])
    store.save_progress(run, (), [new_wait()])
    assert store.find_wait("w1") == new_wait()
    answered = store.answer_wait("w1", answer="approve", text="", by="phone", at=200.0)
    # A run that ended (here: a restart later, with nothing in memory) still
    # finds its wait, answered, so a late answer can be told it came too late.
    store.save_progress(replace(run, status="done", ended_at=210.0))
    assert store.find_wait("w1") == answered
    assert store.find_wait("missing") is None
    assert store.find_wait("") is None


def test_list_runs_is_newest_first_and_open_runs_are_running_or_waiting(store: WorkflowStore) -> None:
    store.create_run(new_run("r1", status="done", started_at=100.0), [])
    store.create_run(new_run("r2", status="waiting", started_at=200.0), [])
    store.create_run(new_run("r3", status="running", started_at=300.0), [])
    store.create_run(new_run("r4", status="skipped", started_at=300.0), [])
    store.create_run(new_run("x1", workflow_id="wf2", status="running", started_at=50.0), [])
    assert [run.id for run in store.list_runs("wf1")] == ["r4", "r3", "r2", "r1"]
    assert [run.id for run in store.list_runs("wf1", limit=2)] == ["r4", "r3"]
    assert sorted(store.open_run_ids()) == ["r2", "r3", "x1"]
    with pytest.raises(ValueError):
        store.list_runs("wf1", limit=0)


def test_a_run_survives_deleting_its_workflow(store: WorkflowStore) -> None:
    store.put_workflow(new_wf(), base_revision=None, by="owner")
    run = new_run("r1", status="waiting")
    store.create_run(run, [Step(run_id="r1", node_id="n3", status="waiting")])
    store.save_progress(run, (), [new_wait()])
    assert store.delete_workflow("wf1") is True

    got_run, got_steps, got_waits = store.get_run("r1")
    assert got_run.graph == parse_graph(GRAPH)
    assert [s.node_id for s in got_steps] == ["n3"]
    assert store.open_run_ids() == ["r1"]
    assert store.answer_wait("w1", answer="approve", text="", by="owner", at=500.0) is not None
    store.save_progress(replace(run, status="done", ended_at=501.0), [Step(run_id="r1", node_id="n3", status="done")])
    assert store.get_run("r1")[0].status == "done"
    assert [r.id for r in store.list_runs("wf1")] == ["r1"]


def test_prune_runs_drops_the_oldest_finished_runs_with_their_steps_and_waits(store: WorkflowStore, path: Path) -> None:
    for index in range(6):
        run_id = f"r{index}"
        store.create_run(new_run(run_id, status="done", started_at=100.0 + index), [Step(run_id=run_id, node_id="n2", status="done")])
        store.save_progress(new_run(run_id, status="done", started_at=100.0 + index), (), [new_wait(f"w{index}", run_id)])
    store.create_run(new_run("open", status="waiting", started_at=10.0), [Step(run_id="open", node_id="n3", status="waiting")])
    store.create_run(new_run("other", workflow_id="wf2", status="done", started_at=1.0), [])

    assert store.prune_runs("wf1", keep=2) == 4
    assert [run.id for run in store.list_runs("wf1")] == ["r5", "r4", "open"]
    assert store.get_run("r0") is None
    assert store.get_run("other") is not None

    connection = sqlite3.connect(path)
    steps = connection.execute("SELECT DISTINCT run_id FROM steps ORDER BY run_id").fetchall()
    waits = connection.execute("SELECT run_id FROM waits ORDER BY run_id").fetchall()
    connection.close()
    assert steps == [("open",), ("r4",), ("r5",)]
    assert waits == [("r4",), ("r5",)]

    with pytest.raises(ValueError):
        store.prune_runs("wf1", keep=-1)


def test_create_run_prunes_the_flow(path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import flowly.workflows.store as store_module

    monkeypatch.setattr(store_module, "KEEP_RUNS", 3)
    store = WorkflowStore(path)
    for index in range(5):
        store.create_run(new_run(f"r{index}", status="done", started_at=100.0 + index), [])
    store.create_run(new_run("live", status="running", started_at=200.0), [])
    assert [run.id for run in store.list_runs("wf1", limit=50)] == ["live", "r4", "r3", "r2"]


def test_a_run_from_a_newer_format_is_left_alone(store: WorkflowStore, path: Path) -> None:
    store.create_run(new_run("r1", status="waiting"), [])
    store.create_run(new_run("r2", status="done"), [])
    newer = new_run("r1", status="waiting").to_json()
    newer["graph"]["formatVersion"] = FORMAT_VERSION + 1
    connection = sqlite3.connect(path)
    connection.execute(
        "UPDATE runs SET record_json = ?, format_version = ? WHERE id = 'r1'",
        (json.dumps(newer), FORMAT_VERSION + 1),
    )
    connection.commit()
    connection.close()
    assert store.open_run_ids() == []
    assert [run.id for run in store.list_runs("wf1")] == ["r2"]
    with pytest.raises(GraphError) as caught:
        store.get_run("r1")
    assert caught.value.code == "FORMAT_NEWER"


def test_a_corrupt_record_is_a_store_error(store: WorkflowStore, path: Path) -> None:
    store.put_workflow(new_wf(), base_revision=None, by="owner")
    connection = sqlite3.connect(path)
    connection.execute("UPDATE workflows SET record_json = '{not json' WHERE id = 'wf1'")
    connection.commit()
    connection.close()
    with pytest.raises(StoreError):
        store.get_workflow("wf1")


def test_reopening_the_file_reads_everything_back(tmp_path: Path) -> None:
    path = tmp_path / "workflows.sqlite3"
    first = WorkflowStore(path)
    wf = first.put_workflow(new_wf(), base_revision=None, by="owner")
    wf = first.put_workflow(replace(wf, state="on"), base_revision=1, by="owner")
    run = new_run("r1", status="waiting")
    steps = [
        Step(run_id="r1", node_id="n1", status="done", output=StepOutput(text="go")),
        Step(run_id="r1", node_id="n2", status="done", input={"read": "x"}, output=StepOutput(text="t" * 40_000, port="out")),
        Step(run_id="r1", node_id="n3", status="waiting", started_at=105.0),
    ]
    first.create_run(run, steps)
    first.save_progress(run, (), [new_wait()])
    answered = first.answer_wait("w1", answer="approve", text="fine", by="owner", at=150.0)

    second = WorkflowStore(path)
    assert second.list_workflows() == [wf]
    assert second.get_workflow("wf1") == wf
    assert [v.revision for v in second.list_versions("wf1")] == [1]
    assert second.get_run("r1") == (run, steps, [answered])
    assert second.list_runs("wf1") == [run]
    assert second.open_run_ids() == ["r1"]
