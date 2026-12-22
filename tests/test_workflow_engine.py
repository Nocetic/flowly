"""The workflow engine: runs start, walk, wait, answer, retry, stop and resume."""

from __future__ import annotations

import asyncio
import sqlite3
import time
from collections.abc import Callable
from dataclasses import replace
from itertools import count
from pathlib import Path
from typing import Any

import pytest

from flowly.workflows import engine as engine_module
from flowly.workflows import store as store_module
from flowly.workflows.engine import (
    INTERRUPTED_CHOICES,
    SKIPPED_STILL_GOING,
    SKIPPED_TOO_MANY,
    UNKNOWN_KIND,
    EngineError,
    WorkflowEngine,
    upstream_outputs,
)
from flowly.workflows.models import (
    MAX_OUTPUT_CHARS,
    MAX_RUNS_AT_ONCE,
    MAX_STEPS_AT_ONCE,
    OUTPUT_PREVIEW_CHARS,
    Run,
    Step,
    StepOutput,
    Wait,
    Workflow,
    parse_graph,
    run_view,
)
from flowly.workflows.runners.ask import AskRunner
from flowly.workflows.runners.base import StepContext, StepFailed
from flowly.workflows.store import StoreError, WorkflowStore

FAST = (0.01, 0.02, 0.03)


# ── building flows ──────────────────────────────────────────────────


def flow_graph(*wires: str, kinds: dict[str, str] | None = None, configs: dict[str, dict] | None = None) -> dict:
    """A wire graph from ``"a>b"`` / ``"b.yes>c"``; ids starting with ``w`` are ``when`` nodes."""
    kinds = kinds or {}
    configs = configs or {}
    order: list[str] = []
    edges: list[dict[str, str]] = []

    def see(node_id: str) -> None:
        if node_id not in order:
            order.append(node_id)

    for wire in wires:
        if ">" not in wire:
            see(wire)
            continue
        left, target = wire.split(">")
        source, _, port = left.partition(".")
        see(source)
        see(target)
        edges.append({"id": f"e{len(edges) + 1}", "from": source, "port": port or "out", "to": target})
    nodes = [
        {
            "id": node_id,
            "ref": node_id,
            "kind": kinds.get(node_id, "when" if node_id.startswith("w") else "agent"),
            "name": "" if node_id.startswith("w") else f"Step {node_id}",
            "config": configs.get(node_id, {}),
        }
        for node_id in order
    ]
    return {"formatVersion": 1, "nodes": nodes, "edges": edges, "marks": []}


def save_flow(store: WorkflowStore, graph: dict, *, flow_id: str = "wf1", state: str = "on") -> Workflow:
    return store.put_workflow(
        Workflow(
            id=flow_id,
            name="Morning mail",
            state=state,
            graph=parse_graph(graph),
            revision=0,
            created_at=0.0,
            updated_at=0.0,
        ),
        base_revision=None,
        by="owner",
    )


# ── fake runners ────────────────────────────────────────────────────


class FakeRunner:
    """A runner driven by a script per node id.

    Each call to ``run`` takes the next action for that node: a ``StepOutput``
    is returned, a ``StepFailed`` raised, ``"block"`` waits on the node's gate
    and then returns ``"<node> said"``, any other exception is raised, a
    callable is awaited with the context. With no script left, the node
    returns ``"<node> said"``.
    """

    def __init__(self, script: dict[str, list[Any]] | None = None) -> None:
        self.script = {key: list(value) for key, value in (script or {}).items()}
        self.calls: list[StepContext] = []
        self.stops: list[Step] = []
        self.reattached: list[tuple[StepContext, Step]] = []
        self.reattach_result: dict[str, Any] = {}
        self.gates: dict[str, asyncio.Event] = {}
        self.ties: dict[str, dict[str, Any]] = {}
        self.running = 0
        self.most_at_once = 0

    def gate(self, node_id: str) -> asyncio.Event:
        return self.gates.setdefault(node_id, asyncio.Event())

    def called(self, node_id: str) -> list[StepContext]:
        return [ctx for ctx in self.calls if ctx.node.id == node_id]

    async def run(self, ctx: StepContext) -> StepOutput:
        self.calls.append(ctx)
        self.running += 1
        self.most_at_once = max(self.most_at_once, self.running)
        try:
            if ctx.node.id in self.ties:
                await ctx.tie(self.ties[ctx.node.id])
            queue = self.script.get(ctx.node.id) or []
            action = queue.pop(0) if queue else None
            if action is None:
                return StepOutput(text=f"{ctx.node.id} said")
            if action == "block":
                await self.gate(ctx.node.id).wait()
                return StepOutput(text=f"{ctx.node.id} said")
            if isinstance(action, StepOutput):
                return action
            if isinstance(action, BaseException):
                raise action
            return await action(ctx)
        finally:
            self.running -= 1

    async def stop(self, step: Step) -> None:
        self.stops.append(step)

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        self.reattached.append((ctx, step))
        result = self.reattach_result.get(ctx.node.id)
        if isinstance(result, BaseException):
            raise result
        if result == "block":
            await self.gate(ctx.node.id).wait()
            return StepOutput(text=f"{ctx.node.id} came back")
        return result


class Recorder:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.notices: list[tuple[str, Run, Wait | None]] = []

    async def on_event(self, event: dict[str, Any]) -> None:
        self.events.append(event)

    async def notify(self, kind: str, run: Run, wait: Wait | None) -> None:
        self.notices.append((kind, run, wait))


@pytest.fixture
def store(tmp_path: Path) -> WorkflowStore:
    return WorkflowStore(tmp_path / "workflows" / "workflows.sqlite3")


class Clock:
    def __init__(self) -> None:
        self.now = 1_800_000_000.0

    def __call__(self) -> float:
        return self.now


def make_engine(
    store: WorkflowStore,
    runner: FakeRunner,
    recorder: Recorder | None = None,
    *,
    tmp_path: Path | None = None,
    **kwargs: Any,
) -> WorkflowEngine:
    recorder = recorder or Recorder()
    ids = count(1)
    runners = {"agent": runner, "check": runner, "code": runner, "send": runner}
    runners["ask"] = AskRunner(new_id=lambda: f"wait{next(ids)}", now=kwargs.get("now", time.time))
    kwargs.setdefault("backoff", FAST)
    return WorkflowEngine(
        store,
        runners,
        on_event=recorder.on_event,
        notify=recorder.notify,
        **kwargs,
    )


async def until(check: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while not check():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("timed out waiting for the engine")
        await asyncio.sleep(0.005)


def status_of(engine: WorkflowEngine, run_id: str) -> str:
    snapshot = engine.run_snapshot(run_id)
    assert snapshot is not None
    return snapshot[0].status


def latest(engine: WorkflowEngine, run_id: str) -> dict[str, Step]:
    snapshot = engine.run_snapshot(run_id)
    assert snapshot is not None
    newest: dict[str, Step] = {}
    for step in snapshot[1]:
        if step.node_id not in newest or step.attempt > newest[step.node_id].attempt:
            newest[step.node_id] = step
    return newest


def open_waits(engine: WorkflowEngine, run_id: str) -> list[Wait]:
    snapshot = engine.run_snapshot(run_id)
    assert snapshot is not None
    return [wait for wait in snapshot[2] if wait.answered_at is None]


async def finished(engine: WorkflowEngine, run_id: str) -> str:
    await until(lambda: status_of(engine, run_id) in ("done", "failed", "stopped"))
    return status_of(engine, run_id)


def step_tasks() -> list[asyncio.Task]:
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name().startswith("workflow-step:") and not task.done()
    ]


MANUAL = {"kind": "manual", "by": "owner"}


# ── a run, start to end ─────────────────────────────────────────────


