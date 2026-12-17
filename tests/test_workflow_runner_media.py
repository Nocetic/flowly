"""The picture and video steps on the host's side: trial, daily limit, the private call and its answers."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.engine import WorkflowEngine
from flowly.workflows.media import MediaReady
from flowly.workflows.models import (
    MAX_IMAGES_PER_DAY,
    MAX_MEDIA_PROMPT_CHARS,
    MAX_VIDEOS_PER_DAY,
    MEDIA_WINDOW_SECONDS,
    Run,
    Step,
    StepOutput,
    parse_graph,
    step_view,
)
from flowly.workflows.runners.base import StepContext, StepFailed
from flowly.workflows.runners.media import GENERATE, STOP, MediaRunner, NotSent
from flowly.workflows.store import WorkflowStore
from tests.test_workflow_engine import (
    FAST,
    MANUAL,
    Recorder,
    finished,
    latest,
    save_flow,
    until,
)

NOW = 50_000_000.0
DAY = MEDIA_WINDOW_SECONDS
READY = MediaReady(known=True, text_to_image="fal-ai/flux/dev", edit="fal-ai/flux/dev/image-to-image",
                   text_to_video="fal-ai/kling/t2v", image_to_video="fal-ai/kling/i2v")


class Clock:
    def __init__(self, now: float = NOW) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Agent:
    """The named agent's gateway as the runner reaches it: answers in order, every call kept."""

    def __init__(self, *answers: Any) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, str, dict[str, Any], float]] = []

    async def __call__(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        self.calls.append((profile, method, params, timeout))
        answer = self.answers.pop(0) if self.answers else made(1)
        if isinstance(answer, BaseException):
            raise answer
        if callable(answer):
            return await answer(params)
        return answer

    def generations(self) -> list[dict[str, Any]]:
        return [params for _p, method, params, _t in self.calls if method == GENERATE]


def made(count: int, *, kind: str = "image", model: str = "fal-ai/flux/dev", home: str = "/home/mira/media") -> dict:
    extension = "png" if kind == "image" else "mp4"
    names = [f"{'img' if kind == 'image' else 'vid'}-{index}.{extension}" for index in range(count)]
    return {
        "made": count,
        "files": [f"{home}/{name}" for name in names],
        "media": [
            {"name": name, "mime": f"{kind}/{extension}", "bytes": 1000 + index, "mediaId": name}
            for index, name in enumerate(names)
        ],
        "model": model,
    }


def refused(code: str, error: str = "It cannot be made.", *, submitted: bool = False) -> dict:
    return {"made": 0, "code": code, "error": error, "submitted": submitted}


@pytest.fixture
def store(tmp_path: Path) -> WorkflowStore:
    # The ledger needs no flow record; the engine tests save their own flow.
    return WorkflowStore(tmp_path / "workflows" / "workflows.sqlite3")


def runner(agent: Agent, store: WorkflowStore, *, clock: Clock | None = None, ready: MediaReady = READY,
           profiles: tuple[str, ...] = ("mira",)) -> MediaRunner:
    return MediaRunner(
        agent, ledger=lambda: store, media_ready=lambda profile: ready,
        profiles=lambda: profiles, now=clock or Clock(),
    )


GRAPH = {
    "formatVersion": 1,
    "nodes": [
        {"id": "w", "ref": "start", "kind": "when", "config": {}},
        {"id": "a", "ref": "idea", "kind": "agent", "config": {"profile": "mira", "task": "Think."}},
        {"id": "p", "ref": "pic", "kind": "image", "config": {"profile": "mira", "prompt": "A lighthouse"}},
        {"id": "v", "ref": "clip", "kind": "video", "config": {"profile": "mira", "prompt": "Waves"}},
    ],
    "edges": [],
}


def context(kind: str = "image", *, config: dict[str, Any] | None = None, inputs: dict[str, StepOutput] | None = None,
            trial: bool = False, attempt: int = 1, ties: list[dict] | None = None, run_id: str = "r1") -> StepContext:
    raw = {**GRAPH, "nodes": [dict(node) for node in GRAPH["nodes"]]}
    node_id = "p" if kind == "image" else "v"
    for node in raw["nodes"]:
        if node["id"] == node_id and config is not None:
            node["config"] = {"profile": "mira", **config}
    graph = parse_graph(raw)
    run = Run(id=run_id, workflow_id="wf1", revision=1, graph=graph, trigger=MANUAL,
              mode="trial" if trial else "live", status="running", started_at=NOW)
    kept = ties if ties is not None else []

    async def tie(data: dict[str, Any]) -> None:
        kept.append(data)

    return StepContext(
        run=run, node=graph.node(node_id), attempt=attempt, inputs=inputs or {},
        session_key=f"desktop:profile-flow:{run_id}:{node_id}", idempotency_key=f"wf-{run_id}-{node_id}-{attempt}",
        trial=trial, tie=tie,
    )


def counted(store: WorkflowStore, kind: str = "image") -> int:
    return store.media_made("wf1", kind, since=NOW - DAY)


# ── a trial ─────────────────────────────────────────────────────────


async def test_a_trial_says_what_it_would_make_and_spends_nothing(store):
    agent = Agent()
    output = await runner(agent, store).run(context(config={"prompt": "A lighthouse", "count": 3}, trial=True))
    assert agent.calls == []
    assert counted(store) == 0
    assert output.files == []
    assert output.detail == {"wouldGenerate": {"kind": "image", "prompt": "A lighthouse", "count": 3,
                                               "model": "fal-ai/flux/dev"}}
    assert "trial" in output.text.lower()


async def test_a_video_trial_names_its_length_and_the_model_it_would_use(store):
    agent = Agent()
    pictures = StepOutput(files=["/home/mira/media/img-1.png"])
    output = await runner(agent, store).run(
        context("video", config={"prompt": "Waves", "from": "pic"}, inputs={"pic": pictures}, trial=True)
    )
    assert agent.calls == []
    assert output.detail["wouldGenerate"] == {"kind": "video", "prompt": "Waves", "seconds": 5,
                                              "model": "fal-ai/kling/i2v"}
    named = await runner(agent, store).run(context("video", config={"prompt": "Waves", "model": "x/y"}, trial=True))
    assert named.detail["wouldGenerate"]["model"] == "x/y"


async def test_a_trial_fills_in_the_prompt_and_reads_its_sources(store):
    agent = Agent()
    output = await runner(agent, store).run(context(
        config={"prompt": "Draw {{idea}}", "from": "idea"},
        inputs={"idea": StepOutput(text="a red kite", files=["/tmp/kite.png"])}, trial=True,
    ))
    assert output.detail["wouldGenerate"]["prompt"] == "Draw a red kite"
    assert output.detail["wouldGenerate"]["model"] == "fal-ai/flux/dev/image-to-image"
    # A step that gave no picture is said in the trial too, before anything is spent live.
    with pytest.raises(StepFailed):
        await runner(agent, store).run(context(
            config={"prompt": "Draw", "from": "idea"},
            inputs={"idea": StepOutput(text="a red kite", files=["/tmp/notes.txt"])}, trial=True,
        ))
    assert agent.calls == []


# ── a live picture ──────────────────────────────────────────────────


async def test_a_live_picture_asks_the_agent_once_and_returns_its_files(store):
    agent = Agent(made(2))
    output = await runner(agent, store).run(context(config={"prompt": "A lighthouse", "count": 2, "size": "square"}))
    assert agent.calls == [("mira", GENERATE, {
        "jobId": "wf-r1-p-1", "kind": "image", "prompt": "A lighthouse", "model": "", "size": "square",
        "count": 2, "sources": [], "sessionKey": "desktop:profile-flow:r1:p",
    }, agent.calls[0][3])]
    assert agent.calls[0][3] >= 300
    assert output.files == ["/home/mira/media/img-0.png", "/home/mira/media/img-1.png"]
    assert output.detail == {
        "media": [
            {"name": "img-0.png", "mime": "image/png", "bytes": 1000, "mediaId": "img-0.png"},
            {"name": "img-1.png", "mime": "image/png", "bytes": 1001, "mediaId": "img-1.png"},
        ],
        "model": "fal-ai/flux/dev",
        "profile": "mira",
    }
    assert output.fields == {}
    assert output.text == "2 images, model fal-ai/flux/dev"
    assert counted(store) == 2


async def test_the_step_is_tied_to_its_job_before_the_agent_is_asked(store):
    ties: list[dict] = []

    async def answer(params: dict) -> dict:
        assert ties == [{"media": {"profile": "mira", "jobId": "wf-r1-p-1"}}]
        return made(1)

    await runner(Agent(answer), store).run(context(ties=ties))
    assert len(ties) == 1


async def test_the_prompt_takes_the_values_of_earlier_steps(store):
    agent = Agent(made(1))
    await runner(agent, store).run(context(
        config={"prompt": "Draw {{idea}} in {{idea.colour}}"},
        inputs={"idea": StepOutput(text="a kite", fields={"colour": "red"})},
    ))
    assert agent.generations()[0]["prompt"] == "Draw a kite in red"


async def test_a_prompt_that_grows_too_long_or_names_nothing_fails_before_any_call(store):
    agent = Agent()
    with pytest.raises(StepFailed) as long:
        await runner(agent, store).run(context(
            config={"prompt": "Draw {{idea}}"}, inputs={"idea": StepOutput(text="x" * MAX_MEDIA_PROMPT_CHARS)},
        ))
    assert str(MAX_MEDIA_PROMPT_CHARS) in long.value.reason
    with pytest.raises(StepFailed):
        await runner(agent, store).run(context(config={"prompt": "Draw {{idea}}"}))
    with pytest.raises(StepFailed):
        await runner(agent, store).run(context(config={"prompt": "{{idea}}"}, inputs={"idea": StepOutput(text="  ")}))
    assert agent.calls == []
    assert counted(store) == 0


async def test_an_edit_sends_the_pictures_of_the_step_it_takes_them_from(store):
    agent = Agent(made(1))
    pictures = StepOutput(files=["/m/a.png", "/m/notes.txt", "/m/b.JPG", "/m/c.webp", "/m/clip.mp4"])
    await runner(agent, store).run(context(config={"prompt": "Brighter", "from": "pic0"}, inputs={"pic0": pictures}))
    assert agent.generations()[0]["sources"] == ["/m/a.png", "/m/b.JPG", "/m/c.webp"]


async def test_an_edit_sends_at_most_eight_pictures(store):
    agent = Agent(made(1))
    pictures = StepOutput(files=[f"/m/{index}.png" for index in range(12)])
    await runner(agent, store).run(context(config={"prompt": "One", "from": "many"}, inputs={"many": pictures}))
    assert agent.generations()[0]["sources"] == [f"/m/{index}.png" for index in range(8)]


async def test_a_step_that_gave_no_pictures_fails_the_edit_before_any_call(store):
    agent = Agent()
    for inputs in ({}, {"idea": StepOutput(text="words", files=["/m/notes.txt"])}):
        with pytest.raises(StepFailed) as failed:
            await runner(agent, store).run(context(config={"prompt": "x", "from": "idea"}, inputs=inputs))
        assert "picture" in failed.value.reason
    assert agent.calls == []


# ── a live video ────────────────────────────────────────────────────


async def test_a_video_from_a_picture_animates_its_first_picture(store):
    agent = Agent(made(1, kind="video", model="fal-ai/kling/i2v"))
    pictures = StepOutput(files=["/m/notes.txt", "/m/a.png", "/m/b.png"])
    output = await runner(agent, store).run(
        context("video", config={"prompt": "Waves", "from": "pic"}, inputs={"pic": pictures})
    )
    params = agent.generations()[0]
    assert params == {"jobId": "wf-r1-v-1", "kind": "video", "prompt": "Waves", "model": "",
                      "sources": ["/m/a.png"], "sessionKey": "desktop:profile-flow:r1:v"}
    assert agent.calls[0][3] > 3600
    assert output.files == ["/home/mira/media/vid-0.mp4"]
    assert output.text == "1 video, model fal-ai/kling/i2v"
    assert counted(store, "video") == 1


async def test_a_video_without_from_is_made_from_the_prompt(store):
    agent = Agent(made(1, kind="video"))
    await runner(agent, store).run(context("video", config={"prompt": "Waves", "model": "fal-ai/kling/t2v"}))
    params = agent.generations()[0]
    assert (params["sources"], params["model"]) == ([], "fal-ai/kling/t2v")


# ── the daily limit ─────────────────────────────────────────────────


def fill(store: WorkflowStore, number: int, *, kind: str = "image", at: float = NOW - 3600) -> None:
    grant = store.reserve_media(workflow_id="wf1", run_id="old", node_id="x", attempt=1, kind=kind,
                                asked=number, limit=100, at=at)
    assert grant.granted


async def test_a_picture_over_the_days_limit_fails_with_the_code_and_when_it_may_make_more(store):
    fill(store, MAX_IMAGES_PER_DAY - 2)
    agent = Agent()
    with pytest.raises(StepFailed) as failed:
        await runner(agent, store).run(context(config={"prompt": "x", "count": 3}))
    assert failed.value.code == "MEDIA_DAILY_LIMIT"
    assert failed.value.retryable is False
    assert "20 pictures" in failed.value.reason and "23 hours" in failed.value.reason
    assert agent.calls == []
    # Two still fit.
    await runner(Agent(made(2)), store).run(context(config={"prompt": "x", "count": 2}))
    assert counted(store) == MAX_IMAGES_PER_DAY


async def test_videos_have_their_own_smaller_limit(store):
    fill(store, MAX_VIDEOS_PER_DAY, kind="video", at=NOW - DAY + 90)
    with pytest.raises(StepFailed) as failed:
        await runner(Agent(), store).run(context("video", config={"prompt": "x"}))
    assert failed.value.code == "MEDIA_DAILY_LIMIT"
    assert "3 videos" in failed.value.reason and "2 minutes" in failed.value.reason
    await runner(Agent(made(4)), store).run(context(config={"prompt": "x", "count": 4}))


async def test_the_limit_frees_up_as_the_day_moves_on(store):
    fill(store, MAX_IMAGES_PER_DAY, at=NOW - 100)
    clock = Clock(NOW)
    with pytest.raises(StepFailed):
        await runner(Agent(), store, clock=clock).run(context(config={"prompt": "x"}))
    clock.now = NOW - 100 + DAY + 1
    await runner(Agent(made(1)), store, clock=clock).run(context(config={"prompt": "x"}))


# ── the agent's answers ─────────────────────────────────────────────


@pytest.mark.parametrize("code,retryable", [
    ("MEDIA_NOT_READY", False), ("VIDEO_MODEL_MISSING", False), ("EDIT_MODEL_MISSING", False),
    ("GENERATION_FAILED", True),
])
async def test_an_agent_that_made_nothing_fails_the_step_and_counts_nothing(store, code, retryable):
    agent = Agent(refused(code, "The fal key was refused."))
    with pytest.raises(StepFailed) as failed:
        await runner(agent, store).run(context(config={"prompt": "x", "count": 4}))
    assert failed.value.reason == "The fal key was refused."
    assert failed.value.retryable is retryable
    assert failed.value.code == ("" if code == "GENERATION_FAILED" else code)
    assert counted(store) == 0


@pytest.mark.parametrize("lost", [
    asyncio.TimeoutError(), ProfileHostError("PROFILE_RPC_TIMEOUT", "timed out", retryable=True),
    ConnectionResetError("gone"), ProfileHostError("PROFILE_STOPPED", "stopped"),
])
async def test_a_lost_answer_counts_what_was_asked_and_is_not_tried_again(store, lost):
    with pytest.raises(StepFailed) as failed:
        await runner(Agent(lost), store).run(context(config={"prompt": "x", "count": 3}))
    assert failed.value.retryable is False
    assert "media library" in failed.value.reason
    assert counted(store) == 3


async def test_a_call_that_never_left_counts_nothing_and_may_be_tried_again(store):
    with pytest.raises(StepFailed) as failed:
        await runner(Agent(NotSent("The agent could not be started.")), store).run(context(config={"prompt": "x"}))
    assert failed.value.retryable is True
    assert failed.value.reason == "The agent could not be started."
    assert counted(store) == 0


@pytest.mark.parametrize("answer", [
    None, "done", {"made": 2, "files": ["/m/a.png"], "media": [{}], "model": "m"},
    {"made": 1, "files": ["relative.png"], "media": [{"name": "relative.png", "mime": "image/png", "bytes": 1}]},
    {"made": 1, "files": ["/m/a.png"], "media": []},
    {"made": 0},
])
async def test_an_answer_that_makes_no_sense_is_treated_as_lost(store, answer):
    with pytest.raises(StepFailed) as failed:
        await runner(Agent(answer), store).run(context(config={"prompt": "x", "count": 2}))
    assert failed.value.retryable is False
    assert counted(store) == 2


async def test_the_media_entries_keep_only_what_the_apps_read(store):
    answer = made(1)
    answer["media"][0].update({"mediaId": 7, "posterId": "img-0.jpg", "secret": "x"})
    output = await runner(Agent(answer), store).run(context(config={"prompt": "x"}))
    assert output.detail["media"] == [{"name": "img-0.png", "mime": "image/png", "bytes": 1000,
                                       "posterId": "img-0.jpg"}]


async def test_an_agent_that_no_longer_exists_fails_before_anything_is_counted(store):
    agent = Agent()
    with pytest.raises(StepFailed):
        await runner(agent, store, profiles=("ozan",)).run(context(config={"prompt": "x"}))
    assert agent.calls == [] and counted(store) == 0


# ── stop and restart ────────────────────────────────────────────────


def a_step(tie: dict | None, *, attempt: int = 1) -> Step:
    return Step(run_id="r1", node_id="p", attempt=attempt, status="running", started_at=NOW, tie=tie or {})


async def test_a_stop_asks_the_agent_to_stop_the_job_and_counts_what_it_ended_with(store):
    store.reserve_media(workflow_id="wf1", run_id="r1", node_id="p", attempt=1, kind="image", asked=4,
                        limit=20, at=NOW)
    agent = Agent({"stopping": True, "ended": True, "made": 0, "submitted": False})
    await runner(agent, store).stop(a_step({"media": {"profile": "mira", "jobId": "wf-r1-p-1"}}))
    assert [(c[0], c[1], c[2]) for c in agent.calls] == [("mira", STOP, {"jobId": "wf-r1-p-1"})]
    assert agent.calls[0][3] < 15
    # Stopped before its request was sent: nothing was paid for.
    assert counted(store) == 0
    store.reserve_media(workflow_id="wf1", run_id="r1", node_id="p", attempt=2, kind="image", asked=4,
                        limit=20, at=NOW)
    paid = Agent({"stopping": True, "ended": True, "made": 0, "submitted": True})
    await runner(paid, store).stop(a_step({"media": {"profile": "mira", "jobId": "wf-r1-p-2"}}, attempt=2))
    # Stopped after it was sent: it may be paid for, so it counts.
    assert counted(store) == 4


async def test_a_stop_that_cannot_reach_the_agent_never_raises_and_keeps_the_count(store):
    store.reserve_media(workflow_id="wf1", run_id="r1", node_id="p", attempt=1, kind="image", asked=4,
                        limit=20, at=NOW)
    for answer in (ProfileHostError("PROFILE_OFFLINE", "offline"), {"stopping": True, "ended": False}):
        await runner(Agent(answer), store).stop(a_step({"media": {"profile": "mira", "jobId": "wf-r1-p-1"}}))
    await runner(Agent(), store).stop(a_step(None))
    assert counted(store) == 4


async def test_after_a_restart_the_step_takes_up_its_job_without_starting_another(store):
    store.reserve_media(workflow_id="wf1", run_id="r1", node_id="p", attempt=1, kind="image", asked=2,
                        limit=20, at=NOW)
    agent = Agent(made(2))
    ctx = context(config={"prompt": "x", "count": 2})
    output = await runner(agent, store).reattach(ctx, a_step({"media": {"profile": "mira", "jobId": "wf-r1-p-1"}}))
    assert agent.calls[0][1:3] == (GENERATE, {"jobId": "wf-r1-p-1", "attach": True})
    assert output is not None and len(output.files) == 2
    assert counted(store) == 2


async def test_a_job_the_agent_no_longer_knows_is_interrupted_and_still_counted(store):
    store.reserve_media(workflow_id="wf1", run_id="r1", node_id="p", attempt=1, kind="image", asked=2,
                        limit=20, at=NOW)
    ctx = context(config={"prompt": "x", "count": 2})
    for answer in (refused("JOB_UNKNOWN"), NotSent("down"), asyncio.TimeoutError()):
        assert await runner(Agent(answer), store).reattach(
            ctx, a_step({"media": {"profile": "mira", "jobId": "wf-r1-p-1"}})
        ) is None
    assert counted(store) == 2


async def test_a_step_cut_before_its_job_was_sent_counts_nothing_after_a_restart(store):
    store.reserve_media(workflow_id="wf1", run_id="r1", node_id="p", attempt=1, kind="image", asked=2,
                        limit=20, at=NOW)
    agent = Agent()
    assert await runner(agent, store).reattach(context(config={"prompt": "x"}), a_step(None)) is None
    assert agent.calls == []
    assert counted(store) == 0


async def test_a_trial_after_a_restart_is_still_a_trial(store):
    agent = Agent()
    output = await runner(agent, store).reattach(context(trial=True), a_step(None))
    assert output is not None and "wouldGenerate" in output.detail
    assert agent.calls == []


# ── through the engine ──────────────────────────────────────────────


def media_engine(store: WorkflowStore, media: MediaRunner) -> WorkflowEngine:
    recorder = Recorder()
    return WorkflowEngine(store, {"image": media, "video": media}, on_event=recorder.on_event,
                          notify=recorder.notify, backoff=FAST)


def picture_flow(store: WorkflowStore, **config: Any) -> None:
    save_flow(store, {"formatVersion": 1, "nodes": [
        {"id": "w", "ref": "start", "kind": "when", "config": {}},
        {"id": "p", "ref": "pic", "kind": "image", "config": {"profile": "mira", "prompt": "x", **config}},
    ], "edges": [{"id": "e1", "from": "w", "port": "out", "to": "p"}], "marks": []})


async def test_the_limit_counts_across_runs_and_the_failed_step_carries_its_code(store):
    picture_flow(store, count=4)
    agent = Agent(*[made(4) for _ in range(5)])
    media = MediaRunner(agent, ledger=lambda: store, profiles=lambda: ("mira",))
    engine = media_engine(store, media)
    for _ in range(5):
        run = await engine.start_run("wf1", trigger=MANUAL)
        assert await finished(engine, run.id) == "done"
    sixth = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, sixth.id) == "failed"
    step = latest(engine, sixth.id)["p"]
    assert step.error_code == "MEDIA_DAILY_LIMIT"
    assert step_view(step)["errorCode"] == "MEDIA_DAILY_LIMIT"
    assert len(agent.generations()) == 5
    await engine.shutdown()


