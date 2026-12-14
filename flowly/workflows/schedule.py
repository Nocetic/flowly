"""The scheduler jobs a set of flows needs, and keeping the scheduler in step.

A ``when`` step with a ``schedule`` in its config is a schedule trigger. For
every such step of a flow that is ``on``, the host's own scheduler
(``flowly.cron.service.CronService``) holds one job:

* ``payload.kind == "workflow"`` with ``workflow_id`` and ``node_id``;
* ``source == "workflow"`` and ``source_id == "<workflowId>:<nodeId>"``, the
  job's stable identity: the same trigger keeps the same job id for as long
  as the job exists.

The scheduler is only the alarm clock: its time zones, catch-up after
downtime and durable timing are reused, and the host's job handler starts
the flow's run when the job fires (``on_cron_job``; never an agent turn).

``sync`` is idempotent and cheap when nothing changed (it writes nothing), so
the service calls it after every create, edit, delete and state change. It
reads and writes only jobs whose ``source`` is ``"workflow"``. The jobs of a
flow the store holds but this Flowly cannot read (saved by a newer one) are
left exactly as they are: the service names every stored id in ``held``.

``next_runs`` reads when each trigger's job fires next, for the views.

The config shape of a schedule (the wire shape ``models._trigger_view`` reads)::

    {"kind": "cron", "expr": "0 9 * * *", "tz"?: "Europe/Istanbul"}
    {"kind": "every", "everyMs": 3600000}
    {"kind": "at", "at": "2026-12-24T09:00:00+03:00" | <epoch ms>, "tz"?: ...}

A time for ``at`` without an offset is read in ``tz``, else in the host's zone.
"""

from __future__ import annotations

import datetime as dt
import math
import time
from collections.abc import Iterable
from dataclasses import dataclass

from loguru import logger

from flowly.cron.service import SILENT_MARKER, CronService
from flowly.cron.timezone import schedule_timezone
from flowly.cron.types import CronJob, CronSchedule
from flowly.workflows.models import SCHEDULE_KINDS, GraphError, Node, Workflow

SOURCE = "workflow"
PAYLOAD_KIND = "workflow"

# Matches the scheduler's own floor (``CronService.add_job``): an interval
# under a minute is refused there, so it is refused here first, at save time.
MIN_EVERY_MS = 60_000
MAX_JOB_NAME = 256
UNTITLED = "Untitled flow"

# The prompt a job of this kind carries. The host never runs it as a turn; it
# is here for a Flowly that predates workflows reading the same job store (a
# rollback), which would otherwise run an agent turn with no task at all.
JOB_MESSAGE = (
    "This scheduled entry starts a saved workflow. If you are reading it as a task, "
    f"this version of Flowly cannot run workflows: reply with {SILENT_MARKER} and do nothing else."
)

_ALL_LIFECYCLES = frozenset({"scheduled", "paused", "completed", "archived"})


@dataclass(frozen=True)
class JobSpec:
    """One scheduler job a flow needs. ``source_id`` is ``"<workflowId>:<nodeId>"``."""

    source_id: str
    name: str
    schedule: CronSchedule
    workflow_id: str
    node_id: str


def source_id_of(workflow_id: str, node_id: str) -> str:
    return f"{workflow_id}:{node_id}"


# ── reading a trigger ───────────────────────────────────────────────


def _invalid(node: Node, why: str) -> GraphError:
    return GraphError("SCHEDULE_INVALID", f'The schedule of step "{node.ref}" {why}')


def _zone(node: Node, raw: dict) -> str | None:
    tz = raw.get("tz")
    if tz is None or tz == "":
        return None
    if not isinstance(tz, str):
        raise _invalid(node, "names its time zone in a form that is not text.")
    try:
        schedule_timezone(tz)
    except ValueError as exc:
        raise _invalid(node, f'names a time zone that does not exist ("{tz}").') from exc
    return tz


