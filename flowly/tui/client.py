"""Async WebSocket client for the flowly gateway."""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Awaitable, Callable
from urllib.parse import quote

import aiohttp

from flowly.artifacts.summary import artifact_summary


class ClarifyRefused(Exception):
    """The question still waits, but did not take the answer sent."""


class GatewayUnavailable(Exception):
    pass


@dataclass
class StreamDelta:
    run_id: str
    text: str


@dataclass
class GoalNotice:
    """A goal lifecycle report (achieved / paused). System line, not a reply."""
    session_key: str
    text: str


@dataclass
class AgentAuthoredUser:
    """A user-role turn the agent authored (a standing goal's next step).

    Nobody typed it, so the TUI never echoed it locally — without this the
    reply would stream in with nothing above it explaining why.
    """
    run_id: str
    session_key: str
    text: str


@dataclass
class ChatFinal:
    run_id: str
    session_key: str
    text: str
    usage: dict[str, Any] | None = None
    # Context occupancy + ceiling, normalized by the agent for the provider
    # that ran the turn. ``usage`` alone answers neither: its ``prompt_tokens``
    # is the full input on OpenAI-shaped providers but only the uncached
    # remainder on native Anthropic, and the ceiling comes from a catalogue
    # keyed by the active provider. ``None`` from a gateway that predates them.
    context_tokens: int | None = None
    context_window: int | None = None
    context_tokens_stale: bool | None = None
    context_tokens_source: str | None = None
    context_tokens_measured_at: str | None = None


@dataclass
class ChatAborted:
    run_id: str
    session_key: str


@dataclass
class ChatError:
    run_id: str
    session_key: str
    message: str
    context_tokens: int | None = None
    context_window: int | None = None
    context_tokens_stale: bool | None = None
    context_tokens_source: str | None = None


@dataclass
class ApprovalRequest:
    request_id: str
    command: str
    reasons: list[str]
    raw: dict[str, Any]
    session_key: str = ""
    expires_at: float | None = None
    cwd: str | None = None
    resolved_path: str | None = None
    # Whether "Always allow" is meaningful for this request (default True for
    # back-compat with older gateways that don't send the flag).
    supports_always: bool = True


@dataclass
class ToolStart:
    tool_call_id: str
    name: str
    args: dict[str, Any]
    session_key: str


@dataclass
class ToolComplete:
    tool_call_id: str
    name: str
    success: bool
    duration_ms: int
    preview: str
    session_key: str


@dataclass
class ConnectionLost:
    reason: str


@dataclass
class Reconnecting:
    attempt: int
    delay_s: float
    last_error: str


@dataclass
class Reconnected:
    attempt: int


@dataclass
class SubagentStarted:
    run_id: str
    label: str
    task: str
    model: str
    raw: dict[str, Any]


@dataclass
class SubagentCompleted:
    run_id: str
    label: str
    status: str
    error: str | None
    raw: dict[str, Any]


@dataclass
class CompactionEvent:
    """Gateway broadcasts this when context compacts mid-conversation.

    ``phase`` is ``started``, ``completed`` or ``failed``; the token counts
    are only meaningful once the phase is terminal.
    """
    phase: str
    messages_removed: int
    before_tokens: int
    after_tokens: int
    session_key: str
    raw: dict[str, Any]
    #: Identity of this compaction cycle. Every phase of one cycle carries the
    #: same value, so a terminal can be matched to the ``started`` it closes
    #: instead of closing whatever notice happens to be on screen.
    compaction_id: str = ""


@dataclass
class ArtifactEvent:
    action: str
    artifact: dict[str, Any]


@dataclass
class PlanUpdated:
    """Full plan snapshot (revision-guarded) — drives the composer plan panel."""
    plan: dict[str, Any]


@dataclass
class GoalUpdated:
    """Full standing-goal snapshot (revision-guarded) — drives the goal strip."""
    goal: dict[str, Any]


@dataclass
class PlanApprovalRequested:
    """A plan revision is awaiting the user's decision — opens the plan tray."""
    plan: dict[str, Any]


@dataclass
class ClarifyRequested:
    """The agent asked a question and is BLOCKED on the answer.

    ``choices`` is empty for an open-ended question; surfaces always offer a
    free-text answer on top of whatever choices came in.

    ``question_id`` is set when the request takes answers to its questions
    (flowly.clarify.answers): the TUI answers them one at a time, the first
    each time, and the agent asks again what is left. ``number`` of
    ``question_count`` places it ("2 of 3"); ``multiple`` lets several
    choices be picked.
    """
    clarify_id: str
    question: str
    choices: tuple[str, ...]
    session_key: str
    expires_at: float
    question_id: str = ""
    multiple: bool = False
    number: int = 0
    question_count: int = 0


