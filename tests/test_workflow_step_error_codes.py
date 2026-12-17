"""A failed step's error code: from the runner, through the engine and the store, to the wire."""

from __future__ import annotations

from pathlib import Path

import pytest

from flowly.workflows import engine as engine_module
from flowly.workflows.models import STEP_ERROR_CODES, Step, StepOutput, step_view
from flowly.workflows.runners.base import StepFailed
from flowly.workflows.service import WorkflowService
from flowly.workflows.store import WorkflowStore
from tests.test_workflow_engine import (
    MANUAL,
    FakeRunner,
    finished,
    flow_graph,
    latest,
    make_engine,
    save_flow,
)

CODE = "TEST_STEP_CODE"


@pytest.fixture
def store(tmp_path: Path) -> WorkflowStore:
    return WorkflowStore(tmp_path / "workflows" / "workflows.sqlite3")


@pytest.fixture
def known_code(monkeypatch):
    """A code the engine knows; the real list grows with the step kinds."""
    monkeypatch.setattr(engine_module, "STEP_ERROR_CODES", (*STEP_ERROR_CODES, CODE))
    return CODE


async def test_a_failure_with_a_known_code_keeps_it_through_the_store(store, known_code):
    save_flow(store, flow_graph("w>a"))
    engine = make_engine(store, FakeRunner({"a": [StepFailed("The file is gone.", code=known_code)]}))
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"

    step = latest(engine, run.id)["a"]
    assert (step.error, step.error_code) == ("The file is gone.", known_code)
    assert step.to_json()["errorCode"] == known_code
    assert step_view(step)["errorCode"] == known_code
    assert step_view(step)["error"] == "The file is gone."
    await engine.shutdown()


async def test_an_unknown_code_is_dropped_and_the_sentence_kept(store):
    save_flow(store, flow_graph("w>a"))
    engine = make_engine(store, FakeRunner({"a": [StepFailed("Something broke.", code="NOBODY_KNOWS_ME")]}))
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"

    step = latest(engine, run.id)["a"]
    assert (step.error, step.error_code) == ("Something broke.", "")
    assert "errorCode" not in step.to_json()
    assert "errorCode" not in step_view(step)
    await engine.shutdown()


async def test_a_failure_without_a_code_has_none_on_the_wire(store):
    save_flow(store, flow_graph("w>a"))
    engine = make_engine(store, FakeRunner({"a": [StepFailed("no such agent")]}))
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    step = latest(engine, run.id)["a"]
    assert step.error_code == ""
    assert "errorCode" not in step_view(step)
    await engine.shutdown()


async def test_the_next_try_after_a_coded_failure_carries_no_code(store, known_code):
    save_flow(store, flow_graph("w>a", configs={"a": {"retry": 1}}))
    runner = FakeRunner({"a": [StepFailed("busy", retryable=True, code=known_code), StepOutput(text="fine")]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"

    attempts = sorted(
        (step for step in engine.run_snapshot(run.id)[1] if step.node_id == "a"), key=lambda s: s.attempt
    )
    assert [(s.status, s.error_code) for s in attempts] == [("failed", known_code), ("done", "")]
    await engine.shutdown()


async def test_a_coded_step_run_again_from_it_loses_its_code_when_it_passes(store, known_code):
    save_flow(store, flow_graph("w>a", "a>b"))
    runner = FakeRunner({"b": [StepFailed("locked", code=known_code)]})
    engine = make_engine(store, runner)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "failed"
    assert latest(engine, run.id)["b"].error_code == known_code

    await engine.retry(run.id, "b")
    assert await finished(engine, run.id) == "done"
    steps = latest(engine, run.id)
    assert (steps["b"].status, steps["b"].error_code) == ("done", "")
    await engine.shutdown()


def test_a_record_written_before_codes_reads_back_unchanged():
    old = {
        "runId": "r1",
        "nodeId": "a",
        "attempt": 1,
        "status": "failed",
        "input": {},
        "output": None,
        "error": "It broke.",
        "startedAt": 1.0,
        "endedAt": 2.0,
        "tie": {},
    }
    step = Step.from_json(old)
    assert step.error_code == ""
    assert step.to_json() == old
    assert "errorCode" not in step_view(step)


def test_a_code_that_is_not_text_is_refused_when_read():
    with pytest.raises(ValueError):
        Step.from_json({"runId": "r1", "nodeId": "a", "status": "failed", "errorCode": 7})


def test_the_apps_are_told_every_step_code():
    assert WorkflowService.capabilities()["stepErrorCodes"] == list(STEP_ERROR_CODES)
    assert len(set(STEP_ERROR_CODES)) == len(STEP_ERROR_CODES)
