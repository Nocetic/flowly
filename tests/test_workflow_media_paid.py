"""A try whose request reached the provider is paid for, so it counts what it asked for and is not tried again.

Only a try that provably never reached the provider (refused before it was
sent, or refused by the provider outright) counts nothing and may be tried
again. No network: the provider is an ``httpx.MockTransport``.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest

import flowly.media.fal as fal
import flowly.media.fal_queue as fal_queue
import flowly.media.generate as generate
from flowly.media.assets import MediaAsset
from flowly.workflows import media_jobs
from flowly.workflows.media_jobs import WorkflowMediaJobs
from flowly.workflows.models import MAX_IMAGES_PER_DAY
from flowly.workflows.runners.base import StepFailed
from flowly.workflows.runners.media import MediaRunner
from flowly.workflows.store import WorkflowStore
from tests.test_workflow_runner_media import NOW, Clock, context, made

DAY = 86400.0


class Settings:
    enabled = True
    api_key = "k"
    text_to_image = "fal-ai/flux/dev"
    image_to_image = ""
    text_to_video = "fal-ai/kling/t2v"
    image_to_video = ""
    video_timeout_seconds = 900


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    return tmp_path


def provider(monkeypatch: pytest.MonkeyPatch, handler: Any) -> None:
    real = httpx.AsyncClient
    monkeypatch.setattr(fal.httpx, "AsyncClient", lambda **kw: real(transport=httpx.MockTransport(handler)))


def through_jobs(tmp_path: Path, jobs: WorkflowMediaJobs) -> tuple[MediaRunner, WorkflowStore]:
    async def call(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        return await (jobs.generate(params) if method.endswith("generate") else jobs.stop(params))

    store = WorkflowStore(tmp_path / "w.sqlite3")
    return MediaRunner(call, ledger=lambda: store, profiles=lambda: ("mira",), now=Clock()), store


def counted(store: WorkflowStore, kind: str = "image") -> int:
    return store.media_made("wf1", kind, since=NOW - DAY)


async def test_pictures_paid_but_not_downloaded_count_and_fill_the_day(home: Path, monkeypatch) -> None:
    paid: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":  # the billed generation
            paid.append(4)
            return httpx.Response(200, json={"images": [{"url": f"https://cdn.example/{i}.png"} for i in range(4)]})
        return httpx.Response(503)  # the CDN download fails

    provider(monkeypatch, handler)
    runner, store = through_jobs(home, WorkflowMediaJobs(settings=Settings))
    codes = []
    for index in range(7):
        with pytest.raises(StepFailed) as failed:
            await runner.run(context(config={"prompt": "x", "count": 4}, run_id=f"r{index}"))
        assert failed.value.retryable is False  # a retry would pay again
        codes.append(failed.value.code)
    assert codes == [""] * 5 + ["MEDIA_DAILY_LIMIT"] * 2
    assert sum(paid) == counted(store) == MAX_IMAGES_PER_DAY


async def test_a_picture_that_outlives_its_wait_after_the_post_counts(home: Path, monkeypatch) -> None:
    monkeypatch.setattr(media_jobs, "IMAGE_SECONDS", 0.05)

    async def handler(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200, json={"images": []})

    provider(monkeypatch, handler)
    runner, store = through_jobs(home, WorkflowMediaJobs(settings=Settings))
    with pytest.raises(StepFailed) as failed:
        await runner.run(context(config={"prompt": "x", "count": 3}))
    assert failed.value.retryable is False
    assert counted(store) == 3


async def test_a_picture_stopped_after_its_post_counts(home: Path, monkeypatch) -> None:
    posted = asyncio.Event()

    async def handler(request: httpx.Request) -> httpx.Response:
        posted.set()
        await asyncio.sleep(5)
        return httpx.Response(200, json={"images": []})

    provider(monkeypatch, handler)
    jobs = WorkflowMediaJobs(settings=Settings)
    runner, store = through_jobs(home, jobs)
    ctx = context(config={"prompt": "x", "count": 2})
    running = asyncio.ensure_future(runner.run(ctx))
    await posted.wait()
    from flowly.workflows.models import Step

    step = Step(run_id="r1", node_id="p", attempt=1, status="running", tie={"media": {"profile": "mira",
                                                                                         "jobId": "wf-r1-p-1"}})
    await runner.stop(step)
    assert jobs._jobs["wf-r1-p-1"].answer["submitted"] is True
    running.cancel()
    await asyncio.gather(running, return_exceptions=True)
    assert counted(store) == 2


async def test_a_picture_the_provider_refused_outright_counts_nothing_and_may_be_tried_again(
    home: Path, monkeypatch,
) -> None:
    provider(monkeypatch, lambda request: httpx.Response(401, text="bad key"))
    runner, store = through_jobs(home, WorkflowMediaJobs(settings=Settings))
    with pytest.raises(StepFailed) as failed:
        await runner.run(context(config={"prompt": "x", "count": 4}))
    assert failed.value.retryable is True
    assert counted(store) == 0


async def test_a_video_rendered_but_not_downloaded_counts(home: Path, monkeypatch) -> None:
    async def resolve_model(catalog: Any, endpoint_id: str, *, category: str) -> Any:
        from flowly.media.catalog import MediaModel

        return MediaModel(endpoint_id=endpoint_id, label="Clip", category=category, input_schema={
            "type": "object", "properties": {"prompt": {"type": "string"}}, "required": ["prompt"],
        })

    async def submit(**kwargs: Any) -> Any:
        return fal_queue.QueuedJob("req-1", "https://q/s", "https://q/r", "https://q/c")

    async def wait_for_result(job: Any, **kwargs: Any) -> dict[str, Any]:
        return {"video": {"url": "https://cdn.example/clip.mp4"}}

    monkeypatch.setattr(generate, "resolve_model", resolve_model)
    monkeypatch.setattr(fal_queue, "submit", submit)
    monkeypatch.setattr(fal_queue, "wait_for_result", wait_for_result)
    provider(monkeypatch, lambda request: httpx.Response(503))
    runner, store = through_jobs(home, WorkflowMediaJobs(settings=Settings))
    with pytest.raises(StepFailed) as failed:
        await runner.run(context("video", config={"prompt": "Waves"}))
    assert failed.value.retryable is False
    assert counted(store, "video") == 1


async def test_media_made_but_not_saved_counts(home: Path) -> None:
    async def lost(settings: Any, plan: Any, should_cancel: Any, submitted: Any) -> list[MediaAsset]:
        submitted()
        return [MediaAsset(id="a", kind="image", path=str(home / "gone.png"))]

    runner, store = through_jobs(home, WorkflowMediaJobs(settings=Settings, image=lost))
    with pytest.raises(StepFailed) as failed:
        await runner.run(context(config={"prompt": "x", "count": 2}))
    assert failed.value.retryable is False
    assert counted(store) == 2


async def test_fewer_pictures_than_asked_still_count_what_was_asked(tmp_path: Path) -> None:
    from tests.test_workflow_runner_media import Agent

    store = WorkflowStore(tmp_path / "w.sqlite3")
    runner = MediaRunner(Agent(made(1)), ledger=lambda: store, profiles=lambda: ("mira",), now=Clock())
    output = await runner.run(context(config={"prompt": "x", "count": 4}))
    assert len(output.files) == 1
    assert counted(store) == 4


@pytest.mark.parametrize("answer,expected,retryable", [
    ({"made": 0, "code": "GENERATION_FAILED", "error": "No.", "submitted": False}, 0, True),
    ({"made": 0, "code": "MEDIA_NOT_READY", "error": "No.", "submitted": False}, 0, False),
    ({"made": 0, "code": "GENERATION_FAILED", "error": "No.", "submitted": True}, 3, False),
    # An agent that does not say counts as if it had sent the request.
    ({"made": 0, "code": "GENERATION_FAILED", "error": "No."}, 3, False),
])
async def test_only_a_try_that_never_reached_the_provider_counts_nothing(tmp_path, answer, expected, retryable):
    from tests.test_workflow_runner_media import Agent

    store = WorkflowStore(tmp_path / "w.sqlite3")
    runner = MediaRunner(Agent(answer), ledger=lambda: store, profiles=lambda: ("mira",), now=Clock())
    with pytest.raises(StepFailed) as failed:
        await runner.run(context(config={"prompt": "x", "count": 3}))
    assert (failed.value.retryable, counted(store)) == (retryable, expected)


@pytest.mark.parametrize("params", [
    {"settings": type("Off", (Settings,), {"enabled": False})},
    {"settings": type("NoEdit", (Settings,), {})},
])
async def test_the_agents_refusals_before_any_request_say_nothing_was_sent(home: Path, params) -> None:
    jobs = WorkflowMediaJobs(settings=params["settings"], read_sources=lambda paths: paths)
    request = {"jobId": "j1", "kind": "image", "prompt": "x", "model": "", "size": "", "count": 1,
               "sources": ["/m/a.png"], "sessionKey": "k"}
    answer = await jobs.generate(request)
    assert answer["made"] == 0 and answer["submitted"] is False
    bad = await jobs.generate({"jobId": "j2"})
    assert bad["code"] == "INVALID_PARAMS" and bad["submitted"] is False


# ── the provider's queue ────────────────────────────────────────────


@pytest.mark.parametrize("failures", [
    [fal_queue.FalQueueError("network error polling the job: down")] * 10,
    [fal_queue.FalQueueError("status failed with HTTP 404")],
])
async def test_a_wait_that_gives_up_cancels_the_job_at_the_provider(monkeypatch, failures) -> None:
    cancels: list[str] = []
    pending = list(failures)

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_a: Any) -> bool:
            return False

    async def status(job: Any, *, api_key: str, client: Any) -> dict[str, Any]:
        raise pending.pop(0)

    async def cancel(job: Any, *, api_key: str) -> bool:
        cancels.append(job.request_id)
        return True

    async def instant(_seconds: float) -> None:
        return None

    monkeypatch.setattr(fal_queue.httpx, "AsyncClient", lambda **_k: Client())
    monkeypatch.setattr(fal_queue, "status", status)
    monkeypatch.setattr(fal_queue, "cancel", cancel)
    monkeypatch.setattr(fal_queue.asyncio, "sleep", instant)
    job = fal_queue.QueuedJob("req-1", "https://q/s", "https://q/r", "https://q/c")
    with pytest.raises(fal_queue.FalQueueError):
        await fal_queue.wait_for_result(job, api_key="k")
    assert cancels == ["req-1"]


# ── picture downloads keep the media layer's rules ──────────────────


@pytest.mark.parametrize("answer", [
    httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>"),
    httpx.Response(302, headers={"location": "https://elsewhere.example/x.png"}),
    httpx.Response(200, headers={"content-length": str(generate.MAX_DOWNLOAD_BYTES + 1)}, content=b"x"),
])
async def test_a_picture_download_is_held_to_the_media_rules(home: Path, monkeypatch, answer) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"images": [{"url": "https://cdn.example/a.png"}]})
        return answer

    provider(monkeypatch, handler)
    with pytest.raises(fal.FalError):
        await fal.generate_image(api_key="k", model="fal-ai/flux/dev", prompt="x")
    assert [path.name for path in (home / "media").iterdir() if not path.name.startswith(".")] == []


async def test_a_picture_offered_over_plain_http_is_not_fetched(home: Path, monkeypatch) -> None:
    fetched: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"images": [{"url": "http://cdn.example/a.png"}]})
        fetched.append(str(request.url))
        return httpx.Response(200, content=b"\x89PNG")

    provider(monkeypatch, handler)
    with pytest.raises(fal.FalError):
        await fal.generate_image(api_key="k", model="fal-ai/flux/dev", prompt="x")
    assert fetched == []
