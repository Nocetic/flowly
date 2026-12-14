"""Schedule triggers: the scheduler jobs a set of flows needs, kept in step.

A real ``CronService`` on ``tmp_path`` that is never started: ``sync`` only
reads and writes the job store, it never runs a job.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import time
from pathlib import Path
from typing import Any

import pytest

from flowly.cron.service import CronService
from flowly.cron.types import CronJob, CronSchedule
from flowly.workflows.models import GraphError, Node, Workflow, parse_graph
from flowly.workflows.schedule import (
    SOURCE,
    JobSpec,
    desired_jobs,
    next_runs,
    schedule_of,
    source_id_of,
    sync,
)

ALL_LIFECYCLES = {"scheduled", "paused", "completed", "archived"}


# ── helpers ─────────────────────────────────────────────────────────


def when(node_id: str, ref: str, schedule: dict[str, Any] | None = None, name: str = "") -> dict:
    config: dict[str, Any] = {}
    if schedule is not None:
        config["schedule"] = schedule
    return {"id": node_id, "ref": ref, "kind": "when", "name": name, "config": config}


def agent(node_id: str, ref: str) -> dict:
    return {"id": node_id, "ref": ref, "kind": "agent", "name": "",
            "config": {"profile": "default", "task": "Read my mail."}}


def flow(
    wf_id: str,
    *nodes: dict,
    state: str = "on",
    name: str = "Morning mail",
    revision: int = 1,
) -> Workflow:
    graph = parse_graph({"formatVersion": 1, "nodes": list(nodes), "edges": []})
    return Workflow(id=wf_id, name=name, state=state, graph=graph, revision=revision,
                    created_at=1.0, updated_at=1.0)


CRON_9 = {"kind": "cron", "expr": "0 9 * * *", "tz": "Europe/Istanbul"}
CRON_10 = {"kind": "cron", "expr": "0 10 * * *", "tz": "Europe/Istanbul"}


def morning(state: str = "on", schedule: dict[str, Any] | None = None, **kw: Any) -> Workflow:
    return flow("w1", when("n1", "start", CRON_9 if schedule is None else schedule),
                agent("n2", "read"), state=state, **kw)


@pytest.fixture
def cron(tmp_path: Path) -> CronService:
    return CronService(tmp_path / "cron" / "jobs.json")


def every_job(cron: CronService) -> list[CronJob]:
    return cron.list_jobs(lifecycles=ALL_LIFECYCLES)


def workflow_jobs(cron: CronService) -> list[CronJob]:
    return [job for job in every_job(cron) if job.source == SOURCE]


def scheduled(cron: CronService) -> list[CronJob]:
    """What will fire: the jobs the scheduler's own default list shows."""
    return [job for job in cron.list_jobs() if job.source == SOURCE]


def snapshot(job: CronJob) -> dict[str, Any]:
    return json.loads(json.dumps(job, default=lambda o: o.__dict__))


def future_ms(days: int = 3) -> int:
    return int((time.time() + days * 86_400) * 1000)


# ── schedule_of ─────────────────────────────────────────────────────


def node_of(schedule: Any = None, *, kind: str = "when", absent: bool = False) -> Node:
    config = {} if absent else {"schedule": schedule}
    return Node(id="n1", ref="start", kind=kind, name="", config=config)


def test_a_manual_trigger_has_no_schedule():
    assert schedule_of(node_of(absent=True)) is None
    assert schedule_of(node_of(None)) is None


def test_a_step_that_is_not_a_trigger_has_no_schedule():
    assert schedule_of(node_of(CRON_9, kind="agent")) is None


def test_a_cron_trigger_keeps_its_expression_and_zone():
    assert schedule_of(node_of(CRON_9)) == CronSchedule(
        kind="cron", expr="0 9 * * *", tz="Europe/Istanbul"
    )
    assert schedule_of(node_of({"kind": "cron", "expr": "*/5 * * * *"})) == CronSchedule(
        kind="cron", expr="*/5 * * * *"
    )


def test_an_every_trigger_keeps_its_interval():
    assert schedule_of(node_of({"kind": "every", "everyMs": 3_600_000})) == CronSchedule(
        kind="every", every_ms=3_600_000
    )