async def test_a_line_runs_to_done_and_every_step_is_recorded(store, tmp_path):
    save_flow(store, flow_graph("w>a", "a>b"))
    runner = FakeRunner({"a": [StepOutput(text="mail read", fields={"urgent": True})]})
    engine = make_engine(store, runner)

    run = await engine.start_run("wf1", trigger=MANUAL)
    assert run.fired == "w"
    assert await finished(engine, run.id) == "done"

    steps = latest(engine, run.id)
    assert {node: step.status for node, step in steps.items()} == {"w": "done", "a": "done", "b": "done"}
    assert steps["a"].output.text == "mail read"
    assert steps["a"].started_at is not None and steps["a"].ended_at is not None
    assert steps["b"].input["a"]["nodeId"] == "a"
    (b_ctx,) = runner.called("b")
    assert b_ctx.inputs["a"].fields == {"urgent": True}
    assert b_ctx.session_key == f"desktop:profile-flow:{run.id}:b"
    assert b_ctx.idempotency_key == f"wf-{run.id}-b-1"
    assert b_ctx.trial is False
    snapshot = engine.run_snapshot(run.id)
    assert snapshot[0].ended_at is not None and snapshot[0].error == ""
    await engine.shutdown()


async def test_inputs_are_every_done_ancestor_with_their_labels(store):
    save_flow(store, flow_graph("w>a", "a>b", "b>c"))
    runner = FakeRunner()
    engine = make_engine(store, runner)

    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    (c_ctx,) = runner.called("c")
    assert sorted(c_ctx.inputs) == ["a", "b"]
    assert c_ctx.inputs["a"].text == "a said"

    snapshot = engine.run_snapshot(run.id)
    inputs, labels = upstream_outputs(snapshot[0].graph, latest(engine, run.id), "c")
    assert list(inputs) == ["a", "b"]
    assert labels == {"a": "Step a", "b": "Step b"}
    await engine.shutdown()


async def test_a_trial_run_tells_the_runner(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner()
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", mode="trial", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert runner.called("a")[0].trial is True
    assert engine.run_snapshot(run.id)[0].mode == "trial"
    await engine.shutdown()


async def test_the_branch_not_taken_is_recorded_as_skipped(store):
    graph = flow_graph("w>chk", "chk.yes>y", "chk.no>n", "n>m", kinds={"chk": "check"})
    save_flow(store, graph)
    runner = FakeRunner({"chk": [StepOutput(text="yes", port="yes")]})
    engine = make_engine(store, runner)

    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert steps["y"].status == "done"
    assert steps["n"].status == "skipped" and steps["m"].status == "skipped"
    assert runner.called("n") == [] and runner.called("m") == []
    await engine.shutdown()


async def test_steps_of_one_run_respect_the_limit(store):
    wires = [f"w>s{i}" for i in range(MAX_STEPS_AT_ONCE + 2)]
    save_flow(store, flow_graph(*wires))
    runner = FakeRunner({f"s{i}": ["block"] for i in range(MAX_STEPS_AT_ONCE + 2)})
    engine = make_engine(store, runner)

    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == MAX_STEPS_AT_ONCE)
    await asyncio.sleep(0.05)
    assert runner.running == MAX_STEPS_AT_ONCE
    for gate_id in range(MAX_STEPS_AT_ONCE + 2):
        runner.gate(f"s{gate_id}").set()
    assert await finished(engine, run.id) == "done"
    assert runner.most_at_once == MAX_STEPS_AT_ONCE
    assert len(runner.calls) == MAX_STEPS_AT_ONCE + 2
    await engine.shutdown()


async def test_an_unknown_kind_fails_that_step_and_the_rest_finishes(store):
    save_flow(store, flow_graph("w>holo", "holo>after", "w>a", kinds={"holo": "hologram"}))
    runner = FakeRunner()
    engine = make_engine(store, runner)

    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    steps = latest(engine, run.id)
    assert steps["holo"].status == "failed"
    assert steps["holo"].error == UNKNOWN_KIND
    assert steps["after"].status == "pending"
    assert steps["a"].status == "done"
    assert "Step holo" in engine.run_snapshot(run.id)[0].error
    await engine.shutdown()


async def test_an_unexpected_runner_error_fails_the_step_with_a_sentence(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": [RuntimeError("socket went away")]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    error = latest(engine, run.id)["a"].error
    assert "socket went away" in error and error.endswith(".")
    await engine.shutdown()


# ── asking the owner ────────────────────────────────────────────────


def ask_flow() -> dict:
    return flow_graph(
        "w>a",
        "a>ok",
        "ok.send>s",
        "ok.skip>k",
        kinds={"ok": "ask"},
        configs={"ok": {"question": "Send {{a}}?", "choices": [{"id": "send"}, {"id": "skip"}]}},
    )


async def test_an_ask_step_waits_and_an_answer_moves_the_run_down_that_port(store):
    save_flow(store, ask_flow())
    runner = FakeRunner()
    recorder = Recorder()
    engine = make_engine(store, runner, recorder)

    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)
    assert wait.kind == "ask" and wait.question == "Send a said?"
    assert [choice["id"] for choice in wait.choices] == ["send", "skip"]
    assert latest(engine, run.id)["ok"].status == "waiting"
    waiting = [notice for notice in recorder.notices if notice[0] == "waiting"]
    assert len(waiting) == 1 and waiting[0][2].id == wait.id
    assert recorder.events[-1]["run"]["waits"][0]["id"] == wait.id

    answered = await engine.answer(wait.id, choice="send", text="go ahead", by="phone")
    assert answered.id == run.id
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert steps["ok"].output.port == "send" and steps["ok"].output.text == "go ahead"
    assert steps["s"].status == "done" and steps["k"].status == "skipped"
    assert open_waits(engine, run.id) == []
    saved_wait = next(item for item in engine.run_snapshot(run.id)[2] if item.id == wait.id)
    assert saved_wait.answer == "send" and saved_wait.by == "phone"
    await engine.shutdown()


async def test_two_answers_at_once_move_the_run_once(store):
    save_flow(store, ask_flow())
    runner = FakeRunner()
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)

    results = await asyncio.gather(
        engine.answer(wait.id, choice="send", by="desktop"),
        engine.answer(wait.id, choice="skip", by="phone"),
        return_exceptions=True,
    )
    errors = [item for item in results if isinstance(item, EngineError)]
    runs = [item for item in results if isinstance(item, Run)]
    assert len(errors) == 1 and errors[0].code == "ALREADY_ANSWERED"
    assert len(runs) == 1
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert steps["ok"].attempt == 1 and steps["ok"].output.port == "send"
    assert len(runner.called("s")) == 1 and runner.called("k") == []

    with pytest.raises(EngineError) as again:
        await engine.answer(wait.id, choice="send")
    assert again.value.code == "ALREADY_ANSWERED"
    await engine.shutdown()


async def test_answer_refuses_unknown_waits_and_choices(store):
    save_flow(store, ask_flow())
    engine = make_engine(store, FakeRunner())
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)

    with pytest.raises(EngineError) as unknown:
        await engine.answer("nope", choice="send")
    assert unknown.value.code == "NOT_FOUND"
    with pytest.raises(EngineError) as bad_choice:
        await engine.answer(wait.id, choice="maybe")
    assert bad_choice.value.code == "NOT_FOUND"
    assert open_waits(engine, run.id)[0].id == wait.id
    await engine.shutdown()


async def test_a_run_keeps_its_graph_when_the_flow_is_edited_or_deleted(store):
    saved = save_flow(store, ask_flow())
    runner = FakeRunner()
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)

    store.put_workflow(replace(saved, graph=parse_graph(flow_graph("w>z"))), base_revision=1, by="owner")
    assert store.delete_workflow("wf1")

    await engine.answer(wait.id, choice="send")
    assert await finished(engine, run.id) == "done"
    assert latest(engine, run.id)["s"].status == "done"
    assert runner.called("z") == []

    # The flow is gone, yet its run can still be run again from a step.
    await engine.retry(run.id, "s")
    assert await finished(engine, run.id) == "done"
    assert latest(engine, run.id)["s"].attempt == 2
    assert runner.called("z") == []
    await engine.shutdown()


# ── failing and trying again ────────────────────────────────────────


