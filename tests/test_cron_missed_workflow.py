"""A workflow's schedule that came due while nothing ran is fired late, or told as missed."""
import time

import pytest

from flowly.cron.service import CronService
from flowly.cron.types import CronSchedule

HOUR = 3_600_000


def due(service: CronService, kind: str, ago_ms: int):
    job = service.add_job(
        name=kind, schedule=CronSchedule(kind="every", every_ms=24 * HOUR), message="x", payload_kind=kind,
        **({"workflow_id": "wf1", "node_id": "n1"} if kind == "workflow" else {}),
    )
    job.state.next_run_at_ms = int(time.time() * 1000) - ago_ms
    return job


@pytest.fixture
def heard(tmp_path):
    service = CronService(tmp_path / "jobs.json")
    service._load_store()
    fired: list[str] = []
    missed: list[tuple[str, int]] = []

    async def on_job(job):
        fired.append(job.name)
        return "started"

    async def on_missed(job, due_ms):
        missed.append((job.name, due_ms))

    service.on_job, service.on_missed = on_job, on_missed
    return service, fired, missed


async def test_one_too_late_to_fire_is_told_and_a_routine_is_not(heard):
    service, fired, missed = heard
    flow, routine = due(service, "workflow", 3 * HOUR), due(service, "agent_turn", 3 * HOUR)
    was = flow.state.next_run_at_ms
    await service._run_due_jobs()
    assert fired == [] and missed == [("workflow", was)]
    assert min(flow.state.next_run_at_ms, routine.state.next_run_at_ms) > time.time() * 1000


async def test_a_listener_that_fails_keeps_no_other_job_from_running(heard):
    service, fired, _missed = heard

    async def broken(_job, _due):
        raise RuntimeError("no disk")

    service.on_missed = broken
    due(service, "workflow", 3 * HOUR)
    due(service, "agent_turn", 60_000)
    await service._run_due_jobs()
    assert fired == ["agent_turn"]


async def test_one_that_came_due_while_flowly_was_closed_is_not_forgotten_on_start(heard):
    service, fired, missed = heard
    due(service, "workflow", 10 * 60_000)
    routine = due(service, "agent_turn", 10 * 60_000)
    service._recompute_next_runs()
    assert routine.state.next_run_at_ms > time.time() * 1000  # a routine goes on as it did
    await service._run_due_jobs()
    assert fired == ["workflow"] and missed == []
