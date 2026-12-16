"""The Flowly server channel: the relay's frames over the server's agent socket.

server/PROTOCOL.md section B. The Flowly server speaks today's relay agent
protocol (rpc / event / ready / conversation.open / media.fetch …), so this is
the relay ``WebChannel`` with two differences:

- authentication: ``Authorization: Bearer <agentSecret>`` and
  ``X-Flowly-Agent-Host: <agentHostId>`` headers instead of a JWT signed with
  the shared relay secret (B1);
- power (B4): ``power.status``, ``power.sleep``, ``power.wake`` and
  ``heartbeat.trigger`` from the server, and ``power.next_due`` pushed to it.

It keeps the channel name ``web``: conversations, cron delivery and the
gateway wiring stay exactly as they are with the relay.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
import uuid
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable
from urllib.parse import quote, urlsplit

from loguru import logger

from flowly.agent.reaction_notes import FEATURE as REACTION_NOTES_FEATURE
from flowly.bus.queue import MessageBus
from flowly.channels.web import WebChannel
from flowly.config.schema import FLOWLY_SERVER_URL_PREFIXES, FlowlyServerChannelConfig, WebChannelConfig

if TYPE_CHECKING:
    from flowly.workflows.sources.webhook import WebhookSource

#: RPCs only the server itself may call; they arrive without a client sessionId.
POWER_METHODS = frozenset({"power.status", "power.sleep", "power.wake", "heartbeat.trigger"})
#: Client RPCs that only read or poll: an open app alone must not keep a cloud
#: machine awake (docs/cloud/ARCHITECTURE.md, the sleep principle).
PASSIVE_METHODS = frozenset({
    "chat.inflight", "chat.history", "chat.command", "commands.list",
    "objectives.list", "agenda.list",
    # A desktop says every 30 s that its owner is at the computer (flowly.push.presence).
    "presence.report",
    # An app reading what secrets are saved or waiting (names only).
    "secrets.requests", "secrets.list",
    # An app waiting for a subscription sign-in to finish (provider.login.*).
    "provider.login.status",
})

#: What Core asks the server for on connect (server PROTOCOL H1): the relay's
#: voice account identity handshake. A server never offers it to a Core that
#: does not ask, because after it Core drops a client's unwrapped frames.
VOICE_AUTHORITY_FEATURE = "voice-authority-v1"

#: This Core answers the main agent's ``chat.history`` itself (``_main_chat_history``):
#: a home may then keep no chats on the server (server PROTOCOL A11). A server
#: lets its owner turn that off only with a Core that says this.
CHAT_HISTORY_FEATURE = "chat-history-v1"

#: This Core keeps every file the server marks ``keep`` before the turn, or
#: refuses the message (``FILE_NOT_KEPT``, retryable; flowly/media/kept_files.py):
#: a home that keeps no chats on the server sends it uploaded files that way.
CHAT_FILES_FEATURE = "chat-files-v1"

#: This Core keeps what the agent is to hear of a person's reaction, and tells
#: it, when the server asks (``chat.react`` ``tell``, flowly/agent/reaction_notes.py):
#: a home that keeps no chats on the server then holds no note of it either.
CHAT_REACTION_NOTES_FEATURE = REACTION_NOTES_FEATURE

#: This Core keeps a chat's cards itself (flowly/session/cards.py): it tells them
#: (``chat.card``) and takes a template's card from the server (``chat.card.put``),
#: so a chat the server keeps no copy of shows them all.
CHAT_CARDS_FEATURE = "chat-cards-v1"

#: Both say it: this Core that it answers
#: ``workflows.hook``, the server in its ``ready`` that it has the public address
#: whose requests it passes on with that call.
WORKFLOW_HOOKS_FEATURE = "workflow-hooks-v1"
#: A request to a flow's public web address; only the server itself may call it.
WORKFLOW_HOOK_METHOD = "workflows.hook"

#: While backing off, look at the clocks this often for a resume.
RESUME_TICK_SECONDS = 0.5
#: The wall clock ran this much further than the monotonic one within a tick:
#: the machine was suspended (or the clock stepped; reconnecting early is harmless).
RESUME_JUMP_SECONDS = 2.0

#: A named agent's chat calls the server sends with ``params.profile`` (server
#: PROTOCOL B7): Core runs them in that agent, in its one conversation.
PROFILE_CHAT_METHODS = frozenset({
    "chat.send", "chat.inflight", "chat.abort", "chat.steer", "chat.command",
    # The server reads the agent's chat from Core only to move it over (B7 "Taşıma"),
    # and for a home that keeps no chats on the server, with its reactions (A11).
    "chat.history", "chat.react",
    # A template's card the server puts in a chat it keeps no copy of (flowly/session/cards.py).
    "chat.card.put",
})
#: A named agent's secrets (flowly.secrets), called on the agent's own address
#: the same way: the server sends them with ``params.profile``.
PROFILE_SECRET_METHODS = frozenset({
    "secrets.requests", "secrets.status", "secrets.list", "secrets.submit", "secrets.decline", "secrets.delete",
    "secrets.update",
})
#: A named agent's share button (flowly.templates.share): the server asks the
#: agent itself for what it can share and for the recipe, with ``params.profile``.
PROFILE_TEMPLATE_METHODS = frozenset({"agent.template.contents", "agent.template.export"})
_PROFILE_NAME = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
#: The server's delivery session for a named agent's chat: ``srv-p:<profile>:<conversationId>``.
_PROFILE_DELIVERY_SESSION = re.compile(r"^srv-p:([A-Za-z0-9._-]{1,64}):([A-Za-z0-9_-]{1,128})$")
#: A named agent's events the server stores and fans out as its chat (B7).
#: Roster and connection events stay on the ``profiles.rpc`` path.
PROFILE_CHAT_EVENTS = frozenset({
    "chat", "agent", "compaction", "goal.updated", "queue",
    # The agent's reaction on the person's message.
    "chat.reaction",
    "exec.approval.requested", "exec.approval.closed",
    "agent.clarify.requested", "agent.clarify.closed",
    # A secret request's card (flowly.secrets.requests); never a value.
    "secret.requested", "secret.closed",
    # A template the agent drafted of itself (flowly.templates); the server keeps it.
    "template.drafted",
    # A card of the chat as the agent keeps it (flowly/session/cards.py).
    "chat.card",
    "plan.updated", "plan.approval.requested",
})

SLEEPING_ERROR = {
    "code": "AGENT_SLEEPING",
    "message": "The agent is going to sleep. Try again after it wakes.",
    "retryable": True,
}


def _is_passive(method: str) -> bool:
    return method in PASSIVE_METHODS or method.endswith(".status")


def _server_own_call(msg: dict) -> bool:
    """A call the server itself made: no client session, or one of its inbox delivery sessions."""
    session = msg.get("sessionId")
    return session is None or session == "" or (isinstance(session, str) and session.startswith("srv-"))


def _server_screen_rpc_class():
    from flowly.desktop_runtime.relay_rpc import RelayScreenRpc

    class _ServerScreenRpc(RelayScreenRpc):
        """``RelayScreenRpc`` whose ``display.observe`` tickets open this machine's stream directly.

        Over the relay a viewer redeemed its ticket through the relay's stream
        pairing. Here the app connects to ``wss://<FLY_APP_NAME>.fly.dev`` (C), so
        the ticket is also accepted in place of the gateway token on the stream
        route, as ``screen.ticket``'s are, and the reply names that address.
        """

        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self._methods: dict[tuple[str, str], str] = {}

        async def submit(self, session, message):
            rpc_id = message.get("id") if isinstance(message, dict) else None
            if isinstance(rpc_id, str) and isinstance(message.get("method"), str):
                if len(self._methods) >= 512:
                    self._methods.pop(next(iter(self._methods)))
                self._methods[(session, rpc_id)] = message["method"]
            await super().submit(session, message)

        async def emit(self, session, message, client=None):
            if isinstance(message, dict) and message.get("type") == "rpc":
                method = self._methods.pop((session, message.get("id")), None)
                result = message.get("result")
                if method == "display.observe" and isinstance(result, dict):
                    message = {**message, "result": _direct_stream(self.gateway, result)}
            await super().emit(session, message, client)

    return _ServerScreenRpc


def _direct_stream(gateway, result: dict) -> dict:
    """Let an observe ticket open the stream on this machine's public address."""
    import os

    from flowly.gateway.display import _FLY_APP_NAME, STREAM_PATH

    app = os.environ.get("FLY_APP_NAME", "").strip()
    ticket, lifetime = result.get("ticket"), result.get("expiresInMs")
    registry = getattr(gateway, "_server_screen_tickets", None)
    if not _FLY_APP_NAME.match(app) or registry is None or not isinstance(ticket, str) or not isinstance(lifetime, int):
        return result
    registry.remember(ticket, lifetime / 1000)
    return {**result, "streamUrl": f"wss://{app}.fly.dev{STREAM_PATH}"}