def test_an_at_trigger_reads_a_time_with_an_offset_a_zone_or_milliseconds():
    with_offset = schedule_of(node_of({"kind": "at", "at": "2026-12-24T09:00:00+03:00"}))
    expected = int(dt.datetime(2026, 12, 24, 6, 0, tzinfo=dt.timezone.utc).timestamp() * 1000)
    assert with_offset == CronSchedule(kind="at", at_ms=expected)

    in_zone = schedule_of(node_of({"kind": "at", "at": "2026-12-24T09:00", "tz": "Europe/Istanbul"}))
    assert in_zone == CronSchedule(kind="at", at_ms=expected, tz="Europe/Istanbul")

    assert schedule_of(node_of({"kind": "at", "at": expected})) == CronSchedule(kind="at", at_ms=expected)


@pytest.mark.parametrize(
    "schedule",
    [
        "every day",
        {"kind": "lunar"},
        {"kind": "cron"},
        {"kind": "cron", "expr": "not a cron line"},
        {"kind": "cron", "expr": "0 9 * * *", "tz": "Mars/Olympus"},
        {"kind": "cron", "expr": "0 9 * * *", "tz": 3},
        {"kind": "every"},
        {"kind": "every", "everyMs": 30_000},
        {"kind": "every", "everyMs": True},
        {"kind": "every", "everyMs": 90_000.5},
        {"kind": "at"},
        {"kind": "at", "at": "tomorrow morning"},
        {"kind": "at", "at": -5},
        {"kind": "at", "at": False},
    ],
)
def test_a_bad_schedule_is_refused_with_a_plain_sentence(schedule: Any):
    with pytest.raises(GraphError) as caught:
        schedule_of(node_of(schedule))
    assert caught.value.code == "SCHEDULE_INVALID"
    assert caught.value.message.endswith(".")


# ── desired_jobs ────────────────────────────────────────────────────


def test_desired_jobs_ignores_drafts_paused_flows_and_manual_triggers():
    specs = desired_jobs([
        morning(state="draft"),
        flow("w2", when("n1", "start", CRON_9), state="paused"),
        flow("w3", when("n1", "by_hand")),
        flow("w4", when("n7", "start", {"kind": "every", "everyMs": 120_000}), name="Tick"),
    ])
    assert specs == [
        JobSpec(source_id="w4:n7", name="Tick", schedule=CronSchedule(kind="every", every_ms=120_000),
                workflow_id="w4", node_id="n7"),
    ]


def test_two_schedule_triggers_make_two_jobs_with_their_own_names():
    wf = flow("w1", when("n1", "morning", CRON_9, name="Mornings"), when("n2", "evening", CRON_10),
              when("n3", "by_hand"))
    specs = desired_jobs([wf])
    assert [(s.source_id, s.name) for s in specs] == [
        ("w1:n1", "Morning mail · Mornings"),
        ("w1:n2", "Morning mail · evening"),
    ]


def test_a_bad_trigger_is_left_out_and_does_not_stop_the_others():
    specs = desired_jobs([
        flow("w1", when("n1", "start", {"kind": "lunar"})),
        flow("w2", when("n1", "start", CRON_9)),
    ])
    assert [s.source_id for s in specs] == ["w2:n1"]


def test_a_flow_without_a_name_still_names_its_job():
    (spec,) = desired_jobs([morning(name="   ")])
    assert spec.name == "Untitled flow"


def test_source_id_names_the_flow_and_the_trigger():
    assert source_id_of("w1", "n1") == "w1:n1"


# ── sync ────────────────────────────────────────────────────────────


def test_an_on_flow_with_a_cron_trigger_gets_one_workflow_job(cron: CronService):
    sync(cron, [morning()])
    (job,) = every_job(cron)
    assert job.payload.kind == "workflow"
    assert (job.payload.workflow_id, job.payload.node_id) == ("w1", "n1")
    assert (job.source, job.source_id) == ("workflow", "w1:n1")
    assert job.schedule == CronSchedule(kind="cron", expr="0 9 * * *", tz="Europe/Istanbul")
    assert job.name == "Morning mail"
    assert job.lifecycle == "scheduled" and job.enabled
    assert job.state.next_run_at_ms is not None
    # The flow tells the owner itself when a run fails; the scheduler's own
    # "job is broken" message would be a second, vaguer one.
    assert job.failure_alert_after == 0
    assert job.payload.deliver is False


def test_sync_is_idempotent_and_writes_nothing_the_second_time(cron: CronService):
    sync(cron, [morning()])
    before = cron.store_path.read_bytes()
    (first,) = workflow_jobs(cron)
    sync(cron, [morning()])
    sync(cron, [morning()])
    assert cron.store_path.read_bytes() == before
    assert [job.id for job in workflow_jobs(cron)] == [first.id]


