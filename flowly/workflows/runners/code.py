"""The ``code`` step: a code session (Claude Code or Codex) started on the step's agent.

A live step calls ``code.sessions.start`` on the agent named in the step, in
the step's own conversation (``desktop:profile-flow:<runId>:<nodeId>``) as the
session's parent, started ``silent`` so its result does not start a report
turn nobody reads. The session's run id is tied to the step before anything
waits on it, so a stop or a restart can find it again.

The runner then follows the run to its end. ``subagent.*`` events of the run
(fed through ``handle_event``) wake the wait; ``subagents.get`` every
``poll_seconds`` is the safety net. Either way the run's state is read from
``subagents.get`` alone, in one loop, so an event and a poll that arrive
together end the step once. Only a run that ended ``ok`` is a done step: its
output text is the run's result (``subagents.result``, read in pages and
capped with ``cap_output``). Every other end fails the step with the run's
own reason; none is retried by itself, since a code session may already have
changed files.

There is no wall clock here: the code session has its own turn limit and
ends the run as ``timeout``. While it waits for its owner's approval (a
session with permission ``ask``), the run is alive and the step keeps
waiting; the code sessions system shows the prompt and declines it after its
own limit. An agent that cannot be reached is ridden out for
``unreachable_seconds`` (it may be restarting; a code session is suspended
and continued across a clean restart), then the step fails.

Stopping: ``stop`` cancels the tied run with ``subagents.cancel``; a stop that
comes while the start is still in flight cancels the run as soon as the
agent names it. A ``run`` that is cancelled (the host shutting down) leaves
the session working, so ``reattach`` after the restart follows it to its end.
A start whose answer was lost (a timeout, a closed socket, the host cut in
between) is found again by its conversation and start time, never sent twice.
While the agent cannot list its code sessions (it is down or restarting) the
runner waits for it, up to ``unreachable_seconds``, and lists again; a start
is sent once more only after a listing shows the first did not start. When
the listing stays out of reach the step fails as uncertain, not retried.
"""

from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.code_sessions import ENGINES, PERMISSIONS, settings_error
from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.activity import Report, code_activity, ignore
from flowly.workflows.models import GraphError, Step, StepOutput, session_key
from flowly.workflows.prompts import cap_output, step_prompt
from flowly.workflows.runners.base import StepContext, StepFailed, TargetRpc

TRIAL_TEXT = "A code step does not run in a trial."
GONE = "This agent no longer exists."
NOT_RUNNING = "The agent is stopped or could not be started. Start it, then run the step again."
NOT_STARTED = "The agent did not start the code session."
START_UNCERTAIN = (
    "The agent did not answer when the code session was started, and no session was found. "
    "Check its code sessions before running the step again."
)
START_UNKNOWN = (
    "The agent could not be reached after the code session was started, so it is uncertain "
    "whether the session started. Check the agent's code sessions before running the step again."
)
TIE_FAILED = "The step could not record its code session, so the session was stopped."
STOPPED = "The code session was stopped before it finished."
INTERRUPTED = "The code session was interrupted before it finished."
TIMED_OUT = "The code session ran past its time limit and was stopped."
FAILED = "The code session failed."
VANISHED = "The code session no longer exists on the agent, so its result cannot be read."
RESULT_UNREADABLE = "The code session finished, but its result could not be read back from the agent."
RESULT_NOT_SAVED = "The code session finished, but its result could not be saved on this computer."
RESULT_CUT = "[The rest of the result is in the code session.]"

#: The longest first message ``code.sessions.start`` takes (``_CODE_TEXT_MAX``
#: in flowly/channels/feature_rpc.py).
CODE_TEXT_MAX = 100_000
#: What the step reads of a run's result at most; past it the result is cut
#: with a line that says where the rest is.
MAX_RESULT_CHARS = 2_000_000