async def test_a_retryable_failure_is_tried_again_and_then_fails(store):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 2}}))
    runner = FakeRunner({"a": [StepFailed("provider busy", retryable=True)] * 3})
    engine = make_engine(store, runner)

    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    attempts = [step for step in engine.run_snapshot(run.id)[1] if step.node_id == "a"]
    assert [step.attempt for step in attempts] == [1, 2, 3]
    assert all(step.status == "failed" for step in attempts)
    assert attempts[-1].error == "provider busy"
    assert [ctx.idempotency_key for ctx in runner.called("a")] == [
        f"wf-{run.id}-a-1",
        f"wf-{run.id}-a-2",
        f"wf-{run.id}-a-3",
    ]
    assert "provider busy" in engine.run_snapshot(run.id)[0].error
    await engine.shutdown()


async def test_a_retry_that_passes_finishes_the_run(store):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 3}}))
    runner = FakeRunner({"a": [StepFailed("timeout", retryable=True), StepOutput(text="fine")]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert latest(engine, run.id)["a"].attempt == 2
    assert latest(engine, run.id)["a"].output.text == "fine"
    await engine.shutdown()


async def test_a_failure_that_cannot_pass_is_not_tried_again(store):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 3}}))
    runner = FakeRunner({"a": [StepFailed("no such agent")]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    assert len(runner.called("a")) == 1
    await engine.shutdown()


async def test_retries_are_capped_at_three(store):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 50}}))
    runner = FakeRunner({"a": [StepFailed("network", retryable=True)] * 10})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    assert len(runner.called("a")) == 4
    await engine.shutdown()


async def test_a_pending_backoff_is_cancelled_by_stop(store):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 1}}))
    runner = FakeRunner({"a": [StepFailed("network", retryable=True)]})
    engine = make_engine(store, runner, backoff=(30,))
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: latest(engine, run.id)["a"].attempt == 2)
    assert latest(engine, run.id)["a"].status == "running"

    stopped = await asyncio.wait_for(engine.stop_run(run.id), timeout=2)
    assert stopped.status == "stopped"
    assert latest(engine, run.id)["a"].status == "stopped"
    assert len(runner.called("a")) == 1
    assert step_tasks() == []
    await engine.shutdown()


async def test_retry_from_a_step_reuses_earlier_outputs(store):
    save_flow(store, flow_graph("w>a", "a>b", "b>c"))
    runner = FakeRunner({"b": [StepFailed("mailbox locked")]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    assert latest(engine, run.id)["c"].status == "pending"

    again = await engine.retry(run.id, "b")
    assert again.status == "running"
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert steps["b"].attempt == 2 and steps["b"].status == "done"
    assert steps["c"].attempt == 1 and steps["c"].status == "done"
    assert len(runner.called("a")) == 1
    assert runner.called("b")[-1].inputs["a"].text == "a said"

    await engine.retry(run.id, "a")
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert (steps["a"].attempt, steps["b"].attempt, steps["c"].attempt) == (2, 3, 2)
    assert engine.run_snapshot(run.id)[0].error == ""
    await engine.shutdown()


# ── one step, or from a step ────────────────────────────────────────


async def test_one_step_runs_alone_with_what_the_last_run_gave_before_it(store):
    save_flow(store, flow_graph("w>a", "a>b", "b>c"))
    runner = FakeRunner({"a": [StepOutput(text="the mail")]})
    engine = make_engine(store, runner)
    first = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, first.id) == "done"

    run = await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert run.id != first.id
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert (steps["a"].status, steps["b"].status, steps["c"].status) == ("done", "done", "skipped")
    assert steps["a"].output.text == "the mail"
    assert len(runner.called("a")) == 1 and len(runner.called("c")) == 1
    assert runner.called("b")[-1].inputs["a"].text == "the mail"
    held = engine.run_snapshot(run.id)[0]
    assert held.trigger == {**MANUAL, "from": "b", "only": True, "reused": first.id}
    await engine.shutdown()


async def test_a_run_from_a_step_goes_on_to_the_end_of_the_flow_as_it_is_now(store):
    save_flow(store, flow_graph("w>a", "a>b", "b>c"))
    runner = FakeRunner()
    engine = make_engine(store, runner)
    first = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, first.id) == "done"
    wf = store.get_workflow("wf1")
    store.put_workflow(replace(wf, graph=parse_graph(flow_graph("w>a", "a>b", "b>c", "c>d"))),
                       base_revision=wf.revision, by="owner")

    run = await engine.start_at("wf1", "b", only=False, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert [steps[n].status for n in "abcd"] == ["done"] * 4
    assert (len(runner.called("a")), len(runner.called("b")), len(runner.called("d"))) == (1, 2, 1)
    assert runner.called("d")[-1].inputs["a"].text == "a said"
    await engine.shutdown()


async def test_steps_beside_the_one_run_are_left_out_and_steps_it_reads_are_kept(store):
    save_flow(store, flow_graph("w>a", "w>x", "w>b", "a>c", "b>c"))
    runner = FakeRunner()
    engine = make_engine(store, runner)
    first = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, first.id) == "done"

    run = await engine.start_at("wf1", "c", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert steps["x"].status == "skipped" and len(runner.called("x")) == 1
    assert set(runner.called("c")[-1].inputs) == {"a", "b"}
    await engine.shutdown()


async def test_a_step_on_the_branch_not_taken_last_time_is_kept_skipped(store):
    save_flow(store, flow_graph("w>k", "k.yes>a", "k.no>b", "a>c", "b>c", kinds={"k": "check"}))
    runner = FakeRunner({"k": [StepOutput(text="yes", port="yes")]})
    engine = make_engine(store, runner)
    first = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, first.id) == "done"

    run = await engine.start_at("wf1", "c", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert (steps["a"].status, steps["b"].status, steps["c"].status) == ("done", "skipped", "done")
    await engine.shutdown()


async def test_the_newest_run_that_has_every_result_is_the_one_used(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    runner = FakeRunner({"a": [StepOutput(text="good"), StepFailed("mailbox locked")]})
    engine = make_engine(store, runner)
    good = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, good.id) == "done"
    bad = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, bad.id) == "failed"

    run = await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert runner.called("b")[-1].inputs["a"].text == "good"
    assert engine.run_snapshot(run.id)[0].trigger["reused"] == good.id
    await engine.shutdown()


async def test_a_live_run_from_a_step_never_uses_what_a_trial_gave(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    runner = FakeRunner({"a": [StepOutput(text="live text"), StepOutput(text="trial text")]})
    engine = make_engine(store, runner)
    live = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, live.id) == "done"
    trial = await engine.start_run("wf1", trigger=MANUAL, mode="trial")
    assert await finished(engine, trial.id) == "done"

    # A trial sends nothing, so it may use either.
    again = await engine.start_at("wf1", "b", only=True, mode="trial", trigger=MANUAL)
    assert await finished(engine, again.id) == "done"
    assert engine.run_snapshot(again.id)[0].trigger["reused"] == trial.id
    run = await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert runner.called("b")[-1].inputs["a"].text == "live text"
    assert engine.run_snapshot(run.id)[0].trigger["reused"] == live.id
    await engine.shutdown()


async def test_with_only_a_trial_behind_it_a_live_run_from_a_step_is_refused(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    engine = make_engine(store, FakeRunner())
    trial = await engine.start_run("wf1", trigger=MANUAL, mode="trial")
    assert await finished(engine, trial.id) == "done"
    with pytest.raises(EngineError) as refused:
        await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert refused.value.code == "NO_EARLIER_RESULT"
    await engine.shutdown()


async def test_a_step_the_last_run_did_not_reach_uses_the_run_that_did(store):
    save_flow(store, flow_graph("w>k", "k.yes>a", "k.no>b", kinds={"k": "check"}))
    runner = FakeRunner({"k": [StepOutput(text="no", port="no"), StepOutput(text="yes", port="yes")]})
    engine = make_engine(store, runner)
    went_no = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, went_no.id) == "done"
    went_yes = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, went_yes.id) == "done"

    run = await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert latest(engine, run.id)["b"].status == "done"
    assert engine.run_snapshot(run.id)[0].trigger["reused"] == went_no.id
    await engine.shutdown()


