"""The agent's side of a flow's picture and video steps: ``runtime.workflow.generate``.

Only the profile host calls it (``flowly.gateway.server`` refuses everyone
else), on the gateway of the step's agent, so a picture is made with that
agent's media settings and key, lands in its media folder and is indexed in
its media library, as the agent's own ``image_generate`` / ``video_generate``
tools do. The pieces are theirs: ``fal.generate_image`` and
``generate.generate_video`` (which downloads under the media layer's rules),
``source_reference`` for the pictures an edit starts from.

A call names a job (``jobId``). A job runs in its own task, so an answer that
is lost, or a caller that goes away, does not stop it; a second call with the
same name waits for the same job instead of making another, and ``attach``
only ever waits (``JOB_UNKNOWN`` when this gateway does not know the job). An
ended job's answer is kept for ``KEEP_ENDED_SECONDS``.

Every answer is a plain dict: ``{"made": n, "files", "media", "model",
"submitted": True}`` or ``{"made": 0, "code", "error", "submitted"}``.
``submitted`` says whether the request reached the provider: from the moment
it is sent it may be paid for, whatever comes after (a failed download, a
timeout, a stop), and the host counts it so. Only a request the provider
plainly refused when it came, or one never sent, is ``False``. Nothing is
sent for a request this agent cannot serve (``MEDIA_NOT_READY``,
``VIDEO_MODEL_MISSING``, ``EDIT_MODEL_MISSING``, ``SOURCE_UNREADABLE``,
``INVALID_PARAMS``, ``BUSY``).

A job is registered under its name before anything is awaited, so a second
call or a stop that comes while it is still being prepared finds it. A stop
for a name this gateway does not know yet is remembered (``MAX_STOPPED``, for
``KEEP_ENDED_SECONDS``): a request of that name that comes after it is
refused as ``CANCELLED``, never started.
Never on a model the owner did not choose: a video with no model chosen is
refused, not given one.

``runtime.workflow.generate.stop`` stops a job: a video through
``should_cancel``, so its render is cancelled at the provider, and one that has
not ended after ``STOP_GRACE_SECONDS`` is cancelled outright (cancelling a
video's wait cancels the render too); a picture, one request that cannot be
taken back, is cancelled at once. It answers whether the job ended and
what it made.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.workflows.models import (
    DEFAULT_IMAGE_SIZE,
    IMAGE_SIZES,
    MAX_IMAGE_COUNT,
    MAX_MEDIA_PROMPT_CHARS,
    MAX_MODEL_ID_CHARS,
    MODEL_ID_PATTERN,
    VIDEO_SECONDS,
)

GENERATE = "runtime.workflow.generate"
STOP = "runtime.workflow.generate.stop"
CAPABILITY = "workflow-generate-v1"

#: How long a picture may take, the provider's answer and the downloads together.
IMAGE_SECONDS = 300.0
#: The agent's own video limit is kept within these bounds; downloads get ``DOWNLOAD_SECONDS`` more.
MIN_VIDEO_SECONDS = 60
MAX_VIDEO_SECONDS = 3600
DOWNLOAD_SECONDS = 900.0
KEEP_ENDED_SECONDS = 3600.0
MAX_JOBS = 64
STOP_GRACE_SECONDS = 9.0
STOP_CUT_SECONDS = 2.0
MAX_STOPPED = 1024
MAX_SOURCES = 8
MAX_SESSION_KEY = 256

_JOB_ID = re.compile(r"[A-Za-z0-9_-]{1,200}")
_KEYS = {
    "image": {"jobId", "kind", "prompt", "model", "size", "count", "sources", "sessionKey"},
    "video": {"jobId", "kind", "prompt", "model", "sources", "sessionKey"},
}
_NOUN = {"image": "picture", "video": "video"}


class Refused(Exception):  # noqa: N818 - an answer, not a fault
    """Nothing was made, for a reason the owner reads. ``code`` goes with it.

    ``sent`` overrides what the job knows of whether its request was sent:
    False when the provider refused it outright, so nothing is owed.
    """

    def __init__(self, code: str, message: str, *, sent: bool | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.sent = sent


def _refusal(code: str, message: str, *, submitted: bool = False) -> dict[str, Any]:
    return {"made": 0, "code": code, "error": message, "submitted": submitted}


@dataclass
class _Plan:
    kind: str
    prompt: str
    model: str
    size: str
    count: int
    sources: list[str]  # the pictures as the provider takes them (data URIs)
    session_key: str
    seconds: float  # how long the generation may take


@dataclass(eq=False)
class _Job:
    id: str
    kind: str
    task: asyncio.Task[dict[str, Any]] | None = None
    stop_requested: bool = False
    submitted: bool = False  # the request was sent to the provider: it may be paid for
    ended_at: float | None = None
    answer: dict[str, Any] | None = None


# (settings, plan, should_cancel, submitted) -> the assets it made. ``submitted``
# is called just before the request goes to the provider. Raise ``Refused`` or
# anything else for a failure.
MakeMedia = Callable[[Any, _Plan, Callable[[], bool], Callable[[], None]], Awaitable[list[Any]]]


async def make_image(
    settings: Any, plan: _Plan, should_cancel: Callable[[], bool], submitted: Callable[[], None],
) -> list[Any]:
    """The pictures, as the agent's ``image_generate`` makes them."""
    from flowly.media.assets import describe
    from flowly.media.fal import FalError, generate_image

    try:
        result = await generate_image(
            api_key=settings.api_key, model=plan.model, prompt=plan.prompt, image_size=plan.size,
            num_images=plan.count, image_urls=plan.sources or None, on_submit=submitted,
        )
    except FalError as exc:
        raise Refused(
            "GENERATION_FAILED", f"The picture could not be made: {exc}", sent=False if exc.refused else None,
        ) from exc
    return await asyncio.to_thread(
        lambda: [describe(path, provider="fal", model=plan.model, prompt=plan.prompt) for path in result["paths"]]
    )