def _whole_ms(value: object) -> int | None:
    """``value`` as whole milliseconds, ``None`` when it is not a positive whole number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and (not math.isfinite(value) or not value.is_integer()):
        return None
    number = int(value)
    return number if number > 0 else None


def _at_ms(node: Node, value: object, tz: str | None) -> int:
    if isinstance(value, str) and value.strip():
        text = value.strip()
        try:
            moment = dt.datetime.fromisoformat(text)
        except ValueError as exc:
            raise _invalid(
                node, 'needs a date and time like "2026-12-24T09:00", not "' + text + '".'
            ) from exc
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=schedule_timezone(tz))
        return int(moment.timestamp() * 1000)
    ms = _whole_ms(value)
    if ms is None:
        raise _invalid(node, "needs the date and time to start the flow.")
    return ms


def schedule_of(node: Node) -> CronSchedule | None:
    """The scheduler's form of a ``when`` step's schedule.

    ``None`` for a manual trigger (no ``schedule`` in the config) and for a
    step that is not a trigger. A schedule that cannot be used raises
    ``GraphError("SCHEDULE_INVALID")`` with a sentence a person can act on.
    Whether a one-time ``at`` is still ahead is not checked here: that
    depends on the clock, and ``sync`` handles it.
    """
    if node.kind != "when":
        return None
    raw = node.config.get("schedule")
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise _invalid(node, "must say when the flow starts: by a cron line, an interval or a time.")
    kind = raw.get("kind")
    if kind not in SCHEDULE_KINDS:
        raise _invalid(node, "must be a cron line, an interval or a one-time start.")
    tz = _zone(node, raw)

    if kind == "cron":
        expr = raw.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            raise _invalid(node, 'needs a cron line, like "0 9 * * *" for every day at nine.')
        expr = expr.strip()
        from croniter import croniter

        try:
            croniter(expr)
        except Exception as exc:  # croniter raises several unrelated types
            raise _invalid(node, f'has a cron line that cannot be read ("{expr}").') from exc
        return CronSchedule(kind="cron", expr=expr, tz=tz)

    if kind == "every":
        every_ms = _whole_ms(raw.get("everyMs"))
        if every_ms is None:
            raise _invalid(node, "needs the interval between runs in whole milliseconds.")
        if every_ms < MIN_EVERY_MS:
            raise _invalid(node, "may repeat at most once a minute.")
        return CronSchedule(kind="every", every_ms=every_ms, tz=tz)

    return CronSchedule(kind="at", at_ms=_at_ms(node, raw.get("at"), tz), tz=tz)


# ── the jobs a set of flows needs ───────────────────────────────────


def _job_name(wf: Workflow, node: Node, *, several: bool) -> str:
    base = wf.name.strip() or UNTITLED
    name = f"{base} · {node.name.strip() or node.ref}" if several else base
    return name[:MAX_JOB_NAME]


def desired_jobs(workflows: Iterable[Workflow]) -> list[JobSpec]:
    """One job for each schedule trigger of each flow that is ``on``.

    A trigger whose schedule cannot be used is left out (and logged): the
    save checks refuse to turn such a flow on, and one broken trigger must
    not keep every other flow's schedule from being kept.
    """
    specs: list[JobSpec] = []
    for wf in workflows:
        if wf.state != "on":
            continue
        found: list[tuple[Node, CronSchedule]] = []
        for node in wf.graph.nodes:
            try:
                schedule = schedule_of(node)
            except GraphError as exc:
                logger.warning(
                    f"Workflow {wf.id}: trigger {node.id} is not scheduled: {exc.message}"
                )
                continue
            if schedule is not None:
                found.append((node, schedule))
        several = len(found) > 1
        for node, schedule in found:
            specs.append(JobSpec(
                source_id=source_id_of(wf.id, node.id),
                name=_job_name(wf, node, several=several),
                schedule=schedule,
                workflow_id=wf.id,
                node_id=node.id,
            ))
    return specs


# ── keeping the scheduler in step ───────────────────────────────────


def _owner_of(job: CronJob) -> tuple[str, str] | None:
    """The ``(workflow_id, node_id)`` a workflow job fires."""
    if job.payload.workflow_id and job.payload.node_id:
        return job.payload.workflow_id, job.payload.node_id
    if job.source_id and ":" in job.source_id:
        workflow_id, node_id = job.source_id.rsplit(":", 1)
        if workflow_id and node_id:
            return workflow_id, node_id
    return None


def _name_clash(job: CronJob, every: list[CronJob]) -> bool:
    """Another job is named exactly this job's id.

    ``CronService.update_job`` and ``remove_job`` match a name as well as an
    id, so calling them with this id would reach that other job too.
    """
    return any(other is not job and other.name == job.id for other in every)


def _in_past(schedule: CronSchedule, now_ms: int) -> bool:
    return schedule.kind == "at" and (schedule.at_ms or 0) <= now_ms


def _keep(jobs: list[CronJob]) -> CronJob:
    """The one job of a trigger to keep when there are several.

    Ties on the creation time (two jobs made within one millisecond) go to
    the job the store lists first, never to the random id.
    """
    order = {id(job): index for index, job in enumerate(jobs)}
    return min(
        jobs,
        key=lambda j: (
            0 if j.lifecycle == "scheduled" and j.enabled else 1,
            j.lifecycle == "archived",
            j.created_at_ms,
            order[id(j)],
        ),
    )


def _take_off(cron: CronService, job: CronJob, every: list[CronJob], *, purge: bool) -> None:
    """Archive (or purge) a job; a job that cannot be removed now is paused.

    The scheduler refuses to remove a job while it runs; a paused job never
    fires again, and the next ``sync`` removes it.
    """
    if purge or job.lifecycle != "archived":
        if not _name_clash(job, every) and cron.remove_job(job.id, purge=purge):
            return
    if job.lifecycle == "scheduled":
        cron.enable_job(job.id, False)
        logger.info(f"Workflow job {job.id} ({job.source_id}) paused; it is removed at a later sync")


def _bring_in_step(cron: CronService, job: CronJob, spec: JobSpec, every: list[CronJob], now_ms: int) -> None:
    live = job.lifecycle == "scheduled" and job.enabled
    same = job.schedule == spec.schedule
    if live and same:
        if job.name != spec.name and not _name_clash(job, every):
            cron.update_job(job.id, {"name": spec.name})
        return
    if same and job.lifecycle == "completed" and spec.schedule.kind == "at":
        return  # a one-time start that already fired
    if _in_past(spec.schedule, now_ms):
        # A one-time start moved into the past: nothing is left to fire.
        if job.lifecycle not in ("archived", "completed"):
            _take_off(cron, job, every, purge=False)
        return
    if _name_clash(job, every):
        logger.warning(
            f"Workflow job {job.id} ({job.source_id}) not updated: another job is named {job.id!r}"
        )
        return
    cron.update_job(job.id, {"schedule": spec.schedule, "reschedule": True, "name": spec.name})


def _flow_of(source_id: str) -> str:
    """The flow id in a job's ``source_id`` (``"<workflowId>:<nodeId>"``)."""
    return source_id.rsplit(":", 1)[0] if ":" in source_id else source_id


