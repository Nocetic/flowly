"""Stops that race a picture or video step: no job may be sent for a stopped step, or outlive its stop."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

from flowly.workflows.engine import TieRefused
from flowly.workflows.media_jobs import WorkflowMediaJobs
from flowly.workflows.models import Step
from flowly.workflows.runners.media import GENERATE, STOP, MediaRunner
from flowly.workflows.store import WorkflowStore
from tests.test_workflow_engine import MANUAL, latest, save_flow
from tests.test_workflow_runner_media import Agent, Clock, context, made, media_engine

DAY = 86400.0


def video_flow(store: WorkflowStore) -> None:
    save_flow(store, {"formatVersion": 1, "nodes": [
        {"id": "w", "ref": "start", "kind": "when", "config": {}},
        {"id": "v", "ref": "clip", "kind": "video", "config": {"profile": "mira", "prompt": "x"}},
    ], "edges": [{"id": "e1", "from": "w", "port": "out", "to": "v"}], "marks": []})


# ── the host ────────────────────────────────────────────────────────


async def test_a_stop_before_the_tie_sends_no_job(tmp_path: Path) -> None:
    store = WorkflowStore(tmp_path / "w.sqlite3")
    video_flow(store)
    agent = Agent(made(1, kind="video"), {"stopping": True, "known": True, "ended": True, "made": 0})
    media = MediaRunner(agent, ledger=lambda: store, profiles=lambda: ("mira",))
    engine = media_engine(store, media)
    reached = asyncio.Event()
    real_tie_for = engine._tie_for

    def tie_for(run_id: str, node_id: str, attempt: int) -> Any:
        real = real_tie_for(run_id, node_id, attempt)

        async def tie(data: dict[str, Any]) -> None:
            # As when the tie waits for the run's lock while stop_run holds it.
            reached.set()
            while store.get_run(run_id)[0].status != "stopped":
                await asyncio.sleep(0)
            await real(data)

        return tie

    engine._tie_for = tie_for  # type: ignore[method-assign]
    run = await engine.start_run("wf1", trigger=MANUAL)
    await asyncio.wait_for(reached.wait(), 5)
    await engine.stop_run(run.id)
    await asyncio.sleep(0.2)
    methods = [call[1] for call in agent.calls]
    assert latest(engine, run.id)["v"].status == "stopped"
    await engine.shutdown()
    assert GENERATE not in methods
    # The reservation made for it counts nothing: nothing was sent.
    assert store.media_made("wf1", "video", since=0) == 0


async def test_a_tie_on_a_step_that_is_no_longer_running_is_refused(tmp_path: Path) -> None:
    store = WorkflowStore(tmp_path / "w.sqlite3")
    video_flow(store)
    gate = asyncio.Event()

    async def hold(params: dict[str, Any]) -> dict[str, Any]:
        await gate.wait()
        return made(1, kind="video")

    media = MediaRunner(Agent(hold), ledger=lambda: store, profiles=lambda: ("mira",))
    engine = media_engine(store, media)
    run = await engine.start_run("wf1", trigger=MANUAL)
    from tests.test_workflow_engine import until

    await until(lambda: bool(latest(engine, run.id)["v"].tie))
    tie = engine._tie_for(run.id, "v", 1)
    await engine.stop_run(run.id)
    try:
        await tie({"late": True})
    except TieRefused:
        pass
    else:
        raise AssertionError("a tie on a stopped step must be refused")
    gate.set()
    await engine.shutdown()


async def test_a_stop_names_the_job_without_its_tie(tmp_path: Path) -> None:
    store = WorkflowStore(tmp_path / "w.sqlite3")
    gate = asyncio.Event()

    async def hold(params: dict[str, Any]) -> dict[str, Any]:
        await gate.wait()
        return made(1)

    agent = Agent(hold, {"stopping": True, "known": True, "ended": True, "made": 0, "submitted": False})
    runner = MediaRunner(agent, ledger=lambda: store, profiles=lambda: ("mira",), now=Clock())
    running = asyncio.ensure_future(runner.run(context(config={"prompt": "x"})))
    while not agent.calls:
        await asyncio.sleep(0)
    # The record of the step lost its tie (or never saw it saved): the stop still finds the job.
    await runner.stop(Step(run_id="r1", node_id="p", attempt=1, status="running"))
    assert [(c[1], c[2]) for c in agent.calls][1] == (STOP, {"jobId": "wf-r1-p-1"})
    gate.set()
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)


# ── the agent ───────────────────────────────────────────────────────


class Settings:
    enabled = True
    api_key = "k"
    text_to_image = "fal-ai/flux/dev"
    image_to_image = ""
    text_to_video = ""
    image_to_video = "fal-ai/kling/i2v"
    video_timeout_seconds = 900


class Asset:
    def __init__(self, path: str) -> None:
        self.path = path
        self.mime_type = "video/mp4"


def video_request(job_id: str = "wf-r-v-1") -> dict[str, Any]:
    return {"jobId": job_id, "kind": "video", "prompt": "waves", "model": "",
            "sources": ["/m/a.png"], "sessionKey": "desktop:profile-flow:r:v"}


def jobs_with(tmp_path: Path, renders: list[str], *, slow: float = 0.3) -> WorkflowMediaJobs:
    clip = tmp_path / "vid.mp4"
    clip.write_bytes(b"x")

    def slow_sources(paths: list[str]) -> list[str]:
        time.sleep(slow)  # base64 of the pictures, compression of large ones
        return ["data:image/png;base64,AA" for _ in paths]

    async def video(settings: Any, plan: Any, should_cancel: Any, submitted: Any) -> list[Asset]:
        submitted()
        renders.append(plan.model)
        await asyncio.sleep(0.2)
        return [] if should_cancel() else [Asset(str(clip))]

    async def record(assets: list[Any], key: str) -> None:
        return None

    return WorkflowMediaJobs(settings=Settings, video=video, read_sources=slow_sources, record=record,
                             media_id=lambda path: "")


async def test_a_stop_while_the_sources_are_read_stops_the_job_before_any_render(tmp_path: Path) -> None:
    renders: list[str] = []
    jobs = jobs_with(tmp_path, renders)
    asking = asyncio.create_task(jobs.generate(video_request()))
    await asyncio.sleep(0.05)
    stop = await jobs.stop({"jobId": "wf-r-v-1"})
    answer = await asking
    assert renders == []
    assert stop["ended"] is True and stop["submitted"] is False
    assert answer["code"] == "CANCELLED" and answer["submitted"] is False


async def test_a_generate_that_comes_after_its_stop_is_refused(tmp_path: Path) -> None:
    renders: list[str] = []
    jobs = jobs_with(tmp_path, renders, slow=0)
    stop = await jobs.stop({"jobId": "wf-r-v-1"})
    assert stop["known"] is False
    answer = await jobs.generate(video_request())
    assert answer["code"] == "CANCELLED" and answer["submitted"] is False
    assert renders == []
    # Another job is made as usual.
    assert (await jobs.generate(video_request("wf-r-v-2")))["made"] == 1


async def test_two_generates_of_one_name_share_one_job_even_while_it_starts(tmp_path: Path) -> None:
    renders: list[str] = []
    jobs = jobs_with(tmp_path, renders)
    first = asyncio.create_task(jobs.generate(video_request()))
    second = asyncio.create_task(jobs.generate(video_request()))
    assert await first == await second
    assert len(renders) == 1


async def test_the_memory_of_stopped_jobs_is_bounded_and_forgets(tmp_path: Path, monkeypatch) -> None:
    from flowly.workflows import media_jobs

    monkeypatch.setattr(media_jobs, "MAX_STOPPED", 3)
    clock = [1000.0]
    renders: list[str] = []
    jobs = jobs_with(tmp_path, renders, slow=0)
    jobs._clock = lambda: clock[0]
    for index in range(5):
        await jobs.stop({"jobId": f"gone-{index}"})
    assert len(jobs._stopped) == 3
    assert (await jobs.generate(video_request("gone-4")))["code"] == "CANCELLED"
    clock[0] += media_jobs.KEEP_ENDED_SECONDS + 1
    assert (await jobs.generate(video_request("gone-3")))["made"] == 1