async def make_video(
    settings: Any, plan: _Plan, should_cancel: Callable[[], bool], submitted: Callable[[], None],
) -> list[Any]:
    """The clip, as the agent's ``video_generate`` makes it."""
    from flowly.media.catalog import ModelCatalog
    from flowly.media.generate import GenerationError, generate_video, resolve_model

    category = "image-to-video" if plan.sources else "text-to-video"
    try:
        model = await resolve_model(ModelCatalog(api_key=settings.api_key), plan.model, category=category)
    except GenerationError as exc:
        raise Refused("MODEL_REFUSED", f"The video model cannot be used: {exc}") from exc
    request: dict[str, Any] = {"prompt": plan.prompt, "duration_seconds": VIDEO_SECONDS}
    explicit: set[str] = set()
    if plan.sources:
        request["input_image"] = plan.sources[0]
        explicit.add("input_image")
    try:
        result = await generate_video(
            api_key=settings.api_key, model=model, request=request, explicit=frozenset(explicit),
            timeout_seconds=plan.seconds, should_cancel=should_cancel, on_submit=submitted,
        )
    except GenerationError as exc:
        raise Refused(
            "GENERATION_FAILED", f"The video could not be made: {exc}", sent=False if exc.refused else None,
        ) from exc
    return list(result.assets)


def _read_sources(paths: list[str]) -> list[str]:
    from flowly.agent.tools.image_generate import source_reference

    return [source_reference(path) for path in paths]


def _media_id(path: str) -> str:
    """The id an app reads this file by with ``media.read``, or "" when ``media.read`` would refuse it."""
    from flowly.media.serving import resolve_media_id

    name = Path(path).name
    try:
        target, _error, _status = resolve_media_id(name)
        return name if target is not None and target == Path(path).resolve() else ""
    except OSError:
        return ""


async def _record(assets: list[Any], session_key: str) -> None:
    from flowly.media.library import SOURCE_GENERATED, record_async

    await record_async(assets, source=SOURCE_GENERATED, session_key=session_key)


def _clamp_video_seconds(value: Any) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = 900
    return max(MIN_VIDEO_SECONDS, min(MAX_VIDEO_SECONDS, seconds))


def _edit_endpoint(model: str, edit_model: str) -> str | None:
    from flowly.agent.tools.image_generate import edit_endpoint

    return edit_endpoint(model, edit_model)