async def test_a_step_no_run_reached_is_refused_saying_so(store):
    save_flow(store, flow_graph("w>k", "k.yes>a", "k.no>b", kinds={"k": "check"}))
    runner = FakeRunner({"k": [StepOutput(text="yes", port="yes")]})
    engine = make_engine(store, runner)
    first = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, first.id) == "done"
    with pytest.raises(EngineError) as refused:
        await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert refused.value.code == "NO_EARLIER_RESULT"
    assert "did not reach" in refused.value.message
    await engine.shutdown()


async def test_a_step_right_after_a_start_by_hand_needs_no_earlier_run(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    runner = FakeRunner()
    engine = make_engine(store, runner)
    run = await engine.start_at("wf1", "a", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert (steps["a"].status, steps["b"].status) == ("done", "skipped")
    assert "reused" not in engine.run_snapshot(run.id)[0].trigger
    await engine.shutdown()


async def test_a_run_from_a_step_keeps_what_an_event_start_gave(store):
    save_flow(store, flow_graph("w>a", "a>b", configs={"w": {"event": {"kind": "webhook"}}}))
    runner = FakeRunner()
    engine = make_engine(store, runner)
    first = await engine.start_run("wf1", trigger=MANUAL, values=StepOutput(text="order 7", fields={"n": 7}))
    assert await finished(engine, first.id) == "done"

    run = await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert latest(engine, run.id)["w"].output.fields == {"n": 7}
    assert runner.called("b")[-1].inputs["w"].text == "order 7"
    await engine.shutdown()


async def test_running_from_a_step_is_refused_plainly(store):
    save_flow(store, flow_graph("w>a", "a>b", "lone"))
    runner = FakeRunner({"a": ["block"]})
    engine = make_engine(store, runner)
    for node_id, code in (("b", "NO_EARLIER_RESULT"), ("w", "NOT_RUNNABLE"), ("zz", "NOT_FOUND"),
                          ("lone", "NOT_RUNNABLE")):
        with pytest.raises(EngineError) as refused:
            await engine.start_at("wf1", node_id, only=True, trigger=MANUAL)
        assert refused.value.code == code, node_id
    with pytest.raises(EngineError) as refused:
        await engine.start_at("wf1", "a", only=True, mode="dry", trigger=MANUAL)
    assert refused.value.code == "NOT_RUNNABLE"
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1)
    with pytest.raises(EngineError) as refused:
        await engine.start_at("wf1", "a", only=True, trigger=MANUAL)
    assert refused.value.code == "BUSY"
    runner.gate("a").set()
    assert await finished(engine, run.id) == "done"
    wf = store.get_workflow("wf1")
    store.put_workflow(replace(wf, graph=parse_graph(flow_graph("w>n", "n>a", "a>b"))),
                       base_revision=wf.revision, by="owner")
    with pytest.raises(EngineError) as refused:
        await engine.start_at("wf1", "b", only=True, trigger=MANUAL)
    assert refused.value.code == "NO_EARLIER_RESULT"
    assert "Step n" in refused.value.message
    await engine.shutdown()


async def test_retry_refusals(store):
    save_flow(store, flow_graph("w>a", "w>b"))
    runner = FakeRunner({"a": ["block"]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: latest(engine, run.id)["b"].status == "done")

    for run_id, node_id, code in (
        ("nope", "a", "NOT_FOUND"),
        (run.id, "zz", "NOT_FOUND"),
        (run.id, "b", "BUSY"),
    ):
        with pytest.raises(EngineError) as refused:
            await engine.retry(run_id, node_id)
        assert refused.value.code == code
    runner.gate("a").set()
    assert await finished(engine, run.id) == "done"
    await engine.shutdown()


# ── stopping ────────────────────────────────────────────────────────


async def test_stop_stops_running_steps_and_the_run(store):
    save_flow(store, flow_graph("w>a", "w>b", "a>c"))
    runner = FakeRunner({"a": ["block"], "b": ["block"]})
    runner.ties = {"a": {"profile": "mira", "turnRunId": "t-a"}, "b": {"profile": "mira", "turnRunId": "t-b"}}
    recorder = Recorder()
    engine = make_engine(store, runner, recorder)

    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 2)
    await until(lambda: latest(engine, run.id)["b"].tie.get("turnRunId") == "t-b")
    assert latest(engine, run.id)["a"].tie == {"profile": "mira", "turnRunId": "t-a"}

    stopped = await engine.stop_run(run.id)
    assert stopped.status == "stopped" and stopped.ended_at is not None
    steps = latest(engine, run.id)
    assert steps["a"].status == "stopped" and steps["b"].status == "stopped"
    assert steps["c"].status == "pending"
    assert sorted(step.tie["turnRunId"] for step in runner.stops) == ["t-a", "t-b"]
    assert step_tasks() == []
    assert recorder.events[-1]["run"]["status"] == "stopped"
    assert (await engine.stop_run(run.id)).status == "stopped"
    with pytest.raises(EngineError) as unknown:
        await engine.stop_run("nope")
    assert unknown.value.code == "NOT_FOUND"
    await engine.shutdown()


async def test_stop_closes_an_open_question(store):
    save_flow(store, ask_flow())
    engine = make_engine(store, FakeRunner())
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)
    await engine.stop_run(run.id)
    assert open_waits(engine, run.id) == []
    assert latest(engine, run.id)["ok"].status == "stopped"
    with pytest.raises(EngineError) as late:
        await engine.answer(wait.id, choice="send")
    assert late.value.code == "ALREADY_ANSWERED"
    await engine.shutdown()


class SlowStopRunner(FakeRunner):
    """A runner whose ``stop`` waits on a gate (an agent slow to abort its turn)."""

    def __init__(self, script: dict[str, list[Any]] | None = None) -> None:
        super().__init__(script)
        self.stop_gate = asyncio.Event()
        self.stopping: list[str] = []
        self.hang = False

    async def stop(self, step: Step) -> None:
        self.stopping.append(step.node_id)
        if self.hang:
            await asyncio.Event().wait()
        await self.stop_gate.wait()
        self.stops.append(step)


def mixed_flow() -> dict:
    """A running agent step beside an ask that waits."""
    return flow_graph(
        "w>a",
        "w>ok",
        "ok.send>s",
        kinds={"ok": "ask"},
        configs={"ok": {"question": "Send?", "choices": [{"id": "send"}, {"id": "skip"}]}},
    )


async def test_a_slow_stop_on_the_agent_does_not_hold_the_run(store):
    save_flow(store, mixed_flow())
    runner = SlowStopRunner({"a": ["block"]})
    recorder = Recorder()
    engine = make_engine(store, runner, recorder)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1 and status_of(engine, run.id) == "running")
    await until(lambda: len(open_waits(engine, run.id)) == 1)
    (wait,) = open_waits(engine, run.id)

    stopping = asyncio.create_task(engine.stop_run(run.id))
    await until(lambda: runner.stopping == ["a"])
    # Saved and told before the agent is asked to stop.
    assert status_of(engine, run.id) == "stopped"
    assert latest(engine, run.id)["a"].status == "stopped"
    assert recorder.events[-1]["run"]["status"] == "stopped"
    # Nothing that takes the run's lock waits on the agent.
    with pytest.raises(EngineError) as late:
        await asyncio.wait_for(engine.answer(wait.id, choice="send"), 1)
    assert late.value.code == "ALREADY_ANSWERED"
    again = await asyncio.wait_for(engine.stop_run(run.id), 1)
    assert again.status == "stopped"
    with pytest.raises(EngineError) as busy:
        await asyncio.wait_for(engine.retry(run.id, "a"), 1)
    assert busy.value.code == "BUSY"
    assert not stopping.done()

    runner.stop_gate.set()
    stopped = await asyncio.wait_for(stopping, 2)
    assert stopped.status == "stopped"
    assert [step.node_id for step in runner.stops] == ["a"]
    assert step_tasks() == []
    await engine.shutdown()