def test_changing_the_expression_updates_the_same_job(cron: CronService):
    sync(cron, [morning()])
    (before,) = workflow_jobs(cron)
    sync(cron, [morning(schedule=CRON_10, revision=2)])
    (after,) = workflow_jobs(cron)
    assert after.id == before.id
    assert after.schedule.expr == "0 10 * * *"
    hour = dt.datetime.fromtimestamp(after.state.next_run_at_ms / 1000,
                                     tz=dt.timezone(dt.timedelta(hours=3))).hour
    assert hour == 10


def test_changing_the_kind_of_schedule_updates_the_same_job(cron: CronService):
    sync(cron, [morning()])
    (before,) = workflow_jobs(cron)
    sync(cron, [morning(schedule={"kind": "every", "everyMs": 600_000})])
    (after,) = workflow_jobs(cron)
    assert after.id == before.id
    assert after.schedule == CronSchedule(kind="every", every_ms=600_000)
    assert after.repeat_times is None


def test_renaming_the_flow_renames_its_job(cron: CronService):
    sync(cron, [morning()])
    (before,) = workflow_jobs(cron)
    sync(cron, [morning(name="Inbox digest")])
    (after,) = workflow_jobs(cron)
    assert (after.id, after.name) == (before.id, "Inbox digest")


def test_pausing_the_flow_removes_its_job_and_turning_it_on_brings_the_same_one_back(cron: CronService):
    sync(cron, [morning()])
    (job,) = workflow_jobs(cron)
    sync(cron, [morning(state="paused")])
    assert scheduled(cron) == []
    (held,) = workflow_jobs(cron)
    assert held.id == job.id and held.lifecycle == "archived" and held.state.next_run_at_ms is None

    sync(cron, [morning(state="draft")])            # still not on: nothing changes
    assert scheduled(cron) == []

    sync(cron, [morning()])
    (back,) = scheduled(cron)
    assert back.id == job.id
    assert back.lifecycle == "scheduled" and back.enabled and back.state.next_run_at_ms is not None


def test_a_trigger_made_manual_loses_its_job(cron: CronService):
    sync(cron, [morning()])
    sync(cron, [flow("w1", when("n1", "start"), agent("n2", "read"))])
    assert scheduled(cron) == []


def test_a_deleted_flow_loses_its_job_entirely(cron: CronService):
    sync(cron, [morning(), flow("w2", when("n1", "start", CRON_10), name="Other")])
    sync(cron, [flow("w2", when("n1", "start", CRON_10), name="Other")])
    assert [job.source_id for job in workflow_jobs(cron)] == ["w2:n1"]


def test_a_deleted_trigger_loses_its_job_entirely(cron: CronService):
    sync(cron, [flow("w1", when("n1", "a", CRON_9), when("n2", "b", CRON_10))])
    sync(cron, [flow("w1", when("n1", "a", CRON_9))])
    assert [job.source_id for job in workflow_jobs(cron)] == ["w1:n1"]


def test_a_paused_flow_that_is_then_deleted_loses_its_archived_job(cron: CronService):
    sync(cron, [morning()])
    sync(cron, [morning(state="paused")])
    sync(cron, [])
    assert workflow_jobs(cron) == []


def test_jobs_of_other_sources_are_never_touched(cron: CronService):
    mine = cron.add_job(name="Daily note", schedule=CronSchedule(kind="cron", expr="0 8 * * *"),
                        message="Write the daily note.", source="agent")
    synced = cron.add_job(name="Relay task", schedule=CronSchedule(kind="every", every_ms=3_600_000),
                          message="Check the feed.", source="firestore:user-1:server-a",
                          source_id="task-1")
    plain = cron.add_job(name="w1:n1", schedule=CronSchedule(kind="cron", expr="0 9 * * *"),
                         message="A job someone named like a trigger.")
    paused = cron.add_job(name="Paused", schedule=CronSchedule(kind="cron", expr="0 7 * * *"),
                          message="Paused one.")
    cron.enable_job(paused.id, False)
    others = {job.id: snapshot(job) for job in every_job(cron)}

    sync(cron, [morning()])
    sync(cron, [morning(schedule=CRON_10)])
    sync(cron, [morning(state="paused")])
    sync(cron, [])

    left = {job.id: snapshot(job) for job in every_job(cron) if job.source != SOURCE}
    assert left == others
    assert {mine.id, synced.id, plain.id, paused.id} == set(left)


