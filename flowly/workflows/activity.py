"""What a running step does right now: thinking, using a tool, or writing.

The apps draw this on the step's card while it runs. It is a passing sight,
not a record: it lives in this process's memory, is never saved, and is gone
when the step ends or Flowly restarts.

``TurnReader`` reads an agent turn's own events into one of

- ``{"kind": "thinking"}``
- ``{"kind": "tool", "tool": <name>, "detail"?: <what it is used on>}``
- ``{"kind": "writing", "text": <the tail of what is being written>}``

and ``code_activity`` does the same for a code session's run. ``detail`` is
what Activity shows of a call (``flowly.activity.steps``): the search words,
the file's name, the site, the program. Nothing else of a call's arguments,
and nothing of its result, reaches an event.

``ActivityBoard`` holds the newest state of every live step and tells the
clients, at most once an ``interval`` per step and only when it changed; what
arrives in between is replaced by what follows it, and the last one always
goes out. The engine opens a step's line when it hands the step to its runner
and ends it before the step's outcome is told, so nothing of a step follows
its end. A line belongs to one attempt: what an earlier attempt still reports
is dropped.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from flowly.activity.steps import describe_step
from flowly.tool_activity import is_internal_tool

MAX_TEXT_CHARS = 280
MAX_TOOL_CHARS = 128
#: About two a second for one step.
INTERVAL_SECONDS = 0.5
#: How long a step's end waits for an event that is already on its way out.
SETTLE_SECONDS = 1.0

THINKING: dict[str, Any] = {"kind": "thinking"}

# Kept behind the tail, so its start can be judged by what came before it.
_KEPT_CHARS = 4 * MAX_TEXT_CHARS
_MAX_CALLS = 64
_CALL_OPEN = frozenset({"queued", "running"})
_ZWJ = "‍"
# A code session's phases that say what it does; one that waits on the owner,
# or has not begun, leaves the last one standing.
_CODE_THINKING = frozenset({"thinking", "summarizing", "compacting", "retrying"})

#: A runner's way to say what its step does now. Never raises, never waits.
Report = Callable[[dict[str, Any]], None]


def ignore(activity: dict[str, Any]) -> None:
    """The ``Report`` of a step nobody watches."""


# ── reading ─────────────────────────────────────────────────────────


def _joins_previous(char: str) -> bool:
    """Whether ``char`` is drawn as part of the one before it."""
    return char == _ZWJ or unicodedata.category(char).startswith("M") or 0x1F3FB <= ord(char) <= 0x1F3FF


def _is_flag_half(char: str) -> bool:
    return 0x1F1E6 <= ord(char) <= 0x1F1FF


def tail(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    """The end of ``text``, at most ``limit`` characters, never starting inside a drawn character."""
    if len(text) <= limit:
        return text
    start = len(text) - limit
    while start < len(text) and (_joins_previous(text[start]) or text[start - 1] == _ZWJ):
        start += 1
    if start < len(text) and _is_flag_half(text[start]):
        # A flag is two letters: an odd number of them before the cut splits one.
        before = start
        while before > 0 and _is_flag_half(text[before - 1]):
            before -= 1
        if (start - before) % 2:
            start += 1
    return text[start:]


def _tool(name: str, detail: str = "") -> dict[str, Any]:
    return {"kind": "tool", "tool": name[:MAX_TOOL_CHARS], **({"detail": detail} if detail else {})}


def _detail(name: str, arguments: Any) -> str:
    """What a call is used on, in words its owner can read; "" when that is not safely known."""
    try:
        values = json.loads(arguments) if isinstance(arguments, str) else arguments
    except ValueError:  # cut in the middle, or still being written
        return ""
    step = describe_step(name, values)
    # Of a connected tool it would only be the tool's name again.
    return "" if step["kind"] == "mcp" else step["target"]


class TurnReader:
    """One turn's events, read in order, into what the turn does now."""

    def __init__(self) -> None:
        self._text = ""
        self._calls: dict[str, tuple[dict[str, Any], str]] = {}  # call id -> (what it shows, state), oldest first

    def read(self, event: str, payload: dict[str, Any]) -> dict[str, Any] | None:
        """The activity after this event; ``None`` when it says nothing new."""
        if event == "agent":
            return self._wrote(payload)
        if event != "chat":
            return None
        state = payload.get("state")
        if state == "run_started":
            return dict(THINKING)
        if state == "tool_progress":
            return self._called(payload.get("call"))
        if state == "iteration_step" and payload.get("role") == "assistant" and payload.get("tool_calls"):
            # What it wrote before its tools is finished; the next text is a new one.
            self._text = ""
            return self._now()
        return None

    def _wrote(self, payload: dict[str, Any]) -> dict[str, Any] | None:
        data = payload.get("data")
        piece = data.get("text") if isinstance(data, dict) else None
        if payload.get("stream") != "assistant" or not isinstance(piece, str) or not piece:
            return None
        # A call the agent has moved on from without a last word on it.
        self._calls.clear()
        self._text = (self._text + piece)[-_KEPT_CHARS:]
        shown = tail(self._text)
        return {"kind": "writing", "text": shown} if shown.strip() else None

    def _called(self, call: Any) -> dict[str, Any] | None:
        if not isinstance(call, dict):
            return None
        call_id, name = call.get("id"), call.get("name")
        if not isinstance(call_id, str) or not isinstance(name, str) or not name or is_internal_tool(name):
            return None
        state = str(call.get("state") or "")
        if state in _CALL_OPEN:
            if call_id in self._calls or len(self._calls) < _MAX_CALLS:
                self._calls[call_id] = (_tool(name, _detail(name, call.get("arguments"))), state)
            self._text = ""
        elif self._calls.pop(call_id, None) is None:
            return None
        return self._now()

    def _now(self) -> dict[str, Any]:
        running = [shown for shown, state in self._calls.values() if state == "running"]
        calls = running or [shown for shown, _state in self._calls.values()]
        return dict(calls[-1]) if calls else dict(THINKING)


