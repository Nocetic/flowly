"""The agent's side of a flow's picture and video steps: runtime.workflow.generate and its stop."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flowly.media.assets import MediaAsset
from flowly.media.settings import MediaSettings
from flowly.workflows import media_jobs
from flowly.workflows.media_jobs import WorkflowMediaJobs


def settings(**changes: Any) -> MediaSettings:
    values = dict(
        enabled=True, provider="fal", api_key="key", text_to_image="fal-ai/flux/dev", image_to_image="",
        text_to_video="fal-ai/kling/t2v", image_to_video="fal-ai/kling/i2v", video_timeout_seconds=900,
    )
    values.update(changes)
    return MediaSettings(**values)


class Maker:
    """A provider stand-in: writes the files, records each plan, may wait or fail."""

    def __init__(self, folder: Path, *, gate: asyncio.Event | None = None, error: BaseException | None = None,
                 honours_stop: bool = False) -> None:
        self.folder = folder
        self.plans: list[Any] = []
        self.gate = gate
        self.error = error
        self.honours_stop = honours_stop
        self.started = asyncio.Event()

    async def __call__(self, current: MediaSettings, plan: Any, should_cancel, submitted) -> list[MediaAsset]:
        self.plans.append(plan)
        submitted()
        self.started.set()
        if self.honours_stop:
            while not should_cancel():
                await asyncio.sleep(0.005)
            raise media_jobs.Refused("GENERATION_FAILED", "generation was stopped.")
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        suffix = "png" if plan.kind == "image" else "mp4"
        assets = []
        for index in range(plan.count if plan.kind == "image" else 1):
            path = self.folder / f"{plan.kind}-{len(self.plans)}-{index}.{suffix}"
            path.write_bytes(b"x" * (10 + index))
            assets.append(MediaAsset(id=f"a{index}", kind=plan.kind, path=str(path),
                                     mime_type=f"{plan.kind}/{suffix}", file_name=path.name, size=10 + index))
        return assets


@pytest.fixture
def folder(tmp_path: Path) -> Path:
    path = tmp_path / "media"
    path.mkdir()
    return path


def jobs(folder: Path, *, current: MediaSettings | None = None, image: Maker | None = None,
         video: Maker | None = None, recorded: list | None = None, clock=None) -> WorkflowMediaJobs:
    kept = recorded if recorded is not None else []

    async def record(assets: list[Any], session_key: str) -> None:
        kept.append((assets, session_key))

    return WorkflowMediaJobs(
        settings=lambda: current or settings(),
        image=image or Maker(folder),
        video=video or Maker(folder),
        read_sources=lambda paths: [f"data:image/png;base64,{Path(p).name}" for p in paths],
        record=record,
        media_id=lambda path: Path(path).name if Path(path).parent == folder else "",
        **({"clock": clock} if clock else {}),
    )


def image_request(**changes: Any) -> dict[str, Any]:
    request = {"jobId": "wf-r1-p-1", "kind": "image", "prompt": "A lighthouse", "model": "", "size": "square",
               "count": 2, "sources": [], "sessionKey": "desktop:profile-flow:r1:p"}
    request.update(changes)
    return request


def video_request(**changes: Any) -> dict[str, Any]:
    request = {"jobId": "wf-r1-v-1", "kind": "video", "prompt": "Waves", "model": "", "sources": [],
               "sessionKey": "desktop:profile-flow:r1:v"}
    request.update(changes)
    return request


# ── making ──────────────────────────────────────────────────────────


async def test_pictures_are_made_with_the_agents_model_and_described_for_the_apps(folder: Path):
    maker = Maker(folder)
    recorded: list = []
    answer = await jobs(folder, image=maker, recorded=recorded).generate(image_request())
    [plan] = maker.plans
    assert (plan.model, plan.size, plan.count, plan.sources) == ("fal-ai/flux/dev", "square", 2, [])
    assert answer == {
        "made": 2,
        "files": [str(folder / "image-1-0.png"), str(folder / "image-1-1.png")],
        "media": [
            {"name": "image-1-0.png", "mime": "image/png", "bytes": 10, "mediaId": "image-1-0.png"},
            {"name": "image-1-1.png", "mime": "image/png", "bytes": 11, "mediaId": "image-1-1.png"},
        ],
        "model": "fal-ai/flux/dev",
        "submitted": True,
    }
    # Indexed in the agent's media library, under the step's conversation.
    assert [(len(assets), key) for assets, key in recorded] == [(2, "desktop:profile-flow:r1:p")]


async def test_a_file_media_read_would_refuse_has_no_media_id(folder: Path, tmp_path: Path):
    elsewhere = tmp_path / "other"
    elsewhere.mkdir()
    answer = await jobs(folder, image=Maker(elsewhere)).generate(image_request(count=1))
    assert answer["made"] == 1 and "mediaId" not in answer["media"][0]


async def test_a_picture_with_no_size_is_made_in_the_default_shape(folder: Path):
    maker = Maker(folder)
    await jobs(folder, image=maker).generate(image_request(size=""))
    assert maker.plans[0].size == "landscape_4_3"


async def test_an_edit_reads_its_pictures_and_uses_the_agents_edit_model(folder: Path):
    maker = Maker(folder)
    current = settings(image_to_image="fal-ai/flux/dev/image-to-image")
    await jobs(folder, image=maker, current=current).generate(image_request(sources=["/m/a.png", "/m/b.png"], size=""))
    plan = maker.plans[0]
    assert plan.model == "fal-ai/flux/dev/image-to-image"
    assert plan.sources == ["data:image/png;base64,a.png", "data:image/png;base64,b.png"]
    assert plan.size == ""


@pytest.mark.parametrize("given,expected", [
    ("openai/gpt-image-2", "openai/gpt-image-2/edit"),
    ("fal-ai/flux/dev/image-to-image", "fal-ai/flux/dev/image-to-image"),
])
async def test_an_edit_on_a_named_model_goes_to_its_edit_endpoint(folder: Path, given: str, expected: str):
    maker = Maker(folder)
    await jobs(folder, image=maker).generate(image_request(sources=["/m/a.png"], model=given))
    assert maker.plans[0].model == expected


async def test_an_openai_image_model_edits_through_its_own_endpoint(folder: Path):
    maker = Maker(folder)
    await jobs(folder, image=maker, current=settings(text_to_image="openai/gpt-image-2")).generate(
        image_request(sources=["/m/a.png"])
    )
    assert maker.plans[0].model == "openai/gpt-image-2/edit"


async def test_a_video_from_a_picture_uses_the_image_to_video_model_and_the_agents_time(folder: Path):
    maker = Maker(folder)
    answer = await jobs(folder, video=maker, current=settings(video_timeout_seconds=1200)).generate(
        video_request(sources=["/m/a.png"])
    )
    plan = maker.plans[0]
    assert (plan.model, plan.sources, plan.seconds) == ("fal-ai/kling/i2v", ["data:image/png;base64,a.png"], 1200)
    assert answer["made"] == 1 and answer["files"][0].endswith(".mp4")


@pytest.mark.parametrize("configured,expected", [(10, 60), (999_999, 3600), ("x", 900)])
async def test_the_video_time_limit_is_kept_within_bounds(folder: Path, configured: Any, expected: int):
    maker = Maker(folder)
    await jobs(folder, video=maker, current=settings(video_timeout_seconds=configured)).generate(video_request())
    assert maker.plans[0].seconds == expected


# ── refusals: nothing is made ───────────────────────────────────────


@pytest.mark.parametrize("current", [settings(enabled=False), settings(api_key="")])
async def test_media_that_is_off_or_keyless_makes_nothing(folder: Path, current: MediaSettings):
    maker = Maker(folder)
    answer = await jobs(folder, image=maker, video=maker, current=current).generate(image_request())
    assert answer["made"] == 0 and answer["code"] == "MEDIA_NOT_READY"
    assert maker.plans == []


async def test_a_video_never_runs_on_a_model_nobody_chose(folder: Path):
    maker = Maker(folder)
    answer = await jobs(folder, video=maker, current=settings(text_to_video="")).generate(video_request())
    assert answer["code"] == "VIDEO_MODEL_MISSING" and "text-to-video" in answer["error"]
    animate = await jobs(folder, video=maker, current=settings(image_to_video="")).generate(
        video_request(sources=["/m/a.png"])
    )
    assert animate["code"] == "VIDEO_MODEL_MISSING" and "image-to-video" in animate["error"]
    assert maker.plans == []


async def test_an_edit_with_no_edit_model_makes_nothing(folder: Path):
    maker = Maker(folder)
    answer = await jobs(folder, image=maker).generate(image_request(sources=["/m/a.png"]))
    assert answer["code"] == "EDIT_MODEL_MISSING"
    assert maker.plans == []


async def test_a_picture_that_cannot_be_read_makes_nothing(folder: Path):
    maker = Maker(folder)
    made = jobs(folder, image=maker, current=settings(image_to_image="m/edit"))

    def unreadable(paths: list[str]) -> list[str]:
        raise ValueError(f"source image not found: {paths[0]}")

    made._read_sources = unreadable
    answer = await made.generate(image_request(sources=["/m/gone.png"]))
    assert answer["code"] == "SOURCE_UNREADABLE" and "gone.png" in answer["error"]
    assert maker.plans == []


@pytest.mark.parametrize("request_", [
    None, "x", image_request(kind="audio"), image_request(extra=1), image_request(jobId="has space"),
    image_request(prompt=" "), image_request(prompt="x" * 4001), image_request(model="bad model"),
    image_request(size="huge"), image_request(count=5), image_request(count=True), image_request(sources="/m/a.png"),
    image_request(sources=["relative.png"]), image_request(sources=[f"/m/{i}.png" for i in range(9)]),
    image_request(sessionKey=""), video_request(sources=["/m/a.png", "/m/b.png"]), video_request(size="square"),
    {"jobId": "wf-r1-p-1", "attach": "yes"},
])
async def test_a_malformed_request_is_refused_and_makes_nothing(folder: Path, request_: Any):
    maker = Maker(folder)
    answer = await jobs(folder, image=maker, video=maker).generate(request_)
    assert answer["made"] == 0 and answer["code"] == "INVALID_PARAMS"
    assert maker.plans == []


async def test_a_provider_failure_is_said_plainly(folder: Path):
    failing = Maker(folder, error=media_jobs.Refused("GENERATION_FAILED", "The picture could not be made: 500"))
    answer = await jobs(folder, image=failing).generate(image_request())
    assert answer == {"made": 0, "code": "GENERATION_FAILED", "error": "The picture could not be made: 500",
                      "submitted": True}
    broken = Maker(folder, error=RuntimeError("boom"))
    answer = await jobs(folder, image=broken).generate(image_request(jobId="other"))
    assert answer["code"] == "GENERATION_FAILED" and "boom" not in answer["error"]


async def test_a_picture_that_takes_too_long_is_given_up(folder: Path, monkeypatch):
    monkeypatch.setattr(media_jobs, "IMAGE_SECONDS", 0.05)
    hanging = Maker(folder, gate=asyncio.Event())
    answer = await jobs(folder, image=hanging).generate(image_request())
    assert answer["code"] == "GENERATION_FAILED" and "minutes" in answer["error"]


# ── one job a name ──────────────────────────────────────────────────


async def test_the_same_job_asked_twice_is_made_once(folder: Path):
    gate = asyncio.Event()
    maker = Maker(folder, gate=gate)
    made = jobs(folder, image=maker)
    first = asyncio.ensure_future(made.generate(image_request()))
    await maker.started.wait()
    second = asyncio.ensure_future(made.generate(image_request(prompt="Something else")))
    gate.set()
    assert await first == await second
    assert len(maker.plans) == 1
    assert await made.generate(image_request()) == await first
    assert len(maker.plans) == 1


async def test_a_caller_that_goes_away_leaves_the_job_for_a_later_attach(folder: Path):
    gate = asyncio.Event()
    maker = Maker(folder, gate=gate)
    made = jobs(folder, image=maker)
    caller = asyncio.ensure_future(made.generate(image_request()))
    await maker.started.wait()
    caller.cancel()
    with pytest.raises(asyncio.CancelledError):
        await caller
    later = asyncio.ensure_future(made.generate({"jobId": "wf-r1-p-1", "attach": True}))
    gate.set()
    answer = await later
    assert answer["made"] == 2 and len(maker.plans) == 1


async def test_attach_never_starts_a_job(folder: Path):
    maker = Maker(folder)
    answer = await jobs(folder, image=maker).generate({"jobId": "wf-r1-p-1", "attach": True})
    assert answer["code"] == "JOB_UNKNOWN"
    assert maker.plans == []


async def test_an_ended_job_is_remembered_for_an_hour(folder: Path):
    clock = SimpleNamespace(now=1000.0)
    made = jobs(folder, clock=lambda: clock.now)
    await made.generate(image_request())
    clock.now += media_jobs.KEEP_ENDED_SECONDS - 1
    assert (await made.generate({"jobId": "wf-r1-p-1", "attach": True}))["made"] == 2
    clock.now += 2
    assert (await made.generate({"jobId": "wf-r1-p-1", "attach": True}))["code"] == "JOB_UNKNOWN"


async def test_too_many_jobs_at_once_are_refused(folder: Path, monkeypatch):
    monkeypatch.setattr(media_jobs, "MAX_JOBS", 1)
    gate = asyncio.Event()
    maker = Maker(folder, gate=gate)
    made = jobs(folder, image=maker)
    first = asyncio.ensure_future(made.generate(image_request()))
    await maker.started.wait()
    assert (await made.generate(image_request(jobId="second")))["code"] == "BUSY"
    gate.set()
    await first


# ── stop ────────────────────────────────────────────────────────────


async def test_stopping_a_video_cancels_it_through_the_provider_wait(folder: Path):
    maker = Maker(folder, honours_stop=True)
    made = jobs(folder, video=maker)
    making = asyncio.ensure_future(made.generate(video_request()))
    await maker.started.wait()
    stopped = await made.stop({"jobId": "wf-r1-v-1"})
    assert stopped == {"stopping": True, "known": True, "ended": True, "made": 0, "submitted": True}
    answer = await making
    assert answer["code"] == "CANCELLED" and answer["made"] == 0


async def test_a_job_that_does_not_heed_the_stop_is_cut(folder: Path, monkeypatch):
    """A picture is cut at once; a video after its grace."""
    monkeypatch.setattr(media_jobs, "STOP_GRACE_SECONDS", 0.05)
    maker = Maker(folder, gate=asyncio.Event())
    made = jobs(folder, image=maker)
    making = asyncio.ensure_future(made.generate(image_request()))
    await maker.started.wait()
    assert (await made.stop({"jobId": "wf-r1-p-1"}))["ended"] is True
    assert (await making)["code"] == "CANCELLED"


async def test_stopping_an_unknown_job_says_so(folder: Path):
    made = jobs(folder)
    # Remembered, so the job is never started if it comes later.
    assert await made.stop({"jobId": "nobody"}) == {"stopping": True, "known": False}
    assert await made.stop({"jobId": "nobody", "more": 1}) == {"stopping": False, "known": False}


async def test_a_job_that_ended_before_the_stop_says_what_it_made(folder: Path):
    made = jobs(folder)
    await made.generate(image_request())
    assert await made.stop({"jobId": "wf-r1-p-1"}) == {
        "stopping": True, "known": True, "ended": True, "made": 2, "submitted": True,
    }


async def test_a_video_that_does_not_heed_the_stop_is_cut_after_its_grace(folder: Path, monkeypatch):
    monkeypatch.setattr(media_jobs, "STOP_GRACE_SECONDS", 0.05)
    maker = Maker(folder, gate=asyncio.Event())
    made = jobs(folder, video=maker)
    making = asyncio.ensure_future(made.generate(video_request()))
    await maker.started.wait()
    assert (await made.stop({"jobId": "wf-r1-v-1"}))["ended"] is True
    assert (await making)["code"] == "CANCELLED"


# ── the agent's own media layer ─────────────────────────────────────


def a_plan(kind: str, **changes: Any) -> Any:
    values = dict(kind=kind, prompt="Waves", model="fal-ai/kling/i2v", size="square", count=1,
                  sources=["data:image/png;base64,AAAA"], session_key="k", seconds=600.0)
    values.update(changes)
    return media_jobs._Plan(**values)


async def test_a_video_goes_through_the_media_layer_with_its_stop_and_time(monkeypatch, tmp_path: Path):
    import flowly.media.generate as generate

    seen: dict[str, Any] = {}

    async def resolve_model(catalog, endpoint_id, *, category):
        seen["resolved"] = (endpoint_id, category)
        return SimpleNamespace(endpoint_id=endpoint_id)

    async def generate_video(**kwargs):
        seen.update(kwargs)
        return SimpleNamespace(assets=[MediaAsset(id="a", kind="video", path=str(tmp_path / "v.mp4"))])

    monkeypatch.setattr(generate, "resolve_model", resolve_model)
    monkeypatch.setattr(generate, "generate_video", generate_video)
    stop = lambda: False  # noqa: E731
    sent: list[bool] = []
    assets = await media_jobs.make_video(settings(), a_plan("video"), stop, lambda: sent.append(True))
    assert [asset.path for asset in assets] == [str(tmp_path / "v.mp4")]
    assert seen["resolved"] == ("fal-ai/kling/i2v", "image-to-video")
    assert seen["request"] == {"prompt": "Waves", "duration_seconds": 5, "input_image": "data:image/png;base64,AAAA"}
    assert seen["explicit"] == frozenset({"input_image"})
    assert (seen["timeout_seconds"], seen["should_cancel"], seen["api_key"]) == (600.0, stop, "key")


async def test_a_model_the_catalog_refuses_is_not_a_failure_to_try_again(monkeypatch):
    import flowly.media.generate as generate

    async def resolve_model(catalog, endpoint_id, *, category):
        raise generate.GenerationError("'x' is a text-to-image model, not text-to-video.")

    monkeypatch.setattr(generate, "resolve_model", resolve_model)
    with pytest.raises(media_jobs.Refused) as refused:
        await media_jobs.make_video(settings(), a_plan("video", sources=[]), lambda: False, lambda: None)
    assert refused.value.code == "MODEL_REFUSED"


async def test_pictures_go_through_the_agents_image_client(monkeypatch, tmp_path: Path):
    import flowly.media.fal as fal

    picture = tmp_path / "img-1.png"
    picture.write_bytes(b"\x89PNG")
    seen: dict[str, Any] = {}

    async def generate_image(**kwargs):
        seen.update(kwargs)
        return {"paths": [str(picture)], "urls": [], "model": kwargs["model"], "seed": 1}

    monkeypatch.setattr(fal, "generate_image", generate_image)
    plan = a_plan("image", model="fal-ai/flux/dev", count=3, sources=[])
    note = lambda: None  # noqa: E731
    [asset] = await media_jobs.make_image(settings(), plan, lambda: False, note)
    assert seen == {"api_key": "key", "model": "fal-ai/flux/dev", "prompt": "Waves", "image_size": "square",
                    "num_images": 3, "image_urls": None, "on_submit": note}
    assert (asset.path, asset.provider, asset.model, asset.prompt) == (str(picture), "fal", "fal-ai/flux/dev", "Waves")

    async def failing(**kwargs):
        raise fal.FalError("FAL rejected the API key (401/403).")

    monkeypatch.setattr(fal, "generate_image", failing)
    with pytest.raises(media_jobs.Refused) as refused:
        await media_jobs.make_image(settings(), plan, lambda: False, note)
    assert refused.value.code == "GENERATION_FAILED" and "401" in refused.value.message


def test_a_media_id_is_given_only_for_what_media_read_serves(monkeypatch, tmp_path: Path):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    media = tmp_path / "media"
    media.mkdir()
    inside = media / "img-abc.png"
    inside.write_bytes(b"\x89PNG")
    outside = tmp_path / "img-abc.png"
    outside.write_bytes(b"\x89PNG")
    assert media_jobs._media_id(str(inside)) == "img-abc.png"
    assert media_jobs._media_id(str(outside)) == ""
    assert media_jobs._media_id(str(media / "gone.png")) == ""