async def test_running_steps_are_stopped_on_their_agents_at_once(store):
    save_flow(store, flow_graph("w>a", "w>b"))
    runner = SlowStopRunner({"a": ["block"], "b": ["block"]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 2)

    stopping = asyncio.create_task(engine.stop_run(run.id))
    await until(lambda: sorted(runner.stopping) == ["a", "b"])
    runner.stop_gate.set()
    await asyncio.wait_for(stopping, 2)
    assert step_tasks() == []
    await engine.shutdown()


async def test_a_stop_that_never_answers_is_given_up_and_leaves_no_task(store, monkeypatch):
    monkeypatch.setattr(engine_module, "STOP_TIMEOUT_SECONDS", 0.05)
    save_flow(store, flow_graph("w>a", "w>b"))
    runner = SlowStopRunner({"a": ["block"], "b": ["block"]})
    runner.hang = True
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 2)

    stopped = await asyncio.wait_for(engine.stop_run(run.id), 2)
    assert stopped.status == "stopped"
    assert sorted(runner.stopping) == ["a", "b"]
    assert step_tasks() == []
    await engine.shutdown()


async def test_a_stop_cut_short_still_stops_its_steps(store):
    save_flow(store, flow_graph("w>a"))
    runner = SlowStopRunner({"a": ["block"]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1)

    caller = asyncio.create_task(engine.stop_run(run.id))
    await until(lambda: runner.stopping == ["a"])
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert status_of(engine, run.id) == "stopped"
    runner.stop_gate.set()
    await until(lambda: step_tasks() == [])
    assert [step.node_id for step in runner.stops] == ["a"]
    await engine.shutdown()


async def test_shutdown_waits_for_a_stop_in_progress(store):
    save_flow(store, flow_graph("w>a"))
    runner = SlowStopRunner({"a": ["block"]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1)

    caller = asyncio.create_task(engine.stop_run(run.id))
    await until(lambda: runner.stopping == ["a"])
    closing = asyncio.create_task(engine.shutdown())
    await asyncio.sleep(0.02)
    assert not closing.done()
    runner.stop_gate.set()
    await asyncio.wait_for(closing, 2)
    await asyncio.wait_for(caller, 2)
    assert [step.node_id for step in runner.stops] == ["a"]
    assert step_tasks() == []


# ── restart ─────────────────────────────────────────────────────────


async def test_shutdown_keeps_running_steps_tied_for_resume(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": ["block"]})
    runner.ties = {"a": {"profile": "mira", "codeRunId": "c1"}}
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: latest(engine, run.id)["a"].tie.get("codeRunId") == "c1")

    await engine.shutdown()
    assert step_tasks() == []
    assert runner.stops == []
    assert latest(engine, run.id)["a"].status == "running"
    assert status_of(engine, run.id) == "running"


async def test_restart_leaves_a_waiting_step_waiting_and_answerable(store):
    save_flow(store, ask_flow())
    first = make_engine(store, FakeRunner())
    run = await first.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(first, run.id) == "waiting")
    await first.shutdown()

    runner = FakeRunner()
    second = make_engine(store, runner)
    await second.resume()
    assert status_of(second, run.id) == "waiting"
    (wait,) = open_waits(second, run.id)
    assert runner.reattached == []
    await second.answer(wait.id, choice="skip")
    assert await finished(second, run.id) == "done"
    assert latest(second, run.id)["k"].status == "done"
    await second.shutdown()


async def test_restart_finishes_an_answer_saved_just_before_a_crash(store):
    save_flow(store, ask_flow())
    first = make_engine(store, FakeRunner())
    run = await first.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(first, run.id) == "waiting")
    (wait,) = open_waits(first, run.id)
    await first.shutdown()
    # The answer landed, the move after it did not (a crash in between).
    assert store.answer_wait(wait.id, answer="send", text="", by="owner", at=1.0) is not None

    second = make_engine(store, FakeRunner())
    await second.resume()
    assert await finished(second, run.id) == "done"
    assert latest(second, run.id)["s"].status == "done"
    await second.shutdown()


async def cut_run(store: WorkflowStore) -> str:
    first_runner = FakeRunner({"a": ["block"]})
    first = make_engine(store, first_runner)
    run = await first.start_run("wf1", trigger=MANUAL)
    await until(lambda: first_runner.running == 1)
    await first.shutdown()
    return run.id


async def test_restart_marks_a_cut_agent_step_interrupted_and_asks(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    run_id = await cut_run(store)

    runner = FakeRunner()
    runner.reattach_result = {"a": None}
    recorder = Recorder()
    second = make_engine(store, runner, recorder)
    await second.resume()
    await until(lambda: status_of(second, run_id) == "waiting")
    assert latest(second, run_id)["a"].status == "interrupted"
    (wait,) = open_waits(second, run_id)
    assert wait.kind == "interrupted"
    assert [choice["id"] for choice in wait.choices] == ["again", "skip", "stop"]
    assert [choice["id"] for choice in INTERRUPTED_CHOICES] == ["again", "skip", "stop"]
    assert [notice[0] for notice in recorder.notices] == ["waiting"]
    assert runner.calls == []

    await second.answer(wait.id, choice="again")
    assert await finished(second, run_id) == "done"
    steps = latest(second, run_id)
    assert steps["a"].attempt == 2 and steps["a"].status == "done"
    assert runner.called("a")[0].idempotency_key == f"wf-{run_id}-a-2"
    await second.shutdown()


@pytest.mark.parametrize("kind", ["agent", "check"])
async def test_a_cut_step_that_may_be_tried_again_is_after_a_restart(store, kind):
    save_flow(store, flow_graph("w>a", "a>b", kinds={"a": kind}, configs={"a": {"retry": 1}}))
    run_id = await cut_run(store)
    runner = FakeRunner({"a": [StepOutput(text="ok", port="yes" if kind == "check" else "out")]})
    runner.reattach_result = {"a": None}
    recorder = Recorder()
    second = make_engine(store, runner, recorder)
    await second.resume()
    assert await finished(second, run_id) == "done"
    assert latest(second, run_id)["a"].attempt == 2
    assert recorder.notices == []
    await second.shutdown()


async def test_a_step_that_goes_down_with_flowly_each_time_asks_in_the_end(store):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 1}}))
    run_id = await cut_run(store)
    again = FakeRunner({"a": ["block"]})
    again.reattach_result = {"a": None}
    second = make_engine(store, again)
    await second.resume()
    await until(lambda: again.running == 1)
    await second.shutdown()
    last = FakeRunner()
    last.reattach_result = {"a": None}
    third = make_engine(store, last)
    await third.resume()
    await until(lambda: status_of(third, run_id) == "waiting")
    assert last.calls == [] and open_waits(third, run_id)[0].kind == "interrupted"
    await third.shutdown()


async def test_a_cut_send_is_never_sent_again_by_itself(store):
    save_flow(store, flow_graph("w>a", kinds={"a": "send"}, configs={"a": {"retry": 3}}))
    run_id = await cut_run(store)
    runner = FakeRunner()
    runner.reattach_result = {"a": None}
    second = make_engine(store, runner)
    await second.resume()
    await until(lambda: status_of(second, run_id) == "waiting")
    assert runner.calls == []
    await second.shutdown()


HOUR = 3600.0


async def asked(store, clock, recorder):
    save_flow(store, flow_graph("w>q", "q.approve>b", kinds={"q": "ask"}, configs={"q": {"question": "Send it?"}}))
    engine = make_engine(store, FakeRunner(), recorder, now=clock)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    return engine, run.id


