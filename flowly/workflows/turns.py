"""One turn of an agent, from the host, to its end.

An ``agent`` or ``check`` step is an ordinary turn of the step's agent in the
step's own conversation (``desktop:profile-flow:<runId>:<nodeId>``). The host
sends it with ``chat.send`` the way a group sends a member's turn
(``ProfileRoomService._run_room``) and reads the receipt the way a Board task
does (``ProfileHost.run_task``): ``accepted`` / ``running`` waits for the
turn's terminal ``chat`` event, ``completed`` reads the reply back from
``chat.history``, ``aborted`` / ``error`` end at once, and ``status_unknown``
(an earlier process of the agent took the turn and is gone) fails without a
retry, since part of the step may have happened.

The turn's events reach ``handle_event`` from the host's event reader. They
may arrive before ``chat.send`` answers, so a turn is known by its
conversation from before it is sent; a terminal that arrives early is kept by
its run id until the receipt names the run.

There is no wall clock. A turn ends after ``inactivity_seconds`` with no sign
of life on its conversation (text, a tool step, an iteration, a progress
frame); the clock holds while the turn waits on its owner for an approval or
a question. When it runs out the turn is aborted and the step fails as
retryable.

A named agent is a process of its own and may be asleep: ``prepare`` readies
it before the turn is sent, and once more when the host answers that it is
not running. A second refusal fails the step with a sentence its owner can
act on; the step never hangs on an agent that is not there.

While it runs, what the turn does right now (thinking, a tool, writing) is
read from the same events and given to ``report``. Only frames that name this
turn's own run count: an earlier attempt's late ones share its conversation.
"""

from __future__ import annotations

import asyncio
import json
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.activity import THINKING, Report, TurnReader, ignore
from flowly.workflows.runners.base import StepFailed, TargetRpc
from flowly.workflows.step_binding import StepFacts, facts_to_wire

# Turned off in every step turn: a step starts no background work the engine
# cannot see (a delegated agent, a code session, a schedule, a background
# process left running after the step), asks nobody, and does not edit flows.
STEP_DISABLED_TOOLS = (
    "message_profile", "spawn", "agent_followup", "code_session", "cron",
    "process", "clarify", "workflow", "board_run", "board_update",
)

_TERMINAL_STATES = frozenset({"final", "aborted", "error"})
# The host's answers for an agent whose process is not up (or went down under
# the call): ``profiles.rpc`` with ``ifRunning``, an owner's stop, a closed socket.
_NOT_RUNNING_CODES = frozenset({"PROFILE_NOT_RUNNING", "PROFILE_STOPPED", "PROFILE_OFFLINE"})
# The turn waits on its owner while one of these is open: the clock holds.
_OWNER_OPENED = frozenset({"exec.approval.requested", "agent.clarify.requested"})
_OWNER_CLOSED = frozenset({
    "exec.approval.closed", "exec.approval.resolved",
    "agent.clarify.closed", "agent.clarify.resolved",
})

# How long a request may hold it: far past any approval's own time. A close
# nobody heard must not leave the step, and its flow, busy for ever.
_OWNER_HOLD_SECONDS = 6 * 3600.0

_SEND_TIMEOUT = 60.0
_READ_TIMEOUT = 30.0
_ABORT_TIMEOUT = 30.0
# Bounds on what one turn and the runner keep.
_MAX_EARLY_TERMINALS = 16
_MAX_OPEN_REQUESTS = 64
_RECENT_RUNS = 256
_MAX_ERROR_CHARS = 500

GONE = "This agent no longer exists."
NOT_RUNNING = "The agent is stopped or could not be started. Start it, then run the step again."
NOT_ACCEPTED = "The agent did not accept the step."
OUTCOME_UNKNOWN = (
    "The agent restarted while it worked on this step, so what the step did is unknown."
)
REPLY_UNREADABLE = "The step finished, but its reply could not be read back from the agent."
UNREACHABLE = "The agent could not be reached."
NOT_TAKEN = "The agent could not take the step."
BUSY = "This step's conversation already has a turn running."
TURN_ERROR = "The agent could not finish the step."