_TITLE_MAX = 200
_RESULT_PAGE = 200_000  # the most subagents.result answers at once
_READ_TRIES = 3
_MAX_ERROR_CHARS = 500
# Per call, as PROFILE_RPC_TIMEOUTS gives them for these methods.
_START_TIMEOUT = 30.0
_READ_TIMEOUT = 15.0
_CANCEL_TIMEOUT = 30.0
# Runs looked through when a lost start is searched for, newest first.
_LOOKUP_LIMIT = 50
# The agent and the host share this computer's clock; this only absorbs rounding.
_CLOCK_SLACK = 1.0
_REMEMBERED = 256
_NOT_RUNNING_CODES = frozenset({"PROFILE_NOT_RUNNING", "PROFILE_STOPPED", "PROFILE_OFFLINE"})


@dataclass(eq=False)
class _Follow:
    """One code step this runner started or re-attached to."""

    profile: str
    session_key: str
    sent_at: float  # wall time the start was sent (or the step started), for finding a lost start
    code_run_id: str = ""
    thread_id: str = ""
    wake: asyncio.Event = field(default_factory=asyncio.Event)
    stop_requested: bool = False
    active: bool = True
    report: Report = ignore
    seen: int = -1  # the newest revision of the run whose activity was told


class _Missing(Exception):  # noqa: N818 - a signal inside this module, never raised out of it
    """The agent does not know the run."""


class _Unlisted(Exception):  # noqa: N818 - a signal inside this module, never raised out of it
    """The agent's code sessions could not be read, so nothing is known either way."""