async def test_each_try_of_a_retried_step_counts_what_it_made(store):
    picture_flow(store, count=4, retry=3)
    # A first try the provider failed made nothing; the second made four.
    agent = Agent(refused("GENERATION_FAILED"), made(4), refused("GENERATION_FAILED"), made(4))
    media = MediaRunner(agent, ledger=lambda: store, profiles=lambda: ("mira",))
    engine = media_engine(store, media)
    run = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, run.id) == "done"
    assert counted_now(store) == 4
    again = await engine.start_run("wf1", trigger=MANUAL)
    assert await finished(engine, again.id) == "done"
    assert counted_now(store) == 8
    assert [params["jobId"] for params in agent.generations()] == [
        f"wf-{run.id}-p-1", f"wf-{run.id}-p-2", f"wf-{again.id}-p-1", f"wf-{again.id}-p-2",
    ]
    await engine.shutdown()


def counted_now(store: WorkflowStore) -> int:
    import time

    return store.media_made("wf1", "image", since=time.time() - DAY)


async def test_stopping_a_run_stops_the_video_on_the_agent(store):
    save_flow(store, {"formatVersion": 1, "nodes": [
        {"id": "w", "ref": "start", "kind": "when", "config": {}},
        {"id": "v", "ref": "clip", "kind": "video", "config": {"profile": "mira", "prompt": "x"}},
    ], "edges": [{"id": "e1", "from": "w", "port": "out", "to": "v"}], "marks": []})
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def long_video(params: dict) -> dict:
        started.set()
        await stopped.wait()
        return refused("CANCELLED", "The video was stopped.")

    async def stop_answer(params: dict) -> dict:
        stopped.set()
        return {"stopping": True, "ended": True, "made": 0}

    agent = Agent(long_video, stop_answer)
    media = MediaRunner(agent, ledger=lambda: store, profiles=lambda: ("mira",))
    engine = media_engine(store, media)
    run = await engine.start_run("wf1", trigger=MANUAL)
    await asyncio.wait_for(started.wait(), 5)
    await until(lambda: bool(latest(engine, run.id)["v"].tie))
    await engine.stop_run(run.id)
    assert [(c[1], c[2]) for c in agent.calls][1] == (STOP, {"jobId": f"wf-{run.id}-v-1"})
    assert latest(engine, run.id)["v"].status == "stopped"
    assert store.media_made("wf1", "video", since=0) == 0
    await engine.shutdown()


async def test_an_edit_keeps_the_shape_of_its_picture_unless_the_step_names_a_size(store):
    agent = Agent(made(1), made(1), made(1))
    pictures = {"pic0": StepOutput(files=["/m/a.png"])}
    await runner(agent, store).run(context(config={"prompt": "x", "from": "pic0"}, inputs=pictures))
    await runner(agent, store).run(context(config={"prompt": "x", "from": "pic0", "size": "square"}, inputs=pictures))
    await runner(agent, store).run(context(config={"prompt": "x"}))
    assert [params["size"] for params in agent.generations()] == ["", "square", "landscape_4_3"]