@dataclass
class TurnResult:
    run_id: str
    text: str
    state: str  # "final" | "aborted" | "error"


@dataclass(eq=False)
class _Turn:
    profile: str
    session_key: str
    done: asyncio.Future[dict[str, Any]]
    last_activity: float
    run_id: str = ""  # known once chat.send answers
    early: dict[str, dict[str, Any]] = field(default_factory=dict)  # terminals by run id, before the receipt
    open_requests: dict[str, float] = field(default_factory=dict)  # by id, when each was opened
    sent_as: str = ""  # the idempotency key, which an agent's gateway takes as the run id
    reader: TurnReader = field(default_factory=TurnReader)
    report: Report = ignore
    reported: bool = False
    wake: asyncio.Event = field(default_factory=asyncio.Event)  # the clock changed: look at it again

    def tell(self, activity: dict[str, Any]) -> None:
        self.reported = True
        self.report(activity)


class TurnRunner:
    """Sends one turn of an agent and follows it to its terminal event."""

    def __init__(
        self,
        target_rpc: TargetRpc,
        *,
        profiles: Callable[[], Iterable[str]],
        inactivity_seconds: float = 600.0,
        owner_hold_seconds: float = _OWNER_HOLD_SECONDS,
        prepare: Callable[[str], Awaitable[Any]] | None = None,
    ) -> None:
        if not inactivity_seconds > 0:
            raise ValueError("inactivity_seconds must be positive.")
        self._target_rpc = target_rpc
        self._profiles = profiles
        self._inactivity = float(inactivity_seconds)
        self._owner_hold = float(owner_hold_seconds)
        self._prepare = prepare
        self._by_session: dict[tuple[str, str], _Turn] = {}
        self._by_run: dict[tuple[str, str], _Turn] = {}
        # Turns this runner ran, by (profile, run id) -> conversation: a late
        # frame of one is still claimed, and an abort still names its conversation.
        self._recent: OrderedDict[tuple[str, str], str] = OrderedDict()

    # ── a turn ──────────────────────────────────────────────────────

    async def run(
        self,
        profile: str,
        *,
        session_key: str,
        message: str,
        idempotency_key: str,
        facts: StepFacts | None,
        disabled_tools: list[str] | None = None,
        on_started: Callable[[str], Awaitable[None]] | None = None,
        report: Report = ignore,
    ) -> TurnResult:
        """Send the turn and wait for its end; ``StepFailed`` when it cannot run or goes silent."""
        if not self._exists(profile):
            raise StepFailed(GONE)
        key = (profile, session_key)
        if key in self._by_session:
            raise StepFailed(BUSY)
        params: dict[str, Any] = {
            "sessionKey": session_key,
            "message": message,
            "thinking": False,
            "idempotencyKey": idempotency_key,
            "disabledTools": list(STEP_DISABLED_TOOLS if disabled_tools is None else disabled_tools),
            "turnOrigin": "workflow",
        }
        if facts is not None:
            params["workflowStep"] = facts_to_wire(facts)
        turn = _Turn(
            profile=profile,
            session_key=session_key,
            done=asyncio.get_running_loop().create_future(),
            last_activity=time.monotonic(),
            sent_as=idempotency_key,
            report=report,
        )
        # Known by its conversation before it is sent: its first frames may
        # beat chat.send's answer.
        self._by_session[key] = turn
        try:
            try:
                receipt = await self._send(profile, params)
            except asyncio.CancelledError:
                # Stopped while the agent may already have taken the turn: stop
                # whatever runs in this step's own conversation.
                await self._abort_quietly(profile, "", session_key)
                raise
            run_id = str((receipt or {}).get("runId") or "") if isinstance(receipt, dict) else ""
            if not run_id:
                raise StepFailed(NOT_ACCEPTED, retryable=True)
            turn.run_id = run_id
            turn.last_activity = time.monotonic()
            self._by_run[(profile, run_id)] = turn
            try:
                terminal = await self._follow(turn, receipt, on_started)
            except BaseException:
                # Nobody reads this turn any more (silence, a lost receipt, a
                # stop or the host shutting down): it must not go on working.
                await self._abort_quietly(profile, run_id, session_key)
                raise
            return _turn_result(run_id, terminal)
        finally:
            if self._by_session.get(key) is turn:
                del self._by_session[key]
            if turn.run_id:
                if self._by_run.get((profile, turn.run_id)) is turn:
                    del self._by_run[(profile, turn.run_id)]
                self._remember(profile, turn.run_id, session_key)
            if not turn.done.done():
                turn.done.cancel()

    async def _send(self, profile: str, params: dict[str, Any]) -> Any:
        """``chat.send``, readying the agent first; once more if it was not running."""
        for attempt in (1, 2):
            try:
                if self._prepare is not None:
                    await self._prepare(profile)
                return await self._target_rpc(profile, "chat.send", params, _SEND_TIMEOUT)
            except asyncio.CancelledError:
                raise
            except ProfileHostError as exc:
                if exc.code in _NOT_RUNNING_CODES and attempt == 1 and self._exists(profile):
                    logger.info("Workflow step: agent {} was not running ({}); readying it again", profile, exc.code)
                    continue
                raise self._failure(profile, exc) from exc
            except Exception as exc:
                raise self._failure(profile, exc) from exc
        raise AssertionError("unreachable")  # the loop returns or raises

    async def _follow(
        self,
        turn: _Turn,
        receipt: dict[str, Any],
        on_started: Callable[[str], Awaitable[None]] | None,
    ) -> dict[str, Any]:
        status = receipt.get("status")
        if status == "status_unknown":
            raise StepFailed(OUTCOME_UNKNOWN)
        if on_started is not None:
            await on_started(turn.run_id)
        terminal = turn.early.pop(turn.run_id, None)
        turn.early.clear()
        if terminal is None and status in ("aborted", "error"):
            terminal = {"state": status, "runId": turn.run_id}
        if terminal is None and status == "completed":
            terminal = await self._completed_terminal(turn)
        if terminal is None:
            if not turn.reported:
                turn.tell(dict(THINKING))
            terminal = await self._wait(turn)
        return terminal

    async def _wait(self, turn: _Turn) -> dict[str, Any]:
        """The turn's terminal; ``StepFailed`` after the inactivity limit of silence."""
        while True:
            if turn.done.done():
                return turn.done.result()
            for request_id, opened in list(turn.open_requests.items()):
                if time.monotonic() - opened >= self._owner_hold:
                    del turn.open_requests[request_id]
            if turn.open_requests:
                # Waiting on its owner (an approval, a question): no clock.
                timeout = min(self._inactivity, self._owner_hold)
            else:
                timeout = turn.last_activity + self._inactivity - time.monotonic()
                if timeout <= 0:
                    raise StepFailed(
                        f"The agent showed no sign of life for {self._inactivity:g} seconds.",
                        retryable=True,
                    )
            turn.wake.clear()
            woken = asyncio.ensure_future(turn.wake.wait())
            try:
                await asyncio.wait({turn.done, woken}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)
            finally:
                woken.cancel()

    async def _completed_terminal(self, turn: _Turn) -> dict[str, Any]:
        """A turn that ended before its receipt was read (a resend): its reply, from history."""
        history = await self._read_history(turn.profile, turn.session_key)
        messages = history.get("messages") if isinstance(history, dict) else None
        reply = next((
            row for row in reversed(messages if isinstance(messages, list) else [])
            if isinstance(row, dict) and row.get("role") == "assistant" and row.get("runId") == turn.run_id
        ), None)
        if reply is None:
            raise StepFailed(REPLY_UNREADABLE)
        return {"state": "final", "runId": turn.run_id, "message": reply, "aborted": reply.get("aborted") is True}

    # ── stop ────────────────────────────────────────────────────────

    async def abort(self, profile: str, run_id: str) -> None:
        """Stop a turn. Never raises: a stop must always go through."""
        turn = self._by_run.get((profile, run_id))
        session_key = turn.session_key if turn is not None else self._recent.get((profile, run_id), "")
        result = await self._abort_quietly(profile, run_id, session_key)
        if turn is None or turn.done.done():
            return
        if not (isinstance(result, dict) and result.get("cancelled") is True):
            # The agent stopped nothing (it is not running, or the call
            # failed): no aborted frame will come, so the turn ends here.
            turn.done.set_result({"state": "aborted", "runId": run_id})

    async def _abort_quietly(self, profile: str, run_id: str, session_key: str) -> Any:
        # With no run id, ``chat.abort`` stops whatever runs in the conversation.
        params: dict[str, Any] = {"runId": run_id} if run_id else {}
        if session_key:
            params["sessionKey"] = session_key
        try:
            return await self._target_rpc(profile, "chat.abort", params, _ABORT_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - a stop is best effort and never fails its caller
            logger.warning("Workflow step: could not stop turn {} of agent {}: {}", run_id, profile, exc)
            return None

    # ── reading the conversation ────────────────────────────────────

    async def tool_calls(self, profile: str, session_key: str, name: str) -> list[dict[str, Any]]:
        """The arguments of ``name``'s calls in the conversation's last turn, oldest first."""
        history = await self._read_history(profile, session_key)
        messages = history.get("messages") if isinstance(history, dict) else None
        if not isinstance(messages, list):
            return []
        return _last_turn_arguments(messages, name)

    async def _read_history(self, profile: str, session_key: str) -> Any:
        try:
            return await self._target_rpc(profile, "chat.history", {"sessionKey": session_key}, _READ_TIMEOUT)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            raise self._failure(profile, exc) from exc

    # ── events ──────────────────────────────────────────────────────

    def handle_event(self, profile: str, event: str, payload: dict[str, Any]) -> bool:
        """Feed one event of an agent; ``True`` when it belongs to a turn this runner started."""
        if not isinstance(payload, dict):
            return False
        run_id = payload.get("runId")
        run_id = run_id if isinstance(run_id, str) else ""
        session_key = payload.get("sessionKey")
        session_key = session_key if isinstance(session_key, str) else ""
        turn = self._by_run.get((profile, run_id)) if run_id else None
        if turn is None and session_key:
            turn = self._by_session.get((profile, session_key))
        if turn is None:
            # A late frame of a turn that already ended here.
            return bool(run_id) and (profile, run_id) in self._recent
        if turn.run_id and run_id and run_id != turn.run_id:
            # Another run in this step's conversation (an earlier attempt's
            # late frame): the conversation is ours, the frame changes nothing.
            return True
        turn.last_activity = time.monotonic()
        request_id = payload.get("id")
        if event in _OWNER_OPENED and isinstance(request_id, str) and request_id:
            if len(turn.open_requests) < _MAX_OPEN_REQUESTS:
                turn.open_requests.setdefault(request_id, time.monotonic())
        elif event in _OWNER_CLOSED and isinstance(request_id, str):
            turn.open_requests.pop(request_id, None)
        elif event == "chat" and payload.get("state") in _TERMINAL_STATES:
            if not turn.run_id:
                if run_id and (run_id in turn.early or len(turn.early) < _MAX_EARLY_TERMINALS):
                    turn.early[run_id] = dict(payload)
            elif not turn.done.done():
                turn.done.set_result(dict(payload))
        elif run_id and run_id == (turn.run_id or turn.sent_as) and not turn.done.done():
            activity = turn.reader.read(event, payload)
            if activity is not None:
                turn.tell(activity)
        return True

    def requests_gone(self, profile: str, request_id: str = "") -> None:
        """The agent no longer waits on this request, or (no id) on any: it may have restarted.

        The turn's clock runs again from now, so a turn that went with its
        agent ends as one that shows no sign of life.
        """
        for (name, _session), turn in list(self._by_session.items()):
            if name != profile or not turn.open_requests:
                continue
            if request_id:
                if turn.open_requests.pop(request_id, None) is None:
                    continue
            else:
                turn.open_requests.clear()
            turn.last_activity = time.monotonic()
            turn.wake.set()

    # ── helpers ─────────────────────────────────────────────────────

    def _exists(self, profile: str) -> bool:
        try:
            return profile in set(self._profiles())
        except Exception as exc:  # noqa: BLE001 - an unreadable directory says nothing about this agent
            logger.warning("Workflow step: could not read the agents to check {}: {}", profile, exc)
            return True

    def _failure(self, profile: str, exc: BaseException) -> StepFailed:
        """The sentence a person reads for a failed call; never a raw exception."""
        if isinstance(exc, StepFailed):
            return exc
        if isinstance(exc, FileNotFoundError) or not self._exists(profile):
            return StepFailed(GONE)
        if isinstance(exc, ProfileHostError):
            if exc.code in _NOT_RUNNING_CODES:
                return StepFailed(NOT_RUNNING, retryable=exc.retryable)
            return StepFailed((exc.message or "").strip()[:_MAX_ERROR_CHARS] or NOT_TAKEN, retryable=exc.retryable)
        if isinstance(exc, (asyncio.TimeoutError, ConnectionError)):
            return StepFailed(UNREACHABLE, retryable=True)
        logger.opt(exception=exc).warning("Workflow step: a call to agent {} failed", profile)
        return StepFailed(NOT_TAKEN)

    def _remember(self, profile: str, run_id: str, session_key: str) -> None:
        self._recent[(profile, run_id)] = session_key
        self._recent.move_to_end((profile, run_id))
        while len(self._recent) > _RECENT_RUNS:
            self._recent.popitem(last=False)


def _turn_result(run_id: str, terminal: dict[str, Any]) -> TurnResult:
    # The host's own reading of a profile's terminal frame and its reply.
    from flowly.profile_host import _profile_reply_text, _profile_terminal_state

    state = _profile_terminal_state(terminal)
    if state not in _TERMINAL_STATES:
        state = "error"
    text = _profile_reply_text(terminal.get("message"))
    if state == "error":
        reason = terminal.get("errorMessage")
        reason = reason.strip()[:_MAX_ERROR_CHARS] if isinstance(reason, str) else ""
        text = reason or text or TURN_ERROR
    return TurnResult(run_id=run_id, text=text, state=state)


def _last_turn_arguments(messages: list[Any], name: str) -> list[dict[str, Any]]:
    start = 0
    for index in range(len(messages) - 1, -1, -1):
        row = messages[index]
        # A message taken into a running turn (``turnSteer``) starts no turn.
        if isinstance(row, dict) and row.get("role") == "user" and row.get("turnSteer") is not True:
            start = index + 1
            break
    found: list[dict[str, Any]] = []
    for row in messages[start:]:
        if not isinstance(row, dict) or row.get("role") != "assistant":
            continue
        calls = row.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for call in calls:
            function = call.get("function") if isinstance(call, dict) else None
            if not isinstance(function, dict) or function.get("name") != name:
                continue
            arguments = _arguments(function.get("arguments"))
            if arguments is not None:
                found.append(arguments)
    return found


def _arguments(value: Any) -> dict[str, Any] | None:
    if isinstance(value, dict):
        return dict(value)
    if not isinstance(value, str):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, dict) else None
