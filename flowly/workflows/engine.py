"""Runs of a workflow: start, walk, wait, answer, retry, stop and resume.

The engine owns every run's state. The store is the truth: every change is
read from it, made, saved in one transaction (``store.create_run`` or
``store.save_progress``), read back, and only then announced with
``on_event({"type": "run" | "step", "workflowId", "runId", "run": run_view})``.
The view in an event is built from what was read back after the save, so a
client never sees a state that was not saved; a crash between the save and
the event loses the event, never the state.

Concurrency
-----------
Each run has one ``asyncio.Lock``. Every change of a run's state (a step
starts or ends, a tie is saved, an answer lands, a retry, a stop) happens
under it, and nothing slow does: runners are called outside the lock, from
one ``asyncio.Task`` per running step, tracked per run. ``stop_run`` saves
the run ``stopped`` under the lock, releases it, and only then calls every
running step's ``runner.stop`` at once (abort the turn, cancel the code
session; each given ``STOP_TIMEOUT_SECONDS``), cancels the step tasks and
awaits them; an answer or a view of the run never waits on an agent that is
slow to stop. That work runs in a task of its own, so a caller that is
cancelled does not cut it short; a ``retry`` of the run is refused while it
goes, and ``shutdown`` waits for it. ``shutdown`` only cancels and awaits
the step tasks: the work keeps its tie, the steps stay ``running`` in the
store, and ``resume`` on the next start follows them again. Starting a run (the
one-live-run-a-flow and runs-at-once checks, then saving the run) is
serialised by one engine-wide start lock, always taken before a run lock.

Driving a run
-------------
After each change the walker (``walk.plan``) says which steps to skip and
which to start. Skips are written, started steps are saved ``running`` with
the inputs they get, and only after that save is a task made for each, so a
runner is never called for a step the store does not show as running. A
step's inputs are the outputs of every finished step upstream of it (by
ref), not only the steps wired straight into it. When the walker gives the
run a status it is saved with the same change: ``done``, ``waiting`` (a step
waits on the owner) or ``failed`` with a sentence naming the step.

A step's outcome:

- a ``StepOutput``: the step is ``done`` with the output capped
  (``prompts.cap_output``: long text kept in a file the output names);
- ``StepWaiting``: the wait is saved, the step is ``waiting``, the owner is
  notified (``notify("waiting", run, wait)``);
- ``StepSkipped``: the step is ``skipped`` with the runner's reason, and the
  run goes on as for any skipped step;
- ``StepFailed``: when the failure may pass (``retryable``) and the step asks
  for retries (``config["retry"]``, at most 3), the attempt is saved
  ``failed`` and the next attempt is saved ``running`` with no start time
  while the task sleeps the backoff (30 s, 60 s, 300 s; cancellable). Else
  the step is ``failed``.
- A step of a kind with no runner fails with ``UNKNOWN_KIND``; any other
  exception of a runner fails the step with a plain sentence.

A run that a schedule or an event started notifies the owner once when it
fails (``notify("failed", run, None)``). Errors of ``on_event`` and ``notify`` are
logged and never break a run.

A start by an event gives what arrived: ``start_run`` takes it as ``values``
and it is the output of the fired step, which every later step reads as any
other step's. It is kept like one too (a long text in a file). The other
starts give nothing. ``start_run`` and ``skip_event`` take the ``event`` (its
``seq`` in the store) the run answers; the store saves the run and moves the
event in one transaction, so an event starts one run or none, and none is lost
between the two.

Waits
-----
``ask`` waits (from the ask runner) and ``interrupted`` waits (after a
restart, choices ``again`` / ``skip`` / ``stop``) are answered with
``answer``. An ``ask`` ends its step with the choice, unless its runner goes on
from the answer (``runners.base.to_continue``): then the same attempt runs again
with the answered wait in its context. The store settles two answers at once (``answer_wait``); the
loser gets ``ALREADY_ANSWERED`` and the run moves once.

``approval`` waits are the service's: an exec approval raised inside a
step's turn. The service shows one with ``add_wait`` (the step keeps
running: its turn waits on the approval by itself), resolves it on the
agent, and then calls ``close_wait`` to mark it answered. ``answer`` refuses
them. When a step ends, any approval still open on it is closed.

Restart
-------
``resume`` takes every run the store holds as running or waiting:

- a ``waiting`` step stays waiting; if its wait was answered just before a
  crash, the answer is applied now;
- a ``running`` step that never reached its runner (a retry in its backoff)
  simply runs;
- any other ``running`` step is followed with ``runner.reattach`` in its own
  task (a code session can take long): an output finishes it, ``None`` (or an
  error of the reattach) makes it ``interrupted`` and asks the owner, and a
  ``StepFailed`` fails it with the runner's reason, a ``StepSkipped`` skips it;
- pending steps start as usual.
"""

from __future__ import annotations

import asyncio
import copy
import inspect
import json
import os
import time
import uuid
from collections import OrderedDict
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterable,
    Mapping,
    Sequence,
)
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, TypeVar

from loguru import logger

from flowly.workflows.activity import ActivityBoard
from flowly.workflows.models import (
    EVENT_KINDS,
    ID_PATTERN,
    MAX_RUNS_AT_ONCE,
    MAX_STEPS_AT_ONCE,
    OUTPUT_PREVIEW_CHARS,
    RUN_MODES,
    STEP_ERROR_CODES,
    WAIT_CLOSE_SECONDS,
    WAIT_REMIND_SECONDS,
    Graph,
    GraphError,
    Node,
    Run,
    Step,
    StepOutput,
    Wait,
    Workflow,
    graph_json,
    parse_graph,
    run_view,
    session_key,
)
from flowly.workflows.prompts import cap_output
from flowly.workflows.runners.base import (
    StepContext,
    StepFailed,
    StepRunner,
    StepSkipped,
    StepWaiting,
    TieRefused,
    continues,
)
from flowly.workflows.store import (
    MAX_RECORD_BYTES,
    RevisionConflict,
    StoreError,
    UnreadableRecord,
    WorkflowStore,
)
from flowly.workflows.walk import downstream, plan

__all__ = [
    "DEFAULT_BACKOFF",
    "INTERRUPTED_CHOICES",
    "MAX_AUTO_RETRIES",
    "SKIPPED_STILL_GOING",
    "SKIPPED_TOO_MANY",
    "LEFT_OUT",
    "UNKNOWN_KIND",
    "EngineError",
    "TieRefused",
    "WorkflowEngine",
    "upstream_outputs",
]

DEFAULT_BACKOFF: tuple[float, ...] = (30.0, 60.0, 300.0)
MAX_AUTO_RETRIES = 3
STOP_TIMEOUT_SECONDS = 15.0
MAX_INDEXED_WAITS = 4096
#: Waits between tries to save a step's start or result while the store
#: cannot write (a full disk, a locked database); the last one repeats.
_STORE_RETRY_SECONDS = (1.0, 2.0, 5.0, 15.0, 30.0, 60.0)

UNKNOWN_KIND = "This step is of a kind this version of Flowly cannot run."
SKIPPED_STILL_GOING = "the earlier run was still going"
SKIPPED_TOO_MANY = "too many other runs were going at once"
LEFT_OUT = "this run started at another step"
# How many of a flow's last runs are looked through for the results a run from a step reuses.
REUSE_RUNS = 20
INTERRUPTED_REASON = (
    "Flowly restarted while this step was running; part of it may already have happened."
)
# The steps ``retry`` also covers when a restart cuts them. Never a send: it may have gone out.
_RUNS_AGAIN = frozenset({"agent", "check"})
WAIT_EXPIRED = "Nobody answered in time, so the run ended here."
SKIPPED_MISSED = "Flowly was not running, or the computer was asleep, at the time this was due."
_MISSED_AGAIN_SECONDS = 12 * 3600.0
INTERRUPTED_CHOICES: tuple[dict[str, str], ...] = (
    {"id": "again", "label": "Run it again"},
    {"id": "skip", "label": "Skip it"},
    {"id": "stop", "label": "Stop the run"},
)

_T = TypeVar("_T")
_OPEN = ("running", "waiting")
# The starts nobody is there for: the owner is told when such a run fails.
_UNATTENDED = ("schedule", *EVENT_KINDS)
_ANSWERABLE = ("ask", "interrupted")
# In a step's tie: the answered question its runner goes on from (``runners.base.to_continue``).
_ANSWERED = "answeredWait"


class EngineError(RuntimeError):
    """A refused engine call.

    ``code`` is one of ``NOT_FOUND``, ``BUSY``, ``ALREADY_ANSWERED``,
    ``NOT_RUNNABLE``, ``STORE_FAILED``, ``TOO_MANY_RUNS``; ``message`` is a sentence a person
    can act on.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ── reading a run ───────────────────────────────────────────────────


def _newest(steps: Iterable[Step]) -> dict[str, Step]:
    """Each node's latest attempt."""
    newest: dict[str, Step] = {}
    for step in steps:
        held = newest.get(step.node_id)
        if held is None or step.attempt > held.attempt:
            newest[step.node_id] = step
    return newest


def _label(node: Node) -> str:
    return node.name.strip() or node.ref


