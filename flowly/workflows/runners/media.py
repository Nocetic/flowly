"""The ``image`` and ``video`` steps: pictures and clips made by the step's agent.

The agent does the work, on its own gateway, with its own media settings,
key, folder and library: the runner asks it through the host-only
``runtime.workflow.generate`` (``generate``, the host's call into the agent)
and the agent answers with the files it made. The answer is either
``{"made": n, "files", "media", "model"}`` (n files, absolute paths on this
computer, ``media`` one entry each in the same order) or ``{"made": 0,
"code", "error"}``. A job is named by the step's idempotency key
(``wf-<run>-<node>-<attempt>``): the agent never starts two for one name.

A trial makes nothing and asks nobody: it fills in the prompt, finds the
pictures it would start from, and says what it would make
(``detail.wouldGenerate``).

The daily limit (``MAX_IMAGES_PER_DAY`` / ``MAX_VIDEOS_PER_DAY`` a flow in any
24 hours) is counted in the store's ledger. A try is reserved there before
the agent is asked, in the same transaction that checks the limit. A try
whose request reached the provider may be paid for, whatever came after it
(a failed download, a timeout, a stop): it counts at least what it asked for
and is never tried again by itself. The agent's answer says so
(``submitted``; an answer that does not say counts as sent). So does an
answer that was lost (a timeout, a closed connection, an answer that makes
no sense): such a step says to look in the agent's media library. Only a
try that provably never reached the provider counts nothing and may be tried
again: a call that never left (``NotSent``), a tie that was refused, or an
agent that says it sent nothing.

The step is tied to its job (``{"media": {"profile", "jobId"}}``) before the
agent is asked, and a tie that is refused (the step was stopped meanwhile)
sends nothing. ``stop`` asks the agent to stop the job
(``runtime.workflow.generate.stop``): a video is cancelled at the provider,
not merely left. The job's name follows from the step (``wf-<run>-<node>-
<attempt>``), so a stop finds a job whose tie it cannot read. After a restart ``reattach`` asks for the same job with
``attach``: the agent answers it as it ended, or says it does not know it
(it restarted too), and then the step is interrupted for the owner, never
sent again.
"""

from __future__ import annotations

import asyncio
import os
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable, Mapping
from typing import Any, Protocol

from loguru import logger

from flowly.media.assets import guess_mime
from flowly.workflows.media import MediaReady, media_config
from flowly.workflows.models import (
    MAX_IMAGES_PER_DAY,
    MAX_MEDIA_PROMPT_CHARS,
    MAX_VIDEOS_PER_DAY,
    MEDIA_WINDOW_SECONDS,
    STEP_ERROR_CODES,
    VIDEO_SECONDS,
    GraphError,
    Node,
    Step,
    StepOutput,
)
from flowly.workflows.refs import render
from flowly.workflows.runners.base import StepContext, StepFailed

GENERATE = "runtime.workflow.generate"
STOP = "runtime.workflow.generate.stop"
#: A named agent's runtime advertises this when it answers both calls.
CAPABILITY = "workflow-generate-v1"

#: The most pictures one edit starts from (``image_generate.MAX_SOURCE_IMAGES``).
MAX_SOURCES = 8
#: How long the host waits for the agent's answer: above the agent's own
#: limits (``flowly.workflows.media_jobs``), so its answer, not this wait, ends the step.
IMAGE_WAIT_SECONDS = 360.0
VIDEO_WAIT_SECONDS = 3600.0 + 900.0 + 60.0
STOP_WAIT_SECONDS = 12.0

LIMITS = {"image": MAX_IMAGES_PER_DAY, "video": MAX_VIDEOS_PER_DAY}
GONE = "This agent no longer exists."
PAID = " It reached the provider, so it counts toward the day's limit and is not tried again by itself."
LOST = (
    "The agent did not answer, so it is not known whether it made the {what}. Look in the agent's "
    "media library before running the step again; this try counts toward the day's limit."
)
NOT_COUNTED = "The step could not count what it makes, so it made nothing: {why}"
TIE_FAILED = "The step could not record its job, so it made nothing."
# The agent's answers after which trying again may help.
_RETRYABLE = frozenset({"GENERATION_FAILED"})
_REMEMBERED = 256
_MEDIA_KEYS = {"name": str, "mime": str, "bytes": int, "mediaId": str, "posterId": str}
_NOUNS = {"image": ("image", "images", "pictures"), "video": ("video", "videos", "videos")}