def test_a_job_named_like_a_workflow_job_id_is_not_removed_with_it(cron: CronService):
    sync(cron, [morning()])
    (job,) = workflow_jobs(cron)
    # remove_job and update_job also match by name; a stranger whose name is
    # this job's id must survive the flow's removal.
    stranger = cron.add_job(name=job.id, schedule=CronSchedule(kind="cron", expr="0 7 * * *"),
                            message="Unrelated.")
    before = snapshot(stranger)
    sync(cron, [morning(state="paused")])
    sync(cron, [])
    (survivor,) = [j for j in every_job(cron) if j.id == stranger.id]
    assert snapshot(survivor) == before
    assert scheduled(cron) == []


def test_a_job_paused_elsewhere_is_scheduled_again_while_the_flow_is_on(cron: CronService):
    sync(cron, [morning()])
    (job,) = workflow_jobs(cron)
    cron.enable_job(job.id, False)
    sync(cron, [morning()])
    (again,) = scheduled(cron)
    assert again.id == job.id and again.state.next_run_at_ms is not None


def test_duplicate_jobs_of_one_trigger_collapse_to_one(cron: CronService):
    sync(cron, [morning()])
    (job,) = workflow_jobs(cron)
    cron.add_job(name="Morning mail", schedule=CronSchedule(kind="cron", expr="0 9 * * *",
                                                            tz="Europe/Istanbul"),
                 message="", payload_kind="workflow", workflow_id="w1", node_id="n1",
                 source=SOURCE, source_id="w1:n1")
    assert len(workflow_jobs(cron)) == 2
    sync(cron, [morning()])
    (kept,) = workflow_jobs(cron)
    assert kept.id == job.id


async def test_a_one_time_trigger_fires_once_and_is_not_scheduled_again(tmp_path: Path):
    fired: list[tuple[str | None, str | None]] = []

    async def on_job(job: CronJob) -> str:
        fired.append((job.payload.workflow_id, job.payload.node_id))
        return "started"

    cron = CronService(tmp_path / "jobs.json", on_job=on_job)
    at_ms = future_ms()
    wf = morning(schedule={"kind": "at", "at": at_ms})
    sync(cron, [wf])
    (job,) = scheduled(cron)
    assert job.schedule == CronSchedule(kind="at", at_ms=at_ms)
    assert job.state.next_run_at_ms == at_ms

    # The scheduler's own path for a due job: a one-time job ends completed.
    assert await cron._execute_job(job)
    assert fired == [("w1", "n1")]
    (done,) = workflow_jobs(cron)
    assert done.lifecycle == "completed"

    before = cron.store_path.read_bytes()
    sync(cron, [wf])
    assert cron.store_path.read_bytes() == before
    assert scheduled(cron) == []


def test_a_one_time_trigger_in_the_past_adds_no_job(cron: CronService):
    sync(cron, [morning(schedule={"kind": "at", "at": int((time.time() - 3600) * 1000)})])
    assert workflow_jobs(cron) == []


def test_moving_a_one_time_trigger_into_the_past_takes_its_job_off_the_schedule(cron: CronService):
    sync(cron, [morning(schedule={"kind": "at", "at": future_ms()})])
    sync(cron, [morning(schedule={"kind": "at", "at": int((time.time() - 3600) * 1000)})])
    assert scheduled(cron) == []


async def test_a_job_that_is_running_is_paused_now_and_removed_by_a_later_sync(tmp_path: Path):
    entered = asyncio.Event()
    release = asyncio.Event()

    async def on_job(job: CronJob) -> str:
        entered.set()
        await release.wait()
        return "started"

    cron = CronService(tmp_path / "jobs.json", on_job=on_job)
    sync(cron, [morning()])
    (job,) = workflow_jobs(cron)
    running = asyncio.create_task(cron.run_job(job.id, force=True))
    await asyncio.wait_for(entered.wait(), 5)

    sync(cron, [])                       # the scheduler refuses to remove a running job
    (held,) = workflow_jobs(cron)
    assert held.id == job.id and held.lifecycle == "paused" and not held.enabled
    assert scheduled(cron) == []

    release.set()
    assert await asyncio.wait_for(running, 5)
    sync(cron, [])
    assert workflow_jobs(cron) == []