async def test_a_question_nobody_answers_is_told_once_more_and_then_ends_its_run(store):
    clock, recorder = Clock(), Recorder()
    engine, run_id = await asked(store, clock, recorder)
    kinds = lambda: [notice[0] for notice in recorder.notices]  # noqa: E731
    clock.now += 11 * HOUR
    await engine.look_at_waits()
    assert kinds() == ["waiting"]
    clock.now += 1 * HOUR
    await engine.look_at_waits()
    await engine.look_at_waits()
    assert kinds() == ["waiting", "reminder"] and status_of(engine, run_id) == "waiting"
    clock.now += 12 * HOUR
    await engine.look_at_waits()
    assert status_of(engine, run_id) == "failed" and kinds()[-1] == "failed"
    step = latest(engine, run_id)["q"]
    assert (step.status, step.error_code) == ("failed", "WAIT_EXPIRED")
    assert open_waits(engine, run_id) == []
    # The flow is free, and the question can be asked again from there.
    again = await engine.retry(run_id, "q")
    await until(lambda: status_of(engine, again.id) == "waiting")
    await engine.shutdown()


async def test_a_computer_that_was_off_for_days_reminds_before_it_closes(store):
    clock, recorder = Clock(), Recorder()
    engine, run_id = await asked(store, clock, recorder)
    await engine.shutdown()
    clock.now += 72 * HOUR
    second = make_engine(store, FakeRunner(), recorder, now=clock)
    await second.resume()
    await second.look_at_waits()
    assert status_of(second, run_id) == "waiting" and recorder.notices[-1][0] == "reminder"
    (wait,) = open_waits(second, run_id)
    assert wait.closes_at() == clock.now + 12 * HOUR
    answered = await second.answer(wait.id, choice="approve")
    assert answered.status in ("running", "done")
    await second.shutdown()


async def test_a_schedule_missed_while_the_computer_slept_is_in_the_runs(store):
    clock = Clock()
    save_flow(store, flow_graph("w>a"))
    engine = make_engine(store, FakeRunner(), now=clock)
    run = await engine.missed("wf1", "w", due=clock.now - 9000)
    assert (run.status, run.error) == ("skipped", engine_module.SKIPPED_MISSED)
    assert run.trigger == {"kind": "schedule", "nodeId": "w", "dueAt": clock.now - 9000}
    # A minutely flow on a laptop that naps all day does not fill its history.
    clock.now += HOUR
    assert await engine.missed("wf1", "w", due=clock.now - 200) is None
    clock.now += 23 * HOUR
    assert await engine.missed("wf1", "w", due=clock.now - 9000) is not None
    assert await engine.missed("wf1", "gone", due=clock.now) is None
    assert await engine.missed("nope", "w", due=clock.now) is None
    await engine.shutdown()


async def test_one_run_that_cannot_be_read_holds_up_nothing(store):
    save_flow(store, flow_graph("w>a"))
    save_flow(store, flow_graph("w>a"), flow_id="wf2")
    run_id = await cut_run(store)
    with sqlite3.connect(store.path) as raw:
        raw.execute("UPDATE steps SET record_json = replace(record_json, '\"running\"', '\"levitating\"') "
                    "WHERE run_id = ?", (run_id,))
    engine = make_engine(store, FakeRunner())
    other = await engine.start_run("wf2", trigger=MANUAL)
    assert await finished(engine, other.id) == "done"
    # Its own flow is free too, and what is left of it shows nowhere.
    own = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, own.id) == "done"
    assert [run.id for run in store.list_runs("wf1")] == [own.id]
    assert store.open_run_ids() == []
    await engine.shutdown()