def code_activity(value: Any) -> dict[str, Any] | None:
    """What a code session's run says it does (its view's ``activity``), or ``None``.

    Its run reports phases and tools only. The words it writes go out as a
    stream of their own, to those who lease it (``subagents.watch``).
    """
    if not isinstance(value, dict):
        return None
    phase, name = value.get("phase"), value.get("tool")
    if phase == "tool" and isinstance(name, str) and name.strip():
        return _tool(name.strip())
    return dict(THINKING) if phase in _CODE_THINKING else None


# ── the board ───────────────────────────────────────────────────────


@dataclass(eq=False)
class _Line:
    """The live state of one attempt of one step."""

    workflow_id: str
    run_id: str
    node_id: str
    attempt: int
    now: dict[str, Any] | None = None
    sent: dict[str, Any] | None = None
    sent_at: float = float("-inf")
    sending: bool = False
    open: bool = True
    task: asyncio.Task[None] | None = None


class ActivityBoard:
    """The newest activity of every live step, and its throttled events."""

    def __init__(
        self,
        on_event: Callable[[dict[str, Any]], Awaitable[None] | None] | None = None,
        *,
        interval: float = INTERVAL_SECONDS,
    ) -> None:
        self._on_event = on_event
        self._interval = float(interval)
        self._lines: dict[tuple[str, str], _Line] = {}

    def begin(self, workflow_id: str, run_id: str, node_id: str, attempt: int) -> Report:
        """Open the line of a step's attempt; the returned call reports on it until it ends."""
        held = self._lines.pop((run_id, node_id), None)
        if held is not None:
            self._close(held)
        line = _Line(workflow_id=workflow_id, run_id=run_id, node_id=node_id, attempt=attempt)
        self._lines[(run_id, node_id)] = line

        def report(activity: dict[str, Any]) -> None:
            self._set(line, activity)

        return report

    def current(self, run_id: str, node_id: str, attempt: int) -> dict[str, Any] | None:
        """What this attempt does now; ``None`` when it is not live here or has said nothing yet."""
        line = self._lines.get((run_id, node_id))
        if line is None or line.attempt != attempt or line.now is None:
            return None
        return dict(line.now)

    async def end(self, run_id: str, node_id: str, attempt: int) -> None:
        """The attempt ended: nothing of it is sent once this returns."""
        line = self._lines.get((run_id, node_id))
        if line is not None and line.attempt == attempt:
            await self._end([line])

    async def end_run(self, run_id: str) -> None:
        """Every step of the run ended."""
        await self._end([line for line in self._lines.values() if line.run_id == run_id])

    def close(self) -> None:
        """The host is stopping: every line goes, with what it still had to say."""
        for line in self._lines.values():
            line.open = False
            if line.task is not None:
                line.task.cancel()
        self._lines.clear()

    async def _end(self, lines: list[_Line]) -> None:
        for line in lines:
            self._close(line)
            if self._lines.get((line.run_id, line.node_id)) is line:
                del self._lines[(line.run_id, line.node_id)]
        # An event already being written to the clients is let through first, or
        # it could reach one of them after the step's end. A client that does
        # not take it holds the run up no longer than this.
        leaving = {line.task for line in lines if line.sending and line.task is not None}
        if leaving:
            await asyncio.wait(leaving, timeout=SETTLE_SECONDS)

    @staticmethod
    def _close(line: _Line) -> None:
        line.open = False
        if line.task is not None and not line.sending:
            line.task.cancel()

    def _set(self, line: _Line, activity: dict[str, Any]) -> None:
        if not line.open or activity == line.now:
            return
        line.now = dict(activity)
        if self._on_event is not None and line.task is None:
            line.task = asyncio.get_running_loop().create_task(
                self._tell(line), name=f"workflow-activity:{line.run_id}:{line.node_id}",
            )

    async def _tell(self, line: _Line) -> None:
        """Send what the line says until it says nothing new."""
        try:
            while line.open and line.now != line.sent:
                wait = line.sent_at + self._interval - time.monotonic()
                if wait > 0:
                    await asyncio.sleep(wait)
                    continue
                line.sent, line.sent_at = line.now, time.monotonic()
                line.sending = True
                try:
                    await self._send(line)
                finally:
                    line.sending = False
        finally:
            line.task = None

    async def _send(self, line: _Line) -> None:
        if self._on_event is None or line.sent is None:
            return
        try:
            result = self._on_event({
                "type": "activity",
                "workflowId": line.workflow_id,
                "runId": line.run_id,
                "nodeId": line.node_id,
                "attempt": line.attempt,
                "activity": dict(line.sent),
            })
            if inspect.isawaitable(result):
                await result
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a listener's trouble is never the run's
            logger.exception("[Workflows] The activity listener failed")