def _with_exact_times(history: dict[str, Any]) -> dict[str, Any]:
    """History rows with ``timestampMs``: the stored time in epoch milliseconds.

    Sessions store ``datetime.now().isoformat()``, this machine's local time
    with no zone. Read elsewhere (the server runs in UTC) it would shift by
    the machine's offset; here it is read as what it is.
    """
    from datetime import datetime

    rows = history.get("messages")
    if not isinstance(rows, list):
        return history
    exact = []
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("timestamp"), str):
            try:
                stamp = datetime.fromisoformat(row["timestamp"])
                row = {**row, "timestampMs": int(stamp.astimezone().timestamp() * 1000)}
            except ValueError:
                pass
        exact.append(row)
    return {**history, "messages": exact}


def _plain_provider_key(params: dict) -> bool:
    """A ``provider.set_key`` carrying a key in the clear (clearing one, ``""``, is fine)."""
    value = params.get("value")
    return params.get("sealed") is None and isinstance(value, str) and bool(value.strip())


class FlowlyServerChannel(WebChannel):
    """``WebChannel`` connected to the Flowly server instead of the relay."""

    def __init__(self, config: FlowlyServerChannelConfig, bus: MessageBus):
        self.server_config = config
        url, _, host = self._settings(config)
        super().__init__(WebChannelConfig(enabled=config.enabled, relay_url=url, server_id=host), bus)
        self._power = None
        self._power_tasks: set[asyncio.Task] = set()
        self._power_watch: asyncio.Task | None = None
        # profile → the server's delivery session for its chat; read from disk once.
        self._profile_server_sessions: dict[str, str] | None = None
        self._workflow_hooks: WebhookSource | None = None
        # What the server this socket is connected to said it can do, in its ``ready``.
        self._server_features: frozenset[str] = frozenset()

    # ── one chat per agent (server PROTOCOL A7, B7) ────────────────────────

    def _server_capabilities(self) -> dict[str, Any]:
        # The server routes a named agent's chat here only when it sees this.
        return {"conversations": {"version": 2}}

    @staticmethod
    def _profile_sessions_path() -> Path:
        from flowly.profile import get_flowly_home

        return get_flowly_home() / "flowly_server" / "profile_sessions.json"

    def _profile_sessions(self) -> dict[str, str]:
        """Each named agent's delivery session, kept across restarts.

        Core learns it from the server's first delivery to that agent. An
        agent also speaks by itself (its introduction, a goal's next step,
        a scheduled check-in); after a restart those turns still reach the
        server only because the session was written down.
        """
        if self._profile_server_sessions is None:
            sessions: dict[str, str] = {}
            try:
                raw = json.loads(self._profile_sessions_path().read_text())
            except (OSError, ValueError):
                raw = {}
            if isinstance(raw, dict):
                for profile, session_id in raw.items():
                    match = _PROFILE_DELIVERY_SESSION.match(session_id) if isinstance(session_id, str) else None
                    if match and match.group(1) == profile:
                        sessions[profile] = session_id
            self._profile_server_sessions = sessions
        return self._profile_server_sessions

    def _remember_profile_session(self, profile: str, session_id: str) -> None:
        match = _PROFILE_DELIVERY_SESSION.match(session_id)
        if not match or match.group(1) != profile:
            return
        sessions = self._profile_sessions()
        if sessions.get(profile) == session_id:
            return
        sessions[profile] = session_id
        path = self._profile_sessions_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(sessions, sort_keys=True))
            os.replace(tmp, path)
        except OSError as exc:
            # Live delivery still works; only an agent's own turns after a restart would miss the server.
            logger.warning("[FlowlyServer] profile session not saved: {}", exc)

    async def _dispatch_rpc(self, ws, msg: dict) -> None:
        params = msg.get("params")
        profile = params.get("profile") if isinstance(params, dict) else None
        method = msg.get("method")
        if method == "provider.set_key" and isinstance(params, dict) and _plain_provider_key(params):
            # The server between the app and this agent would read it: an app seals
            # a provider key to the agent's secrets key (feature_rpc._provider_key_value).
            await ws.send(json.dumps({"type": "rpc", "id": msg.get("id", ""), "sessionId": msg.get("sessionId", ""),
                                      "error": {"code": "KEY_NOT_SEALED", "retryable": False,
                                                "message": "Seal the key to this agent before sending it."}}))
            return
        if (method in PROFILE_CHAT_METHODS or method in PROFILE_SECRET_METHODS or method in PROFILE_TEMPLATE_METHODS) \
                and profile not in (None, "", "default"):
            await self._dispatch_profile_chat(ws, msg, profile)
            return
        if method == "chat.history":
            await self._main_chat_history(ws, msg)
            return
        if method == "chat.react":
            await self._main_chat_react(ws, msg)
            return
        if method == "chat.card.put":
            await self._main_chat_card_put(ws, msg)
            return
        if method == "sessions.delete":
            await self._main_sessions_delete(ws, msg)
            return
        await super()._dispatch_rpc(ws, msg)

    async def _main_sessions_delete(self, ws, msg: dict) -> None:
        """One of the main agent's app chats deleted here, asked through the server (server PROTOCOL A11).

        The apps of a home that keeps no chats on the server delete them on
        this machine, as a direct gateway's do: before, this channel did not
        know the method and every delete from a phone failed.
        """
        from flowly.channels.feature_rpc import FeatureRpcError

        rpc_id = msg.get("id", "")
        session_id = msg.get("sessionId", "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        async def reply(body: dict[str, Any]) -> None:
            await ws.send(json.dumps({"type": "rpc", "id": rpc_id, "sessionId": session_id, **body}))

        gateway = self._screen_gateway
        if gateway is None or not hasattr(gateway, "sessions_delete_result"):
            await reply({"error": {"code": "UNAVAILABLE", "message": "This agent cannot delete chats here.", "retryable": True}})
            return
        try:
            result = await gateway.sessions_delete_result(params, remote=True)
        except FeatureRpcError as exc:
            await reply({"error": {"code": exc.code, "message": exc.message, "retryable": exc.code == "SESSION_BUSY"}})
            return
        await reply({"result": result})

    async def _main_chat_react(self, ws, msg: dict) -> None:
        """The person's reaction on one of the main agent's messages, kept here (server PROTOCOL A11)."""
        from flowly.channels.feature_rpc import FeatureRpcError
        from flowly.session.reactions import ReactionError

        rpc_id = msg.get("id", "")
        session_id = msg.get("sessionId", "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        async def reply(body: dict[str, Any]) -> None:
            await ws.send(json.dumps({"type": "rpc", "id": rpc_id, "sessionId": session_id, **body}))

        gateway = self._screen_gateway
        if gateway is None or not hasattr(gateway, "chat_react_result"):
            await reply({"error": {"code": "UNAVAILABLE", "message": "This agent cannot keep reactions here.", "retryable": True}})
            return
        try:
            result = await asyncio.to_thread(gateway.chat_react_result, params)
        except (FeatureRpcError, ReactionError) as exc:
            await reply({"error": {"code": exc.code, "message": exc.message, "retryable": False}})
            return
        wake = result.pop("wake", None)
        if wake:
            # A reaction that asks the agent to answer (reaction_notes): its own
            # turn, taken here as the server's delivery of it was, on the
            # session the server named for this chat's turns.
            run_id = await self._tell_reaction_turn(session_id, params["sessionKey"], wake)
            if run_id:
                result["runId"] = run_id
        await reply({"result": result})

    async def _main_chat_card_put(self, ws, msg: dict) -> None:
        """A template's card the server puts in one of the main agent's chats (flowly/session/cards.py)."""
        from flowly.channels.feature_rpc import FeatureRpcError
        from flowly.session.cards import CardError, announce

        rpc_id = msg.get("id", "")
        session_id = msg.get("sessionId", "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        async def reply(body: dict[str, Any]) -> None:
            await ws.send(json.dumps({"type": "rpc", "id": rpc_id, "sessionId": session_id, **body}))

        gateway = self._screen_gateway
        if not _server_own_call(msg):
            await reply({"error": {"code": "FORBIDDEN", "message": "Only the server puts a chat's cards.", "retryable": False}})
            return
        if gateway is None or not hasattr(gateway, "chat_card_put_result"):
            await reply({"error": {"code": "UNAVAILABLE", "message": "This agent cannot keep cards here.", "retryable": True}})
            return
        try:
            result = await asyncio.to_thread(gateway.chat_card_put_result, params)
        except (FeatureRpcError, CardError) as exc:
            await reply({"error": {"code": exc.code, "message": exc.message, "retryable": False}})
            return
        if result["card"] is not None:
            await announce(params["sessionKey"], result["card"])
        await reply({"result": result})

    async def _tell_reaction_turn(self, session_id: str, session_key: str, note: str) -> str | None:
        """The reaction's turn: a ``chat.send`` with its note and no words, through this channel's own path."""
        answers: list[dict] = []

        class _Answer:
            async def send(self, payload: str) -> None:
                answers.append(json.loads(payload))

        run_key = f"reaction-{uuid.uuid4()}"
        await self._dispatch_rpc(_Answer(), {
            "type": "rpc", "id": run_key, "sessionId": session_id, "method": "chat.send",
            "params": {"sessionKey": session_key, "message": "", "notes": [note], "idempotencyKey": run_key},
        })
        result = next((a.get("result") for a in answers if a.get("id") == run_key), None)
        if isinstance(result, dict) and isinstance(result.get("runId"), str):
            return result["runId"]
        error = next((a.get("error") for a in answers if a.get("id") == run_key and isinstance(a.get("error"), dict)), {})
        logger.warning("[FlowlyServer] reaction turn not taken ({})", (error or {}).get("code", "NO_REPLY"))
        return None

    async def _main_chat_history(self, ws, msg: dict) -> None:
        """The main agent's conversation as this machine keeps it (chat-storage-choice.md).

        The server reads a home's chats from here when it keeps none of them
        itself; it reads its own otherwise and never asks. Answered as the
        gateway answers its own clients, from its session manager (the relay
        answered nothing: its apps read Firestore).
        """
        from flowly.channels.feature_rpc import FeatureRpcError
        from flowly.session.history_page import HistoryPageError

        rpc_id = msg.get("id", "")
        session_id = msg.get("sessionId", "")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        async def reply(body: dict[str, Any]) -> None:
            await ws.send(json.dumps({"type": "rpc", "id": rpc_id, "sessionId": session_id, **body}))

        gateway = self._screen_gateway
        if gateway is None or not hasattr(gateway, "chat_history_result"):
            await reply({"error": {"code": "UNAVAILABLE", "message": "This agent cannot read its conversations here.",
                                   "retryable": True}})
            return
        try:
            result = gateway.chat_history_result(params)
        except FeatureRpcError as exc:
            await reply({"error": {"code": exc.code, "message": exc.message, "retryable": False}})
            return
        except HistoryPageError as exc:
            await reply({"error": {"code": exc.code, "message": str(exc), "retryable": False}})
            return
        except Exception as exc:  # noqa: BLE001 - the app is told, never left waiting
            logger.error("[FlowlyServer] chat.history failed ({})", type(exc).__name__)
            await reply({"error": {"code": "INTERNAL", "message": "This conversation could not be read.", "retryable": True}})
            return
        await reply({"result": _with_exact_times(result)})

    async def _dispatch_profile_chat(self, ws, msg: dict, profile: Any) -> None:
        """A named agent's chat call from the server: run it in that agent.

        Unlike ``profiles.rpc`` it binds no ``profile.event`` copies to the
        calling session (the server fans the chat out itself); a delivery
        names the session the agent's chat events go to (B7).
        """
        from flowly.profile_host_contract import ProfileHostError, validate_profile_rpc

        rpc_id = msg.get("id", "")
        session_id = msg.get("sessionId", "")
        method = msg["method"]

        async def reply(body: dict[str, Any]) -> None:
            await ws.send(json.dumps({"type": "rpc", "id": rpc_id, "sessionId": session_id, **body}))

        host = self._profile_host
        if not isinstance(profile, str) or not _PROFILE_NAME.match(profile):
            await reply({"error": {"code": "INVALID_PARAMS", "message": "Unknown agent.", "retryable": False}})
            return
        if host is None:
            await reply({"error": {"code": "PROFILE_HOST_UNAVAILABLE",
                                   "message": "This agent host does not manage isolated profiles.", "retryable": False}})
            return
        inner = {key: value for key, value in msg["params"].items() if key != "profile"}
        try:
            method, inner = validate_profile_rpc(method, inner)
        except ProfileHostError as exc:
            await reply({"error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable}})
            return
        if method in ("chat.send", "chat.inflight", "chat.react") and isinstance(session_id, str):
            # Before dispatch: the first event may follow the acknowledgement at once.
            # The server also names the session with a read-only chat.inflight when it
            # learns the agent, so the agent's words before its first message (its
            # introduction) reach the server too. Only `srv-p:` sessions are kept.
            self._remember_profile_session(profile, session_id)
        try:
            result = await host.dispatch("profiles.rpc", {"name": profile, "method": method, "params": inner})
        except ProfileHostError as exc:
            await reply({"error": {"code": exc.code, "message": exc.message, "retryable": exc.retryable}})
            return
        except FileNotFoundError:
            await reply({"error": {"code": "PROFILE_NOT_FOUND", "message": "The agent no longer exists.", "retryable": False}})
            return
        except Exception as exc:
            logger.error("[FlowlyServer] {} for agent {} failed ({})", method, profile, type(exc).__name__)
            await reply({"error": {"code": "INTERNAL", "message": "The agent could not take this request.", "retryable": True}})
            return
        session_key = str(inner.get("sessionKey") or "")
        if method == "chat.history" and isinstance(result, dict):
            result = _with_exact_times(result)
        if method in {"chat.send", "chat.inflight", "chat.react"} and session_key and isinstance(result, dict):
            # Events that name only their run still find the conversation (a
            # reaction's own turn, reaction_notes, names its run as a send does).
            receipt = result if method in {"chat.send", "chat.react"} else result.get("inflight")
            run_id = str(receipt.get("runId") or "") if isinstance(receipt, dict) else ""
            if run_id:
                self._profile_run_bindings[(profile, run_id)] = (session_key, time.monotonic())
                self._prune_profile_bindings()
        await reply({"result": result})

    async def send_secret_event(self, session_key: str, event_name: str, data: dict) -> None:
        """A secret request's card, even from a turn no device's session is bound to.

        The relay needs a device's session to route an event; the server finds
        the conversation by its ``sessionKey`` (PROTOCOL A9), so a request the
        agent opened in a turn it started itself (a goal's step) still shows.
        """
        relay_id = self._relay_id_for(session_key)
        frame: dict[str, Any] = {"type": "event", "event": event_name, "data": data}
        if relay_id:
            frame["sessionId"] = relay_id
        await self._send_or_queue(json.dumps(frame))

    async def send_template_event(self, session_key: str, data: dict) -> None:
        """A template the main agent drafted (``template.drafted``, PROTOCOL B6d).

        The server finds the conversation by the draft's ``sessionKey``, as for
        a secret request's card.
        """
        relay_id = self._relay_id_for(session_key)
        frame: dict[str, Any] = {"type": "event", "event": "template.drafted", "data": data}
        if relay_id:
            frame["sessionId"] = relay_id
        await self._send_or_queue(json.dumps(frame))

    async def report_profile_home_message(self, profile: str, message_id: str, text: str, files: int) -> None:
        """A person's message in a named agent's one chat that did not come
        through the server (Desktop, a direct gateway app), told to it on the
        agent's delivery session as the person's own entry. The server
        keeps it once; a message it
        delivered itself is in its log already and stays as it is."""
        from flowly.agent_home import HOME_SESSION

        session_id = self._profile_sessions().get(profile)
        if not session_id or not message_id:
            return
        await self._send_or_queue(json.dumps({
            "type": "event", "sessionId": session_id, "event": "chat", "profile": profile,
            "data": {"state": "user", "sessionKey": HOME_SESSION, "messageId": message_id,
                     "message": {"role": "user", "text": text, "files": files}},
        }))

    async def _forward_profile_event_to_server(
        self, profile: str, event_type: str, payload: dict[str, Any]
    ) -> None:
        """A named agent's own chat, once, under its profile (B7).

        Only its one conversation (the home session), only to the session the
        server delivered its messages on, and in the shape the main agent's
        chat has on this socket: a stream delta is ``chat`` ``streaming``.
        """
        from flowly.agent_home import HOME_SESSION

        if event_type == "agent.exchange":
            # A message between two agents (any two, the main agent too), once,
            # for the server to record and show (agent-exchanges.md). The inbox
            # turn behind it never leaves the host.
            await self._send_or_queue(json.dumps({"type": "event", "event": "agent.exchange", "data": payload}))
            return
        if profile in ("", "default") or event_type not in PROFILE_CHAT_EVENTS:
            return
        if payload.get("sessionKey") != HOME_SESSION:
            return
        run_id = str(payload.get("runId") or "")
        if run_id and (profile, run_id) not in self._profile_run_bindings:
            # A turn the agent started itself (no chat.send bound it): its
            # later events that name only the run still find this chat.
            self._profile_run_bindings[(profile, run_id)] = (HOME_SESSION, time.monotonic())
        session_id = self._profile_sessions().get(profile)
        if not session_id:
            return
        name, data = event_type, payload
        if event_type == "chat" and payload.get("state") == "final" and not payload.get("streamRunId") and payload.get("runId"):
            # The direct gateway's final names the turn (= the person's message
            # id) as `runId`; the main agent's names its stored reply there and
            # the turn as `streamRunId` (wire §2). Sent as is, the server would
            # store the reply over the person's message.
            data = {**payload, "streamRunId": payload["runId"], "runId": f"{payload['runId']}:reply"}
        if event_type == "agent":
            text = payload.get("data", {}).get("text") if isinstance(payload.get("data"), dict) else None
            if payload.get("stream") != "assistant" or not isinstance(text, str):
                return
            name = "chat"
            data = {
                "state": "streaming", "runId": payload.get("runId") or "", "sessionKey": HOME_SESSION, "delta": text,
                **({"seq": payload["seq"]} if isinstance(payload.get("seq"), int) else {}),
                **({"turnOrigin": payload["turnOrigin"]} if isinstance(payload.get("turnOrigin"), str) else {}),
            }
        await self._send_or_queue(json.dumps({
            "type": "event", "sessionId": session_id, "event": name, "profile": profile, "data": data,
        }))

    # ── connection ────────────────────────────────────────────────────────

    @staticmethod
    def _settings(config: FlowlyServerChannelConfig) -> tuple[str, str, str]:
        return config.connection_settings()

    def connection_settings(self) -> tuple[str, str, str]:
        """``(server_url, agent_secret, agent_host_id)``, config first, then env."""
        return self._settings(self.server_config)

    def _ready_to_connect(self) -> bool:
        if not self.server_config.enabled:
            return False
        url, secret, host = self.connection_settings()
        missing = [name for name, value in (("serverUrl", url), ("agentSecret", secret), ("agentHostId", host))
                   if not value]
        if missing:
            logger.error(f"[FlowlyServer] {', '.join(missing)} not set — cannot connect to the Flowly server")
            return False
        if not url.startswith(FLOWLY_SERVER_URL_PREFIXES):
            logger.error("[FlowlyServer] serverUrl must use wss:// (ws:// only to this machine)")
            return False
        self.config.relay_url, self.config.server_id = url, host
        return True

    def _relay_connection(self) -> tuple[str, dict[str, Any], Callable[[], str] | None]:
        url, secret, host = self.connection_settings()
        # No screen-stream token: in v1 the screen does not travel over this
        # socket (PROTOCOL.md C, the client pulls it from the machine).
        features = [VOICE_AUTHORITY_FEATURE, CHAT_HISTORY_FEATURE, CHAT_FILES_FEATURE,
                    CHAT_REACTION_NOTES_FEATURE, CHAT_CARDS_FEATURE]
        if self._workflow_hooks is not None:
            features.append(WORKFLOW_HOOKS_FEATURE)
        return url, {"additional_headers": {
            "Authorization": f"Bearer {secret}",
            "X-Flowly-Agent-Host": host,
            "X-Flowly-Agent-Features": ",".join(features),
        }}, None

    def _on_connected(self, ws) -> None:
        self._server_features = frozenset()  # an older server's ready names none
        if self._power is not None:
            self._power.mark_connected()
        if self._screen_gateway is not None:
            # The relay's screen RPC proxy, on this connection (PROTOCOL.md C).
            # The relay builds it only beside its own stream transport; here the
            # stream comes straight from this machine, so only the RPCs ride the
            # server's socket.
            self._screen_rpc = _server_screen_rpc_class()(
                gateway=self._screen_gateway, current=lambda: self._ws is ws,
                send=lambda frame: ws.send(json.dumps(frame)),
            )

    async def _reconnect_wait(self, delay: float) -> bool:
        """Back off, but reconnect at once after a resume.

        The server drops the socket as it suspends the machine, so the backoff
        is usually running when the machine freezes; the suspend stops the
        monotonic clock that ``asyncio.sleep`` uses, and the rest of it would
        be waited out after the wake, while the server holds the person's
        message. A wall-clock jump between short ticks shows the resume.
        """
        deadline = time.monotonic() + delay
        wall, mono = time.time(), time.monotonic()
        while (left := deadline - time.monotonic()) > 0:
            await asyncio.sleep(min(RESUME_TICK_SECONDS, left))
            now_wall, now_mono = time.time(), time.monotonic()
            if (now_wall - wall) - (now_mono - mono) > RESUME_JUMP_SECONDS:
                logger.info("[FlowlyServer] resumed after a suspend; reconnecting now")
                if self._power is not None:
                    self._power.wake()
                return True
            wall, mono = now_wall, now_mono
        return False

    async def start(self) -> None:
        if self._power is not None and self._power_watch is None:
            self._power_watch = asyncio.create_task(self._power.watch(), name="flowly-server-power-watch")
        try:
            await super().start()
        finally:
            if not self._running:
                self._stop_power_watch()

    async def stop(self) -> None:
        self._stop_power_watch()
        for task in tuple(self._power_tasks):
            task.cancel()
        await asyncio.gather(*self._power_tasks, return_exceptions=True)
        await super().stop()

    def _stop_power_watch(self) -> None:
        if self._power_watch is not None:
            self._power_watch.cancel()
            self._power_watch = None

    # ── a flow's public web address ───────────────────────────────────────

    def set_workflow_hooks(self, hooks: WebhookSource | None) -> None:
        """Answer ``workflows.hook`` with this source. Set before ``start``: the connection says so."""
        self._workflow_hooks = hooks

    @property
    def serves_public_hooks(self) -> bool:
        """Whether a flow's web address can be reached from the internet through the server now."""
        return (self._workflow_hooks is not None and self._ws is not None
                and WORKFLOW_HOOKS_FEATURE in self._server_features)

    def public_hook_url(self, token: str) -> str | None:
        """A flow's public web address on the server; None while the server has none.

        It holds the token: for the owner alone, never for a log.
        """
        if not self.serves_public_hooks:
            return None
        url, _secret, host = self.connection_settings()
        parts = urlsplit(url)
        scheme = "https" if parts.scheme == "wss" else "http"  # ws:// is only ever this machine
        base = parts.path.rstrip("/").rpartition("/")[0]  # …/v1/agent → …/v1
        return f"{scheme}://{parts.netloc.rpartition('@')[2]}{base}/hooks/{quote(host, safe='')}/{token}"

    def _start_workflow_hook(self, ws, msg: dict) -> None:
        """Answered in a task of its own: the first event of a start-up waits for the runs to resume."""
        task = asyncio.create_task(self._handle_workflow_hook(ws, msg), name="flowly-server-workflow-hook")
        self._power_tasks.add(task)
        task.add_done_callback(self._power_tasks.discard)

    async def _handle_workflow_hook(self, ws, msg: dict) -> None:
        """``workflows.hook``: a request to a flow's public address, passed on by the server.

        Never logs the token or the body. Only a request that was taken counts
        as use of this machine: anyone can send wrong tokens, and they must not
        keep a cloud machine awake.
        """
        from flowly.workflows.sources.webhook import (
            INVALID,
            NOT_FOUND,
            RATE_LIMITED,
            UNAVAILABLE,
            HookResult,
        )

        if msg.get("sessionId") not in (None, ""):
            result = HookResult("FORBIDDEN", "Only the Flowly server passes web requests on.")
        else:
            params = msg.get("params")
            params = params if isinstance(params, dict) else {}
            given = [params.get(name) or "" for name in ("token", "body", "contentType", "key")]
            if self._workflow_hooks is None:
                result = HookResult(NOT_FOUND, "There is nothing at this address.")
            elif not all(isinstance(value, str) for value in given):
                result = HookResult(INVALID, "A web request needs a token and a body, both text.")
            else:
                token, body, content_type, key = given
                # A lone surrogate is no UTF-8: it is refused as such, after the token was looked at.
                result = await self._workflow_hooks.receive(
                    token, body.encode("utf-8", "surrogatepass"), content_type, key)
        if result.ok:
            if self._power is not None:
                self._power.touch()
            reply: dict[str, Any] = {"result": {"ok": True}}
        else:
            # The server knows these; a body too large or not text is the sender's mistake.
            code = result.code if result.code in (NOT_FOUND, RATE_LIMITED, UNAVAILABLE, "FORBIDDEN") else INVALID
            reply = {"error": {"code": code, "message": result.message,
                               "retryable": code in (RATE_LIMITED, UNAVAILABLE)}}
        try:
            await ws.send(self._reply(msg, reply))
        except Exception as exc:  # noqa: BLE001 - socket may have dropped
            logger.debug("[FlowlyServer] workflows.hook reply not sent: {}", type(exc).__name__)

    # ── power ─────────────────────────────────────────────────────────────

    def set_power_monitor(self, monitor) -> None:
        """Attach the gateway's ``PowerMonitor`` (flowly/power/monitor.py)."""
        self._power = monitor
        monitor.add_next_due_listener(self._send_next_due)

    async def _send_next_due(self, next_due_at: int | None) -> None:
        ws = self._ws
        if ws is None:
            return
        try:
            await ws.send(json.dumps({"type": "power.next_due", "nextDueAt": next_due_at}))
        except Exception as exc:  # noqa: BLE001 - the next connect announces it again
            logger.debug(f"[FlowlyServer] power.next_due not sent: {exc}")

    async def wait_for_power_tasks(self) -> None:
        """Wait for background power RPCs (tests, shutdown)."""
        while self._power_tasks:
            await asyncio.gather(*tuple(self._power_tasks), return_exceptions=True)

    async def _keep_server_files(self, attachments: list, media_dir: Path, session_id: str
                                 ) -> tuple[list, list[str | None] | None]:
        """A home that keeps no chats on the server keeps their files here (server A11, ``kept_files``).

        Only the server's own delivery asks (a ``srv-`` session): an app's word
        never has this computer fetch anything.
        """
        from flowly.media.kept_files import KEEP_KEY, keep_files

        if not (isinstance(session_id, str) and session_id.startswith("srv-")):
            return [{k: v for k, v in att.items() if k != KEEP_KEY} if isinstance(att, dict) else att
                    for att in attachments], None
        return await keep_files(attachments, media_dir)

    @staticmethod
    def _reply(msg: dict, body: dict) -> str:
        frame: dict[str, Any] = {"type": "rpc", "id": msg.get("id", "")}
        if msg.get("sessionId"):
            frame["sessionId"] = msg["sessionId"]
        frame.update(body)
        return json.dumps(frame)

    async def _handle_power_rpc(self, ws, msg: dict) -> None:
        method = msg.get("method")
        params = msg.get("params") or {}
        if msg.get("sessionId"):
            # A client connection reached a server-only method; never obey it.
            await ws.send(self._reply(msg, {"error": {
                "code": "FORBIDDEN", "message": "Only the Flowly server can manage power."}}))
            return
        if self._power is None:
            await ws.send(self._reply(msg, {"error": {
                "code": "POWER_UNAVAILABLE", "message": "This agent does not manage power."}}))
            return
        idle_minutes = params.get("idleMinutes") if isinstance(params, dict) else None
        if not isinstance(params, dict) or (
            idle_minutes is not None
            and (type(idle_minutes) not in (int, float) or not 0 <= idle_minutes <= 7 * 24 * 60)
        ):
            await ws.send(self._reply(msg, {"error": {
                "code": "INVALID_REQUEST", "message": "idleMinutes must be a number of minutes."}}))
            return
        if method == "power.status":
            result = self._power.status(idle_minutes)
        elif method == "power.sleep":
            result = await self._power.sleep(idle_minutes)
        elif method == "power.wake":
            self._power.wake()
            result = {"ok": True}
        else:  # heartbeat.trigger: a whole agent turn; keep receiving meanwhile
            task = asyncio.create_task(self._trigger_heartbeat(ws, msg), name="flowly-server-heartbeat")
            self._power_tasks.add(task)
            task.add_done_callback(self._power_tasks.discard)
            return
        await ws.send(self._reply(msg, {"result": result}))

    async def _trigger_heartbeat(self, ws, msg: dict) -> None:
        try:
            result = await self._power.trigger_heartbeat()
            body: dict[str, Any] = {"result": result}
        except Exception as exc:  # noqa: BLE001 - the server must get an answer
            logger.warning(f"[FlowlyServer] heartbeat.trigger failed: {exc}")
            body = {"error": {"code": "INTERNAL", "message": "The heartbeat could not run."}}
        try:
            await ws.send(self._reply(msg, body))
        except Exception as exc:  # noqa: BLE001 - socket may have dropped
            logger.debug(f"[FlowlyServer] heartbeat.trigger reply not sent: {exc}")

    # ── screen ────────────────────────────────────────────────────────────

    async def _handle_screen_ticket(self, ws, msg: dict) -> None:
        """PROTOCOL.md C: a ticket the client presents to this machine's screen stream."""
        from flowly.desktop_runtime.authority import ScreenError
        from flowly.gateway.display import issue_server_ticket

        params = msg.get("params")
        profile = params.get("profile", "default") if isinstance(params, dict) else "default"
        try:
            if self._screen_gateway is None:
                raise ScreenError("SCREEN_TICKET_UNAVAILABLE")
            body: dict[str, Any] = {"result": await asyncio.to_thread(
                issue_server_ticket, self._screen_gateway, profile)}
        except ScreenError as exc:
            message = ("This agent cannot share its screen directly."
                       if exc.code == "SCREEN_TICKET_UNAVAILABLE" else "The screen ticket could not be issued.")
            body = {"error": {"code": exc.code, "message": message, "retryable": False}}
        except OSError:
            body = {"error": {"code": "CONTROL_UNAVAILABLE", "message": "The screen state is unavailable.",
                              "retryable": True}}
        await ws.send(self._reply(msg, body))

    async def _handle_screen_status(self, ws, msg: dict) -> None:
        """PROTOCOL.md C: the screen's phase, so a client knows when a ticket is worth asking for."""
        from flowly.desktop_runtime.authority import ScreenError
        from flowly.gateway.display import server_screen_status

        params = msg.get("params")
        profile = params.get("profile", "default") if isinstance(params, dict) else "default"
        try:
            if self._screen_gateway is None:
                raise ScreenError("SCREEN_TICKET_UNAVAILABLE")
            body: dict[str, Any] = {"result": await asyncio.to_thread(
                server_screen_status, self._screen_gateway, profile)}
        except ScreenError as exc:
            body = {"error": {"code": exc.code, "message": "The screen state is unavailable.", "retryable": False}}
        except OSError:
            body = {"error": {"code": "CONTROL_UNAVAILABLE", "message": "The screen state is unavailable.",
                              "retryable": True}}
        await ws.send(self._reply(msg, body))

    # ── frames ────────────────────────────────────────────────────────────

    def _decode_relay_message(self, ws, msg: object) -> dict | None:
        """The relay's rule, except for the server's own calls (PROTOCOL H1).

        After the voice identity handshake a client's frames arrive only in
        signed ``relay.browser`` envelopes and an unwrapped one is dropped,
        as with the relay. Unlike the relay, the server also calls this agent
        itself, unwrapped: power and provider calls carry no ``sessionId``,
        inbox ``chat.send`` deliveries a ``srv-`` one (client connections are
        ``c-``). They run as the host, as before; one that names an account
        certificate is refused later, having no attested sender.
        """
        if (self._relay_authority_enabled and type(msg) is dict and msg.get("type") == "rpc"
                and self._ws is ws and _server_own_call(msg)):
            return msg
        return super()._decode_relay_message(ws, msg)

    async def _handle_relay_message(self, ws, msg: dict) -> None:
        # Decoded once here (a verified envelope comes back as itself), so the
        # power and screen rules below also see a client's wrapped request.
        msg = self._decode_relay_message(ws, msg)
        if msg is None:
            return
        if isinstance(msg, dict) and msg.get("type") == "rpc":
            method = msg.get("method")
            method = method if isinstance(method, str) else ""
            if method in POWER_METHODS:
                await self._handle_power_rpc(ws, msg)
                return
            if self._power is not None and self._power.sleeping:
                await ws.send(self._reply(msg, {"error": dict(SLEEPING_ERROR)}))
                return
            if method == WORKFLOW_HOOK_METHOD:
                self._start_workflow_hook(ws, msg)
                return
            if self._power is not None and not _is_passive(method):
                self._power.touch()
            if method == "screen.ticket":
                await self._handle_screen_ticket(ws, msg)
                return
            if method == "screen.status":
                await self._handle_screen_status(ws, msg)
                return
        await super()._handle_relay_message(ws, msg)
        if isinstance(msg, dict) and msg.get("type") == "ready" and ws is self._ws:
            features = msg.get("features")
            self._server_features = (frozenset(name for name in features if isinstance(name, str))
                                     if isinstance(features, list) else frozenset())
            if self._screen_rpc is not None:
                self._screen_rpc.enabled = True
            if self._power is not None:
                await self._power.check_next_due(force=True)