async def test_skipping_an_interrupted_step_skips_what_follows(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    run_id = await cut_run(store)
    runner = FakeRunner()
    second = make_engine(store, runner)
    await second.resume()
    await until(lambda: status_of(second, run_id) == "waiting")
    (wait,) = open_waits(second, run_id)
    await second.answer(wait.id, choice="skip")
    assert await finished(second, run_id) == "done"
    steps = latest(second, run_id)
    assert steps["a"].status == "skipped" and steps["b"].status == "skipped"
    await second.shutdown()


async def test_stop_from_an_interrupted_step_stops_the_run(store):
    save_flow(store, flow_graph("w>a", "a>b"))
    run_id = await cut_run(store)
    second = make_engine(store, FakeRunner())
    await second.resume()
    await until(lambda: status_of(second, run_id) == "waiting")
    (wait,) = open_waits(second, run_id)
    result = await second.answer(wait.id, choice="stop")
    assert result.status == "stopped"
    assert latest(second, run_id)["a"].status == "stopped"
    await second.shutdown()


async def test_a_reattach_that_raises_is_an_interruption(store):
    save_flow(store, flow_graph("w>a"))
    run_id = await cut_run(store)
    runner = FakeRunner()
    runner.reattach_result = {"a": RuntimeError("lost the session")}
    second = make_engine(store, runner)
    await second.resume()
    await until(lambda: status_of(second, run_id) == "waiting")
    assert latest(second, run_id)["a"].status == "interrupted"
    await second.shutdown()


async def test_restart_reattaches_a_code_step(store):
    save_flow(store, flow_graph("w>a", "a>b", kinds={"a": "code"}))
    run_id = await cut_run(store)

    runner = FakeRunner()
    runner.reattach_result = {"a": "block"}
    second = make_engine(store, runner)
    # A reattach can follow a long code run: resume must not wait for it.
    await asyncio.wait_for(second.resume(), timeout=1)
    await until(lambda: len(runner.reattached) == 1)
    ctx, step = runner.reattached[0]
    assert step.attempt == 1 and step.status == "running"
    assert ctx.idempotency_key == f"wf-{run_id}-a-1"
    assert status_of(second, run_id) == "running"

    runner.gate("a").set()
    assert await finished(second, run_id) == "done"
    steps = latest(second, run_id)
    assert steps["a"].attempt == 1 and steps["a"].output.text == "a came back"
    assert runner.called("a") == [] and len(runner.called("b")) == 1
    await second.shutdown()


async def test_a_reattach_that_fails_fails_the_step(store):
    save_flow(store, flow_graph("w>a", kinds={"a": "code"}))
    run_id = await cut_run(store)
    runner = FakeRunner()
    runner.reattach_result = {"a": StepFailed("The code session ended with an error.")}
    second = make_engine(store, runner)
    await second.resume()
    assert await finished(second, run_id) == "failed"
    assert latest(second, run_id)["a"].error == "The code session ended with an error."
    await second.shutdown()


# ── one live run a flow, four at once ───────────────────────────────


async def test_a_second_run_of_the_same_flow_is_refused_and_fire_records_a_skip(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": ["block"]})
    recorder = Recorder()
    engine = make_engine(store, runner, recorder)

    run = await engine.start_run("wf1", trigger=MANUAL)
    with pytest.raises(EngineError) as busy:
        await engine.start_run("wf1", trigger=MANUAL)
    assert busy.value.code == "BUSY"

    skipped = await engine.fire("wf1", "w")
    assert skipped is not None and skipped.id != run.id
    assert skipped.status == "skipped"
    assert skipped.error == SKIPPED_STILL_GOING == "the earlier run was still going"
    assert store.get_run(skipped.id)[0].status == "skipped"
    assert recorder.events[-1]["runId"] == skipped.id
    assert recorder.events[-1]["run"]["status"] == "skipped"

    # The same skip right after is not saved again: a minutely schedule
    # behind an open wait would push every real run out of the history.
    for _ in range(5):
        assert await engine.fire("wf1", "w") is None
    assert [r.status for r in store.list_runs("wf1", limit=10)] == ["skipped", "running"]

    runner.gate("a").set()
    assert await finished(engine, run.id) == "done"
    fired = await engine.fire("wf1", "w")
    assert fired is not None and fired.trigger == {"kind": "schedule", "nodeId": "w"}
    assert await finished(engine, fired.id) == "done"
    await engine.shutdown()


async def test_fire_only_answers_for_a_flow_that_is_on(store):
    save_flow(store, flow_graph("w>a"), state="draft")
    save_flow(store, flow_graph("w>a"), flow_id="wf2", state="paused")
    engine = make_engine(store, FakeRunner())
    assert await engine.fire("wf1", "w") is None
    assert await engine.fire("wf2", "w") is None
    assert await engine.fire("missing", "w") is None
    assert store.list_runs("wf1") == [] and store.list_runs("wf2") == []
    await engine.shutdown()


async def test_too_many_runs_at_once_is_refused(store):
    runner = FakeRunner()
    for index in range(MAX_RUNS_AT_ONCE + 1):
        save_flow(store, flow_graph("w>a"), flow_id=f"wf{index}")
    runner.script = {"a": ["block"] * (MAX_RUNS_AT_ONCE + 1)}
    engine = make_engine(store, runner)
    runs = [await engine.start_run(f"wf{index}", trigger=MANUAL) for index in range(MAX_RUNS_AT_ONCE)]
    with pytest.raises(EngineError) as refused:
        await engine.start_run(f"wf{MAX_RUNS_AT_ONCE}", trigger=MANUAL)
    assert refused.value.code == "TOO_MANY_RUNS"
    skipped = await engine.fire(f"wf{MAX_RUNS_AT_ONCE}", "w")
    assert skipped is not None and skipped.status == "skipped" and skipped.error == SKIPPED_TOO_MANY
    runner.gate("a").set()
    for run in runs:
        assert await finished(engine, run.id) == "done"
    late = await engine.start_run(f"wf{MAX_RUNS_AT_ONCE}", trigger=MANUAL)
    assert await finished(engine, late.id) == "done"
    await engine.shutdown()


async def test_runs_waiting_on_the_owner_do_not_count_against_the_limit(store):
    for index in range(MAX_RUNS_AT_ONCE + 1):
        save_flow(store, ask_flow(), flow_id=f"wf{index}")
    engine = make_engine(store, FakeRunner())
    for index in range(MAX_RUNS_AT_ONCE):
        run = await engine.start_run(f"wf{index}", trigger=MANUAL)
        await until(lambda run_id=run.id: status_of(engine, run_id) == "waiting")
    extra = await engine.start_run(f"wf{MAX_RUNS_AT_ONCE}", trigger=MANUAL)
    await until(lambda: status_of(engine, extra.id) == "waiting")
    await engine.shutdown()


async def test_start_run_refusals(store):
    save_flow(store, flow_graph("a>b"), flow_id="nowhen")
    save_flow(store, flow_graph("w>a"))
    engine = make_engine(store, FakeRunner())
    for call, code in (
        (engine.start_run("missing", trigger=MANUAL), "NOT_FOUND"),
        (engine.start_run("nowhen", trigger=MANUAL), "NOT_RUNNABLE"),
        (engine.start_run("wf1", trigger=MANUAL, fired="a"), "NOT_RUNNABLE"),
        (engine.start_run("wf1", mode="dry", trigger=MANUAL), "NOT_RUNNABLE"),
    ):
        with pytest.raises(EngineError) as refused:
            await call
        assert refused.value.code == code
    await engine.shutdown()


# ── outputs and events ──────────────────────────────────────────────


async def test_a_pruned_runs_long_output_is_deleted_with_it(store, tmp_path, monkeypatch):
    monkeypatch.setattr(store_module, "KEEP_RUNS", 1)
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": [StepOutput(text="x" * (MAX_OUTPUT_CHARS * 2))]})
    engine = make_engine(store, runner, spill_dir=tmp_path / "outputs")
    first = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, first.id) == "done"
    (spilled,) = latest(engine, first.id)["a"].output.files
    assert Path(spilled).exists()
    # The flow keeps one finished run: the third run's start prunes the first.
    for _ in range(2):
        later = await engine.start_run("wf1", trigger=MANUAL)
        assert await finished(engine, later.id) == "done"
    assert store.get_run(first.id) is None
    assert not Path(spilled).exists()
    await engine.shutdown()


async def test_a_deleted_flows_runs_and_their_outputs_go_with_it(store, tmp_path):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": [StepOutput(text="x" * (MAX_OUTPUT_CHARS * 2))]})
    engine = make_engine(store, runner, spill_dir=tmp_path / "outputs")
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    (spilled,) = latest(engine, run.id)["a"].output.files
    assert store.delete_workflow("wf1")
    engine.forget_flow("wf1")
    assert store.get_run(run.id) is None
    assert not Path(spilled).exists()
    await engine.shutdown()


async def test_resume_drops_outputs_and_runs_nothing_holds_any_more(store, tmp_path):
    save_flow(store, flow_graph("w>a"))
    save_flow(store, flow_graph("w>a"), flow_id="wf2")
    runner = FakeRunner({"a": [StepOutput(text="x" * (MAX_OUTPUT_CHARS * 2)), StepOutput(text="y" * (MAX_OUTPUT_CHARS * 2))]})
    engine = make_engine(store, runner, spill_dir=tmp_path / "outputs")
    kept = await engine.start_run("wf1", trigger=MANUAL)
    gone = await engine.start_run("wf2", trigger=MANUAL)
    for run in (kept, gone):
        assert await finished(engine, run.id) == "done"
    await engine.shutdown()
    (kept_file,) = latest(engine, kept.id)["a"].output.files
    (gone_file,) = latest(engine, gone.id)["a"].output.files
    stray = tmp_path / "outputs" / "0123456789abcdef0123456789abcdef-a-1.txt"
    stray.write_text("left behind")
    assert store.delete_workflow("wf2")  # an older Flowly kept a deleted flow's runs

    again = make_engine(store, FakeRunner(), spill_dir=tmp_path / "outputs")
    await again.resume()
    assert Path(kept_file).exists() and store.get_run(kept.id) is not None
    assert not Path(gone_file).exists() and store.get_run(gone.id) is None
    assert not stray.exists()
    await again.shutdown()


async def test_a_large_output_is_capped_in_the_record(store, tmp_path):
    save_flow(store, flow_graph("w>a", "a>b"))
    long_text = "x" * (MAX_OUTPUT_CHARS * 2)
    runner = FakeRunner({"a": [StepOutput(text=long_text)]})
    recorder = Recorder()
    engine = make_engine(store, runner, recorder, spill_dir=tmp_path / "outputs")
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"

    output = latest(engine, run.id)["a"].output
    assert len(output.text) < MAX_OUTPUT_CHARS + 300
    (spilled,) = output.files
    assert Path(spilled).parent == tmp_path / "outputs"
    assert Path(spilled).read_text() == long_text
    assert runner.called("b")[0].inputs["a"].files == [spilled]
    rows = {row["nodeId"]: row for row in recorder.events[-1]["run"]["steps"]}
    assert len(rows["a"]["preview"]) == OUTPUT_PREVIEW_CHARS
    await engine.shutdown()


async def test_an_output_that_cannot_be_kept_fails_the_step(store, monkeypatch):
    save_flow(store, flow_graph("w>a"))

    def broken(*_args: Any, **_kwargs: Any) -> StepOutput:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(engine_module, "cap_output", broken)
    engine = make_engine(store, FakeRunner())
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    error = latest(engine, run.id)["a"].error
    assert "No space left on device" in error and error.endswith(".")
    await engine.shutdown()


async def test_a_result_the_store_cannot_write_for_a_while_is_saved_once_it_can(store, monkeypatch):
    # A full disk or a locked database: the result waits in memory and is
    # saved when the store answers again; the run neither hangs nor fails.
    monkeypatch.setattr(engine_module, "_STORE_RETRY_SECONDS", (0.0,))
    save_flow(store, flow_graph("w>a", "a>b"))
    failures: list[str] = []
    save = store.save_progress

    def full(run: Run, steps: Any = (), waits: Any = ()) -> None:
        steps = list(steps)
        if len(failures) < 3 and any(step.node_id == "a" and step.status == "done" for step in steps):
            failures.append("a")
            raise StoreError("database or disk is full")
        save(run, steps, waits)

    monkeypatch.setattr(store, "save_progress", full)
    engine = make_engine(store, FakeRunner())
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert failures == ["a", "a", "a"]
    assert [latest(engine, run.id)[node].status for node in ("a", "b")] == ["done", "done"]
    await engine.shutdown()


async def test_a_step_the_store_cannot_read_for_a_while_starts_once_it_can(store, monkeypatch):
    monkeypatch.setattr(engine_module, "_STORE_RETRY_SECONDS", (0.0,))
    save_flow(store, flow_graph("w>a"))
    engine = make_engine(store, FakeRunner())
    failures: list[str] = []
    begin = engine._begin

    async def locked(run_id: str, node_id: str, attempt: int) -> Any:
        if not failures:
            failures.append(node_id)
            raise StoreError("database is locked")
        return await begin(run_id, node_id, attempt)

    monkeypatch.setattr(engine, "_begin", locked)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert failures == ["a"]
    await engine.shutdown()


async def test_a_result_the_store_refuses_fails_the_step_instead_of_hanging(store, monkeypatch):
    save_flow(store, flow_graph("w>a", "a>b"))
    refused: list[str] = []
    save = store.save_progress

    def picky(run: Run, steps: Any = (), waits: Any = ()) -> None:
        steps = list(steps)
        if not refused and any(step.node_id == "a" and step.status == "done" for step in steps):
            refused.append("a")
            raise ValueError("The step is larger than 8 MiB and was not saved.")
        save(run, steps, waits)

    monkeypatch.setattr(store, "save_progress", picky)
    recorder = Recorder()
    engine = make_engine(store, FakeRunner(), recorder)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    assert refused == ["a"]
    assert latest(engine, run.id)["a"].error == "The step's result could not be saved."
    assert latest(engine, run.id)["b"].status == "pending"
    assert all(row["status"] != "done" for row in recorder.events[-1]["run"]["steps"] if row["nodeId"] == "a")
    await engine.shutdown()


async def test_every_change_emits_one_event_after_it_is_saved(store):
    save_flow(store, ask_flow())
    runner = FakeRunner()
    seen: list[dict[str, Any]] = []
    mismatches: list[str] = []

    async def on_event(event: dict[str, Any]) -> None:
        seen.append(event)
        saved = store.get_run(event["runId"])
        if saved is None or run_view(*saved) != event["run"]:
            mismatches.append(event["type"])

    engine = WorkflowEngine(
        store,
        {"agent": runner, "ask": AskRunner()},
        on_event=on_event,
        backoff=FAST,
    )
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)
    await engine.answer(wait.id, choice="send")
    assert await finished(engine, run.id) == "done"

    assert mismatches == []
    assert {event["type"] for event in seen} <= {"run", "step"}
    assert all(event["workflowId"] == "wf1" and event["runId"] == run.id for event in seen)
    statuses = [event["run"]["status"] for event in seen]
    assert statuses[0] == "running" and statuses[-1] == "done"
    assert "waiting" in statuses
    # One event a saved change: no two events in a row carry the same view.
    views = [event["run"] for event in seen]
    assert all(views[i] != views[i + 1] for i in range(len(views) - 1))
    await engine.shutdown()