class NotSent(Exception):  # noqa: N818 - a plain outcome the host reports
    """The call never reached the agent, so it made nothing. ``reason`` is said to the owner."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class Ledger(Protocol):
    def reserve_media(self, **kwargs: Any) -> Any: ...

    def settle_media(
        self, run_id: str, node_id: str, attempt: int, *, made: int, at: float, submitted: bool = True,
    ) -> None: ...


# (profile, method, params, timeout) -> the agent's answer.
Generate = Callable[[str, str, dict[str, Any], float], Awaitable[Any]]


def _is_picture(path: str) -> bool:
    mime = guess_mime(path)
    return mime.startswith("image/") and mime != "image/svg+xml"


def _count_words(kind: str, number: int) -> str:
    one, many, _ = _NOUNS[kind]
    return f"{number} {one if number == 1 else many}"


def _in(seconds: float) -> str:
    """A wait as a person says it: "2 minutes", "about 3 hours"."""
    minutes = max(1, int(-(-seconds // 60)))
    if minutes < 90:
        return f"{minutes} minute{'s' if minutes != 1 else ''}"
    hours = round(minutes / 60)
    return f"about {hours} hour{'s' if hours != 1 else ''}"


def _clean_media(entry: Any) -> dict[str, Any] | None:
    """An entry of ``detail.media`` with only the keys the apps read, or None when it lacks one it needs."""
    if not isinstance(entry, Mapping):
        return None
    kept: dict[str, Any] = {}
    for key, kind in _MEDIA_KEYS.items():
        value = entry.get(key)
        if isinstance(value, kind) and not isinstance(value, bool) and value != "":
            kept[key] = value
    if not all(key in kept for key in ("name", "mime", "bytes")) or kept["bytes"] < 0:
        return None
    return kept


class MediaRunner:
    """Runs ``image`` and ``video`` steps through the step's agent."""

    def __init__(
        self,
        generate: Generate,
        *,
        ledger: Callable[[], Ledger],
        media_ready: Callable[[str], MediaReady] | None = None,
        profiles: Callable[[], Iterable[str]] | None = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        """``ledger`` gives the store the limit is counted in; ``media_ready`` an agent's
        media settings as the save checks read them (the model a trial names)."""
        self._generate = generate
        self._ledger = ledger
        self._media_ready = media_ready
        self._profiles = profiles
        self._now = now
        # The agent of each try this runner asked for, by (run, node, attempt):
        # a stop finds it even when the step's tie was not saved.
        self._asked: OrderedDict[tuple[str, str, int], str] = OrderedDict()

    # ── run ─────────────────────────────────────────────────────────

    async def run(self, ctx: StepContext) -> StepOutput:
        node = ctx.node
        kind = node.kind
        profile, prompt, settings, sources = self._plan(ctx)
        if ctx.trial:
            return self._trial(node, profile, prompt, settings, sources)
        if not self._exists(profile):
            raise StepFailed(GONE)
        count = settings.get("count", 1)
        self._reserve(ctx, kind, count)
        self._remember(ctx.run.id, node.id, ctx.attempt, profile)
        try:
            await ctx.tie({"media": {"profile": profile, "jobId": ctx.idempotency_key}})
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - nothing was sent: count nothing
            # Also a tie the engine refused because the step was stopped meanwhile.
            logger.info("Workflow media step: step {} was not tied ({}); nothing sent", node.id, exc)
            self._settle(ctx.run.id, node.id, ctx.attempt, 0, submitted=False)
            raise StepFailed(TIE_FAILED) from exc
        params: dict[str, Any] = {
            "jobId": ctx.idempotency_key,
            "kind": kind,
            "prompt": prompt,
            "model": settings["model"],
        }
        if kind == "image":
            params.update(size=settings["size"], count=count)
        params.update(sources=sources, sessionKey=ctx.session_key)
        return await self._ask(ctx, profile, params, count)

    def _plan(self, ctx: StepContext) -> tuple[str, str, dict[str, Any], list[str]]:
        """The agent, the filled-in prompt, the settings and the pictures it starts from."""
        node = ctx.node
        config = node.config
        profile = config.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise StepFailed("This step has no agent: choose the agent that makes its media.")
        try:
            settings = media_config(node)
        except GraphError as error:
            raise StepFailed(error.message) from error
        raw = config.get("prompt")
        if not isinstance(raw, str) or not raw.strip():
            raise StepFailed("This step has no prompt: say what to make.")
        try:
            prompt = render(raw, ctx.inputs).strip()
        except GraphError as error:
            raise StepFailed(error.message) from error
        if not prompt:
            raise StepFailed("This step's prompt came out empty once its values were filled in.")
        if len(prompt) > MAX_MEDIA_PROMPT_CHARS:
            raise StepFailed(
                f"This step's prompt is {len(prompt):,} characters once its values are filled in; a model "
                f"takes at most {MAX_MEDIA_PROMPT_CHARS}. Use fewer or shorter values."
            )
        sources = self._sources(ctx, settings["from"])
        if sources and node.kind == "image" and config.get("size") is None:
            # An edit keeps the shape of the picture it starts from unless the step says otherwise.
            settings["size"] = ""
        return profile.strip(), prompt, settings, sources

    @staticmethod
    def _sources(ctx: StepContext, source: str) -> list[str]:
        if not source:
            return []
        output = ctx.inputs.get(source)
        pictures = [path for path in (output.files if output is not None else []) if _is_picture(path)]
        if not pictures:
            upstream = ctx.run.graph.by_ref(source)
            label = (upstream.name.strip() if upstream is not None else "") or source
            raise StepFailed(f'Step "{label}" gave no picture for this step to start from.')
        if ctx.node.kind == "video":
            return pictures[:1]
        if len(pictures) > MAX_SOURCES:
            logger.info("Workflow media step {}: {} pictures given, the first {} used",
                        ctx.node.id, len(pictures), MAX_SOURCES)
        return pictures[:MAX_SOURCES]

    def _trial(
        self, node: Node, profile: str, prompt: str, settings: dict[str, Any], sources: list[str],
    ) -> StepOutput:
        model = settings["model"] or self._default_model(node.kind, profile, bool(sources))
        would: dict[str, Any] = {"kind": node.kind, "prompt": prompt}
        if node.kind == "image":
            would["count"] = settings["count"]
            what = _count_words("image", settings["count"])
        else:
            would["seconds"] = VIDEO_SECONDS
            what = f"a {VIDEO_SECONDS}-second video"
        would["model"] = model
        named = f" with {model}" if model else ""
        return StepOutput(
            text=f"A trial makes nothing: this step would make {what}{named}.",
            detail={"wouldGenerate": would},
        )

    def _default_model(self, kind: str, profile: str, from_pictures: bool) -> str:
        if self._media_ready is None:
            return ""
        try:
            ready = self._media_ready(profile)
        except Exception as exc:  # noqa: BLE001 - a trial's model is a courtesy
            logger.warning("Workflow media step: could not read the media settings of {}: {}", profile, exc)
            return ""
        if kind == "video":
            return ready.image_to_video if from_pictures else ready.text_to_video
        return ready.edit if from_pictures else ready.text_to_image

    # ── the limit ───────────────────────────────────────────────────

    def _reserve(self, ctx: StepContext, kind: str, count: int) -> None:
        limit = LIMITS[kind]
        now = self._now()
        try:
            answer = self._ledger().reserve_media(
                workflow_id=ctx.run.workflow_id, run_id=ctx.run.id, node_id=ctx.node.id, attempt=ctx.attempt,
                kind=kind, asked=count, limit=limit, at=now, window=MEDIA_WINDOW_SECONDS,
            )
        except Exception as exc:  # noqa: BLE001 - without a count nothing is made
            logger.opt(exception=exc).warning("Workflow media step: could not reserve for {}", ctx.node.id)
            raise StepFailed(NOT_COUNTED.format(why=str(exc) or type(exc).__name__)) from exc
        if answer.granted:
            return
        _one, _many, plural = _NOUNS[kind]
        when = (
            f" It may make {count} more in {_in(answer.frees_at - now)}."
            if answer.frees_at is not None
            else ""
        )
        raise StepFailed(
            f"This flow may make {limit} {plural} in any 24 hours and has made {answer.used}, so it cannot "
            f"make {count} more now.{when}",
            code="MEDIA_DAILY_LIMIT",
        )

    def _settle(self, run_id: str, node_id: str, attempt: int, made: int, *, submitted: bool) -> None:
        """Record what a try made; one that was ``submitted`` counts at least what it asked for."""
        try:
            self._ledger().settle_media(run_id, node_id, attempt, made=made, at=self._now(), submitted=submitted)
        except Exception as exc:  # noqa: BLE001 - left counted as asked, which errs on the safe side
            logger.warning("Workflow media step: could not record what step {} made: {}", node_id, exc)

    # ── the agent's answer ──────────────────────────────────────────

    async def _ask(self, ctx: StepContext, profile: str, params: dict[str, Any], asked: int) -> StepOutput:
        kind = ctx.node.kind
        wait = VIDEO_WAIT_SECONDS if kind == "video" else IMAGE_WAIT_SECONDS
        try:
            answer = await self._generate(profile, GENERATE, params, wait)
        except asyncio.CancelledError:
            raise
        except NotSent as exc:
            self._settle(ctx.run.id, ctx.node.id, ctx.attempt, 0, submitted=False)
            raise StepFailed(exc.reason, retryable=True) from exc
        except FileNotFoundError as exc:
            self._settle(ctx.run.id, ctx.node.id, ctx.attempt, 0, submitted=False)
            raise StepFailed(GONE) from exc
        except Exception as exc:  # noqa: BLE001 - the answer was lost: it may have been made
            logger.warning("Workflow media step {}: no answer from agent {}: {}", ctx.node.id, profile, exc)
            raise StepFailed(LOST.format(what=_NOUNS[kind][2])) from exc
        return self._finish(ctx, profile, answer)

    def _finish(self, ctx: StepContext, profile: str, answer: Any) -> StepOutput:
        kind = ctx.node.kind
        made = answer.get("made") if isinstance(answer, Mapping) else None
        if made == 0 and isinstance(answer.get("error"), str) and answer["error"].strip():
            # An answer that does not say whether the request was sent counts as sent.
            sent = answer.get("submitted") is not False
            self._settle(ctx.run.id, ctx.node.id, ctx.attempt, 0, submitted=sent)
            code = answer.get("code") if isinstance(answer.get("code"), str) else ""
            raise StepFailed(
                answer["error"].strip() + (PAID if sent else ""),
                retryable=not sent and code in _RETRYABLE,
                code=code if code in STEP_ERROR_CODES else "",
            )
        output = self._output(kind, profile, answer)
        if output is None:
            logger.warning("Workflow media step {}: agent {} gave an answer that cannot be read", ctx.node.id, profile)
            raise StepFailed(LOST.format(what=_NOUNS[kind][2]))
        self._settle(ctx.run.id, ctx.node.id, ctx.attempt, len(output.files), submitted=True)
        return output

    @staticmethod
    def _output(kind: str, profile: str, answer: Any) -> StepOutput | None:
        """The step's output from a plain answer that made something; None for any other."""
        if not isinstance(answer, Mapping):
            return None
        made, files, media = answer.get("made"), answer.get("files"), answer.get("media")
        if (
            isinstance(made, bool) or not isinstance(made, int) or made < 1
            or not isinstance(files, list) or not isinstance(media, list)
            or len(files) != made or len(media) != made
            or not all(isinstance(path, str) and os.path.isabs(path) for path in files)
        ):
            return None
        entries = [_clean_media(entry) for entry in media]
        if any(entry is None for entry in entries):
            return None
        model = answer.get("model") if isinstance(answer.get("model"), str) else ""
        named = f", model {model}" if model else ""
        return StepOutput(
            text=f"{_count_words(kind, made)}{named}",
            files=list(files),
            detail={"media": entries, "model": model, "profile": profile},
        )

    # ── stop and restart ────────────────────────────────────────────

    async def stop(self, step: Step) -> None:
        """Ask the agent to stop the step's job. Never raises: a stop must always go through.

        The job is the step's tie, or else the one this runner asked for: its
        name follows from the step, its agent was remembered when it was asked.
        """
        job = _job(step)
        if job is None:
            profile = self._asked.get((step.run_id, step.node_id, step.attempt))
            if profile is None:
                return
            job = (profile, job_name(step.run_id, step.node_id, step.attempt))
        profile, job_id = job
        try:
            answer = await self._generate(profile, STOP, {"jobId": job_id}, STOP_WAIT_SECONDS)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - best effort; the try stays counted
            logger.warning("Workflow media step: could not stop job {} of agent {}: {}", job_id, profile, exc)
            return
        made = answer.get("made") if isinstance(answer, Mapping) and answer.get("ended") is True else None
        if isinstance(made, int) and not isinstance(made, bool) and made >= 0:
            self._settle(step.run_id, step.node_id, step.attempt, made, submitted=answer.get("submitted") is not False)

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """After a restart, the answer of the step's job; ``None`` when it cannot be had."""
        if ctx.trial:
            profile, prompt, settings, sources = self._plan(ctx)
            return self._trial(ctx.node, profile, prompt, settings, sources)
        job = _job(step)
        if job is None:
            # Cut before it was tied: the job was never sent.
            self._settle(step.run_id, step.node_id, step.attempt, 0, submitted=False)
            return None
        profile, job_id = job
        wait = VIDEO_WAIT_SECONDS if ctx.node.kind == "video" else IMAGE_WAIT_SECONDS
        try:
            answer = await self._generate(profile, GENERATE, {"jobId": job_id, "attach": True}, wait)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - unknown: the owner decides, the try stays counted
            logger.info("Workflow media step: job {} of agent {} could not be taken up: {}", job_id, profile, exc)
            return None
        if isinstance(answer, Mapping) and answer.get("code") == "JOB_UNKNOWN":
            return None
        return self._finish(ctx, profile, answer)

    def _remember(self, run_id: str, node_id: str, attempt: int, profile: str) -> None:
        self._asked.pop((run_id, node_id, attempt), None)
        self._asked[(run_id, node_id, attempt)] = profile
        while len(self._asked) > _REMEMBERED:
            self._asked.popitem(last=False)

    def _exists(self, profile: str) -> bool:
        if self._profiles is None:
            return True
        try:
            return profile in set(self._profiles())
        except Exception as exc:  # noqa: BLE001 - an unreadable directory says nothing about this agent
            logger.warning("Workflow media step: could not read the agents to check {}: {}", profile, exc)
            return True


def job_name(run_id: str, node_id: str, attempt: int) -> str:
    """A try's job name: the engine's idempotency key of that try."""
    return f"wf-{run_id}-{node_id}-{attempt}"


def _job(step: Step) -> tuple[str, str] | None:
    tie = step.tie.get("media") if isinstance(step.tie, dict) else None
    if not isinstance(tie, dict):
        return None
    profile, job_id = tie.get("profile"), tie.get("jobId")
    if isinstance(profile, str) and profile and isinstance(job_id, str) and job_id:
        return profile, job_id
    return None


__all__ = ["CAPABILITY", "GENERATE", "STOP", "MediaRunner", "NotSent"]