def test_the_payload_survives_a_store_reload(cron: CronService):
    sync(cron, [morning()])
    (job,) = workflow_jobs(cron)
    reread = CronService(cron.store_path)
    (again,) = [j for j in reread.list_jobs(lifecycles=ALL_LIFECYCLES) if j.id == job.id]
    assert again.payload.kind == "workflow"
    assert (again.payload.workflow_id, again.payload.node_id) == ("w1", "n1")
    assert (again.source, again.source_id) == ("workflow", "w1:n1")
    # and a reloaded store needs no change from the next sync
    before = reread.store_path.read_bytes()
    sync(reread, [morning()])
    assert reread.store_path.read_bytes() == before


def test_an_old_version_2_store_without_the_new_fields_still_loads(tmp_path: Path):
    path = tmp_path / "jobs.json"
    path.write_text(json.dumps({
        "version": 2,
        "jobs": [{
            "id": "abc123def456",
            "name": "Daily note",
            "enabled": True,
            "schedule": {"kind": "cron", "atMs": None, "everyMs": None, "expr": "0 8 * * *", "tz": None},
            "payload": {"kind": "agent_turn", "message": "Write the daily note.", "deliver": False,
                        "channel": None, "to": None, "toolName": None, "toolArgs": None},
            "state": {"nextRunAtMs": future_ms(1)},
            "createdAtMs": 1, "updatedAtMs": 1, "lifecycle": "scheduled",
            "source": "agent", "sourceId": "abc123def456",
        }],
    }))
    cron = CronService(path)
    (job,) = cron.list_jobs()
    assert job.payload.kind == "agent_turn"
    assert job.payload.workflow_id is None and job.payload.node_id is None

    sync(cron, [morning()])
    reread = CronService(path)
    by_id = {j.id: j for j in reread.list_jobs(lifecycles=ALL_LIFECYCLES)}
    assert by_id["abc123def456"].payload.message == "Write the daily note."
    assert by_id["abc123def456"].payload.workflow_id is None
    saved = json.loads(path.read_text())
    assert saved["version"] == 2
    (theirs,) = [j for j in saved["jobs"] if j["id"] == "abc123def456"]
    assert theirs["payload"]["workflowId"] is None and theirs["payload"]["nodeId"] is None


# ── flows this Flowly cannot read ───────────────────────────────────


def test_the_jobs_of_a_flow_held_in_a_newer_format_are_kept_as_they_are(cron: CronService):
    other = flow("w2", when("n1", "start", CRON_10), name="Other")
    sync(cron, [morning(), other])
    before = {job.source_id: snapshot(job) for job in workflow_jobs(cron)}
    # w1 is still in the store, but saved by a newer Flowly: it is not among
    # the flows read, only among the ids held.
    sync(cron, [other], held=["w1", "w2"])
    after = {job.source_id: snapshot(job) for job in workflow_jobs(cron)}
    assert after == before
    assert sorted(job.source_id for job in scheduled(cron)) == ["w1:n1", "w2:n1"]
    # Gone from the store too: now its job goes.
    sync(cron, [other], held=["w2"])
    assert [job.source_id for job in workflow_jobs(cron)] == ["w2:n1"]


def test_a_held_flow_keeps_even_an_archived_or_duplicate_job(cron: CronService):
    sync(cron, [morning()])
    sync(cron, [morning(state="paused")])
    (archived,) = workflow_jobs(cron)
    assert archived.lifecycle == "archived"
    sync(cron, [], held=["w1"])
    assert [(job.id, job.lifecycle) for job in workflow_jobs(cron)] == [(archived.id, "archived")]


# ── next fires ──────────────────────────────────────────────────────


def test_next_runs_names_the_next_fire_of_each_scheduled_trigger(cron: CronService):
    assert next_runs(cron) == {}
    sync(cron, [morning(), flow("w2", when("n1", "a", CRON_10), when("n2", "b", {"kind": "every", "everyMs": 3_600_000}))])
    found = next_runs(cron)
    by_source = {job.source_id: job.state.next_run_at_ms for job in workflow_jobs(cron)}
    assert found == by_source and set(found) == {"w1:n1", "w2:n1", "w2:n2"}
    assert all(isinstance(value, int) and value > time.time() * 1000 for value in found.values())
    # Other sources are not named; a paused flow's job has no next fire.
    cron.add_job(name="Daily note", schedule=CronSchedule(kind="cron", expr="0 8 * * *"),
                 message="Write the daily note.", source="agent")
    sync(cron, [morning(state="paused"), flow("w2", when("n1", "a", CRON_10), when("n2", "b", {"kind": "every", "everyMs": 3_600_000}))])
    assert set(next_runs(cron)) == {"w2:n1", "w2:n2"}