class WorkflowMediaJobs:
    """The jobs of one agent's gateway."""

    def __init__(
        self,
        *,
        settings: Callable[[], Any],
        image: MakeMedia = make_image,
        video: MakeMedia = make_video,
        read_sources: Callable[[list[str]], list[str]] = _read_sources,
        record: Callable[[list[Any], str], Awaitable[None]] = _record,
        media_id: Callable[[str], str] = _media_id,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """``settings`` reads this agent's ``MediaSettings`` afresh (a key saved a moment ago counts)."""
        self._settings = settings
        self._make = {"image": image, "video": video}
        self._read_sources = read_sources
        self._record = record
        self._media_id = media_id
        self._clock = clock
        self._jobs: dict[str, _Job] = {}
        # Names stopped here, and when: a request of one of them is never started.
        self._stopped: OrderedDict[str, float] = OrderedDict()

    # ── generate ────────────────────────────────────────────────────

    async def generate(self, params: Any) -> dict[str, Any]:
        self._forget_old()
        if isinstance(params, dict) and set(params) == {"jobId", "attach"} and params.get("attach") is True:
            job_id = params.get("jobId")
            job = self._jobs.get(job_id) if isinstance(job_id, str) else None
            if job is None:
                return _refusal("JOB_UNKNOWN", "This agent does not know that job; it may have restarted.")
            return await self._answer_of(job)
        try:
            job_id, kind, request = _check(params)
        except Refused as refused:
            return _refusal(refused.code, refused.message)
        known = self._jobs.get(job_id)
        if known is not None:
            # Never a second job for one name: the same job's answer.
            return await self._answer_of(known)
        if job_id in self._stopped:
            return _refusal("CANCELLED", f"The {_NOUN[kind]} was stopped before it was made.")
        if sum(1 for job in self._jobs.values() if job.ended_at is None) >= MAX_JOBS:
            return _refusal("BUSY", "This agent is making too many pictures and videos at once; try again later.")
        # Registered before anything is awaited: a repeat or a stop finds it from here on.
        job = _Job(id=job_id, kind=kind)
        job.task = asyncio.create_task(self._start(job, kind, request), name=f"workflow-media:{job_id}")
        self._jobs[job_id] = job
        return await self._answer_of(job)

    async def _start(self, job: _Job, kind: str, request: dict[str, Any]) -> dict[str, Any]:
        """Prepare the job, then make it; a refusal or a stop before the request is sent costs nothing."""
        try:
            settings = self._settings()
            plan = await self._plan(kind, request, settings)
        except Refused as refused:
            return self._end(job, _refusal(refused.code, refused.message))
        except Exception as exc:  # noqa: BLE001 - said to the owner; nothing was sent
            logger.opt(exception=exc).warning("[workflow] job {} could not be prepared", job.id)
            return self._end(job, _refusal("GENERATION_FAILED", f"The {_NOUN[kind]} could not be prepared."))
        if job.stop_requested:
            return self._end(job, _refusal("CANCELLED", f"The {_NOUN[kind]} was stopped before it was made."))
        return await self._run(job, settings, plan)

    def _end(self, job: _Job, answer: dict[str, Any]) -> dict[str, Any]:
        job.ended_at = self._clock()
        job.answer = answer
        return answer

    async def _answer_of(self, job: _Job) -> dict[str, Any]:
        if job.answer is not None:
            return job.answer
        assert job.task is not None
        # Shielded: a caller that goes away leaves the job going, for a later attach.
        return await asyncio.shield(job.task)

    async def _plan(self, kind: str, request: dict[str, Any], settings: Any) -> _Plan:
        noun = _NOUN[kind]
        if not getattr(settings, "enabled", False) or not getattr(settings, "api_key", ""):
            raise Refused(
                "MEDIA_NOT_READY",
                f"This agent cannot make a {noun}: media generation is off or has no key. Turn it on in the "
                "agent's media settings.",
            )
        sources_given = request["sources"]
        model = request["model"]
        if kind == "video":
            animates = bool(sources_given)
            model = model or (settings.image_to_video if animates else settings.text_to_video)
            if not model:
                which = "image-to-video" if animates else "text-to-video"
                raise Refused(
                    "VIDEO_MODEL_MISSING",
                    f"This agent has no {which} model chosen. Choose one in its media settings or name it in the "
                    "step; a video never runs on a model you did not choose.",
                )
            seconds = float(_clamp_video_seconds(getattr(settings, "video_timeout_seconds", 900)))
        else:
            if sources_given and model:
                # A model the step names edits through its edit endpoint, when it has one.
                model = _edit_endpoint(model, "") or model
            elif sources_given:
                model = _edit_endpoint(settings.text_to_image, settings.image_to_image) or ""
                if not model:
                    raise Refused(
                        "EDIT_MODEL_MISSING",
                        "This agent has no model that edits pictures. Choose an image-to-image model in its media "
                        "settings or name one in the step.",
                    )
            else:
                model = model or settings.text_to_image
            seconds = IMAGE_SECONDS
        try:
            sources = await asyncio.to_thread(self._read_sources, list(sources_given)) if sources_given else []
        except (ValueError, OSError) as exc:
            raise Refused("SOURCE_UNREADABLE", f"A picture to start from cannot be read: {exc}") from exc
        size = request.get("size", "")
        if kind == "image" and not size and not sources_given:
            size = DEFAULT_IMAGE_SIZE
        return _Plan(
            kind=kind, prompt=request["prompt"], model=model, size=size,
            count=request.get("count", 1), sources=sources, session_key=request["sessionKey"], seconds=seconds,
        )

    async def _run(self, job: _Job, settings: Any, plan: _Plan) -> dict[str, Any]:
        noun = _NOUN[plan.kind]
        budget = plan.seconds + (DOWNLOAD_SECONDS if plan.kind == "video" else 0.0)

        def submitted() -> None:
            job.submitted = True

        def failed(code: str, message: str) -> dict[str, Any]:
            return _refusal(code, message, submitted=job.submitted)

        try:
            try:
                assets = await asyncio.wait_for(
                    self._make[plan.kind](settings, plan, lambda: job.stop_requested, submitted), budget,
                )
            except asyncio.CancelledError:
                if not job.stop_requested:
                    raise  # the gateway is going away
                answer = failed("CANCELLED", f"The {noun} was stopped before it was made.")
            except Refused as refused:
                if refused.sent is not None:
                    job.submitted = refused.sent
                answer = failed(
                    "CANCELLED" if job.stop_requested else refused.code,
                    f"The {noun} was stopped before it was made." if job.stop_requested else refused.message,
                )
            except asyncio.TimeoutError:
                answer = failed("GENERATION_FAILED", f"The {noun} was not made within {round(budget / 60)} minutes.")
            except Exception as exc:  # noqa: BLE001 - said to the owner as a failed step
                logger.opt(exception=exc).warning("[workflow] job {} could not make its {}", job.id, noun)
                answer = failed("GENERATION_FAILED", f"The {noun} could not be made; see the agent's log.")
            else:
                # What came back was made by the provider, whatever the maker said.
                job.submitted = True
                answer = await self._made(plan, assets)
        finally:
            job.ended_at = self._clock()
        job.answer = answer
        return answer

    async def _made(self, plan: _Plan, assets: list[Any]) -> dict[str, Any]:
        files: list[str] = []
        media: list[dict[str, Any]] = []
        for asset in assets:
            path = str(getattr(asset, "path", "") or "")
            try:
                size = os.stat(path).st_size
            except OSError:
                continue
            entry: dict[str, Any] = {
                "name": Path(path).name,
                "mime": str(getattr(asset, "mime_type", "") or "application/octet-stream"),
                "bytes": size,
            }
            media_id = self._media_id(path)
            if media_id:
                entry["mediaId"] = media_id
            poster = getattr(asset, "poster_path", None)
            poster_id = self._media_id(poster) if isinstance(poster, str) and poster else ""
            if poster_id:
                entry["posterId"] = poster_id
            files.append(path)
            media.append(entry)
        if not files:
            return _refusal(
                "GENERATION_FAILED", f"The {_NOUN[plan.kind]} was made but could not be saved.", submitted=True,
            )
        try:
            await self._record([a for a in assets if str(getattr(a, "path", "")) in files], plan.session_key)
        except Exception as exc:  # noqa: BLE001 - the library is bookkeeping; the files are made
            logger.debug("[workflow] media library record skipped: {}", exc)
        return {"made": len(files), "files": files, "media": media, "model": plan.model, "submitted": True}

    # ── stop ────────────────────────────────────────────────────────

    async def stop(self, params: Any) -> dict[str, Any]:
        job_id = params.get("jobId") if isinstance(params, dict) and set(params) == {"jobId"} else None
        if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
            return {"stopping": False, "known": False}
        self._forget_old()
        # Remembered first: a request of this name that is still on its way is never started.
        self._stopped.pop(job_id, None)
        self._stopped[job_id] = self._clock()
        while len(self._stopped) > MAX_STOPPED:
            self._stopped.popitem(last=False)
        job = self._jobs.get(job_id)
        if job is None or job.task is None:
            return {"stopping": True, "known": False}
        job.stop_requested = True
        task = job.task
        if not task.done() and job.kind == "video":
            # Its render is cancelled at the provider at the next look (``should_cancel``).
            await asyncio.wait({task}, timeout=STOP_GRACE_SECONDS)
        if not task.done():
            task.cancel()
            await asyncio.wait({task}, timeout=STOP_CUT_SECONDS)
        if not task.done():
            return {"stopping": True, "known": True, "ended": False, "submitted": job.submitted}
        answer = job.answer or {}
        made = answer.get("made") if isinstance(answer.get("made"), int) else 0
        return {"stopping": True, "known": True, "ended": True, "made": made, "submitted": job.submitted}

    def _forget_old(self) -> None:
        now = self._clock()
        for job_id, job in list(self._jobs.items()):
            if job.ended_at is not None and now - job.ended_at > KEEP_ENDED_SECONDS:
                del self._jobs[job_id]
        while self._stopped and now - next(iter(self._stopped.values())) > KEEP_ENDED_SECONDS:
            self._stopped.popitem(last=False)


def _check(params: Any) -> tuple[str, str, dict[str, Any]]:
    """``(jobId, kind, request)`` of a well-formed request; ``Refused("INVALID_PARAMS")`` otherwise."""

    def invalid(why: str) -> Refused:
        return Refused("INVALID_PARAMS", f"A flow's media request is not usable: {why}.")

    if not isinstance(params, dict):
        raise invalid("it is not an object")
    kind = params.get("kind")
    if kind not in _KEYS:
        raise invalid("kind must be image or video")
    if set(params) != _KEYS[kind]:
        raise invalid(f"it must hold exactly {', '.join(sorted(_KEYS[kind]))}")
    job_id = params["jobId"]
    if not isinstance(job_id, str) or not _JOB_ID.fullmatch(job_id):
        raise invalid("jobId must be letters, digits, '-' or '_'")
    prompt = params["prompt"]
    if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > MAX_MEDIA_PROMPT_CHARS:
        raise invalid(f"prompt must be 1 to {MAX_MEDIA_PROMPT_CHARS} characters")
    model = params["model"]
    if not isinstance(model, str) or (
        model and (len(model) > MAX_MODEL_ID_CHARS or not MODEL_ID_PATTERN.fullmatch(model))
    ):
        raise invalid("model must be a model id, or empty")
    sources = params["sources"]
    if (
        not isinstance(sources, list)
        or len(sources) > (MAX_SOURCES if kind == "image" else 1)
        or not all(isinstance(path, str) and os.path.isabs(path) for path in sources)
    ):
        raise invalid("sources must be a short list of absolute paths")
    session_key = params["sessionKey"]
    if not isinstance(session_key, str) or not session_key or len(session_key) > MAX_SESSION_KEY:
        raise invalid("sessionKey must be a conversation key")
    request = {"prompt": prompt.strip(), "model": model, "sources": list(sources), "sessionKey": session_key}
    if kind == "image":
        size, count = params["size"], params["count"]
        if not isinstance(size, str) or (size and size not in IMAGE_SIZES):
            raise invalid("size must be one of the picture sizes, or empty")
        if isinstance(count, bool) or not isinstance(count, int) or not 1 <= count <= MAX_IMAGE_COUNT:
            raise invalid(f"count must be 1 to {MAX_IMAGE_COUNT}")
        request.update(size=size, count=count)
    return job_id, kind, request