class CodeRunner:
    """Runs ``code`` steps as code sessions on the step's agent."""

    def __init__(
        self,
        target_rpc: TargetRpc,
        *,
        spill_dir: Path,
        poll_seconds: float = 2.0,
        unreachable_seconds: float = 600.0,
        profiles: Callable[[], Iterable[str]] | None = None,
        flow_name: Callable[[str], str] | None = None,
    ) -> None:
        if not poll_seconds > 0:
            raise ValueError("poll_seconds must be positive.")
        if not unreachable_seconds > 0:
            raise ValueError("unreachable_seconds must be positive.")
        self._rpc = target_rpc
        self._spill_dir = Path(spill_dir)
        self._poll = float(poll_seconds)
        self._unreachable = float(unreachable_seconds)
        self._profiles = profiles
        self._flow_name = flow_name
        # By (workflow run id, node id): the step's newest attempt, kept a
        # while after it ends so a stop or a late event still finds it.
        self._steps: OrderedDict[tuple[str, str], _Follow] = OrderedDict()

    # ── run ─────────────────────────────────────────────────────────

    async def run(self, ctx: StepContext) -> StepOutput:
        if ctx.trial:
            return _trial_output()
        profile, params = self._start_params(ctx)
        follow = self._track(ctx, profile, time.time())
        try:
            follow.code_run_id, follow.thread_id = await self._start(follow, params)
            await self._tie(ctx, follow)
            if follow.stop_requested:
                # Stopped while the start was in flight: the session exists now.
                await self._cancel(follow.profile, follow.code_run_id)
            view = await self._wait_for_end(follow)
            if view is None:
                raise StepFailed(VANISHED)
            return await self._finish(ctx, follow, view)
        except asyncio.CancelledError:
            if follow.stop_requested:
                await self._stop_follow(follow)
            # Otherwise the host is going away: the session works on and a
            # restart follows it again (``reattach``).
            raise
        finally:
            follow.active = False

    def _start_params(self, ctx: StepContext) -> tuple[str, dict[str, Any]]:
        """The agent and the ``code.sessions.start`` params; ``StepFailed`` for a step that cannot run."""
        node = ctx.node
        config = node.config
        profile = config.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            raise StepFailed("This code step has no agent: choose the agent that runs it.")
        profile = profile.strip()
        engine = config.get("engine")
        if not isinstance(engine, str) or engine not in ENGINES:
            raise StepFailed("This code step needs an engine: claude_code or codex.")
        permission = config.get("permission")
        if not isinstance(permission, str) or permission not in PERMISSIONS:
            raise StepFailed(
                "This code step needs a permission setting: auto (the engine decides) "
                "or ask (you approve its steps)."
            )
        folder = config.get("folder")
        if not isinstance(folder, str) or not folder.strip():
            raise StepFailed("Choose the folder this code step works in.")
        model = config.get("model") or ""
        effort = config.get("effort") or ""
        if not isinstance(model, str) or not isinstance(effort, str):
            raise StepFailed("This code step's model and effort must be text.")
        why = settings_error(engine, model=model.strip(), effort=effort.strip(), permission=permission)
        if why:
            raise StepFailed(f"This code step's settings cannot be used: {why}")
        if not self._exists(profile):
            raise StepFailed(GONE)

        labels = {}
        for ref in ctx.inputs:
            upstream = ctx.run.graph.by_ref(ref)
            labels[ref] = (upstream.name.strip() if upstream is not None else "") or ref
        try:
            text = step_prompt(node, ctx.inputs, trial=False, flow_name=self._name_of(ctx), labels=labels)
        except GraphError as error:
            raise StepFailed(error.message) from error
        if len(text) > CODE_TEXT_MAX:
            raise StepFailed(
                f"This code step's message is too long for a code session: {len(text):,} characters, "
                f"and a code session takes {CODE_TEXT_MAX:,}. Name only the outputs it needs in its task."
            )
        params: dict[str, Any] = {
            "sessionKey": ctx.session_key,
            "engine": engine,
            "folder": folder.strip(),
            "text": text,
            "permission": permission,
            "title": (node.name.strip() or node.ref)[:_TITLE_MAX],
            "silent": True,
        }
        if model.strip():
            params["model"] = model.strip()
        if effort.strip():
            params["effort"] = effort.strip()
        return profile, params

    async def _start(self, follow: _Follow, params: dict[str, Any]) -> tuple[str, str]:
        """``(run id, thread id)`` of the session the agent started; never starts two."""
        profile = follow.profile
        for attempt in (1, 2):
            try:
                receipt = await self._rpc(profile, "code.sessions.start", params, _START_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except ProfileHostError as exc:
                if exc.code in _NOT_RUNNING_CODES:
                    # It may have gone down under the call, after the start:
                    # sent again only once a listing shows it did not start.
                    found = await self._look_for_start(profile, follow.session_key, follow.sent_at)
                    if found is not None:
                        return found
                    if not self._exists(profile):
                        raise StepFailed(GONE) from exc
                    if attempt == 1:
                        logger.info("Workflow code step: agent {} was not running ({}); trying once more",
                                    profile, exc.code)
                        continue
                    raise StepFailed(NOT_RUNNING, retryable=exc.retryable) from exc
                if not self._exists(profile):
                    raise StepFailed(GONE) from exc
                said = " ".join((exc.message or "").split())[:_MAX_ERROR_CHARS]
                raise StepFailed(
                    f"The code session could not start: {said}" if said else NOT_STARTED,
                    retryable=exc.retryable,
                ) from exc
            except FileNotFoundError as exc:
                raise StepFailed(GONE) from exc
            except Exception as exc:  # noqa: BLE001 - the answer was lost, the start may have happened
                if not isinstance(exc, (asyncio.TimeoutError, ConnectionError, OSError)):
                    logger.opt(exception=exc).warning("Workflow code step: starting on agent {} failed", profile)
                found = await self._look_for_start(profile, follow.session_key, follow.sent_at)
                if found is not None:
                    return found
                if not self._exists(profile):
                    raise StepFailed(GONE) from exc
                raise StepFailed(START_UNCERTAIN) from exc
            return _receipt(receipt)
        raise AssertionError("unreachable")  # the loop returns or raises

    async def _tie(self, ctx: StepContext, follow: _Follow) -> None:
        tie = {"profile": follow.profile, "codeRunId": follow.code_run_id, "threadId": follow.thread_id}
        try:
            await ctx.tie(tie)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - nothing would know of the session: stop it
            logger.opt(exception=exc).warning(
                "Workflow code step: could not record code run {}; stopping it", follow.code_run_id
            )
            await self._cancel(follow.profile, follow.code_run_id)
            raise StepFailed(TIE_FAILED) from exc

    # ── following a run to its end ──────────────────────────────────

    async def _wait_for_end(self, follow: _Follow) -> dict[str, Any] | None:
        """The run's view once it ended; ``None`` when the agent does not know it."""
        down_since: float | None = None
        while True:
            # Cleared before the read: an event that lands during it wakes the next wait.
            follow.wake.clear()
            try:
                view = await self._get(follow.profile, follow.code_run_id)
            except _Missing:
                return None
            except StepFailed:
                raise
            except Exception as exc:  # noqa: BLE001 - ridden out for a while: the agent may be restarting
                now = time.monotonic()
                if down_since is None:
                    down_since = now
                    logger.info("Workflow code step: agent {} did not answer for run {}: {}",
                                follow.profile, follow.code_run_id, exc)
                if now - down_since >= self._unreachable:
                    raise StepFailed(
                        f"The agent running this code session could not be reached for "
                        f"{_duration(self._unreachable)}; the session may still be working. "
                        "Check its code sessions before running the step again."
                    ) from exc
            else:
                down_since = None
                if view.get("status") != "running":
                    return view
                self._tell(follow, view)
            try:
                await asyncio.wait_for(follow.wake.wait(), timeout=self._poll)
            except asyncio.TimeoutError:
                pass

    async def _get(self, profile: str, run_id: str) -> dict[str, Any]:
        try:
            answer = await self._rpc(profile, "subagents.get", {"runId": run_id, "eventVersion": 2}, _READ_TIMEOUT)
        except ProfileHostError as exc:
            if exc.code == "NOT_FOUND":
                raise _Missing() from exc
            if not self._exists(profile):
                raise StepFailed(GONE) from exc
            raise
        except FileNotFoundError as exc:
            raise StepFailed(GONE) from exc
        task = answer.get("task") if isinstance(answer, dict) else None
        if not isinstance(task, dict) or not isinstance(task.get("status"), str):
            raise ValueError("subagents.get gave no task")
        return task

    async def _finish(self, ctx: StepContext, follow: _Follow, view: dict[str, Any]) -> StepOutput:
        if view.get("status") != "ok":
            raise StepFailed(_reason(view, stopped=follow.stop_requested))
        text = await self._read_result(follow, view)
        config = ctx.node.config
        output = StepOutput(
            text=text,
            detail={
                "codeRunId": follow.code_run_id,
                "threadId": follow.thread_id or str(view.get("threadId") or ""),
                "profile": follow.profile,
                "engine": str(config.get("engine") or view.get("engine") or ""),
                "folder": str(config.get("folder") or view.get("cwd") or "").strip(),
            },
        )
        try:
            return cap_output(output, self._spill_dir, f"{ctx.run.id}-{ctx.node.id}-{ctx.attempt}")
        except OSError as exc:
            logger.opt(exception=exc).warning("Workflow code step: could not keep the result of {}", follow.code_run_id)
            raise StepFailed(RESULT_NOT_SAVED) from exc

    async def _read_result(self, follow: _Follow, view: dict[str, Any]) -> str:
        """The run's whole result text, up to ``MAX_RESULT_CHARS``."""
        preview = view.get("resultPreview")
        preview = preview if isinstance(preview, str) else ""
        if view.get("resultAvailable") is not True:
            return preview
        parts: list[str] = []
        offset = 0
        while True:
            limit = min(_RESULT_PAGE, MAX_RESULT_CHARS - offset)
            try:
                page = await self._read_page(follow.profile, follow.code_run_id, offset, limit)
            except _Missing:
                return "".join(parts) or preview
            content = page.get("content")
            content = content if isinstance(content, str) else ""
            parts.append(content)
            offset += len(content)
            following = page.get("nextOffset")
            if not isinstance(following, int) or not content:
                return "".join(parts)
            if offset >= MAX_RESULT_CHARS:
                return "".join(parts) + "\n\n" + RESULT_CUT
            offset = following

    async def _read_page(self, profile: str, run_id: str, offset: int, limit: int) -> dict[str, Any]:
        params = {"runId": run_id, "offset": offset, "limit": limit}
        for attempt in range(1, _READ_TRIES + 1):
            try:
                page = await self._rpc(profile, "subagents.result", params, _READ_TIMEOUT)
            except ProfileHostError as exc:
                if exc.code == "NOT_FOUND":
                    raise _Missing() from exc
                failure: BaseException = exc
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - tried again, then a plain sentence
                failure = exc
            else:
                if isinstance(page, dict):
                    return page
                failure = ValueError("subagents.result gave no page")
            if attempt == _READ_TRIES:
                if not self._exists(profile):
                    raise StepFailed(GONE) from failure
                logger.warning("Workflow code step: could not read the result of {}: {}", run_id, failure)
                raise StepFailed(RESULT_UNREADABLE) from failure
            await asyncio.sleep(self._poll)
        raise AssertionError("unreachable")  # the loop returns or raises

    # ── stop ────────────────────────────────────────────────────────

    async def stop(self, step: Step) -> None:
        """Cancel the code session a step is tied to. Never raises: a stop must always go through."""
        follow = self._steps.get((step.run_id, step.node_id))
        tie = step.tie if isinstance(step.tie, dict) else {}
        tied_profile = tie.get("profile") if isinstance(tie.get("profile"), str) else ""
        tied_run = tie.get("codeRunId") if isinstance(tie.get("codeRunId"), str) else ""
        if follow is not None and follow.active:
            follow.stop_requested = True
            follow.wake.set()
            if not follow.code_run_id and not tied_run:
                # The start is in flight: ``run`` cancels the session once the agent names it.
                return
        profile = tied_profile or (follow.profile if follow is not None else "")
        run_id = tied_run or (follow.code_run_id if follow is not None else "")
        if not profile:
            return
        if not run_id:
            # A start that was cut before it was tied may still have happened.
            since = follow.sent_at if follow is not None else step.started_at
            if since is None:
                return
            try:
                conversation = follow.session_key if follow is not None else session_key(step.run_id, step.node_id)
            except ValueError:
                return
            found = await self._find_started_quietly(profile, conversation, since)
            if found is None:
                return
            run_id = found[0]
        await self._cancel(profile, run_id)

    async def _stop_follow(self, follow: _Follow) -> None:
        run_id = follow.code_run_id
        if not run_id:
            found = await self._find_started_quietly(follow.profile, follow.session_key, follow.sent_at)
            if found is None:
                return
            run_id = found[0]
        await self._cancel(follow.profile, run_id)

    async def _cancel(self, profile: str, run_id: str) -> None:
        try:
            await self._rpc(profile, "subagents.cancel", {"runId": run_id}, _CANCEL_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - best effort; the run's own end is still read
            logger.warning("Workflow code step: could not stop code run {} of agent {}: {}", run_id, profile, exc)

    # ── reattach ────────────────────────────────────────────────────

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """After a restart, follow the step's code session to its end; ``None`` when it is unknown."""
        if ctx.trial:
            return _trial_output()
        tie = step.tie if isinstance(step.tie, dict) else {}
        profile = tie.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            profile = ctx.node.config.get("profile")
        if not isinstance(profile, str) or not profile.strip():
            return None
        profile = profile.strip()
        if not self._exists(profile):
            return None
        run_id = tie.get("codeRunId") if isinstance(tie.get("codeRunId"), str) else ""
        since = step.started_at if step.started_at is not None else 0.0
        follow = self._track(ctx, profile, since)
        try:
            if run_id:
                follow.code_run_id = run_id
                thread_id = tie.get("threadId")
                follow.thread_id = thread_id if isinstance(thread_id, str) else ""
            else:
                # Cut between the start and its tie: find the session this attempt started.
                if step.started_at is None:
                    return None
                found = await self._look_for_start(profile, ctx.session_key, step.started_at)
                if found is None:
                    return None
                follow.code_run_id, follow.thread_id = found
                await self._tie(ctx, follow)
            view = await self._wait_for_end(follow)
            if view is None:
                return None
            return await self._finish(ctx, follow, view)
        except asyncio.CancelledError:
            if follow.stop_requested and follow.code_run_id:
                await self._cancel(follow.profile, follow.code_run_id)
            raise
        finally:
            follow.active = False

    # ── events ──────────────────────────────────────────────────────

    def handle_event(self, profile: str, event: str, payload: dict[str, Any]) -> bool:
        """Feed one event of an agent; ``True`` when it is about a code session this runner follows."""
        if not isinstance(event, str) or not event.startswith("subagent.") or not isinstance(payload, dict):
            return False
        run_id = payload.get("runId")
        run_id = run_id if isinstance(run_id, str) else ""
        parent = payload.get("parentSessionKey")
        parent = parent if isinstance(parent, str) else ""
        status = payload.get("status")
        ended = event == "subagent.completed" or bool(payload.get("outcome")) or (
            isinstance(status, str) and status != "running"
        )
        for follow in reversed(self._steps.values()):
            if follow.profile != profile:
                continue
            if follow.code_run_id and run_id and _same_run(follow.code_run_id, run_id):
                if ended and follow.active:
                    follow.wake.set()
                elif follow.active:
                    self._tell(follow, payload)
                return True
            if parent and parent == follow.session_key:
                # A session of this step's conversation: before the start
                # answered, or an earlier attempt's late frame.
                return True
        return False

    @staticmethod
    def _tell(follow: _Follow, view: dict[str, Any]) -> None:
        """Report what a view of the run says it does. An event and a read may cross: the older one is dropped."""
        revision = view.get("revision")
        if isinstance(revision, int):
            if revision < follow.seen:
                return
            follow.seen = revision
        activity = code_activity(view.get("activity"))
        if activity is not None:
            follow.report(activity)

    # ── helpers ─────────────────────────────────────────────────────

    def _track(self, ctx: StepContext, profile: str, sent_at: float) -> _Follow:
        key = (ctx.run.id, ctx.node.id)
        follow = _Follow(profile=profile, session_key=ctx.session_key, sent_at=sent_at, report=ctx.report)
        self._steps.pop(key, None)
        self._steps[key] = follow
        if len(self._steps) > _REMEMBERED:
            for old in [k for k, f in self._steps.items() if not f.active][: len(self._steps) - _REMEMBERED]:
                del self._steps[old]
        return follow

    async def _look_for_start(self, profile: str, conversation: str, since: float) -> tuple[str, str] | None:
        """The session a lost start made, ``None`` once a listing shows there is none.

        While the agent cannot list its sessions this waits for it, listing
        again every ``poll_seconds`` for up to ``unreachable_seconds``; then
        it fails the step as uncertain (``START_UNKNOWN``, not retried), since
        sending the start again could make a second session. An agent that
        no longer exists fails the step with ``GONE``.
        """
        down_since: float | None = None
        while True:
            try:
                return await self._find_started(profile, conversation, since)
            except _Unlisted as exc:
                if not self._exists(profile):
                    raise StepFailed(GONE) from exc
                now = time.monotonic()
                if down_since is None:
                    down_since = now
                    logger.info(
                        "Workflow code step: agent {} cannot list its code sessions ({}); waiting for it",
                        profile, exc,
                    )
                if now - down_since >= self._unreachable:
                    raise StepFailed(START_UNKNOWN) from exc
            await asyncio.sleep(self._poll)

    async def _find_started_quietly(self, profile: str, conversation: str, since: float) -> tuple[str, str] | None:
        """``_find_started`` for a stop: a listing that cannot be read finds nothing."""
        try:
            return await self._find_started(profile, conversation, since)
        except (_Unlisted, StepFailed) as exc:
            logger.info("Workflow code step: could not look for a session of agent {} to stop: {}", profile, exc)
            return None

    async def _find_started(self, profile: str, conversation: str, since: float) -> tuple[str, str] | None:
        """The code session started in ``conversation`` at or after ``since``; ``None``: the agent has none.

        Raises ``_Unlisted`` when the agent's sessions cannot be read: that
        says nothing about whether the session exists.
        """
        try:
            listing = await self._rpc(
                profile, "subagents.list", {"limit": _LOOKUP_LIMIT, "eventVersion": 2}, _READ_TIMEOUT
            )
        except asyncio.CancelledError:
            raise
        except FileNotFoundError as exc:
            raise StepFailed(GONE) from exc
        except Exception as exc:  # noqa: BLE001 - unknown, not "none": the caller decides
            raise _Unlisted(str(exc) or type(exc).__name__) from exc
        tasks = listing.get("tasks") if isinstance(listing, dict) else None
        if not isinstance(tasks, list):
            raise _Unlisted("subagents.list gave no list of sessions")
        found: tuple[str, str] | None = None
        # Newest first: the last match is the earliest session of this attempt.
        for task in tasks:
            if not isinstance(task, dict) or task.get("parentSessionKey") != conversation or not task.get("engine"):
                continue
            created = task.get("createdAt")
            run_id = task.get("runId")
            if (
                isinstance(created, (int, float))
                and not isinstance(created, bool)
                and created >= since - _CLOCK_SLACK
                and isinstance(run_id, str)
                and run_id
            ):
                thread_id = task.get("threadId")
                found = (run_id, thread_id if isinstance(thread_id, str) else "")
        return found

    def _exists(self, profile: str) -> bool:
        if self._profiles is None:
            return True
        try:
            return profile in set(self._profiles())
        except Exception as exc:  # noqa: BLE001 - an unreadable directory says nothing about this agent
            logger.warning("Workflow code step: could not read the agents to check {}: {}", profile, exc)
            return True

    def _name_of(self, ctx: StepContext) -> str:
        if self._flow_name is None:
            return ""
        try:
            name = self._flow_name(ctx.run.workflow_id)
        except Exception as exc:  # noqa: BLE001 - the name is a courtesy line in the prompt
            logger.warning("Workflow code step: could not read the name of flow {}: {}", ctx.run.workflow_id, exc)
            return ""
        return name if isinstance(name, str) else ""


def _trial_output() -> StepOutput:
    return StepOutput(text=TRIAL_TEXT, detail={"notRun": True})


def _receipt(receipt: Any) -> tuple[str, str]:
    if not isinstance(receipt, dict):
        raise StepFailed(NOT_STARTED)
    run_id = receipt.get("runId")
    if not isinstance(run_id, str) or not run_id:
        raise StepFailed(NOT_STARTED)
    thread_id = receipt.get("threadId")
    return run_id, thread_id if isinstance(thread_id, str) else ""


def _same_run(full: str, given: str) -> bool:
    """``given`` names ``full``: the whole id, or the 8-character short id of older event frames."""
    return given == full or (len(given) == 8 and full.startswith(given))


def _reason(view: dict[str, Any], *, stopped: bool) -> str:
    """Why a run that did not end ``ok`` failed its step, in the run's own words where it has them."""
    outcome = view.get("outcome") or view.get("status")
    outcome = outcome if isinstance(outcome, str) else ""
    error = view.get("error")
    error = " ".join(error.split())[:_MAX_ERROR_CHARS] if isinstance(error, str) else ""
    code = view.get("errorCode")
    if stopped:
        return STOPPED
    if outcome == "error":
        return error or FAILED
    if outcome == "timeout":
        return TIMED_OUT
    if outcome in ("cancelled", "interrupted"):
        if code == "shutdown" and error:
            return error
        return STOPPED if outcome == "cancelled" else INTERRUPTED
    return f"The code session ended without finishing ({outcome or 'unknown'})."


def _duration(seconds: float) -> str:
    if seconds >= 120:
        return f"{seconds / 60:g} minutes"
    return f"{seconds:g} seconds"