def clarify_requested_from_wire(payload: dict[str, Any]) -> ClarifyRequested:
    """An ``agent.clarify.requested`` / ``agent.clarify.list`` item, as the
    TUI shows it: the request's first question."""
    raw_choices = payload.get("choices")
    choices = tuple(
        str(c) for c in raw_choices if str(c).strip()
    ) if isinstance(raw_choices, list) else ()
    questions = payload.get("questions")
    first = questions[0] if isinstance(questions, list) and questions and isinstance(questions[0], dict) else None
    count = payload.get("questionCount")
    number = first.get("number") if first else None
    return ClarifyRequested(
        clarify_id=str(payload.get("id") or ""),
        question=str(payload.get("question") or ""),
        choices=choices,
        session_key=str(payload.get("sessionKey") or ""),
        expires_at=float(payload.get("expiresAt") or 0.0),
        question_id=str(first.get("id") or "") if first else "",
        multiple=bool(first.get("multiple") is True) if first else False,
        number=number if isinstance(number, int) and not isinstance(number, bool) else 0,
        question_count=count if isinstance(count, int) and not isinstance(count, bool) else 0,
    )


@dataclass
class ClarifyClosed:
    """The question stopped waiting — answered elsewhere, or timed out."""
    clarify_id: str
    reason: str
    session_key: str


Event = (
    StreamDelta
    | ChatFinal
    | ChatAborted
    | ChatError
    | ApprovalRequest
    | ToolStart
    | ToolComplete
    | ConnectionLost
    | Reconnecting
    | Reconnected
    | SubagentStarted
    | SubagentCompleted
    | CompactionEvent
    | ArtifactEvent
    | PlanUpdated
    | PlanApprovalRequested
    | ClarifyRequested
    | ClarifyClosed
    | dict[str, Any]
)