def _before(graph: Graph, targets: Iterable[str]) -> set[str]:
    """Every step upstream of any of ``targets``, along any port, the targets left out."""
    sources: dict[str, list[str]] = {}
    for edge in graph.edges:
        sources.setdefault(edge.target, []).append(edge.source)
    chosen = set(targets)
    seen: set[str] = set()
    frontier = list(chosen)
    while frontier:
        for source in sources.get(frontier.pop(), ()):
            if source not in seen:
                seen.add(source)
                frontier.append(source)
    return seen - chosen


def upstream_outputs(
    graph: Graph, steps: Mapping[str, Step], node_id: str
) -> tuple[dict[str, StepOutput], dict[str, str]]:
    """The outputs a step gets, and the names to show them under.

    ``steps`` maps a node id to its latest attempt. Every step upstream of
    ``node_id`` along any path that is ``done`` gives its output, by ref, in
    the graph's node order; a ``when`` step gives one only when it starts from
    an event (and fired: the others are skipped). ``labels`` maps each of
    those refs to the step's name, or the ref when it has none. An unknown
    ``node_id`` raises ``GraphError("NODE_UNKNOWN")``.
    """
    if graph.node(node_id) is None:
        raise GraphError("NODE_UNKNOWN", f'There is no step "{node_id}" in this flow.')
    sources: dict[str, list[str]] = {}
    for edge in graph.edges:
        sources.setdefault(edge.target, []).append(edge.source)
    seen: set[str] = set()
    frontier = [node_id]
    while frontier:
        current = frontier.pop()
        for source in sources.get(current, ()):
            if source != node_id and source not in seen:
                seen.add(source)
                frontier.append(source)
    inputs: dict[str, StepOutput] = {}
    labels: dict[str, str] = {}
    for node in graph.nodes:
        if node.id not in seen or (node.kind == "when" and node.config.get("event") is None):
            continue
        step = steps.get(node.id)
        if step is None or step.status != "done" or step.output is None:
            continue
        inputs[node.ref] = step.output
        labels[node.ref] = _label(node)
    return inputs, labels


def _input_record(graph: Graph, steps: Mapping[str, Step], node_id: str) -> dict[str, Any]:
    """What a step was given, as saved on the step: which attempt of which step, and a preview.

    The full outputs stay on the steps that made them (``runs.step``), so a
    step's own record stays small however many steps feed it.
    """
    inputs, _labels = upstream_outputs(graph, steps, node_id)
    record: dict[str, Any] = {}
    for ref, output in inputs.items():
        node = graph.by_ref(ref)
        if node is None:
            continue
        record[ref] = {
            "nodeId": node.id,
            "attempt": steps[node.id].attempt,
            "port": output.port,
            "preview": output.text[:OUTPUT_PREVIEW_CHARS],
        }
    return record


def _retries_allowed(node: Node) -> int:
    value = node.config.get("retry", 0)
    if not isinstance(value, int) or isinstance(value, bool):
        return 0
    return max(0, min(MAX_AUTO_RETRIES, value))


def _in(delay: float) -> str:
    if delay >= 60 and delay % 60 == 0:
        return f"{int(delay // 60)} min"
    return f"{delay:g} s"


def _sentence(text: str) -> str:
    text = " ".join(text.split()).rstrip(".")
    return f"{text}."


def _unexpected(error: BaseException) -> str:
    said = str(error).strip() or type(error).__name__
    return _sentence(f"The step stopped on an unexpected error: {said}")


def _failure_sentence(graph: Graph, steps: Mapping[str, Step]) -> str:
    for node in graph.nodes:
        step = steps.get(node.id)
        if step is not None and step.status == "failed":
            if step.error:
                return f'The step "{_label(node)}" failed: {step.error}'
            return f'The step "{_label(node)}" failed.'
    if any(step.status == "stopped" for step in steps.values()):
        return "A step was stopped, so the run could not go on."
    return "The run could not go on: no step was left that could start."


def _is_plain_json(value: Any, *, limit: int) -> bool:
    try:
        text = json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
    except (TypeError, ValueError):
        return False
    return len(text.encode("utf-8")) <= limit


@dataclass
class _Outcome:
    kind: str  # done | wait | skipped | failed | interrupted
    output: StepOutput | None = None
    wait: Wait | None = None
    reason: str = ""
    retryable: bool = False
    code: str = ""  # a failure's STEP_ERROR_CODES entry, or ""


@dataclass(eq=False)
class _Live:
    """What the engine holds in memory for a run while anything touches it."""

    run_id: str
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tasks: dict[str, asyncio.Task[None]] = field(default_factory=dict)
    users: int = 0
    stopping: bool = False
    notices: list[tuple[str, Run, Wait | None]] = field(default_factory=list)
    # A stop saved under the lock whose work on the agents runs after it is released.
    halts: list[_Halt] = field(default_factory=list)
    halting: int = 0  # stops whose work on the agents is still going


@dataclass(eq=False)
class _Halt:
    """What a stop leaves to do once the run's lock is released."""

    run_id: str
    steps: list[tuple[StepRunner, Step]]  # running steps to stop on their agents
    tasks: list[asyncio.Task[None]]  # the run's step tasks to cancel and await


Snapshot = tuple[Run, list[Step], list[Wait]]


def _new_id() -> str:
    return uuid.uuid4().hex