def sync(cron: CronService, workflows: Iterable[Workflow], *, held: Iterable[str] = ()) -> None:
    """Make the scheduler hold exactly the jobs ``workflows`` need.

    ``workflows`` is every saved flow this Flowly can read; ``held`` the id
    of every flow the store holds, read or not. The jobs of a flow that is
    held but not among ``workflows`` (saved by a newer Flowly) are not
    touched at all: after a downgrade its schedule is still there when
    Flowly is updated again. For each schedule trigger of a flow
    that is ``on`` a job is added, or the trigger's existing job (found by
    ``source_id``) is updated in place so it keeps its id. A job whose flow
    is not ``on``, or whose step is no longer a schedule trigger, is archived
    (it comes back with the same id when the flow is turned on again); a job
    whose flow or step was deleted is purged. Jobs of any other ``source``
    are never read for change, updated or removed.

    A trigger the scheduler refuses (a cron line with no future time) is
    logged and skipped; the others are still kept in step. A job store that
    cannot be read raises ``CronStoreLoadError``.
    """
    flows = list(workflows)
    by_id = {wf.id: wf for wf in flows}
    unread = {wf_id for wf_id in held if wf_id not in by_id}
    specs = {spec.source_id: spec for spec in desired_jobs(flows)}
    now_ms = int(time.time() * 1000)

    every = cron.list_jobs(lifecycles=set(_ALL_LIFECYCLES))
    mine: dict[str, list[CronJob]] = {}
    for job in every:
        if job.source == SOURCE and job.source_id:
            mine.setdefault(job.source_id, []).append(job)

    for source_id, jobs in mine.items():
        if _flow_of(source_id) in unread:
            continue
        keep = _keep(jobs)
        for extra in jobs:
            if extra is not keep:
                _take_off(cron, extra, every, purge=True)

        spec = specs.get(source_id)
        if spec is not None:
            try:
                _bring_in_step(cron, keep, spec, every, now_ms)
            except ValueError as exc:
                logger.warning(f"Workflow job {keep.id} ({source_id}) not updated: {exc}")
            continue

        owner = _owner_of(keep)
        wf = by_id.get(owner[0]) if owner is not None else None
        step = wf.graph.node(owner[1]) if wf is not None and owner is not None else None
        if wf is None or step is None or step.kind != "when":
            _take_off(cron, keep, every, purge=True)
        elif keep.lifecycle != "archived":
            _take_off(cron, keep, every, purge=False)

    for source_id, spec in specs.items():
        if source_id in mine or _in_past(spec.schedule, now_ms):
            continue
        try:
            cron.add_job(
                name=spec.name,
                schedule=spec.schedule,
                message=JOB_MESSAGE,
                payload_kind=PAYLOAD_KIND,
                workflow_id=spec.workflow_id,
                node_id=spec.node_id,
                source=SOURCE,
                source_id=spec.source_id,
                # The flow tells the owner itself when a run fails; the
                # scheduler's "job is broken" message would be a second one.
                failure_alert_after=0,
            )
        except ValueError as exc:
            logger.warning(f"Workflow trigger {source_id} not scheduled: {exc}")


def next_runs(cron: CronService) -> dict[str, int]:
    """When each workflow job fires next: ``source_id`` → epoch milliseconds.

    Only jobs that will fire (scheduled and enabled, with a next time) are
    named; of two jobs of one trigger, the earlier time. A job store that
    cannot be read raises ``CronStoreLoadError``.
    """
    found: dict[str, int] = {}
    for job in cron.list_jobs(lifecycles={"scheduled"}):
        at = job.state.next_run_at_ms
        if job.source != SOURCE or not job.source_id or not job.enabled:
            continue
        if not isinstance(at, int) or isinstance(at, bool):
            continue
        held = found.get(job.source_id)
        found[job.source_id] = at if held is None else min(held, at)
    return found
