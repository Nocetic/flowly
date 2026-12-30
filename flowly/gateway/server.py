"""HTTP + WebSocket API server for gateway integrations."""

import asyncio
import socket
import base64
import hashlib
import inspect
import ipaddress
import json
import os
import re
import secrets
import time
import uuid
import weakref
from collections import OrderedDict
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable
from urllib.parse import quote
from weakref import WeakKeyDictionary

import aiohttp
from aiohttp import web
from aiohttp.web_log import AccessLogger
from loguru import logger

from flowly import group_talk
from flowly.gateway_logs.notable import notable

from flowly.agent.subagent_registry import SubagentRegistry
from flowly.agent.subagent_observation import client_event, event_version
from flowly.artifacts.summary import artifact_summary
from flowly.browser_annotations import append_browser_annotation_context
from flowly.channels import feature_rpc
from flowly.coaching import rpc as coaching_rpc
from flowly.gateway.listener import SniffingSite
from flowly.gateway.auth import (
    AUTH_FAILURE_WINDOW_SECONDS,
    AuthFailureLimiter,
    MediaTicketStore,
    WsTicketStore,
    auth_peer_key,
    extract_request_token,
    host_origin_allowed,
    is_loopback_host,
    loopback_ws_allowed,
    token_matches,
)
from flowly.gateway.identity import health_identity
from flowly.live_voice.events import (
    EventAccess,
    EventRecipients,
    ScopedEvent,
    current_event_access,
    event_access_scope,
)
from flowly.media.assets import ASSETS_META_KEY
from flowly.media.inbound import InboundFileError
from flowly.profile import get_flowly_home
from flowly.profile_collaboration import (
    PROFILE_RUN_BINDING as _PROFILE_RUN_BINDING,
)
from flowly.profile_collaboration import (
    ProfileRunBinding as _ProfileRunBinding,
)
from flowly.profile_host_contract import (
    PROFILE_WORKFLOW_SLOW_METHODS,
    ProfileHostError,
    is_internal_profile_session,
    profile_rpc_session_key,
    profile_rpc_unwatched_key,
    validate_profile_rpc,
)
from flowly.profile_rooms import PROFILE_ROOM_METHODS
from flowly.workflows.service import WORKFLOW_EVENT, WORKFLOW_METHODS
from flowly.workflows.step_binding import facts_from_wire, facts_to_wire
from flowly.render_capabilities import normalize_render_capabilities
from flowly.session.manager import SessionManager

if TYPE_CHECKING:  # annotations only — keeps the runtime import graph unchanged
    from flowly.clarify.types import ClarifyRequest
    from flowly.exec.types import PendingApproval
    from flowly.workflows.sources.webhook import WebhookSource

# Maximum allowed request body size (1MB)
_MAX_BODY_SIZE = 1024 * 1024


# A flow's web address (flowly/workflows/sources/webhook.py). The rest of the
# path is the token, slashes and all, so every address that is not right is the
# same 404 here and none reaches the token auth, where it would count as a
# failed sign-in.
_WORKFLOW_HOOK_ROUTE = "workflow-hook"
# How long a request to a flow's web address may take to send its body.
_WORKFLOW_HOOK_BODY_SECONDS = 30.0


def _is_workflow_hook(request: web.Request) -> bool:
    return request.match_info.route.name == _WORKFLOW_HOOK_ROUTE


class _AccessLogger(AccessLogger):
    """aiohttp's access log without the requests whose path is a secret (shown by ``--verbose``)."""

    def log(self, request: web.BaseRequest, response: web.StreamResponse, time: float) -> None:
        # Decoded and in any case: a misspelt address may still hold a live token.
        if "/hooks/" not in request.path.lower():
            super().log(request, response, time)


class _HookGuesses:
    """Addresses that try one wrong web address after another are refused for a while.

    Counted apart from failed sign-ins, so neither can lock the other out. The
    same wrong address again is not another guess: a service that keeps calling
    a flow the owner turned off must not stop its calls to the flows that are on.
    """

    _MAX_REMEMBERED = 4096

    def __init__(self, limiter: AuthFailureLimiter | None = None) -> None:
        self._limiter = limiter or AuthFailureLimiter()
        self._tried: OrderedDict[tuple[str, bytes], float] = OrderedDict()

    def retry_after(self, peer: str | None) -> float:
        return self._limiter.retry_after(peer)

    def missed(self, peer: str | None, token: str) -> None:
        if peer is None:
            return
        name = (peer, hashlib.sha256(token.encode("utf-8", "surrogatepass")).digest())
        now = time.monotonic()
        before = self._tried.pop(name, None)
        self._tried[name] = now
        while len(self._tried) > self._MAX_REMEMBERED:
            self._tried.popitem(last=False)
        if before is not None and now - before < AUTH_FAILURE_WINDOW_SECONDS:
            return
        if self._limiter.record_failure(peer):
            logger.warning("[Gateway] {} keeps trying web addresses that do not exist: refused for up to a minute", peer)


@web.middleware
async def _cors_middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
    """Permissive CORS for the gateway HTTP API.

    The gateway only ever binds to ``127.0.0.1``, so allowing any origin is
    safe: only processes already on the user's machine can reach it. The
    middleware exists so the renderer running under Vite (``localhost:5173``)
    can hit ``/api/cron/health`` and friends during ``npm run dev`` without
    the browser blocking it as cross-origin. Production Electron builds
    serve the renderer from ``file://`` and never trip CORS in the first
    place — this is a development-only convenience.

    OPTIONS preflights short-circuit before the route handler runs so we
    don't 404 on routes that are GET/POST-only.
    """
    # External MCP has its own strict Origin/auth checks, including OPTIONS.
    # A flow's web address is for servers: no web page reads its answers.
    if request.path == "/mcp" or _is_workflow_hook(request):
        return await handler(request)
    if request.method == "OPTIONS":
        return web.Response(
            status=204,
            headers={
                "Access-Control-Allow-Origin": "*",
                "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
                # ``Range`` is here for the media streaming route — a player
                # that preflights a byte-range request is refused without it.
                "Access-Control-Allow-Headers": (
                    "Content-Type, Authorization, X-Flowly-Token, X-Flowly-Voice-Access, Range"
                ),
                "Access-Control-Expose-Headers": (
                    "Content-Range, Accept-Ranges, Content-Length, Content-Type"
                ),
                "Access-Control-Max-Age": "600",
            },
        )
    response = await handler(request)
    response.headers.setdefault("Access-Control-Allow-Origin", "*")
    response.headers.setdefault("Vary", "Origin")
    return response


@web.middleware
async def _request_owner_middleware(request: web.Request, handler: Callable) -> web.StreamResponse:
    """HTTP credentials establish host access; an optional scoped certificate identifies the account."""
    from flowly.live_voice.authority import request_owner_scope

    if _is_workflow_hook(request):
        # Its caller is nobody here, whatever certificate it sends.
        return await handler(request)
    certificates = request.headers.getall('X-Flowly-Voice-Access', [])
    if len(certificates) > 1:
        return web.json_response({'code': 'VOICE_AUTH_REQUIRED', 'error': 'Voice access could not be verified.'},
                                 status=401, headers={'Cache-Control': 'no-store'})
    try:
        owner, _ = await feature_rpc.resolve_voice_owner({'voiceAccess': certificates[0]} if certificates else {})
    except feature_rpc.FeatureRpcError as error:
        return web.json_response({'code': error.code, 'error': error.message},
                                 status=503 if error.code == 'VOICE_AUTH_UNAVAILABLE' else 401,
                                 headers={'Cache-Control': 'no-store'})
    with request_owner_scope(owner):
        # WebSocket frames authenticate separately. The HTTP upgrade never
        # grants an account to later frames that omit their certificate.
        response = await handler(request)
        if (request.path in {'/api/board', '/api/board/action'}
                or request.path == '/api/artifacts' or request.path.startswith('/api/artifacts/')):
            response.headers['Cache-Control'] = 'no-store'
        return response


# Type alias for the chat callback used by the /ws endpoint.
# Signature: (session_key, message, run_id, stream_callback, media, voice_mode,
#             iteration_callback, render_capabilities)
#         -> (response_text, metadata)
# ``metadata`` carries ``usage`` (prompt_tokens / completion_tokens /
# cache_read_tokens / cache_write_tokens) + the effective ``model`` so
# the final chat event can deliver token counts to the TUI status bar.
# Returning a tuple instead of bare text was required to fix the
# "context bar never fills" bug: gateway used to drop usage on the floor
# between agent.process_direct (which knows usage) and the WS final
# event (which the TUI listens on for token deltas).
ChatCallback = Callable[
    [
        str,
        str,
        str,
        Callable[[str], Awaitable[None]] | None,
        list[str],
        bool,
        Callable[[dict], Awaitable[None]] | None,
        tuple[str, ...],
        dict[str, Any] | None,
    ],
    Awaitable[tuple[str, dict]],
]
AbortCallback = Callable[[str], bool]
ChatDeliveredCallback = Callable[[str, str, dict[str, Any]], Any]
SessionDeleteCallback = Callable[[str], Awaitable[bool]]
ManagedRuntimeStopCallback = Callable[[], None]


# Per-file attachment cap for the direct gateway's base64-over-WS upload path.
# 25 MB raw → ~33.5 MB base64; we cap the encoded char length too so an
# oversized frame is rejected before we spend memory decoding it.
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MAX_ATTACHMENT_B64_CHARS = 34 * 1024 * 1024

# Inline bubble-preview thumbnail for reply media on the direct gateway path.
# Small on purpose: it renders instantly with no fetch, while the full-res
# original is served on demand via ``GET /api/media?id=…`` (tap to zoom). At
# ~512 px / ~48 KB it stays crisp in the chat bubble yet is ~15-20× lighter than
# the 1280 px / 800 KB transport image — so an image-heavy history reload no
# longer ships megabytes of inline base64.
_THUMB_MAX_DIMENSION = 512
_THUMB_TARGET_BYTES = 48 * 1024
_THUMB_INITIAL_QUALITY = 70

# Ceiling for the byte-range streaming endpoint. Far above /api/media's 25 MB
# base64 cap because streaming never buffers the file: aiohttp sends it from
# disk in chunks, so the cost of a big clip is bandwidth, not memory. The cap
# exists to bound what a single request can pull, not to protect the process.
_MAX_STREAM_BYTES = 2 * 1024 * 1024 * 1024

# What the streaming endpoint serves: only files in the media dir (the agent
# put them there for a chat), each as ``flowly.media.serving.served_mime`` says.


def _content_disposition(name: str, *, download: bool = False) -> str:
    """Shown where it can be, saved under its own name where it cannot (RFC 6266)."""
    from urllib.parse import quote

    ascii_name = re.sub(r"[^A-Za-z0-9._-]", "_", name) or "file"
    kind = "attachment" if download else "inline"
    return f"{kind}; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(name, safe='')}"


def _streamable_mime(target: Path) -> str | None:
    """The type a media file streams as (the bridge's rules): media and
    documents as themselves, any other file as a download."""
    from flowly.media.serving import served_mime

    return served_mime(target.name)

# Browser providers share the same local WebSocket transport as desktop/chat
# clients. Provider IDs are intentionally stricter than arbitrary display
# names: they are persisted by clients and may later be used for per-session
# routing, so keeping them log- and URL-safe avoids a class of subtle bugs.
_BROWSER_PROVIDER_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_.:"
)
_BROWSER_PROVIDER_TYPES = frozenset({"embedded"})


@dataclass(frozen=True, slots=True)
class _BrowserRunBinding:
    """Browser access granted to one direct-gateway chat run.

    A binding with ``provider_id=None`` is an explicit deny. This distinction
    matters: ``ContextVar``'s default ``None`` means a legacy/non-gateway run
    may still use the globally selected browser provider, while every direct
    ``chat.send`` must opt in with a provider owned by the same WebSocket.
    """

    client_id: str
    provider_id: str | None = None
    registration_id: str | None = None


_BROWSER_RUN_BINDING: ContextVar[_BrowserRunBinding | None] = ContextVar(
    "flowly_browser_run_binding", default=None
)


def browser_tab_owner(session_key: str) -> str:
    """The opaque id a browser keeps one conversation's tabs under.

    Flowly's browser is one browser that many chats drive. A chat that names no
    tab works in its own, and the tab list tells it which tabs are its own,
    another chat's, or the person's; the browser can only keep that ledger if
    every request says whose it is. It gets this digest, never the key: a key
    can carry a channel's chat id. The agent's home is part of it, so one key in
    two agents is two owners. Stable across gateway restarts, so a chat keeps
    its tabs while the browser stays open.
    """
    import flowly.profile

    material = f"flowly.browser-tab-owner.v1\0{flowly.profile.get_flowly_home()}\0{session_key}"
    return "chat_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:32]


def _current_browser_tab_owner() -> str | None:
    """The owner of the browser action running now: its tool call's conversation, if it has one.

    The runtime binds that conversation to each tool call (tool_context), never
    the model, so a request cannot claim another chat's tabs. (Subagents have
    no browser_tab.)
    """
    from flowly.agent.tool_context import current_tool_origin

    origin = current_tool_origin()
    if origin is None or not origin.session_key:
        return None
    return browser_tab_owner(origin.session_key)


class CronRunRefused(Exception):  # noqa: N818 - a refusal, said to the caller as it is
    """``on_cron_run`` refuses this job; the message is the sentence the caller reads (HTTP 403)."""


class _ProfileHostSocket:
    """Private in-process WS-shaped sink used for default-profile brokering."""

    def __init__(self, owner: "GatewayServer"):
        self._owner = owner
        self.closed = False

    async def send_json(self, payload: dict[str, Any]) -> None:
        if not self.closed:
            await self._owner._handle_profile_host_internal_frame(payload)

    async def close(self) -> None:
        self.closed = True


@dataclass(slots=True)
class _ProfileClientSubscription:
    """Server-owned profile event scope for one authenticated WebSocket."""

    directory: bool = False
    rooms: bool = False
    room_event_mode: str = "full-v1"
    # Set by any answered ``profiles.workflows.*`` call: this socket shows workflows
    # and gets ``profile.workflow``.
    workflows: bool = False
    profiles: set[str] = field(default_factory=set)
    conversations: set[tuple[str, str]] = field(default_factory=set)

_PROFILE_ID_CHARS = frozenset(
    "abcdefghijklmnopqrstuvwxyz0123456789-_"
)
# The profile host's private call that sends a workflow's message through this
# agent's channel; no client reaches it (see ``_handle_ws_rpc``).
_WORKFLOW_DELIVER = "runtime.workflow.deliver"
# The profile host's private call that reads or writes a file for a workflow's
# file step, under this agent's own file rules; no client reaches it either.
_WORKFLOW_FILE = "runtime.workflow.file"
# The profile host's private calls that make a flow's pictures and videos on
# this agent (flowly/workflows/media_jobs.py), and stop them.
_WORKFLOW_GENERATE = "runtime.workflow.generate"
_WORKFLOW_GENERATE_STOP = "runtime.workflow.generate.stop"
_WORKFLOW_PRIVATE = frozenset({_WORKFLOW_DELIVER, _WORKFLOW_FILE, _WORKFLOW_GENERATE, _WORKFLOW_GENERATE_STOP})
# How long a channel's message waits for the profile host's connection. An
# agent that just woke gets its channel's backlog before the host has signed in.
_WORKFLOW_MESSAGE_WAIT_SECONDS = 20.0
_WORKFLOW_MESSAGE_POLL_SECONDS = 0.5
_PROFILE_HOST_LONG_RUNNING_METHODS = frozenset({
    "profiles.connect",
    "profiles.configure",
    "profiles.delete.commit",
    "profiles.rpc",
    "profiles.cron.notify",
    "profiles.agenda.notify",
    "profiles.stop",
    # A workflow call that may wait on an agent (a run starting, an answer
    # passed on, a retry) must not hold up the socket's other frames.
    *PROFILE_WORKFLOW_SLOW_METHODS,
    # A flow's video takes minutes; a stop waits a few seconds for it to end.
    _WORKFLOW_GENERATE,
    _WORKFLOW_GENERATE_STOP,
})
_PROFILE_CLIENT_SUBSCRIPTION_LIMIT = 128
_PROFILE_PROFILES_PER_CLIENT_LIMIT = 64
_PROFILE_CONVERSATIONS_PER_CLIENT_LIMIT = 256
_PROFILE_RUN_SUBSCRIPTION_LIMIT = 2048
# subagents.watch bounds: subagent conversations one socket watches at once
# (the oldest lease gives way), and conversations watched in all.
_SUBAGENT_WATCHES_PER_SOCKET = 32
_SUBAGENT_WATCHED_CONVERSATIONS = 1024


def _loopback_peer(request: Any) -> bool:
    """Whether the request comes from this machine (not merely over TLS)."""
    transport = getattr(request, "transport", None)
    peer = transport.get_extra_info("peername") if transport else None
    try:
        address = ipaddress.ip_address(peer[0])
    except (TypeError, ValueError, IndexError):
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return address.is_loopback


def _valid_profile_id(value: str) -> bool:
    return (
        1 <= len(value) <= 64
        and value[0].isalnum()
        and all(char in _PROFILE_ID_CHARS for char in value)
    )


def _profile_name_param(params: dict[str, Any]) -> str:
    value = params.get("name")
    if not isinstance(value, str):
        raise ProfileHostError("INVALID_PARAMS", "Bot name must be a string.")
    return value.strip()


def _save_attachments(attachments: list[dict], media_dir: Path) -> list[str]:
    """Each attachment as a local path or an uploaded URL (``flowly.media.inbound``).

    Inline files are capped before decoding so a hostile or huge frame cannot
    blow up memory: 25 MB per file (about 34 MB of base64), the clients' own
    gateway budget. Raises ``InboundFileError`` for a file that cannot be taken.
    """
    from flowly.media.inbound import save_attachments

    return save_attachments(attachments, media_dir, max_chars=_MAX_ATTACHMENT_B64_CHARS,
                            max_bytes=_MAX_ATTACHMENT_BYTES)


# mtime-keyed cache of computed inline thumbnails. ``chat.history`` rebuilds a
# session's attachments on every reload, so without this the same images are
# re-decoded + re-compressed each time. Keyed by (path, mtime_ns, size) so a file
# edited in place (same path) misses and recomputes. Bounded LRU — a long-lived
# gateway shouldn't grow this without limit. Process-local; lost on restart.
_THUMB_CACHE: "OrderedDict[tuple, tuple[str, str]]" = OrderedDict()
_THUMB_CACHE_MAX = 256


def _thumbnail_b64(p: Path) -> tuple[str, str] | None:
    """Return ``(base64_jpeg, mime)`` for *p*'s inline thumbnail, or ``None`` if it
    can't be produced (no Pillow / unreadable). Cached by path+mtime+size."""
    try:
        st = p.stat()
    except OSError:
        return None
    key = (str(p), st.st_mtime_ns, st.st_size)
    hit = _THUMB_CACHE.get(key)
    if hit is not None:
        _THUMB_CACHE.move_to_end(key)
        return hit
    try:
        from flowly.channels.web import _compress_image_for_transport

        compressed = _compress_image_for_transport(
            p,
            max_dimension=_THUMB_MAX_DIMENSION,
            target_bytes=_THUMB_TARGET_BYTES,
            initial_quality=_THUMB_INITIAL_QUALITY,
        )
    except Exception:
        return None
    if compressed is None:
        return None
    jpeg_bytes, jpeg_mime = compressed
    result = (base64.b64encode(jpeg_bytes).decode("ascii"), jpeg_mime)
    _THUMB_CACHE[key] = result
    _THUMB_CACHE.move_to_end(key)
    while len(_THUMB_CACHE) > _THUMB_CACHE_MAX:
        _THUMB_CACHE.popitem(last=False)
    return result


def _inline_preview_b64(asset: Any, path: Path) -> str | None:
    """The base64 JPEG a client shows in the bubble before fetching anything.

    For an image that is the image itself, downscaled. For a video it is the
    poster frame ffmpeg pulled at generation time — a video file cannot be fed
    to the image compressor, so without a poster there simply is no preview and
    the client draws its own placeholder.

    Audio has none at all, and asking for one is not merely useless: it hands
    an mp3 to an image compressor, once per file, to be told what we already
    knew. A sound file is listened to, and every client draws it as a row.
    """
    if asset.kind == "audio":
        return None
    if asset.kind == "video":
        poster = Path(asset.poster_path) if asset.poster_path else None
        if poster is None or not poster.is_file():
            return None
        thumb = _thumbnail_b64(poster)
        return thumb[0] if thumb else None
    if asset.kind == "file":
        # A document's first page (a PDF; an Office file through Quick Look on a Mac).
        from flowly.media.previews import document_preview_b64

        return document_preview_b64(path)
    thumb = _thumbnail_b64(path)
    return thumb[0] if thumb else None


def _assets_index(raw: Any) -> dict:
    """Persisted/metadata asset dicts -> ``{path: MediaAsset}``.

    Returns an empty map for anything unusable, so a turn recorded before
    assets existed simply falls back to describing the files themselves.
    """
    from flowly.media.assets import assets_from_meta, index_by_path

    return index_by_path(assets_from_meta(raw))


def _resolve_media_id(name: str) -> tuple[Path | None, str, int]:
    """Resolve a media id to a file inside the media dir.

    Thin wrapper over :func:`flowly.media.serving.resolve_media_id` — the relay
    bridge answers the same question over the agent socket, and the containment
    rules must be one implementation, not two that drift.
    """
    from flowly.media.serving import resolve_media_id

    return resolve_media_id(name, get_flowly_home() / "media")


def _reply_media_attachments(media_paths: list, assets: dict | None = None) -> list[dict]:
    """Attachments for media the agent produced THIS turn (image_generate /
    video_generate / screenshot), for delivery over the direct gateway WS —
    where there is no relay/S3 to host a ``cdnUrl``.

    Each local file carries a SMALL inline base64 ``thumbnail`` (~512 px / ~48 KB
    JPEG) so a remote client (iOS / desktop) renders the bubble preview
    immediately with no fetch and no auth. ``mediaId`` is always set so the
    client can pull the original on demand — ``GET /api/media?id=…`` for images
    (tap to zoom), ``GET /api/media/stream`` for video playback. Keeping the
    inline payload small is what stops a media-heavy history reload from
    shipping megabytes of base64. Remote URLs pass through as ``cdnUrl``.

    ``assets`` maps path -> :class:`MediaAsset` for media generated this turn,
    supplying duration/dimensions/poster that cannot be recovered from the path
    alone. Media without an entry (screenshots, inbound user files, history
    written before assets existed) is described from the file itself, so this
    stays correct with no caller changes.

    Best-effort per file — unreadable entries are skipped rather than handed to
    a client as a broken bubble.
    """
    from flowly.media.assets import attachment_v2, describe, guess_mime, kind_for_mime
    from flowly.media.serving import share_in_media_dir

    by_path = assets or {}
    out: list[dict] = []
    for mp in media_paths:
        try:
            if not isinstance(mp, str) or not mp:
                continue
            if mp.startswith(("http://", "https://")):
                url_mime = guess_mime(mp)
                file_name = mp.rsplit("/", 1)[-1] or mp
                asset = by_path.get(mp)
                if asset is not None:
                    out.append(attachment_v2(asset, cdn_url=mp))
                else:
                    # Unknown remote file: keep the historical V1 shape rather
                    # than inventing metadata we never measured.
                    out.append(
                        {
                            "fileName": file_name,
                            "mimeType": "" if url_mime == "application/octet-stream" else url_mime,
                            "cdnUrl": mp,
                        }
                    )
                continue
            p = Path(mp)
            if not p.is_file():
                continue
            asset = by_path.get(mp)
            if asset is None:
                # Probing here would shell out to ffprobe on every history
                # reload; the generating tool already measured what it knows.
                mime = guess_mime(p)
                asset = describe(p, probe_media=kind_for_mime(mime) == "image")
            out.append(
                attachment_v2(
                    asset,
                    thumbnail=_inline_preview_b64(asset, p),
                    # A file outside the media dir (a screenshot, a file the
                    # agent found) is copied in, or its id would fetch nothing.
                    media_id=share_in_media_dir(p) or p.name,
                )
            )
        except Exception:
            continue
    return out



def _stream_seq_field() -> dict:
    """The delta's ``seq`` in its run (agent/inflight.py), for a stream event."""
    from flowly.agent.inflight import stream_seq_field

    return stream_seq_field()