async def test_a_failing_listener_or_notifier_never_breaks_the_run(store):
    save_flow(store, ask_flow())

    async def on_event(_event: dict[str, Any]) -> None:
        raise RuntimeError("socket closed")

    async def notify(_kind: str, _run: Run, _wait: Wait | None) -> None:
        raise RuntimeError("push service down")

    engine = WorkflowEngine(
        store,
        {"agent": FakeRunner(), "ask": AskRunner()},
        on_event=on_event,
        notify=notify,
        backoff=FAST,
    )
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: status_of(engine, run.id) == "waiting")
    (wait,) = open_waits(engine, run.id)
    await engine.answer(wait.id, choice="send")
    assert await finished(engine, run.id) == "done"
    await engine.shutdown()


async def test_a_failing_notifier_never_fails_the_call_that_opened_the_wait(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": ["block"]})
    calls: list[str] = []

    async def notify(kind: str, _run: Run, _wait: Wait | None) -> None:
        calls.append(kind)
        raise RuntimeError("push service down")

    engine = WorkflowEngine(
        store, {"agent": runner}, on_event=Recorder().on_event, notify=notify, backoff=FAST
    )
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1)
    saved = await engine.add_wait(
        Wait(id="appr1", run_id=run.id, node_id="a", kind="approval", question="ls",
             choices=[{"id": "deny", "label": "Deny"}], asked_at=1.0)
    )
    assert saved.id == run.id and calls == ["waiting"]
    runner.gate("a").set()
    assert await finished(engine, run.id) == "done"
    await engine.shutdown()


async def test_a_scheduled_run_that_fails_notifies_once(store):
    save_flow(store, flow_graph("w>a", "w>b"))
    runner = FakeRunner({"a": [StepFailed("no mail access")], "b": [StepFailed("no calendar")]})
    recorder = Recorder()
    engine = make_engine(store, runner, recorder)
    run = await engine.fire("wf1", "w")
    assert run is not None
    assert await finished(engine, run.id) == "failed"
    await asyncio.sleep(0.02)
    failed = [notice for notice in recorder.notices if notice[0] == "failed"]
    assert len(failed) == 1 and failed[0][1].id == run.id and failed[0][2] is None
    assert failed[0][1].status == "failed"

    save_flow(store, flow_graph("w>a"), flow_id="wf2")
    runner.script = {"a": [StepFailed("no mail access")]}
    manual = await engine.start_run("wf2", trigger=MANUAL)
    assert await finished(engine, manual.id) == "failed"
    await asyncio.sleep(0.02)
    assert len([notice for notice in recorder.notices if notice[0] == "failed"]) == 1
    await engine.shutdown()


# ── approvals inside a step ─────────────────────────────────────────


async def test_an_approval_wait_shows_and_closes_without_moving_the_step(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": ["block"]})
    recorder = Recorder()
    engine = make_engine(store, runner, recorder)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1)

    approval = Wait(
        id="appr1",
        run_id=run.id,
        node_id="a",
        kind="approval",
        question="rm -rf build",
        choices=[{"id": "allow-once", "label": "Allow once"}, {"id": "deny", "label": "Deny"}],
        asked_at=1.0,
        ref={"profile": "mira", "approvalId": "ap-9"},
    )
    await engine.add_wait(approval)
    assert [wait.id for wait in open_waits(engine, run.id)] == ["appr1"]
    assert recorder.events[-1]["run"]["waits"][0]["kind"] == "approval"
    assert latest(engine, run.id)["a"].status == "running"

    with pytest.raises(EngineError) as through_answer:
        await engine.answer("appr1", choice="allow-once")
    assert through_answer.value.code == "NOT_RUNNABLE"

    await engine.close_wait("appr1", outcome="allow-once")
    assert open_waits(engine, run.id) == []
    assert latest(engine, run.id)["a"].status == "running"
    assert recorder.events[-1]["run"]["waits"] == []
    await engine.close_wait("appr1", outcome="allow-once")  # a late close changes nothing

    runner.gate("a").set()
    assert await finished(engine, run.id) == "done"
    await engine.shutdown()


async def test_a_step_that_ends_closes_its_open_approval(store):
    save_flow(store, flow_graph("w>a"))
    runner = FakeRunner({"a": ["block"]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await until(lambda: runner.running == 1)
    await engine.add_wait(
        Wait(id="appr1", run_id=run.id, node_id="a", kind="approval", question="ls",
             choices=[{"id": "deny", "label": "Deny"}], asked_at=1.0)
    )
    runner.gate("a").set()
    assert await finished(engine, run.id) == "done"
    assert open_waits(engine, run.id) == []
    await engine.shutdown()


# ── no stray work ───────────────────────────────────────────────────


async def test_shutdown_leaves_no_task_behind(store):
    for index in range(3):
        save_flow(store, flow_graph("w>a", "w>b"), flow_id=f"wf{index}")
    runner = FakeRunner({"a": ["block"] * 3, "b": ["block"] * 3})
    engine = make_engine(store, runner)
    for index in range(3):
        await engine.start_run(f"wf{index}", trigger=MANUAL)
    await until(lambda: runner.running == 6)
    await engine.shutdown()
    assert step_tasks() == []
    with pytest.raises(EngineError) as closed:
        await engine.start_run("wf0", trigger=MANUAL)
    assert closed.value.code == "BUSY"