class WorkflowEngine:
    """Drives the runs of the flows in one store."""

    def __init__(
        self,
        store: WorkflowStore,
        runners: Mapping[str, StepRunner],
        *,
        on_event: Callable[[dict[str, Any]], Awaitable[None]],
        notify: Callable[[str, Run, Wait | None], Awaitable[None]] | None = None,
        now: Callable[[], float] = time.time,
        new_id: Callable[[], str] = _new_id,
        backoff: Sequence[float] = DEFAULT_BACKOFF,
        spill_dir: Path | None = None,
        activity: ActivityBoard | None = None,
    ) -> None:
        """``runners`` by step kind. ``backoff``: seconds before each automatic retry
        (the last repeats). ``spill_dir``: where long outputs are kept; by default
        ``outputs/`` beside the store's file. ``activity``: where the running steps say
        what they do now; the engine opens and ends each step's line there."""
        delays = tuple(float(value) for value in backoff)
        if not delays or any(value < 0 for value in delays):
            raise ValueError("The retry backoff needs at least one delay of 0 seconds or more.")
        self._store = store
        self._runners = dict(runners)
        self._on_event = on_event
        self._notify = notify
        self._now = now
        self._new_id = new_id
        self._backoff = delays
        self._spill_dir = Path(spill_dir) if spill_dir is not None else store.path.parent / "outputs"
        self._activity = activity if activity is not None else ActivityBoard()
        self._live: dict[str, _Live] = {}
        self._start_lock = asyncio.Lock()
        self._wait_runs: OrderedDict[str, str] = OrderedDict()
        self._halting: set[asyncio.Task[None]] = set()
        self._closed = False

    # ── public: starting ────────────────────────────────────────────

    async def start_run(
        self,
        workflow_id: str,
        *,
        mode: str = "live",
        trigger: dict[str, Any],
        fired: str = "",
        values: StepOutput | None = None,
        event: int | None = None,
    ) -> Run:
        """Start a run of the flow from its trigger ``fired`` (its first ``when`` if empty).

        The run copies the flow's graph; later edits do not touch it.
        ``values`` is what arrived, for a start by an event. ``event`` is the
        stored event the run answers: ``EventGone`` when it does not wait any
        more, and then there is no run. ``STORE_FAILED``: what arrived could not
        be kept on disk.
        ``NOT_FOUND``: no such flow. ``NOT_RUNNABLE``: an unknown mode, a flow
        of a newer format, or no such trigger. ``BUSY``: the flow has a live
        run. ``TOO_MANY_RUNS``: ``MAX_RUNS_AT_ONCE`` runs are running.
        """
        self._check_open()
        if mode not in RUN_MODES:
            raise EngineError("NOT_RUNNABLE", f'A run is "live" or "trial", not "{mode}".')
        if not isinstance(trigger, dict):
            raise EngineError("NOT_RUNNABLE", "A run needs to say what started it.")
        wf = self._workflow(workflow_id)
        fired_id = self._trigger_of(wf, fired)
        async with self._start_lock:
            self._check_open()
            runs = self._open_runs()
            if any(run.workflow_id == wf.id for run in runs):
                raise EngineError(
                    "BUSY",
                    "This flow is already running. Wait for it to finish, or stop it first.",
                )
            if sum(1 for run in runs if run.status == "running") >= MAX_RUNS_AT_ONCE:
                raise EngineError(
                    "TOO_MANY_RUNS",
                    f"{MAX_RUNS_AT_ONCE} flows are running already. Try again when one has finished.",
                )
            return await self._create(wf, mode=mode, trigger=trigger, fired=fired_id, values=values, event=event)

    async def start_at(
        self,
        workflow_id: str,
        node_id: str,
        *,
        only: bool,
        mode: str = "live",
        trigger: dict[str, Any],
    ) -> Run:
        """Start a run of the flow as it is now at the step ``node_id``: that step alone
        (``only``), or it and every step after it.

        The steps before it do not run again. Their results come from the newest
        of the flow's last ``REUSE_RUNS`` runs that ended and in which each of them
        finished or was skipped, started from one of the starts that lead here;
        that run's id is kept in the trigger as ``reused``. A live run uses no
        trial's results. A step that only a
        start by hand or by a schedule leads to needs no earlier run. Every other
        step is skipped (``LEFT_OUT``). The trigger also keeps ``from`` and ``only``.
        ``NOT_FOUND``: no such flow or step. ``NOT_RUNNABLE``: an unknown mode, a
        start, or a step nothing leads to. ``NO_EARLIER_RESULT``: a step before it
        has no result in any of those runs. ``BUSY``, ``TOO_MANY_RUNS``: as
        ``start_run``.
        """
        self._check_open()
        if mode not in RUN_MODES:
            raise EngineError("NOT_RUNNABLE", f'A run is "live" or "trial", not "{mode}".')
        if not isinstance(trigger, dict):
            raise EngineError("NOT_RUNNABLE", "A run needs to say what started it.")
        wf = self._workflow(workflow_id)
        node = wf.graph.node(node_id) if isinstance(node_id, str) else None
        if node is None:
            raise EngineError("NOT_FOUND", "This flow has no such step; it may have been removed.")
        if node.kind == "when":
            raise EngineError("NOT_RUNNABLE", "This is a start: run the flow from it instead.")
        targets = (node_id,) if only else (node_id, *downstream(wf.graph, node_id))
        before = _before(wf.graph, targets)
        starts = [item.id for item in wf.graph.nodes if item.id in before and item.kind == "when"]
        if not starts:
            raise EngineError(
                "NOT_RUNNABLE", f'Nothing leads to step "{_label(node)}", so it cannot run.'
            )
        async with self._start_lock:
            self._check_open()
            runs = self._open_runs()
            if any(run.workflow_id == wf.id for run in runs):
                raise EngineError(
                    "BUSY",
                    "This flow is already running. Wait for it to finish, or stop it first.",
                )
            if sum(1 for run in runs if run.status == "running") >= MAX_RUNS_AT_ONCE:
                raise EngineError(
                    "TOO_MANY_RUNS",
                    f"{MAX_RUNS_AT_ONCE} flows are running already. Try again when one has finished.",
                )
            fired, kept, reused = self._reusable(wf, node_id, before, starts, mode)
            said = {**copy.deepcopy(trigger), "from": node_id, "only": bool(only)}
            if reused:
                said["reused"] = reused
            return await self._create(wf, mode=mode, trigger=said, fired=fired, reuse=kept, ahead=frozenset(targets))

    def _reusable(
        self, wf: Workflow, node_id: str, before: set[str], starts: list[str], mode: str
    ) -> tuple[str, dict[str, Step], str]:
        """The start a run from ``node_id`` fires, the earlier steps' results it keeps, and the run they come from.

        A run is used only when the step would be reached with its results: at
        least one way into the step is taken (a start that fired, or a step that
        finished and left on that way). A live run never uses a trial's: what a
        step said it would have done must not be sent as what it did.
        """
        missing: Node | None = None
        unreached = False
        for held in self._store.list_runs(wf.id, limit=REUSE_RUNS):
            if held.status in _OPEN or held.fired not in starts:
                continue
            if held.mode == "trial" and mode != "trial":
                continue
            snapshot = self._store.get_run(held.id)
            if snapshot is None:
                continue
            run, steps, _waits = snapshot
            newest = _newest(steps)
            kept: dict[str, Step] = {}
            for node in wf.graph.nodes:
                if node.id not in before or (node.kind == "when" and node.id != run.fired):
                    continue
                step = newest.get(node.id)
                if run.graph.node(node.id) is None or step is None or step.status not in ("done", "skipped"):
                    missing = missing or node
                    break
                kept[node.id] = step
            else:
                if self._reaches(wf.graph, node_id, run.fired, kept):
                    return run.fired, kept, run.id
                unreached = True
        if all(wf.graph.node(item).kind == "when" for item in before):
            by_hand = [item for item in starts if wf.graph.node(item).config.get("event") is None]
            if by_hand:
                return by_hand[0], {}, ""
        if unreached and missing is None:
            raise EngineError(
                "NO_EARLIER_RESULT",
                "The flow's last runs did not reach this step: they took another way. Run the flow "
                "so that it gets here, then try again.",
            )
        if missing is None:
            missing = next(
                (item for item in wf.graph.nodes if item.id in before and item.kind != "when"), None
            )
        named = f'Step "{_label(missing)}"' if missing is not None else "A step before it"
        raise EngineError(
            "NO_EARLIER_RESULT",
            f"{named} has no result to start from yet. Run the whole flow once first.",
        )

    @staticmethod
    def _reaches(graph: Graph, node_id: str, fired: str, kept: Mapping[str, Step]) -> bool:
        for edge in graph.edges:
            if edge.target != node_id:
                continue
            if edge.source == fired:
                return True
            source = kept.get(edge.source)
            if source is not None and source.status == "done":
                port = source.output.port if source.output is not None else "out"
                if port == edge.port:
                    return True
        return False

    async def fire(self, workflow_id: str, node_id: str) -> Run | None:
        """A schedule trigger of the flow went off.

        ``None`` when the flow is not ``on`` (or is gone, or ``node_id`` is
        not one of its triggers). When the flow has a live run, or too many
        runs are running, a ``skipped`` run is saved instead, so the runs
        list shows the trigger was not lost silently; the same skip again
        right after saves nothing and is ``None`` too.
        """
        self._check_open()
        try:
            wf = self._store.get_workflow(workflow_id)
        except GraphError as exc:
            logger.warning("[Workflows] Trigger of flow {} ignored: {}", workflow_id, exc.message)
            return None
        if wf is None or wf.state != "on":
            return None
        node = wf.graph.node(node_id)
        if node is None or node.kind != "when":
            logger.warning(
                "[Workflows] Flow {} has no trigger {}; the schedule is stale", workflow_id, node_id
            )
            return None
        trigger = {"kind": "schedule", "nodeId": node_id}
        async with self._start_lock:
            self._check_open()
            runs = self._open_runs()
            if any(run.workflow_id == wf.id for run in runs):
                return await self._skip_once(wf, trigger, node_id, SKIPPED_STILL_GOING)
            if sum(1 for run in runs if run.status == "running") >= MAX_RUNS_AT_ONCE:
                return await self._skip_once(wf, trigger, node_id, SKIPPED_TOO_MANY)
            return await self._create(wf, mode="live", trigger=trigger, fired=node_id)

    async def missed(self, workflow_id: str, node_id: str, *, due: float) -> Run | None:
        """A schedule trigger was due at ``due`` (epoch seconds) while nothing could fire it.

        It is not made up for: a morning's brief at night helps nobody. A
        ``skipped`` run says so; ``None`` when the flow is not on, or the
        newest run said the same a short while ago.
        """
        self._check_open()
        wf = self._store.get_workflow(workflow_id)
        node = wf.graph.node(node_id) if wf is not None else None
        if wf is None or wf.state != "on" or node is None or node.kind != "when":
            return None
        newest = self._store.list_runs(wf.id, limit=1)
        if newest and (newest[0].status, newest[0].error, newest[0].fired) == ("skipped", SKIPPED_MISSED, node_id) \
                and self._now() - newest[0].started_at < _MISSED_AGAIN_SECONDS:
            return None
        trigger = {"kind": "schedule", "nodeId": node_id, "dueAt": due}
        return await self._record_skip(wf, trigger, node_id, SKIPPED_MISSED)

    async def _skip_once(self, wf: Workflow, trigger: dict[str, Any], node_id: str, reason: str) -> Run | None:
        """Save a ``skipped`` run for a schedule fire, unless the flow's newest run says the same.

        A minutely schedule behind a run that waits for its owner would save
        one every minute and push the flow's real runs out of its history
        (``KEEP_RUNS``); the first skip already says the trigger is held up.
        ``None`` when nothing was saved. The event path does the same
        (``service._say_skipped``).
        """
        newest = self._store.list_runs(wf.id, limit=1)
        if newest and (newest[0].status, newest[0].error, newest[0].fired) == ("skipped", reason, node_id):
            return None
        return await self._record_skip(wf, trigger, node_id, reason)

    async def skip_event(self, workflow_id: str, *, trigger: dict[str, Any], fired: str, reason: str,
                         event: int | None = None) -> Run:
        """Save a ``skipped`` run that says why an event started nothing.

        ``event``, when given, is dropped with it; ``EventGone`` when it does
        not wait any more, and then there is no run.
        """
        self._check_open()
        wf = self._workflow(workflow_id)
        return await self._record_skip(wf, trigger, self._trigger_of(wf, fired), reason, event=event)

    # ── public: the owner's answers ─────────────────────────────────

    async def answer(self, wait_id: str, *, choice: str, text: str = "", by: str = "owner") -> Run:
        """Answer an ``ask`` or ``interrupted`` wait; returns the run as saved after it moved.

        An ``ask`` finishes its step with ``port=choice`` and ``text``. An
        ``interrupted`` wait takes ``again`` (a new attempt), ``skip`` or
        ``stop``. ``NOT_FOUND``: no such wait or choice. ``ALREADY_ANSWERED``:
        someone answered first. ``NOT_RUNNABLE``: an approval (the service
        answers those on the agent and calls ``close_wait``).
        """
        self._check_open()
        if not all(isinstance(value, str) for value in (choice, text, by)):
            raise EngineError("NOT_RUNNABLE", "An answer's choice, text and author must be text.")
        run_id = self._locate_wait(wait_id)
        async with self._locked(run_id) as live:
            run, steps, waits = self._load(run_id)
            wait = next((item for item in waits if item.id == wait_id), None)
            if wait is None:
                raise EngineError("NOT_FOUND", "There is no such question in this run.")
            if wait.answered_at is not None:
                raise EngineError("ALREADY_ANSWERED", "This question was already answered.")
            if wait.kind == "approval":
                raise EngineError(
                    "NOT_RUNNABLE",
                    "This is an approval for the agent; answer it as an approval, not as a step's question.",
                )
            if choice not in [item.get("id") for item in wait.choices]:
                raise EngineError("NOT_FOUND", f'This question has no choice "{choice}".')
            answered = self._store.answer_wait(wait_id, answer=choice, text=text, by=by, at=self._now())
            if answered is None:
                raise EngineError("ALREADY_ANSWERED", "This question was already answered.")
            if run.status not in _OPEN:
                return (await self._publish(live, run_id, was=run.status, kind="step"))[0]
            run, steps, _waits = self._load(run_id)
            snapshot = await self._apply_answers(live, run, steps, [answered], by=by)
            return snapshot[0]

    async def add_wait(self, wait: Wait) -> Run:
        """Show an ``approval`` raised inside a running step's turn as an open wait.

        The step stays ``running``: its turn waits on the approval by itself.
        The owner is notified. Adding a wait that is already there changes
        nothing. ``NOT_RUNNABLE``: not an approval, or the step is not running.
        """
        self._check_open()
        if wait.kind != "approval":
            raise EngineError("NOT_RUNNABLE", "Only an approval is added to a step this way.")
        if not isinstance(wait.id, str) or not ID_PATTERN.match(wait.id):
            raise EngineError("NOT_RUNNABLE", "An approval needs an id of letters, digits, '-' or '_'.")
        async with self._locked(wait.run_id) as live:
            run, steps, waits = self._load(wait.run_id)
            if any(item.id == wait.id for item in waits):
                return run
            step = _newest(steps).get(wait.node_id)
            if run.status not in _OPEN or step is None or step.status != "running":
                raise EngineError("NOT_RUNNABLE", "That step is not running, so it cannot wait on an approval.")
            opened = replace(wait, answered_at=None, answer="", text="", by="")
            snapshot = await self._save(
                live, run, (), (opened,), was=run.status, kind="step", opened=(opened,)
            )
            return snapshot[0]

    async def close_wait(self, wait_id: str, *, outcome: str, by: str = "owner") -> None:
        """Mark an ``approval`` wait answered with ``outcome``; the step is not changed.

        The service calls this once it has resolved the approval on the
        agent (or the agent closed it): the step's turn goes on by itself and
        its end is recorded as usual. Closing a wait that is already closed
        changes nothing. ``NOT_FOUND``: no such wait. ``NOT_RUNNABLE``: not an
        approval.
        """
        if not isinstance(outcome, str) or not isinstance(by, str):
            raise EngineError("NOT_RUNNABLE", "An approval's outcome and author must be text.")
        run_id = self._locate_wait(wait_id)
        async with self._locked(run_id) as live:
            run, _steps, waits = self._load(run_id)
            wait = next((item for item in waits if item.id == wait_id), None)
            if wait is None:
                raise EngineError("NOT_FOUND", "There is no such approval in this run.")
            if wait.kind != "approval":
                raise EngineError("NOT_RUNNABLE", "Only an approval is closed this way; answer the question instead.")
            if wait.answered_at is not None:
                return
            if self._store.answer_wait(wait_id, answer=outcome, text="", by=by, at=self._now()) is None:
                return
            await self._publish(live, run_id, was=run.status, kind="step")

    async def look_at_waits(self) -> None:
        """Remind the owner once of a question left open, and close one left open after that.

        Called every few minutes. A closed question fails its step (``WAIT_EXPIRED``)
        and so its run, which can be run again from there; an approval is its agent's to end.
        """
        if self._closed:
            return
        for run_id in self._store.open_run_ids():
            try:
                await self._look_at_waits_of(run_id)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[Workflows] The open questions of run {} could not be looked at", run_id)

    async def _look_at_waits_of(self, run_id: str) -> None:
        async with self._locked(run_id) as live:
            snapshot = self._store.get_run(run_id)
            if snapshot is None or snapshot[0].status not in _OPEN or live.stopping:
                return
            run, steps, waits = snapshot
            now = self._now()
            newest = _newest(steps)
            dirty: dict[tuple[str, int], Step] = {}
            closed: list[Wait] = []
            reminded: list[Wait] = []
            for wait in waits:
                if wait.kind == "approval" or wait.answered_at is not None:
                    continue
                if wait.reminded_at is None:
                    if now - wait.asked_at >= WAIT_REMIND_SECONDS:
                        reminded.append(replace(wait, reminded_at=now))
                    continue
                if now - wait.reminded_at < WAIT_CLOSE_SECONDS:
                    continue
                closed.append(replace(wait, answered_at=now, answer="expired", by="flowly"))
                step = newest.get(wait.node_id)
                if step is not None and step.status in ("waiting", "interrupted"):
                    step.status = "failed"
                    step.error = WAIT_EXPIRED
                    step.error_code = "WAIT_EXPIRED"
                    step.ended_at = now
                    dirty[(step.node_id, step.attempt)] = step
            if reminded:
                self._store.save_progress(run, (), reminded)
                live.notices += [("reminder", run, wait) for wait in reminded]
            if closed:
                ended, _steps, _waits = await self._advance(live, run, newest, dirty, closed, was=run.status)
                if ended.status == "failed" and ended.trigger.get("kind") not in _UNATTENDED:
                    # Started by hand, but its owner is long gone from it.
                    live.notices.append(("failed", ended, None))

    # ── public: retry and stop ──────────────────────────────────────

    async def retry(self, run_id: str, node_id: str) -> Run:
        """Run again from a step: it and every step after it get a new attempt.

        Earlier outputs are reused: steps upstream are not run again. Works on
        a run that ended (it becomes live again) as on one that waits.
        ``NOT_FOUND``: no such run or step. ``BUSY``: a step of the run is
        running, or the flow has another live run. ``NOT_RUNNABLE``: the step
        has not run yet or waits on an answer. ``TOO_MANY_RUNS``.
        """
        self._check_open()
        async with self._start_lock, self._locked(run_id) as live:
            run, steps, waits = self._load(run_id)
            node = run.graph.node(node_id)
            if node is None:
                raise EngineError("NOT_FOUND", f'There is no step "{node_id}" in this run.')
            if live.halting:
                raise EngineError(
                    "BUSY", "This run is still being stopped on its agents. Try again in a moment."
                )
            newest = _newest(steps)
            if any(step.status == "running" for step in newest.values()):
                raise EngineError(
                    "BUSY", "A step of this run is still going. Wait for it, or stop the run first."
                )
            if node.kind == "when":
                if node_id != run.fired:
                    raise EngineError("NOT_RUNNABLE", "This trigger did not start the run.")
                targets = downstream(run.graph, node_id)
            else:
                held = newest.get(node_id)
                status = held.status if held is not None else "pending"
                if status == "pending":
                    raise EngineError("NOT_RUNNABLE", "This step has not run yet.")
                if status == "waiting":
                    raise EngineError("NOT_RUNNABLE", "This step is waiting for an answer; answer it instead.")
                targets = (node_id, *downstream(run.graph, node_id))
            if run.status not in _OPEN:
                runs = [item for item in self._open_runs() if item.id != run.id]
                if any(item.workflow_id == run.workflow_id for item in runs):
                    raise EngineError(
                        "BUSY", "This flow is running again already. Wait for it, or stop it first."
                    )
                if sum(1 for item in runs if item.status == "running") >= MAX_RUNS_AT_ONCE:
                    raise EngineError(
                        "TOO_MANY_RUNS",
                        f"{MAX_RUNS_AT_ONCE} flows are running already. Try again when one has finished.",
                    )
            now = self._now()
            dirty: dict[tuple[str, int], Step] = {}
            for target in targets:
                held = newest.get(target)
                if held is not None and held.status == "pending":
                    continue
                fresh = Step(run_id=run.id, node_id=target, attempt=held.attempt + 1 if held else 1)
                newest[target] = fresh
                dirty[(target, fresh.attempt)] = fresh
            closing = set(targets)
            closed = [
                replace(wait, answered_at=now, answer="again", by="owner")
                for wait in waits
                if wait.answered_at is None and wait.node_id in closing
            ]
            was = run.status
            run.status = "running"
            run.ended_at = None
            run.error = ""
            live.stopping = False
            snapshot = await self._advance(live, run, newest, dirty, closed, was=was, kind="run")
            return snapshot[0]

    async def stop_run(self, run_id: str) -> Run:
        """Stop a run: the run is saved ``stopped`` with its open waits closed, then its
        running steps are stopped on their agents and their tasks cancelled and
        awaited, outside the run's lock. Returns once that is done, the run as
        saved. A run that has already ended is returned as it is. ``NOT_FOUND``:
        no such run."""
        async with self._locked(run_id) as live:
            snapshot = self._load(run_id)
            if snapshot[0].status not in _OPEN:
                return snapshot[0]
            return (await self._stop_locked(live, snapshot, by="owner"))[0]

    # ── public: restart ─────────────────────────────────────────────

    async def resume(self) -> None:
        """Pick up every run the store holds as running or waiting (see the module notes).

        Returns once each run is driven again; a step being followed with
        ``reattach`` goes on in its own task.
        """
        self._check_open()
        try:
            self._store.forget_runs_of_gone_flows()
        except StoreError:
            logger.exception("[Workflows] The runs of deleted flows could not be dropped")
        self._sweep_outputs()
        for run_id in self._store.open_run_ids():
            try:
                await self._resume_run(run_id)
            except asyncio.CancelledError:
                raise
            except UnreadableRecord as exc:
                self._set_aside(run_id, exc)
            except Exception:
                logger.exception("[Workflows] Run {} could not be resumed", run_id)

    def forget_flow(self, workflow_id: str) -> None:
        """A deleted flow's finished runs, and their long outputs, are dropped."""
        if self._store.forget_runs_of_gone_flows(workflow_id):
            self._sweep_outputs()

    def _sweep_outputs(self) -> None:
        """Delete the long outputs (``cap_output``) of runs the store no longer holds.

        Each is named ``<run id>-<step>-<attempt>[...].txt``; a run's files go
        when it is pruned or its flow deleted, and on start whatever an older
        Flowly or a crash left. Only files the outputs folder holds directly.
        """
        try:
            entries = list(os.scandir(self._spill_dir))
        except FileNotFoundError:
            return
        except OSError:
            logger.exception("[Workflows] The outputs folder could not be read")
            return
        try:
            held = self._store.run_ids()
        except StoreError:
            logger.exception("[Workflows] Old outputs are left: the runs could not be read")
            return
        for entry in entries:
            if not entry.name.endswith(".txt") or not entry.is_file(follow_symlinks=False):
                continue
            if entry.name.split("-", 1)[0] in held:
                continue
            try:
                os.unlink(entry.path)
            except FileNotFoundError:
                pass
            except OSError:
                logger.exception("[Workflows] The old output {} could not be deleted", entry.name)

    async def shutdown(self) -> None:
        """Cancel and await every step task. Steps stay ``running`` with their ties for
        ``resume``; no runner is stopped. A stop already going is waited for (each
        of its runner calls is bounded). Later calls that would start work are refused."""
        self._closed = True
        self._activity.close()
        current = asyncio.current_task()
        halting = [task for task in self._halting if task is not current]
        if halting:
            await asyncio.gather(*halting, return_exceptions=True)
        while True:
            tasks = [
                task
                for live in list(self._live.values())
                for task in list(live.tasks.values())
                if task is not current and not task.done()
            ]
            if not tasks:
                return
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    def busy(self) -> bool:
        """Whether a step of any run works now (or waits a moment to be tried again)."""
        return any(not task.done() for live in self._live.values() for task in live.tasks.values())

    def run_snapshot(self, run_id: str) -> tuple[Run, list[Step], list[Wait]] | None:
        """The run as saved, every attempt of every step, and its waits; ``None`` if unknown."""
        try:
            return self._store.get_run(run_id)
        except GraphError as exc:
            raise EngineError("NOT_RUNNABLE", exc.message) from exc

    # ── creating runs ───────────────────────────────────────────────

    def _check_open(self) -> None:
        if self._closed:
            raise EngineError("BUSY", "Workflows are stopping; try again once Flowly has started.")

    def _workflow(self, workflow_id: str) -> Workflow:
        try:
            wf = self._store.get_workflow(workflow_id)
        except GraphError as exc:
            raise EngineError("NOT_RUNNABLE", exc.message) from exc
        if wf is None:
            raise EngineError("NOT_FOUND", "There is no such flow; it may have been deleted.")
        return wf

    @staticmethod
    def _trigger_of(wf: Workflow, fired: str) -> str:
        if fired:
            node = wf.graph.node(fired)
            if node is None or node.kind != "when":
                raise EngineError("NOT_RUNNABLE", f'"{fired}" is not a trigger of this flow.')
            return node.id
        for node in wf.graph.nodes:
            if node.kind == "when":
                return node.id
        raise EngineError("NOT_RUNNABLE", "This flow has no trigger step, so it cannot start.")

    def _open_runs(self) -> list[Run]:
        runs: list[Run] = []
        for run_id in self._store.open_run_ids():
            try:
                snapshot = self._store.get_run(run_id)
            except UnreadableRecord as exc:
                self._set_aside(run_id, exc)
                continue
            if snapshot is not None and snapshot[0].status in _OPEN:
                runs.append(snapshot[0])
        return runs

    def _set_aside(self, run_id: str, why: Exception) -> None:
        """One run that cannot be read must not keep its flow, or any other, from running."""
        logger.error("[Workflows] Run {} is ended unread: {}", run_id, why)
        self._store.set_aside_run(run_id, at=self._now())

    async def _create(
        self,
        wf: Workflow,
        *,
        mode: str,
        trigger: dict[str, Any],
        fired: str,
        values: StepOutput | None = None,
        event: int | None = None,
        reuse: dict[str, Step] | None = None,
        ahead: frozenset[str] | None = None,
    ) -> Run:
        """Save a new run and walk it. ``reuse`` and ``ahead`` make a run from a step:
        the earlier steps' results it keeps (the fired start's among them) and
        the steps it runs; every other step is skipped."""
        now = self._now()
        run = Run(
            id=self._new_id(),
            workflow_id=wf.id,
            revision=wf.revision,
            graph=parse_graph(graph_json(wf.graph)),
            trigger=copy.deepcopy(trigger),
            mode=mode,
            status="running",
            started_at=now,
            fired=fired,
        )
        given = StepOutput()
        if values is not None:
            kept, problem = self._keep(values, run.id, fired, 1)
            if kept is None:
                raise EngineError("STORE_FAILED", problem)
            given = kept
        newest: dict[str, Step] = {}
        for node in run.graph.nodes:
            earlier = reuse.get(node.id) if reuse is not None else None
            if earlier is not None:
                newest[node.id] = Step(
                    run_id=run.id,
                    node_id=node.id,
                    status=earlier.status,
                    input=copy.deepcopy(earlier.input),
                    output=copy.deepcopy(earlier.output),
                    error=earlier.error,
                    error_code=earlier.error_code,
                    started_at=earlier.started_at,
                    ended_at=earlier.ended_at,
                )
            elif node.id == fired:
                newest[node.id] = Step(
                    run_id=run.id,
                    node_id=node.id,
                    status="done",
                    output=given,
                    started_at=now,
                    ended_at=now,
                )
            elif ahead is not None and node.id not in ahead and node.kind != "when":
                newest[node.id] = Step(
                    run_id=run.id, node_id=node.id, status="skipped", error=LEFT_OUT, ended_at=now
                )
            else:
                newest[node.id] = Step(run_id=run.id, node_id=node.id)
        async with self._locked(run.id) as live:
            snapshot = await self._advance(live, run, newest, {}, (), was="", kind="run", create=True, event=event)
            return snapshot[0]

    async def _record_skip(
        self, wf: Workflow, trigger: dict[str, Any], node_id: str, reason: str, *, event: int | None = None
    ) -> Run:
        now = self._now()
        run = Run(
            id=self._new_id(),
            workflow_id=wf.id,
            revision=wf.revision,
            graph=parse_graph(graph_json(wf.graph)),
            trigger=copy.deepcopy(trigger),
            mode="live",
            status="skipped",
            started_at=now,
            ended_at=now,
            error=reason,
            fired=node_id,
        )
        if self._store.create_run(run, [], event=event):
            self._sweep_outputs()
        snapshot = self._store.get_run(run.id)
        if snapshot is None:
            raise EngineError("NOT_FOUND", "The skipped run could not be read back.")
        self._index_waits(snapshot)
        await self._emit("run", snapshot)
        return snapshot[0]

    # ── per-run lock and tasks ──────────────────────────────────────

    @asynccontextmanager
    async def _locked(self, run_id: str) -> AsyncIterator[_Live]:
        """Hold the run's lock. Notices gathered inside are sent after it is released,
        and a stop saved inside does its work on the agents after that."""
        live = self._live.get(run_id)
        if live is None:
            live = _Live(run_id)
            self._live[run_id] = live
        live.users += 1
        cancelled = False
        try:
            async with live.lock:
                yield live
        except asyncio.CancelledError:
            cancelled = True
            raise
        finally:
            live.users -= 1
            notices, live.notices = live.notices, []
            halts, live.halts = live.halts, []
            # Started even when the caller was cancelled: a saved stop always finishes.
            halting = self._start_halt(live, halts) if halts else None
            self._forget(live)
            if notices and not cancelled:
                await self._send_notices(notices)
            if halting is not None and not cancelled:
                await asyncio.shield(halting)

    def _start_halt(self, live: _Live, halts: list[_Halt]) -> asyncio.Task[None]:
        task = asyncio.create_task(self._halt(live, halts), name=f"workflow-stop:{live.run_id}")
        self._halting.add(task)
        task.add_done_callback(self._halting.discard)
        return task

    async def _halt(self, live: _Live, halts: list[_Halt]) -> None:
        """A stop's work after the lock: stop every step on its agent at once, then
        cancel and await the run's step tasks."""
        try:
            stops = [
                self._stop_step(runner, step, halt.run_id)
                for halt in halts
                for runner, step in halt.steps
            ]
            if stops:
                await asyncio.gather(*stops)
            tasks = [task for halt in halts for task in halt.tasks if not task.done()]
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            live.halting -= len(halts)
            self._forget(live)

    @staticmethod
    async def _stop_step(runner: StepRunner, step: Step, run_id: str) -> None:
        try:
            await asyncio.wait_for(runner.stop(step), STOP_TIMEOUT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception(
                "[Workflows] Stopping step {} of run {} on its agent failed", step.node_id, run_id
            )

    def _forget(self, live: _Live) -> None:
        """Drop a run's memory once nobody holds it and no step task runs.

        Nothing is lost: every fact is in the store, and a later call makes a
        fresh lock. Nobody can hold the old lock, since ``users`` counts every
        holder and waiter from before its first ``await``.
        """
        if (
            live.users == 0
            and not live.tasks
            and not live.halting
            and self._live.get(live.run_id) is live
        ):
            del self._live[live.run_id]

    def _spawn(self, live: _Live, node_id: str, work: Coroutine[Any, Any, None]) -> None:
        if self._closed:
            work.close()
            return
        task = asyncio.create_task(work, name=f"workflow-step:{live.run_id}:{node_id}")
        live.tasks[node_id] = task

        def finished(done: asyncio.Task[None]) -> None:
            if live.tasks.get(node_id) is done:
                del live.tasks[node_id]
            if not done.cancelled() and done.exception() is not None:
                logger.opt(exception=done.exception()).error(
                    "[Workflows] Step {} of run {} could not be recorded", node_id, live.run_id
                )
            self._forget(live)

        task.add_done_callback(finished)

    # ── saving and telling ──────────────────────────────────────────

    def _load(self, run_id: str) -> Snapshot:
        try:
            snapshot = self._store.get_run(run_id)
        except GraphError as exc:
            raise EngineError("NOT_RUNNABLE", exc.message) from exc
        if snapshot is None:
            raise EngineError("NOT_FOUND", "There is no such run.")
        return snapshot

    async def _save(
        self,
        live: _Live,
        run: Run,
        steps: Iterable[Step],
        waits: Iterable[Wait],
        *,
        was: str,
        kind: str | None = None,
        opened: Iterable[Wait] = (),
    ) -> Snapshot:
        self._store.save_progress(run, steps, waits)
        return await self._publish(live, run.id, was=was, kind=kind, opened=opened)

    async def _publish(
        self,
        live: _Live,
        run_id: str,
        *,
        was: str,
        kind: str | None = None,
        opened: Iterable[Wait] = (),
    ) -> Snapshot:
        """Read the run back as saved and tell the clients; queue the owner's notices."""
        snapshot = self._load(run_id)
        run, _steps, waits = snapshot
        self._index_waits(snapshot)
        saved = {wait.id: wait for wait in waits}
        for wait in opened:
            held = saved.get(wait.id)
            if held is not None and held.answered_at is None:
                live.notices.append(("waiting", run, held))
        if run.status == "failed" and was != "failed" and run.trigger.get("kind") in _UNATTENDED:
            live.notices.append(("failed", run, None))
        await self._emit(kind or ("run" if run.status != was else "step"), snapshot)
        return snapshot

    def _index_waits(self, snapshot: Snapshot) -> None:
        run, _steps, waits = snapshot
        for wait in waits:
            self._wait_runs[wait.id] = run.id
            self._wait_runs.move_to_end(wait.id)
        while len(self._wait_runs) > MAX_INDEXED_WAITS:
            self._wait_runs.popitem(last=False)

    def _locate_wait(self, wait_id: str) -> str:
        if not isinstance(wait_id, str) or not wait_id:
            raise EngineError("NOT_FOUND", "There is no such question.")
        run_id = self._wait_runs.get(wait_id)
        if run_id is not None:
            return run_id
        for open_id in self._store.open_run_ids():
            try:
                snapshot = self._store.get_run(open_id)
            except GraphError:
                continue
            if snapshot is None:
                continue
            self._index_waits(snapshot)
            if any(wait.id == wait_id for wait in snapshot[2]):
                return open_id
        raise EngineError("NOT_FOUND", "There is no such question; its run may have ended.")

    async def _emit(self, kind: str, snapshot: Snapshot) -> None:
        run, steps, waits = snapshot
        event = {
            "type": kind,
            "workflowId": run.workflow_id,
            "runId": run.id,
            "run": run_view(run, steps, waits, activity=self._activity.current),
        }
        try:
            result = self._on_event(event)
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[Workflows] The run event listener failed")

    async def _send_notices(self, notices: list[tuple[str, Run, Wait | None]]) -> None:
        if self._notify is None:
            return
        for kind, run, wait in notices:
            try:
                result = self._notify(kind, run, wait)
                if inspect.isawaitable(result):
                    await result
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("[Workflows] Notifying the owner ({}) failed", kind)

    # ── walking ─────────────────────────────────────────────────────

    async def _advance(
        self,
        live: _Live,
        run: Run,
        newest: dict[str, Step],
        dirty: dict[tuple[str, int], Step],
        waits: Iterable[Wait],
        *,
        was: str,
        kind: str | None = None,
        opened: Iterable[Wait] = (),
        create: bool = False,
        event: int | None = None,
        again: Iterable[tuple[str, int]] = (),
    ) -> Snapshot:
        """Walk the run from ``newest``, then save everything changed in one transaction.

        ``dirty`` holds the steps the caller changed; the walk adds its own.
        Started steps get their tasks after the save and before the event, and so
        do the steps ``again`` names (node id, attempt), which the caller set running.
        ``create`` saves a new run with all of ``newest`` instead, and moves the
        ``event`` it answers.
        """
        now = self._now()
        starts: list[tuple[str, int]] = list(again)
        if run.status in _OPEN and not live.stopping:
            status: str | None = None
            error = ""
            while True:
                try:
                    walk = plan(run.graph, newest, fired=run.fired, limit=MAX_STEPS_AT_ONCE)
                except GraphError as exc:
                    status, error = "failed", exc.message
                    break
                moved = False
                for node_id in walk.skip:
                    step = newest.get(node_id) or Step(run_id=run.id, node_id=node_id)
                    step.status = "skipped"
                    step.ended_at = now
                    newest[node_id] = step
                    dirty[(node_id, step.attempt)] = step
                    moved = True
                if not self._closed:
                    for node_id in walk.start:
                        node = run.graph.node(node_id)
                        step = newest.get(node_id) or Step(run_id=run.id, node_id=node_id)
                        step.started_at = now
                        step.error = ""
                        step.error_code = ""
                        if node is None or node.kind not in self._runners:
                            step.status = "failed"
                            step.error = UNKNOWN_KIND
                            step.error_code = ""
                            step.ended_at = now
                            moved = True
                        else:
                            step.status = "running"
                            step.ended_at = None
                            step.input = _input_record(run.graph, newest, node_id)
                            starts.append((node_id, step.attempt))
                        newest[node_id] = step
                        dirty[(node_id, step.attempt)] = step
                if moved:
                    continue
                status = walk.status
                break
            if status is None:
                run.status = "running"
                run.ended_at = None
            elif status == "done":
                run.status = "done"
                run.ended_at = now
                run.error = ""
            elif status == "waiting":
                run.status = "waiting"
                run.ended_at = None
            else:
                run.status = "failed"
                run.ended_at = now
                run.error = error or _failure_sentence(run.graph, newest)
        if create:
            if self._store.create_run(run, list(newest.values()), event=event):
                self._sweep_outputs()
        else:
            self._store.save_progress(run, dirty.values(), waits)
        for node_id, attempt in starts:
            self._spawn(live, node_id, self._step_task(run.id, node_id, attempt, how="run"))
        return await self._publish(live, run.id, was=was, kind=kind, opened=opened)

    # ── one step ────────────────────────────────────────────────────

    async def _step_task(
        self, run_id: str, node_id: str, attempt: int, *, how: str, tries: int = 0, delay: float = 0.0
    ) -> None:
        """Run (or follow, ``how="reattach"``) one step to its end, with its automatic retries."""
        while True:
            if delay > 0:
                await asyncio.sleep(delay)
            begun = await self._until_stored(lambda: self._begin(run_id, node_id, attempt), run_id, node_id)
            if begun is None:
                return
            ctx, runner, step = begun
            try:
                outcome = await self._call(runner, ctx, step, how)
            finally:
                # Before the outcome is told, so nothing of the step follows it.
                await self._activity.end(run_id, node_id, attempt)
            follow = await self._until_stored(
                lambda: self._settle(run_id, node_id, attempt, outcome, tries=tries), run_id, node_id
            )
            if follow is None:
                return
            attempt, delay, tries = follow
            how = "run"

    async def _until_stored(self, call: Callable[[], Awaitable[_T]], run_id: str, node_id: str) -> _T:
        """``call``, tried again while the store cannot read or write.

        A full disk or a locked database passes; giving up would leave the step
        running with nothing behind it, its flow busy until a restart. So the
        step's start or result waits in memory and is saved once the store
        answers, until the engine closes. A conflict is not the store failing.
        """
        pauses = iter(_STORE_RETRY_SECONDS)
        pause = 0.0
        while True:
            try:
                return await call()
            except RevisionConflict:
                raise
            except StoreError as exc:
                if self._closed:
                    raise
                pause = next(pauses, pause)
                logger.warning(
                    "[Workflows] Step {} of run {} waits {}s for the store: {}", node_id, run_id, pause, exc
                )
                await asyncio.sleep(pause)

    async def _begin(
        self, run_id: str, node_id: str, attempt: int
    ) -> tuple[StepContext, StepRunner, Step] | None:
        """The step's context, read under the lock; ``None`` when the step is no longer this attempt's."""
        async with self._locked(run_id) as live:
            if live.stopping:
                return None
            snapshot = self._store.get_run(run_id)
            if snapshot is None:
                return None
            run, steps, waits = snapshot
            if run.status not in _OPEN:
                return None
            newest = _newest(steps)
            step = newest.get(node_id)
            node = run.graph.node(node_id)
            if step is None or step.attempt != attempt or step.status != "running" or node is None:
                return None
            runner = self._runners.get(node.kind)
            if runner is None:
                return None
            if step.started_at is None:
                step.started_at = self._now()
                step.error = ""
                step.error_code = ""
                step.input = _input_record(run.graph, newest, node_id)
                await self._save(live, run, (step,), (), was=run.status, kind="step")
            inputs, _labels = upstream_outputs(run.graph, newest, node_id)
            ctx = StepContext(
                run=run,
                node=node,
                attempt=attempt,
                inputs=inputs,
                session_key=session_key(run.id, node_id),
                idempotency_key=f"wf-{run.id}-{node_id}-{attempt}",
                trial=run.mode == "trial",
                tie=self._tie_for(run_id, node_id, attempt),
                report=self._activity.begin(run.workflow_id, run_id, node_id, attempt),
                answered=next((wait for wait in waits if wait.id == step.tie.get(_ANSWERED)), None),
            )
            return ctx, runner, copy.deepcopy(step)

    def _tie_for(self, run_id: str, node_id: str, attempt: int) -> Callable[[dict[str, Any]], Awaitable[None]]:
        async def tie(data: dict[str, Any]) -> None:
            """Save what the step is tied to (a turn's or code session's run id), at once.

            Raises ``TieRefused`` when the step is no longer this running
            attempt (a stop came first): the runner then starts nothing, since
            nobody could find it again to stop it.
            """
            if not isinstance(data, Mapping):
                raise TypeError("A step's tie must be an object.")
            if not _is_plain_json(dict(data), limit=64 * 1024):
                raise ValueError("A step's tie must be plain JSON of at most 64 KiB.")
            payload = json.loads(json.dumps(dict(data)))
            async with self._locked(run_id) as live:
                snapshot = self._store.get_run(run_id)
                if snapshot is None:
                    raise TieRefused("The run no longer exists.")
                run, steps, _waits = snapshot
                step = _newest(steps).get(node_id)
                if step is None or step.attempt != attempt or step.status != "running":
                    raise TieRefused("The step is no longer running.")
                step.tie = {**step.tie, **payload}
                await self._save(live, run, (step,), (), was=run.status, kind="step")

        return tie

    @staticmethod
    async def _call(runner: StepRunner, ctx: StepContext, step: Step, how: str) -> _Outcome:
        try:
            if how == "reattach":
                try:
                    output = await runner.reattach(ctx, step)
                except (StepFailed, StepSkipped, StepWaiting, asyncio.CancelledError):
                    raise
                except Exception:
                    logger.exception(
                        "[Workflows] Step {} of run {} could not be followed after a restart",
                        ctx.node.id,
                        ctx.run.id,
                    )
                    return _Outcome("interrupted")
                if output is None:
                    return _Outcome("interrupted")
            else:
                output = await runner.run(ctx)
            if not isinstance(output, StepOutput):
                return _Outcome("failed", reason="The step ended without an output.")
            return _Outcome("done", output=output)
        except StepWaiting as waiting:
            return _Outcome("wait", wait=waiting.wait)
        except StepSkipped as skipped:
            return _Outcome("skipped", reason=skipped.reason)
        except StepFailed as failed:
            reason = failed.reason.strip() if isinstance(failed.reason, str) else ""
            code = failed.code if isinstance(failed.code, str) else ""
            if code and code not in STEP_ERROR_CODES:
                # Never put on the wire a code no app was told of; the sentence still says it.
                logger.warning("[Workflows] Step {} gave an unknown error code {!r}", ctx.node.id, code)
                code = ""
            return _Outcome(
                "failed", reason=reason or "The step failed.", retryable=bool(failed.retryable), code=code,
            )
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is not None and task.cancelling():
                raise
            return _Outcome("failed", reason="The step's work was cancelled before it finished.")
        except Exception as exc:
            logger.exception("[Workflows] Step {} of run {} broke", ctx.node.id, ctx.run.id)
            return _Outcome("failed", reason=_unexpected(exc))

    def _keep(self, output: StepOutput, run_id: str, node_id: str, attempt: int) -> tuple[StepOutput | None, str]:
        """The output as it is saved (capped), or ``None`` and why it cannot be."""
        try:
            kept = cap_output(output, self._spill_dir, f"{run_id}-{node_id}-{attempt}")
        except OSError as exc:
            logger.warning("[Workflows] Output of step {} of run {} not kept: {}", node_id, run_id, exc)
            said = exc.strerror or str(exc) or type(exc).__name__
            return None, f"The step's output could not be kept on disk ({said})."
        if not _is_plain_json(kept.to_json(), limit=MAX_RECORD_BYTES // 2):
            return None, "The step returned an output that cannot be saved (it is not plain data, or too large)."
        return kept, ""

    def _wait_record(self, wait: Wait, run: Run, node_id: str) -> Wait | None:
        fixed = replace(wait, run_id=run.id, node_id=node_id, answered_at=None, answer="", text="", by="")
        try:
            Wait.from_json(fixed.to_json())
        except (TypeError, ValueError):
            return None
        if not ID_PATTERN.match(fixed.id) or not _is_plain_json(fixed.to_json(), limit=MAX_RECORD_BYTES // 2):
            return None
        return fixed

    def _interrupted_wait(self, run: Run, node: Node | None, node_id: str, now: float) -> Wait:
        label = _label(node) if node is not None else node_id
        return Wait(
            id=self._new_id(),
            run_id=run.id,
            node_id=node_id,
            kind="interrupted",
            question=(
                f'Flowly restarted while the step "{label}" was running, and part of it may '
                "already have happened. Run it again, skip it, or stop the run?"
            ),
            choices=[dict(choice) for choice in INTERRUPTED_CHOICES],
            asked_at=now,
        )

    async def _settle(
        self, run_id: str, node_id: str, attempt: int, outcome: _Outcome, *, tries: int
    ) -> tuple[int, float, int] | None:
        """Record a step's outcome and walk on; returns the next attempt when it retries."""
        async with self._locked(run_id) as live:
            if live.stopping:
                return None
            snapshot = self._store.get_run(run_id)
            if snapshot is None:
                return None
            run, steps, waits = snapshot
            if run.status not in _OPEN:
                return None
            newest = _newest(steps)
            step = newest.get(node_id)
            if step is None or step.attempt != attempt or step.status != "running":
                return None
            node = run.graph.node(node_id)
            now = self._now()
            was = run.status
            new_waits: list[Wait] = []
            opened: list[Wait] = []
            follow: tuple[int, float, int] | None = None

            if outcome.kind == "done" and outcome.output is not None:
                kept, problem = self._keep(outcome.output, run.id, node_id, attempt)
                if kept is None:
                    outcome = _Outcome("failed", reason=problem)
                else:
                    step.status = "done"
                    step.output = kept
                    step.error = ""
                    step.error_code = ""
                    step.ended_at = now
            if outcome.kind == "wait" and outcome.wait is not None:
                wait = self._wait_record(outcome.wait, run, node_id)
                if wait is None or any(item.id == wait.id for item in waits):
                    outcome = _Outcome("failed", reason="The step asked a question that cannot be saved.")
                else:
                    step.status = "waiting"
                    step.error = ""
                    step.error_code = ""
                    new_waits.append(wait)
                    opened.append(wait)
            if outcome.kind == "interrupted":
                step.status = "interrupted"
                step.error = INTERRUPTED_REASON
                step.error_code = ""
                step.ended_at = now
                if node is not None and node.kind in _RUNS_AGAIN and attempt <= _retries_allowed(node):
                    # The owner said it may be tried again: a restart is no reason to
                    # ask. By attempt, not ``tries``: that starts over with Flowly, and
                    # a step that takes Flowly down with it must not go on for ever.
                    delay = self._backoff[0]
                    newest[node_id] = Step(
                        run_id=run.id, node_id=node_id, attempt=attempt + 1, status="running",
                        error=f"Trying again in {_in(delay)}.",
                    )
                    follow = (attempt + 1, delay, 0)
                else:
                    wait = self._interrupted_wait(run, node, node_id, now)
                    new_waits.append(wait)
                    opened.append(wait)
            if outcome.kind == "skipped":
                step.status = "skipped"
                step.error = outcome.reason
                step.error_code = ""
                step.ended_at = now
            if outcome.kind == "failed":
                step.status = "failed"
                step.error = outcome.reason
                step.error_code = outcome.code
                step.ended_at = now
                if outcome.retryable and node is not None and tries < _retries_allowed(node):
                    delay = self._backoff[min(tries, len(self._backoff) - 1)]
                    nxt = Step(
                        run_id=run.id,
                        node_id=node_id,
                        attempt=attempt + 1,
                        status="running",
                        error=f"Trying again in {_in(delay)}.",
                    )
                    newest[node_id] = nxt
                    follow = (attempt + 1, delay, tries + 1)

            dirty: dict[tuple[str, int], Step] = {(node_id, attempt): step}
            if follow is not None:
                dirty[(node_id, follow[0])] = newest[node_id]
            new_waits += [
                replace(wait, answered_at=now, answer="closed", by="flowly")
                for wait in waits
                if wait.kind == "approval" and wait.node_id == node_id and wait.answered_at is None
            ]
            try:
                await self._advance(live, run, newest, dirty, new_waits, was=was, opened=opened)
            except ValueError:
                # The store refused the record (nothing of it was saved): fail the
                # step plainly rather than leave it running with nobody behind it.
                logger.exception(
                    "[Workflows] The result of step {} of run {} could not be saved", node_id, run_id
                )
                await self._fail_unsaveable(live, run_id, node_id, attempt)
                return None
            return follow

    async def _fail_unsaveable(self, live: _Live, run_id: str, node_id: str, attempt: int) -> None:
        run, steps, waits = self._load(run_id)
        newest = _newest(steps)
        step = newest.get(node_id)
        if step is None or step.attempt != attempt or step.status != "running":
            return
        now = self._now()
        step.status = "failed"
        step.error = "The step's result could not be saved."
        step.error_code = ""
        step.ended_at = now
        closed = [
            replace(wait, answered_at=now, answer="closed", by="flowly")
            for wait in waits
            if wait.kind == "approval" and wait.node_id == node_id and wait.answered_at is None
        ]
        await self._advance(live, run, newest, {(node_id, attempt): step}, closed, was=run.status)

    # ── answers and stopping ────────────────────────────────────────

    def _apply_answer(
        self, run: Run, newest: dict[str, Step], dirty: dict[tuple[str, int], Step], wait: Wait
    ) -> bool:
        """Move the step an answered wait belongs to. ``True``: the answer stops the run."""
        step = newest.get(wait.node_id)
        now = self._now()
        if wait.kind == "ask":
            if step is None or step.status != "waiting":
                return False
            if continues(wait):
                # No start time until its runner is called: a restart before that
                # runs it, one after that only follows it.
                step.status = "running"
                step.started_at = None
                step.tie = {**step.tie, _ANSWERED: wait.id}
                dirty[(step.node_id, step.attempt)] = step
                return False
            output = StepOutput(
                text=wait.text, port=wait.answer, detail={"answer": wait.answer, "by": wait.by}
            )
            kept, problem = self._keep(output, run.id, step.node_id, step.attempt)
            if kept is None:
                step.status = "failed"
                step.error = problem
                step.error_code = ""
            else:
                step.status = "done"
                step.output = kept
                step.error = ""
                step.error_code = ""
            step.ended_at = now
            dirty[(step.node_id, step.attempt)] = step
            return False
        if wait.kind == "interrupted":
            if step is None or step.status != "interrupted":
                return False
            if wait.answer == "stop":
                return True
            if wait.answer == "again":
                fresh = Step(run_id=run.id, node_id=step.node_id, attempt=step.attempt + 1)
                newest[step.node_id] = fresh
                dirty[(fresh.node_id, fresh.attempt)] = fresh
            elif wait.answer == "skip":
                step.status = "skipped"
                step.error = ""
                step.error_code = ""
                step.ended_at = now
                dirty[(step.node_id, step.attempt)] = step
        return False

    async def _apply_answers(
        self, live: _Live, run: Run, steps: list[Step], answered: Iterable[Wait], *, by: str
    ) -> Snapshot:
        newest = _newest(steps)
        dirty: dict[tuple[str, int], Step] = {}
        stop = False
        for wait in answered:
            stop = self._apply_answer(run, newest, dirty, wait) or stop
        if stop:
            return await self._stop_locked(live, self._load(run.id), by=by)
        again = [key for key, step in dirty.items() if step.status == "running"]
        return await self._advance(live, run, newest, dirty, (), was=run.status, again=again)

    async def _stop_locked(self, live: _Live, snapshot: Snapshot, *, by: str) -> Snapshot:
        """Save the run ``stopped`` (its open steps stopped, its waits closed) under the lock.

        Stopping the running steps on their agents and cancelling the step
        tasks is queued on ``live.halts``: ``_locked`` does it once the lock is
        released, so nothing waits on an agent while holding the run. From
        here on no step of the run starts or settles (``live.stopping``).
        """
        run, steps, waits = snapshot
        newest = _newest(steps)
        to_stop: list[tuple[StepRunner, Step]] = []
        for step in newest.values():
            if step.status != "running" or step.started_at is None:
                continue
            node = run.graph.node(step.node_id)
            runner = self._runners.get(node.kind) if node is not None else None
            if runner is not None:
                to_stop.append((runner, copy.deepcopy(step)))
        current = asyncio.current_task()
        tasks = [task for task in live.tasks.values() if task is not current and not task.done()]
        now = self._now()
        dirty: list[Step] = []
        for step in newest.values():
            if step.status in ("running", "waiting", "interrupted"):
                step.status = "stopped"
                step.error = ""
                step.error_code = ""
                step.ended_at = now
                dirty.append(step)
        closed = [
            replace(wait, answered_at=now, answer="stop", by=by)
            for wait in waits
            if wait.answered_at is None
        ]
        was = run.status
        run.status = "stopped"
        run.ended_at = now
        self._store.save_progress(run, dirty, closed)
        # Saved (nothing ran in between: the lock is held and the save does not
        # yield). The work on the agents is due whatever happens to the event below.
        live.stopping = True
        live.halts.append(_Halt(run_id=run.id, steps=to_stop, tasks=tasks))
        live.halting += 1
        await self._activity.end_run(run.id)
        return await self._publish(live, run.id, was=was, kind="run")

    # ── restart ─────────────────────────────────────────────────────

    async def _resume_run(self, run_id: str) -> None:
        async with self._locked(run_id) as live:
            if live.tasks:
                return
            try:
                snapshot = self._store.get_run(run_id)
            except GraphError as exc:
                logger.warning("[Workflows] Run {} left as it is: {}", run_id, exc.message)
                return
            if snapshot is None or snapshot[0].status not in _OPEN:
                return
            run, steps, waits = snapshot
            live.stopping = False
            newest = _newest(steps)
            now = self._now()
            dirty: dict[tuple[str, int], Step] = {}
            new_waits: list[Wait] = []
            opened: list[Wait] = []

            # A wait answered just before a crash, whose step never moved.
            answered: list[Wait] = []
            for step in list(newest.values()):
                if step.status not in ("waiting", "interrupted"):
                    continue
                kind = "ask" if step.status == "waiting" else "interrupted"
                own = [wait for wait in waits if wait.node_id == step.node_id and wait.kind == kind]
                if any(wait.answered_at is None for wait in own):
                    continue
                if own:
                    answered.append(max(own, key=lambda wait: (wait.asked_at, wait.id)))
                    continue
                # Waiting on nothing the owner can answer: ask what to do.
                wait = self._interrupted_wait(run, run.graph.node(step.node_id), step.node_id, now)
                step.status = "interrupted"
                step.error = INTERRUPTED_REASON
                step.error_code = ""
                step.ended_at = now
                dirty[(step.node_id, step.attempt)] = step
                new_waits.append(wait)
                opened.append(wait)
            for wait in answered:
                if self._apply_answer(run, newest, dirty, wait):
                    await self._stop_locked(live, self._load(run_id), by=wait.by or "owner")
                    return

            follow: list[tuple[str, int, str]] = []
            for step in list(newest.values()):
                if step.status != "running":
                    continue
                node = run.graph.node(step.node_id)
                if node is None or node.kind not in self._runners:
                    step.status = "failed"
                    step.error = UNKNOWN_KIND
                    step.error_code = ""
                    step.ended_at = now
                    dirty[(step.node_id, step.attempt)] = step
                    new_waits += [
                        replace(wait, answered_at=now, answer="closed", by="flowly")
                        for wait in waits
                        if wait.kind == "approval"
                        and wait.node_id == step.node_id
                        and wait.answered_at is None
                    ]
                    continue
                how = "run" if step.started_at is None else "reattach"
                follow.append((step.node_id, step.attempt, how))

            await self._advance(live, run, newest, dirty, new_waits, was=run.status, kind="run", opened=opened)
            for node_id, attempt, how in follow:
                self._spawn(live, node_id, self._step_task(run_id, node_id, attempt, how=how))