class GatewayServer:
    """
    HTTP + WebSocket API server for gateway integrations.

    Provides endpoints for:
    - Health check (GET /health)
    - Voice message handling (POST /api/voice/message)
    - Cron triggers (POST /api/cron/run, /api/cron/reload)
    - Desktop WebSocket chat (GET /ws)
    """

    def __init__(
        self,
        host: str = "127.0.0.1",
        port: int = 18790,
        on_voice_message: Callable[[str, str, str], Awaitable[str]] | None = None,
        on_cron_run: Callable[[str, bool], Awaitable[bool]] | None = None,
        on_cron_reload: Callable[[], Awaitable[int]] | None = None,
        on_cron_health: Callable[[], dict] | None = None,
        on_chat_message: ChatCallback | None = None,
        on_chat_abort: AbortCallback | None = None,
        on_chat_delivered: ChatDeliveredCallback | None = None,
        sessions: SessionManager | None = None,
        subagent_registry: SubagentRegistry | None = None,
        artifact_store: Any | None = None,
        board_store: Any | None = None,
        board_orchestrator: Any | None = None,
        on_compact: Callable[[str, str | None], Awaitable[dict]] | None = None,
        on_clear: Callable[[str], Awaitable[dict]] | None = None,
        # ``on_retry`` strips the trailing assistant/tool chain from a
        # session and returns the last user message text so the client
        # can re-submit it. ``on_undo`` removes the last user+assistant
        # turn entirely and returns the popped user text (for optional
        # composer pre-fill). Both return ``{"ok": bool, "text": str,
        # "removed": int}``.
        on_retry: Callable[[str], Awaitable[dict]] | None = None,
        on_undo: Callable[[str], Awaitable[dict]] | None = None,
        # ``on_provider_reload`` rebuilds the LLM provider from current
        # config and swaps it on the running agent. Used by the TUI
        # integrations modal after a provider change so the user doesn't
        # have to manually restart the gateway. Returns a dict with
        # ``{"key": "...", "source": "...", "api_base": "..."}`` on
        # success — surfaced back in the modal's status line.
        on_provider_reload: Callable[[], Awaitable[dict]] | None = None,
        on_send: Callable[[str, str], Awaitable[bool]] | None = None,
        control_token: str | None = None,
        # Static auth token for remote/self-hosted desktop clients. Empty/None
        # keeps the legacy "trust localhost" behaviour (no auth) for the
        # locally-spawned gateway. When set, every REST call needs the token
        # (X-Flowly-Token or Authorization: Bearer) and the /ws upgrade needs a
        # single-use ticket minted at POST /api/auth/ws-ticket. See
        # flowly/gateway/auth.py (token + ws-ticket model).
        auth_token: str | None = None,
        # Desktop-managed profile runtimes are loopback-only but still use a
        # per-process secret. This keeps the ordinary local gateway's legacy
        # trust-localhost behavior unchanged.
        require_loopback_auth: bool = False,
        # Only the primary gateway owns the machine-wide MCP control pointer.
        advertise_control: bool = True,
        # Child profile gateways disable this so runtimes never recursively
        # start or control sibling runtimes.
        enable_profile_host: bool = False,
        autostart_profiles: bool = False,
        # Lets the owning agent cancel background title/compaction writers
        # before the session files are removed.
        on_session_delete: SessionDeleteCallback | None = None,
        # The gateway's own key and certificate (flowly/gateway/tls.py): set,
        # connections from other machines are encrypted (SniffingSite), plain
        # HTTP stays for this machine's own callers. None: plain HTTP only.
        tls_identity: Any | None = None,
        # With TLS: still take unencrypted connections from other machines
        # (apps that predate pinning) until the owner turns it off.
        allow_plain_remote: bool = True,
    ):
        self.host = host
        self.port = port
        self._tls_identity = tls_identity
        self._allow_plain_remote = allow_plain_remote
        # Remote-client authentication. A token ONLY gates remote access: when
        # the gateway is bound to loopback every client is local and trusted, so
        # auth is never enforced there. Without this guard a token persisted
        # from an earlier remote-exposed run (it stays in config after you bind
        # back to 127.0.0.1) would 401 every local client — the desktop's chat
        # WS upgrade and its raw /api/board fetch, plus the TUI — even though
        # nothing is actually exposed. Remote binds (0.0.0.0 / a public IP)
        # still require the token.
        self._auth_token = (auth_token or "").strip()
        self._require_auth = bool(self._auth_token) and (
            require_loopback_auth or not is_loopback_host(host)
        )
        self._advertise_control = advertise_control
        if enable_profile_host and not is_loopback_host(host) and not self._require_auth:
            raise ValueError("Remote profile hosting requires gateway authentication.")
        self._ticket_store = WsTicketStore()
        # Failed credential checks from other machines (flowly/gateway/auth.py).
        self._auth_failures = AuthFailureLimiter()
        # Screen display admission always needs the configured token, even on a
        # loopback gateway whose other routes exempt local clients. Sockets that
        # presented it (or run under enforced auth) are tracked here.
        self._display_authenticated: weakref.WeakSet = weakref.WeakSet()
        # Playback tickets: short-lived, scoped to a single media id, reusable
        # across the many Range requests one clip generates.
        self._media_ticket_store = MediaTicketStore()
        # MCP write-plane control endpoint (Faz 3c). Additive + opt-in:
        # only active when BOTH a send callback and a token are supplied.
        # localhost-only + bearer-token authed. Lets `flowly mcp serve
        # --allow-writes` send messages and resolve approvals.
        self.on_send = on_send
        self._control_token = control_token
        self.on_voice_message = on_voice_message
        self.on_cron_run = on_cron_run
        # (channel, to, text, files) -> {"delivered", "where"|"error"}: set by
        # the gateway command; answers the host's ``runtime.workflow.deliver``.
        self.on_workflow_deliver: Callable[[str, str, str, list[str]], Awaitable[dict[str, Any]]] | None = None
        # (params) -> the file step's answer: set by the gateway command; answers
        # the host's ``runtime.workflow.file`` (flowly/workflows/file_work.py).
        self.on_workflow_file: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
        # The jobs that make a flow's pictures and videos on this agent; set by the
        # gateway command; answers the host's ``runtime.workflow.generate`` and its stop.
        self.workflow_media: Any = None
        # The source of the flows that start from a web request, set by the
        # gateway command where the flows run; without it every address is unknown.
        self.workflow_hooks: WebhookSource | None = None
        self._hook_guesses = _HookGuesses()
        self.on_cron_health = on_cron_health
        self.on_cron_reload = on_cron_reload
        self.on_provider_reload = on_provider_reload
        self.on_chat_message = on_chat_message
        self.on_chat_abort = on_chat_abort
        self.on_chat_delivered = on_chat_delivered
        self.on_session_delete = on_session_delete
        self.sessions = sessions
        self.subagent_registry = subagent_registry
        self._subagent_manager: Any | None = None
        self._coaching_manager: Any | None = None
        # Coach sessions belong to the WS client that started them; its
        # disconnect stops them (flowly/coaching/rpc.py).
        self._coaching_rpc = coaching_rpc.CoachingRpc(lambda: self._coaching_manager, self._send_coaching_event)
        self.artifact_store = artifact_store
        self.board_store = board_store
        self.board_orchestrator = board_orchestrator
        self.on_compact = on_compact
        self.on_clear = on_clear
        self.on_retry = on_retry
        self.on_undo = on_undo
        self._app: web.Application | None = None
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None
        # Track active WebSocket clients and their running tasks for abort support.
        self._ws_clients: dict[str, web.WebSocketResponse] = {}
        self._subagent_event_versions: WeakKeyDictionary[web.WebSocketResponse, int] = WeakKeyDictionary()
        self._profile_subagent_event_versions: WeakKeyDictionary = WeakKeyDictionary()
        self._event_recipients = EventRecipients()
        self._active_tasks: dict[str, asyncio.Task] = {}
        # Replies to calls this gateway makes of itself (``tell_reaction_turn``).
        self._own_replies: dict[str, dict[str, Any] | None] = {}
        # Named profile gateways may be shared by two authenticated managers
        # (Desktop and the primary Gateway).  Only the runtime itself can
        # safely arbitrate a cross-manager stop without guessing which parent
        # process owns it.  The CLI installs this control only for an
        # authenticated, loopback-only managed runtime.
        self._managed_runtime_instance_id = ""
        self._voice_parent_authority = None
        self._managed_runtime_stop: ManagedRuntimeStopCallback | None = None
        self._managed_runtime_stopping = False

        # session_key -> the WS that should currently receive this session's live
        # stream (deltas / iteration_step / final). A run streams to the socket
        # that STARTED it, but if the client leaves and re-enters mid-stream it
        # comes back on a NEW socket; without rebinding, forward events keep
        # going to the dead one and the re-entered view freezes at the
        # chat.inflight snapshot. chat.send and chat.inflight both (re)point this
        # at the calling socket, so the live stream follows the latest viewer
        # (transport-rebind, mirroring the reference gateway).
        self._session_ws: dict[str, web.WebSocketResponse] = {}
        # Every open socket that read or wrote a session (oldest first), so a
        # chat's live events reach each view of it: the chat on two devices, or
        # the chat and a voice call bound to it on one.
        self._session_sockets: dict[str, dict[Any, None]] = {}
        self._agent_home_ws: set[web.WebSocketResponse] = set()
        # subagent:<threadId> → {socket: lease expiry (monotonic)}: who
        # watches a subagent's running turns (subagents.watch).
        self._subagent_stream_watchers: dict[str, dict[Any, float]] = {}
        # Tick task for periodic health pings to connected clients.
        self._tick_task: asyncio.Task | None = None
        # Browser provider tracking: Flowly Desktop's embedded browser
        # registers here (a cloud computer's screen browser is reached through
        # the screen run instead, never through this registry).
        self._browser_provider_clients: set[str] = set()  # client IDs that own a provider
        self._browser_provider_active_client: str | None = None  # owner of the selected provider
        self._browser_pending: dict[str, asyncio.Future] = {}  # request_id → Future
        self._browser_providers: dict[str, dict[str, Any]] = {}
        self._browser_client_provider: dict[str, str] = {}
        self._browser_provider_active: str | None = None
        self._browser_provider_selection_explicit = False
        self._browser_provider_sequence = 0
        self._host_screen_browser = None
        self._host_screen_identity = None
        # Bind each pending request to the WebSocket client that received it.
        # A result from another provider must never resolve that request.
        self._browser_pending_clients: dict[str, str] = {}
        self._browser_pending_registrations: dict[str, str] = {}
        # Profile collaboration requests are reverse RPCs to the exact Desktop
        # socket that owns the originating chat. They are intentionally
        # independent from browser-provider registration and never reach the
        # relay transport.
        self._profile_pending: dict[str, asyncio.Future] = {}
        self._profile_pending_clients: dict[str, str] = {}
        # Installation-level Board/Artifact calls use a separate, closed
        # reverse-RPC lane.  Keeping it distinct from profile messaging makes
        # correlation, disconnect cleanup and audit boundaries explicit.
        self._shared_service_pending: dict[str, asyncio.Future] = {}
        self._shared_service_pending_clients: dict[str, str] = {}
        # A named agent's ``workflow`` tool calls reach the profile host over
        # the host's own connection to this gateway, and only that socket may
        # answer them (flowly/agent/tools/workflow.py).
        self._workflow_pending: dict[str, asyncio.Future] = {}
        self._workflow_pending_clients: dict[str, str] = {}
        # When this named agent last had no host to ask: its start, then each
        # time the host's connection closed. A message waits for the host only
        # a little after that (``send_workflow_message``).
        self._workflow_host_gone_at = time.monotonic()
        #: Whether the host's config has flows switched on (a named agent's
        #: gateway reads the default home's); None asks no one.
        self.workflow_switch: Callable[[], bool] | None = None
        self._shared_artifact_on_change: (
            Callable[[str, dict], Awaitable[None]] | None
        ) = None
        self._profile_host_rpc_pending: dict[str, asyncio.Future[Any]] = {}
        self._profile_host_client_id = f"profile-host-{uuid.uuid4().hex}"
        self._profile_host_socket: _ProfileHostSocket | None = None
        self._profile_host_external_events = False
        self._profile_host_pending_chats = 0
        self._profile_host_active_runs: set[str] = set()
        self._profile_host_terminal_runs: OrderedDict[str, None] = OrderedDict()
        # Authenticated clients receive only the profile events they explicitly
        # bound through directory/lifecycle/conversation RPCs. Client-side
        # filtering remains defence in depth; it is never the privacy boundary.
        self._profile_client_subscriptions: OrderedDict[
            str, _ProfileClientSubscription
        ] = OrderedDict()
        self._profile_run_subscriptions: OrderedDict[
            tuple[str, str], str
        ] = OrderedDict()
        # The person's message in a named agent's one chat, sent here (Desktop,
        # a direct gateway app): told to the Flowly server, which keeps that
        # chat's log and otherwise saw only the agent's answer (2026-10-28).
        # Set by the gateway command to the server channel's report.
        self.on_profile_home_message: Callable[[str, str, str, int], Awaitable[None]] | None = None
        # Set when this gateway bounces itself (a settings change), so its
        # goodbye says it is coming back.
        self._restarting = False
        self._profile_host = None
        if enable_profile_host:
            from flowly.profile_host import ProfileHost

            self._profile_host_socket = _ProfileHostSocket(self)
            self._profile_host = ProfileHost(
                on_event=self._broadcast_profile_host_event,
                on_room_event=self._broadcast_profile_room_event,
                primary_rpc=self._profile_host_primary_rpc,
                primary_event_lease=self._set_profile_host_primary_event_lease,
                autostart=autostart_profiles,
                on_workflow_event=self._broadcast_profile_workflow_event,
            )

    @property
    def profile_host(self) -> Any | None:
        """The authenticated profile manager shared with transport adapters."""
        return self._profile_host

    def set_shared_artifact_on_change(
        self,
        callback: Callable[[str, dict], Awaitable[None]] | None,
    ) -> None:
        """Use the primary artifact fan-out for profile-originated writes."""
        self._shared_artifact_on_change = callback

    def set_managed_runtime_control(
        self,
        instance_id: str,
        stop_callback: ManagedRuntimeStopCallback,
    ) -> None:
        """Enable the authenticated cooperative-stop RPC for one named runtime.

        This is deliberately unavailable on the primary gateway.  The
        instance id binds a request to the exact lease the caller inspected,
        so a delayed stop can never terminate a replacement process.
        """
        if (
            not self._require_auth
            or not is_loopback_host(self.host)
            or not isinstance(instance_id, str)
            or not instance_id
            or len(instance_id) > 128
            or "\x00" in instance_id
        ):
            raise ValueError("Managed runtime control requires an authenticated loopback instance.")
        self._managed_runtime_instance_id = instance_id
        self._managed_runtime_stop = stop_callback
        self._managed_runtime_stopping = False

        from flowly.live_voice.authority import ProfileHopVerifier

        self._voice_parent_authority = ProfileHopVerifier(instance_id)

    @property
    def voice_parent_key(self) -> str:
        """Owner-only runtime lease field; never include in public status/ready data."""
        authority = self._voice_parent_authority
        return authority.key if authority is not None else ''

    def _create_app(self) -> web.Application:
        """Create the aiohttp application."""
        middlewares = [_cors_middleware, self._make_auth_failure_middleware()]
        if self._require_auth:
            middlewares.append(self._make_auth_middleware())
        middlewares.append(_request_owner_middleware)
        app = web.Application(
            client_max_size=_MAX_BODY_SIZE,
            middlewares=middlewares,
        )
        app.router.add_get("/health", self._handle_health)
        app.router.add_route(
            "*", "/hooks/workflows/{token:.*}", self._handle_workflow_hook, name=_WORKFLOW_HOOK_ROUTE,
        )
        from flowly.gateway.mcp_management import register_mcp_management, register_gmail_management

        register_mcp_management(app, self)
        register_gmail_management(app, self)
        from flowly.gateway.display import register_display

        register_display(app, self)
        # WS-upgrade ticket minter. Active whenever a token exists; the static
        # token gates this route (the auth middleware under enforced auth, the
        # handler itself on an exempt loopback gateway) and it hands back a
        # single-use short-TTL ticket for the /ws upgrade.
        if self._auth_token:
            app.router.add_post("/api/auth/ws-ticket", self._handle_ws_ticket)
        if self.on_voice_message:
            app.router.add_post("/api/voice/message", self._handle_voice_message)
        app.router.add_post("/api/cron/run", self._handle_cron_run)
        app.router.add_post("/api/cron/reload", self._handle_cron_reload)
        app.router.add_get("/api/cron/health", self._handle_cron_health)
        # Serve a saved chat attachment as a base64 data URL so the desktop can
        # render history image previews full-res + lazily (it can't read the
        # gateway's disk). Token-gated by the auth middleware. The
        # /api/media contract: basename-only id, media-dir containment (resolve +
        # symlink-safe), image allowlist, 25 MB cap.
        app.router.add_get("/api/media", self._handle_media)
        # Byte-range media streaming. Video can't ride the base64 endpoint above
        # (a player seeks, and a 200 MB JSON string is not a seek), so playback
        # gets its own route: mint a media-scoped ticket with the static token,
        # then stream with Range support using only that ticket.
        app.router.add_post("/api/media/tickets", self._handle_media_ticket)
        app.router.add_get("/api/media/stream", self._handle_media_stream)
        if self.on_provider_reload:
            app.router.add_post("/api/provider/reload", self._handle_provider_reload)
            app.router.add_get("/api/provider/active", self._handle_provider_active)
        app.router.add_get("/api/browser/status", self._handle_browser_status)
        # Board HTTP API — cross-channel task board (desktop/web polling).
        if self.board_store is not None:
            app.router.add_get("/api/board", self._handle_board_snapshot)
            app.router.add_post("/api/board/action", self._handle_board_action)
        # Artifact HTTP API
        if self.artifact_store:
            app.router.add_get("/api/artifacts", self._handle_artifacts_list)
            app.router.add_get("/api/artifacts/{id}", self._handle_artifacts_get)
            app.router.add_get("/api/artifacts/{id}/versions", self._handle_artifacts_versions)
        # Desktop WebSocket endpoint — active when chat callback is provided.
        if self.on_chat_message:
            app.router.add_get("/ws", self._handle_ws)
        # MCP write-plane control routes — additive, opt-in, localhost+token.
        if self._advertise_control and self.on_send and self._control_token:
            try:
                from flowly.mcp.server.control import register_control_routes

                register_control_routes(
                    app,
                    token=self._control_token,
                    on_send=self.on_send,
                )
            except Exception as exc:  # pragma: no cover — never block boot
                logger.warning("MCP control routes unavailable: {}", exc)
        bridge = getattr(self, "_tool_bridge", None)
        if bridge is not None:
            from flowly.mcp.server.tool_bridge import register_tool_bridge_routes

            register_tool_bridge_routes(app, bridge, admin_token=self._control_token)
        external = getattr(self, "_external_mcp_service", None)
        if external is not None:
            from flowly.mcp.server.external_http import register_external_mcp_route

            register_external_mcp_route(app, external)
        return app

    # ------------------------------------------------------------------
    # HTTP handlers (unchanged)
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Authentication (remote / self-hosted clients) — token model
    # ------------------------------------------------------------------

    # Paths reachable without the static token even when auth is engaged.
    # ``/health`` is the public handshake clients probe to discover
    # ``auth_required``; ``/ws`` authenticates via a query-param ticket inside
    # the handler (not a header), so the header middleware skips it.
    # ``/api/media/stream`` authenticates via a media-scoped ``?ticket=`` inside
    # the handler for the same reason ``/ws`` does: the caller is a video
    # element, which cannot set a header. ``/api/media/tickets`` — where that
    # ticket is minted — is NOT listed and stays behind the static token.
    _AUTH_PUBLIC_PATHS = frozenset({"/health"})
    # These exact handlers authenticate their own scoped credentials. Prefix
    # exemptions would also expose unrelated future routes under those paths.
    _AUTH_SELF_GATED_PATHS = frozenset({
        "/ws", "/api/media/stream",
        "/api/mcp/tools/grants", "/api/mcp/tools/grant", "/api/mcp/tools/list",
        "/api/mcp/tools/call", "/api/mcp/tools/cancel",
        "/control/messages/send", "/control/approvals", "/control/approvals/resolve",
        "/mcp",
    })

    def _make_auth_failure_middleware(self):
        """Refuse an address that keeps failing credential checks (any route's:
        the token, a ticket, an MCP key), before its request is looked at."""

        @web.middleware
        async def _auth_failure_middleware(request: web.Request, handler):
            if _is_workflow_hook(request):
                return await handler(request)  # counts its own misses (_HookGuesses)
            peer = auth_peer_key(request.remote)
            wait = self._auth_failures.retry_after(peer)
            if wait > 0:
                return web.json_response(
                    {"error": "too_many_attempts", "detail": "Too many failed sign-ins from this address. Try again shortly."},
                    status=429,
                    headers={"Retry-After": str(max(1, int(wait + 0.999))), "Cache-Control": "no-store"},
                )
            try:
                response = await handler(request)
            except web.HTTPException as exc:
                if exc.status == 401:
                    self._note_auth_failure(peer)
                raise
            if response.status == 401:
                self._note_auth_failure(peer)
            return response

        return _auth_failure_middleware

    def _note_auth_failure(self, peer: str | None) -> None:
        if self._auth_failures.record_failure(peer):
            logger.warning("[Gateway] {} keeps failing to sign in: refused for up to a minute", peer)

    def _make_auth_middleware(self):
        @web.middleware
        async def _auth_middleware(request: web.Request, handler):
            path = request.path
            if path in self._AUTH_PUBLIC_PATHS or path in self._AUTH_SELF_GATED_PATHS or _is_workflow_hook(request):
                return await handler(request)
            if not token_matches(extract_request_token(request), self._auth_token) and not (
                path == self._SCREEN_STREAM_PATH and self._server_screen_ticket_pending(request)
            ):
                return web.json_response(
                    {"error": "unauthorized", "detail": "Missing or invalid gateway token."},
                    status=401,
                )
            return await handler(request)

        return _auth_middleware

    # The screen stream (flowly/gateway/display.py) also admits a Flowly server
    # client that presents only a ticket from ``screen.ticket`` (PROTOCOL.md C).
    # Only that exact route, only while such a ticket is pending; the stream
    # handler then claims and redeems it for its own profile and generation.
    _SCREEN_STREAM_PATH = "/api/display/stream"

    def _server_screen_ticket_pending(self, request: web.Request) -> bool:
        registry = getattr(self, "_server_screen_tickets", None)
        return registry is not None and registry.pending(request.headers.get("X-Flowly-Screen-Ticket"))

    def workflow_hook_url(self, token: str) -> str:
        """A flow's web address on this computer; it holds the token, so it goes to the owner alone.

        Other machines reach the same path at the address they reach this gateway by.
        """
        from flowly.workflows.sources.webhook import HOOK_PATH

        host = (self.host or "").strip()
        if host in ("", "0.0.0.0", "::") or is_loopback_host(host):
            host = "::1" if host in ("::1", "0:0:0:0:0:0:0:1") else "127.0.0.1"
        # Only loopback is always taken without TLS.
        scheme = "https" if self._serves_tls() and not is_loopback_host(host) else "http"
        return f"{scheme}://{f'[{host}]' if ':' in host else host}:{self.port}{HOOK_PATH}{token}"

    async def _handle_workflow_hook(self, request: web.Request) -> web.Response:
        """``POST /hooks/workflows/<token>``: start the flow the token is for.

        The token in the path is the only credential. Neither it nor the body
        is logged, also when something fails: an error that left here would be
        written with the request in it.
        """
        response = await self._answer_workflow_hook(request)
        content = request.content
        if content.exception() is not None or (not content.is_eof() and "Content-Encoding" in request.headers):
            # aiohttp reads what is left of a body after the answer, and logs
            # one that cannot be unpacked together with its bytes. Not this one.
            content.feed_eof()
            response.force_close()
        return response

    async def _answer_workflow_hook(self, request: web.Request) -> web.Response:
        def refused(status: int, code: str, message: str, **headers: str) -> web.Response:
            return web.json_response({"error": code.lower(), "detail": message}, status=status,
                                     headers={"Cache-Control": "no-store", **headers})

        if request.method != "POST":
            return refused(405, "METHOD_NOT_ALLOWED", "Send a POST request to this address.", Allow="POST")
        peer = auth_peer_key(request.remote)
        wait = self._hook_guesses.retry_after(peer)
        if wait > 0:
            return refused(429, "RATE_LIMITED", "Too many requests to addresses that do not exist. Try again shortly.",
                           **{"Retry-After": str(max(1, int(wait + 0.999)))})
        from flowly.workflows.sources.webhook import NOT_FOUND, event_key

        token = request.match_info["token"]
        hooks = self.workflow_hooks
        if hooks is None:
            return refused(404, NOT_FOUND, "There is nothing at this address.")
        try:
            result = await hooks.receive(
                token, lambda limit: self._read_hook_body(request, limit),
                request.headers.get("Content-Type", ""), event_key(request.headers),
            )
        except TimeoutError:
            return refused(408, "TIMEOUT", "The body did not arrive in time.")
        except Exception as exc:
            logger.warning("[Workflows] A web request's body could not be read ({})", type(exc).__name__)
            return refused(400, "INVALID", "The body could not be read.")
        if result.ok:
            return web.json_response({"ok": True}, status=result.status, headers={"Cache-Control": "no-store"})
        if result.code == NOT_FOUND:
            self._hook_guesses.missed(peer, token)
        retry = {"Retry-After": str(result.retry_after)} if result.retry_after else {}
        return refused(result.status, result.code, result.message, **retry)

    @staticmethod
    async def _read_hook_body(request: web.Request, limit: int) -> bytes | None:
        """The body, or None as soon as it is larger than ``limit``, also once unpacked."""
        if (request.content_length or 0) > limit:
            return None
        body = bytearray()
        async with asyncio.timeout(_WORKFLOW_HOOK_BODY_SECONDS):
            async for chunk in request.content.iter_any():
                body.extend(chunk)
                if len(body) > limit:
                    return None
        return bytes(body)

    async def _handle_ws_ticket(self, request: web.Request) -> web.Response:
        """Mint a single-use, short-TTL ticket for the /ws upgrade. Under
        enforced auth the middleware has already verified the static token;
        on an exempt loopback gateway it is checked here."""
        if not self._require_auth and not token_matches(extract_request_token(request), self._auth_token):
            return web.json_response(
                {"error": "unauthorized", "detail": "Missing or invalid gateway token."}, status=401,
            )
        ticket = self._ticket_store.mint()
        return web.json_response({"ticket": ticket, "ttl_seconds": self._ticket_store.ttl_seconds})

    def _ws_credential_ok(self, request: web.Request) -> bool:
        """Authenticate a /ws upgrade. No-op (always True) when auth is off.
        Accepts a single-use ``?ticket=`` (preferred) or the raw ``?token=``
        (back-compat for simple clients) when auth is engaged."""
        if not self._require_auth:
            return True
        q = request.rel_url.query
        if self._ticket_store.consume(q.get("ticket")):
            return True
        if token_matches(q.get("token"), self._auth_token):
            return True
        return False

    def display_client_authenticated(self, client_id: str, ws) -> bool:
        """The exact current socket presented the token (see _display_authenticated)."""
        return (bool(self._auth_token) and not ws.closed and self._ws_clients.get(client_id) is ws
                and ws in self._display_authenticated)

    async def _handle_health(self, request: web.Request) -> web.Response:
        # Capabilities advertise what this gateway build supports so clients
        # (like the TUI) can detect a stale running process and prompt for
        # restart instead of silently degrading.
        return web.json_response(
            {
                "status": "ok",
                # Who this gateway is and who started it. Desktop reads these
                # to decide whether to take the local service over, and was
                # otherwise reconstructing both from a launchd plist and a
                # `--version` call — a chain that breaks on healthy machines
                # and leaves it saying it "could not compare the versions".
                # Each field is omitted rather than guessed when unknown.
                **health_identity(),
                # The public handshake the desktop probes to decide whether to
                # prompt for a token before connecting (the /api/status handshake).
                "auth_required": self._require_auth,
                # Encrypted for other machines with the gateway's own key; the
                # pin itself is only told over an authenticated call (gateway.tls).
                "tls": self._serves_tls(),
                "capabilities": [
                    "tool_events",  # tool.start / tool.complete WS events
                    "queue_while_busy",  # client-side, but flag for future server queueing
                    "browser_provider_v2",
                    "browser_session_binding_v1",
                    "browser_provider_unregister_v1",
                    *(["profile_host_v1"] if self._profile_host is not None else []),
                ],
            }
        )

    async def _handle_cron_run(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            job_id = data.get("job_id", "")
            force = bool(data.get("force", False))
            if not job_id or len(job_id) > 256:
                return web.json_response({"error": "Invalid job_id"}, status=400)
            if not self.on_cron_run:
                return web.json_response({"error": "Cron handler not configured"}, status=500)
            try:
                success = await self.on_cron_run(job_id, force)
            except CronRunRefused as refused:
                return web.json_response({"error": str(refused)}, status=403)
            if success:
                return web.json_response({"ok": True})
            else:
                return web.json_response(
                    {"error": f"Job '{job_id}' not found or disabled"}, status=404
                )
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        except Exception as e:
            logger.error(f"Error triggering cron job: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)

    async def _handle_cron_health(self, request: web.Request) -> web.Response:
        """Return a structured cron-health snapshot.

        Designed for native app polling (desktop Activity tab). Includes
        per-job warnings with severity levels so the UI can render badges:
          * severity=error   → red (requires user attention)
          * severity=warning → yellow (monitor)
          * severity=info    → blue (in-progress recovery, e.g. retrying)
        """
        try:
            if not self.on_cron_health:
                return web.json_response({"error": "Cron health not configured"}, status=500)
            snapshot = self.on_cron_health()
            return web.json_response(snapshot)
        except Exception as e:
            logger.error(f"Error building cron health snapshot: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)

    async def _handle_cron_reload(self, request: web.Request) -> web.Response:
        try:
            if not self.on_cron_reload:
                return web.json_response({"error": "Cron reload not configured"}, status=500)
            count = await self.on_cron_reload()
            return web.json_response({"ok": True, "jobs": count})
        except Exception as e:
            logger.error(f"Error reloading cron jobs: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)

    async def _handle_provider_reload(self, request: web.Request) -> web.Response:
        """Rebuild the LLM provider from current config and hot-swap it.

        Returns the resolved active provider info so the caller (TUI) can
        confirm "you're now talking to X". On failure (e.g. no usable
        provider in config) we return 422 with a clear error so the UI
        can show what's wrong instead of silently leaving the old
        provider in place.
        """
        try:
            # A provider/model hot-reload lazy-imports provider modules. If the
            # checkout was git-pulled under this running gateway, that import can
            # resolve against stale cached modules → ImportError. Refuse with a
            # clear restart hint instead.
            from flowly.gateway.code_skew import SKEW_MESSAGE, is_skewed

            if is_skewed():
                return web.json_response({"error": SKEW_MESSAGE}, status=409)
            if not self.on_provider_reload:
                return web.json_response(
                    {"error": "Provider reload not configured"},
                    status=500,
                )
            info = await self.on_provider_reload()
            if not info or not info.get("ok"):
                return web.json_response(
                    {"error": (info or {}).get("error") or "no usable provider"},
                    status=422,
                )
            return web.json_response(info)
        except Exception as e:
            logger.error(f"Error reloading provider: {e}")
            return web.json_response({"error": str(e)}, status=500)

    async def _handle_media(self, request: web.Request) -> web.Response:
        """Serve a saved chat attachment as a base64 data URL.

        Lets the desktop render history image previews — it can't read the
        gateway host's disk. Auth is handled by the middleware (this path is
        neither public nor self-gated). Security model for /api/media:

          * ``id`` is a BASENAME only — any path separator / ``..`` / leading
            dot is rejected, so the client can't escape the media dir.
          * the resolved target must sit inside the (resolved, symlink-safe)
            media dir — defence in depth against symlink games.
          * images only (allowlist), with a 25 MB ceiling.
        """
        name = (request.rel_url.query.get("id") or "").strip()
        target, error, status = _resolve_media_id(name)
        if target is None:
            return web.json_response({"error": error}, status=status)

        from flowly.media.serving import served_mime

        mime = served_mime(target.name)
        if not mime.startswith("image/"):
            return web.json_response({"error": "unsupported media type"}, status=415)
        if target.stat().st_size > _MAX_ATTACHMENT_BYTES:
            return web.json_response({"error": "file too large"}, status=413)

        try:
            data = target.read_bytes()
        except OSError:
            return web.json_response({"error": "not found"}, status=404)
        encoded = base64.b64encode(data).decode("ascii")
        return web.json_response(
            {
                "dataUrl": f"data:{mime};base64,{encoded}",
                "fileName": name,
                "mimeType": mime,
            }
        )

    async def _handle_media_ticket(self, request: web.Request) -> web.Response:
        """Mint a playback ticket for one media id.

        Reaching this handler means the caller already proved the static token
        (the auth middleware does not exempt this path), so the only work left
        is confirming the file really exists and is streamable — minting a
        ticket for a missing or forbidden id would just move the failure to
        playback time, where the client can only report "video won't play".
        """
        try:
            body = await request.json()
        except Exception:
            body = {}
        name = str((body or {}).get("id") or "").strip()
        target, error, status = _resolve_media_id(name)
        if target is None:
            return web.json_response({"error": error}, status=status)

        mime = _streamable_mime(target)
        if mime is None:
            return web.json_response({"error": "unsupported media type"}, status=415)

        ticket = self._media_ticket_store.mint(name)
        return web.json_response(
            {
                "ticket": ticket,
                "ttlSeconds": self._media_ticket_store.ttl_seconds,
                "url": f"/api/media/stream?id={quote(name)}&ticket={quote(ticket)}",
                "mimeType": mime,
                "size": target.stat().st_size,
            }
        )

    async def _handle_media_stream(self, request: web.Request) -> web.StreamResponse:
        """Stream a media file with HTTP Range support.

        Unlike ``/api/media`` this never loads the file into memory: aiohttp's
        ``FileResponse`` reads from disk and honours ``Range`` itself, which is
        what makes seeking in a video work (and what keeps a 200 MB clip from
        costing 270 MB of base64 in RAM).

        Auth: the middleware skips this path, so the ticket check below IS the
        credential check. On a loopback gateway with no token configured there
        is no credential to enforce in the first place, matching every other
        route.
        """
        name = (request.rel_url.query.get("id") or "").strip()
        if self._require_auth and not self._media_ticket_store.allows(
            request.rel_url.query.get("ticket"), name
        ):
            return web.json_response(
                {"error": "unauthorized", "detail": "Missing or invalid media ticket."},
                status=401,
            )

        target, error, status = _resolve_media_id(name)
        if target is None:
            return web.json_response({"error": error}, status=status)

        mime = _streamable_mime(target)
        if mime is None:
            return web.json_response({"error": "unsupported media type"}, status=415)
        if target.stat().st_size > _MAX_STREAM_BYTES:
            return web.json_response({"error": "file too large"}, status=413)

        return web.FileResponse(
            target,
            headers={
                "Content-Type": mime,
                # The same rules as the server's bridge: no guessing another
                # type, and nothing opened here runs (a PDF keeps its viewer).
                "X-Content-Type-Options": "nosniff",
                **({} if mime == "application/pdf"
                   else {"Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; sandbox"}),
                # The URL ends in /stream: a file the browser saves keeps its own name.
                "Content-Disposition": _content_disposition(
                    target.name, download=mime == "application/octet-stream"),
                # Generated media is immutable: the filename is unique per
                # generation, so a player may cache it for the session.
                "Cache-Control": "private, max-age=3600",
                # A browser-hosted player reads these off the response to build
                # its scrubber; without the expose list CORS hides them.
                "Access-Control-Expose-Headers": (
                    "Content-Range, Accept-Ranges, Content-Length, Content-Type"
                ),
            },
        )

    async def _handle_browser_status(self, request: web.Request) -> web.Response:
        """Report whether Flowly's browser is connected to this gateway.

        Used by the TUI's ``/browser`` modal so it can show ``● connected``
        vs ``○ not connected``.
        """
        try:
            connected = self.has_browser_provider()
            return web.json_response(
                {
                    "ok": True,
                    "connected": connected,
                    "active_provider": self._browser_provider_active,
                    "providers": self._list_browser_providers(),
                }
            )
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    # -- Board HTTP API ----------------------------------------------------

    async def _handle_board_snapshot(self, request: web.Request) -> web.Response:
        """Return the full board as columns + counts for native/web clients.

        Mirrors the cron-health polling contract: the desktop polls this
        every few seconds and renders Todo / In Progress / Waiting / Done.
        """
        try:
            if self.board_store is None:
                return web.json_response({"error": "Board not configured"}, status=500)
            return web.json_response(self.board_store.snapshot())
        except Exception as e:
            if feature_rpc.has_voice_account():
                logger.error('Board snapshot failed ({})', type(e).__name__)
            else:
                logger.error(f"Error building board snapshot: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)

    async def _handle_board_action(self, request: web.Request) -> web.Response:
        """HTTP entry for board actions (desktop). Delegates to the shared core."""
        try:
            body = await request.json()
        except Exception:
            return web.json_response({"ok": False, "error": "invalid JSON body"}, status=400)
        result, status = await self._apply_board_action(body)
        return web.json_response(result, status=status)

    async def _apply_board_action(self, body: dict) -> tuple[dict, int]:
        """Apply one Board action through the transport-independent core."""
        from flowly.board.actions import apply_board_action

        # Compatibility for boards created before the durable dispatcher: an
        # in-process subagent may still own the stored run id even when no
        # orchestrator is attached to this server.
        if (
            body.get("action") == "cancel"
            and self.board_orchestrator is None
            and self.board_store is not None
            and self._subagent_manager is not None
        ):
            card_id = body.get("cardId") or body.get("card_id") or ""
            card = self.board_store.get_card(card_id) if card_id else None
            if card is not None and card.run_id:
                try:
                    await self._subagent_manager.cancel(card.run_id, by="owner")
                except Exception as exc:
                    logger.warning("[board] legacy subagent cancel failed: {}", exc)
        return await apply_board_action(
            self.board_store,
            self.board_orchestrator,
            body,
        )

    async def _handle_provider_active(self, request: web.Request) -> web.Response:
        """Read-only: report which provider is currently serving requests.

        Lets the TUI surface "★ Flowly (me@gmail.com)" in a status badge
        without making the user open the integrations modal."""
        try:
            from flowly.config.loader import load_config
            from flowly.integrations.active_provider import resolve_active_provider

            active = resolve_active_provider(load_config())
            if active is None:
                return web.json_response({"ok": False, "error": "no provider"})
            return web.json_response(
                {
                    "ok": True,
                    "key": active.key,
                    "source": active.source,
                    "api_base": active.api_base,
                }
            )
        except Exception as e:
            return web.json_response({"ok": False, "error": str(e)}, status=500)

    async def _handle_voice_message(self, request: web.Request) -> web.Response:
        try:
            data = await request.json()
            call_sid = data.get("call_sid", "")
            from_number = data.get("from", "")
            text = data.get("text", "")
            if not call_sid or len(call_sid) > 128:
                return web.json_response({"error": "Invalid call_sid"}, status=400)
            if len(text) > 50000:
                return web.json_response({"error": "Message too large"}, status=413)
            logger.info(f"Voice message from {from_number}: {text[:50]}...")
            if not self.on_voice_message:
                return web.json_response({"error": "Voice handler not configured"}, status=500)
            response = await asyncio.wait_for(
                self.on_voice_message(call_sid, from_number, text),
                timeout=30.0,
            )
            return web.json_response({"response": response})
        except json.JSONDecodeError:
            return web.json_response({"error": "Invalid JSON"}, status=400)
        except asyncio.TimeoutError:
            logger.error("Voice message handler timeout")
            return web.json_response({"error": "Handler timeout"}, status=504)
        except Exception as e:
            logger.error(f"Error handling voice message: {e}")
            return web.json_response({"error": "Internal server error"}, status=500)

    # ------------------------------------------------------------------
    # WebSocket handler — desktop chat protocol
    # ------------------------------------------------------------------

    async def _handle_ws(self, request: web.Request) -> web.StreamResponse:
        """Handle a desktop WebSocket connection."""
        # Auth gate. Remote/self-hosted (token configured): anti-DNS-rebinding
        # Host/Origin check + a single-use ws-ticket (or raw token). Loopback
        # (no token): there's no credential boundary, so still refuse a web page
        # the embedded browser visits from scripting a WS to the local gateway
        # (registering a browser provider, driving chat, …) — reject cross-origin
        # web pages and non-loopback Hosts. Native local clients (desktop main
        # process, TUI) send no Origin (or a file:// / app:// one) and
        # connect to localhost, so they're unaffected.
        if self._require_auth:
            if not host_origin_allowed(request):
                return web.Response(status=403, text="forbidden host/origin")
            if not self._ws_credential_ok(request):
                return web.Response(status=401, text="unauthorized")
            display_authenticated = True
        elif not loopback_ws_allowed(request):
            return web.Response(status=403, text="forbidden host/origin")
        else:
            # Exempt loopback: the connection is allowed either way, but only
            # one that presented the configured token may use the screen.
            query = request.rel_url.query
            display_authenticated = bool(self._auth_token) and (
                self._ticket_store.consume(query.get("ticket"))
                or token_matches(query.get("token"), self._auth_token)
            )
        # 40 MB frame cap: chat.send carries attachments inline as base64 (a
        # 25 MB file inflates to ~33 MB encoded + JSON overhead). This is the
        # direct-gateway equivalent of the relay's CDN upload — base64-over-WS,
        # for the dashboard. The 25 MB per-file limit is enforced
        # client-side and again in _save_attachments.
        ws = web.WebSocketResponse(heartbeat=30.0, max_msg_size=40 * 1024 * 1024)

        # Desktop clients reconnect aggressively — windows opening/closing,
        # network flips, app restarts. If the client
        # bails out mid-handshake, aiohttp raises ClientConnectionResetError
        # from `ws.prepare()`. That's expected noise, not an error: the
        # socket is already gone, we just didn't get to finish the upgrade.
        # Swallow it at DEBUG level so real WS errors still surface via
        # the exception handler further down.
        #
        # We must return a *regular* Response here, not the unprepared `ws`.
        # aiohttp's finalizer calls `write_eof()` → `close()` on whatever we
        # return; on an unprepared WebSocketResponse that raises
        # `RuntimeError("Call .prepare() first")`, which surfaces as an
        # unhandled aiohttp error in the logs.
        try:
            await ws.prepare(request)
        except (
            ConnectionResetError,
            ConnectionAbortedError,
            asyncio.CancelledError,
        ) as e:
            logger.debug(f"[WS] Client disconnected before handshake completed: {type(e).__name__}")
            return web.Response(status=400)
        except Exception as e:
            # aiohttp surfaces ClientConnectionResetError which isn't in
            # the stdlib hierarchy — catch it by duck-typing name so we
            # don't introduce an aiohttp-version-specific import.
            if type(e).__name__ in (
                "ClientConnectionResetError",
                "ClientConnectionError",
            ):
                logger.debug(
                    f"[WS] Client disconnected before handshake completed: {type(e).__name__}"
                )
                return web.Response(status=400)
            raise

        # Honor a stable clientId from the query string when supplied — this
        # lets the desktop reattach to its previous coaching session after a
        # transient disconnect (network blip, sleep/wake, gateway restart)
        # instead of starting a fresh `coaching:{new_uuid}` and losing the
        # in-memory transcript. Validation: must look like a UUID hex string
        # and be reasonably short, to keep this from becoming a vector for
        # arbitrary log-injection or session-id collision attacks.
        requested_id = request.rel_url.query.get("clientId", "").strip()
        # ASCII-only [a-zA-Z0-9_-]{1,64} — Python's str.isalnum is unicode-aware
        # which would let through e.g. "üñıç". Keep it strictly ASCII.
        _id_chars = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_")
        if requested_id and len(requested_id) <= 64 and all(c in _id_chars for c in requested_id):
            client_id = requested_id
            # If two connections claim the same id, keep the newest — the old
            # WS is almost certainly already broken (this is exactly the
            # reconnect case we're trying to support). Drop the stale ref.
            if client_id in self._ws_clients:
                logger.info(f"[WS] Reattaching client_id={client_id}: replacing stale ws")
                self.event_recipients.retire(self._ws_clients[client_id])
        else:
            client_id = str(uuid.uuid4())
        self._ws_clients[client_id] = ws
        if display_authenticated:
            self._display_authenticated.add(ws)
        self.event_recipients.get(ws)
        logger.debug(f"[WS] Desktop client connected: {client_id}")

        long_rpc_tasks: set[asyncio.Task[None]] = set()

        def _long_rpc_done(task: asyncio.Task[None]) -> None:
            long_rpc_tasks.discard(task)
            if task.cancelled():
                return
            exc = task.exception()
            if exc is not None:
                logger.warning(
                    "[WS] background feature RPC failed: %s",
                    type(exc).__name__,
                )

        try:
            async for raw_msg in ws:
                if raw_msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        data = json.loads(raw_msg.data)
                    except json.JSONDecodeError:
                        await self._ws_send(ws, {"type": "error", "message": "Invalid JSON"})
                        continue
                    msg_type = data.get("type")
                    if msg_type == "rpc":
                        if data.get("method") in (
                            feature_rpc.LONG_RUNNING_METHODS
                            | _PROFILE_HOST_LONG_RUNNING_METHODS
                        ):
                            # Browser auth/probes can take minutes. Keep the
                            # receive loop alive for WS heartbeat frames and
                            # unrelated RPCs, while retaining ownership so a
                            # disconnect cancels the underlying MCP future.
                            task = asyncio.create_task(
                                self._handle_ws_rpc(ws, client_id, data),
                                name=f"feature-rpc-{data.get('method')}",
                            )
                            long_rpc_tasks.add(task)
                            task.add_done_callback(_long_rpc_done)
                        else:
                            await self._handle_ws_rpc(ws, client_id, data)
                    elif msg_type == "ping":
                        await self._ws_send(
                            ws, {"type": "pong", "timestamp": data.get("timestamp")}
                        )
                    elif msg_type == "tool_result":
                        # Only a client that owns a browser provider answers tool requests.
                        if client_id in self._browser_provider_clients:
                            self._handle_browser_tool_result(data, client_id)
                        else:
                            logger.warning(
                                f"[WS] tool_result from non-provider client {client_id}, ignoring"
                            )
                    elif msg_type == "profile_message_result":
                        self._handle_profile_message_result(data, client_id)
                    elif msg_type == "shared_service_result":
                        self._handle_shared_service_result(data, client_id)
                    elif msg_type == "workflow_result":
                        self._handle_workflow_result(data, client_id)
                elif raw_msg.type in (aiohttp.WSMsgType.ERROR, aiohttp.WSMsgType.CLOSE):
                    break
        except Exception as e:
            logger.error(f"[WS] Client {client_id} error: {e}")
        finally:
            pending_long_rpcs = tuple(long_rpc_tasks)
            for task in pending_long_rpcs:
                task.cancel()
            if pending_long_rpcs:
                await asyncio.gather(*pending_long_rpcs, return_exceptions=True)

            # A stable clientId may already have reconnected on a newer socket.
            # Cleanup from the stale socket must not evict the replacement or
            # unregister its browser provider.
            is_current_connection = self._ws_clients.get(client_id) is ws
            if self.event_recipients.get(ws).parent:
                self._workflow_host_gone_at = time.monotonic()
            self.event_recipients.retire(ws)
            if is_current_connection:
                self._ws_clients.pop(client_id, None)
                self._remove_profile_client_subscription(client_id)
                for request_id, expected_client in tuple(self._profile_pending_clients.items()):
                    if expected_client != client_id:
                        continue
                    future = self._profile_pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result({
                            "error": "Desktop disconnected while another profile was responding",
                            "error_code": "PROFILE_BROKER_DISCONNECTED",
                        })
                for request_id, expected_client in tuple(
                    self._shared_service_pending_clients.items()
                ):
                    if expected_client != client_id:
                        continue
                    future = self._shared_service_pending.get(request_id)
                    if future is not None and not future.done():
                        future.set_result({
                            "error": "Desktop disconnected while a shared service was responding",
                            "error_code": "SHARED_BROKER_DISCONNECTED",
                        })
                self._fail_workflow_requests(client_id)
            # Drop any session→ws bindings that pointed at this closed socket so
            # we don't hold a dead ref (a live re-entry re-binds via chat.inflight
            # anyway; _ws_send already no-ops on a closed socket).
            self._forget_session_socket(ws)
            self._forget_subagent_stream_socket(ws)
            getattr(self, "_agent_home_ws", set()).discard(ws)
            if is_current_connection and client_id in self._browser_provider_clients:
                cancelled = self._unregister_browser_provider(client_id)
                logger.info(
                    f"[WS] Browser provider disconnected: {client_id} "
                    f"(cancelled {cancelled} pending, remaining: {len(self._browser_provider_clients)})"
                )
            elif is_current_connection:
                logger.debug(f"[WS] Desktop client disconnected: {client_id}")

            # Auto-stop only when this was still the current socket. A stable
            # client id may already have reattached on a replacement WS; stale
            # cleanup must not tear down the live connection's Coach session.
            # A real disconnect still finalizes normally.
            if is_current_connection:
                await self._stop_client_coaching_sessions(client_id)

        return ws

    async def _handle_ws_rpc(self, ws: web.WebSocketResponse, client_id: str, data: dict) -> None:
        from flowly.live_voice.authority import VoiceAuthorityError, request_owner_scope

        # The private in-process socket preserves the caller's scope. Identity
        # is checked by object identity, never by a client-supplied clientId.
        internal = getattr(self, '_profile_host_socket', None)
        if internal is not None and ws is internal:
            if data.get('method') == 'runtime.voice.reserve':
                await self._reserve_voice_work(ws, data.get('id', ''), data.get('params') or {})
                return
            if data.get('method') in _WORKFLOW_PRIVATE:
                await self._workflow_private(ws, data.get('id', ''), data['method'], data.get('params'))
                return
            await self._dispatch_ws_rpc(ws, client_id, data)
            return
        if data.get('method') in _WORKFLOW_PRIVATE and 'voiceAuthority' not in data:
            # Only the profile host sends, touches files or makes pictures for a
            # workflow: over its private socket, or signed as a named agent's parent (below).
            await self._ws_rpc_error(
                ws, data.get('id', ''), 'FORBIDDEN', "Only this computer's profile host works for a workflow.",
            )
            return
        params = data.get('params') or {}
        lease_method = data.get('method') in {'voice.events.bind', 'voice.events.clear'}
        binding = lease_method or (isinstance(params, dict) and 'voiceAccess' in params)
        sequence = self.event_recipients.begin(ws) if binding else None
        principal = None
        try:
            if 'voiceAuthority' in data:
                authority = getattr(self, '_voice_parent_authority', None)
                if authority is None or not isinstance(params, dict) or 'voiceAccess' in params:
                    raise VoiceAuthorityError()
                owner = authority.verify(data.get('id'), data.get('method'), params, data['voiceAuthority'])
                clean_params = dict(params)
                state = self.event_recipients.get(ws)
                async with state.lock:
                    state.parent = True
            else:
                if data.get('method') == 'runtime.voice.reserve':
                    raise VoiceAuthorityError()
                owner, clean_params, principal = await feature_rpc.resolve_voice_access(params)
            if lease_method and (clean_params or (data['method'] == 'voice.events.bind' and principal is None)):
                raise VoiceAuthorityError()
            if sequence is not None and not await self.event_recipients.bind(
                ws, sequence, None if data.get('method') == 'voice.events.clear' else principal,
            ):
                raise VoiceAuthorityError()
        except (feature_rpc.FeatureRpcError, VoiceAuthorityError) as error:
            if sequence is not None:
                await self.event_recipients.bind(ws, sequence, None)
            await self._ws_rpc_error(ws, data.get('id', ''), error.code, str(error))
            return
        clean = {key: value for key, value in data.items() if key != 'voiceAuthority'}
        clean['params'] = clean_params
        with request_owner_scope(owner), event_access_scope(None):
            if lease_method:
                # Clear replies carry no private result and may follow a
                # lease downgrade to host authority on this same socket.
                if data['method'] == 'voice.events.clear':
                    from flowly.live_voice.authority import HOST_OWNER

                    with request_owner_scope(HOST_OWNER):
                        await self._ws_rpc_reply(ws, data.get('id', ''), {'cleared': True})
                else:
                    await self._ws_rpc_reply(ws, data.get('id', ''), {'bound': True, 'expiresAt': principal.expires_at})
                return
            if data.get('method') == 'runtime.voice.reserve':
                await self._reserve_voice_work(ws, data.get('id', ''), clean_params)
                return
            if data.get('method') in _WORKFLOW_PRIVATE:
                await self._workflow_private(ws, data.get('id', ''), data['method'], clean_params)
                return
            await self._dispatch_ws_rpc(ws, client_id, clean)

    async def _workflow_private(self, ws: web.WebSocketResponse, rpc_id: str, method: str, params: Any) -> None:
        """One of the profile host's private workflow calls (``_WORKFLOW_PRIVATE``); see ``_handle_ws_rpc``."""
        if method == _WORKFLOW_DELIVER:
            await self._deliver_for_workflow(ws, rpc_id, params)
            return
        if method == _WORKFLOW_FILE:
            await self._file_for_workflow(ws, rpc_id, params)
            return
        await self._media_for_workflow(ws, rpc_id, method, params)

    async def _media_for_workflow(self, ws: web.WebSocketResponse, rpc_id: str, method: str, params: Any) -> None:
        """``runtime.workflow.generate`` / ``.stop``: a flow's picture or video, made on this agent.

        Private to the profile host. The answer is always a plain dict (see
        ``flowly.workflows.media_jobs``); a fault here is an answer too, so the
        host never mistakes it for a lost one.
        """
        from flowly.live_voice.authority import HOST_OWNER, request_owner_scope

        jobs = self.workflow_media
        if jobs is None:
            await self._ws_rpc_error(ws, rpc_id, 'UNAVAILABLE', 'This agent cannot make media for a workflow.')
            return
        # The flow is the owner's: the host's authority, no account's event
        # scope, so what is made is published as the owner's own media.
        try:
            with request_owner_scope(HOST_OWNER), event_access_scope(None):
                if method == _WORKFLOW_GENERATE:
                    result = await jobs.generate(params)
                else:
                    result = await jobs.stop(params)
        except Exception:
            logger.exception("Workflow media call {} failed", method)
            result = (
                {'made': 0, 'code': 'GENERATION_FAILED', 'error': 'The media could not be made; see the agent log.'}
                if method == _WORKFLOW_GENERATE
                else {'stopping': False, 'known': True, 'ended': False}
            )
        await self._ws_rpc_reply(ws, rpc_id, result)

    async def _deliver_for_workflow(self, ws: web.WebSocketResponse, rpc_id: str, params: Any) -> None:
        """``runtime.workflow.deliver``: a workflow's ``send`` step, through this agent's own channel.

        Private to the profile host (see ``_handle_ws_rpc``). Answers
        ``{"delivered": True, "where"}`` only when the message was handed to
        the running channel; otherwise ``{"delivered": False, "error"}``,
        which the step reports as failed.
        """
        from flowly.live_voice.authority import HOST_OWNER, request_owner_scope

        if (
            not isinstance(params, dict)
            or set(params) != {'channel', 'to', 'text', 'files'}
            or not all(isinstance(params[key], str) for key in ('channel', 'to', 'text'))
            or not params['channel'].strip()
            or not params['to'].strip()
            or not isinstance(params['files'], list)
            or not all(isinstance(path, str) and path for path in params['files'])
        ):
            await self._ws_rpc_error(ws, rpc_id, 'INVALID_PARAMS', 'A workflow delivery needs channel, to, text and files.')
            return
        deliver = self.on_workflow_deliver
        if deliver is None:
            await self._ws_rpc_error(ws, rpc_id, 'UNAVAILABLE', 'This agent cannot send for a workflow.')
            return
        # The step's message is the owner's: the host's authority, no
        # account's event scope.
        try:
            with request_owner_scope(HOST_OWNER), event_access_scope(None):
                result = await deliver(
                    params['channel'].strip(), params['to'].strip(), params['text'], list(params['files']),
                )
        except Exception:
            logger.exception("Workflow delivery failed")
            result = {'delivered': False, 'error': 'The message could not be sent; see the gateway log.'}
        await self._ws_rpc_reply(ws, rpc_id, result)

    async def _file_for_workflow(self, ws: web.WebSocketResponse, rpc_id: str, params: Any) -> None:
        """``runtime.workflow.file``: a workflow's ``file`` step, under this agent's own file rules.

        Private to the profile host (see ``_handle_ws_rpc``). The answer is the
        step's own (``{"ok": ...}``, flowly/workflows/file_work.py); a call that
        is not well formed is ``INVALID_PARAMS``.
        """
        from flowly.live_voice.authority import HOST_OWNER, request_owner_scope

        work = self.on_workflow_file
        if work is None:
            await self._ws_rpc_error(ws, rpc_id, 'UNAVAILABLE', 'This agent cannot work with files for a workflow.')
            return
        try:
            with request_owner_scope(HOST_OWNER), event_access_scope(None):
                result = await work(params)
        except ValueError as error:
            await self._ws_rpc_error(ws, rpc_id, 'INVALID_PARAMS', str(error))
            return
        except Exception:
            logger.exception("Workflow file step failed")
            result = {'ok': False, 'code': '', 'error': 'The file step failed on this agent; see its gateway log.'}
        await self._ws_rpc_reply(ws, rpc_id, result)

    async def _reserve_voice_work(self, ws: web.WebSocketResponse, rpc_id: str, params: dict) -> None:
        """Private parent operation, never reachable through feature/profile RPC."""
        from flowly.session.commands import validate_chat_target
        from flowly.session.ownership import SessionAccessError

        if (self.sessions is None or not isinstance(params, dict)
                or set(params) - {'sessionKey', 'expectedBotId'}):
            await self._ws_rpc_error(ws, rpc_id, 'VOICE_AUTH_UNAVAILABLE', 'Task session reservation is unavailable.')
            return
        try:
            validate_chat_target(params)
            self.sessions.reserve_voice_work(params.get('sessionKey'))
        except SessionAccessError as error:
            await self._ws_rpc_error(ws, rpc_id, error.code, str(error))
        except ValueError:
            await self._ws_rpc_error(ws, rpc_id, 'TASK_TARGET_CHANGED', 'The assigned agent identity has changed.')
        except Exception as error:
            logger.warning('Voice work reservation failed ({})', type(error).__name__)
            await self._ws_rpc_error(ws, rpc_id, 'VOICE_AUTH_UNAVAILABLE', 'Task session reservation is unavailable.')
        else:
            await self._ws_rpc_reply(ws, rpc_id, {'sessionKey': params['sessionKey'], 'reserved': True})

    async def _dispatch_ws_rpc(self, ws: web.WebSocketResponse, client_id: str, data: dict) -> None:
        """Dispatch an RPC call to the appropriate handler."""
        from flowly.session.keys import SubagentThreadReadOnlyError, require_rpc_subagent_access
        from flowly.session.ownership import SessionAccessError, require_rpc_session

        method = data.get("method", "")
        rpc_id = data.get("id", "")
        params = data.get("params") or {}

        # Gmail management uses the same TLS/SSH boundary as its HTTP endpoint.
        # No change to ordinary chat RPCs or other features on this connection.
        requested = params.get("method", "") if method == "profiles.rpc" and isinstance(params, dict) else method
        if isinstance(requested, str) and requested.startswith("gmail.") and requested not in {"gmail.capabilities", "gmail.chat.pending"}:
            from flowly.gateway.mcp_management import _protected_socket
            request = getattr(ws, "_req", None)
            if request is None or not _protected_socket(request):
                await self._ws_rpc_error(ws, rpc_id, "SECURE_TRANSPORT_REQUIRED", "Use TLS or an SSH tunnel for Gmail setup.")
                return

        try:
            # A subagent's conversation is read-only to every client: only a
            # read may name one (chat.send, chat.steer, chat.compact,
            # sessions.delete, sessions.model.set… are refused).
            require_rpc_subagent_access(method, params)
            require_rpc_session(method, params, sessions_dir=self.sessions.sessions_dir if self.sessions else None)
            # display.* pins the requested profile's identity itself (a named
            # profile's screen is served by this gateway), never this one's.
            if (not method.startswith(("profiles.", "display.")) and isinstance(params, dict)
                    and "expectedBotId" in params):
                from flowly.session.commands import validate_chat_target
                try:
                    validate_chat_target(params)
                except ValueError as exc:
                    await self._ws_rpc_error(ws, rpc_id, "PROFILE_IDENTITY_CHANGED", str(exc))
                    return
            if method == "health":
                await self._ws_rpc_reply(ws, rpc_id, {"ok": True})

            elif method == "runtime.stop":
                await self._ws_rpc_runtime_stop(ws, rpc_id, params)

            elif isinstance(method, str) and method.startswith("display."):
                from flowly.gateway.display import handle_rpc

                await handle_rpc(self, ws, client_id, rpc_id, method, params)

            elif method.startswith("profiles."):
                await self._handle_profile_host_rpc(
                    ws, client_id, rpc_id, method, params
                )

            # Shared feature surface (connections, config, memory, kg, sessions,
            # audit, persona, provider, skills, assistants, pairing) — the SAME
            # flowly.channels.feature_rpc handlers the relay serves, so every
            # client sees one shape over either transport. Checked first so the
            # unified (superset) shapes win over the legacy native handlers.
            elif method in feature_rpc.FEATURE_METHODS:
                await self._handle_feature_rpc(ws, rpc_id, method, params)

            elif method == "sessions.list":
                await self._ws_rpc_sessions_list(ws, rpc_id, params)

            elif method == "sessions.delete":
                await self._ws_rpc_sessions_delete(ws, rpc_id, params)

            elif method == "sessions.model.get":
                await self._ws_rpc_sessions_model_get(ws, rpc_id, params)

            elif method == "sessions.model.set":
                await self._ws_rpc_sessions_model_set(ws, rpc_id, params)

            elif method == "chat.history":
                await self._ws_rpc_chat_history(ws, rpc_id, params)

            elif method == "chat.card.put":
                from flowly.session.cards import CardError, announce
                try:
                    result = self.chat_card_put_result(params)
                except (feature_rpc.FeatureRpcError, CardError) as exc:
                    await self._ws_rpc_error(ws, rpc_id, exc.code, exc.message)
                else:
                    if result["card"] is not None:
                        await announce(params["sessionKey"], result["card"])
                    await self._ws_rpc_reply(ws, rpc_id, result)

            elif method == "chat.react":
                from flowly.session.reactions import ReactionError
                try:
                    result = self.chat_react_result(params)
                except (feature_rpc.FeatureRpcError, ReactionError) as exc:
                    await self._ws_rpc_error(ws, rpc_id, exc.code, exc.message)
                else:
                    wake = result.pop("wake", None)
                    if wake:
                        # Its turn's events find the chat by its run (the profile host binds it).
                        run_id = await self.tell_reaction_turn(ws, client_id, params["sessionKey"], wake)
                        if run_id:
                            result["runId"] = run_id
                    await self._ws_rpc_reply(ws, rpc_id, result)

            elif method == "chat.command":
                from flowly.session.commands import command_status
                try:
                    receipt = command_status(self.chat_commands, params)
                except ValueError as exc:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", str(exc))
                else:
                    await self._ws_send(ws, {"type": "rpc", "id": rpc_id, "result": receipt})

            elif method == "media.read":
                await self._ws_rpc_media_read(ws, rpc_id, params)

            elif method == "chat.send":
                await self._ws_rpc_chat_send(ws, client_id, rpc_id, params)

            elif method == "gateway.tls":
                # Over a connection already authenticated by the token: an app
                # paired before pinning learns the key to pin from now on.
                await self._ws_rpc_reply(ws, rpc_id, self._tls_info())

            elif method == "chat.abort":
                await self._ws_rpc_chat_abort(ws, rpc_id, params)

            elif method == "subagents.list":
                await self._ws_rpc_subagents_list(ws, rpc_id, params)

            elif method == "exec.approval.resolve":
                await self._ws_rpc_exec_approval_resolve(ws, rpc_id, params)

            elif method == "exec.approval.list":
                await self._ws_rpc_exec_approval_list(ws, rpc_id, params)

            elif method == "agent.clarify.resolve":
                await self._ws_rpc_clarify_resolve(ws, rpc_id, params)

            elif method == "agent.clarify.list":
                await self._ws_rpc_clarify_list(ws, rpc_id, params)

            # Board
            elif method == "board.snapshot":
                await self._ws_rpc_board_snapshot(ws, rpc_id, params)
            elif method == "board.action":
                await self._ws_rpc_board_action(ws, rpc_id, params)

            # Authenticated profile-owner broker.  This accepts only the
            # closed Board/Artifact tool vocabulary validated by
            # ``flowly.shared_service``; it is not arbitrary RPC forwarding.
            elif method == "shared.invoke":
                await self._ws_rpc_shared_invoke(ws, rpc_id, params)

            # Artifacts
            elif method == "artifacts.list":
                await self._ws_rpc_artifacts_list(ws, rpc_id, params)
            elif method == "artifacts.get":
                await self._ws_rpc_artifacts_get(ws, rpc_id, params)
            elif method == "artifacts.create":
                await self._ws_rpc_artifacts_create(ws, rpc_id, params)
            elif method == "artifacts.update":
                await self._ws_rpc_artifacts_update(ws, rpc_id, params)
            elif method == "artifacts.delete":
                await self._ws_rpc_artifacts_delete(ws, rpc_id, params)
            elif method == "artifacts.pin":
                await self._ws_rpc_artifacts_pin(ws, rpc_id, params)
            elif method == "artifacts.versions":
                await self._ws_rpc_artifacts_versions(ws, rpc_id, params)

            # Chat commands (slash commands)
            elif method == "chat.compact":
                await self._ws_rpc_chat_compact(ws, rpc_id, params)
            elif method == "chat.clear":
                await self._ws_rpc_chat_clear(ws, rpc_id, params)
            elif method == "chat.retry":
                await self._ws_rpc_chat_retry(ws, rpc_id, params)
            elif method == "chat.undo":
                await self._ws_rpc_chat_undo(ws, rpc_id, params)

            # Meeting Coach — continuous listening
            elif method in coaching_rpc.METHODS:
                await self._ws_rpc_coaching(ws, client_id, rpc_id, method, params)

            # Audit log — Activity tab history
            elif method == "audit.list":
                await self._ws_rpc_audit_list(ws, rpc_id, params)
            elif method == "audit.stats":
                await self._ws_rpc_audit_stats(ws, rpc_id, params)
            elif method == "audit.clear":
                await self._ws_rpc_audit_clear(ws, rpc_id, params)

            # Slash command catalogue — built-ins + plugin-registered +
            # bundle aliases. Desktop composer reads this on demand to
            # power the ``/`` autocomplete dropdown.
            elif method == "commands.list":
                await self._ws_rpc_commands_list(ws, rpc_id, params)

            elif method == "browser.provider.register":
                try:
                    result = self._register_browser_provider(client_id, params)
                except ValueError as exc:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", str(exc))
                    return
                logger.debug(
                    f"[WS] Browser provider registered: {result['provider']['id']} "
                    f"({result['provider']['type']})"
                )
                await self._ws_rpc_reply(ws, rpc_id, result)

            elif method == "browser.provider.unregister":
                provider_id = params.get("providerId")
                registration_id = params.get("registrationId")
                if not isinstance(provider_id, str) or not provider_id:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "Missing providerId")
                    return
                if not isinstance(registration_id, str) or not registration_id:
                    await self._ws_rpc_error(
                        ws, rpc_id, "INVALID_REQUEST", "Missing registrationId"
                    )
                    return
                provider = self._browser_providers.get(provider_id)
                if provider is None:
                    await self._ws_rpc_error(
                        ws,
                        rpc_id,
                        "BROWSER_PROVIDER_UNAVAILABLE",
                        "Browser provider is not registered",
                    )
                    return
                if provider["client_id"] != client_id:
                    await self._ws_rpc_error(
                        ws,
                        rpc_id,
                        "BROWSER_PROVIDER_NOT_OWNED",
                        "Browser provider belongs to another connection",
                    )
                    return
                if provider["registrationId"] != registration_id:
                    await self._ws_rpc_error(
                        ws,
                        rpc_id,
                        "BROWSER_REGISTRATION_EXPIRED",
                        "Browser provider registration has expired",
                    )
                    return
                cancelled = self._unregister_browser_provider(client_id)
                await self._ws_rpc_reply(
                    ws,
                    rpc_id,
                    {
                        "ok": True,
                        "providerId": provider_id,
                        "cancelledRequests": cancelled,
                    },
                )

            elif method == "browser.provider.tab_owner":
                # The browser shows a chat's own tab when the person opens that chat. It knows the
                # chat's session key, not how it becomes an owner: browser_tab_owner stays the one rule.
                session_key = params.get("sessionKey")
                if not isinstance(session_key, str) or not session_key or len(session_key) > 256:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "sessionKey must be a non-empty string")
                    return
                if not any(provider["client_id"] == client_id for provider in self._browser_providers.values()):
                    await self._ws_rpc_error(
                        ws, rpc_id, "BROWSER_PROVIDER_UNAVAILABLE",
                        "Only a connection with a registered browser asks whose its tabs are",
                    )
                    return
                await self._ws_rpc_reply(ws, rpc_id, {"owner": browser_tab_owner(session_key)})

            elif method == "browser.providers.list":
                await self._ws_rpc_reply(
                    ws,
                    rpc_id,
                    {
                        "providers": self._list_browser_providers(),
                        "activeProviderId": self._browser_provider_active,
                    },
                )

            elif method == "browser.provider.select":
                provider_id = params.get("providerId")
                if not isinstance(provider_id, str) or not provider_id:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "Missing providerId")
                    return
                if not self._select_browser_provider(provider_id, explicit=True):
                    await self._ws_rpc_error(
                        ws, rpc_id, "NOT_FOUND", f"Browser provider not connected: {provider_id}"
                    )
                    return
                await self._ws_rpc_reply(
                    ws,
                    rpc_id,
                    {
                        "ok": True,
                        "activeProviderId": provider_id,
                    },
                )

            else:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", f"Unknown method: {method}")
        except SubagentThreadReadOnlyError as error:
            await self._ws_rpc_error(ws, rpc_id, error.code, error.message)
        except SessionAccessError as error:
            await self._ws_rpc_error(ws, rpc_id, error.code, error.message)
        except Exception as e:
            # Only unexpected failures reach here: every deliberate one above
            # reports itself through `_ws_rpc_error` with its own code and a
            # sentence written for a reader. So this branch has no curated
            # message to preserve — and sending `str(e)` put
            # `[Errno 1] Operation not permitted: '/Users/…/.flowly/config.json'`
            # on somebody's screen, an errno and their home directory, in place
            # of anything they could act on.
            #
            # The traceback goes to the log, which is where this failure left
            # nothing at all before — the message named a path and never said
            # which line reached for it.
            if feature_rpc.has_voice_account():
                logger.error('[WS] account RPC {} failed ({})', method, type(e).__name__)
            else:
                logger.opt(exception=True).error(
                    "[WS] RPC {} failed for client {}: {}", method, client_id, e
                )
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "UNAVAILABLE",
                "Something went wrong handling that request. The details are in the log.",
            )

    async def _handle_profile_host_rpc(
        self,
        ws: web.WebSocketResponse,
        client_id: str,
        rpc_id: str,
        method: str,
        params: Any,
    ) -> None:
        """Dispatch the authenticated, remote-safe isolated-profile surface."""
        host = self._profile_host
        if host is None:
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "PROFILE_HOST_UNAVAILABLE",
                "This gateway does not manage isolated bot profiles.",
            )
            return
        if method == "profiles.manager.claim" and not _loopback_peer(getattr(ws, "_req", None)):
            # Only the Desktop on the agents' own machine runs them. A remote
            # app claiming them would leave nobody running them.
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "PROFILE_MANAGER_LOCAL_ONLY",
                "Only Flowly Desktop on this machine can manage its agents.",
            )
            return
        self._bind_profile_client_request(client_id, method, params)
        profile = ""
        inner_method = ""
        inner_session_key = ""
        if isinstance(params, dict) and method == "profiles.rpc":
            profile = str(params.get("name") or "").strip()
            inner_method = str(params.get("method") or "")
            inner_params = params.get("params")
            if isinstance(inner_params, dict):
                inner_session_key = str(inner_params.get("sessionKey") or "")
        try:
            result = await host.dispatch(method, params)
        except ProfileHostError as exc:
            await self._ws_rpc_error(
                ws,
                rpc_id,
                exc.code,
                exc.message,
                retryable=exc.retryable,
            )
            return
        except FileNotFoundError:
            await self._ws_rpc_error(ws, rpc_id, "PROFILE_NOT_FOUND", "The bot no longer exists.")
            return
        except FileExistsError:
            await self._ws_rpc_error(
                ws, rpc_id, "PROFILE_ALREADY_EXISTS", "A bot with this name already exists."
            )
            return
        except ValueError as exc:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_PARAMS", str(exc))
            return
        except RuntimeError as exc:
            if feature_rpc.has_voice_account():
                logger.error('[Gateway] profile RPC {} failed ({})', method, type(exc).__name__)
            else:
                logger.exception("[Gateway] profile host operation failed: {}", method)
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "PROFILE_OPERATION_FAILED",
                "The bot operation could not be completed on its host.",
                retryable=True,
            )
            return
        except Exception as exc:
            if feature_rpc.has_voice_account():
                logger.error('[Gateway] profile RPC {} failed ({})', method, type(exc).__name__)
            else:
                logger.exception("[Gateway] unexpected profile host failure: {}", method)
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "PROFILE_OPERATION_FAILED",
                "The bot operation could not be completed on its host.",
                retryable=True,
            )
            return
        if method in WORKFLOW_METHODS and (subscription := self._profile_client_subscriptions.get(client_id)):
            # Only once the host has answered: it refuses an account that is
            # not this computer's owner, and events carry whole flows.
            subscription.workflows = True
        if inner_method in {"subagents.list", "subagents.get"}:
            inner_params = inner_params if isinstance(inner_params, dict) else {}
            versions = self._profile_subagent_event_versions.setdefault(ws, {})
            if profile in versions or len(versions) < _PROFILE_PROFILES_PER_CLIENT_LIMIT:
                versions[profile] = event_version(inner_params) if "eventVersion" in inner_params else versions.get(profile, 1)
        if inner_method == "chat.send" and isinstance(result, dict):
            await self._report_profile_home_message(profile, inner_session_key, params.get("params"), result)
        if (
            inner_method in {"chat.send", "chat.inflight"}
            and inner_session_key
            and isinstance(result, dict)
        ):
            receipt = result if inner_method == "chat.send" else result.get("inflight")
            run_id = str(receipt.get("runId") or "") if isinstance(receipt, dict) else ""
            if run_id:
                key = (profile, run_id)
                self._profile_run_subscriptions[key] = inner_session_key
                self._profile_run_subscriptions.move_to_end(key)
                while (
                    len(self._profile_run_subscriptions)
                    > _PROFILE_RUN_SUBSCRIPTION_LIMIT
                ):
                    self._profile_run_subscriptions.popitem(last=False)
        await self._ws_rpc_reply(ws, rpc_id, result)
        if inner_method == "chat.send":
            inner = params.get("params") if isinstance(params, dict) else None
            await self._tell_other_profile_views(host, profile, inner_session_key, client_id, inner, result)

    async def _tell_other_profile_views(
        self, host: Any, profile: str, session_key: str, sender: str, inner: Any, receipt: Any,
    ) -> None:
        """A person's message in a named agent's chat, to the chat's other clients.

        Every client bound to the chat hears the reply
        (``_broadcast_profile_host_event``); the words were the sender's alone
        (``ProfileHost.person_message_envelope``). The profile host's own
        socket keeps what it carried itself, so it is never told. Telling them
        never fails the message: the agent has it already.
        """
        try:
            envelope = host.person_message_envelope(profile, session_key, inner, receipt)
            if envelope is None:
                return
            own = getattr(self, "_profile_host_client_id", None)
            others = sorted(
                client_id for client_id, subscription in tuple(self._profile_client_subscriptions.items())
                if client_id not in (sender, own) and (profile, session_key) in subscription.conversations
            )
            event = self._scoped_event({"type": "event", "event": "profile.event", "data": envelope})
            for client_id in others:
                target = self._ws_clients.get(client_id)
                if target is not None:
                    await self._ws_send(target, event)
        except Exception as exc:
            logger.warning("[Gateway] a person's message not told to its chat's other views: {}", type(exc).__name__)

    async def _report_profile_home_message(
        self, profile: str, session_key: str, inner: Any, result: dict[str, Any],
    ) -> None:
        """A person's message the agent took in its one chat, to the Flowly server's log.

        Only a named agent's home session (its one chat on the server), only
        what the person wrote (its id, words and how many files), and never
        a failure of the report itself: the message is the agent's already.
        """
        from flowly.agent_home import HOME_SESSION

        report = self.on_profile_home_message
        if report is None or not profile or profile == "default" or session_key != HOME_SESSION:
            return
        if not isinstance(inner, dict):
            return
        message_id = str(inner.get("idempotencyKey") or result.get("runId") or "")
        text = inner.get("message") if isinstance(inner.get("message"), str) else ""
        attachments = inner.get("attachments")
        files = len(attachments) if isinstance(attachments, list) else 0
        if not message_id or (not text.strip() and not files):
            return
        try:
            await report(profile, message_id, text, files)
        except Exception as exc:
            logger.warning("[Gateway] {}'s message not told to the Flowly server ({})", profile, type(exc).__name__)

    async def _ws_rpc_media_read(
        self,
        ws: web.WebSocketResponse,
        rpc_id: str,
        params: dict[str, Any],
    ) -> None:
        """Read one bounded generated-media window over authenticated RPC.

        Profile runtimes are loopback-only, so their HTTP media route cannot
        be exposed to a remote phone. This stateless window protocol preserves
        the same basename/containment/MIME rules as HTTP and the relay bridge,
        while keeping every frame comfortably below the relay's 10 MB limit.
        """
        media_id = params.get("mediaId")
        offset = params.get("offset", 0)
        length = params.get("length", 0)
        if (
            not isinstance(media_id, str)
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or not isinstance(length, int)
            or isinstance(length, bool)
            or not 0 <= length <= 1024 * 1024
        ):
            await self._ws_rpc_error(
                ws, rpc_id, "INVALID_REQUEST", "Invalid media window."
            )
            return

        from flowly.media.serving import read_media_window

        window = await asyncio.to_thread(
            read_media_window,
            media_id,
            offset,
            length,
        )
        if not window.ok:
            codes = {
                "not_found": "NOT_FOUND",
                "invalid_id": "INVALID_REQUEST",
                "forbidden": "FORBIDDEN",
                "unsupported_type": "UNSUPPORTED_MEDIA_TYPE",
                "too_large": "MEDIA_TOO_LARGE",
            }
            await self._ws_rpc_error(
                ws,
                rpc_id,
                codes.get(window.error, "MEDIA_UNAVAILABLE"),
                "The media file is unavailable.",
            )
            return
        result: dict[str, Any] = {
            "mediaId": media_id,
            "size": window.size,
            "mimeType": window.mime_type,
            "offset": offset,
            "eof": window.eof,
        }
        if window.data:
            result["data"] = base64.b64encode(window.data).decode("ascii")
        await self._ws_rpc_reply(ws, rpc_id, result)

    # --- RPC: exec.approval ---

    async def _ws_rpc_exec_approval_resolve(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        approval_id = params.get("id", "")
        decision = params.get("decision", "")
        if decision not in ("allow-once", "allow-always", "deny"):
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "Invalid decision")
            return

        from flowly.exec.approval_manager import get_approval_manager

        manager = get_approval_manager()
        if manager.resolve(approval_id, decision):
            await self._ws_rpc_reply(ws, rpc_id, {"ok": True})
        else:
            await self._ws_rpc_error(ws, rpc_id, "NOT_FOUND", "Approval not found or expired")

    async def _ws_rpc_exec_approval_list(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        from flowly.exec.approval_manager import get_approval_manager
        from flowly.exec.wire import approval_to_wire

        manager = get_approval_manager()
        pending = manager.list_pending()
        # Same serializer as the broadcast: a surface that reconnects and
        # catches up must see byte-identical objects to the ones it would have
        # received live, or its dedupe-by-id turns into two different cards.
        items = [approval_to_wire(p) for p in pending]
        await self._ws_rpc_reply(ws, rpc_id, {"approvals": items})

    # --- RPC: agent.clarify ---

    async def _ws_rpc_clarify_resolve(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        clarify_id = params.get("id", "")
        # ``answers`` answers a request's questions (flowly.clarify.answers);
        # ``answer`` is the one free-text answer every surface knows.
        answers = params.get("answers")
        answer = params.get("answer", "") if answers is None else None
        if not clarify_id:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "Missing id")
            return
        if answers is None and not isinstance(answer, str):
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "Invalid answer")
            return

        from flowly.clarify.answers import ClarifyAnswerError
        from flowly.clarify.manager import get_clarify_manager

        manager = get_clarify_manager()
        try:
            resolved = manager.resolve(clarify_id, answer, answers=answers)
        except ClarifyAnswerError as error:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", str(error))
            return
        if resolved:
            await self._ws_rpc_reply(ws, rpc_id, {"ok": True})
        else:
            await self._ws_rpc_error(ws, rpc_id, "NOT_FOUND", "Clarify not found or expired")

    async def _ws_rpc_clarify_list(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        from flowly.clarify.manager import get_clarify_manager
        from flowly.clarify.wire import clarify_to_wire

        manager = get_clarify_manager()
        # Same serializer as the broadcast — see the approval list for why.
        items = [clarify_to_wire(p) for p in manager.list_pending()]
        await self._ws_rpc_reply(ws, rpc_id, {"clarifies": items})

    async def broadcast_clarify_request(self, pending: "ClarifyRequest") -> None:
        """Push an agent clarify request to all connected desktop/web clients."""
        from flowly.clarify.wire import clarify_to_wire

        event = {
            "type": "event",
            "event": "agent.clarify.requested",
            "data": clarify_to_wire(pending),
        }
        await self._broadcast_clients(event)

    async def broadcast_secret_event(self, event_name: str, data: dict) -> None:
        """A secret request's card to the local clients (and a named agent's host)."""
        await self._broadcast_clients({"type": "event", "event": event_name, "data": data})

    async def broadcast_clarify_closed(
        self,
        clarify_id: str,
        reason: str,
        session_key: str | None,
    ) -> None:
        """Tell clients a clarify stopped waiting (``answered`` / ``timeout``).

        The counterpart of ``broadcast_clarify_request``: a surface that drew a
        prompt needs to retire it when the question is settled elsewhere or
        expires, or the user answers into a prompt nothing is listening to.
        """
        from flowly.clarify.wire import clarify_closed_to_wire

        event = {
            "type": "event",
            "event": "agent.clarify.closed",
            "data": clarify_closed_to_wire(clarify_id, reason, session_key),
        }
        await self._broadcast_clients(event)

    # exec.policy.* (standing approval policy) is served from the shared
    # flowly.channels.feature_rpc surface — dispatched at the top of
    # _ws_dispatch via ``method in feature_rpc.FEATURE_METHODS`` so it lights
    # up over BOTH the direct gateway and the relay with one implementation.

    # --- RPC: audit.* ---

    def _audit_dir(self) -> Path:
        """Return the active profile's audit directory."""
        from flowly.profile import get_flowly_home

        return get_flowly_home() / "audit"

    async def _ws_rpc_audit_list(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """List audit entries with filter + pagination."""
        from flowly.audit.reader import read_entries

        date = params.get("date") or None
        tool = params.get("tool") or None
        status = params.get("status") or None
        search = params.get("search") or None
        try:
            limit = int(params.get("limit", 50))
        except (TypeError, ValueError):
            limit = 50
        try:
            offset = int(params.get("offset", 0))
        except (TypeError, ValueError):
            offset = 0

        result = read_entries(
            self._audit_dir(),
            date=date,
            tool=tool,
            status=status,
            search=search,
            limit=limit,
            offset=offset,
        )
        await self._ws_rpc_reply(ws, rpc_id, result)

    async def _ws_rpc_audit_stats(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """Folder-level stats for the Activity footer."""
        from flowly.audit.reader import get_stats
        from flowly.config.loader import load_config

        stats = get_stats(self._audit_dir())
        try:
            cfg = load_config()
            stats["retention_days"] = cfg.audit.retention_days
            stats["max_size_mb"] = cfg.audit.max_size_mb
            stats["enabled"] = cfg.audit.enabled
        except Exception:
            # Config loading is best-effort here; stats stand on their own.
            pass
        await self._ws_rpc_reply(ws, rpc_id, stats)

    async def _ws_rpc_audit_clear(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """Delete every audit file — confirmation lives in the desktop UI."""
        if not params.get("confirm"):
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "INVALID_REQUEST",
                "Missing confirm=true",
            )
            return

        from flowly.audit.reader import clear_audit_logs

        result = clear_audit_logs(self._audit_dir())
        await self._ws_rpc_reply(ws, rpc_id, result)

    async def broadcast_approval_request(self, pending: "PendingApproval") -> None:
        """Push an exec approval request to all connected desktop/web clients."""
        from flowly.exec.wire import approval_to_wire

        event = {
            "type": "event",
            "event": "exec.approval.requested",
            "data": approval_to_wire(pending),
        }
        await self._broadcast_clients(event)

    async def broadcast_approval_closed(
        self,
        approval_id: str,
        reason: str,
        session_key: str | None,
    ) -> None:
        """Tell clients an approval stopped waiting (decision or ``timeout``).

        The counterpart of ``broadcast_approval_request``, and the exact
        sibling of ``broadcast_clarify_closed``: a surface that drew a card
        needs to retire it when the request is settled elsewhere or expires.
        Without it the stale card's own countdown eventually fires a decision
        against an id the approval manager has already dropped.
        """
        from flowly.exec.wire import approval_closed_to_wire

        event = {
            "type": "event",
            "event": "exec.approval.closed",
            "data": approval_closed_to_wire(approval_id, reason, session_key),
        }
        await self._broadcast_clients(event)

    # --- RPC: commands.list ---

    async def _ws_rpc_commands_list(
        self,
        ws: web.WebSocketResponse,
        rpc_id: str,
        params: dict,
    ) -> None:
        """Catalogue every ``/`` command the user can type in chat.

        Categories, each sorted alphabetically:
          * ``builtin`` — hardcoded handlers in ``agent/loop.py``
            (``/help``, ``/compact``, ``/clear``, ``/new``)
          * ``plugin`` — slash commands registered by plugins via
            ``ctx.register_slash_command(...)``
          * ``bundle`` — user-authored YAML aliases that expand to a
            multi-skill prompt
          * ``skill`` — installed skills invokable as one-turn ``/skill`` prompts

        The desktop composer reads this once per session, caches the
        result, and renders the ``/`` autocomplete dropdown grouped by
        category. Plugin failure (manager not wired, plugin crashed
        during introspection) is non-fatal — the call always returns
        at least the built-ins so the dropdown stays useful.
        """
        from flowly.agent.skill_bundles import build_commands_catalogue

        surface = params.get("surface")
        await self._ws_rpc_reply(
            ws,
            rpc_id,
            build_commands_catalogue(
                surface=surface if isinstance(surface, str) else None,
            ),
        )

    # --- RPC: subagents.list ---

    async def _ws_rpc_board_snapshot(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """Return the board snapshot for the TUI's inline /board view."""
        if self.board_store is None:
            await self._ws_rpc_reply(ws, rpc_id, {"snapshot": None})
            return
        try:
            await self._ws_rpc_reply(ws, rpc_id, {"snapshot": self.board_store.snapshot()})
        except Exception as e:
            await self._ws_rpc_error(ws, rpc_id, "board_error", str(e))

    async def _ws_rpc_board_action(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """Apply a board action from the TUI (/board run|del|done|cancel|add)."""
        result, _status = await self._apply_board_action(params or {})
        if result.get("ok"):
            await self._ws_rpc_reply(ws, rpc_id, result)
        else:
            await self._ws_rpc_error(
                ws, rpc_id, "board_error", result.get("error", "board action failed")
            )

    async def _ws_rpc_subagents_list(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        records = []
        if self.subagent_registry:
            self.subagent_registry._load_from_disk()
            records = self.subagent_registry.all()

        status_filter = params.get("status")
        if status_filter == "running":
            records = [r for r in records if r.ended_at is None]
        elif status_filter == "completed":
            records = [r for r in records if r.outcome == "ok"]
        elif status_filter == "failed":
            records = [r for r in records if r.outcome in ("error", "timeout")]

        import time as _time

        tasks = []
        for r in sorted(records, key=lambda x: x.created_at, reverse=True):
            duration = None
            if r.started_at and r.ended_at:
                duration = round(r.ended_at - r.started_at, 1)
            elif r.started_at:
                duration = round(_time.time() - r.started_at, 1)

            tasks.append(
                {
                    "runId": r.run_id,
                    "label": r.label,
                    "task": r.task,
                    "model": r.model,
                    "status": "running" if r.ended_at is None else (r.outcome or "unknown"),
                    "duration": duration,
                    "createdAt": r.created_at,
                    "endedAt": r.ended_at,
                    "error": r.error,
                    "parentSessionKey": r.parent_session_key,
                }
            )

        await self._ws_rpc_reply(ws, rpc_id, {"tasks": tasks})

    # --- RPC: coaching.* (meeting coach; flowly/coaching/rpc.py) ---

    @property
    def _coaching_sessions_by_client(self) -> dict[str, set[str]]:
        return self._coaching_rpc.owned

    def _coaching_session_id(self, client_id: str, params: dict) -> str:
        return self._coaching_rpc.session_id(client_id, params)

    def _track_coaching_session(self, client_id: str, session_id: str) -> None:
        self._coaching_rpc.track(client_id, session_id)

    def _untrack_coaching_session(self, client_id: str, session_id: str) -> None:
        self._coaching_rpc.untrack(client_id, session_id)

    async def _stop_client_coaching_sessions(self, client_id: str) -> None:
        await self._coaching_rpc.release(client_id)

    async def _send_coaching_event(self, client_id: str, event: str, data: dict) -> None:
        ws = self._ws_clients.get(client_id)
        if ws is None or ws.closed:
            return
        await self._ws_send(ws, {"type": "event", "event": event, "data": data})

    async def _ws_rpc_coaching(
        self, ws: web.WebSocketResponse, client_id: str, rpc_id: str, method: str, params: dict
    ) -> None:
        try:
            result = await self._coaching_rpc.call(client_id, method, params)
        except coaching_rpc.CoachingRpcError as e:
            await self._ws_rpc_error(ws, rpc_id, e.code, e.message)
            return
        await self._ws_rpc_reply(ws, rpc_id, result)

    # --- RPC: sessions.list ---

    async def _ws_rpc_sessions_list(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.sessions:
            await self._ws_rpc_reply(ws, rpc_id, {"sessions": []})
            return

        raw_sessions = self.sessions.list_sessions()
        sessions = []
        for s in raw_sessions:
            key = s.get("key", "")
            # Prefer the auto-generated descriptive title (the SAME one CLI and
            # desktop see); fall back to the key suffix only until the session
            # has been titled after its first exchange.
            title = s.get("title")
            sessions.append(
                {
                    "key": key,
                    "displayName": title or (key.split(":", 1)[-1] if ":" in key else key),
                    "title": title,
                    "createdAt": s.get("created_at"),
                    "updatedAt": s.get("updated_at"),
                    "lastAssistantRunId": s.get("last_assistant_run_id"),
                    "lastAssistantAt": s.get("last_assistant_at"),
                }
            )

        limit = params.get("limit")
        if limit and isinstance(limit, int):
            sessions = sessions[:limit]

        await self._ws_rpc_reply(ws, rpc_id, {"sessions": sessions})

    # --- RPC: sessions.delete ---

    async def _ws_rpc_sessions_delete(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        try:
            result = await self.sessions_delete_result(params)
        except feature_rpc.FeatureRpcError as exc:
            await self._ws_rpc_error(ws, rpc_id, exc.code, exc.message)
            return
        await self._ws_rpc_reply(ws, rpc_id, result)

    async def sessions_delete_result(self, params: dict, *, remote: bool = False) -> dict:
        """A conversation deleted, as ``sessions.delete`` answers it.

        The one deletion for every transport: this gateway's own clients, and
        the Flowly server for a chat the agent keeps itself (a home that keeps
        no chats on the server, server PROTOCOL A11), where ``remote`` allows
        only the apps' own conversations. Raises ``FeatureRpcError``.
        """
        if "key" in params and "sessionKey" in params and params["key"] != params["sessionKey"]:
            raise feature_rpc.FeatureRpcError("INVALID_PARAMS", "Conversation targets do not match.")
        session_key = params.get("sessionKey") or params.get("key", "")
        from flowly.agent_home import is_agent_home
        if is_agent_home(session_key):
            raise feature_rpc.FeatureRpcError("PERSISTENT_CONVERSATION", "Compact this agent's context instead of deleting its conversation.")
        if not isinstance(session_key, str) or not session_key or not self.sessions:
            raise feature_rpc.FeatureRpcError("INVALID_REQUEST", "sessionKey is required")
        if remote:
            from flowly.profile_host_contract import REMOTE_SESSION_PREFIXES

            if not session_key.startswith(REMOTE_SESSION_PREFIXES):
                raise feature_rpc.FeatureRpcError("INVALID_REQUEST", "Only an app's own conversation is deleted from afar.")

        from flowly.agent import inflight

        if inflight.get(session_key) is not None:
            raise feature_rpc.FeatureRpcError("SESSION_BUSY", "Finish or stop the active turn before deleting this session.")

        delete_callback = getattr(self, "on_session_delete", None)
        if delete_callback is not None:
            from flowly.session.manager import SessionBusyError

            try:
                deleted = await delete_callback(session_key)
            except SessionBusyError:
                # A chat may arrive after the fast check above. The owning
                # agent rechecks at the turn-lock boundary, closing that race.
                raise feature_rpc.FeatureRpcError(
                    "SESSION_BUSY", "Finish or stop the active turn before deleting this session.") from None
        else:
            deleted = self.sessions.delete(session_key)
        # Drop the per-session cwd pin too — otherwise a future session
        # that happens to reuse this session_key would inherit the
        # deleted conversation's working directory.
        from flowly.runtime_cwd import clear_session_cwd

        clear_session_cwd(session_key)
        return {"deleted": deleted, "sessionKey": session_key}

    async def _ws_rpc_sessions_model_get(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """Read the model pinned to one local conversation.

        The profile default remains untouched. An empty value means inherit
        the profile's current default model.
        """
        session_key = str(params.get("sessionKey") or "").strip()
        if not session_key or not self.sessions:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "sessionKey is required")
            return
        session = self.sessions.get_or_create(session_key)
        model = str(session.metadata.get("model_override") or "").strip()
        await self._ws_rpc_reply(
            ws,
            rpc_id,
            {"sessionKey": session_key, "model": model or None, "inherited": not bool(model)},
        )

    async def _ws_rpc_sessions_model_set(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        """Atomically pin or clear a conversation-scoped model override."""
        session_key = str(params.get("sessionKey") or "").strip()
        if not session_key or not self.sessions:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "sessionKey is required")
            return
        from flowly.agent import inflight

        if inflight.get(session_key) is not None:
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "SESSION_BUSY",
                "Finish or stop the active turn before changing its model.",
            )
            return
        raw_model = params.get("model")
        if raw_model is not None and not isinstance(raw_model, str):
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "model must be a string or null")
            return
        model = str(raw_model or "").strip()
        if len(model) > 256 or "\x00" in model:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "model is invalid")
            return
        session = self.sessions.get_or_create(session_key)
        if model:
            session.metadata["model_override"] = model
        else:
            session.metadata.pop("model_override", None)
        self.sessions.save(session)
        await self._ws_rpc_reply(
            ws,
            rpc_id,
            {"sessionKey": session_key, "model": model or None, "inherited": not bool(model)},
        )

    # --- RPC: chat.history ---

    async def _ws_rpc_chat_history(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        from flowly.session.history_page import HistoryPageError

        try:
            result = self.chat_history_result(params)
        except feature_rpc.FeatureRpcError as exc:
            await self._ws_rpc_error(ws, rpc_id, exc.code, exc.message)
            return
        except HistoryPageError as exc:
            await self._ws_rpc_error(ws, rpc_id, exc.code, str(exc))
            return
        await self._ws_rpc_reply(ws, rpc_id, result)

    def chat_react_result(self, params: dict) -> dict:
        """The person's reaction on one of the agent's messages, set or taken off (``emoji`` null).

        Kept by the agent (flowly/session/reactions.py) for a chat whose
        reactions no server keeps: a direct gateway's, and a home's that keeps
        no chats on the Flowly server (server PROTOCOL A11). The message is
        named by the id ``chat.history`` gave it. Answers its reactions now and
        its words (what the agent is told the reaction was on).

        ``tell`` (the server's, for a chat it keeps no copy of): the agent
        hears of the reaction from here too (flowly/agent/reaction_notes.py);
        one that starts a turn comes back under ``wake``, for the caller to
        start (``tell_reaction_turn``).
        """
        from flowly.agent.reactions import is_reaction_emoji
        from flowly.session.reactions import set_reaction

        key = params.get("sessionKey")
        message_id = params.get("messageId")
        emoji = params.get("emoji")
        if not isinstance(key, str) or not key or not self.sessions:
            raise feature_rpc.FeatureRpcError("INVALID_PARAMS", "sessionKey is required")
        if not isinstance(message_id, str) or not 0 < len(message_id) <= 200:
            raise feature_rpc.FeatureRpcError("INVALID_PARAMS", "messageId is required")
        if emoji is not None and not is_reaction_emoji(emoji):
            raise feature_rpc.FeatureRpcError("INVALID_PARAMS", "emoji is one emoji, or null")
        tell = params.get("tell", False)
        if type(tell) is not bool:
            raise feature_rpc.FeatureRpcError("INVALID_PARAMS", "tell is a boolean")
        return set_reaction(self.sessions, key, message_id, "user", emoji, tell=tell)

    def chat_card_put_result(self, params: dict) -> dict:
        """A card the Flowly server puts in a chat it keeps no copy of: a template's (flowly/session/cards.py).

        Answers ``{ok, card}``, the card as it is now (null when ``ifPresent``
        and the chat has no such card); the caller tells the chat's apps.
        """
        from flowly.session.cards import TEMPLATE_CARD, put_card, validate_put

        if not self.sessions:
            raise feature_rpc.FeatureRpcError("UNAVAILABLE", "This agent keeps no cards here.")
        key, card_id, fields, if_present = validate_put(params)
        return {"ok": True, "card": put_card(self.sessions, key, card_id, TEMPLATE_CARD, fields, if_present=if_present)}

    def chat_history_result(self, params: dict) -> dict:
        """A conversation's history as ``chat.history`` answers it, a page at a time.

        The one reading of a conversation for every transport: this gateway's
        own clients, and the Flowly server for a home that keeps no chats of
        its own (``FlowlyServerChannel``, chat-storage-choice.md). Read from
        this gateway's own session manager, so a page's cursor holds on the
        next page (rows saved before they had identities get theirs when a
        session is loaded). Raises ``FeatureRpcError`` / ``HistoryPageError``.
        """
        session_key = params.get("sessionKey", "")
        if not session_key or not self.sessions:
            return {"sessionKey": session_key, "messages": []}

        from flowly.session.exchanges import pair_history, pair_id_of

        pair = pair_id_of(session_key)
        if pair is not None:
            # Two agents' conversation (flowly/session/exchanges.py): read only, never a session.
            return {"sessionKey": session_key, "sessionId": session_key,
                    "messages": pair_history(self.sessions, pair), "readOnly": True, "hasMore": False}

        from flowly.session.history_page import history_page
        from flowly.session.history_rows import history_row, project_rows
        from flowly.session.keys import is_subagent_thread

        if is_subagent_thread(session_key):
            # A subagent's conversation lives in its own store and is only
            # read here: nothing is created or cached for it.
            rows, _thread = feature_rpc.subagent_thread_rows(session_key)
            rows, page_info = history_page(rows, session_key, params)
            return {
                "sessionKey": session_key,
                "sessionId": session_key,
                "messages": project_rows([history_row(m) for m in rows]),
                "thinkingLevel": None,
                "modelOverride": None,
                "readOnly": True,
                **page_info,
            }

        session = self.sessions.get_or_create(session_key)
        # Return full messages (not just role/content) for richer UI rendering.
        # We also pass the tool-protocol fields (tool_calls on assistant turns,
        # tool_call_id/name on tool results) so a client with no Firestore — the
        # direct gateway desktop — can RECONSTRUCT the live tool-turn panel from
        # history alone, matching what it saw streaming. The relay reads those
        # from its tool_turns/ subcollection instead; here the session jsonl IS
        # the source of truth.
        #
        # Read the append-only DISPLAY transcript, not session.messages: the
        # latter is the compacted LLM working context (just [summary]+recent
        # after a /compact), which would drop the early turns from the chat UI.
        source_messages = self.sessions.get_full_messages(session_key)
        from flowly.session.history_page import row_identities

        # What a reaction (chat.react) names each row by, as a page names it
        # (``reactId``). Its own field: the whole conversation at once (an
        # older client's read) keeps its rows' ``id`` as they were, where an
        # ``id`` is the sender's own word for its message (iOS matches its
        # bubble to the stored row by it, 2026-11-10).
        full_messages = source_messages
        full_identities = row_identities(full_messages)
        identities = {id(m): identity for m, identity in zip(full_messages, full_identities)}
        source_messages, page_info = history_page(source_messages, session_key, params)
        source_messages = [{**m, "reactId": m.get("id") if page_info else identities.get(id(m)) or m.get("id")}
                           for m in source_messages]

        # Reconstruct attachment previews from the media paths saved on the
        # turn. Images get a small base64 JPEG thumbnail (not the full original
        # — that could be 25 MB) so the desktop shows the same bubble preview
        # it did live, with no Firestore and no bloated history payload. The
        # descriptors persisted with the turn spare re-probing every file (on
        # a host with no ffmpeg a clip's duration could not be learned again).
        def attachments(media_paths: list, media_assets: Any) -> list[dict]:
            return _reply_media_attachments(media_paths, _assets_index(media_assets))

        # ``messages`` is a transport DTO, not provider history. Flatten any
        # deferred-call wrappers here so a reopened Desktop/iOS conversation
        # renders the same effective tool identity it showed while streaming.
        messages = project_rows([history_row(m, attachments=attachments) for m in source_messages])
        # The reactions on them, as the agent keeps them (flowly/session/reactions.py).
        from flowly.session.reactions import read_agent_reactions, read_reactions, with_reactions

        messages = with_reactions(messages, read_reactions(self.sessions, session_key),
                                  read_agent_reactions(self.sessions, session_key))
        from flowly.live_voice.chat_binding import is_chat_key
        from flowly.live_voice.chat_calls import chat_calls, page_bounds, with_calls
        from flowly.session.cards import card_rows, read_cards

        def bounds() -> tuple[float | None, float | None]:
            return page_bounds(full_messages, source_messages, full_identities) if page_info else (None, None)

        if is_chat_key(session_key):
            # Its voice calls, each as one card in its place in time, built from the
            # call's own ledger (flowly/live_voice/chat_calls.py): what the Flowly
            # server stores for a chat it keeps, for every chat the agent keeps.
            calls = chat_calls(self.sessions, session_key)
            if calls:
                lower, upper = bounds()
                messages = with_calls(messages, calls, lower=lower, upper=upper)
        # Its cards (secret requests, template drafts, exchanges with other
        # agents; flowly/session/cards.py), each in its place in time too.
        cards = read_cards(self.sessions, session_key)
        if cards:
            lower, upper = bounds()
            messages = with_calls(messages, card_rows(cards), lower=lower, upper=upper)
        return {
            "sessionKey": session_key,
            "sessionId": session_key,
            "messages": messages,
            "thinkingLevel": session.metadata.get("thinkingLevel"),
            "modelOverride": session.metadata.get("model_override"),
            **page_info,
        }

    # --- RPC: chat.send ---

    @property
    def chat_commands(self):
        from flowly.session.commands import ChatCommandStore

        if getattr(self, "_chat_commands", None) is None:
            sessions = getattr(self, "sessions", None)
            path = (
                sessions.sessions_dir / "chat_commands.sqlite3"
                if isinstance(sessions, SessionManager) else ":memory:"
            )
            self._chat_commands = ChatCommandStore(path)
        return self._chat_commands

    def _from_profile_host(self, ws: Any) -> bool:
        """Whether ``ws`` is this computer's profile host speaking.

        On the default gateway it is the host's private in-process socket. A
        named agent's gateway has no host of its own: the host's frames reach
        it signed (``voiceAuthority``, checked in ``_handle_ws_rpc``), which
        marks that socket ``parent``. Never a client-supplied id.
        """
        if self._profile_host is not None:
            return ws is self._profile_host_socket
        return self.event_recipients.get(ws).parent

    def _workflow_fields_from_host(self, ws: Any, params: dict) -> dict:
        """``chat.send`` params with a workflow step's fields only when the host sent them.

        A step's turn (``turnOrigin: "workflow"`` and ``workflowStep``, from
        flowly/workflows/turns.py) is the profile host's to start. From any
        other caller the step is dropped and the origin is the person's own.
        """
        origin = str(params.get("turnOrigin") or "").strip()
        if "workflowStep" not in params and origin != "workflow":
            return params
        if self._from_profile_host(ws):
            return params
        params = dict(params)
        params.pop("workflowStep", None)
        if origin == "workflow":
            params["turnOrigin"] = "user"
        return params

    async def _ws_rpc_chat_send(
        self,
        ws: web.WebSocketResponse,
        client_id: str,
        rpc_id: str,
        params: dict,
    ) -> None:
        from flowly.session.commands import validate_chat_target

        # Before anything reads them: a step's fields from anyone but the host are not a step.
        params = self._workflow_fields_from_host(ws, params)
        params = group_talk.host_fields_only(params, from_host=self._from_profile_host(ws))
        try:
            validate_chat_target(params)
        except ValueError as exc:
            await self._ws_rpc_error(ws, rpc_id, "TASK_TARGET_CHANGED", str(exc))
            return
        queued = params.get('queueForNextTurn', False)
        if type(queued) is not bool:
            await self._ws_rpc_error(ws, rpc_id, 'INVALID_REQUEST', 'queueForNextTurn must be a boolean')
            return
        if queued and getattr(self.on_chat_message, 'supports_turn_start', False) is not True:
            await self._ws_rpc_error(ws, rpc_id, 'CHAT_QUEUE_UNAVAILABLE', 'This runtime does not support queued chat turns.')
            return
        message = params.get("message", "")
        attachments = params.get("attachments") or []
        # What the app adds that the person did not say (turn_notes): read by
        # the model, never kept as their words. Notes alone make a turn too.
        from flowly.agent.turn_notes import inbound_metadata as notes_inbound_metadata
        try:
            notes_metadata = notes_inbound_metadata(
                params, message if isinstance(message, str) else "", bool(attachments))
        except ValueError as exc:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", str(exc))
            return
        if not message and not attachments and not notes_metadata:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "Empty message")
            return
        message = append_browser_annotation_context(message, attachments)

        session_key = params.get("sessionKey") or f"desktop:{client_id}"
        if isinstance(session_key, str) and session_key.startswith("desktop:voice:"):
            await self._ws_rpc_error(ws, rpc_id, "VOICE_TRANSCRIPT_ONLY", "Resume voice to continue this conversation.")
            return
        # What the agent was still to hear of the person's reactions in this
        # chat goes with this turn (flowly/agent/reaction_notes.py), from
        # whichever device the message comes; dropped once the turn is taken.
        held_ids: list[str] = []
        if self.sessions:
            from flowly.agent.reaction_notes import held_for_turn
            from flowly.agent.turn_notes import TURN_NOTES

            told, held_ids = held_for_turn(self.sessions, session_key, list(notes_metadata.get(TURN_NOTES) or []))
            if held_ids:
                notes_metadata = notes_inbound_metadata({"notes": told}, message, bool(attachments))
        # A message for a conversation whose reply is still running joins that
        # reply (the agent reads it at its next step) instead of a turn queued
        # behind it; a resent one gets its first acceptance (web channel too).
        from flowly.agent.run_steering import SteeringError
        # A message with notes keeps its own turn: joining would pass on only its words.
        try:
            steered = (None if notes_metadata
                       else feature_rpc.steer_running_turn(session_key, params, self.chat_commands.lookup))
        except SteeringError as exc:
            await self._ws_rpc_error(ws, rpc_id, exc.code, str(exc))
            return
        if steered is not None:
            await self._ws_rpc_reply(ws, rpc_id, steered)
            return
        idempotency_key = params.get("idempotencyKey") or str(uuid.uuid4())
        run_id = idempotency_key

        # A chat inherits its persisted model pin. A one-turn override may be
        # supplied by trusted direct clients, but it is deliberately not
        # persisted here — sessions.model.set owns that explicit state change.
        raw_model_override = params.get("modelOverride")
        if raw_model_override is not None and not isinstance(raw_model_override, str):
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "modelOverride must be a string")
            return
        model_override = str(raw_model_override or "").strip()
        if len(model_override) > 256 or "\x00" in model_override:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "modelOverride is invalid")
            return
        if not model_override and self.sessions:
            model_override = str(
                self.sessions.get_or_create(session_key).metadata.get("model_override") or ""
            ).strip()

        # A primary host owns the directory. External clients may suggest
        # mentions, but cannot impersonate another profile or a nested turn.
        # Private host calls preserve the restrictive grant of group/worker
        # turns. A managed child still receives its scope from its controller.
        if self._profile_host is not None:
            from flowly.profile import list_profiles

            params = dict(params)
            params["profileDirectory"] = [profile.name for profile in list_profiles()]
            if ws is not self._profile_host_socket:
                params.pop("profileMessageContext", None)
                params.pop("workflowStep", None)
                params["turnOrigin"] = "user"
        raw_directory = params.get("profileDirectory")
        if raw_directory is None:
            raw_directory = []
        if not isinstance(raw_directory, list) or len(raw_directory) > 64:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "profileDirectory is invalid")
            return
        profile_directory: list[str] = []
        for item in raw_directory:
            candidate = str(item or "").strip()
            if not _valid_profile_id(candidate):
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "profileDirectory contains an invalid id")
                return
            if candidate not in profile_directory:
                profile_directory.append(candidate)

        raw_mentions = params.get("profileMentions")
        if raw_mentions is None:
            raw_mentions = []
        if not isinstance(raw_mentions, list) or len(raw_mentions) > 32:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "profileMentions is invalid")
            return
        profile_mentions: list[str] = []
        for item in raw_mentions:
            candidate = str(item or "").strip()
            if candidate not in profile_directory:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "profileMentions contains an unknown id")
                return
            if candidate not in profile_mentions:
                profile_mentions.append(candidate)

        collaboration_context = params.get("profileMessageContext")
        source_profile = ""
        correlation_id = run_id
        profile_hop = 0
        if collaboration_context is not None:
            if not isinstance(collaboration_context, dict):
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "profileMessageContext is invalid")
                return
            source_profile = str(collaboration_context.get("sourceProfile") or "").strip()
            correlation_id = str(collaboration_context.get("correlationId") or "").strip()
            raw_hop = collaboration_context.get("hop")
            if (
                not _valid_profile_id(source_profile)
                or not correlation_id
                or len(correlation_id) > 128
                or not isinstance(raw_hop, int)
                or isinstance(raw_hop, bool)
                or raw_hop < 1
                or raw_hop > 3
            ):
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "profileMessageContext failed validation")
                return
            profile_hop = raw_hop

        from flowly.profile import current_profile_name, profile_display_names

        current_profile = current_profile_name()
        collaboration_metadata: dict[str, Any] = {
            "profile_current": current_profile,
            "profile_directory": profile_directory,
            # The ids above are what the wire carries and what a target must be
            # addressed by. They are also the one name the user never sees, so
            # send the labels alongside them — otherwise the model is asked to
            # honour "message Friday" while holding a list that says `dqwdqwd`.
            "profile_display_names": profile_display_names(profile_directory),
            "profile_mentions": profile_mentions,
            "profile_correlation_id": correlation_id,
            "profile_hop": profile_hop,
        }
        if source_profile:
            collaboration_metadata["profile_message_source"] = source_profile
        if model_override:
            collaboration_metadata["model_override"] = model_override
        raw_disabled_tools = params.get("disabledTools")
        if raw_disabled_tools is not None:
            if not isinstance(raw_disabled_tools, list) or len(raw_disabled_tools) > 64:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "disabledTools is invalid")
                return
            disabled_tools: list[str] = []
            for value in raw_disabled_tools:
                if not isinstance(value, str):
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "disabledTools is invalid")
                    return
                name = value.strip()
                if not name or len(name) > 128 or "\x00" in name:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "disabledTools is invalid")
                    return
                if name not in disabled_tools:
                    disabled_tools.append(name)
            collaboration_metadata["disabled_tools"] = disabled_tools

        raw_allowed_tools = params.get("allowedTools")
        if raw_allowed_tools is not None:
            if not isinstance(raw_allowed_tools, list) or len(raw_allowed_tools) > 64:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "allowedTools is invalid")
                return
            allowed_tools: list[str] = []
            for value in raw_allowed_tools:
                if not isinstance(value, str):
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "allowedTools is invalid")
                    return
                name = value.strip()
                if not name or len(name) > 128 or "\x00" in name:
                    await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "allowedTools is invalid")
                    return
                if name not in allowed_tools:
                    allowed_tools.append(name)
            collaboration_metadata["allowed_tools"] = allowed_tools
        elif source_profile:
            # Nested profile turns are model-authored input. Older Desktop
            # builds did not send a positive grant, so fail safe with no tools
            # instead of treating absence as unrestricted authority.
            collaboration_metadata["allowed_tools"] = []

        turn_origin = str(params.get("turnOrigin") or "user").strip()
        if turn_origin not in {"user", "profile", "group", "routine", "task", "workflow"}:
            await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "turnOrigin is invalid")
            return
        collaboration_metadata["turn_origin"] = turn_origin
        collaboration_metadata.update(group_talk.turn_metadata(params))
        # A workflow step's facts (flowly/workflows/step_binding.py): only the
        # host gets here with them (``_workflow_fields_from_host``), and only a
        # step's turn binds them; the agent reads them back at its turn.
        if turn_origin == "workflow" and params.get("workflowStep") is not None:
            step_facts = facts_from_wire(params["workflowStep"])
            if step_facts is None:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "workflowStep is invalid")
                return
            collaboration_metadata["workflow_step"] = facts_to_wire(step_facts)
        collaboration_metadata.update(notes_metadata)

        # A request a voice call made (chat-wire-protocol §7.5), marked on the user row.
        if params.get("origin") is not None:
            from flowly.live_voice.chat_binding import runtime_chat_origin
            from flowly.runtime_capabilities import resolve_runtime_capabilities

            try:
                collaboration_metadata["_user_extras"] = runtime_chat_origin(
                    params, session_key, owns_voice=resolve_runtime_capabilities().owns_shared_board)
            except ValueError as exc:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", str(exc))
                return

        # A tapped setup choice carries its meaning as identifiers, validated
        # here for shape and later, inside the turn lock, against the agent's
        # current question. Only the agent's own conversation accepts one.
        if params.get("setupAnswer") is not None:
            from flowly.agent_home import AgentHomeError, is_agent_home, validate_setup_answer

            try:
                if not is_agent_home(session_key):
                    raise AgentHomeError("INVALID_REQUEST", "setupAnswer is only valid in an agent's own conversation")
                collaboration_metadata["setup_answer"] = validate_setup_answer(params["setupAnswer"])
            except AgentHomeError as exc:
                await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", str(exc))
                return

        # Direct gateway runs never inherit the process-global browser
        # selection. The desktop must attach an opaque registration owned by
        # this exact WebSocket; omission is an explicit no-browser run.
        browser_binding, browser_error = self._browser_binding_for_chat(
            client_id, ws, params.get("browserAccess")
        )
        if browser_error is not None:
            await self._ws_rpc_error(
                ws,
                rpc_id,
                browser_error["code"],
                browser_error["message"],
            )
            return

        # Optional per-session runtime cwd (Desktop/TUI may send the
        # project folder the user opened). Pin it before the run so the
        # agent's exec / codex tools resolve to it via session_key. Omit
        # → falls through to FLOWLY_CWD / config / workspace. Invalid →
        # hard error rather than silently running in the wrong place.
        cwd = params.get("cwd")
        if cwd:
            from flowly.runtime_cwd import set_session_cwd

            try:
                set_session_cwd(session_key, cwd)
                logger.debug(f"[GatewayWS] chat.send pinned cwd={cwd} for session={session_key}")
            except ValueError:
                # Defensive: a client may ship a path that doesn't exist
                # on this host (older client without per-kind cwd gating,
                # or a renamed/deleted folder).  Hard-rejecting the chat
                # would lose the user's message; drop the cwd silently
                # and fall through the resolve_runtime_cwd chain
                # (FLOWLY_CWD / config / workspace).
                logger.warning(
                    f"[GatewayWS] chat.send cwd={cwd!r} not a valid "
                    f"directory on this host; ignoring and falling "
                    f"back to workspace (session={session_key})"
                )

        # P4 — opt-in voice mode. iOS push-to-talk sends `voiceMode: true`;
        # everything else omits the field and falls through as text.
        # `.get(..., False)` is strict-validation-free so an old bot
        # ignores this silently (forward compat already verified).
        voice_mode = bool(params.get("voiceMode", False))
        render_capabilities = normalize_render_capabilities(params.get("renderCapabilities"))

        from flowly.session.commands import ChatCommandConflictError

        try:
            created, receipt = self.chat_commands.accept(session_key, run_id, params)
        except (ChatCommandConflictError, ValueError, TypeError) as exc:
            code = "IDEMPOTENCY_CONFLICT" if isinstance(exc, ChatCommandConflictError) else "INVALID_REQUEST"
            await self._ws_rpc_error(ws, rpc_id, code, str(exc))
            return
        if not created:
            self.bind_session_ws(session_key, ws)
            await self._ws_rpc_reply(ws, rpc_id, receipt)
            return

        # Save attachments only for the first accepted command.
        media: list[str] = []
        if attachments:
            try:
                media_dir = get_flowly_home() / "media"
                source = self.chat_commands.control_scope(run_id)
                access = EventAccess(scopes=(source,)) if source is not None else EventAccess(blocked=True)
                with event_access_scope(access):
                    media = _save_attachments(attachments, media_dir)
            except InboundFileError as exc:
                # Never run without a file the person sent: say which one, before the turn.
                self.chat_commands.settle(session_key, run_id, 'error')
                await self._ws_rpc_error(ws, rpc_id, 'CHAT_INPUT_FAILED', str(exc))
                return
            except Exception:
                self.chat_commands.settle(session_key, run_id, 'error')
                logger.exception('Could not prepare attachments for chat run {}', run_id)
                await self._ws_rpc_error(ws, rpc_id, 'CHAT_INPUT_FAILED', 'The attached files could not be prepared. Please try again.')
                return

        if held_ids:
            from flowly.session.reactions import drop_held

            drop_held(self.sessions, session_key, held_ids)

        # This socket now owns the session's live stream until a re-entry on a
        # different socket rebinds it (see chat.inflight in _handle_feature_rpc).
        self.bind_session_ws(session_key, ws)
        if turn_origin == "user" and not source_profile:
            await self._tell_other_views(session_key, ws, run_id, params.get("message"))

        # Build streaming callback that pushes delta events to the session's
        # CURRENT socket (follows the latest viewer on re-entry).
        async def stream_callback(delta: str) -> None:
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "agent",
                    "data": {
                        "runId": run_id,
                        "sessionKey": session_key,
                        "stream": "assistant",
                        "data": {"text": delta},
                        **_stream_seq_field(),
                    },
                },
            )

        # Process in background so we don't block the recv loop.
        task = asyncio.create_task(
            self._run_chat(
                ws,
                client_id,
                session_key,
                message,
                run_id,
                stream_callback,
                media,
                voice_mode,
                browser_binding,
                render_capabilities,
                collaboration_metadata,
            )
        )
        self._active_tasks[run_id] = task

        def finished(completed: asyncio.Task) -> None:
            self._active_tasks.pop(run_id, None)
            if completed.cancelled():
                self.chat_commands.settle(session_key, run_id, 'aborted')
            elif completed.exception() is not None:
                self.chat_commands.settle(session_key, run_id, 'error')

        task.add_done_callback(finished)
        # Schedule before awaiting the socket: losing the ACK must not lose
        # the accepted turn, and a concurrent retry sees the same receipt.
        if getattr(self.on_chat_message, 'supports_turn_start', False) is not True:
            self.chat_commands.settle(session_key, run_id, "running")
        # ``groupTalk`` is this runtime saying it holds the turn to it: one from
        # before it existed would run the turn with every tool the agent has.
        await self._ws_rpc_reply(ws, rpc_id, {
            "runId": run_id, "status": "accepted",
            **({"groupTalk": True} if group_talk.is_talk_turn(collaboration_metadata) else {}),
        })

    async def run_autonomous_turn(
        self,
        session_key: str,
        goal_metadata: dict[str, Any],
    ) -> bool:
        """Run an agent-authored turn exactly like a client's ``chat.send``.

        Reuses :meth:`_run_chat` verbatim, so the turn is indistinguishable
        from a typed one on the wire: normal run id, live deltas, tool-turn
        events, chat.inflight resume, Stop, and one authoritative final event.
        The prompt is resolved inside the agent (from the standing goal) and
        announced through ``on_user_message`` after its guards pass.
        """
        ws = next((target for target in self._session_targets(session_key) if not target.closed), None)
        if ws is None or ws.closed:
            # No client bound to this conversation right now. Report it so the
            # caller can still run the turn through the channel layer instead
            # of silently dropping the goal's work.
            logger.debug("[GatewayWS] no bound socket for autonomous turn on %s", session_key)
            return False
        run_id = str(uuid.uuid4())

        async def stream_callback(delta: str) -> None:
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "agent",
                    "data": {
                        "runId": run_id,
                        # Every other turn's delta names its conversation; a
                        # goal turn's did not, so whoever forwards it (the
                        # profile host to a phone, to the Flowly server) could
                        # not tell which chat it belonged to.
                        "sessionKey": session_key,
                        "stream": "assistant",
                        "data": {"text": delta},
                        **_stream_seq_field(),
                    },
                },
            )

        async def announce_user(text: str) -> None:
            """Publish the agent-authored prompt as this run's user turn."""
            from flowly.agent import inflight

            inflight.begin(session_key, run_id, text)
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "chat",
                    "data": {
                        "state": "user",
                        "runId": run_id,
                        "sessionKey": session_key,
                        "goalRun": True,
                        "message": {
                            "role": "user",
                            "content": [{"type": "text", "text": text}],
                        },
                    },
                },
            )

        self.chat_commands.accept(session_key, run_id, {
            'turnOrigin': 'goal', 'goalId': goal_metadata.get('_goal_continuation_goal_id'),
        })
        started = goal_metadata.pop("on_run_started", None)
        try:
            if started is not None:
                started(run_id)
        except BaseException as exc:
            self.chat_commands.settle(session_key, run_id, 'aborted' if isinstance(exc, asyncio.CancelledError) else 'error')
            raise
        await self._run_chat(
            ws,
            "",
            session_key,
            "",
            run_id,
            stream_callback,
            extra_metadata={**goal_metadata, "on_user_message": announce_user},
        )
        return True

    async def tell_reaction_turn(self, ws: Any, client_id: str, session_key: str, note: str) -> str | None:
        """A reaction that asks the agent to answer, as a turn of its own (flowly/agent/reaction_notes.py).

        Taken as the server's own reaction turn was, a ``chat.send`` with the
        note and no words of the person's (turn_notes), on the socket the
        reaction came over: the same acceptance, streaming and run, with what
        the chat still held told along. Its acknowledgement is this call's,
        never sent. Answers its run id; None when it was not taken.
        """
        run_key = f"reaction-{uuid.uuid4()}"
        self._own_replies[run_key] = None
        try:
            await self._ws_rpc_chat_send(ws, client_id, run_key, {
                "sessionKey": session_key, "message": "", "notes": [note], "idempotencyKey": run_key,
            })
            body = self._own_replies.get(run_key) or {}
        finally:
            self._own_replies.pop(run_key, None)
        result = body.get("result")
        if isinstance(result, dict) and isinstance(result.get("runId"), str):
            return result["runId"]
        error = body.get("error") if isinstance(body.get("error"), dict) else {}
        logger.warning("[GatewayWS] reaction turn not taken ({})", error.get("code", "NO_REPLY"))
        return None

    def _own_reply(self, rpc_id: str, body: dict[str, Any]) -> bool:
        """A reply to a call this gateway made of itself (``tell_reaction_turn``): kept, never sent."""
        own = getattr(self, "_own_replies", None)  # absent on a gateway a test built bare
        if not own or rpc_id not in own:
            return False
        own[rpc_id] = body
        return True

    async def run_report_turn(self, session_key: str, notice: dict[str, Any]) -> bool:
        """Run a subagent's report as its conversation's own streamed turn.

        Nobody typed it, so it starts like a goal's next turn: a fresh run id,
        a command record (``turnOrigin: "subagent"``) and this runner, so it
        streams, shows its tool steps, resumes on re-entry and stops like a
        typed turn. The notice itself stays hidden: no user row, no in-flight
        user text. Returns False when no client watches the conversation, so
        the caller delivers it over the bus instead. The turn runs in its own
        task (like ``chat.send``): the caller is a subagent's completion and
        must not wait for the conversation's turn lock.
        """
        from flowly.agent.report_turn import REPORT_TURN, REPORT_TURN_ORIGIN, report_notice

        ws = next((target for target in self._session_targets(session_key) if not target.closed), None)
        if ws is None or self.on_chat_message is None:
            return False
        if getattr(self.on_chat_message, 'supports_turn_start', False) is not True:
            # A host without the turn boundary (or the turn markers) would run
            # the notice as a visible owner message. The bus serves it instead.
            return False
        content = str(notice.get("content") or "")
        run_id = str(uuid.uuid4())

        async def stream_callback(delta: str) -> None:
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "agent",
                    "data": {
                        "runId": run_id,
                        "sessionKey": session_key,
                        "turnOrigin": REPORT_TURN_ORIGIN,
                        "stream": "assistant",
                        "data": {"text": delta},
                        **_stream_seq_field(),
                    },
                },
            )

        self.chat_commands.accept(session_key, run_id, {"turnOrigin": REPORT_TURN_ORIGIN})
        task = asyncio.create_task(self._run_chat(
            ws,
            "",
            session_key,
            content,
            run_id,
            stream_callback,
            extra_metadata={
                REPORT_TURN: report_notice(
                    str(notice.get("sender_id") or "subagent"),
                    str(notice.get("chat_id") or session_key),
                ),
                "turn_origin": REPORT_TURN_ORIGIN,
            },
        ))
        self._active_tasks[run_id] = task

        def finished(completed: asyncio.Task) -> None:
            self._active_tasks.pop(run_id, None)
            if completed.cancelled():
                self.chat_commands.settle(session_key, run_id, 'aborted')
            elif completed.exception() is not None:
                self.chat_commands.settle(session_key, run_id, 'error')

        task.add_done_callback(finished)
        return True

    async def run_agent_introduction(self, run_id: str, prompt: str) -> bool:
        """Run a named agent's first message as an ordinary streamed turn.

        Same runner as ``chat.send`` (streaming, tool events, chat.inflight
        re-entry, Stop, final event), started by the server instead of a client.
        The trigger is hidden, only the introduction tool is granted, and the
        agent settles the introduction inside its turn lock. Returns False when
        nobody is watching the conversation."""
        from flowly.agent_home import AGENT_INTRODUCTION, HOME_SESSION

        ws = next((target for target in self._session_targets(HOME_SESSION) if not target.closed), None)
        if ws is None or self.on_chat_message is None:
            return False

        async def stream_callback(delta: str) -> None:
            await self._session_send(
                HOME_SESSION,
                ws,
                {
                    "type": "event",
                    "event": "agent",
                    "data": {
                        "runId": run_id,
                        "sessionKey": HOME_SESSION,
                        "stream": "assistant",
                        "data": {"text": delta},
                        **_stream_seq_field(),
                    },
                },
            )

        self.chat_commands.accept(HOME_SESSION, run_id, {"turnOrigin": "agent_introduction"})
        await self._run_chat(
            ws,
            "",
            HOME_SESSION,
            prompt,
            run_id,
            stream_callback,
            extra_metadata={
                AGENT_INTRODUCTION: True,
                "turn_origin": "user",
                "allowed_tools": ["agent_setup_ask"],
            },
        )
        return True

    async def _run_chat(
        self,
        ws: web.WebSocketResponse,
        client_id: str,
        session_key: str,
        message: str,
        run_id: str,
        stream_callback: Callable[[str], Awaitable[None]],
        media: list[str] | None = None,
        voice_mode: bool = False,
        browser_binding: _BrowserRunBinding | None = None,
        render_capabilities: tuple[str, ...] = (),
        extra_metadata: dict[str, Any] | None = None,
    ) -> None:
        """Execute the chat and send final/error events.

        ``extra_metadata`` carries turn markers the transport itself does not
        interpret (a standing goal's continuation identity, the callback that
        announces an agent-authored prompt). Passing them here is what lets an
        autonomous turn reuse this exact runner — same run identity, streaming,
        tool events, in-flight registration, abort and final delivery — instead
        of growing a second delivery path that drifts from this one."""
        run_started_at = asyncio.get_running_loop().time()
        accumulated_text = ""

        # Track the in-flight stream so a client that leaves and re-enters
        # mid-run can fetch the partial via the chat.inflight RPC.
        from flowly.agent import inflight

        supports_turn_start = getattr(self.on_chat_message, 'supports_turn_start', False) is True
        turn_started = False

        # An introduction's trigger is app-authored and hidden; a client that
        # re-enters mid-stream must restore only the agent's words.
        from flowly.agent_home import AGENT_INTRODUCTION

        from flowly.agent.report_turn import REPORT_TURN, report_turn_fields, turn_started_event

        # A subagent's report is the agent's own turn: its notice is hidden,
        # every event says whose run it is, and it opens with run_started.
        from flowly.agent.turn_notes import is_notes_only

        report_turn = bool((extra_metadata or {}).get(REPORT_TURN))
        # A turn of the app's notes alone is the app's prompt, like an introduction.
        hidden_prompt = (bool((extra_metadata or {}).get(AGENT_INTRODUCTION)) or report_turn
                         or is_notes_only(extra_metadata or {}))
        turn_fields = report_turn_fields(session_key) if report_turn else {}

        async def on_turn_started(text: str) -> None:
            nonlocal turn_started
            self.chat_commands.settle(session_key, run_id, 'running')
            inflight.begin(session_key, run_id, "" if hidden_prompt else text,
                           goal_run=bool((extra_metadata or {}).get('goal_run')),
                           turn_origin=turn_fields.get("turnOrigin"))
            turn_started = True
            await self._session_send(
                session_key, ws,
                {"type": "event", "event": "chat", "data": turn_started_event(
                    run_id, session_key, report_turn=report_turn, hidden_prompt=hidden_prompt)},
            )

        if supports_turn_start:
            extra_metadata = {**(extra_metadata or {}), '_on_turn_started': on_turn_started}
        else:
            inflight.begin(session_key, run_id, "" if hidden_prompt else message)

        # Wrap the stream callback to accumulate full text for the final event.
        async def tracking_callback(delta: str) -> None:
            nonlocal accumulated_text
            accumulated_text += delta
            # The delta's place in its run, read by the stream callback (inflight.stream_seq_field).
            token = inflight._stream_seq.set(inflight.append(session_key, run_id, delta))
            try:
                await stream_callback(delta)
            finally:
                inflight._stream_seq.reset(token)

        # Live per-iteration tool-turn events. The agent loop emits one of these
        # after each assistant_with_tool_calls / tool_result; we forward it as a
        # ``state:"iteration_step"`` chat event — the SAME shape the relay sends
        # — so the desktop's tool-turn panel populates live over the direct
        # gateway. We stamp the gateway's own ``run_id`` (the one the client
        # tracks) so the client accepts the events regardless of any internal
        # run id the loop used.
        async def iteration_callback(event: dict) -> None:
            if event.get("state") == "tool_progress":
                wrapped = {**event, "runId": run_id, **turn_fields}
                # The loop records it first when its run id is this one (and the seq rides along).
                seq = inflight.append_tool_progress(session_key, run_id, wrapped)
                if seq:
                    wrapped["seq"] = seq
                await self._session_send(
                    session_key, ws, {"type": "event", "event": "chat", "data": wrapped}
                )
                return
            wrapped = {**event, "state": "iteration_step", "runId": run_id, **turn_fields}
            # Persist the tool-turn event so a client that re-enters mid-stream
            # can rebuild the live tool-call panel (chat.inflight returns these),
            # not just the assistant text. Store BEFORE the send so a dropped
            # socket doesn't lose it.
            seq = inflight.append_iteration(session_key, run_id, wrapped)
            if seq:
                wrapped["seq"] = seq
            await self._session_send(
                session_key, ws, {"type": "event", "event": "chat", "data": wrapped}
            )

        binding_token = _BROWSER_RUN_BINDING.set(browser_binding)
        profile_binding = None
        profile_binding_token = _PROFILE_RUN_BINDING.set(None)
        try:
            host = getattr(self, "_profile_host", None)
            if host is not None:
                profile_binding = host.collaboration_binding(
                    "default", session_key, run_id,
                    correlation_id=str((extra_metadata or {}).get("profile_correlation_id") or run_id),
                    hop=int((extra_metadata or {}).get("profile_hop") or 0),
                    turn_origin=str((extra_metadata or {}).get("turn_origin") or "user"),
                )
            elif client_id:
                profile_binding = _ProfileRunBinding(
                    client_id=client_id,
                    session_key=session_key,
                    current_profile=str((extra_metadata or {}).get("profile_current") or "default"),
                    available_profiles=tuple(
                        str(value)
                        for value in ((extra_metadata or {}).get("profile_directory") or [])
                        if isinstance(value, str)
                    ),
                    correlation_id=str((extra_metadata or {}).get("profile_correlation_id") or run_id),
                    hop=int((extra_metadata or {}).get("profile_hop") or 0),
                    turn_origin=str((extra_metadata or {}).get("turn_origin") or "user"),
                    run_id=run_id,
                )
            if profile_binding is not None:
                extra_metadata = {**(extra_metadata or {}), **profile_binding.metadata()}
            _PROFILE_RUN_BINDING.set(profile_binding)
            assert self.on_chat_message is not None
            call_args = (
                session_key,
                message,
                run_id,
                tracking_callback,
                media or [],
                voice_mode,
                iteration_callback,
                render_capabilities,
            )
            # The extra-metadata parameter is additive: only an autonomous
            # turn supplies it, and a host wired with the older signature
            # still serves every client turn. Binding is attempted before the
            # await so this can only ever catch an arity mismatch, never a
            # TypeError raised inside the callback itself.
            if extra_metadata:
                try:
                    pending = self.on_chat_message(*call_args, extra_metadata)
                except TypeError:
                    if extra_metadata.get("group_talk"):
                        # Without them it would be a turn with every tool the agent has.
                        raise
                    logger.debug(
                        "[GatewayWS] chat host predates autonomous turns; "
                        "running %s without turn markers",
                        session_key,
                    )
                    pending = self.on_chat_message(*call_args)
            else:
                pending = self.on_chat_message(*call_args)
            result = await pending
            if supports_turn_start and not turn_started:
                if (extra_metadata or {}).get('_goal_continuation_goal_id') or report_turn:
                    # (A report whose results were already taken in a turn
                    # ends here too: nothing was announced, nothing to say.)
                    # A superseded autonomous prompt was rejected inside the
                    # turn lock. It never owned the stream and has no reply.
                    self.chat_commands.settle(session_key, run_id, 'aborted')
                    return
                raise RuntimeError('The chat host did not acknowledge the turn boundary.')
            # Back-compat: older callbacks returned bare text. Detect the
            # tuple form and fall back to ``{}`` metadata otherwise so
            # any third-party gateway wiring keeps working.
            if isinstance(result, tuple):
                response, metadata = result
            else:
                response, metadata = result, {}
            usage = (metadata or {}).get("usage") or {}
            # What every model call of the turn spent, a failed or stopped
            # turn's included; ``usage`` is the last call's, for the context meter.
            spent = (metadata or {}).get("spent") or {}
            spent_wire = {"spentUsage": spent} if isinstance(spent, dict) and any(spent.values()) else {}
            model = (metadata or {}).get("model") or ""
            provider_error = (metadata or {}).get("error") or None
            context_wire: dict[str, Any] = {}
            context_tokens = (metadata or {}).get("contextTokens")
            if isinstance(context_tokens, int) and context_tokens > 0:
                context_wire["contextTokens"] = context_tokens
            context_window = (metadata or {}).get("contextWindow")
            if isinstance(context_window, int) and context_window > 0:
                context_wire["contextWindow"] = context_window
            context_stale = (metadata or {}).get("contextTokensStale")
            if isinstance(context_stale, bool):
                context_wire["contextTokensStale"] = context_stale
            context_source = (metadata or {}).get("contextTokensSource")
            if context_source in {
                "provider_usage",
                "last_provider_usage",
                "unavailable",
            }:
                context_wire["contextTokensSource"] = context_source
            context_measured_at = (metadata or {}).get("contextTokensMeasuredAt")
            if isinstance(context_measured_at, str) and context_measured_at:
                context_wire["contextTokensMeasuredAt"] = context_measured_at

            # Agent/provider failures are expected product states, not gateway
            # crashes. Emit the native error event with stable machine fields
            # and safe copy; never place a wrapped SDK payload on the wire.
            if isinstance(provider_error, dict):
                self.chat_commands.settle(session_key, run_id, "error")
                await self._session_send(
                    session_key,
                    ws,
                    {
                        "type": "event",
                        "event": "chat",
                        "data": {
                            "state": "error",
                            "runId": run_id,
                            "sessionKey": session_key,
                            "model": model,
                            "errorCode": str(
                                provider_error.get("code") or "MODEL_PROVIDER_UNAVAILABLE"
                            ),
                            "errorTitle": str(
                                provider_error.get("title") or "The model couldn't respond"
                            ),
                            "errorMessage": str(provider_error.get("message") or response),
                            "retryable": bool(provider_error.get("retryable", False)),
                            **spent_wire,
                            **context_wire,
                            **turn_fields,
                        },
                    },
                )
                await self._notify_chat_delivered(session_key, response, metadata or {})
                return

            # Send final chat event. ``usage`` rides inside ``message`` so
            # the existing TUI client parser (which already looks at
            # ``msg.usage``) sees it without any wire-format change.
            # ``model`` is included at the top level so future clients
            # can size their context-window indicator from the *actual*
            # model the turn ran on (which may differ from the user's
            # pick after fallback/rotation).
            # Reply media (image_generate / screenshot) → attachments built by
            # ``_reply_media_attachments`` — the SAME shape the chat.history RPC
            # emits, so a live reply and a reopened chat render media identically.
            # This is what makes generated media show in the reply over a remote
            # gateway (iOS / desktop direct WS); without it the final event is
            # text-only and the image is lost.
            final_message = {
                "role": "assistant",
                "content": [{"type": "text", "text": response}],
                "usage": usage,
            }
            reply_media = (metadata or {}).get("media") or []
            if reply_media:
                atts = _reply_media_attachments(
                    reply_media, _assets_index((metadata or {}).get(ASSETS_META_KEY))
                )
                if atts:
                    final_message["attachments"] = atts
            # Goals the turn started tracking or finished: a card under the
            # reply, the same shape chat.history returns (flowly/objectives/cards.py).
            goal_cards = (metadata or {}).get("goalCards")
            if isinstance(goal_cards, list) and goal_cards:
                final_message["goalCards"] = goal_cards

            final_data: dict[str, Any] = {
                "state": "final",
                "runId": run_id,
                "sessionKey": session_key,
                "model": model,
                "completedAt": datetime.now(timezone.utc).isoformat(),
                "message": final_message,
                **spent_wire,
                **context_wire,
                **turn_fields,
            }
            goal_snapshot = (metadata or {}).get("goal")
            if isinstance(goal_snapshot, dict):
                final_data["goal"] = goal_snapshot
            # Context-window occupancy + ceiling, both already normalized for
            # the active provider by the agent loop. Sent as separate fields
            # (not inside ``usage``) because ``usage`` is the raw provider
            # dialect and clients must not have to guess which one it is.
            # Omitted when unknown so a client's own fallback still runs.
            if (metadata or {}).get("aborted") is True:
                final_data["aborted"] = True
            metadata_duration = (metadata or {}).get("duration_ms")
            if isinstance(metadata_duration, (int, float)) and not isinstance(
                metadata_duration, bool
            ):
                final_data["durationMs"] = max(0, int(metadata_duration))
            else:
                final_data["durationMs"] = max(
                    0,
                    int((asyncio.get_running_loop().time() - run_started_at) * 1000),
                )

            self.chat_commands.settle(
                session_key, run_id,
                "aborted" if final_data.get("aborted") else
                "error" if isinstance((metadata or {}).get("error"), dict) else "completed",
            )
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "chat",
                    "data": final_data,
                },
            )
            if isinstance(goal_snapshot, dict):
                await self.broadcast_goal_updated(
                    session_key,
                    goal_snapshot,
                    fallback_ws=ws,
                )
            await self._notify_chat_delivered(session_key, response, metadata or {})
            if not final_data.get("aborted") and (response or not report_turn):
                self._schedule_offline_chat_push(
                    session_key,
                    response,
                    run_id=run_id,
                    completed_at=final_data["completedAt"],
                )
        except asyncio.CancelledError:
            self.chat_commands.settle(session_key, run_id, "aborted")
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "chat",
                    "data": {"state": "aborted", "runId": run_id, "sessionKey": session_key, **turn_fields},
                },
            )
        except Exception as e:
            # Unexpected exceptions are logged with their native detail for
            # operators, but the gateway wire contract never exposes reprs,
            # SDK payloads, filesystem paths, or provider internals.
            logger.exception(f"[WS] chat.send run {run_id} failed: {e}")
            self.chat_commands.settle(session_key, run_id, "error")
            await self._session_send(
                session_key,
                ws,
                {
                    "type": "event",
                    "event": "chat",
                    "data": {
                        "state": "error",
                        "runId": run_id,
                        "sessionKey": session_key,
                        "errorCode": "AGENT_INTERNAL_ERROR",
                        "errorTitle": "The agent hit an unexpected error",
                        "errorMessage": "Try again. If this continues, restart the bot.",
                        "retryable": True,
                        **turn_fields,
                    },
                },
            )
        finally:
            if profile_binding is not None:
                profile_binding.close()
            _PROFILE_RUN_BINDING.reset(profile_binding_token)
            _BROWSER_RUN_BINDING.reset(binding_token)
            # Run settled (final / aborted / error) — the partial is no
            # longer needed; the final message carries the full text.
            inflight.finish(session_key, run_id)

    # --- RPC: chat.abort ---

    async def _ws_rpc_chat_abort(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        from flowly.session.commands import validate_command_control
        # Stop with no run named stops whatever runs in the conversation.
        target = feature_rpc.abort_target(params)
        if target is None:
            await self._ws_rpc_reply(ws, rpc_id, {"ok": True, "cancelled": False, "hadActiveRun": False})
            return
        # A Stop that named no run is told which one it stopped.
        found = {} if target is params else {"runId": target["runId"]}
        params = target
        try:
            validate_command_control(self.chat_commands, params)
        except ValueError as exc:
            await self._ws_rpc_error(ws, rpc_id, 'TASK_TARGET_CHANGED', str(exc))
            return
        run_id = params.get("runId", "")
        from flowly.session.control_access import run_control_guard

        with run_control_guard(self.chat_commands, params, sessions_dir=self.sessions.sessions_dir if self.sessions else None):
            cancelled = self._abort_chat_run(run_id)
        await self._ws_rpc_reply(ws, rpc_id, {"ok": True, "cancelled": cancelled,
                                              **({"hadActiveRun": cancelled, **found} if found else {})})

    def _abort_chat_run(self, run_id: str) -> bool:
        """Synchronous mutation while the actual session owner is locked."""
        cancelled = False
        abort_callback = getattr(self, "on_chat_abort", None)
        if abort_callback is not None:
            try:
                cancelled = bool(abort_callback(run_id))
            except Exception as error:
                if feature_rpc.has_voice_account():
                    logger.error('[GatewayWS] account chat.abort failed ({})', type(error).__name__)
                else:
                    logger.exception(f"[GatewayWS] chat.abort callback failed run_id={run_id}")
        else:
            # Backward compatibility for embedders that provide a chat
            # callback but have not wired the cooperative abort callback yet.
            task = self._active_tasks.get(run_id)
            if task and not task.done():
                task.cancel()
                cancelled = True
        return cancelled

    async def _ws_rpc_runtime_stop(
        self,
        ws: web.WebSocketResponse,
        rpc_id: str,
        params: Any,
    ) -> None:
        """Stop this exact managed profile runtime after acknowledging safely.

        The caller already authenticated with the per-runtime bearer token.
        Requiring the lease instance id adds compare-and-stop semantics: a
        stale manager cannot reconnect to a replacement and stop the wrong
        process.  Active turns fail closed; profile mutations must never cut a
        live response in half merely to acquire lifecycle ownership.
        """
        callback = self._managed_runtime_stop
        instance_id = self._managed_runtime_instance_id
        if callback is None or not instance_id:
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "RUNTIME_CONTROL_UNAVAILABLE",
                "This gateway is not a managed bot runtime.",
            )
            return
        if not isinstance(params, dict):
            await self._ws_rpc_error(
                ws, rpc_id, "INVALID_PARAMS", "Managed runtime stop parameters are invalid."
            )
            return
        expected = params.get("instanceId")
        if not isinstance(expected, str) or not secrets.compare_digest(expected, instance_id):
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "RUNTIME_INSTANCE_CHANGED",
                "The bot runtime changed before it could be stopped. Refresh and try again.",
                retryable=True,
            )
            return
        reason = params.get("reason", "user")
        if (
            not isinstance(reason, str)
            or not reason
            or len(reason) > 64
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in reason)
        ):
            await self._ws_rpc_error(
                ws, rpc_id, "INVALID_PARAMS", "Managed runtime stop reason is invalid."
            )
            return
        active = [task for task in self._active_tasks.values() if not task.done()]
        if active:
            await self._ws_rpc_error(
                ws,
                rpc_id,
                "RUNTIME_BUSY",
                "Finish or stop the active turn before changing this bot.",
                retryable=True,
            )
            return
        if self._managed_runtime_stopping:
            await self._ws_rpc_reply(
                ws,
                rpc_id,
                {"ok": True, "stopping": True, "instanceId": instance_id},
            )
            return

        self._managed_runtime_stopping = True
        await self._ws_rpc_reply(
            ws,
            rpc_id,
            {"ok": True, "stopping": True, "instanceId": instance_id},
        )

        # Yield once after the awaited WS send so the transport can flush the
        # acknowledgement before shutdown closes every client.  Keep this in
        # the request task instead of spawning an untracked shutdown task: the
        # callback is synchronous/non-blocking and must not be lost if the
        # server begins cancelling background work immediately afterwards.
        await asyncio.sleep(0)
        callback()

    # ------------------------------------------------------------------
    # RPC: chat.compact / chat.clear
    # ------------------------------------------------------------------

    async def _ws_rpc_chat_callback_error(self, ws, rpc_id: str, method: str, error: Exception) -> None:
        if feature_rpc.has_voice_account():
            logger.error('[WS] account RPC {} failed ({})', method, type(error).__name__)
            message = 'The request could not be completed.'
        else:
            logger.error('[WS] {} error: {}', method, error)
            message = str(error)
        await self._ws_rpc_error(ws, rpc_id, 'INTERNAL', message)

    async def _ws_rpc_chat_compact(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.on_compact:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Compaction not available")
        session_key = params.get("sessionKey", "desktop:default")
        instructions = params.get("instructions")
        try:
            result = await self.on_compact(session_key, instructions)
            await self._ws_rpc_reply(ws, rpc_id, result)
        except Exception as e:
            await self._ws_rpc_chat_callback_error(ws, rpc_id, 'chat.compact', e)

    async def _ws_rpc_chat_clear(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        from flowly.agent_home import is_agent_home
        if is_agent_home(params.get("sessionKey", "")):
            await self._ws_rpc_chat_compact(ws, rpc_id, params)
            return
        if not self.on_clear:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Clear not available")
        session_key = params.get("sessionKey", "desktop:default")
        try:
            result = await self.on_clear(session_key)
            await self._ws_rpc_reply(ws, rpc_id, result)
        except Exception as e:
            await self._ws_rpc_chat_callback_error(ws, rpc_id, 'chat.clear', e)

    async def _ws_rpc_chat_retry(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.on_retry:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Retry not available")
        session_key = params.get("sessionKey", "desktop:default")
        try:
            result = await self.on_retry(session_key)
            await self._ws_rpc_reply(ws, rpc_id, result)
        except Exception as e:
            await self._ws_rpc_chat_callback_error(ws, rpc_id, 'chat.retry', e)

    async def _ws_rpc_chat_undo(self, ws: web.WebSocketResponse, rpc_id: str, params: dict) -> None:
        if not self.on_undo:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Undo not available")
        session_key = params.get("sessionKey", "desktop:default")
        try:
            result = await self.on_undo(session_key)
            await self._ws_rpc_reply(ws, rpc_id, result)
        except Exception as e:
            await self._ws_rpc_chat_callback_error(ws, rpc_id, 'chat.undo', e)

    # ------------------------------------------------------------------
    # WebSocket helpers
    # ------------------------------------------------------------------

    @property
    def event_recipients(self) -> EventRecipients:
        if getattr(self, '_event_recipients', None) is None:
            self._event_recipients = EventRecipients()
        return self._event_recipients

    def _scoped_event(self, payload: dict, *, session_key: str | None = None) -> ScopedEvent:
        from dataclasses import replace

        from flowly.session.ownership import SessionAccessError

        if isinstance(payload, ScopedEvent):
            return payload
        access = current_event_access()
        name = str(payload.get('event') or '')
        data = payload.get('data')
        data = data if isinstance(data, dict) else {}
        directory = self.sessions.sessions_dir if getattr(self, 'sessions', None) is not None else None
        profile = None
        if name == 'profile.event':
            profile = data.get('profile')
            inner = data.get('data')
            data = inner if isinstance(inner, dict) else {}
            if profile and profile != 'default' and access is None:
                try:
                    from flowly.profile import describe_profile

                    directory = describe_profile(profile).path / 'sessions'
                except (FileNotFoundError, ValueError):
                    access = EventAccess(blocked=True)
        key = data.get('sessionKey') or data.get('session_key') or session_key
        if session_key and key != session_key:
            access = EventAccess(blocked=True)
        if access is None:
            try:
                if name.startswith('artifact.'):
                    store = getattr(self, 'artifact_store', None)
                    scope = store.control_scope(data.get('id')) if store is not None else None
                    access = EventAccess(scopes=(scope,)) if scope is not None else EventAccess(blocked=True)
                else:
                    run_id = data.get('runId')
                    scopes = []
                    if run_id and profile in (None, 'default'):
                        from flowly.agent import inflight

                        accepted = self.chat_commands.control_scope(run_id, sessions_dir=directory)
                        live = inflight.control_scope(run_id)
                        scopes = [scope for scope in (accepted, live) if scope is not None]
                    if scopes:
                        if (any(key and scope.key != key for scope in scopes)
                                or any(scope.key != scopes[0].key or scope.owner != scopes[0].owner for scope in scopes)):
                            access = EventAccess(blocked=True)
                        else:
                            access = EventAccess(scopes=tuple(scopes))
                    else:
                        access = EventAccess.capture(key, sessions_dir=directory)
            except (SessionAccessError, OSError, ValueError):
                access = EventAccess(blocked=True)
        if name in {'exec.approval.closed', 'agent.clarify.closed', 'artifact.deleted'}:
            # An ID-only retirement still belongs to the original owner after
            # deletion. It must never be adopted by the new canonical owner.
            access = replace(access, canonical=False)
        return ScopedEvent(payload, access)

    async def _broadcast_clients(self, data: dict) -> None:
        event = self._scoped_event(data) if data.get('type') == 'event' else data
        for ws in list(self._ws_clients.values()):
            await self._ws_send(ws, event)

    async def _ws_send(self, ws: web.WebSocketResponse, data: dict) -> None:
        """Serialize delivery with account changes and check each recipient."""
        from flowly.live_voice.authority import current_request_owner

        state = self.event_recipients.get(ws)
        try:
            internal = getattr(self, '_profile_host_socket', None)
            if internal is not None and ws is internal:
                if ws.closed:
                    return
                # This callback may synchronously make another primary RPC.
                # It has no account lease and must not hold a socket send lock.
                if data.get('type') == 'event':
                    data = self._scoped_event(data)
                    with event_access_scope(data.access):
                        await ws.send_json(data)
                else:
                    await ws.send_json(data)
                return
            async with state.lock:
                if ws.closed or state.retired:
                    return
                parent = state.parent
                if data.get('type') == 'event':
                    data = self._scoped_event(data)
                    if parent:
                        from flowly.live_voice.authority import VoiceAuthorityError
                        from flowly.live_voice.event_transport import sign_profile_event
                        from flowly.profile import get_flowly_home

                        authority = self._voice_parent_authority
                        directory = self.sessions.sessions_dir if self.sessions is not None else get_flowly_home() / 'sessions'
                        try:
                            frame = sign_profile_event(authority.key, authority.instance_id, data, data.access, sessions_dir=directory)
                        except VoiceAuthorityError:
                            return
                        await asyncio.wait_for(ws.send_json(frame), timeout=getattr(self, '_event_send_timeout', 5.0))
                        return
                    if not data.access.permits(self.event_recipients.owner(state)):
                        return
                elif not parent:
                    owner = current_request_owner()
                    if owner is not None and owner.uid is not None and owner != self.event_recipients.owner(state):
                        if data.get('type') != 'rpc':
                            return
                        data = {'type': 'rpc', 'id': data.get('id', ''), 'error': {
                            'code': 'VOICE_AUTH_REQUIRED', 'message': 'The account connection changed or expired.'}}
                await asyncio.wait_for(ws.send_json(data), timeout=getattr(self, '_event_send_timeout', 5.0))
        except asyncio.TimeoutError:
            self.event_recipients.retire(ws)
            close = getattr(ws, 'close', None)
            if close is not None:
                try:
                    await asyncio.wait_for(close(), timeout=1.0)
                except (asyncio.TimeoutError, ConnectionResetError, RuntimeError):
                    pass
        except (ConnectionResetError, RuntimeError):
            pass

    async def _session_send(
        self,
        session_key: str,
        fallback_ws: web.WebSocketResponse,
        data: dict,
    ) -> None:
        """Send to every open socket bound to the session (``_session_targets``).

        A client that re-entered mid-stream on a fresh socket (chat.inflight)
        keeps receiving forward events, and so does every other view of the
        chat still open: the same chat on another device, or a voice call bound
        to it beside the chat view. Falls back to the originating socket when
        nothing is bound. ``_ws_send`` checks each recipient's authority and
        no-ops on a closed socket."""
        payload = self._scoped_event(data, session_key=session_key)
        targets = self._session_targets(session_key, fallback_ws)
        await asyncio.gather(*(self._ws_send(target, payload) for target in targets))

    async def _tell_other_views(self, session_key: str, sender: Any, run_id: str, text: Any) -> None:
        """A person's message, to every other open view of an app's chat at once.

        Each view hears the reply as it streams; the person's words were the
        sender's alone, so another view showed the reply under no question
        until it read the history again. Told as the run's ``user`` state (the
        shape an agent-authored prompt has), before any of the reply. The
        sender shows it already. The profile host keeps the log of what it
        carried itself: a message it did not carry is not its to keep.
        """
        from flowly.live_voice.chat_binding import is_chat_key

        if not isinstance(text, str) or not text.strip() or not is_chat_key(session_key):
            return
        host = getattr(self, "_profile_host_socket", None)
        others = [socket for socket in self._session_targets(session_key)
                  if socket is not sender and socket is not host and not getattr(socket, "closed", False)]
        if not others:
            return
        payload = self._scoped_event({
            "type": "event",
            "event": "chat",
            "data": {
                "state": "user",
                "runId": run_id,
                "sessionKey": session_key,
                "message": {"role": "user", "content": [{"type": "text", "text": text}]},
            },
        }, session_key=session_key)
        await asyncio.gather(*(self._ws_send(socket, payload) for socket in others))

    def _session_targets(self, session_key: str, fallback_ws=None) -> list:
        from flowly.agent_home import is_agent_home
        if is_agent_home(session_key):
            targets = getattr(self, "_agent_home_ws", set())
            targets.difference_update(ws for ws in list(targets) if ws.closed)
            if targets:
                return list(targets)
        latest = self._session_ws.get(session_key)
        others: list = []
        bound = self._session_socket_map().get(session_key)
        if bound:
            for socket in [socket for socket in bound if getattr(socket, "closed", False)]:
                bound.pop(socket, None)
            if not bound:
                self._session_socket_map().pop(session_key, None)
            others = [socket for socket in reversed(list(bound)) if socket is not latest]
        if latest is not None and (not getattr(latest, "closed", False) or not others):
            return [latest, *others]
        if others:
            return others
        return [fallback_ws] if fallback_ws is not None else []

    def _session_socket_map(self) -> dict[str, dict[Any, None]]:
        sockets = self.__dict__.get("_session_sockets")
        if sockets is None:
            sockets = self.__dict__["_session_sockets"] = {}
        return sockets

    def _forget_session_socket(self, ws: Any) -> None:
        """Drop every session binding of a socket that closed or stopped listening."""
        for key in [key for key, bound in self._session_ws.items() if bound is ws]:
            self._session_ws.pop(key, None)
        sockets = self._session_socket_map()
        for key in [key for key, bound in sockets.items() if ws in bound]:
            bound = sockets[key]
            bound.pop(ws, None)
            if not bound:
                sockets.pop(key, None)
            elif key not in self._session_ws:
                # The newest view still open becomes the session's latest.
                self._session_ws[key] = next(reversed(bound))

    # ------------------------------------------------------------------
    # A subagent's running turn, live (flowly.agent.subagent_stream)
    # ------------------------------------------------------------------

    def _stream_watchers(self) -> dict[str, dict[Any, float]]:
        watchers = self.__dict__.get("_subagent_stream_watchers")
        if watchers is None:
            watchers = self.__dict__["_subagent_stream_watchers"] = {}
        return watchers

    def _watch_subagent_stream(self, ws: Any, session_key: str) -> None:
        """Bind ``ws`` to a subagent's conversation for one lease (renewed by watching again)."""
        from flowly.agent.subagent_stream import WATCH_LEASE_SECONDS
        from flowly.session.keys import is_subagent_thread

        if not is_subagent_thread(session_key) or getattr(ws, "closed", False):
            return
        watchers = self._stream_watchers()
        now = time.monotonic()
        mine = [key for key, sockets in watchers.items() if ws in sockets]
        if session_key not in mine and len(mine) >= _SUBAGENT_WATCHES_PER_SOCKET:
            # The oldest lease of this socket gives way.
            oldest = min(mine, key=lambda key: watchers[key][ws])
            self._unwatch_subagent_stream(ws, oldest)
        if session_key not in watchers and len(watchers) >= _SUBAGENT_WATCHED_CONVERSATIONS:
            self._prune_subagent_stream_watchers(now)
            if len(watchers) >= _SUBAGENT_WATCHED_CONVERSATIONS:
                return
        watchers.setdefault(session_key, {})[ws] = now + WATCH_LEASE_SECONDS

    def _unwatch_subagent_stream(self, ws: Any, session_key: str) -> None:
        watchers = self._stream_watchers()
        sockets = watchers.get(session_key)
        if sockets is None:
            return
        sockets.pop(ws, None)
        if not sockets:
            watchers.pop(session_key, None)

    def _forget_subagent_stream_socket(self, ws: Any) -> None:
        for key in [key for key, sockets in self._stream_watchers().items() if ws in sockets]:
            self._unwatch_subagent_stream(ws, key)

    def _prune_subagent_stream_watchers(self, now: float) -> None:
        for key, sockets in list(self._stream_watchers().items()):
            for watcher, expiry in list(sockets.items()):
                if expiry <= now or getattr(watcher, "closed", False):
                    self._unwatch_subagent_stream(watcher, key)

    def _subagent_stream_targets(self, session_key: str) -> list:
        now = time.monotonic()
        targets: list = []
        sockets = self._stream_watchers().get(session_key)
        if sockets:
            for socket, expiry in list(sockets.items()):
                if expiry <= now or getattr(socket, "closed", False):
                    self._unwatch_subagent_stream(socket, session_key)
                elif socket not in targets:
                    targets.append(socket)
        # A chat.inflight re-entry on the conversation binds its socket too.
        if session_key in self.__dict__.get("_session_ws", {}) or session_key in self._session_socket_map():
            for bound in self._session_targets(session_key):
                if not getattr(bound, "closed", False) and bound not in targets:
                    targets.append(bound)
        return targets

    def subagent_stream_watched(self, session_key: str) -> bool:
        """Whether any socket would receive this subagent conversation's events (cheap)."""
        return bool(self._stream_watchers().get(session_key)) or (
            session_key in self.__dict__.get("_session_ws", {})
            or session_key in self._session_socket_map()
        )

    def prepare_subagent_stream(self, event: str, session_key: str, data: dict):
        """The delivery of one event to the sockets watching now, or None.

        Plain ``chat`` / ``agent`` / ``compaction`` events under the subagent's
        own ``sessionKey`` — a client shows them only in that conversation's
        view. Authority is the event's own (the hub sets it), checked per
        recipient by ``_ws_send``.
        """
        if not self.subagent_stream_watched(session_key):
            return None
        targets = self._subagent_stream_targets(session_key)
        if not targets:
            return None
        frame = self._scoped_event({"type": "event", "event": event, "data": data}, session_key=session_key)

        async def deliver() -> None:
            await asyncio.gather(*(self._ws_send(ws, frame) for ws in targets), return_exceptions=True)

        return deliver

    def bind_session_ws(self, session_key: str, ws: web.WebSocketResponse) -> None:
        """Add ``ws`` to a session's live stream, as its latest view (transport-rebind)."""
        if session_key:
            self._session_ws[session_key] = ws
            bound = self._session_socket_map().setdefault(session_key, {})
            bound.pop(ws, None)
            bound[ws] = None
            from flowly.agent_home import is_agent_home
            if is_agent_home(session_key):
                if not hasattr(self, "_agent_home_ws"):
                    self._agent_home_ws = set()
                self._agent_home_ws.add(ws)

    def _session_has_live_ws(
        self,
        session_key: str,
        fallback_ws: web.WebSocketResponse | None = None,
    ) -> bool:
        """Whether a session currently has an open direct-gateway socket."""
        return any(not target.closed for target in self._session_targets(session_key, fallback_ws))

    def _schedule_offline_chat_push(
        self,
        session_key: str,
        text: str,
        *,
        run_id: str = "",
        completed_at: str | None = None,
    ) -> None:
        """Wake registered iOS/Android clients when a direct chat finished offline.

        Relay-backed chats are handled by the hosted relay's Firestore/device
        path. This direct-gateway fallback uses the anonymous push registry that
        clients install with ``push.register``; it is a no-op when no device has
        registered push credentials.
        """
        if self._session_has_live_ws(session_key):
            return
        # The host's own conversations (rooms, inbox, tasks, workflow steps)
        # are nobody's chat: their replies go to the host, never to a phone.
        if is_internal_profile_session(session_key):
            return

        preview = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        if not preview:
            preview = "New message"

        async def _run() -> None:
            from flowly.push import notifications

            push_data: dict[str, str] = {}
            if run_id:
                push_data["runId"] = run_id
            if completed_at:
                push_data["completedAt"] = completed_at
            await notifications.deliver(notifications.Notice(
                kind="chat",
                key=(notifications.event_key("chat", session_key, run_id) if run_id
                     else notifications.unique_key("chat", session_key)),
                title=notifications.agent_name(),
                body=preview,
                data=push_data,
                conversation_id=session_key,
            ))

        asyncio.create_task(_run())

    async def _handle_feature_rpc(
        self,
        ws: web.WebSocketResponse,
        rpc_id: str,
        method: str,
        params: dict,
    ) -> None:
        """Serve a feature RPC via the shared ``feature_rpc`` dispatch — the
        exact handlers the relay channel serves, so the desktop sees identical
        shapes over either transport.

        A structured :class:`feature_rpc.FeatureRpcError` becomes an ``error``
        reply; anything else becomes INTERNAL (logged). A mutation that needs a
        restart is ACKed FIRST, then the gateway is bounced in the background —
        the restart kills THIS connection, so awaiting would cut the socket
        before the reply flushed; the client reconnects on its own.
        """
        if method == "agent.home.introduce":
            # The introduction streams to whoever watches the conversation;
            # the requesting client is watching by definition.
            from flowly.agent_home import HOME_SESSION, is_agent_home

            if is_agent_home(HOME_SESSION):
                self.bind_session_ws(HOME_SESSION, ws)
        try:
            result, needs_restart = await feature_rpc.dispatch(method, params)
        except feature_rpc.FeatureRpcError as e:
            await self._ws_rpc_error(ws, rpc_id, e.code, e.message)
            return
        except Exception as e:
            if method.startswith('voice.') or 'voiceAccess' in params or feature_rpc.has_voice_account():
                # Traceback diagnostics may contain bearer-bearing frame locals.
                logger.error('[Gateway] voice feature RPC {} failed ({})', method, type(e).__name__)
                message = 'Voice request could not be completed.'
            else:
                logger.exception(f"[Gateway] feature rpc {method} failed")
                message = str(e)
            await self._ws_rpc_error(ws, rpc_id, "INTERNAL", message)
            return
        # chat.inflight is the re-entry handshake: the client just (re)opened
        # this session, so rebind its live stream to THIS socket — any run still
        # in flight now streams forward events here instead of the socket that
        # started it (which the client may have already left).
        if method in {"subagents.list", "subagents.get"} and "eventVersion" in params:
            # Socket-local, not clientId-local: a replacement connection starts
            # in legacy mode, even if stale-socket cleanup runs after reconnect.
            self._subagent_event_versions[ws] = event_version(params)
        if method == "chat.inflight":
            self.bind_session_ws(str(params.get("sessionKey") or ""), ws)
        if method == "subagents.watch":
            # Same step as the snapshot in the reply: nothing falls between.
            self._watch_subagent_stream(ws, str(result.get("sessionKey") or ""))
        elif method == "subagents.unwatch":
            self._unwatch_subagent_stream(ws, str(result.get("sessionKey") or ""))
        if method == "agent.home.get":
            self.bind_session_ws(str(result.get("sessionKey") or ""), ws)
        if method == "system.capabilities" and self._profile_host is not None:
            result = {**result, "profileHost": self._profile_host.capabilities()}
        await self._ws_rpc_reply(ws, rpc_id, result)
        if needs_restart:
            self._schedule_feature_restart()

    def _schedule_feature_restart(self) -> None:
        """Bounce the gateway after the ACK frame has flushed."""
        # Clients are told this is a restart, not a stop, when it goes down.
        self._restarting = True

        async def _run() -> None:
            await asyncio.sleep(0.5)
            from flowly import self_restart

            # In place first: it restarts this very process under any owner.
            # The service manager is left for a process that cannot (Windows).
            if self_restart.request():
                return
            try:
                from flowly.integrations.service_control import restart_gateway

                result = await restart_gateway(
                    health_check_host=self.host,
                    health_check_port=self.port,
                    expected_pid=os.getpid(),
                )
                if not result.ok:
                    # Nothing is coming back: a later stop must read as a stop.
                    self._restarting = False
                    logger.warning("[Gateway] feature restart was not completed: {}", result.detail)
            except Exception:
                self._restarting = False
                logger.exception("[Gateway] feature restart failed")

        asyncio.create_task(_run())

    async def _ws_rpc_reply(self, ws: web.WebSocketResponse, rpc_id: str, result: Any) -> None:
        if self._own_reply(rpc_id, {"result": result}):
            return
        await self._ws_send(ws, {"type": "rpc", "id": rpc_id, "result": result})

    # ------------------------------------------------------------------
    # Browser provider registration + tool request/response
    # ------------------------------------------------------------------

    def _get_host_screen_browser(self):
        if self._host_screen_browser is None:
            from flowly.desktop_runtime.browser_provider import HostBrowserProvider
            from flowly.desktop_runtime.launcher import ScreenRuntime
            from flowly.profile import current_profile_name, get_or_create_profile_host_id

            self._host_screen_identity = {
                "hostId": self._profile_host.host_id if self._profile_host else get_or_create_profile_host_id(),
                "profileId": current_profile_name(), "screenId": "browser",
            }
            self._host_screen_browser = HostBrowserProvider(ScreenRuntime(get_flowly_home() / "desktop", require_parent=True))
        return self._host_screen_identity, self._host_screen_browser

    def _host_screen_checkpoint_identity(self) -> dict:
        from flowly.desktop_runtime.authority import ScreenError
        from flowly.profile import (
            active_profile_identity,
            current_profile_name,
            ensure_profile_bot_id,
        )

        identity, provider = self._get_host_screen_browser()
        if identity["profileId"] == current_profile_name():
            # This process's own profile; a custom FLOWLY_HOME has its own identity.
            _, path, bot_id = active_profile_identity()
        else:
            info = ensure_profile_bot_id(identity["profileId"])
            path, bot_id = info.path, info.bot_id
        if provider.runtime.directory.resolve() != (path / "desktop").resolve():
            raise ScreenError("PROFILE_IDENTITY_CHANGED")
        return {"hostId": identity["hostId"], "profileId": identity["profileId"], "botId": bot_id}

    def validate_browser_tool_result(self, result: dict) -> bool:
        from flowly.desktop_runtime.host_screen_run import bound_screen_run

        binding = bound_screen_run()
        if binding is None:
            return "_screenObservation" not in result
        return binding.provider.observation_valid(result)

    def _browser_binding_for_chat(
        self,
        client_id: str,
        ws: web.WebSocketResponse,
        raw_access: Any,
    ) -> tuple[_BrowserRunBinding | None, dict[str, str] | None]:
        """Validate and bind browser access to one direct chat run."""
        denied = _BrowserRunBinding(client_id=client_id)
        if raw_access is None:
            # The locally spawned gateway is loopback-only and historically
            # receives chat + the browser provider over separate trusted
            # sockets. Preserve that contract. A remotely exposed/authenticated
            # gateway must always opt in with a same-socket registration.
            if not self._require_auth:
                return None, None
            return denied, None
        if not isinstance(raw_access, dict):
            return denied, {
                "code": "INVALID_REQUEST",
                "message": "browserAccess must be an object",
            }

        provider_id = raw_access.get("providerId")
        registration_id = raw_access.get("registrationId")
        if not isinstance(provider_id, str) or not provider_id:
            return denied, {
                "code": "INVALID_REQUEST",
                "message": "browserAccess.providerId is required",
            }
        if not isinstance(registration_id, str) or not registration_id:
            return denied, {
                "code": "INVALID_REQUEST",
                "message": "browserAccess.registrationId is required",
            }

        provider = self._browser_providers.get(provider_id)
        if provider is None:
            return denied, {
                "code": "BROWSER_PROVIDER_UNAVAILABLE",
                "message": "The embedded browser is no longer connected",
            }
        if provider["client_id"] != client_id:
            return denied, {
                "code": "BROWSER_PROVIDER_NOT_OWNED",
                "message": "The browser provider belongs to another connection",
            }
        if provider["registrationId"] != registration_id:
            return denied, {
                "code": "BROWSER_REGISTRATION_EXPIRED",
                "message": "The browser registration expired; reconnect it and try again",
            }
        if self._ws_clients.get(client_id) is not ws or ws.closed:
            return denied, {
                "code": "BROWSER_PROVIDER_UNAVAILABLE",
                "message": "The browser provider connection is no longer active",
            }
        return _BrowserRunBinding(
            client_id=client_id,
            provider_id=provider_id,
            registration_id=registration_id,
        ), None

    def _register_browser_provider(self, client_id: str, params: dict) -> dict:
        """Register a browser-capable WebSocket client (``browser.provider.register``).

        The only provider type is Flowly's own embedded browser; a registration
        must name a stable providerId.
        """
        raw_provider_id = params.get("providerId")
        if not isinstance(raw_provider_id, str) or not raw_provider_id:
            raise ValueError("Missing providerId")
        provider_id = raw_provider_id.strip()
        if provider_id == "host-desktop-browser":
            raise ValueError("This provider ID is reserved for the host screen")
        if (
            not provider_id
            or len(provider_id) > 64
            or any(char not in _BROWSER_PROVIDER_ID_CHARS for char in provider_id)
        ):
            raise ValueError("providerId must be 1-64 ASCII letters, digits, '-', '_', '.', or ':'")

        raw_type = params.get("type")
        if raw_type is not None and not isinstance(raw_type, str):
            raise ValueError("type must be a string")
        provider_type = {"embedded_browser": "embedded"}.get(raw_type, raw_type) or "embedded"
        if provider_type not in _BROWSER_PROVIDER_TYPES:
            raise ValueError(f"type must be one of: {', '.join(sorted(_BROWSER_PROVIDER_TYPES))}")

        display_name = params.get("displayName")
        if not isinstance(display_name, str) or not display_name.strip():
            display_name = "Flowly Browser"
        display_name = display_name.strip()[:100]

        raw_capabilities = params.get("capabilities", [])
        if not isinstance(raw_capabilities, list):
            raise ValueError("capabilities must be an array of action names")
        capabilities: list[str] = []
        seen_capabilities: set[str] = set()
        for capability in raw_capabilities[:128]:
            if not isinstance(capability, str):
                raise ValueError("capabilities must contain only strings")
            capability = capability.strip()
            if capability and capability not in seen_capabilities:
                capabilities.append(capability)
                seen_capabilities.add(capability)

        protocol_version = params.get("protocolVersion", 1)
        if not isinstance(protocol_version, int) or isinstance(protocol_version, bool):
            raise ValueError("protocolVersion must be an integer")
        if protocol_version < 1 or protocol_version > 2:
            raise ValueError("protocolVersion must be 1 or 2")
        session_scoped = params.get("sessionScoped", False)
        if not isinstance(session_scoped, bool):
            raise ValueError("sessionScoped must be a boolean")

        # A client can own one provider. Re-registering replaces its previous
        # identity without leaving stale routing entries behind. Every
        # registration gets a new opaque generation so a delayed chat.send or
        # tool_result cannot cross a reconnect boundary.
        previous_provider_id = self._browser_client_provider.get(client_id)
        if previous_provider_id:
            self._cancel_browser_requests_for_client(
                client_id,
                error="Browser provider registration was replaced",
                error_code="BROWSER_REGISTRATION_EXPIRED",
            )
        if previous_provider_id and previous_provider_id != provider_id:
            self._browser_providers.pop(previous_provider_id, None)

        # A stable provider can reconnect under a replacement WebSocket client.
        # Detach the former owner; its stale socket cleanup will see that it no
        # longer owns the provider and cannot remove this registration.
        previous = self._browser_providers.get(provider_id)
        if previous and previous["client_id"] != client_id:
            self._browser_client_provider.pop(previous["client_id"], None)
            self._browser_provider_clients.discard(previous["client_id"])
            self._cancel_browser_requests_for_client(previous["client_id"])

        self._browser_provider_sequence += 1
        provider = {
            "id": provider_id,
            "client_id": client_id,
            "type": provider_type,
            "displayName": display_name,
            "protocolVersion": protocol_version,
            "registrationId": uuid.uuid4().hex,
            "sessionScoped": session_scoped,
            "capabilities": capabilities,
            "registrationOrder": self._browser_provider_sequence,
        }
        self._browser_providers[provider_id] = provider
        self._browser_client_provider[client_id] = provider_id
        self._browser_provider_clients.add(client_id)

        if session_scoped and self._browser_provider_active == provider_id:
            self._browser_provider_active = None
            self._browser_provider_active_client = None
            self._browser_provider_selection_explicit = False
            for candidate in sorted(
                self._browser_providers.values(),
                key=lambda item: item["registrationOrder"],
                reverse=True,
            ):
                if candidate["id"] != provider_id and self._select_browser_provider(
                    candidate["id"]
                ):
                    break

        # The newest registration wins until a UI/user explicitly selects a
        # provider. Re-registering the selected provider refreshes its
        # connection without losing selection.
        if not session_scoped and (
            not self._browser_provider_active
            or not self._browser_provider_selection_explicit
            or self._browser_provider_active == provider_id
        ):
            self._select_browser_provider(provider_id)
        return {
            "ok": True,
            "provider": self._public_browser_provider(provider, include_registration=True),
        }

    def _public_browser_provider(
        self, provider: dict[str, Any], *, include_registration: bool = False
    ) -> dict:
        client_id = provider["client_id"]
        ws = self._ws_clients.get(client_id)
        public = {
            "id": provider["id"],
            "type": provider["type"],
            "displayName": provider["displayName"],
            "protocolVersion": provider["protocolVersion"],
            "capabilities": list(provider["capabilities"]),
            "sessionScoped": bool(provider["sessionScoped"]),
            "connected": bool(ws is not None and not ws.closed),
            "active": provider["id"] == self._browser_provider_active,
        }
        if include_registration:
            public["registrationId"] = provider["registrationId"]
        return public

    def _list_browser_providers(self) -> list[dict]:
        providers = sorted(
            self._browser_providers.values(),
            key=lambda item: item["registrationOrder"],
            reverse=True,
        )
        return [self._public_browser_provider(provider) for provider in providers]

    def _select_browser_provider(self, provider_id: str, *, explicit: bool = False) -> bool:
        provider = self._browser_providers.get(provider_id)
        if not provider or provider["sessionScoped"]:
            return False
        ws = self._ws_clients.get(provider["client_id"])
        if ws is None or ws.closed:
            return False
        self._browser_provider_active = provider_id
        self._browser_provider_active_client = provider["client_id"]
        if explicit:
            self._browser_provider_selection_explicit = True
        return True

    def _cancel_browser_requests_for_client(
        self,
        client_id: str,
        *,
        error: str = "Browser provider disconnected",
        error_code: str = "BROWSER_PROVIDER_UNAVAILABLE",
    ) -> int:
        cancelled = 0
        for request_id, expected_client_id in list(self._browser_pending_clients.items()):
            if expected_client_id != client_id:
                continue
            future = self._browser_pending.pop(request_id, None)
            self._browser_pending_clients.pop(request_id, None)
            self._browser_pending_registrations.pop(request_id, None)
            if future is not None and not future.done():
                future.set_result({"error": error, "error_code": error_code})
                cancelled += 1
        return cancelled

    def _unregister_browser_provider(self, client_id: str) -> int:
        self._browser_provider_clients.discard(client_id)
        provider_id = self._browser_client_provider.pop(client_id, None)
        provider = self._browser_providers.get(provider_id) if provider_id else None
        if provider is not None and provider["client_id"] == client_id:
            self._browser_providers.pop(provider_id, None)

        cancelled = self._cancel_browser_requests_for_client(client_id)
        if self._browser_provider_active == provider_id:
            self._browser_provider_active = None
            self._browser_provider_active_client = None
            self._browser_provider_selection_explicit = False
            for candidate in sorted(
                self._browser_providers.values(),
                key=lambda item: item["registrationOrder"],
                reverse=True,
            ):
                if self._select_browser_provider(candidate["id"]):
                    break
        elif self._browser_provider_active_client == client_id:
            active = self._browser_providers.get(self._browser_provider_active or "")
            self._browser_provider_active_client = active["client_id"] if active else None
        return cancelled

    def has_browser_provider(self, provider_id: str | None = None) -> bool:
        """Return whether the selected (or requested) browser provider is live."""
        from flowly.desktop_runtime.host_screen_run import current_screen_run

        screen_run = current_screen_run()
        if screen_run is not None and screen_run.uses_screen():
            # The bot's own running screen is its browser, whatever the client offered.
            return provider_id in (None, "host-desktop-browser")
        binding = _BROWSER_RUN_BINDING.get()
        if binding is not None:
            if not binding.provider_id:
                return False
            if provider_id is not None and provider_id != binding.provider_id:
                return False
            target_id = binding.provider_id
        else:
            target_id = provider_id or self._browser_provider_active
        if not target_id:
            return False
        provider = self._browser_providers.get(target_id)
        if not provider:
            return False
        if binding is None and provider["sessionScoped"]:
            return False
        if binding is not None and (
            provider["client_id"] != binding.client_id
            or provider["registrationId"] != binding.registration_id
        ):
            return False
        ws = self._ws_clients.get(provider["client_id"])
        return ws is not None and not ws.closed

    async def send_browser_tool_request(
        self,
        request_id: str,
        action: str,
        params: dict,
        provider_id: str | None = None,
    ) -> dict:
        """Send a tool request to one provider and await only its result."""
        from flowly.desktop_runtime.authority import ScreenError
        from flowly.desktop_runtime.host_screen_run import current_screen_run, unavailable

        screen_run = current_screen_run()
        if screen_run is not None:
            try:
                screen = await screen_run.bind()
            except ScreenError as exc:
                return unavailable(exc)
            if screen is not None:
                if provider_id not in (None, "host-desktop-browser"):
                    return {"error": "The requested browser is outside this screen run",
                            "error_code": "BROWSER_PROVIDER_NOT_OWNED"}
                return await screen.provider.request(screen.run_id, request_id, screen.generation, action, params,
                                                     owner=screen.owner)
        binding = _BROWSER_RUN_BINDING.get()
        if binding is not None:
            if not binding.provider_id:
                return {
                    "error": "Browser access was not granted for this chat run",
                    "error_code": "BROWSER_ACCESS_NOT_GRANTED",
                }
            if provider_id is not None and provider_id != binding.provider_id:
                return {
                    "error": "The requested browser is outside this chat run",
                    "error_code": "BROWSER_PROVIDER_NOT_OWNED",
                }
            target_provider_id = binding.provider_id
        else:
            target_provider_id = provider_id or self._browser_provider_active
        if not target_provider_id or not self.has_browser_provider(target_provider_id):
            return {
                "error": "Browser provider not connected or registration expired",
                "error_code": "BROWSER_PROVIDER_UNAVAILABLE",
            }

        provider = self._browser_providers[target_provider_id]
        capabilities = provider["capabilities"]
        if capabilities and action not in capabilities:
            return {
                "error": f"Browser provider does not support action: {action}",
                "error_code": "UNSUPPORTED_ACTION",
                "providerId": target_provider_id,
            }

        client_id = provider["client_id"]
        ws = self._ws_clients.get(client_id)
        if not ws or ws.closed:
            return {"error": "Browser provider WebSocket closed"}
        if request_id in self._browser_pending:
            return {"error": f"Duplicate browser request id: {request_id}"}
        if provider.get("activeRequestId"):
            return {
                "error": "Browser provider is busy with another action",
                "error_code": "BROWSER_BUSY",
                "providerId": target_provider_id,
            }

        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._browser_pending[request_id] = future
        self._browser_pending_clients[request_id] = client_id
        self._browser_pending_registrations[request_id] = provider["registrationId"]
        provider["activeRequestId"] = request_id

        frame = {
            "type": "tool_request",
            "id": request_id,
            "action": action,
            "params": params,
            "providerId": target_provider_id,
            "registrationId": provider["registrationId"],
        }
        # Whose action this is, so the browser keeps each chat on its own tabs.
        # A browser that predates it ignores the field and shares one tab list.
        owner = _current_browser_tab_owner()
        if owner is not None:
            frame["owner"] = owner
        try:
            await self._ws_send(ws, frame)
            return await future
        finally:
            self._browser_pending.pop(request_id, None)
            self._browser_pending_clients.pop(request_id, None)
            self._browser_pending_registrations.pop(request_id, None)
            if provider.get("activeRequestId") == request_id:
                provider.pop("activeRequestId", None)

    async def send_profile_message_request(
        self,
        request_id: str,
        target_profile: str,
        message: str,
    ) -> dict:
        """Route through the host, or the authenticated controller of a child.

        A primary gateway never delegates execution to a UI socket. Managed
        children retain the reverse-RPC protocol so both a gateway controller
        and existing local Desktop controllers remain compatible.
        """
        binding = _PROFILE_RUN_BINDING.get()
        if binding is None or not binding.is_active or (binding.broker is None and not binding.client_id):
            return {
                "error": "This run has no connected agent messaging host",
                "error_code": "PROFILE_BROKER_UNAVAILABLE",
            }
        target = str(target_profile or "").strip()
        content = str(message or "").strip()
        if not _valid_profile_id(target) or target not in binding.available_profiles:
            return {
                "error": f"Unknown profile '{target}'. Available: "
                + (", ".join(binding.available_profiles) or "none"),
                "error_code": "PROFILE_NOT_FOUND",
            }
        if target == binding.current_profile:
            return {
                "error": "A profile cannot message itself",
                "error_code": "PROFILE_SELF_MESSAGE",
            }
        if not content or len(content) > 32_000:
            return {
                "error": "Profile message must contain 1–32,000 characters",
                "error_code": "PROFILE_MESSAGE_INVALID",
            }
        if binding.hop >= 3:
            return {
                "error": "Profile collaboration reached its three-hop safety limit",
                "error_code": "PROFILE_HOP_LIMIT",
            }
        if binding.broker is not None:
            try:
                return await binding.broker(binding.current_profile, {
                    "sourceProfile": binding.current_profile,
                    "sourceSessionKey": binding.session_key,
                    "targetProfile": target,
                    "message": content,
                    "correlationId": binding.correlation_id,
                    "hop": binding.hop + 1,
                    "requestId": request_id,
                })
            except ProfileHostError as exc:
                return {"error": str(exc), "error_code": exc.code, "retryable": exc.retryable}
        ws = self._ws_clients.get(binding.client_id)
        if ws is None or ws.closed:
            return {
                "error": "The agent messaging controller is not connected",
                "error_code": "PROFILE_BROKER_UNAVAILABLE",
            }
        if request_id in self._profile_pending:
            return {
                "error": f"Duplicate profile message request: {request_id}",
                "error_code": "PROFILE_REQUEST_DUPLICATE",
            }

        future = asyncio.get_running_loop().create_future()
        self._profile_pending[request_id] = future
        self._profile_pending_clients[request_id] = binding.client_id
        try:
            await self._ws_send(
                ws,
                {
                    "type": "profile_message_request",
                    "id": request_id,
                    "params": {
                        "sourceProfile": binding.current_profile,
                        "sourceSessionKey": binding.session_key,
                        "sourceRunId": binding.run_id or binding.correlation_id,
                        "targetProfile": target,
                        "message": content,
                        "correlationId": binding.correlation_id,
                        "hop": binding.hop + 1,
                    },
                },
            )
            try:
                return await asyncio.wait_for(future, timeout=600)
            except asyncio.TimeoutError:
                return {
                    "error": f"Profile '{target}' did not respond in time",
                    "error_code": "PROFILE_RESPONSE_TIMEOUT",
                }
        finally:
            self._profile_pending.pop(request_id, None)
            self._profile_pending_clients.pop(request_id, None)

    def _handle_profile_message_result(self, data: dict, client_id: str) -> None:
        """Resolve a reverse RPC only from the Desktop socket it was sent to."""
        request_id = str(data.get("id") or "")
        expected_client = self._profile_pending_clients.get(request_id)
        if not request_id or expected_client != client_id:
            logger.warning(
                "[WS] Ignoring profile result %r from %s; expected %s",
                request_id,
                client_id,
                expected_client,
            )
            return
        result = data.get("result")
        if not isinstance(result, dict):
            result = {
                "error": "Desktop returned an invalid profile message result",
                "error_code": "PROFILE_RESULT_INVALID",
            }
        future = self._profile_pending.get(request_id)
        if future is not None and not future.done():
            future.set_result(result)

    async def send_shared_service_request(
        self,
        request_id: str,
        service: str,
        tool: str,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        """Invoke one primary-owned service through this run's exact owner."""
        from flowly.shared_service import (
            MAX_SHARED_REQUEST_BYTES,
            SharedServiceError,
            validate_shared_service_request,
        )

        binding = _PROFILE_RUN_BINDING.get()
        if binding is None or not binding.client_id:
            return {
                "error": "Shared services require a Desktop-managed profile conversation",
                "error_code": "SHARED_BROKER_UNAVAILABLE",
            }
        canonical = {
            "service": service,
            "tool": tool,
            "arguments": arguments,
            "sourceProfile": binding.current_profile,
            "sourceSessionKey": binding.session_key,
            "turnOrigin": binding.turn_origin,
            "correlationId": request_id,
        }
        try:
            canonical = validate_shared_service_request(canonical)
        except SharedServiceError as exc:
            return {"error": exc.message, "error_code": exc.code}
        if len(json.dumps(canonical, ensure_ascii=False).encode()) > MAX_SHARED_REQUEST_BYTES:
            return {
                "error": "Shared service request is too large",
                "error_code": "SHARED_REQUEST_TOO_LARGE",
            }
        ws = self._ws_clients.get(binding.client_id)
        if ws is None or ws.closed:
            return {
                "error": "Desktop shared-service broker is not connected",
                "error_code": "SHARED_BROKER_UNAVAILABLE",
            }
        if request_id in self._shared_service_pending:
            return {
                "error": "Duplicate shared service request",
                "error_code": "SHARED_REQUEST_DUPLICATE",
            }

        future = asyncio.get_running_loop().create_future()
        self._shared_service_pending[request_id] = future
        self._shared_service_pending_clients[request_id] = binding.client_id
        try:
            await self._ws_send(ws, {
                "type": "shared_service_request",
                "id": request_id,
                "params": canonical,
            })
            try:
                return await asyncio.wait_for(future, timeout=600)
            except asyncio.TimeoutError:
                return {
                    "error": "Shared service did not respond in time",
                    "error_code": "SHARED_RESPONSE_TIMEOUT",
                }
        finally:
            self._shared_service_pending.pop(request_id, None)
            self._shared_service_pending_clients.pop(request_id, None)

    def _handle_shared_service_result(self, data: dict, client_id: str) -> None:
        """Resolve a shared reverse RPC only from its authenticated owner."""
        request_id = str(data.get("id") or "")
        expected_client = self._shared_service_pending_clients.get(request_id)
        if not request_id or expected_client != client_id:
            logger.warning(
                "[WS] Ignoring shared service result %r from %s; expected %s",
                request_id,
                client_id,
                expected_client,
            )
            return
        result = data.get("result")
        error = data.get("error")
        if isinstance(error, dict):
            result = {
                "error": str(error.get("message") or "Shared service failed"),
                "error_code": str(error.get("code") or "SHARED_SERVICE_FAILED"),
            }
        elif not isinstance(result, dict):
            result = {
                "error": "Desktop returned an invalid shared service result",
                "error_code": "SHARED_RESULT_INVALID",
            }
        future = self._shared_service_pending.get(request_id)
        if future is not None and not future.done():
            future.set_result(result)

    def _profile_host_connection(self) -> tuple[str, Any] | None:
        """The profile host's own open connection to this named agent's gateway, or None.

        It is the socket the host's signed frames marked ``parent``
        (``_handle_ws_rpc``); never a client-supplied id. The main gateway's
        host lives in this process and has no such connection.
        """
        if self._profile_host is not None:
            return None
        for client_id, ws in reversed(tuple(self._ws_clients.items())):
            if getattr(ws, "closed", False):
                continue
            state = self.event_recipients.get(ws)
            if state.parent and not state.retired:
                return client_id, ws
        return None

    async def send_workflow_request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """A named agent's ``workflow`` tool call, answered by the profile host.

        Goes out on the host's own connection as ``workflow_request``; only
        that socket's ``workflow_result`` answers it. The host calls its
        workflow service as the agent. Refusals come back as ``WorkflowError``
        with the service's code, sentence and details.
        """
        from flowly.agent.tools.workflow import AGENT_CALL_TIMEOUT
        from flowly.workflows.service import WorkflowError

        found = self._profile_host_connection()
        if found is None:
            raise WorkflowError(
                "UNAVAILABLE",
                "Flowly's host is not connected to this agent right now. Try again in a moment.",
                retryable=True,
            )
        client_id, ws = found
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._workflow_pending[request_id] = future
        self._workflow_pending_clients[request_id] = client_id
        try:
            await self._ws_send(ws, {
                "type": "workflow_request",
                "id": request_id,
                "params": {"method": method, "params": params},
            })
            try:
                answer = await asyncio.wait_for(future, timeout=AGENT_CALL_TIMEOUT)
            except asyncio.TimeoutError:
                raise WorkflowError(
                    "UNAVAILABLE", "Flowly's host did not answer in time. Try again in a moment.", retryable=True,
                ) from None
        finally:
            self._workflow_pending.pop(request_id, None)
            self._workflow_pending_clients.pop(request_id, None)
        error = answer.get("error")
        if isinstance(error, dict):
            details = error.get("details")
            raise WorkflowError(
                str(error.get("code") or "UNAVAILABLE"),
                str(error.get("message") or "The workflow call failed."),
                retryable=error.get("retryable") is True,
                details=details if isinstance(details, dict) else None,
            )
        result = answer.get("result")
        if not isinstance(result, dict):
            raise WorkflowError("UNAVAILABLE", "Flowly's host gave an answer this agent cannot read.")
        return result

    async def send_workflow_message(self, message: dict[str, Any]) -> bool:
        """A message in this named agent's channel, for the flows that start from it.

        Goes out on the host's own connection as ``workflow_message``; the host
        takes the agent from the connection, not from the frame, and answers
        with ``workflow_result`` ``{"taken": bool}`` on that connection alone.
        True when a flow took the message, so the agent leaves it alone. False
        when the host did not connect in time (the message is let go, since the
        flows run only where the host runs) or never answered.

        With flows switched off nothing is asked. With no host connected, the
        message waits only within ``_WORKFLOW_MESSAGE_WAIT_SECONDS`` of this
        gateway's start or of the host's connection closing (a host that
        restarts); a host gone longer, or never there (a named agent run on
        its own), would hold every channel message for seconds.
        """
        if self.workflow_switch is not None and not self.workflow_switch():
            return False
        deadline = self._workflow_host_gone_at + _WORKFLOW_MESSAGE_WAIT_SECONDS
        while (found := self._profile_host_connection()) is None:
            if self._profile_host is not None or time.monotonic() >= deadline:
                return False
            await asyncio.sleep(_WORKFLOW_MESSAGE_POLL_SECONDS)
        client_id, ws = found
        request_id = uuid.uuid4().hex
        future = asyncio.get_running_loop().create_future()
        self._workflow_pending[request_id] = future
        self._workflow_pending_clients[request_id] = client_id
        try:
            await self._ws_send(ws, {"type": "workflow_message", "id": request_id, "message": message})
            answer = await asyncio.wait_for(future, timeout=_WORKFLOW_MESSAGE_WAIT_SECONDS)
        except asyncio.TimeoutError:
            return False
        finally:
            self._workflow_pending.pop(request_id, None)
            self._workflow_pending_clients.pop(request_id, None)
        result = answer.get("result") if isinstance(answer, dict) else None
        return isinstance(result, dict) and result.get("taken") is True

    def _handle_workflow_result(self, data: dict, client_id: str) -> None:
        """Resolve a workflow request only from the connection it was sent on."""
        request_id = str(data.get("id") or "")
        expected_client = self._workflow_pending_clients.get(request_id)
        if not request_id or expected_client != client_id:
            logger.warning(
                "[WS] Ignoring workflow result {!r} from {}; expected {}", request_id, client_id, expected_client,
            )
            return
        future = self._workflow_pending.get(request_id)
        if future is not None and not future.done():
            future.set_result(data)

    def _fail_workflow_requests(self, client_id: str) -> None:
        """The host's connection dropped: its open workflow requests end now, not at the timeout."""
        for request_id, expected_client in tuple(self._workflow_pending_clients.items()):
            if expected_client != client_id:
                continue
            future = self._workflow_pending.get(request_id)
            if future is not None and not future.done():
                future.set_result({"error": {
                    "code": "UNAVAILABLE",
                    "message": "Flowly's host disconnected before it answered. Try again in a moment.",
                    "retryable": True,
                }})

    def _handle_browser_tool_result(self, data: dict, client_id: str) -> None:
        """Resolve a browser request only from the provider it was sent to."""
        request_id = data.get("id")
        result = data.get("result", {})
        expected_client_id = self._browser_pending_clients.get(request_id)
        if expected_client_id != client_id:
            logger.warning(
                f"[WS] Ignoring browser result {request_id!r} from {client_id}; "
                f"expected {expected_client_id}"
            )
            return
        expected_registration_id = self._browser_pending_registrations.get(request_id)
        provider_id = self._browser_client_provider.get(client_id)
        provider = self._browser_providers.get(provider_id or "")
        received_registration_id = data.get("registrationId")
        if (
            received_registration_id is not None
            and received_registration_id != expected_registration_id
        ):
            logger.warning(f"[WS] Ignoring browser result {request_id!r} from stale registration")
            return
        if (
            provider is not None
            and provider["protocolVersion"] >= 2
            and received_registration_id != expected_registration_id
        ):
            logger.warning(
                f"[WS] Ignoring browser v2 result {request_id!r} without matching registration"
            )
            return
        future = self._browser_pending.get(request_id)
        if future and not future.done():
            future.set_result(result)

    async def _notify_chat_delivered(
        self,
        session_key: str,
        text: str,
        metadata: dict[str, Any],
    ) -> None:
        callback = getattr(self, "on_chat_delivered", None)
        if callback is None:
            return
        try:
            result = callback(session_key, text, metadata)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("[GatewayWS] post-delivery callback failed")

    async def broadcast_reaction(self, session_key: str, emoji: str) -> None:
        """The agent's reaction on the user's latest message (``react`` tool).

        To the conversation's own clients; a named agent's host is one of them
        and carries it on to the Flowly server.
        """
        payload = self._scoped_event({
            "type": "event",
            "event": "chat.reaction",
            "data": {"sessionKey": session_key, "emoji": emoji},
        })
        targets = [ws for ws in self._session_targets(session_key, None) if not ws.closed]
        if targets:
            await asyncio.gather(*(self._ws_send(ws, payload) for ws in targets))
            return
        await self._broadcast_clients(payload)

    async def broadcast_goal_updated(
        self,
        session_key: str,
        goal: dict[str, Any],
        *,
        fallback_ws: web.WebSocketResponse | None = None,
    ) -> None:
        """Push one conversation-scoped durable goal snapshot."""
        payload = {
            "type": "event",
            "event": "goal.updated",
            "data": {"sessionKey": session_key, "goal": goal},
        }
        payload = self._scoped_event(payload)
        targets = [ws for ws in self._session_targets(session_key, fallback_ws) if not ws.closed]
        if targets:
            await asyncio.gather(*(self._ws_send(ws, payload) for ws in targets))
            return
        await self._broadcast_clients(payload)

    async def push_session_message(
        self,
        session_key: str,
        text: str,
        *,
        metadata: dict[str, Any] | None = None,
        media: list[str] | None = None,
    ) -> None:
        """Push a proactive assistant message to connected WS clients.

        Local clients (TUI / desktop) have no channel adapter, so out-of-band
        deliveries (e.g. a finished board card's result) reach them through
        this push — the same role a channel adapter plays for Telegram /
        WhatsApp. It's sent as a normal chat ``final`` event, so the client
        renders it exactly like any assistant reply (no client change needed).
        """
        metadata = metadata or {}
        goal_snapshot = metadata.get("goal")
        media = list(media or [])
        # Goal status is CHIP state, not conversation. Surfaces with a goal
        # chip (desktop / iOS / TUI — everything on this push path) render the
        # snapshot; the explanatory text would only duplicate it as a fake
        # assistant bubble. Event-only, no transcript row.
        if metadata.get("goalStatus") is True:
            if isinstance(goal_snapshot, dict):
                await self.broadcast_goal_updated(session_key, goal_snapshot)
            # A goal that ENDED still reports in words — something has to say
            # the work finished. Routine progress stops here as chip state.
            if not (metadata.get("goalTerminal") and text.strip()):
                return
            # The snapshot has already gone out; drop it so the message path
            # below does not broadcast the same revision a second time. Keep a
            # marker so clients render the report as the system line it is —
            # unmarked it reads as something the model chose to say.
            metadata = {
                k: v for k, v in metadata.items() if k not in ("goal", "goalStatus")
            }
            goal_snapshot = None
        if not text and not media and not isinstance(goal_snapshot, dict):
            return
        import uuid as _uuid

        stream_run_id = str(metadata.get("stream_run_id") or "")
        run_id = stream_run_id or ("proactive-" + _uuid.uuid4().hex[:8])
        provider_error = metadata.get("error")
        if isinstance(provider_error, dict):
            data: dict[str, Any] = {
                "state": "error",
                "proactive": True,
                "runId": run_id,
                "sessionKey": session_key,
                "errorCode": str(
                    provider_error.get("code") or "MODEL_PROVIDER_UNAVAILABLE"
                ),
                "errorTitle": str(
                    provider_error.get("title") or "The model couldn't respond"
                ),
                "errorMessage": str(provider_error.get("message") or text),
                "retryable": bool(provider_error.get("retryable", False)),
            }
            if metadata.get("model"):
                data["model"] = str(metadata["model"])
            if metadata.get("goal_run") is True:
                data["goalRun"] = True
            payload = self._scoped_event({"type": "event", "event": "chat", "data": data})
            if metadata.get("goal_run") is True:
                await self._push_session_chat_event(session_key, data)
            else:
                for ws in list(self._ws_clients.values()):
                    try:
                        await self._ws_send(ws, payload)
                    except Exception:
                        pass
            if isinstance(goal_snapshot, dict):
                await self.broadcast_goal_updated(session_key, goal_snapshot)
            return

        final_message: dict[str, Any] = {
            "role": "assistant",
            "content": [{"type": "text", "text": text}],
        }
        if media:
            attachments = _reply_media_attachments(
                media,
                _assets_index(metadata.get(ASSETS_META_KEY)),
            )
            if attachments:
                final_message["attachments"] = attachments
        data: dict[str, Any] = {
            "state": "final",
            "proactive": True,
            "runId": run_id,
            "sessionKey": session_key,
            "message": final_message,
        }
        if isinstance(goal_snapshot, dict):
            data["goal"] = goal_snapshot
        # A check-in the agent wrote first about a goal: its card, the same
        # shape a reply's goalCards have (flowly/objectives/cards.py).
        if isinstance(metadata.get("goalCards"), list) and metadata["goalCards"]:
            final_message["goalCards"] = metadata["goalCards"]
        if metadata.get("goal_run") is True:
            data["goalRun"] = True
        if metadata.get("goalTerminal") is True:
            data["goalNotice"] = True
        if isinstance(metadata.get("usage"), dict) and metadata["usage"]:
            final_message["usage"] = metadata["usage"]
        if metadata.get("model"):
            data["model"] = str(metadata["model"])
        if metadata.get("aborted") is True:
            data["aborted"] = True
        duration_ms = metadata.get("duration_ms")
        if isinstance(duration_ms, (int, float)) and not isinstance(duration_ms, bool):
            data["durationMs"] = max(0, int(duration_ms))
        payload = {
            "type": "event",
            "event": "chat",
            "data": data,
        }
        payload = self._scoped_event(payload)
        if metadata.get("goal_run") is True:
            await self._push_session_chat_event(session_key, data)
        else:
            for ws in list(self._ws_clients.values()):
                try:
                    await self._ws_send(ws, payload)
                except Exception:
                    pass  # closed socket — best effort
        if isinstance(goal_snapshot, dict):
            await self.broadcast_goal_updated(session_key, goal_snapshot)

    async def _push_session_chat_event(
        self,
        session_key: str,
        data: dict[str, Any],
    ) -> None:
        payload = self._scoped_event({"type": "event", "event": "chat", "data": data})
        targets = [ws for ws in self._session_targets(session_key) if not ws.closed]
        if targets:
            await asyncio.gather(*(self._ws_send(ws, payload) for ws in targets))
            return
        for ws in list(self._ws_clients.values()):
            try:
                await self._ws_send(ws, payload)
            except Exception:
                pass

    async def broadcast_agent_state(self, state: str) -> None:
        """Push the agent's turn-level state to every browser provider.

        Called by the agent loop at turn boundaries so a provider can show
        a presence cue (an edge animation, a busy tab, etc.) for the
        FULL duration of a turn — including LLM reasoning gaps between
        tool calls — instead of only while a tool round-trip is in flight.

        States: "active" | "idle". Best-effort: closed sockets are skipped
        silently and never raise out of this method.
        """
        if not self._browser_provider_clients:
            return
        payload = {
            "type": "event",
            "event": "agent_state",
            "data": {"state": state},
        }
        payload = self._scoped_event(payload)
        for client_id in list(self._browser_provider_clients):
            ws = self._ws_clients.get(client_id)
            if ws is None or ws.closed:
                continue
            try:
                await self._ws_send(ws, payload)
            except Exception as e:
                logger.debug(f"agent_state push to {client_id} failed: {e}")

    async def _ws_rpc_error(
        self,
        ws: web.WebSocketResponse,
        rpc_id: str,
        code: str,
        message: str,
        *,
        retryable: bool | None = None,
    ) -> None:
        error: dict[str, Any] = {"code": code, "message": message}
        if retryable is not None:
            error["retryable"] = retryable
        if self._own_reply(rpc_id, {"error": error}):
            return
        await self._ws_send(
            ws,
            {
                "type": "rpc",
                "id": rpc_id,
                "error": error,
            },
        )

    # ------------------------------------------------------------------
    # RPC: authenticated shared profile services
    # ------------------------------------------------------------------

    async def _ws_rpc_shared_invoke(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        from flowly.runtime_capabilities import resolve_runtime_capabilities
        from flowly.shared_service import SharedServiceError, invoke_shared_service

        # A named runtime must reverse-RPC to its authenticated owner.  Serving
        # this against its profile-local stores would silently fork user data.
        if not resolve_runtime_capabilities().owns_shared_board:
            return await self._ws_rpc_error(
                ws,
                rpc_id,
                "SHARED_SERVICE_NOT_OWNER",
                "Shared services are available only through the primary runtime.",
            )
        try:
            result = await invoke_shared_service(
                params,
                board_store=self.board_store,
                board_orchestrator=self.board_orchestrator,
                artifact_store=self.artifact_store,
                artifact_on_change=self._shared_artifact_on_change,
            )
        except SharedServiceError as exc:
            return await self._ws_rpc_error(ws, rpc_id, exc.code, exc.message)
        await self._ws_rpc_reply(ws, rpc_id, result)

    # ------------------------------------------------------------------
    # RPC: artifacts
    # ------------------------------------------------------------------

    async def _ws_rpc_artifacts_list(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        limit = max(1, min(int(params.get("limit", 50)), 200))
        include_internal = bool(params.get("includeInternal", False))
        include_content = bool(params.get("includeContent", True))
        results = self.artifact_store.list(
            type=params.get("type"),
            pinned=params.get("pinned"),
            search=params.get("search"),
            session_key=params.get("sessionKey"),
            limit=limit,
            offset=params.get("offset", 0),
            include_internal=include_internal,
        )
        if not include_content:
            results = [artifact_summary(a) for a in results]
        await self._ws_rpc_reply(ws, rpc_id, {"artifacts": results})

    async def _ws_rpc_artifacts_get(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        artifact = self.artifact_store.get(params.get("id", ""))
        if not artifact:
            return await self._ws_rpc_error(ws, rpc_id, "NOT_FOUND", "Artifact not found")
        await self._ws_rpc_reply(ws, rpc_id, {"artifact": artifact})

    async def _ws_rpc_artifacts_create(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        art_type = params.get("type", "")
        title = params.get("title", "")
        content = params.get("content", "")
        if not art_type or not title or not content:
            return await self._ws_rpc_error(
                ws, rpc_id, "INVALID_REQUEST", "type, title, content required"
            )
        artifact = self.artifact_store.create(
            type=art_type,
            title=title,
            content=content,
            pinned=params.get("pinned", False),
            dashboard_size=params.get("dashboardSize", "medium"),
            tags=params.get("tags"),
            session_key=params.get("sessionKey"),
        )
        await self._broadcast_artifact_event("artifact.created", artifact)
        await self._ws_rpc_reply(ws, rpc_id, {"artifact": artifact})

    async def _ws_rpc_artifacts_update(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        artifact_id = params.get("id", "")
        if not artifact_id:
            return await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "id required")
        artifact = self.artifact_store.update(
            artifact_id,
            title=params.get("title"),
            content=params.get("content"),
            pinned=params.get("pinned"),
            dashboard_size=params.get("dashboardSize"),
            tags=params.get("tags"),
        )
        if not artifact:
            return await self._ws_rpc_error(ws, rpc_id, "NOT_FOUND", "Artifact not found")
        await self._broadcast_artifact_event("artifact.updated", artifact)
        await self._ws_rpc_reply(ws, rpc_id, {"artifact": artifact})

    async def _ws_rpc_artifacts_delete(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        artifact_id = params.get("id", "")
        if not artifact_id:
            return await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "id required")
        scope = self.artifact_store.control_scope(artifact_id)
        deleted = self.artifact_store.delete(artifact_id)
        if not deleted:
            return await self._ws_rpc_error(ws, rpc_id, "NOT_FOUND", "Artifact not found")
        access = EventAccess(scopes=(scope,), canonical=False) if scope is not None else EventAccess(blocked=True)
        with event_access_scope(access):
            await self._broadcast_artifact_event("artifact.deleted", {"id": artifact_id})
        await self._ws_rpc_reply(ws, rpc_id, {"ok": True})

    async def _ws_rpc_artifacts_pin(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        artifact_id = params.get("id", "")
        pinned = params.get("pinned", True)
        if not artifact_id:
            return await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "id required")
        artifact = self.artifact_store.pin(artifact_id, pinned)
        if not artifact:
            return await self._ws_rpc_error(ws, rpc_id, "NOT_FOUND", "Artifact not found")
        await self._broadcast_artifact_event("artifact.updated", artifact)
        await self._ws_rpc_reply(ws, rpc_id, {"artifact": artifact})

    async def _ws_rpc_artifacts_versions(
        self, ws: web.WebSocketResponse, rpc_id: str, params: dict
    ) -> None:
        if not self.artifact_store:
            return await self._ws_rpc_error(ws, rpc_id, "UNAVAILABLE", "Artifacts not enabled")
        artifact_id = params.get("id", "")
        if not artifact_id:
            return await self._ws_rpc_error(ws, rpc_id, "INVALID_REQUEST", "id required")
        versions = self.artifact_store.get_versions(artifact_id)
        await self._ws_rpc_reply(ws, rpc_id, {"versions": versions})

    async def _broadcast_subagent_event(self, event_name: str, data: dict) -> None:
        """A slow observer must not delay other observers or task execution."""
        async def send(ws: web.WebSocketResponse) -> None:
            name, payload = client_event(event_name, data, self._subagent_event_versions.get(ws, 1))
            await asyncio.wait_for(self._ws_send(ws, {
                "type": "event", "event": name, "data": payload,
            }), timeout=1)
        await asyncio.gather(
            *(send(ws) for ws in list(self._ws_clients.values())),
            return_exceptions=True,
        )

    async def _broadcast_compaction_event(self, data: dict) -> None:
        """Push a compaction event to clients watching that session.

        Compaction is a property of one conversation, so a blanket broadcast
        put another chat's (or a cron run's) compaction notice into every open
        transcript. Clients still filter defensively, but the server should not
        be sending them the event in the first place.
        """
        event = {"type": "event", "event": "compaction", "data": data}
        session_key = str(data.get("sessionKey") or "")
        targets = [ws for ws in self._session_targets(session_key) if not ws.closed] if session_key else []
        if targets:
            await asyncio.gather(*(self._ws_send(ws, event) for ws in targets))
            return
        # No live socket bound to this session (a client that connected but
        # hasn't sent yet, or a rebind in flight). Fall back to everyone —
        # a redundant notice beats a missing one, and clients filter on
        # sessionKey anyway.
        await self._broadcast_clients(event)

    async def broadcast_tool_event(self, event_name: str, data: dict) -> None:
        """Push tool lifecycle event (``tool.start`` / ``tool.complete``)
        to all connected WS clients. Wired into the agent loop via
        ``agent.tool_callback`` by the gateway bootstrapper.
        """
        event = {"type": "event", "event": event_name, "data": data}
        await self._broadcast_clients(event)

    async def _broadcast_artifact_event(self, event_name: str, data: dict) -> None:
        """Push artifact event to all connected WS clients."""
        event = {"type": "event", "event": event_name, "data": data}
        await self._broadcast_clients(event)

    async def broadcast_cron_event(self, event_name: str, data: dict) -> None:
        """Push a cron lifecycle event (``cron.completed``) to all connected
        WS clients. Wired into ``CronService.on_complete`` by the gateway
        bootstrapper so desktop clients can surface a native OS notification
        when a scheduled job finishes. Fire-and-forget: a failure here must
        never affect cron execution (the caller wraps it in try/except).
        """
        event = {"type": "event", "event": event_name, "data": data}
        await self._broadcast_clients(event)

    async def _announce_stopping(self) -> None:
        """Tell connected apps the gateway is going down, and whether it returns.

        A dropped connection alone cannot say which it is: a settings change
        restarts the gateway in a second, a stop does not come back. Desktop
        keeps the agents (they run alongside this gateway) through a restart
        and stops them at once on a stop. Best effort: a crash says nothing,
        and an app that misses this falls back to a short grace.
        """
        from flowly import self_restart
        from flowly.integrations.service_control import restart_requested

        restarting = self._restarting or restart_requested() or self_restart.requested()
        try:
            await asyncio.wait_for(
                self.broadcast_event("gateway.stopping", {"restarting": restarting}),
                timeout=1.0,
            )
        except Exception as exc:  # noqa: BLE001 — stopping must never fail on a goodbye
            logger.debug("Could not announce the gateway stopping: {}", exc)

    async def broadcast_event(self, event_name: str, data: dict) -> None:
        """Push a generic event to all connected WS clients.

        Used by transport mirrors that already own an event envelope, such as
        the web relay channel forwarding lightweight chat liveness to desktop.
        """
        event = {"type": "event", "event": event_name, "data": data}
        await self._broadcast_clients(event)

    @staticmethod
    def _profile_subscription_uses_default(
        subscription: _ProfileClientSubscription,
    ) -> bool:
        # A host-owned group may include the primary profile. Group RPC is the
        # authenticated lease that keeps its private in-process event feed
        # alive; without it the primary response completes in the runtime but
        # the room remains stuck in ``running`` for remote/iOS clients. The
        # directory draws the main agent among the others, from its tool
        # activity, which only that feed produces.
        return subscription.rooms or subscription.directory or "default" in subscription.profiles or any(
            profile == "default" for profile, _session in subscription.conversations
        )

    @staticmethod
    def _profile_subscription_owner(client_id: str) -> str:
        return f"gateway:{client_id}"

    def _remove_profile_client_subscription(self, client_id: str) -> None:
        subscription = self._profile_client_subscriptions.pop(client_id, None)
        if (
            subscription is not None
            and self._profile_subscription_uses_default(subscription)
            and self._profile_host is not None
        ):
            self._profile_host.release_default_events(
                self._profile_subscription_owner(client_id)
            )

    def _bind_profile_client_request(
        self,
        client_id: str,
        method: str,
        params: Any,
    ) -> None:
        """Derive an event subscription only from an authenticated RPC."""
        subscription = self._profile_client_subscriptions.get(client_id)
        if subscription is None:
            subscription = _ProfileClientSubscription()
            self._profile_client_subscriptions[client_id] = subscription
        self._profile_client_subscriptions.move_to_end(client_id)
        while (
            len(self._profile_client_subscriptions)
            > _PROFILE_CLIENT_SUBSCRIPTION_LIMIT
        ):
            evicted_id, evicted = self._profile_client_subscriptions.popitem(
                last=False
            )
            if (
                self._profile_subscription_uses_default(evicted)
                and self._profile_host is not None
            ):
                self._profile_host.release_default_events(
                    self._profile_subscription_owner(evicted_id)
                )

        used_default_before = self._profile_subscription_uses_default(subscription)
        if method in {"profiles.capabilities", "profiles.list", "profiles.statuses"}:
            subscription.directory = True
        if method in PROFILE_ROOM_METHODS:
            subscription.rooms = True
        if not isinstance(params, dict):
            return
        if method in PROFILE_ROOM_METHODS:
            event_mode = params.get("eventMode")
            if event_mode in {"full-v1", "delta-v1"}:
                subscription.room_event_mode = event_mode
        profile = str(params.get("name") or "").strip()
        if profile != "default" and not _valid_profile_id(profile):
            return
        if method in {"profiles.connect", "profiles.stop", "profiles.rpc"}:
            if (
                profile not in subscription.profiles
                and len(subscription.profiles)
                >= _PROFILE_PROFILES_PER_CLIENT_LIMIT
            ):
                subscription.profiles.pop()
            subscription.profiles.add(profile)

        if method == "profiles.rpc":
            inner_params = params.get("params")
            try:
                _inner_method, validated_params = validate_profile_rpc(
                    params.get("method"), inner_params
                )
            except ProfileHostError:
                return
            # A home call binds its conversation too: the introduction it
            # starts streams there, before any history read binds it.
            session_key = (
                profile_rpc_session_key(_inner_method, validated_params)
                if isinstance(validated_params, dict)
                else ""
            )
            released = (
                profile_rpc_unwatched_key(_inner_method, validated_params)
                if isinstance(validated_params, dict)
                else ""
            )
            if released:
                # This client no longer follows that subagent's turns.
                subscription.conversations.discard((profile, released))
            if session_key and len(session_key) <= 256 and "\x00" not in session_key:
                binding = (profile, session_key)
                if (
                    binding not in subscription.conversations
                    and len(subscription.conversations)
                    >= _PROFILE_CONVERSATIONS_PER_CLIENT_LIMIT
                ):
                    subscription.conversations.pop()
                subscription.conversations.add(binding)

        uses_default_after = self._profile_subscription_uses_default(subscription)
        if self._profile_host is not None:
            if not used_default_before and uses_default_after:
                self._profile_host.retain_default_events(
                    self._profile_subscription_owner(client_id)
                )
            elif used_default_before and not uses_default_after:
                self._profile_host.release_default_events(
                    self._profile_subscription_owner(client_id)
                )

    async def _broadcast_profile_host_event(self, data: dict[str, Any]) -> None:
        """Forward an isolated event only to explicitly bound clients."""
        profile = str(data.get("profile") or "")
        event_type = str(data.get("type") or "")
        payload = data.get("data")
        event_data = payload if isinstance(payload, dict) else {}
        session_key = str(event_data.get("sessionKey") or "")
        run_id = str(event_data.get("runId") or "")
        if not session_key and run_id:
            session_key = self._profile_run_subscriptions.get(
                (profile, run_id), ""
            )
            if session_key:
                # Preserve the canonical scope for clients sharing one host
                # socket across multiple profile conversations.
                data = {**data, "data": {**event_data, "sessionKey": session_key}}

        targets: set[str] = set()
        for client_id, subscription in tuple(
            self._profile_client_subscriptions.items()
        ):
            # A tool's activity is for the roster: the conversation's own
            # readers have the full tool events already.
            if event_type in ("directory", "tool.activity") and subscription.directory:
                targets.add(client_id)
            elif event_type in {"connection", "error", "needsInput", "objectives.changed"} and (
                subscription.directory
                or profile in subscription.profiles
                or any(
                    candidate == profile
                    for candidate, _session in subscription.conversations
                )
            ):
                targets.add(client_id)
            elif session_key and (
                profile, session_key
            ) in subscription.conversations:
                targets.add(client_id)

        if event_type.startswith("subagent."):
            async def send_task(ws: web.WebSocketResponse) -> None:
                versions = self._profile_subagent_event_versions.get(ws, {})
                name, body = client_event(event_type, event_data, versions.get(profile, 1))
                await asyncio.wait_for(self._ws_send(ws, {
                    "type": "event", "event": "profile.event",
                    "data": {**data, "type": name, "data": body},
                }), timeout=1)
            sockets = [ws for client_id, ws in self._ws_clients.items()
                       if client_id in targets or profile in self._profile_subagent_event_versions.get(ws, {})]
            await asyncio.gather(*(send_task(ws) for ws in sockets), return_exceptions=True)
            return
        event = self._scoped_event({"type": "event", "event": "profile.event", "data": data})
        for client_id in sorted(targets):
            ws = self._ws_clients.get(client_id)
            if ws is not None:
                await self._ws_send(ws, event)

        if (
            run_id
            and event_type == "chat"
            and event_data.get("state") in {"final", "aborted", "error"}
        ):
            self._profile_run_subscriptions.pop((profile, run_id), None)

    async def _broadcast_profile_room_event(self, data: dict[str, Any]) -> None:
        """Forward groups only to authenticated clients that opened the surface."""
        for client_id, subscription in tuple(self._profile_client_subscriptions.items()):
            if not subscription.rooms:
                continue
            ws = self._ws_clients.get(client_id)
            if ws is not None:
                payload = data
                if subscription.room_event_mode == "delta-v1":
                    payload = dict(data)
                    room = data.get("room")
                    if isinstance(room, dict):
                        compact_room = dict(room)
                        messages = compact_room.pop("messages", None)
                        if isinstance(messages, list):
                            compact_room.setdefault("messageCount", len(messages))
                            compact_room.setdefault(
                                "latestMessage", messages[-1] if messages else None
                            )
                        payload["room"] = compact_room
                event = {"type": "event", "event": "profile.room", "data": payload}
                await self._ws_send(ws, event)

    async def _broadcast_profile_workflow_event(self, data: dict[str, Any]) -> None:
        """Forward workflow updates only to authenticated clients that asked about workflows."""
        event = {"type": "event", "event": WORKFLOW_EVENT, "data": data}
        for client_id, subscription in tuple(self._profile_client_subscriptions.items()):
            if not subscription.workflows:
                continue
            ws = self._ws_clients.get(client_id)
            if ws is not None:
                await self._ws_send(ws, event)

    async def _handle_profile_host_internal_frame(self, frame: dict[str, Any]) -> None:
        """Resolve private default-profile RPCs or forward their live events."""
        if frame.get('type') == 'event':
            from flowly.live_voice.authority import VoiceAuthorityError

            frame = self._scoped_event(frame)
            try:
                if not frame.access.permits(frame.access.producer()):
                    return
            except VoiceAuthorityError:
                return
        if frame.get("type") == "rpc":
            future = self._profile_host_rpc_pending.get(str(frame.get("id") or ""))
            if future is None or future.done():
                return
            error = frame.get("error")
            if isinstance(error, dict):
                future.set_exception(ProfileHostError(
                    str(error.get("code") or "PROFILE_RPC_FAILED"),
                    str(error.get("message") or "Profile operation failed."),
                    retryable=bool(error.get("retryable", False)),
                ))
            else:
                future.set_result(frame.get("result"))
            return
        if self._profile_host is not None:
            await self._profile_host.handle_primary_frame(frame)
        if (
            frame.get("type") == "event"
            and frame.get("event") == "chat"
            and isinstance(frame.get("data"), dict)
            and frame["data"].get("state") in {"final", "aborted", "error"}
        ):
            run_id = str(frame["data"].get("runId") or "")
            if run_id:
                self._profile_host_active_runs.discard(run_id)
                self._profile_host_terminal_runs[run_id] = None
                self._profile_host_terminal_runs.move_to_end(run_id)
                while len(self._profile_host_terminal_runs) > 256:
                    self._profile_host_terminal_runs.popitem(last=False)
            self._sync_profile_host_socket()

    async def _profile_host_primary_rpc(
        self,
        method: str,
        params: dict[str, Any],
        timeout: float,
    ) -> Any:
        """Run a default-profile RPC through the exact normal gateway path."""
        socket = self._profile_host_socket
        if socket is None or socket.closed:
            raise ProfileHostError(
                "DEFAULT_PROFILE_UNAVAILABLE",
                "The default profile is not available.",
                retryable=True,
            )
        request_id = secrets.token_urlsafe(18)
        future = asyncio.get_running_loop().create_future()
        self._profile_host_rpc_pending[request_id] = future
        if method == "chat.send":
            self._profile_host_pending_chats += 1
            self._sync_profile_host_socket()
        try:
            await self._handle_ws_rpc(socket, self._profile_host_client_id, {
                "type": "rpc",
                "id": request_id,
                "method": method,
                "params": params,
            })
            result = await asyncio.wait_for(future, timeout=timeout)
            if method == "chat.send" and isinstance(result, dict):
                run_id = str(result.get("runId") or "")
                if run_id and run_id not in self._profile_host_terminal_runs:
                    self._profile_host_active_runs.add(run_id)
            return result
        except asyncio.TimeoutError as exc:
            raise ProfileHostError(
                "PROFILE_RPC_TIMEOUT",
                "The default profile operation timed out.",
                retryable=True,
            ) from exc
        finally:
            self._profile_host_rpc_pending.pop(request_id, None)
            if method == "chat.send":
                self._profile_host_pending_chats = max(
                    0, self._profile_host_pending_chats - 1
                )
                self._sync_profile_host_socket()

    def _set_profile_host_primary_event_lease(self, active: bool) -> None:
        self._profile_host_external_events = active
        self._sync_profile_host_socket()

    def _sync_profile_host_socket(self) -> None:
        socket = self._profile_host_socket
        if socket is None or socket.closed:
            return
        should_listen = (
            self._profile_host_external_events
            or self._profile_host_pending_chats > 0
            or bool(self._profile_host_active_runs)
        )
        if should_listen:
            self._ws_clients[self._profile_host_client_id] = socket  # type: ignore[assignment]
        else:
            self._release_profile_host_socket(force=True)

    def _release_profile_host_socket(self, *, force: bool = False) -> None:
        if not force and (
            self._profile_host_external_events
            or self._profile_host_pending_chats > 0
            or self._profile_host_active_runs
        ):
            return
        self._ws_clients.pop(self._profile_host_client_id, None)
        socket = self._profile_host_socket
        if socket is not None:
            self._forget_session_socket(socket)

    # ------------------------------------------------------------------
    # HTTP: artifacts
    # ------------------------------------------------------------------

    async def _handle_artifacts_list(self, request: web.Request) -> web.Response:
        params = dict(request.query)
        limit = max(1, min(int(params.get("limit", 50)), 200))
        include_internal = params.get("includeInternal") == "true"
        include_content = params.get("includeContent", "true").lower() == "true"
        results = self.artifact_store.list(
            type=params.get("type"),
            pinned=params.get("pinned") == "true" if "pinned" in params else None,
            search=params.get("search"),
            session_key=params.get("sessionKey"),
            limit=limit,
            offset=int(params.get("offset", 0)),
            include_internal=include_internal,
        )
        if not include_content:
            results = [artifact_summary(a) for a in results]
        return web.json_response({"artifacts": results})

    async def _handle_artifacts_get(self, request: web.Request) -> web.Response:
        artifact_id = request.match_info["id"]
        artifact = self.artifact_store.get(artifact_id)
        if not artifact:
            return web.json_response({"error": "Not found"}, status=404)
        return web.json_response({"artifact": artifact})

    async def _handle_artifacts_versions(self, request: web.Request) -> web.Response:
        artifact_id = request.match_info["id"]
        versions = self.artifact_store.get_versions(artifact_id)
        return web.json_response({"versions": versions})

    # ------------------------------------------------------------------
    # Tick loop — periodic health pings to connected WS clients
    # ------------------------------------------------------------------

    async def _tick_loop(self) -> None:
        """Send periodic tick events to all connected desktop clients."""
        while True:
            try:
                await asyncio.sleep(10)
                if not self._ws_clients:
                    continue
                tick = {"type": "event", "event": "tick"}
                for ws in list(self._ws_clients.values()):
                    await self._ws_send(ws, tick)
            except asyncio.CancelledError:
                break
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    async def start(self) -> None:
        """Start the HTTP + WebSocket server."""
        # Snapshot the checkout revision so risky hot-reloads can detect a
        # later git pull and ask for a restart instead of crashing on stale
        # modules. No-ops for non-git (PyPI / managed) installs.
        from flowly.gateway.code_skew import snapshot_boot_revision

        snapshot_boot_revision()
        self._app = self._create_app()
        # tcp_keepalive=False: aiohttp otherwise sets SO_KEEPALIVE on every
        # accepted socket in connection_made, which races on macOS when a client
        # connects then immediately drops (e.g. the reconnect storm after a
        # config-change gateway restart) and spams "OSError: [Errno 22] Invalid
        # argument". We rely on application-level heartbeats, so OS keepalive is
        # unnecessary; disabling it removes the benign-but-noisy tracebacks.
        self._runner = web.AppRunner(self._app, tcp_keepalive=False, access_log_class=_AccessLogger)
        await self._runner.setup()
        self._site = self._make_site()
        try:
            await self._site.start()
        except OSError as e:
            # address already in use — errno differs per OS:
            #   48=macOS, 98=Linux, 10048=Windows (WSAEADDRINUSE). Without the
            #   Windows code, a second gateway on a busy port dumped a raw
            #   aiohttp/asyncio traceback instead of this hint.
            if e.errno in (48, 98, 10048):
                raise SystemExit(
                    f"\nPort {self.port} is already in use.\n"
                    f"The gateway service is probably already running.\n\n"
                    f"  flowly service status    — check running service\n"
                    f"  flowly service stop      — stop it first\n"
                    f"  flowly service restart   — restart it\n"
                ) from None
            raise
        # Port 0 asks the OS for an unused ephemeral port. Publish the actual
        # bound value before any readiness signal or control advertisement.
        # aiohttp exposes the listening sockets on the underlying server after
        # ``TCPSite.start``; all sockets for this site share the same port.
        if self.port == 0:
            server = getattr(self._site, "_server", None)
            sockets = list(getattr(server, "sockets", None) or [])
            if not sockets:
                raise RuntimeError("gateway started without a listening socket")
            self.port = int(sockets[0].getsockname()[1])
        external = getattr(self, "_external_mcp_service", None)
        if external is not None:
            external.local_endpoint = f"http://127.0.0.1:{self.port}/mcp"
        if self.on_chat_message:
            self._tick_task = asyncio.create_task(self._tick_loop())
        # Advertise the MCP control endpoint for `flowly mcp serve`.
        if self._advertise_control and self.on_send and self._control_token:
            try:
                from flowly.mcp.server.control import write_api_file

                write_api_file(self.host, self.port, self._control_token)
            except Exception as exc:  # pragma: no cover
                logger.debug("MCP control advertise failed: {}", exc)
        notable("gateway.started", address=f"{'https+http' if self._serves_tls() else 'http'}://{self.host}:{self.port}")
        # On a root host this profile's screen admits only this gateway's
        # cgroup to its browser (agent_scope); publish it before any agent run.
        from flowly.desktop_runtime.agent_scope import record_agent_cgroup

        record_agent_cgroup(get_flowly_home())
        if self._profile_host is not None:
            self._profile_host.start_keeping_agents()
            # Resumes interrupted runs and brings flows' schedules in step
            # (only when workflows are on), now that the gateway answers.
            self._profile_host.start_workflows()
        if self.on_chat_message:
            logger.info(f"Desktop WebSocket available at ws://{self.host}:{self.port}/ws")

    def _tls_info(self) -> dict[str, Any]:
        """`gateway.tls`: whether other machines reach it encrypted, and the key's pin."""
        if not self._serves_tls():
            return {"tls": False}
        identity = self._tls_identity
        return {"tls": True, "pin": identity.pin, "fingerprint": identity.fingerprint,
                "plainRemote": self._allow_plain_remote}

    def _serves_tls(self) -> bool:
        return isinstance(self._site, SniffingSite)

    def _make_site(self) -> web.BaseSite:
        """TLS and plain HTTP on the one port when it has its own key, else plain HTTP."""
        identity = self._tls_identity
        if identity is not None:
            loop = asyncio.get_running_loop()
            try:
                # The first-byte peek needs a selector loop (not Windows' proactor).
                probe = socket.socket()
                try:
                    loop.add_reader(probe.fileno(), lambda: None)
                    loop.remove_reader(probe.fileno())
                finally:
                    probe.close()
            except (NotImplementedError, AttributeError):
                logger.warning("[Gateway] This system's event loop cannot tell TLS from HTTP: connections stay unencrypted.")
            else:
                return SniffingSite(
                    self._runner, self.host, self.port,
                    ssl_context=identity.server_context(),
                    allow_plain_remote=self._allow_plain_remote,
                )
        return web.TCPSite(self._runner, self.host, self.port)

    async def stop(self) -> None:
        """Stop the server and clean up."""
        await self._announce_stopping()
        if self._profile_host is not None:
            await self._profile_host.shutdown()
        self._profile_client_subscriptions.clear()
        self._profile_run_subscriptions.clear()
        self._profile_host_external_events = False
        self._profile_host_pending_chats = 0
        self._profile_host_active_runs.clear()
        self._release_profile_host_socket(force=True)
        for future in self._profile_host_rpc_pending.values():
            if not future.done():
                future.set_exception(ProfileHostError(
                    "HOST_STOPPED", "The profile host is shutting down."
                ))
        self._profile_host_rpc_pending.clear()
        # Withdraw the MCP control endpoint advertisement.
        if self.on_send and self._control_token:
            try:
                from flowly.mcp.server.control import remove_api_file

                remove_api_file()
            except Exception:
                pass
        if self._tick_task:
            self._tick_task.cancel()
            try:
                await self._tick_task
            except asyncio.CancelledError:
                pass
        # Cancel any in-flight chat tasks.
        active_tasks = list(self._active_tasks.values())
        for task in active_tasks:
            task.cancel()
        await asyncio.gather(*active_tasks, return_exceptions=True)
        self._active_tasks.clear()
        # Close all WebSocket connections. A restart says so in the close code:
        # a host gateway waits for its agent to come back instead of stopping it.
        from flowly import self_restart

        restarting = self_restart.requested()
        for ws in list(self._ws_clients.values()):
            if restarting:
                await ws.close(code=self_restart.RESTART_CLOSE_CODE)
            else:
                await ws.close()
        self._ws_clients.clear()
        if self._site:
            await self._site.stop()
        if self._runner:
            await self._runner.cleanup()
        notable("gateway.stopped")