class GatewayClient:
    """Minimal async client speaking flowly's gateway WS protocol.

    Single connection, single session. The TUI owns one instance.
    Events flow through ``events()`` as a typed async iterator;
    RPCs are fire-and-forget plus optional ``await_reply``.
    """

    # Reconnect tuning — exponential backoff capped at 30s, give up after N
    RECONNECT_BACKOFF: tuple[float, ...] = (1, 2, 4, 8, 15, 30, 30, 30)
    HEARTBEAT_SILENCE_S: float = 30.0   # send manual ping after this much silence
    HEARTBEAT_PONG_TIMEOUT_S: float = 8.0  # treat as dead if no pong arrives

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18790,
        *,
        token: str = "",
        url_provider: "Callable[[], Awaitable[str]] | None" = None,
    ) -> None:
        """Create a gateway client.

        ``host`` / ``port`` produce the default ``ws://host:port/ws`` URL.
        ``token`` is the gateway's remote-access token (``config.gateway.token``):
        when the gateway is exposed remotely it requires auth for EVERY client,
        including this same-machine TUI, so we present the configured token as a
        ``?token=`` query param. Empty token → no param → unchanged loopback
        behaviour (a gateway with no token needs none). By design,
        ``auth_required`` follows the bind mode and local clients still
        authenticate with the configured token (no loopback bypass).
        ``url_provider`` overrides the URL with an awaitable supplier called on
        every (re)connect — used by the relay client to mint a fresh JWT.
        """
        _tok = (token or "").strip()
        self._url = f"ws://{host}:{port}/ws" + (f"?token={quote(_tok, safe='')}" if _tok else "")
        self._url_provider = url_provider
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._inbox: asyncio.Queue[Event] = asyncio.Queue()
        self._reader_task: asyncio.Task[None] | None = None
        self._watchdog_task: asyncio.Task[None] | None = None
        self._supervisor_task: asyncio.Task[None] | None = None
        self._closed = False
        self._last_recv_ts: float = 0.0
        self._pong_pending: bool = False

    async def _resolve_url(self) -> str:
        """Return the URL to dial. Re-evaluated on every reconnect."""
        if self._url_provider is not None:
            return await self._url_provider()
        return self._url

    async def connect(self) -> None:
        """Initial connect — raises GatewayUnavailable on failure.

        Once connected, ``_supervisor_task`` keeps the connection alive
        across drops (auto-reconnect with backoff). Call ``close()`` to
        stop the supervisor and tear down sockets.
        """
        await self._connect_socket()
        self._supervisor_task = asyncio.create_task(self._supervise())

    async def _connect_socket(self) -> None:
        """Open a single fresh WS — used by both initial connect and reconnect."""
        if self._session is None:
            self._session = aiohttp.ClientSession()
        url = await self._resolve_url()
        try:
            self._ws = await self._session.ws_connect(
                url, heartbeat=20.0, autoping=True
            )
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError) as exc:
            # Strip query string from logged URL so we don't leak short-lived
            # JWTs into stderr or error banners.
            safe = url.split("?", 1)[0]
            raise GatewayUnavailable(
                f"could not reach gateway at {safe}: {exc}"
            ) from exc
        self._last_recv_ts = time.monotonic()
        self._pong_pending = False
        self._reader_task = asyncio.create_task(self._reader_loop())
        self._watchdog_task = asyncio.create_task(self._heartbeat_watchdog())

    async def _supervise(self) -> None:
        """Keep reconnecting after drops with rapid-drop give-up.

        If 3 freshly-connected sockets close within ``RAPID_DROP_S``
        seconds in a row, we declare the link broken and emit
        ``ConnectionLost``. Without this the transcript fills with
        "reconnected · attempt 1" spam every second when the peer
        rejects every handshake (e.g. relay sees a bad JWT).
        """
        RAPID_DROP_S = 10.0
        RAPID_DROP_GIVE_UP = 3
        consecutive_rapid_drops = 0

        while not self._closed:
            connect_ts = self._last_recv_ts
            if self._reader_task:
                try:
                    await self._reader_task
                except Exception:
                    pass
            if self._closed:
                return

            if connect_ts and (time.monotonic() - connect_ts) < RAPID_DROP_S:
                consecutive_rapid_drops += 1
            else:
                consecutive_rapid_drops = 0

            # Bail out instead of churning forever on a peer that's actively
            # refusing us. The TUI's ConnectionLost handler surfaces the
            # underlying close reason (see ``_last_close_reason``).
            if consecutive_rapid_drops >= RAPID_DROP_GIVE_UP:
                last_reason = getattr(self, "_last_close_reason", "unknown")
                await self._inbox.put(
                    ConnectionLost(
                        reason=(
                            f"peer rejected {consecutive_rapid_drops} attempts in a row · "
                            f"last: {last_reason}"
                        )
                    )
                )
                return

            last_err = "connection lost"
            for attempt, delay in enumerate(self.RECONNECT_BACKOFF, start=1):
                if self._closed:
                    return
                await self._inbox.put(
                    Reconnecting(attempt=attempt, delay_s=delay, last_error=last_err)
                )
                await asyncio.sleep(delay)
                try:
                    if self._watchdog_task and not self._watchdog_task.done():
                        self._watchdog_task.cancel()
                    if self._ws and not self._ws.closed:
                        await self._ws.close()
                    await self._connect_socket()
                    await self._inbox.put(Reconnected(attempt=attempt))
                    break
                except GatewayUnavailable as exc:
                    last_err = str(exc)
                    continue
            else:
                await self._inbox.put(
                    ConnectionLost(reason=f"gave up reconnecting: {last_err}")
                )
                return

    async def _heartbeat_watchdog(self) -> None:
        """Detect dead connections silently: ping after silence, reconnect on miss."""
        try:
            while not self._closed and self._ws and not self._ws.closed:
                await asyncio.sleep(2.0)
                silence = time.monotonic() - self._last_recv_ts
                if silence < self.HEARTBEAT_SILENCE_S:
                    continue
                if self._pong_pending:
                    if silence > self.HEARTBEAT_SILENCE_S + self.HEARTBEAT_PONG_TIMEOUT_S:
                        # No pong despite our nudge — force the reader to exit.
                        if self._ws and not self._ws.closed:
                            await self._ws.close(code=4000, message=b"watchdog timeout")
                        return
                    continue
                # Send a manual JSON ping that the server explicitly handles.
                self._pong_pending = True
                try:
                    if self._ws and not self._ws.closed:
                        await self._ws.send_json({
                            "type": "ping",
                            "timestamp": int(time.monotonic() * 1000),
                        })
                except Exception:
                    return
        except asyncio.CancelledError:
            raise

    async def close(self) -> None:
        self._closed = True
        for t in (self._supervisor_task, self._watchdog_task, self._reader_task):
            if t and not t.done():
                t.cancel()
        if self._ws and not self._ws.closed:
            await self._ws.close()
        if self._session and not self._session.closed:
            await self._session.close()

    # --- public RPC helpers ----------------------------------------

    async def chat_send(
        self,
        message: str,
        *,
        session_key: str,
        run_id: str | None = None,
        attachments: list[dict[str, Any]] | None = None,
    ) -> str:
        params: dict[str, Any] = {
            "message": message,
            "sessionKey": session_key,
            "idempotencyKey": run_id or str(uuid.uuid4()),
        }
        if attachments:
            params["attachments"] = attachments
        rid = await self._rpc(
            "chat.send",
            params,
        )
        reply = await self._await_reply(rid, timeout=10.0)
        return reply.get("runId", "")

    async def chat_abort(self, run_id: str) -> None:
        await self._rpc("chat.abort", {"runId": run_id})

    async def chat_history(self, session_key: str, limit: int = 50) -> list[dict[str, Any]]:
        rid = await self._rpc("chat.history", {"sessionKey": session_key, "limit": limit})
        reply = await self._await_reply(rid, timeout=10.0)
        return reply.get("messages", [])

    async def chat_compact(
        self, session_key: str, instructions: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"sessionKey": session_key}
        if instructions:
            params["instructions"] = instructions
        rid = await self._rpc("chat.compact", params)
        return await self._await_reply(rid, timeout=120.0)

    async def chat_clear(self, session_key: str) -> dict[str, Any]:
        rid = await self._rpc("chat.clear", {"sessionKey": session_key})
        return await self._await_reply(rid, timeout=10.0)

    async def chat_retry(self, session_key: str) -> dict[str, Any]:
        """Drop trailing assistant chain; return ``{ok, text, removed}``.

        Client typically follows up with ``chat_send(text)`` when ``ok``
        and surfaces ``reason`` as a no-op message otherwise.
        """
        rid = await self._rpc("chat.retry", {"sessionKey": session_key})
        return await self._await_reply(rid, timeout=10.0)

    async def chat_undo(self, session_key: str) -> dict[str, Any]:
        """Drop the last user+assistant turn; return ``{ok, text, removed}``.

        Client uses ``text`` to optionally pre-fill the composer for an
        edit-and-resubmit flow, then refreshes via ``chat_history``.
        """
        rid = await self._rpc("chat.undo", {"sessionKey": session_key})
        return await self._await_reply(rid, timeout=10.0)

    async def commands_list(self) -> dict[str, list[dict[str, Any]]]:
        rid = await self._rpc("commands.list", {})
        return await self._await_reply(rid, timeout=10.0)

    async def board_snapshot(self) -> dict[str, Any] | None:
        rid = await self._rpc("board.snapshot", {})
        reply = await self._await_reply(rid, timeout=10.0)
        return reply.get("snapshot")

    async def board_action(self, payload: dict[str, Any]) -> dict[str, Any]:
        rid = await self._rpc("board.action", payload)
        return await self._await_reply(rid, timeout=15.0)

    async def sessions_list(self, limit: int = 50) -> list[dict[str, Any]]:
        rid = await self._rpc("sessions.list", {"limit": limit})
        reply = await self._await_reply(rid, timeout=10.0)
        return reply.get("sessions", [])

    async def session_delete(self, session_key: str) -> bool:
        rid = await self._rpc("sessions.delete", {"sessionKey": session_key})
        reply = await self._await_reply(rid, timeout=10.0)
        return bool(reply.get("deleted"))

    async def audit_list(
        self,
        *,
        limit: int = 100,
        offset: int = 0,
        tool: str | None = None,
        date: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"limit": limit, "offset": offset}
        if tool: params["tool"] = tool
        if date: params["date"] = date
        if search: params["search"] = search
        rid = await self._rpc("audit.list", params)
        reply = await self._await_reply(rid, timeout=15.0)
        return reply.get("entries", []) if isinstance(reply, dict) else []

    async def audit_stats(self) -> dict[str, Any]:
        rid = await self._rpc("audit.stats", {})
        return await self._await_reply(rid, timeout=10.0)

    async def approval_list(self) -> list[dict[str, Any]]:
        rid = await self._rpc("exec.approval.list", {})
        reply = await self._await_reply(rid, timeout=5.0)
        return reply.get("approvals", [])

    # --- memory review queue ---------------------------------------

    async def memory_review(self) -> list[dict[str, Any]]:
        """Items awaiting review (the governance ``needs_review`` queue)."""
        rid = await self._rpc("memory.review", {})
        reply = await self._await_reply(rid, timeout=5.0)
        return reply.get("items", [])

    async def memory_accept(self, item_id: str) -> dict[str, Any] | None:
        rid = await self._rpc("memory.accept", {"id": item_id})
        reply = await self._await_reply(rid, timeout=5.0)
        return reply.get("item")

    async def memory_reject(self, item_id: str) -> dict[str, Any] | None:
        rid = await self._rpc("memory.reject", {"id": item_id})
        reply = await self._await_reply(rid, timeout=5.0)
        return reply.get("item")

    async def artifacts_list(
        self,
        *,
        limit: int = 50,
        search: str | None = None,
        type: str | None = None,
        session_key: str | None = None,
        include_content: bool = True,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {
            "limit": limit,
            "includeContent": include_content,
        }
        if search:
            params["search"] = search
        if type:
            params["type"] = type
        if session_key is not None:
            params["sessionKey"] = session_key
        rid = await self._rpc("artifacts.list", params)
        reply = await self._await_reply(rid, timeout=10.0)
        artifacts = list(reply.get("artifacts", []))
        # Defensive compatibility with older gateways that ignore sessionKey
        # and includeContent. Never leak another chat's rows into the hint.
        if session_key is not None:
            artifacts = [
                artifact
                for artifact in artifacts
                if artifact.get("session_key") == session_key
            ]
        if not include_content:
            artifacts = [artifact_summary(artifact) for artifact in artifacts]
        return artifacts

    async def artifacts_get(self, artifact_id: str) -> dict[str, Any] | None:
        rid = await self._rpc("artifacts.get", {"id": artifact_id})
        reply = await self._await_reply(rid, timeout=10.0)
        return reply.get("artifact") if isinstance(reply, dict) else None

    # --- manual spawn ---------------------------------------------

    async def subagents_spawn(self, task: str, *, session_key: str) -> dict[str, Any]:
        """Manually launch a background subagent; result lands in ``session_key``."""
        params: dict[str, Any] = {"task": task, "sessionKey": session_key}
        rid = await self._rpc("subagents.spawn", params)
        return await self._await_reply(rid, timeout=15.0)

    async def approval_resolve(
        self, request_id: str, decision: str, *, remember: bool = False
    ) -> None:
        # decision: "allow-once" | "allow-always" | "deny"
        await self._rpc(
            "exec.approval.resolve",
            {"id": request_id, "requestId": request_id, "decision": decision, "remember": remember},
        )

    # --- plan mode --------------------------------------------------

    async def plan_get(self, session_key: str) -> dict[str, Any] | None:
        """Current plan snapshot for a session (canonical resume source)."""
        rid = await self._rpc("plan.get", {"sessionKey": session_key})
        reply = await self._await_reply(rid, timeout=5.0)
        plan = reply.get("plan")
        return plan if isinstance(plan, dict) else None

    async def goal_get(self, session_key: str) -> dict[str, Any] | None:
        """Current standing-goal snapshot (canonical resume source). Older
        bots without ``goal.*`` reject the RPC; callers treat that as no goal."""
        rid = await self._rpc("goal.get", {"sessionKey": session_key})
        reply = await self._await_reply(rid, timeout=5.0)
        goal = reply.get("goal")
        return goal if isinstance(goal, dict) else None

    async def plan_resolve(
        self,
        plan_id: str,
        decision: str,
        *,
        feedback: str | None = None,
        expected_revision: int | None = None,
        decision_id: str | None = None,
    ) -> dict[str, Any]:
        """Approve / reject / revise a pending plan approval."""
        params: dict[str, Any] = {"planId": plan_id, "decision": decision}
        if feedback:
            params["feedback"] = feedback
        if expected_revision is not None:
            params["expectedRevision"] = expected_revision
        if decision_id:
            params["decisionId"] = decision_id
        rid = await self._rpc("plan.resolve", params)
        return await self._await_reply(rid, timeout=10.0)

    async def plan_mode_get(self, session_key: str) -> bool:
        """Whether the standing plan mode is on for this session."""
        rid = await self._rpc("plan.mode.get", {"sessionKey": session_key})
        reply = await self._await_reply(rid, timeout=5.0)
        return bool(reply.get("sticky"))

    async def plan_mode_set(self, session_key: str, sticky: bool) -> bool:
        rid = await self._rpc(
            "plan.mode.set", {"sessionKey": session_key, "sticky": sticky}
        )
        reply = await self._await_reply(rid, timeout=5.0)
        return bool(reply.get("sticky"))

    # --- clarify ----------------------------------------------------

    async def clarify_resolve(
        self, clarify_id: str, answer: str, *, answers: list[dict[str, Any]] | None = None,
    ) -> bool:
        """Send the user's answer back to the waiting agent: ``answer`` as
        text, or ``answers`` to the request's questions.

        ``False`` means the question was already settled (answered on another
        device, or expired) — the caller should drop its prompt. Raises
        :class:`ClarifyRefused` when the question still waits but did not take
        this answer: the prompt stays.
        """
        params: dict[str, Any] = {"id": clarify_id}
        if answers is not None:
            params["answers"] = answers
        else:
            params["answer"] = answer
        rid = await self._rpc("agent.clarify.resolve", params)
        reply = await self._await_reply(rid, timeout=10.0)
        error = reply.get("error")
        if isinstance(error, dict) and error.get("code") == "INVALID_REQUEST":
            raise ClarifyRefused(str(error.get("message") or "answer not taken"))
        return bool(reply.get("ok")) and not error

    async def clarify_list(self) -> list[dict[str, Any]]:
        """Questions still waiting for an answer (resume after a restart)."""
        rid = await self._rpc("agent.clarify.list", {})
        reply = await self._await_reply(rid, timeout=5.0)
        items = reply.get("clarifies")
        return [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []

    async def chat_inflight(self, session_key: str) -> dict[str, Any]:
        """Snapshot of a still-streaming run (+ current plan) for re-entry.

        Calling this also rebinds the session's live stream to THIS socket on
        the gateway, so subsequent deltas of an in-flight turn arrive here.
        """
        rid = await self._rpc("chat.inflight", {"sessionKey": session_key})
        return await self._await_reply(rid, timeout=5.0)

    # --- standing approval policy ----------------------------------

    async def exec_policy_get(self) -> dict[str, Any]:
        """Current standing exec policy: {security, ask, allowlist:[...]}."""
        rid = await self._rpc("exec.policy.get", {})
        return await self._await_reply(rid, timeout=5.0)

    async def exec_policy_set(
        self, *, security: str | None = None, ask: str | None = None
    ) -> dict[str, Any]:
        params: dict[str, Any] = {}
        if security is not None:
            params["security"] = security
        if ask is not None:
            params["ask"] = ask
        rid = await self._rpc("exec.policy.set", params)
        return await self._await_reply(rid, timeout=5.0)

    async def exec_policy_allowlist_remove(self, pattern: str) -> dict[str, Any]:
        rid = await self._rpc("exec.policy.allowlist.remove", {"pattern": pattern})
        return await self._await_reply(rid, timeout=5.0)

    async def codex_policy_get(self) -> dict[str, Any]:
        """Current codex_session policy: {enabled, sandbox, approvalPolicy, ...}."""
        rid = await self._rpc("codex.policy.get", {})
        return await self._await_reply(rid, timeout=5.0)

    async def codex_policy_set(
        self, *, approval_policy: str | None = None, sandbox: str | None = None
    ) -> dict[str, Any]:
        """Set codex approval policy / sandbox. Applied live by the gateway
        (warm-session drop + tool re-register); ``willRestart`` in the reply
        means no live-reload callback was wired so a restart is needed instead.
        A little more headroom than the exec calls: the live reload drops warm
        Codex subprocesses, which can take a moment.
        """
        params: dict[str, Any] = {}
        if approval_policy is not None:
            params["approvalPolicy"] = approval_policy
        if sandbox is not None:
            params["sandbox"] = sandbox
        rid = await self._rpc("codex.policy.set", params)
        return await self._await_reply(rid, timeout=10.0)

    # --- event consumption -----------------------------------------

    async def events(self) -> AsyncIterator[Event]:
        while True:
            ev = await self._inbox.get()
            yield ev

    # --- internals -------------------------------------------------

    async def _rpc(self, method: str, params: dict[str, Any]) -> str:
        assert self._ws is not None
        rpc_id = str(uuid.uuid4())
        await self._ws.send_json(
            {"type": "rpc", "id": rpc_id, "method": method, "params": params}
        )
        return rpc_id

    async def _await_reply(self, rpc_id: str, *, timeout: float) -> dict[str, Any]:
        fut: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self._pending[rpc_id] = fut
        try:
            return await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(rpc_id, None)

    async def _reader_loop(self) -> None:
        assert self._ws is not None
        reason = "closed by peer"
        try:
            async for msg in self._ws:
                self._last_recv_ts = time.monotonic()
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(msg.data)
                    except json.JSONDecodeError:
                        continue
                    if data.get("type") == "pong":
                        self._pong_pending = False
                        continue
                    self._pong_pending = False
                    await self._dispatch(data)
                elif msg.type in (
                    aiohttp.WSMsgType.CLOSE,
                    aiohttp.WSMsgType.CLOSED,
                    aiohttp.WSMsgType.CLOSING,
                ):
                    # Capture WS close-frame code + reason so we can tell
                    # "auth rejected" (1008) from "server crashed" (1011)
                    # from custom application codes (4xxx).
                    code = self._ws.close_code if self._ws else None
                    extra = ""
                    try:
                        if hasattr(msg, "data") and msg.data:
                            extra = f" data={msg.data!r}"
                    except Exception:
                        pass
                    reason = f"close ({msg.type.name}, code={code}{extra})"
                    self._last_close_code = code
                    break
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    reason = f"socket error: {self._ws.exception()}"
                    break
                elif msg.type in (aiohttp.WSMsgType.PING, aiohttp.WSMsgType.PONG):
                    self._pong_pending = False
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # pragma: no cover - defensive
            reason = f"{type(exc).__name__}: {exc}"
        finally:
            self._last_close_reason = reason
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(GatewayUnavailable(reason))
            self._pending.clear()
            # Surface the close reason into the audit log — invaluable
            # for diagnosing the "relay accepts then immediately closes"
            # pattern (look for code=1008 = bad JWT, or code=4xxx app).
            try:
                from flowly.account import audit_log
                audit_log.warn("ws.reader.exit", reason=reason)
            except Exception:
                pass

    async def _dispatch(self, data: dict[str, Any]) -> None:
        mtype = data.get("type")
        if mtype == "rpc":
            rid = data.get("id", "")
            fut = self._pending.get(rid)
            if fut and not fut.done():
                if "result" in data:
                    fut.set_result(data["result"])
                elif "error" in data:
                    fut.set_exception(RuntimeError(str(data["error"])))
            return

        if mtype != "event":
            return

        ev_name = data.get("event")
        payload = data.get("data") or {}

        if ev_name == "agent" and payload.get("stream") == "assistant":
            inner = payload.get("data") or {}
            await self._inbox.put(
                StreamDelta(run_id=payload.get("runId", ""), text=inner.get("text", ""))
            )
            return

        if ev_name == "chat":
            state = payload.get("state")
            run_id = payload.get("runId", "")
            session_key = payload.get("sessionKey", "")
            if state == "user":
                blocks = (payload.get("message") or {}).get("content") or []
                text = "".join(
                    str(part.get("text", ""))
                    for part in blocks
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                if text:
                    await self._inbox.put(
                        AgentAuthoredUser(run_id, session_key, text)
                    )
                return
            if state == "final" and payload.get("goalNotice") is True:
                msg_block = payload.get("message") or {}
                text = "".join(
                    str(part.get("text", ""))
                    for part in (msg_block.get("content") or [])
                    if isinstance(part, dict) and part.get("type") == "text"
                )
                if text:
                    await self._inbox.put(GoalNotice(session_key, text))
                return
            if state == "final":
                msg = payload.get("message") or {}
                content = msg.get("content") or []
                text = ""
                for part in content:
                    if isinstance(part, dict) and part.get("type") == "text":
                        text += part.get("text", "")
                usage = msg.get("usage") or payload.get("usage")
                ctx_tokens = payload.get("contextTokens")
                ctx_window = payload.get("contextWindow")
                ctx_stale = payload.get("contextTokensStale")
                ctx_source = payload.get("contextTokensSource")
                ctx_measured_at = payload.get("contextTokensMeasuredAt")
                await self._inbox.put(
                    ChatFinal(
                        run_id, session_key, text, usage=usage,
                        context_tokens=(
                            ctx_tokens if isinstance(ctx_tokens, int) and ctx_tokens > 0
                            else None
                        ),
                        context_window=(
                            ctx_window if isinstance(ctx_window, int) and ctx_window > 0
                            else None
                        ),
                        context_tokens_stale=(
                            ctx_stale if isinstance(ctx_stale, bool) else None
                        ),
                        context_tokens_source=(
                            ctx_source if isinstance(ctx_source, str) else None
                        ),
                        context_tokens_measured_at=(
                            ctx_measured_at
                            if isinstance(ctx_measured_at, str) and ctx_measured_at
                            else None
                        ),
                    )
                )
            elif state == "aborted":
                await self._inbox.put(ChatAborted(run_id, session_key))
            elif state == "error":
                ctx_tokens = payload.get("contextTokens")
                ctx_window = payload.get("contextWindow")
                ctx_stale = payload.get("contextTokensStale")
                ctx_source = payload.get("contextTokensSource")
                await self._inbox.put(
                    ChatError(
                        run_id,
                        session_key,
                        payload.get("errorMessage", ""),
                        context_tokens=(
                            ctx_tokens if isinstance(ctx_tokens, int) and ctx_tokens > 0
                            else None
                        ),
                        context_window=(
                            ctx_window if isinstance(ctx_window, int) and ctx_window > 0
                            else None
                        ),
                        context_tokens_stale=(
                            ctx_stale if isinstance(ctx_stale, bool) else None
                        ),
                        context_tokens_source=(
                            ctx_source if isinstance(ctx_source, str) else None
                        ),
                    )
                )
            return

        if ev_name == "exec.approval.requested":
            await self._inbox.put(
                ApprovalRequest(
                    request_id=payload.get("requestId") or payload.get("id") or "",
                    command=payload.get("command", ""),
                    reasons=list(
                        payload.get("reasons")
                        or payload.get("riskReasons")
                        or []
                    ),
                    session_key=str(payload.get("sessionKey") or ""),
                    expires_at=payload.get("expiresAt"),
                    cwd=payload.get("cwd"),
                    resolved_path=payload.get("resolvedPath"),
                    supports_always=bool(payload.get("supportsAlways", True)),
                    raw=payload,
                )
            )
            return

        if ev_name == "tool.start":
            await self._inbox.put(
                ToolStart(
                    tool_call_id=str(payload.get("toolCallId", "")),
                    name=str(payload.get("name", "?")),
                    args=dict(payload.get("args") or {}),
                    session_key=str(payload.get("sessionKey", "")),
                )
            )
            return

        if ev_name == "tool.complete":
            await self._inbox.put(
                ToolComplete(
                    tool_call_id=str(payload.get("toolCallId", "")),
                    name=str(payload.get("name", "?")),
                    success=bool(payload.get("success")),
                    duration_ms=int(payload.get("durationMs") or 0),
                    preview=str(payload.get("preview", "")),
                    session_key=str(payload.get("sessionKey", "")),
                )
            )
            return

        if ev_name == "subagent.started":
            await self._inbox.put(
                SubagentStarted(
                    run_id=str(payload.get("runId") or payload.get("run_id") or ""),
                    label=str(payload.get("label", "?")),
                    task=str(payload.get("task", "")),
                    model=str(payload.get("model", "")),
                    raw=payload,
                )
            )
            return

        if ev_name == "subagent.completed":
            await self._inbox.put(
                SubagentCompleted(
                    run_id=str(payload.get("runId") or payload.get("run_id") or ""),
                    label=str(payload.get("label", "?")),
                    status=str(payload.get("status") or payload.get("outcome") or "ok"),
                    error=payload.get("error"),
                    raw=payload,
                )
            )
            return

        if ev_name in ("artifact.created", "artifact.updated", "artifact.deleted"):
            artifact = payload
            if ev_name != "artifact.deleted" and payload.get("id"):
                artifact = artifact_summary(payload)
            await self._inbox.put(
                ArtifactEvent(action=ev_name.removeprefix("artifact."), artifact=artifact)
            )
            return

        if ev_name == "plan.updated":
            await self._inbox.put(PlanUpdated(plan=dict(payload)))
            return

        if ev_name == "goal.updated":
            # Wire shape: {sessionKey, goal: {…}} — flatten the key into the
            # snapshot so the app's session filter has one dict to look at.
            goal = payload.get("goal")
            if isinstance(goal, dict) and goal.get("goalId"):
                snapshot = dict(goal)
                snapshot["sessionKey"] = str(payload.get("sessionKey") or "")
                await self._inbox.put(GoalUpdated(goal=snapshot))
            return

        if ev_name == "plan.approval.requested":
            await self._inbox.put(PlanApprovalRequested(plan=dict(payload)))
            return

        if ev_name == "agent.clarify.requested":
            await self._inbox.put(clarify_requested_from_wire(payload))
            return

        if ev_name == "agent.clarify.closed":
            await self._inbox.put(
                ClarifyClosed(
                    clarify_id=str(payload.get("id") or ""),
                    reason=str(payload.get("reason") or ""),
                    session_key=str(payload.get("sessionKey") or ""),
                )
            )
            return

        if ev_name == "compaction":
            # Field names must match what the gateway actually sends
            # (``tokensBefore`` / ``tokensAfter`` / ``messagesRemoved``).
            # Reading a different spelling silently yields zeroes, which is
            # how this reported "0→0 msgs" for every compaction.
            def _g(*keys: str) -> int:
                for key in keys:
                    v = payload.get(key)
                    if v is not None:
                        try:
                            return int(v)
                        except (TypeError, ValueError):
                            return 0
                return 0
            await self._inbox.put(
                CompactionEvent(
                    phase=str(payload.get("phase") or "completed"),
                    messages_removed=_g("messagesRemoved", "messages_removed"),
                    before_tokens=_g("tokensBefore", "tokens_before"),
                    after_tokens=_g("tokensAfter", "tokens_after"),
                    session_key=str(payload.get("sessionKey") or ""),
                    raw=payload,
                    compaction_id=str(payload.get("compactionId") or ""),
                )
            )
            return

        # unknown event — surface raw so app can log it
        await self._inbox.put({"event": ev_name, "data": payload})
