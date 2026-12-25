"""Transport-agnostic feature RPC handlers.

These implement the desktop/iOS feature RPCs (connections, config, memory, kg,
sessions, audit, persona, provider, skills, assistants, pairing) with **no
coupling to a transport**. Both the relay channel (``flowly.channels.web``) and
the direct gateway (``flowly.gateway.server``) call them and wrap the returned
``dict`` in their own JSON-RPC reply envelope. "Write once, serve over relay +
gateway."

Contract
--------
* Each handler returns a plain JSON-serialisable ``dict`` (the RPC ``result``)
  or raises :class:`FeatureRpcError` for a structured error (``code`` +
  ``message``). Any other exception propagates; the transport maps it to an
  INTERNAL error and logs it.
* Mutations that need a gateway restart to apply (channel/tool config) return
  ``{"willRestart": bool}`` but **do not** restart. The transport ACKs the
  client first, then schedules the restart, because the restart bounces the
  very process the connection lives in — awaiting it would cut the socket
  before the reply flushed.
* Handlers read the same on-disk state under ``~/.flowly`` the local TUI/CLI
  use, so a remote client sees exactly what the bot itself sees. Read paths use
  ``mode=ro`` sqlite and never mutate; write paths are explicit.

Sync vs async
-------------
Most handlers are synchronous. Long-running handlers and handlers that probe
integrations may be ``async``; dispatchers support both forms.
"""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path
from typing import Any

from flowly.live_voice.service import METHODS as _VOICE_METHODS
from flowly.profile import get_flowly_home

# Integration categories a remote client may view/edit. ``provider`` (LLM keys)
# has its own surface; ``system`` is internal. ``media`` (FAL image generation)
# is a generic card — masked key + model picker — so it renders through the same
# field-by-type path as channels/tools with no client change.
CONNECTION_CATEGORIES = ("channel", "tool", "voice", "media", "web_search")
_PAIRING_CHANNELS = ("telegram", "whatsapp", "imessage")


class FeatureRpcError(Exception):
    """Structured RPC error — the transport maps ``code``/``message`` into its
    own error envelope (and does not log it as a crash)."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


_chat_steering_callback = None
_steering_receipt_lookup = None


def set_chat_steering_callback(callback, receipt_lookup=None) -> None:
    """``callback`` steers a running reply (``AgentLoop.steer_chat``);
    ``receipt_lookup(session_key, message_id)`` reads a steer already
    accepted (``AgentLoop.steering_receipt``), so a resent message is
    answered with its first acceptance (see :func:`steer_running_turn`)."""
    global _chat_steering_callback, _steering_receipt_lookup
    _chat_steering_callback = callback
    _steering_receipt_lookup = receipt_lookup


def _steerable(params: dict) -> bool:
    """A message that can join a running reply as guidance: plain words or
    files from the person. A voice call's request, a setup answer, a slash
    command and a turn a subagent reports keep their own turn. So does a
    group's turn: joined to an earlier one, its answer would come back as that
    one's, made with that one's tools."""
    if params.get("turnOrigin") == "group":
        return False
    if params.get("origin") is not None or params.get("voiceMode") or params.get("setupAnswer") is not None:
        return False
    message = params.get("message", "")
    if not isinstance(message, str) or message.lstrip().startswith("/"):
        return False
    attachments = params.get("attachments") or []
    return bool(message.strip() or attachments)


def abort_target(params: dict) -> dict | None:
    """The run a Stop is for: the one named, else whatever runs in the conversation.

    A client stops its conversation without knowing the run (Grok's
    ``interruptAgentRun``): it may hold a stale or guessed run id, which made
    Stop do nothing (2026-10-27). None when nothing runs there.
    """
    run_id = params.get("runId")
    if isinstance(run_id, str) and run_id.strip():
        return params
    session_key = params.get("sessionKey")
    if not isinstance(session_key, str) or not session_key:
        return None
    from flowly.agent import inflight

    active = inflight.get(session_key)
    if not active or not active.get("runId"):
        return None
    return {**params, "runId": active["runId"]}


def steer_running_turn(session_key: str, params: dict, command_status=None) -> dict | None:
    """A message sent while its conversation's reply is still running joins
    that reply as guidance (``run_steering``): it is in the conversation at
    once and the agent reads it at its next step, instead of a turn queued
    behind the reply.

    Returns the ``chat.send`` acknowledgement, or None when no running reply
    takes it (none runs, it is ending, the message keeps its own turn, this
    runtime has no steering): the caller then sends it as its own turn.

    A message sent again (a lost acknowledgement) is answered with its first
    acceptance and never becomes a second turn; ``command_status(session_key,
    run_id)`` gives the status of the reply it joined."""
    from flowly.agent import inflight
    from flowly.agent.run_steering import SteeringError

    key = params.get("idempotencyKey")
    if _chat_steering_callback is None or not isinstance(key, str) or not key.strip():
        return None
    if _steering_receipt_lookup is not None:
        earlier = _steering_receipt_lookup(session_key, key)
        if isinstance(earlier, dict) and isinstance(earlier.get("runId"), str):
            run_id = earlier["runId"]
            active = inflight.get(session_key)
            if active and active.get("runId") == run_id:
                status = "running"
            else:
                status = ((command_status(session_key, run_id) if command_status else None) or {}).get("status") or "completed"
            return {"accepted": True, "steered": True, "replayed": True, "runId": run_id, "status": status, "messageId": key}
    if not _steerable(params):
        return None
    active = inflight.get(session_key)
    if not active or not isinstance(active.get("runId"), str):
        return None
    try:
        receipt = _chat_steering_callback({
            "runId": active["runId"], "sessionKey": session_key, "idempotencyKey": key,
            "message": params.get("message", ""), "attachments": params.get("attachments") or [],
        })
    except SteeringError as exc:
        if exc.code in {"RUN_NOT_ACTIVE", "STEERING_LIMIT"}:
            return None
        raise
    return {"accepted": True, "steered": True, "runId": receipt.get("runId", active["runId"]),
            "status": "running", "messageId": key}


def chat_steer(params: dict) -> dict:
    from flowly.agent.run_steering import SteeringError
    if _chat_steering_callback is None:
        raise FeatureRpcError("UNAVAILABLE", "Guidance is unavailable in this runtime.")
    try:
        return _chat_steering_callback(params)
    except SteeringError as exc:
        if exc.code in {"RUN_NOT_ACTIVE", "STEERING_LIMIT"}:
            # A definite refusal is different from a lost ACK: the original
            # local queue can continue normally without resubmitting guidance.
            return {"accepted": False, "code": exc.code, "runId": params.get("runId"),
                    "sessionKey": params.get("sessionKey"), "messageId": params.get("idempotencyKey")}
        raise FeatureRpcError(exc.code, str(exc)) from exc


# ── Shared on-disk locations ────────────────────────────────────────────────


def workspace_dir() -> Path:
    """Workspace root on the bot host (``~/.flowly/workspace``)."""
    return get_flowly_home() / "workspace"


def audit_dir() -> Path:
    return get_flowly_home() / "audit"


def state_db(filename: str) -> Path:
    """Resolve a state sqlite file against the gateway's canonical state dir.

    The live agent and the CLI both write profile state directly under
    ``get_flowly_home()``.  Older builds may have left databases under the
    workspace, so retain those as read-compatible fallbacks — but never let a
    stray/empty legacy database shadow the canonical store when both exist.
    """
    home = get_flowly_home()
    canonical = home / filename
    if canonical.exists():
        return canonical

    candidates = [
        home / "workspace" / ".flowly_state" / filename,
        home / "workspace" / filename,
    ]
    for c in candidates:
        if c.exists():
            return c
    return canonical


# ── Connections (integration cards: channels / tools / voice / media) ───────


def _secret_preview(value: Any) -> str:
    """Return a non-reusable PASSWORD preview with at most four suffix chars."""
    text = str(value or "")
    if not text:
        return ""
    suffix = text[-4:] if len(text) > 4 else ""
    return f"••••••••…{suffix}" if suffix else "••••••••"


async def connections_list() -> dict:
    """List integration cards with masked PASSWORD fields + live probe status."""
    from flowly.integrations.registry import list_cards
    from flowly.integrations.config_io import read_card_values
    from flowly.integrations.cards import FieldType

    out = []
    for card in (c for c in list_cards() if c.category in CONNECTION_CATEGORIES):
        values = read_card_values(card)
        masked = {
            f.key: (
                "••••••••"
                if (f.type == FieldType.PASSWORD and values.get(f.key))
                else values.get(f.key)
            )
            for f in card.fields
        }
        secret_previews = {
            f.key: _secret_preview(values.get(f.key))
            for f in card.fields
            if f.type == FieldType.PASSWORD and values.get(f.key)
        }
        probe_status: str | None = None
        probe_detail = ""
        if card.probe:
            try:
                probe = await card.probe(values)
                probe_status = probe.status
                probe_detail = probe.detail
            except Exception:
                probe_status = None
        out.append(
            {
                "key": card.key,
                "label": card.label,
                "category": card.category,
                "enabled": bool(values.get("enabled", False)),
                "connected": probe_status == "ok",
                "probeStatus": probe_status or "unknown",
                "probeDetail": probe_detail,
                "values": masked,
                # Additive, display-only metadata. Keep ``values`` at the exact
                # legacy mask so older Desktop/iOS clients never mistake a
                # suffix preview for a replacement credential on save.
                "secretPreviews": secret_previews,
                "fields": [
                    {
                        "key": f.key,
                        "label": f.label,
                        "type": f.type.value,
                        "required": f.required,
                        "placeholder": f.placeholder,
                        "help": f.help,
                        "choices": f.choices,
                        # Optional richer editor hint; absent for every existing
                        # field, so old clients see the payload they always did.
                        **({"picker": f.picker} if f.picker else {}),
                    }
                    for f in card.fields
                ],
                "needsRestart": card.needs_gateway_restart,
            }
        )
    return {"connections": out}


def connections_secret_get(params: dict) -> dict:
    """Return exactly one PASSWORD value after an explicit authenticated RPC.

    Full credentials deliberately never ride along with ``connections.list``;
    callers must name both the card and field they intend to reveal.
    """
    from flowly.integrations.cards import FieldType
    from flowly.integrations.config_io import read_card_values
    from flowly.integrations.registry import get_card

    key = str(params.get("key") or "").strip()
    field_key = str(params.get("field") or "").strip()
    if not key or not field_key:
        raise FeatureRpcError("INVALID_PARAMS", "key and field are required")

    card = get_card(key)
    if not card or card.category not in CONNECTION_CATEGORIES:
        raise FeatureRpcError("NOT_FOUND", f"unknown connection: {key}")

    field = next((candidate for candidate in card.fields if candidate.key == field_key), None)
    if field is None:
        raise FeatureRpcError("NOT_FOUND", f"unknown connection field: {field_key}")
    if field.type != FieldType.PASSWORD:
        raise FeatureRpcError("INVALID", "only password fields can be revealed")

    value = read_card_values(card).get(field_key)
    return {"value": str(value or "")}


def connections_set(params: dict) -> dict:
    """Apply a channel/integration's values (or clear it). Returns
    ``{"ok": True, "willRestart": bool}`` — the caller schedules the restart."""
    from flowly.integrations.registry import get_card
    from flowly.integrations.config_io import (
        CardValidationError,
        read_card_values,
        apply_card_values,
        clear_card,
    )

    key = params.get("key", "")
    card = get_card(key)
    if not card or card.category not in CONNECTION_CATEGORIES:
        raise FeatureRpcError("NOT_FOUND", f"unknown connection: {key}")

    if params.get("clear"):
        clear_card(card)
    else:
        values = params.get("values") or {}
        if not isinstance(values, dict):
            raise FeatureRpcError("INVALID", "values must be an object")
        merged = read_card_values(card)
        merged.update(values)
        try:
            apply_card_values(card, merged)
        except CardValidationError as exc:
            # A bad field value would brick config.json at next boot — reject it
            # with a clear message instead of corrupting the file + losing the save.
            raise FeatureRpcError("INVALID", f"rejected: {exc}") from exc

    will_restart = bool(card.needs_gateway_restart and params.get("restart", True))
    return {"ok": True, "willRestart": will_restart}


# ── MCP servers (manage external Model Context Protocol servers) ─────────────
#
# Thin transport-agnostic wrappers over flowly.integrations.mcp_io (the same
# primitives the TUI /mcp modal uses). Changes to mcpServers take effect at the
# next agent boot, so mutations are restart-aware like connections.set.


_mcp_connection_service = None


def set_mcp_connection_runtime(registry_provider, reload_config=None, *, external_provider=None) -> None:
    """Bind owner connection operations to this exact profile runtime."""
    from flowly.config.loader import get_config_path
    from flowly.mcp.connections import MCPConnectionService

    global _mcp_connection_service
    if _mcp_connection_service is not None:
        raise RuntimeError("Close the previous MCP connection service before rebinding")
    _mcp_connection_service = MCPConnectionService(
        get_config_path(), registry_provider, reload_config, external_provider=external_provider,
    )


async def close_mcp_connection_runtime() -> None:
    global _mcp_connection_service
    service = _mcp_connection_service
    if service is not None:
        await service.close()
        if _mcp_connection_service is service:
            _mcp_connection_service = None


def mcp_capabilities() -> dict:
    from flowly.mcp.oauth import oauth_available
    from flowly.mcp.oauth_handoff import IOS_OAUTH_REDIRECT_URI, ANDROID_OAUTH_REDIRECT_URI

    available = _mcp_connection_service is not None and not _mcp_connection_service.manager._closed
    native_oauth = available and oauth_available()
    return {
        "version": 1, "connectionSetup": available,
        "nativeOAuth": native_oauth, "liveReconfigure": available,
        "oauthCallbackModes": ["desktop_loopback", "ios_https", "android_https"] if native_oauth else [],
        "oauthRedirectUris": {"ios": IOS_OAUTH_REDIRECT_URI, "android": ANDROID_OAUTH_REDIRECT_URI} if native_oauth else {},
        "explicitPermissions": available, "setupTimeoutSeconds": 600,
        "chatSetup": available,
        "externalAgentAccess": bool(available and _mcp_connection_service.external is not None
                                    and not _mcp_connection_service.external._closed),
    }


def _mcp_connection_handler(action: str):
    async def handle(params: dict) -> dict:
        from flowly.mcp.setup import MCPSetupError

        service = _mcp_connection_service
        if service is None:
            raise FeatureRpcError("UNAVAILABLE", "Start or update this agent to manage MCP connections")
        try:
            return await service.invoke(action, params)
        except MCPSetupError as exc:
            # Electron preserves a rejected IPC message but not custom error
            # fields. Keep the code recoverable across every owner transport.
            raise FeatureRpcError(exc.code, f"[{exc.code}] {exc}") from None
    return handle


def _mcp_entry_dict(e) -> dict:
    """Serialise an ``MCPServerEntry`` for the wire (camelCase)."""
    return {
        "name": e.name,
        "transport": e.transport,
        "enabled": e.enabled,
        "auth": e.auth,
        "toolFilter": e.tool_filter,
        "source": e.source,
        "description": e.description,
        "status": e.status,
        "needsOauth": e.needs_oauth,
        "needsSecrets": e.needs_secrets,
        "secretFields": [
            {"name": f.name, "prompt": f.prompt, "secret": f.secret, "default": f.default}
            for f in (e.secret_fields or [])
        ],
        "error": e.error,
        "authorized": e.authorized,
        "runtimeState": e.runtime_state,
        "connected": e.connected,
        "reconnectCount": e.reconnect_count,
        "consecutiveFailures": e.consecutive_failures,
        "lastError": e.last_error,
        "lastFailureAt": e.last_failure_at,
        "stateChangedAt": e.state_changed_at,
        "protocolMode": e.protocol_mode,
        "protocolEra": e.protocol_era,
        "protocolVersion": e.protocol_version,
    }


def mcp_list() -> dict:
    """Configured MCP servers + installable catalog entries (same as TUI /mcp)."""
    from flowly.integrations.mcp_io import list_mcp_servers

    return {"servers": [_mcp_entry_dict(e) for e in list_mcp_servers()]}


def mcp_upsert(params: dict) -> dict:
    """Add or replace a manually-configured server. Restart-aware."""
    from flowly.integrations.mcp_io import upsert_mcp_server

    name = params.get("name") or ""
    config = params.get("config") or {}
    ok, message = upsert_mcp_server(name, config)
    if not ok:
        raise FeatureRpcError("INVALID", message)
    return {"ok": True, "message": message, "willRestart": bool(params.get("restart", True))}


def mcp_set_enabled(params: dict) -> dict:
    """Flip a configured server's ``enabled`` flag. Restart-aware."""
    from flowly.integrations.mcp_io import set_mcp_enabled

    name = params.get("name") or ""
    enabled = bool(params.get("enabled", True))
    try:
        set_mcp_enabled(name, enabled)
    except KeyError:
        raise FeatureRpcError("NOT_FOUND", f"unknown MCP server: {name}")
    return {"ok": True, "enabled": enabled, "willRestart": bool(params.get("restart", True))}


def mcp_remove(params: dict) -> dict:
    """Delete a configured server (+ its cached OAuth tokens). Restart-aware."""
    from flowly.integrations.mcp_io import remove_mcp_server

    name = params.get("name") or ""
    removed = remove_mcp_server(name)
    if not removed:
        raise FeatureRpcError("NOT_FOUND", f"unknown MCP server: {name}")
    return {"ok": True, "willRestart": bool(params.get("restart", True))}


def mcp_install(params: dict) -> dict:
    """Install a curated catalog entry (writing any collected secrets). Restart-aware."""
    from flowly.integrations.mcp_io import install_catalog_server

    name = params.get("name") or ""
    env_values = params.get("envValues") or params.get("env_values") or {}
    if not isinstance(env_values, dict):
        raise FeatureRpcError("INVALID", "envValues must be an object")
    ok, message = install_catalog_server(name, env_values)
    if not ok:
        raise FeatureRpcError("INVALID", message)
    # OAuth catalog entries still need a browser login before they connect.
    needs_oauth = "flowly mcp login" in message
    return {
        "ok": True,
        "message": message,
        "needsOauth": needs_oauth,
        "willRestart": bool(params.get("restart", True)),
    }


async def mcp_test(params: dict) -> dict:
    """Connect once and report tools — for a saved server (by ``name``) or an
    unsaved config (``config``, pre-save validation). Never restarts."""
    name = (params.get("name") or "").strip()
    config = params.get("config")
    interactive = bool(params.get("interactive"))

    if config:
        from flowly.config.loader import convert_keys
        from flowly.config.schema import MCPServerConfig
        from flowly.mcp.probe import probe_tool_names_async

        try:
            dump = MCPServerConfig(**convert_keys(config)).model_dump()
        except Exception as exc:
            raise FeatureRpcError("INVALID", f"invalid server config: {exc}")
        ok, tools, error = await probe_tool_names_async(
            name or "test",
            dump,
            interactive=interactive,
        )
    elif name:
        from flowly.integrations.mcp_io import _server_config_dump
        from flowly.mcp.probe import probe_tool_names_async

        dump = _server_config_dump(name)
        if dump is None:
            ok, tools, error = False, [], f"unknown MCP server {name!r}"
        else:
            ok, tools, error = await probe_tool_names_async(
                name,
                dump,
                interactive=interactive,
            )
    else:
        raise FeatureRpcError("INVALID", "name or config is required")
    return {"ok": ok, "tools": tools, "error": error}


async def mcp_oauth_start(params: dict) -> dict:
    """Run the OAuth browser flow for an OAuth-configured server on the bot host.

    Stages a new grant, then connects interactively (opens the browser
    on whichever host the bot runs on). Works cleanly for a **local** bot; for a
    remote/VPS bot the browser opens on the host, so the desktop should only
    offer this for local bots. Restart-aware on success so the agent reconnects
    with the fresh grant.
    """
    from flowly.integrations.mcp_io import _server_config_dump

    name = (params.get("name") or "").strip()
    if not name:
        raise FeatureRpcError("INVALID", "name is required")
    dump = _server_config_dump(name)
    if dump is None:
        raise FeatureRpcError("NOT_FOUND", f"unknown MCP server: {name}")
    if not dump.get("url"):
        raise FeatureRpcError("INVALID", f"{name} is stdio — OAuth applies to http servers")
    if dump.get("auth") != "oauth":
        raise FeatureRpcError("INVALID", f"{name} is not configured for OAuth (auth: oauth)")

    try:
        from flowly.mcp.oauth import (
            oauth_available,
            oauth_login,
        )
    except Exception as exc:
        raise FeatureRpcError("UNAVAILABLE", f"OAuth runtime not importable: {exc}")
    if not oauth_available():
        raise FeatureRpcError("UNAVAILABLE", "this 'mcp' SDK build lacks OAuth support")

    from flowly.mcp.probe import probe_message_async

    with oauth_login(name, dump["url"]) as login:
        ok, message = await probe_message_async(name, dump, interactive=True)
        if not ok:
            raise FeatureRpcError("AUTH_FAILED", message)
        try:
            login.commit()
        except (OSError, RuntimeError) as exc:
            raise FeatureRpcError("AUTH_FAILED", str(exc)) from None
    return {"ok": True, "message": message, "willRestart": bool(params.get("restart", True))}


# ── Config (raw config.json, deep-merge patch) ──────────────────────────────


def config_get() -> dict:
    """Return the raw config.json — same shape the desktop reads locally."""
    from flowly.config.loader import get_config_path
    from flowly.integrations.config_io import _load_raw_or_empty

    # Tolerate a transiently malformed config.json (the loader self-heals from
    # the same state via .bak) — never crash the remote Settings load.
    return {"config": _load_raw_or_empty(get_config_path())}


def _deep_merge(base: dict, patch: dict) -> dict:
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(base.get(k), dict):
            _deep_merge(base[k], v)
        else:
            base[k] = v
    return base


def config_set(params: dict) -> dict:
    """Deep-merge a config patch into config.json. Returns
    ``{"ok": True, "willRestart": bool}`` — caller schedules the restart.

    Writes through the integrations atomic writer: temp-file + ``os.replace``,
    a ``.bak`` of the previous file, and owner-only (0600 / Windows ACL) perms.
    config.json holds provider API keys, so a plain in-place write would both
    drop those perms and risk an unrecoverable half-written file on a crash."""
    from flowly.config.loader import get_config_path
    from flowly.integrations.config_io import _atomic_write_json, _load_raw_or_empty

    patch = params.get("config") or params.get("patch") or {}
    if not isinstance(patch, dict):
        raise FeatureRpcError("INVALID", "config patch must be an object")

    # A patch that names a model chooses it (AgentDefaults.auto_model), unless it
    # brings its own autoModel: that is the whole config sent back.
    chosen = patch.get("agents")
    chosen = chosen.get("defaults") if isinstance(chosen, dict) else None
    if isinstance(chosen, dict) and "model" in chosen:
        patch = _deep_merge({"agents": {"defaults": {"autoModel": ""}}}, patch)

    path = get_config_path()
    merged = _deep_merge(_load_raw_or_empty(path), patch)
    _atomic_write_json(path, merged)
    return {"ok": True, "willRestart": bool(params.get("restart"))}


# ── Owner presence (phone notifications) ───────────────────────────────────


def presence_report(params: dict) -> dict:
    """A Flowly Desktop says its user is at the computer: which kinds of
    notification it shows there (so the phone is not rung for them too), which
    conversations are on its screen and whether a voice call is on (so a
    request waiting there gives the owner a minute to answer it there).

    Accepted only from the owner's own connection: someone reaching this agent
    through shared voice access must not be able to silence the owner's
    phone. See :mod:`flowly.push.presence`.
    """
    from flowly.live_voice.authority import current_request_owner
    from flowly.push import presence

    if current_request_owner() is not None:
        raise FeatureRpcError("UNAVAILABLE", "Presence is reported by the owner's own connection.")
    try:
        presence.report(
            params.get("sourceId"),
            params.get("present") is True,
            params.get("kinds"),
            params.get("ttlSeconds"),
            watching=params.get("watching"),
            in_call=params.get("inCall"),
        )
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc)) from None
    return {"ok": True}


# ── Model tool access (safe settings projection) ───────────────────────────


def _tool_access_payload() -> dict:
    from flowly.agent.tools.routing import ALL_BUILTIN_TOOLSETS
    from flowly.config.loader import load_config

    cfg = load_config()
    registry = _tool_access_registry()
    toolsets: dict[str, str] = {}
    if registry is not None:
        try:
            toolsets = {
                str(name): str(toolset)
                for name, toolset in registry.get_toolsets().items()
                if str(name).strip() and str(toolset).strip()
            }
        except Exception:
            toolsets = {}

    disabled = {
        str(value).strip().lower()
        for value in cfg.tools.routing.disabled_toolsets
        if str(value).strip()
    }
    known = set(ALL_BUILTIN_TOOLSETS) | set(toolsets.values()) | disabled
    groups = []
    for name in sorted(known):
        tools = sorted(tool for tool, toolset in toolsets.items() if toolset == name)
        groups.append({
            "name": name,
            "enabled": name not in disabled,
            "available": bool(tools),
            "tools": tools,
        })
    return {
        "groups": groups,
        "disabledToolsets": sorted(disabled),
    }


def tools_access_get() -> dict:
    """Return the sanitized, live model-tool access policy."""
    return _tool_access_payload()


async def tools_access_set(params: dict) -> dict:
    """Replace the owner-controlled toolset denylist and apply it live.

    This is intentionally deny-only. Enabling a group merely removes the
    owner's extra block; it cannot bypass runtime ownership rules, unavailable
    integrations, per-turn capability grants, or platform safety boundaries.
    """
    import inspect

    from flowly.agent.tools.routing import ALL_BUILTIN_TOOLSETS
    from flowly.config.loader import load_config, save_config

    raw = params.get("disabledToolsets")
    if not isinstance(raw, list) or any(not isinstance(value, str) for value in raw):
        raise FeatureRpcError("INVALID", "disabledToolsets must be a list of names")

    registry = _tool_access_registry()
    live_toolsets: set[str] = set()
    if registry is not None:
        try:
            live_toolsets = {
                str(value).strip().lower()
                for value in registry.get_toolsets().values()
                if str(value).strip()
            }
        except Exception:
            live_toolsets = set()
    allowed = set(ALL_BUILTIN_TOOLSETS) | live_toolsets
    disabled = {value.strip().lower() for value in raw if value.strip()}
    unknown = sorted(disabled - allowed)
    if unknown:
        raise FeatureRpcError("INVALID", f"unknown tool groups: {', '.join(unknown)}")

    cfg = load_config()
    cfg.tools.routing.disabled_toolsets = sorted(disabled)
    save_config(cfg)

    will_restart = _tool_access_reload_cb is None
    if _tool_access_reload_cb is not None:
        try:
            result = _tool_access_reload_cb()
            if inspect.isawaitable(result):
                await result
            will_restart = False
        except Exception:
            will_restart = True

    return {
        "ok": True,
        "willRestart": will_restart,
        **_tool_access_payload(),
    }


# ── Optional local semantic tool routing ───────────────────────────────────


_semantic_tool_metrics_provider = None
_semantic_install_tasks: set[asyncio.Task[str]] = set()


def set_semantic_tool_metrics_provider(provider) -> None:
    """Register the live agent's ``() -> recommendation metrics`` accessor."""

    global _semantic_tool_metrics_provider
    _semantic_tool_metrics_provider = provider


def _semantic_tool_metrics() -> dict:
    if _semantic_tool_metrics_provider is None:
        return {}
    try:
        value = _semantic_tool_metrics_provider()
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def semantic_tool_routing_status() -> dict:
    """Read the shared consent/install/recommendation state."""

    from flowly.agent.tools.semantic_feature import feature_status

    return feature_status(_semantic_tool_metrics())


def semantic_tool_routing_dismiss(params: dict) -> dict:
    """Persist a recommendation dismissal so every surface stops asking."""

    from flowly.agent.tools.semantic_feature import (
        feature_status,
        persist_semantic_preference,
    )

    current = feature_status(_semantic_tool_metrics())
    if current.get("enabled"):
        raise FeatureRpcError(
            "ALREADY_ENABLED",
            "semantic tool routing is already enabled; disable it explicitly instead",
        )
    metrics = _semantic_tool_metrics()
    persist_semantic_preference(
        consent="dismissed",
        enabled=False,
        dismissed_tool_count=int(metrics.get("deferredToolCount") or 0),
        dismissed_schema_tokens=int(metrics.get("deferredSchemaTokens") or 0),
    )
    return {**feature_status(_semantic_tool_metrics()), "ok": True, "willRestart": False}


def semantic_tool_routing_disable(params: dict) -> dict:
    """Disable inference without deleting the verified model cache."""

    from flowly.agent.tools.semantic_feature import (
        feature_status,
        persist_semantic_preference,
    )

    metrics = _semantic_tool_metrics()
    persist_semantic_preference(
        consent="dismissed",
        enabled=False,
        dismissed_tool_count=int(metrics.get("deferredToolCount") or 0),
        dismissed_schema_tokens=int(metrics.get("deferredSchemaTokens") or 0),
    )
    return {**feature_status(_semantic_tool_metrics()), "ok": True, "willRestart": True}


async def semantic_tool_routing_enable(params: dict) -> dict:
    """Explicitly install and enable the pinned local routing model."""

    from flowly.agent.tools.semantic_feature import (
        begin_install,
        feature_status,
        finish_install,
        install_semantic_model,
        persist_semantic_preference,
        semantic_runtime_available,
    )

    current = feature_status(_semantic_tool_metrics())
    if current.get("enabled"):
        return {**current, "ok": True, "willRestart": False}
    if not semantic_runtime_available():
        raise FeatureRpcError(
            "RUNTIME_UNAVAILABLE",
            "this Flowly build does not include the local semantic routing runtime",
        )
    if not begin_install():
        raise FeatureRpcError("INSTALL_IN_PROGRESS", "the local model is already downloading")

    # Remember the affirmative choice before network work starts. A crash or
    # failed download therefore resumes as an explicit retry, never another
    # unsolicited recommendation.
    persist_semantic_preference(consent="enabled", enabled=False)
    async def complete_install() -> str:
        try:
            await asyncio.to_thread(install_semantic_model)
            persist_semantic_preference(consent="enabled", enabled=True)
        except Exception as exc:
            from flowly.mcp.security import sanitize_error

            detail = sanitize_error(str(exc)).strip() or type(exc).__name__
            finish_install(detail)
            return detail
        finish_install()
        return ""

    # Relay/gateway transports cancel their request task when a WebSocket
    # disconnects. The verified download is owned by the bot process, not by
    # that transient socket: keep it alive so a network blip cannot strand the
    # process forever in INSTALL_IN_PROGRESS after the worker thread finishes.
    install_task = asyncio.create_task(
        complete_install(),
        name="semantic-tool-routing-install",
    )
    _semantic_install_tasks.add(install_task)
    install_task.add_done_callback(_semantic_install_tasks.discard)
    detail = await asyncio.shield(install_task)
    if detail:
        raise FeatureRpcError(
            "INSTALL_FAILED",
            f"the local semantic routing model could not be installed: {detail}",
        )

    return {
        **feature_status(_semantic_tool_metrics()),
        "ok": True,
        "willRestart": bool(params.get("restart", True)),
    }


# ── Pet (Petdex floating companion) ─────────────────────────────────────────


def _pet_err(exc: Exception) -> FeatureRpcError:
    return FeatureRpcError(getattr(exc, "code", "PET_ERROR"), getattr(exc, "message", str(exc)))


def pet_info(params: dict) -> dict:
    from flowly.pet import service

    try:
        return service.get_info()
    except service.PetServiceError as exc:
        raise _pet_err(exc) from exc


async def pet_gallery(params: dict) -> dict:
    from flowly.pet import service

    try:
        return await service.get_gallery()
    except service.PetServiceError as exc:
        raise _pet_err(exc) from exc


async def pet_select(params: dict) -> dict:
    from flowly.pet import service

    slug = (params.get("slug") or "").strip()
    if not slug:
        raise FeatureRpcError("INVALID", "slug is required")
    try:
        return await service.select(slug)
    except service.PetServiceError as exc:
        raise _pet_err(exc) from exc


def pet_disable(params: dict) -> dict:
    from flowly.pet import service

    return service.disable()


def pet_scale(params: dict) -> dict:
    from flowly.pet import service

    if "scale" not in params:
        raise FeatureRpcError("INVALID", "scale is required")
    try:
        return service.set_scale(params["scale"])
    except service.PetServiceError as exc:
        raise _pet_err(exc) from exc


async def pet_thumb(params: dict) -> dict:
    from flowly.pet import service

    slug = (params.get("slug") or "").strip()
    if not slug:
        raise FeatureRpcError("INVALID", "slug is required")
    try:
        return await service.get_thumb(slug)
    except service.PetServiceError as exc:
        raise _pet_err(exc) from exc


# ── Memory (entries + USER.md) ──────────────────────────────────────────────


def chat_inflight(params: dict) -> dict:
    """Partial text of a still-streaming run for this session, or null.

    Served over BOTH relay and direct gateway, so a client that left a
    chat mid-stream and came back can restore the live bubble instead of
    staring at a blank screen until the run finishes. ``sessionKey`` is
    the same key the client tags its chat.send with.
    """
    from flowly.agent.inflight import get as _inflight_get
    from flowly.session.commands import validate_chat_target

    try:
        validate_chat_target(params)
    except ValueError as exc:
        raise FeatureRpcError('TASK_TARGET_CHANGED', str(exc)) from exc

    session_key = (params.get("sessionKey") or "").strip()
    if _subagent_conversation_hidden(session_key):
        # A subagent's running turn is read by whoever may read the
        # conversation that started it; a conversation with no thread has none.
        return {"inflight": None, "plan": None, "compaction": None, "goal": None,
                "approvals": [], "clarifies": []}
    cur = _inflight_get(session_key) if session_key else None
    result: dict = {"inflight": cur}
    # Attach the current plan snapshot so a client that re-enters mid-turn
    # restores the plan bar too (not just the streaming bubble). The canonical
    # resume source is plan.get; this is a one-round-trip optimization.
    try:
        from flowly.plans.manager import get_plan_manager

        plan = get_plan_manager().get_current(session_key) if session_key else None
        result["plan"] = plan.public_view() if plan else None
    except Exception:
        result["plan"] = None
    # Same idea for compaction: a client reopening a chat while the agent is
    # summarising would otherwise see an idle transcript and a stalled turn.
    try:
        import time as _time

        from flowly.agent import compaction_status

        result["compaction"] = (
            compaction_status.get(session_key, _time.time()) if session_key else None
        )
    except Exception:
        result["compaction"] = None
    # Standing goals are durable and independent from the transient stream.
    # Returning the same snapshot as goal.get lets a reconnect restore the
    # objective, budget and wait state in this one existing handshake.
    try:
        result["goal"] = goal_get({"sessionKey": session_key})["goal"]
    except Exception:
        result["goal"] = None
    # A prompt the agent is parked on is announced once, as an event. A client
    # that reloaded or re-entered this chat after it fired has no other way to
    # learn it is still waiting, so the handshake carries the conversation's
    # open approvals and questions, serialized exactly like those events.
    result["approvals"], result["clarifies"] = _pending_prompts(session_key)
    # The steps the agent handed the person on its screen, waiting and settled:
    # a client draws the waiting one's card and every settled one's line from
    # this record (agent/tools/computer_handoff.py), never from its own memory.
    try:
        from flowly.agent.tools.computer_handoff import recent_steps

        result["screenSteps"] = recent_steps(get_flowly_home() / "desktop", session_key) if session_key else []
    except Exception:  # noqa: BLE001
        result["screenSteps"] = []
    return result


def _subagent_conversation_hidden(session_key: str) -> bool:
    """For ``subagent:<threadId>``: True when there is no such thread to read.

    Its readers are those of the conversation that started it: anyone else
    gets NOT_FOUND (raised). Any other key: False.
    """
    from flowly.agent.subagent_threads import THREAD_KEY_PREFIX, is_thread_id
    from flowly.session.keys import is_subagent_thread

    if not is_subagent_thread(session_key):
        return False
    thread_id = session_key[len(THREAD_KEY_PREFIX):]
    if not is_thread_id(thread_id):
        return True
    try:
        _subagent_thread({"threadId": thread_id})
    except FeatureRpcError as error:
        if error.code in ("NOT_FOUND", "SUBAGENT_THREAD_LEGACY", "UNAVAILABLE"):
            return True
        raise
    return False


def _pending_prompts(session_key: str) -> tuple[list[dict], list[dict]]:
    """Open approvals and questions of one conversation, oldest first.

    The managers' own listing already hides what the caller may not control,
    so an account-scoped request never sees another owner's prompt.
    """
    if not session_key:
        return [], []
    from loguru import logger

    approvals: list[dict] = []
    clarifies: list[dict] = []
    try:
        from flowly.exec.approval_manager import get_approval_manager
        from flowly.exec.wire import approval_to_wire

        approvals = [
            approval_to_wire(pending)
            for pending in sorted(get_approval_manager().list_pending(), key=lambda item: item.created_at)
            if pending.session_key == session_key
        ]
    except Exception as exc:  # noqa: BLE001 — the rest of the handshake still counts
        logger.debug(f"[chat.inflight] approvals unavailable: {exc}")
    try:
        from flowly.clarify.manager import get_clarify_manager
        from flowly.clarify.wire import clarify_to_wire

        clarifies = [
            clarify_to_wire(pending)
            for pending in sorted(get_clarify_manager().list_pending(), key=lambda item: item.created_at)
            if pending.session_key == session_key
        ]
    except Exception as exc:  # noqa: BLE001
        logger.debug(f"[chat.inflight] questions unavailable: {exc}")
    return approvals, clarifies


# Host-supplied live goal lookup. The disk fallback keeps the shared relay RPC
# useful in read-only processes, while the gateway binding guarantees the
# active profile's already-initialized manager remains canonical.
_goal_state_provider = None
_goal_generation_provider = None


def set_goal_state_provider(provider) -> None:
    global _goal_state_provider
    _goal_state_provider = provider


def set_goal_generation_provider(provider) -> None:
    global _goal_generation_provider
    _goal_generation_provider = provider


_goal_control_cb = None


def set_goal_control_callback(cb) -> None:
    """Register ``async (session_key, action) -> dict`` for goal.pause/resume.

    The chip's pause/play button drives these; they must run through the
    agent (state mutation + runtime cancel/wake + snapshot broadcast), not a
    bare store write that no runtime would notice.
    """
    global _goal_control_cb
    _goal_control_cb = cb


def _require_goal_access(session_key: str, *, goal_id: str | None = None) -> None:
    from flowly.goals.store import GoalStore
    from flowly.live_voice.authority import current_request_owner
    from flowly.session.ownership import require_rpc_session

    require_rpc_session('goal.get', {'sessionKey': session_key})
    if current_request_owner() is not None:
        # Host callbacks can have runtime effects before returning a snapshot.
        # Check the persisted original owner before invoking any such callback.
        store = GoalStore(get_flowly_home())
        if goal_id is None:
            store.get(session_key)
        else:
            store.get_generation(session_key, goal_id)


async def _goal_control(params: dict, action: str) -> dict:
    from flowly.session.commands import validate_chat_target

    try:
        validate_chat_target(params)
    except ValueError as exc:
        raise FeatureRpcError('TASK_TARGET_CHANGED', str(exc)) from exc
    if _goal_control_cb is None:
        raise FeatureRpcError("UNAVAILABLE", "goal control is not available")
    session_key = str(params.get("sessionKey") or "").strip()
    if not session_key:
        raise FeatureRpcError("INVALID_PARAMS", "sessionKey is required")
    if len(session_key) > 2_000:
        raise FeatureRpcError("INVALID_PARAMS", "sessionKey is too long")
    from flowly.goals.manager import GoalNotFoundError
    from flowly.goals.store import GoalStoreConflictError

    guard = {}
    if 'expectedGoalId' in params or 'expectedRevision' in params:
        goal_id, revision = params.get('expectedGoalId'), params.get('expectedRevision')
        if (not isinstance(goal_id, str) or not goal_id or len(goal_id) > 512
                or any(ord(c) < 32 for c in goal_id)
                or type(revision) is not int or revision < 0):
            raise FeatureRpcError('INVALID_PARAMS', 'A goal identity and revision are required together.')
        guard = {'expected_goal_id': goal_id, 'expected_revision': revision}

    _require_goal_access(session_key)
    try:
        return await _goal_control_cb(session_key, action, **guard)
    except GoalStoreConflictError as exc:
        raise FeatureRpcError('GOAL_STATE_CHANGED', 'The goal changed before this control could be applied.') from exc
    except GoalNotFoundError as exc:
        # A stale client can legitimately race a clear performed on another
        # surface. Keep that domain outcome on the structured RPC path so the
        # client can reconcile its chip without the gateway logging a crash.
        raise FeatureRpcError(
            "GOAL_NOT_FOUND",
            "No standing goal exists for this conversation.",
        ) from exc


async def goal_pause(params: dict) -> dict:
    """Pause a standing goal (chip button / client control)."""
    return await _goal_control(params, "pause")


async def goal_resume(params: dict) -> dict:
    """Resume a paused standing goal and wake the autonomous loop."""
    return await _goal_control(params, "resume")


async def goal_stop(params: dict) -> dict:
    """Finish a standing goal for good; clients drop the goal surface."""
    return await _goal_control(params, "stop")


def goal_get(params: dict) -> dict:
    """Return a conversation's durable standing-goal snapshot."""
    from flowly.session.commands import validate_chat_target

    try:
        validate_chat_target(params)
    except ValueError as exc:
        raise FeatureRpcError('TASK_TARGET_CHANGED', str(exc)) from exc
    session_key = str(params.get("sessionKey") or "").strip()
    if not session_key:
        raise FeatureRpcError("INVALID_PARAMS", "sessionKey is required")
    if len(session_key) > 2_000:
        raise FeatureRpcError("INVALID_PARAMS", "sessionKey is too long")

    if 'goalId' in params:
        goal_id = params['goalId']
        if (not isinstance(goal_id, str) or not 1 <= len(goal_id) <= 512
                or any(ord(char) < 32 or ord(char) == 127 for char in goal_id)):
            raise FeatureRpcError('INVALID_PARAMS', 'A valid goal identity is required.')
        _require_goal_access(session_key, goal_id=goal_id)
        if _goal_generation_provider is not None:
            proof = _goal_generation_provider(session_key, goal_id)
        else:
            from flowly.goals.store import GoalStore

            proof = GoalStore(get_flowly_home()).get_generation(session_key, goal_id)
        return {'sessionKey': session_key, 'goal': proof}

    _require_goal_access(session_key)
    if _goal_state_provider is not None:
        state = _goal_state_provider(session_key)
    else:
        from flowly.goals.store import GoalStore

        state = GoalStore(get_flowly_home()).get(session_key)
    return {
        "sessionKey": session_key,
        "goal": state.to_public_dict() if state is not None else None,
    }


# ── Compaction ──────────────────────────────────────────────────────────────

async def agent_home_get(params: dict) -> dict:
    from flowly.agent_home import AgentHomeError, resolve_home
    try:
        return await asyncio.to_thread(resolve_home, params)
    except AgentHomeError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc


async def agent_template_contents() -> dict:
    """What a template of this agent could carry (the share button's choices; flowly.templates.share)."""
    from flowly.templates.share import share_contents

    cron = _cron()
    jobs = cron.list_jobs(include_disabled=True) if cron is not None else []
    return await asyncio.to_thread(share_contents, jobs)


async def agent_template_export(params: dict) -> dict:
    """The recipe of what the owner chose to share, for the server to keep: ``{recipe, skipped}``."""
    from flowly.templates.recipe import RecipeError
    from flowly.templates.share import share_export

    cron = _cron()
    jobs = cron.list_jobs(include_disabled=True) if cron is not None else []
    try:
        return await asyncio.to_thread(share_export, params, jobs)
    except RecipeError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc


async def agent_home_setup(params: dict) -> dict:
    from flowly.agent_home import AgentHomeError, finish_setup
    try:
        return await asyncio.to_thread(finish_setup, params)
    except AgentHomeError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc


# Coroutine the direct gateway registers to run a named agent's introduction as
# a real streamed turn: ``async (run_id, prompt) -> bool``. It returns False when
# no client is watching the conversation to receive the stream; the caller then
# settles to the static welcome.
_introduction_runner = None
_introduction_tasks: set[asyncio.Task] = set()


def set_agent_introduction_runner(runner) -> None:
    global _introduction_runner
    _introduction_runner = runner


async def agent_home_introduce(params: dict) -> dict:
    """Start the agent's first message once. Transports without a streaming
    runner (or with nobody watching) settle to the static welcome instead."""
    from flowly.agent_home import AgentHomeError, claim_introduction, settle_introduction
    try:
        claim = await asyncio.to_thread(claim_introduction, params)
    except AgentHomeError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc
    if not claim["launch"]:
        return claim["state"]
    run_id = claim["runId"]
    runner = _introduction_runner

    async def run() -> None:
        from loguru import logger

        try:
            if runner is not None:
                await runner(run_id, claim["prompt"])
        except Exception:  # noqa: BLE001 — the fallback below still greets
            logger.exception("[agent-home] introduction turn {} failed", run_id)
        finally:
            # A turn that reached the agent was already settled inside its turn
            # lock (this is then a no-op). This covers every run that did not:
            # no runner, nobody watching, or a failure before the agent.
            try:
                await asyncio.to_thread(settle_introduction, run_id)
            except Exception:  # noqa: BLE001
                logger.exception("[agent-home] could not settle introduction {}", run_id)

    task = asyncio.create_task(run())
    _introduction_tasks.add(task)
    task.add_done_callback(_introduction_tasks.discard)
    return claim["state"]

# Coroutine the host registers so ``chat.compact`` can reach the agent.
# Signature: ``async (session_key, instructions) -> dict``.
_compact_cb = None


def set_compact_callback(cb) -> None:
    """Register the host's manual-compaction entry point."""
    global _compact_cb
    _compact_cb = cb


async def chat_compact(params: dict) -> dict:
    """Summarize a session's history on demand (the ``/compact`` command).

    Served over BOTH relay and direct gateway so every client compacts through
    the same call. Without it here, relay clients had to send ``/compact`` as
    chat text and parse the reply — same effect, different contract, and no
    structured result to render.
    """
    if _compact_cb is None:
        return {"success": False, "message": "Compaction is not available."}
    session_key = (params.get("sessionKey") or "").strip()
    if not session_key:
        return {"success": False, "message": "sessionKey is required."}
    instructions = (params.get("instructions") or "").strip() or None
    return await _compact_cb(session_key, instructions)


# ── Plan mode ───────────────────────────────────────────────────────────────

# Coroutine the host (gateway) registers so plan.resume can start a fresh agent
# turn for a paused/approved plan. Signature: ``async (session_key, plan_id) ->
# None``. Unset → plan.resume only flips state; the client sends a normal
# message to continue.
_plan_resume_cb = None


def set_plan_resume_callback(cb) -> None:
    """Register the host's plan-resume turn starter (gateway points this at a
    function that injects a synthetic resume turn)."""
    global _plan_resume_cb
    _plan_resume_cb = cb


def _plan_mgr():
    from flowly.plans.manager import get_plan_manager

    return get_plan_manager()


def plan_get(params: dict) -> dict:
    """Current plan snapshot for a session — the canonical resume source, called
    on chat open / reconnect."""
    session_key = (params.get("sessionKey") or "").strip()
    if not session_key:
        return {"plan": None}
    plan = _plan_mgr().get_current(session_key)
    return {"plan": plan.public_view() if plan else None}


def plan_list(params: dict) -> dict:
    session_key = (params.get("sessionKey") or "").strip()
    if not session_key:
        return {"plans": []}
    plans = _plan_mgr().list_for_session(session_key)
    return {"plans": [p.public_view() for p in plans]}


async def plan_resolve(params: dict) -> dict:
    """Approve / reject / revise a pending plan approval.

    Carries ``expectedRevision`` + ``decisionId`` so a two-device race resolves
    deterministically (first valid decision wins; the loser gets
    ``revision_conflict`` / ``already_resolved``) and a retried RPC is idempotent.
    """
    plan_id = (params.get("planId") or "").strip()
    decision = (params.get("decision") or "").strip()
    if not plan_id:
        raise FeatureRpcError("INVALID", "planId is required")
    if decision not in ("approve", "reject", "revise"):
        raise FeatureRpcError("INVALID", "decision must be approve|reject|revise")
    expected = params.get("expectedRevision")
    result = await _plan_mgr().resolve_approval(
        plan_id,
        decision,
        feedback=(params.get("feedback") or None),
        expected_revision=int(expected) if isinstance(expected, int) else None,
        decision_id=(params.get("decisionId") or None),
    )
    return {"resolved": result.ok, "reason": result.reason}


async def plan_resume(params: dict) -> dict:
    """Resume a paused/approved plan — flips it to executing and, if the host
    wired a resume callback, starts a fresh agent turn seeded with the plan."""
    plan_id = (params.get("planId") or "").strip()
    if not plan_id:
        raise FeatureRpcError("INVALID", "planId is required")
    plan = await _plan_mgr().resume(plan_id)
    if plan is None:
        raise FeatureRpcError("NOT_FOUND", "no resumable plan for that id")
    if _plan_resume_cb is not None:
        try:
            await _plan_resume_cb(plan.sessionKey, plan.id)
        except Exception as e:
            from loguru import logger

            logger.warning(f"[plan] resume callback failed: {e}")
    return {"plan": plan.public_view()}


async def plan_cancel(params: dict) -> dict:
    plan_id = (params.get("planId") or "").strip()
    if not plan_id:
        raise FeatureRpcError("INVALID", "planId is required")
    plan = await _plan_mgr().cancel(plan_id)
    return {"plan": plan.public_view() if plan else None}


def plan_mode_get(params: dict) -> dict:
    """Standing plan mode for a session — drives the client's mode badge."""
    session_key = (params.get("sessionKey") or "").strip()
    return {"sticky": bool(session_key) and _plan_mgr().is_sticky(session_key)}


def plan_mode_set(params: dict) -> dict:
    """Turn the standing plan mode on/off (the Shift+Tab-style mode cycle)."""
    session_key = (params.get("sessionKey") or "").strip()
    if not session_key:
        raise FeatureRpcError("INVALID", "sessionKey is required")
    sticky = bool(params.get("sticky"))
    _plan_mgr().set_sticky(session_key, sticky)
    return {"sticky": sticky}


async def memory_editor(action: str, params: dict) -> dict:
    import asyncio
    return await asyncio.to_thread(_memory_editor_sync, action, params)


def _memory_editor_sync(action: str, params: dict) -> dict:
    from flowly.config.loader import load_config
    from flowly.memory.editor import dispatch_editor, MemoryEditorError
    try:
        return dispatch_editor(action, params, load_config().workspace_path, state_db("memory_governance.sqlite3"))
    except MemoryEditorError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from None
    except TimeoutError:
        raise FeatureRpcError("MEMORY_BUSY", "Memory is busy. Retry the save.") from None


def memory_entries() -> dict:
    """MEMORY.md date-stamped blocks + USER.md — the desktop listMemories()
    shape."""
    ws = workspace_dir()
    memory_path = ws / "memory" / "MEMORY.md"
    user_path = ws / "USER.md"

    entries: list[dict] = []
    if memory_path.exists():
        from flowly.memory.summary import extract_manual_content

        # The governed generated region duplicates what memory.gov_list
        # returns and is regenerated on every refresh — only the freeform
        # (human/agent-appended) blocks are entries.
        raw = extract_manual_content(memory_path.read_text(encoding="utf-8"))
        # Split on each ``<!-- YYYY-MM-DD HH:MM -->`` marker (kept with the
        # block that follows it), mirroring the desktop parser.
        for block in re.split(r"(?=<!--\s*\d{4}-\d{2}-\d{2})", raw):
            if not block.strip():
                continue
            m = re.search(r"<!--\s*(\d{4}-\d{2}-\d{2}\s*\d{2}:\d{2})\s*-->", block)
            date = m.group(1).strip() if m else ""
            content = re.sub(r"<!--.*?-->\s*", "", block, flags=re.DOTALL).strip()
            if content:
                entries.append({"date": date, "content": content})

    user = user_path.read_text(encoding="utf-8") if user_path.exists() else None
    return {"memory": entries, "user": user}


def memory_update_user(params: dict) -> dict:
    """Overwrite USER.md (the user profile) on the bot host."""
    content = params.get("content")
    if not isinstance(content, str):
        raise FeatureRpcError("INVALID", "content must be a string")
    ws = workspace_dir()
    ws.mkdir(parents=True, exist_ok=True)
    from flowly.config.transaction import config_write_lock
    from flowly.memory.editor import atomic_write
    with config_write_lock(ws / "USER.md"):
        atomic_write(ws / "USER.md", content)
    return {"ok": True}


# ── Memory governance (review queue / stats / accept / reject / …) ──────────


def _open_memory_gov():
    # The panel's accept/reject/correct keep the graph in agreement, as the
    # agent's own facade does (open_memory_governance wires the mirror).
    from flowly.memory.coordinator import open_memory_governance

    return open_memory_governance(get_flowly_home(), workspace_dir(),
                                  governance_db=state_db("memory_governance.sqlite3"),
                                  kg_path=state_db("knowledge_graph.sqlite3"))


def _obsidian_cfg():
    """Return the resolved ObsidianConfig from config.json, or None."""
    from flowly.config.loader import load_config

    cfg = load_config()
    return getattr(getattr(cfg, "integrations", None), "obsidian", None)


def obsidian_rpc(action: str, params: dict) -> dict:
    """Obsidian vault RPC: search the vault and report status.

    Settings (enable / vault path / policy) flow through ``connections.list``
    and ``connections.set`` on the Obsidian integration card. Review/accept of
    vault-derived memory candidates flow through the ``memory.*`` methods.
    """
    cfg = _obsidian_cfg()
    if cfg is None or not getattr(cfg, "enabled", False):
        if action == "status":
            return {"configured": False, "enabled": False}
        raise FeatureRpcError("NOT_CONFIGURED", "Obsidian integration is disabled")

    from flowly.obsidian.tools import ObsidianRuntime
    from flowly.obsidian.vault import VaultNotConfigured, VaultPermissionDenied

    state_dir = state_db("obsidian_index.sqlite").parent
    rt = ObsidianRuntime(cfg, state_dir)

    if action == "status":
        try:
            root = rt.root()
        except VaultPermissionDenied as exc:
            return {
                "configured": False,
                "enabled": True,
                "permissionDenied": True,
                "detail": str(exc),
            }
        except VaultNotConfigured as exc:
            return {"configured": False, "enabled": True, "detail": str(exc)}
        return {"configured": True, "enabled": True, "vaultPath": str(root)}

    if action == "search":
        query = (params.get("query") or "").strip()
        if not query:
            raise FeatureRpcError("INVALID", "query required")
        try:
            rt.root()
        except VaultPermissionDenied as exc:
            raise FeatureRpcError("PERMISSION_DENIED", str(exc))
        except VaultNotConfigured as exc:
            raise FeatureRpcError("NOT_CONFIGURED", str(exc))
        try:
            n = int(params.get("max_results") or params.get("maxResults") or 6)
        except (TypeError, ValueError):
            n = 6
        n = max(1, min(n, 20))
        return {"results": rt.index().search(query, max_results=n)}

    raise FeatureRpcError("INVALID", f"unknown obsidian action: {action}")


async def obsidian_rpc_async(action: str, params: dict) -> dict:
    """``obsidian_rpc`` on a worker thread: it reads the vault's files, which
    can be slow (iCloud), and must never hold up the event loop."""
    return await asyncio.to_thread(obsidian_rpc, action, params)


def _replaced_chain(gov, item, *, limit: int = 10) -> list[dict]:
    """The memories ``item`` took the place of, newest first."""
    out: list[dict] = []
    seen = {item.id}
    prev_id = item.supersedes
    while prev_id and prev_id not in seen and len(out) < limit:
        seen.add(prev_id)
        prev = gov.get_item(prev_id)
        if prev is None:
            break
        out.append({"id": prev.id, "text": prev.text, "until": prev.updated_at})
        prev_id = prev.supersedes
    return out


def memory_gov(action: str, params: dict) -> dict:
    """Memory governance — review queue, stats, and the accept/reject/correct/
    feedback mutations. Reuses the same MemoryGovernance the local TUI/CLI use.
    """
    mg = _open_memory_gov()
    if action == "list":
        # Default to ACTIVE: this is the "your memories" list. Without a filter
        # list_items returns every status (incl. rejected/superseded), which made
        # a deleted (rejected) item linger in the panel — "delete didn't work".
        # The review queue (needs_review) is fetched separately via memory.review.
        items = mg.list_items(status=params.get("status") or "active")
        hidden = set(mg.stats().get("not_in_prompt") or [])
        out = []
        for item in items:
            d = item.to_dict()
            # What this memory took the place of, newest first ("lives in
            # Leeds" ← "lives in Manchester"), and whether the agent sees it.
            d["replaced"] = _replaced_chain(mg.gov, item)
            d["notInPrompt"] = item.id in hidden
            out.append(d)
        return {"items": out}
    if action == "kept_out":
        # What the gate turned away lately, for "kept out of memory" on the
        # Memory page. A secret is logged by its reason only.
        limit = max(1, min(int(params.get("limit") or 50), 200))
        return {"items": [
            {"at": r["at"], "reason": r["reason"], "text": r["text"], "quote": r["quote"],
             "origin": r["origin"]}
            for r in mg.gov.gate_log(limit=limit)
        ]}
    if action == "review":
        # Every agent answers for itself; the apps gather all agents into one
        # list, so each answer says whose it is.
        # Old memories the cleanup queued carry its reasons, for their own
        # heading ("older memories: clear them?") and "clear all".
        from flowly.memory.cleanup import cleanup_reasons

        # Only apps that know the list ask for it ({cleanup: true}): an older
        # app would show them as plain questions, and its "Reject" would keep
        # the owner from ever saying the same thing again.
        queued = cleanup_reasons(mg.gov)
        with_cleanup = params.get("cleanup") is True
        items = []
        for item in mg.review_queue():
            d = item.to_dict()
            if item.id in queued:
                if not with_cleanup:
                    continue
                d["cleanup"] = True
                d["cleanupReasons"] = queued[item.id]
            items.append(d)
        return {"items": items, "agent": _memory_agent()}
    if action == "cleanupClear":
        # The owner clears old memories from the cleanup list (one, or all
        # shown): they go stale, never rejected; other ids are skipped.
        from flowly.memory.cleanup import clear_cleanup

        ids = params.get("ids")
        if not isinstance(ids, list) or not ids or not all(isinstance(i, str) and i for i in ids):
            raise FeatureRpcError("INVALID", "ids required")
        return {"cleared": clear_cleanup(mg, ids)}
    if action == "recent":
        # What reached memory without a tap (the owner said it plainly), for
        # "added to memory · undo".
        from datetime import datetime, timedelta, timezone
        try:
            days = max(1, min(int(params.get("days") or 7), 90))
        except (TypeError, ValueError):
            days = 7
        since = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        items = []
        for item, reason in mg.gov.recently_added(since):
            if item.privacy_level == "secret":
                continue
            items.append({**item.to_dict(), "addedReason": reason})
        return {"items": items, "agent": _memory_agent()}
    if action == "undo":
        # Taking back what was saved without asking: the owner's "no", so the
        # same memory is not proposed again.
        item_id = params.get("id", "")
        if not item_id:
            raise FeatureRpcError("INVALID", "id required")
        item = mg.reject(item_id, reason="user_undo")
        _refresh_memory_md(mg)
        return {"item": item.to_dict() if item else None}
    if action == "stats":
        s = mg.stats()
        if isinstance(s, dict) and "needs_review" not in s and "review_queue" in s:
            s = {**s, "needs_review": s.get("review_queue", 0)}
        if isinstance(s, dict):
            # needs_review counts the questions; the cleanup list apart.
            from flowly.memory.cleanup import cleanup_reasons

            queued = len(cleanup_reasons(mg.gov))
            s = {**s, "needs_review": max(0, int(s.get("needs_review") or 0) - queued), "cleanup": queued}
            # What learning could not do, for the Memory page (camelCase like
            # the item fields).
            kept_out = dict(s.get("kept_out") or {})
            s = {**s, "unreadMessages": int(s.get("unread_messages") or 0), "keptOut": kept_out,
                 "keptOutTotal": sum(kept_out.values()),
                 "notInPrompt": len(s.get("not_in_prompt") or [])}
        return {"stats": s}
    if action in ("accept", "reject"):
        item_id = params.get("id", "")
        if not item_id:
            raise FeatureRpcError("INVALID", "id required")
        if action == "reject":
            # "No" to an old memory the cleanup queued clears it: stale, not
            # a rejection the gate would hold against the owner's own words.
            from flowly.memory.cleanup import clear_cleanup

            if clear_cleanup(mg, [item_id]):
                item = mg.gov.get_item(item_id)
                _refresh_memory_md(mg)
                return {"item": item.to_dict() if item else None}
        item = getattr(mg, action)(item_id)
        _refresh_memory_md(mg)
        return {"item": item.to_dict() if item else None}
    if action == "correct":
        item_id = params.get("id", "")
        text = params.get("text", "")
        if not item_id or not text:
            raise FeatureRpcError("INVALID", "id and text required")
        item = mg.correct(item_id, text, confidence=params.get("confidence"))
        _refresh_memory_md(mg)
        return {"item": item.to_dict() if item else None}
    if action == "feedback":
        item_id = params.get("id", "")
        if not item_id:
            raise FeatureRpcError("INVALID", "id required")
        item = mg.ingest_feedback(
            item_id,
            bool(params.get("helpful", False)),
            params.get("note", ""),
        )
        _refresh_memory_md(mg)
        return {"item": item.to_dict() if item else None}
    raise FeatureRpcError("INVALID", f"unknown memory action: {action}")


def _memory_agent() -> dict:
    """Which agent this memory belongs to, for lists that gather agents."""
    try:
        from flowly.profile import current_profile_display_name, current_profile_name

        return {"id": current_profile_name(), "name": current_profile_display_name()}
    except Exception:  # noqa: BLE001 — a list without a name still works
        return {"id": "", "name": ""}


def _refresh_memory_md(mg) -> None:
    """An owner's decision reaches the agent's next prompt: MEMORY.md (which
    the prompt reads) is rebuilt at once instead of at some later write."""
    try:
        mg.refresh()
    except Exception as exc:  # noqa: BLE001 — the decision itself is saved
        from loguru import logger
        logger.warning(f"[memory-gov] MEMORY.md refresh after a panel action failed: {type(exc).__name__}")


def _consolidate_run(dry_run: bool) -> dict:
    """Blocking LLM-propose + apply memory cleanup. Mirrors
    ``flowly memory consolidate``: resolve the active provider, stream a
    proposal (streaming dodges the Flowly proxy's 504 on long completions),
    then apply merge/supersede/stale through governance. Runs in a worker
    thread (see :func:`memory_consolidate`) so the inner ``asyncio.run`` has no
    running loop to clash with."""
    import asyncio
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.memory.consolidate import ANSWER_TOKENS, PROMPT, Consolidator, parse_operations
    from flowly.memory.governance import GovernanceStore
    from flowly.memory.coordinator import MemoryGovernance
    from flowly.memory.kg_mirror import SqliteKGMirror
    from flowly.agent.memory import MemoryStore

    config = load_config()
    ap = resolve_active_provider(config)
    if ap is None:
        raise FeatureRpcError("NO_PROVIDER", "No LLM provider configured")
    model = config.agents.defaults.model

    kg_path = state_db("knowledge_graph.sqlite3")

    def _kg_summary() -> str:
        if not kg_path.exists():
            return ""
        try:
            from flowly.memory.knowledge_graph import KnowledgeGraph

            return KnowledgeGraph(str(kg_path)).summary(max_entities=20)
        except Exception:
            return ""

    def _propose(ctx: dict):
        from flowly.providers.factory import build_provider

        provider = build_provider(ap, default_model=model, config=config)
        prompt = PROMPT.replace("{context}", json.dumps(ctx, ensure_ascii=False, indent=2))

        from flowly.providers.background import background_answer

        return parse_operations(asyncio.run(background_answer(
            provider, prompt, model=model, max_tokens=ANSWER_TOKENS, temperature=0.1, label="consolidate",
        )))

    gov = GovernanceStore(state_db("memory_governance.sqlite3"))
    mirror = SqliteKGMirror(str(kg_path)) if kg_path.exists() else None
    consolidator = Consolidator(
        gov,
        _propose,
        kg_mirror=mirror,
        memory_store=MemoryStore(workspace_dir()),
        kg_summary_fn=_kg_summary,
    )
    ops, res = consolidator.run(dry_run=dry_run)
    if dry_run:
        output = f"{len(ops)} proposed (dry-run — nothing applied)"
    elif ops:
        output = f"merged={res.merged} superseded={res.superseded} staled={res.staled} skipped={res.skipped}"
    else:
        output = "Nothing to consolidate."
    return {
        "ok": True,
        "output": output,
        "dryRun": dry_run,
        "operations": [
            {"op": o.op, "itemId": o.item_id, "intoId": o.into_id, "reason": o.reason} for o in ops
        ],
    }


async def memory_consolidate(params: dict) -> dict:
    """``memory.consolidate`` — LLM-propose + apply memory cleanup over either
    transport (the desktop's "Clean now"). Offloaded to a thread so the event
    loop isn't blocked by the LLM round-trip."""
    import asyncio

    dry_run = bool(params.get("dryRun") or params.get("dry_run"))
    return await asyncio.to_thread(_consolidate_run, dry_run)


def _dream_run(max_messages: int) -> dict:
    """One on-demand cross-session dreaming pass — the desktop/iOS "Learn from
    chats" action. Builds the dreamer with the active provider's streaming
    extractor and runs it synchronously on this worker thread.

    Safe to run alongside the live agent's automatic triggers (idle/daily/turn):
    the dreamer holds an advisory lock + a watermark, so a concurrent run returns
    ``locked`` and an already-processed delta returns ``no_delta`` — both cheap
    no-ops. ``loop=None`` tells the extractor to drive its own ``asyncio.run``
    here (there is no live event loop on this thread), mirroring how
    ``memory_consolidate`` streams its proposal."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.memory.dreamer import (
        MemoryDreamerService,
        SessionIndexDeltaSource,
        read_user_profile,
    )
    from flowly.memory.extractor import SubagentExtractor
    from flowly.memory.kg_mirror import SqliteKGMirror
    from flowly.providers.factory import build_provider

    config = load_config()
    ap = resolve_active_provider(config)
    if ap is None:
        raise FeatureRpcError("NO_PROVIDER", "No LLM provider configured")
    model = config.agents.defaults.model
    provider = build_provider(ap, default_model=model, config=config)

    md = getattr(config.agents.defaults, "memory_dreaming", None)
    auto_floor = float(getattr(md, "auto_floor", 0.80)) if md is not None else 0.80
    review_floor = float(getattr(md, "review_floor", 0.55)) if md is not None else 0.55

    si_path = str(state_db("session_index.sqlite"))
    kg_path = state_db("knowledge_graph.sqlite3")
    ws = workspace_dir()
    coordinator = _open_memory_gov()
    gov = coordinator.gov
    extractor = SubagentExtractor(provider=provider, model=model, loop=None)
    dreamer = MemoryDreamerService(
        gov,
        SessionIndexDeltaSource(si_path),
        extractor,
        auto_floor=auto_floor,
        review_floor=review_floor,
        calibrate=True,
        kg_mirror=SqliteKGMirror(str(kg_path)) if kg_path.exists() else None,
        on_committed=coordinator.refresh,
        profile_fn=lambda: read_user_profile(ws),
    )
    res = dreamer.run(max_messages=max_messages)

    if not res.ran:
        output = (
            "Already learning — try again in a moment."
            if res.reason == "locked"
            else "Nothing new to learn."
        )
    elif res.reason == "no_delta":
        output = "Nothing new to learn since the last pass."
    elif res.candidates == 0:
        output = f"Read {res.processed_messages} messages — nothing durable to remember."
    else:
        parts = [f"{res.activated} added"]
        if res.needs_review:
            parts.append(f"{res.needs_review} for review")
        if res.superseded:
            parts.append(f"{res.superseded} updated")
        output = f"Learned from {res.processed_messages} messages: " + ", ".join(parts) + "."
    return {
        "ok": True,
        "output": output,
        "ran": res.ran,
        "reason": res.reason,
        "processed": res.processed_messages,
        "candidates": res.candidates,
        "activated": res.activated,
        "needsReview": res.needs_review,
        "superseded": res.superseded,
        "watermark": res.watermark,
    }


async def memory_dream(params: dict) -> dict:
    """``memory.dream`` — run one cross-session dreaming pass on demand (the
    desktop/iOS "Learn from chats" button). Offloaded to a thread so the LLM
    round-trip doesn't block the event loop."""
    import asyncio

    try:
        max_messages = int(params.get("maxMessages") or params.get("max_messages") or 500)
    except (TypeError, ValueError):
        max_messages = 500
    max_messages = max(1, min(max_messages, 5000))
    return await asyncio.to_thread(_dream_run, max_messages)


def memory_import_prompt(params: dict) -> dict:
    """Return the prompt a client can show for ChatGPT/Gemini export, in the
    app's language (``locale``, e.g. "tr"); English when it has none."""
    from flowly.memory.importer import memory_export_prompt, normalize_source, prompt_language

    source = params.get("source") or "chatgpt"
    locale = params.get("locale")
    if locale is not None and (not isinstance(locale, str) or len(locale) > 32):
        raise FeatureRpcError("INVALID", "locale must be a short language tag")
    try:
        normalized = normalize_source(str(source))
        prompt = memory_export_prompt(normalized, locale=locale)
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc))
    return {"source": normalized, "locale": prompt_language(locale), "prompt": prompt}


def _import_run(params: dict) -> dict:
    """Blocking external memory import. Mirrors ``flowly memory import`` and
    runs in a worker thread because it makes an LLM round-trip."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.memory.dreamer import read_user_profile
    from flowly.memory.importer import normalize_source, run_import
    from flowly.providers.factory import build_provider

    text = params.get("text") or params.get("dump") or ""
    if not isinstance(text, str) or not text.strip():
        raise FeatureRpcError("INVALID", "text required")
    source = params.get("source") or "chatgpt"
    try:
        source = normalize_source(str(source))
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc))

    config = load_config()
    ap = resolve_active_provider(config)
    if ap is None:
        raise FeatureRpcError("NO_PROVIDER", "No LLM provider configured")
    model = config.agents.defaults.model
    provider = build_provider(ap, default_model=model, config=config)

    ws = workspace_dir()
    coordinator = _open_memory_gov()
    gov = coordinator.gov
    res = run_import(
        gov,
        provider=provider,
        model=model,
        text=text,
        source=source,
        force=bool(params.get("force", False)),
        on_committed=coordinator.refresh,
        profile_fn=lambda: read_user_profile(ws),
    )

    if not res.ran and res.reason == "already_imported":
        output = "This exact memory dump was already imported."
    elif not res.ran:
        output = f"Import skipped: {res.reason}."
    elif res.candidates == 0:
        output = "No durable memories were found in the import."
    else:
        parts = [f"{res.needs_review} for review"]
        if res.duplicates:
            parts.append(f"{res.duplicates} duplicates")
        if res.rejected:
            parts.append(f"{res.rejected} rejected")
        output = f"Imported {res.candidates} candidates: " + ", ".join(parts) + "."
    return {"ok": True, "output": output, **res.to_dict()}


async def memory_import(params: dict) -> dict:
    """``memory.import`` — import a ChatGPT/Gemini memory dump into review."""
    import asyncio

    return await asyncio.to_thread(_import_run, params)


# ── Persona / Provider ──────────────────────────────────────────────────────


def persona_list() -> dict:
    """Workspace personas + the active one (``config.agents.defaults.persona``)."""
    from flowly.config.loader import get_config_path

    active = "default"
    try:
        cfg_path = get_config_path()
        if cfg_path.exists():
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            active = (((cfg.get("agents") or {}).get("defaults") or {}).get("persona")) or "default"
    except Exception:
        pass

    items = []
    personas_dir = workspace_dir() / "personas"
    if personas_dir.exists():
        for md in sorted(personas_dir.glob("*.md")):
            desc = ""
            try:
                for line in md.read_text(encoding="utf-8").splitlines():
                    s = line.strip()
                    if s and not s.startswith("#"):
                        desc = s[:80]
                        break
            except Exception:
                pass
            items.append({"name": md.stem, "active": md.stem == active, "description": desc})
    return {"personas": items, "active": active}


# Coroutine the host (the gateway) registers so a model/provider change can be
# applied LIVE — swapping the running agent's provider + model without a restart.
# Unset (e.g. a transport that doesn't wire it) → model_set falls back to
# signalling a restart instead.
_provider_reload_cb = None


def set_provider_reload_callback(cb) -> None:
    """Register an async ``() -> dict`` the host calls to live-reload the active
    provider after a config change (the gateway points this at on_provider_reload)."""
    global _provider_reload_cb
    _provider_reload_cb = cb


async def _live_provider_reload_succeeded() -> bool:
    """Apply the registered reload and validate its explicit result contract.

    The gateway reports build/config failures as ``{"ok": False}`` instead of
    raising. Treating any awaited callback as success falsely advertised a live
    provider switch while runtime consumers still held the old provider.
    """
    if _provider_reload_cb is None:
        return False
    try:
        result = await _provider_reload_cb()
    except Exception:
        return False
    return isinstance(result, dict) and result.get("ok") is True




# The live model-facing tool registry plus a lightweight config refresh hook.
# ``tools.access.*`` deliberately exposes only tool names/toolset membership
# and an owner-controlled denylist — never schemas, credentials, paths, or raw
# config.json. Keeping this purpose-built is important because ``config.get``
# may contain provider secrets and must not become a renderer settings API.
_tool_access_provider = None
_tool_access_reload_cb = None


def set_tool_access_provider(provider, reload_cb=None) -> None:
    """Register the live ``ToolRegistry`` and an optional config reload hook."""
    global _tool_access_provider, _tool_access_reload_cb
    _tool_access_provider = provider
    _tool_access_reload_cb = reload_cb


def _tool_access_registry():
    if _tool_access_provider is None:
        return None
    try:
        return _tool_access_provider()
    except Exception:
        return None


# Returns ``(board_store, board_orchestrator)`` — the agent's single-writer
# board. Wired at startup so board.snapshot/action work over relay AND gateway
# (the gateway also has its own direct handlers; this lights up the relay).
_board_provider = None
_voice_provider = None
_voice_access_verifier = None
_voice_context_provider = None
_voice_memory_provider = None
_voice_snapshot_provider = None
_work_output_provider = None
# Served by every runtime for its own profile, not only by the primary one.
_PER_RUNTIME_VOICE_METHODS = frozenset({"voice.context", "voice.memory.append", "voice.memory.snapshot"})


def set_work_output_provider(provider) -> None:
    global _work_output_provider
    _work_output_provider = provider


def work_output_call(method: str, params: dict) -> dict:
    from flowly.live_voice.sessions import VoiceError

    output = _work_output_provider() if _work_output_provider is not None else None
    if output is None:
        raise FeatureRpcError('UNAVAILABLE', 'Work outputs are not ready on this runtime.')
    try:
        return (output.list if method == 'chat.outputs.list' else output.read)(params)
    except VoiceError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc
    except ValueError as exc:
        raise FeatureRpcError('TASK_TARGET_CHANGED', str(exc)) from exc


def set_voice_context_provider(provider) -> None:
    global _voice_context_provider
    _voice_context_provider = provider


def set_voice_memory_provider(provider) -> None:
    global _voice_memory_provider
    _voice_memory_provider = provider


async def voice_memory_append(params: dict) -> dict:
    from flowly.live_voice.sessions import VoiceError

    memory = _voice_memory_provider() if _voice_memory_provider is not None else None
    if memory is None:
        raise FeatureRpcError("UNAVAILABLE", "Voice memory is not ready on this runtime.")
    try:
        return await memory.append(params)
    except VoiceError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc


def set_voice_snapshot_provider(provider) -> None:
    global _voice_snapshot_provider
    _voice_snapshot_provider = provider


async def voice_memory_snapshot(params: dict) -> dict:
    """The agent's memory and identity for a voice call (see memory_snapshot)."""
    import asyncio

    from flowly.live_voice.sessions import VoiceError

    from loguru import logger

    snapshot = _voice_snapshot_provider() if _voice_snapshot_provider is not None else None
    if snapshot is None:
        logger.warning("Live Voice memory snapshot requested before the runtime was ready")
        raise FeatureRpcError("UNAVAILABLE", "Voice memory is not ready on this runtime.")
    try:
        # File and SQLite reads; keep them off the event loop.
        result = await asyncio.to_thread(snapshot.snapshot, params)
    except VoiceError as exc:
        logger.warning("Live Voice memory snapshot refused: {}", exc.code)
        raise FeatureRpcError(exc.code, str(exc)) from exc
    # Shape only, never content: what a call started with.
    sections = result.get("sections") or []
    sources = result.get("sources") if isinstance(result.get("sources"), dict) else {}
    logger.info(
        "Live Voice memory snapshot served: sections={} thisChat={} bytes={} profileBytes={} truncated={} partial={} unchanged={}",
        ",".join(section.get("kind", "?") for section in sections),
        # A bound call (chat-wire-protocol §7.6): "ok", "empty", or "unbound".
        (sources.get("chat") or {}).get("status", "unbound"),
        sum(len(str(section.get("text", "")).encode()) for section in sections),
        len(str(result.get("profile", "")).encode()), bool(result.get("truncated")),
        bool(result.get("partial")), bool(result.get("unchanged")),
    )
    return result


async def voice_context(params: dict) -> dict:
    from flowly.live_voice.sessions import VoiceError

    from loguru import logger

    context = _voice_context_provider() if _voice_context_provider is not None else None
    if context is None:
        logger.warning("Live Voice recall requested before the runtime was ready")
        raise FeatureRpcError("UNAVAILABLE", "Voice context is not ready on this runtime.")
    try:
        result = await context.search(params)
    except VoiceError as exc:
        logger.warning("Live Voice recall refused: {}", exc.code)
        raise FeatureRpcError(exc.code, str(exc)) from exc
    # Shape only, never the query or the facts.
    logger.info("Live Voice recall served: query={} facts={}",
                "empty" if not str(params.get("query") or "").strip() else "given",
                len(result.get("facts") or []))
    return result


def _chat_binding_version() -> int:
    from flowly.live_voice.chat_binding import CHAT_BINDING_VERSION, active_bindings

    return CHAT_BINDING_VERSION if active_bindings() is not None else 0


def set_voice_provider(provider) -> None:
    """Register the primary runtime's Live Voice service for both transports."""
    global _voice_provider
    _voice_provider = provider


def has_voice_account() -> bool:
    from flowly.live_voice.authority import current_request_owner

    owner = current_request_owner()
    return owner is not None and owner.uid is not None


async def resolve_voice_owner(params: dict, *, inherit: bool = False):
    owner, clean, _ = await resolve_voice_access(params, inherit=inherit)
    return owner, clean


async def resolve_voice_access(params: dict, *, inherit: bool = False):
    from flowly.live_voice.access import VoiceAccessError, VoiceAccessVerifier
    from flowly.live_voice.authority import HOST_OWNER, RequestOwner, current_request_owner

    global _voice_access_verifier
    if not isinstance(params, dict):
        raise FeatureRpcError('INVALID_PARAMS', 'RPC parameters must be an object.')
    clean = dict(params)
    owner = (current_request_owner() or HOST_OWNER) if inherit else HOST_OWNER
    principal = None
    try:
        if 'voiceAccess' in clean:
            from flowly.profile import get_or_create_profile_host_id

            if _voice_access_verifier is None:
                _voice_access_verifier = VoiceAccessVerifier()
            principal = await _voice_access_verifier.verify(clean.pop('voiceAccess'), get_or_create_profile_host_id())
            owner = RequestOwner(principal.uid)
        return owner, clean, principal
    except VoiceAccessError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from None


async def voice_call(method: str, params: dict) -> dict:
    from flowly.live_voice.authority import request_owner_scope
    from flowly.live_voice.diagnostics import records_voice_method, voice_rpc_diagnostic
    from flowly.live_voice.sessions import VoiceError
    from flowly.session.ownership import SessionAccessError
    import time

    started = time.monotonic()
    outcome, reason_code = 'ok', None
    diagnostic_binding = {}
    authorized_at = None
    service = _voice_provider() if _voice_provider is not None else None
    if service is None:
        voice_rpc_diagnostic(method, params, started, 'failed', 'UNAVAILABLE')
        raise FeatureRpcError("UNAVAILABLE", "Live Voice is not ready on this runtime.")
    try:
        owner, clean = await resolve_voice_owner(params, inherit=True)
        authorized_at = time.monotonic()
        # Diagnostic fields never enter command fingerprint/receipt payloads.
        clean.pop('_voiceDiagnostic', None)
        with request_owner_scope(owner):
            owned_service = service.for_owner(owner)
            if records_voice_method(method, params) and method != 'voice.open':
                try:
                    diagnostic_binding = owned_service.sessions.diagnostic_identity(clean)
                except Exception:
                    pass  # Missing/deleted sessions have no trusted binding.
            result = owned_service.call(method, clean)
            result = await result if _inspect.isawaitable(result) else result
            if method == 'voice.open':
                try:
                    diagnostic_binding = owned_service.sessions.diagnostic_identity(clean)
                except Exception:
                    pass
            return result
    except (VoiceError, SessionAccessError) as exc:
        outcome, reason_code = 'failed', exc.code
        raise FeatureRpcError(exc.code, str(exc)) from exc
    except FeatureRpcError as exc:
        outcome, reason_code = 'failed', exc.code
        raise
    except Exception:
        outcome, reason_code = 'failed', 'INTERNAL'
        raise
    finally:
        finished = time.monotonic()
        voice_rpc_diagnostic(method, params, started, outcome, reason_code, diagnostic_binding, finished=finished)
        voice_rpc_diagnostic(method, params, started, 'ok' if authorized_at is not None else outcome,
                             None if authorized_at is not None else reason_code, diagnostic_binding,
                             stage='core_auth', finished=authorized_at if authorized_at is not None else finished)
        if authorized_at is not None:
            voice_rpc_diagnostic(method, params, authorized_at, outcome, reason_code, diagnostic_binding,
                                 stage='core_handler', finished=finished)


async def secrets_call(method: str, params: dict) -> dict:
    """``secrets.*``: this agent's saved secrets and its waiting requests (flowly.secrets).

    Nothing here returns a value: values arrive sealed to the agent's key
    (``secrets.submit``) and leave only as a command's environment.
    """
    from flowly.secrets import service
    from flowly.secrets.vault import SecretsError

    try:
        if method == "secrets.requests":
            return service.pending_requests()
        if method == "secrets.status":
            return service.status()
        if method == "secrets.list":
            return service.list_secrets()
        if method == "secrets.submit":
            return await service.submit(params)
        if method == "secrets.decline":
            return await service.decline(params)
        if method == "secrets.delete":
            return service.delete(params)
        if method == "secrets.update":
            return service.update(params)
    except SecretsError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from None
    raise FeatureRpcError("UNKNOWN_METHOD", f"unknown feature method: {method}")


SECRETS_METHODS = ("secrets.requests", "secrets.status", "secrets.list", "secrets.submit",
                   "secrets.decline", "secrets.delete", "secrets.update")


def task_request_call(method: str, params: dict) -> dict:
    from flowly.live_voice.requests import pending_requests, respond
    from flowly.live_voice.sessions import VoiceError

    try:
        return (pending_requests if method == 'chat.requests' else respond)(params)
    except VoiceError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc
    except ValueError as exc:
        raise FeatureRpcError('TASK_TARGET_CHANGED', str(exc)) from exc


def set_board_provider(provider) -> None:
    """Register a ``() -> (store, orchestrator)`` accessor for the agent board."""
    global _board_provider
    _board_provider = provider


def _board() -> tuple:
    if _board_provider is None:
        return (None, None)
    try:
        return _board_provider()
    except Exception:
        return (None, None)


# Returns the agent's SubagentRegistry — read-only, for the board task-detail
# audit view (a card's run timing + per-tool-call trace). Wired at startup.
_registry_provider = None


def set_registry_provider(provider) -> None:
    """Register a ``() -> SubagentRegistry`` accessor for run/tool-trace audit."""
    global _registry_provider
    _registry_provider = provider


def _registry():
    if _registry_provider is None:
        return None
    try:
        return _registry_provider()
    except Exception:
        return None


# Returns a sanitized audit projection for a hidden named-profile Board run.
# The provider never exposes the worker session or profile RPC publicly; it is
# queried only while serving an already-authorized board.card request.
_board_worker_audit_provider = None


def set_board_worker_audit_provider(provider) -> None:
    global _board_worker_audit_provider
    _board_worker_audit_provider = provider


def _board_worker_audit(profile: str, run_id: str):
    if _board_worker_audit_provider is None:
        return None
    try:
        return _board_worker_audit_provider(profile, run_id)
    except Exception:
        return None


# Returns the agent's ``SubagentManager`` — used by ``subagents.spawn`` to
# launch a manual background subagent whose async result is announced back to
# the origin session. Wired at startup (gateway only; the relay has no live
# manager). ``None`` ⇒ manual spawn is unavailable on this transport.
_subagent_manager_provider = None


def set_subagent_manager_provider(provider) -> None:
    """Register a ``() -> SubagentManager`` accessor for manual spawn."""
    global _subagent_manager_provider
    _subagent_manager_provider = provider


def _subagent_manager():
    if _subagent_manager_provider is None:
        return None
    try:
        return _subagent_manager_provider()
    except Exception:
        return None


# Returns the agent's ``CronService``. Wired at startup so cron.* RPCs work over
# relay AND gateway — additive; the relay's existing Firestore/web-channel cron
# path is untouched.
_cron_provider = None


def set_cron_provider(provider) -> None:
    """Register a ``() -> CronService`` accessor for the scheduler."""
    global _cron_provider
    _cron_provider = provider


def _cron():
    if _cron_provider is None:
        return None
    try:
        return _cron_provider()
    except Exception:
        return None


# Flowlet wiring. Two callbacks the host (gateway) registers at startup:
#   * broadcast — push ``flowlet.*`` events to desktop (gateway) + relay (web),
#     so ``flowlets.action`` and ``flowlets.delete`` fan out to every client.
#   * agent runner — run an agent turn for a flowlet ``agent`` action (a
#     "analyze my week" button). ``None`` ⇒ that op reports UNAVAILABLE.
_flowlet_broadcast_cb = None
_flowlet_agent_runner_cb = None
#   * watch hook — evaluate a flowlet's reactive watches right after a tap
#     mutates its state, so a goal celebration / threshold nudge fires
#     instantly instead of waiting for the next heartbeat. ``None`` ⇒ the
#     heartbeat (up to 60s later) is the only trigger.
_flowlet_watch_hook_cb = None


def set_flowlet_broadcast(cb) -> None:
    """Register an async ``(event_name, data) -> None`` used to fan flowlet
    state changes out to all connected clients."""
    global _flowlet_broadcast_cb
    _flowlet_broadcast_cb = cb


def set_flowlet_agent_runner(cb) -> None:
    """Register an async ``(flowlet, message) -> None`` that runs an agent turn
    for a flowlet ``agent`` action."""
    global _flowlet_agent_runner_cb
    _flowlet_agent_runner_cb = cb


def set_flowlet_watch_hook(cb) -> None:
    """Register an async ``(flowlet_id) -> None`` that evaluates a flowlet's
    watches immediately after a client tap changes its state."""
    global _flowlet_watch_hook_cb
    _flowlet_watch_hook_cb = cb


#   * refresh hook — resolve a flowlet's live data sources on demand (a client
#     opened the screen → due sources; tapped refresh → force all).
_flowlet_refresh_cb = None


def set_flowlet_refresh_hook(cb) -> None:
    """Register an async ``(flowlet_id, force: bool) -> int`` that refreshes a
    flowlet's data sources."""
    global _flowlet_refresh_cb
    _flowlet_refresh_cb = cb


_flowlet_vision_runner_cb = None


def set_flowlet_vision_runner(cb) -> None:
    """Register an async ``(flowlet, prompt, image_data_uri) -> str`` — a single
    isolated model turn over a captured photo (see flowlets.capture)."""
    global _flowlet_vision_runner_cb
    _flowlet_vision_runner_cb = cb


def provider_active() -> dict:
    """Resolved active LLM provider (no secrets) + the current default model —
    for the Settings display and the model picker's current selection."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.providers.effort import normalize_effort
    from flowly.providers.service_tier import normalize_service_tier

    cfg = load_config()
    active = resolve_active_provider(cfg)
    return {
        "provider": None
        if active is None
        else {
            "key": active.key,
            "source": active.source,
            "apiBase": getattr(active, "api_base", None),
            # api_key deliberately omitted — never send the secret.
        },
        "model": cfg.agents.defaults.model or "",
        # The agent's reasoning effort; "" = the model's default.
        "effort": normalize_effort(cfg.agents.defaults.reasoning_effort),
        # The agent's service tier; "" = standard speed.
        "serviceTier": normalize_service_tier(cfg.agents.defaults.service_tier),
    }


async def model_list(params: dict) -> dict:
    """Live model catalogue for the active provider — for the desktop picker.
    Empty ``models`` ⇒ provider has no fetcher / network failed; the client
    falls back to free-text entry."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.integrations.model_catalog import fetch_models

    requested = str(params.get("provider") or "").strip()
    active = resolve_active_provider(load_config())
    provider_key = requested or (active.key if active is not None else "")
    if not provider_key:
        return {"provider": None, "models": []}
    if requested:
        from flowly.config.schema import ProvidersConfig

        if requested == "active" or requested not in ProvidersConfig.model_fields:
            raise FeatureRpcError("INVALID", f"unknown provider: {requested}")
    models = await fetch_models(provider_key, force_refresh=bool(params.get("forceRefresh")))
    from flowly.integrations.model_catalog import flowly_effort_cap
    from flowly.integrations.model_favorites import favorites as _favorites, is_favorite

    starred = _favorites()
    return {
        "provider": provider_key,
        "models": [
            {
                "id": m.id,
                # Starred on this computer (model.favorite).
                "favorite": is_favorite(provider_key, m.id, starred),
                "name": m.name,
                "description": m.description,
                "contextWindow": m.context_window,
                "tags": list(m.tags or []),
                # Reasoning efforts, lowest first; empty = no effort picker.
                "efforts": list(m.efforts),
                "defaultEffort": m.default_effort,
                # False: the model does not think until a level is picked.
                "defaultThinking": m.default_thinking,
                # False: a picture sent to it fails the turn; None: not known.
                "supportsVision": m.supports_vision,
                # Faster tiers; empty = standard speed only, no Fast switch.
                "serviceTiers": [
                    {"id": tier.id, "name": tier.name, "description": tier.description}
                    for tier in m.service_tiers
                ],
            }
            for m in models
        ],
        # The highest effort the plan's credit runs at (free Flowly plan).
        "effortCap": flowly_effort_cap() if provider_key == "flowly" else None,
    }


def model_favorites() -> dict:
    """The computer's favourite models, in the order they were starred
    (flowly/integrations/model_favorites.py): each with its provider's name,
    whether this agent can use that provider now (``available``), and the
    model's name when a catalogue read it. Every agent on the computer, and
    every app, reads the same list."""
    from flowly.integrations.model_catalog import cached_model
    from flowly.integrations.model_favorites import favorites

    providers = {row["key"]: row for row in provider_list()["providers"]}
    out = []
    for entry in favorites():
        row = providers.get(entry["provider"], {})
        known = cached_model(entry["provider"], entry["model"])
        out.append({
            "provider": entry["provider"],
            "model": entry["model"],
            "name": known.name if known is not None and known.name else entry["model"],
            "providerName": row.get("name") or entry["provider"],
            "available": bool(row.get("hasKey")),
        })
    return {"favorites": out}


def model_favorite(params: dict) -> dict:
    """Star (``on: true``) or unstar (``on: false``) ``model`` on
    ``provider`` for the whole computer; returns the list as
    ``model.favorites`` does. Idempotent: never a toggle."""
    from flowly.integrations.model_favorites import FavoritesError, set_favorite

    on = params.get("on")
    if not isinstance(on, bool):
        raise FeatureRpcError("INVALID", "on must be true or false")
    try:
        set_favorite(str(params.get("provider") or ""), str(params.get("model") or ""), on)
    except FavoritesError as exc:
        raise FeatureRpcError(exc.code, str(exc))
    return model_favorites()


def _effort_param(params: dict) -> str | None:
    """``effort`` from an RPC: a known level, ``""`` for the model's default,
    ``None`` when absent."""
    from flowly.providers.effort import normalize_effort

    if "effort" not in params:
        return None
    raw = params["effort"]
    if not isinstance(raw, str):
        raise FeatureRpcError("INVALID", "effort must be a string")
    effort = normalize_effort(raw)
    if raw.strip() and not effort:
        raise FeatureRpcError("INVALID", f"unknown effort: {raw.strip()}")
    return effort


def _service_tier_param(params: dict) -> str | None:
    """``serviceTier`` from an RPC: a tier id, ``""`` for standard speed,
    ``None`` when absent."""
    from flowly.providers.service_tier import normalize_service_tier

    if "serviceTier" not in params:
        return None
    raw = params["serviceTier"]
    if not isinstance(raw, str):
        raise FeatureRpcError("INVALID", "serviceTier must be a string")
    tier = normalize_service_tier(raw)
    if raw.strip() and not tier:
        raise FeatureRpcError("INVALID", f"invalid serviceTier: {raw.strip()[:40]}")
    return tier


async def model_set(params: dict) -> dict:
    """Set the bot's default model (``agents.defaults.model``), its
    reasoning effort (``agents.defaults.reasoningEffort``) and/or its service
    tier (``agents.defaults.serviceTier``), and apply them.

    ``effort`` is checked against the model's catalogue and the plan's cap;
    ``""`` goes back to the model's default. A new model keeps the saved
    effort: a level it lacks runs lowered to the nearest one it takes
    (``clamp_effort``), and comes back on a model that has it
    (``effortReset`` stays false, for older apps). ``serviceTier`` must be one the model's
    catalogue offers; ``""`` is standard speed. A new model that lacks the
    saved tier drops it (``serviceTierReset``).

    Live-reloads the running provider when the host wired
    :func:`set_provider_reload_callback` (gateway); otherwise returns
    ``willRestart`` so the transport restarts the bot to pick up the change.
    """
    model: str | None = None
    if "model" in params:
        model = params.get("model")
        if not isinstance(model, str) or not model.strip():
            raise FeatureRpcError("INVALID", "model must be a non-empty string")
        model = model.strip()
    effort = _effort_param(params)
    tier = _service_tier_param(params)
    provider_param = params.get("provider")
    if provider_param is not None and (not isinstance(provider_param, str) or not provider_param.strip()):
        raise FeatureRpcError("INVALID", "provider must be a non-empty string")
    if model is None and effort is None and tier is None:
        raise FeatureRpcError("INVALID", "model, effort or serviceTier is required")
    from flowly.config.loader import load_config, save_config
    if provider_param is not None:
        # A favourite on another provider: move there first (its remembered
        # model comes back), then take the model asked for, in one reload.
        from flowly.integrations.active_provider import set_active_provider

        try:
            set_active_provider(provider_param.strip())
        except ValueError as exc:
            raise FeatureRpcError("INVALID", str(exc))
        from flowly.integrations import model_catalog as _catalog

        _catalog.flush_cache()
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.integrations.model_catalog import (
        effort_choice,
        effort_refusal,
        service_tier_choice,
        service_tier_refusal,
    )
    from flowly.providers.effort import normalize_effort
    from flowly.providers.service_tier import normalize_service_tier

    cfg = load_config()
    target = model or cfg.agents.defaults.model
    active = resolve_active_provider(cfg)
    provider_key = active.key if active is not None else ""
    choice = await effort_choice(provider_key, target)
    saved = normalize_effort(cfg.agents.defaults.reasoning_effort)
    effort_reset = False
    if effort:
        refusal = effort_refusal(effort, choice)
        if refusal is not None:
            raise FeatureRpcError(*refusal)
    elif effort is None:
        effort = saved
    tiers = await service_tier_choice(provider_key, target)
    saved_tier = normalize_service_tier(cfg.agents.defaults.service_tier)
    tier_reset = False
    if tier:
        refusal = service_tier_refusal(tier, tiers)
        if refusal is not None:
            raise FeatureRpcError(*refusal)
    elif tier is None:
        tier = saved_tier
        if saved_tier and tiers is not None and saved_tier not in tiers:
            tier, tier_reset = "", True
    if model is not None:
        cfg.agents.defaults.model = target
        cfg.agents.defaults.auto_model = ""  # chosen (AgentDefaults.auto_model)
    cfg.agents.defaults.reasoning_effort = effort
    cfg.agents.defaults.service_tier = tier
    if model is not None and provider_key:
        # Chosen on this provider: it comes back when the agent does
        # (flowly/integrations/model_memory.py).
        from flowly.integrations.model_memory import remember

        holder = {"agents": {"defaults": {"modelsByProvider": dict(cfg.agents.defaults.models_by_provider)}}}
        remember(holder, provider_key, target)
        cfg.agents.defaults.models_by_provider = holder["agents"]["defaults"]["modelsByProvider"]
    save_config(cfg)
    result = {
        "ok": True, "model": target, "effort": effort, "effortReset": effort_reset,
        "serviceTier": tier, "serviceTierReset": tier_reset,
    }
    if provider_param is not None:
        result["provider"] = provider_key
    if await _live_provider_reload_succeeded():
        return {**result, "willRestart": False}
    return {**result, "willRestart": True}


# ── Exec approval policy ─────────────────────────────────────────────────────
# The standing shell/exec approval policy lives in its OWN store
# (~/.flowly/credentials/exec-approvals.json), not config.json — the running
# executor reads that store and picks up edits live via
# ``ExecApprovalStore.refresh_if_changed()``. So these RPCs NEVER need a gateway
# restart, and (unlike a ``config.set`` on ``tools.exec``, which the executor
# ignores) they actually take effect. Served over BOTH transports so
# Desktop-direct and iOS-over-relay share one shape.

_EXEC_SECURITY = ("deny", "allowlist", "full")
_EXEC_ASK = ("off", "on-miss", "always")


def _exec_policy_payload(store) -> dict:
    cfg = store.config
    return {
        "security": cfg.security,
        "ask": cfg.ask,
        "allowlist": [
            {
                "pattern": e.pattern,
                "command": e.last_used_command,
                "lastUsedAt": e.last_used_at,
            }
            for e in cfg.allowlist
        ],
    }


def exec_policy_get() -> dict:
    """Standing exec approval policy (security/ask + allowlist patterns)."""
    from flowly.exec.approvals import ExecApprovalStore

    store = ExecApprovalStore()
    store.load()
    return _exec_policy_payload(store)


def exec_policy_set(params: dict) -> dict:
    """Set the standing exec security/ask policy (and optionally replace the
    allowlist).

    Writes the approvals store; the long-lived executor reloads it on its next
    command (mtime check), so this never returns ``willRestart``. ``allowlist``,
    when given, is the FULL desired list (each item a ``{"pattern": str}`` or a
    bare string) and replaces the stored one — this matches how a settings
    screen manages the list, and (unlike a local file write) works whether the
    bot is local or reached over the relay.
    """
    security = params.get("security")
    ask = params.get("ask")
    allowlist = params.get("allowlist")
    if security is not None and security not in _EXEC_SECURITY:
        raise FeatureRpcError("INVALID", "Invalid security")
    if ask is not None and ask not in _EXEC_ASK:
        raise FeatureRpcError("INVALID", "Invalid ask")
    if allowlist is not None and not isinstance(allowlist, list):
        raise FeatureRpcError("INVALID", "allowlist must be a list")
    if security is None and ask is None and allowlist is None:
        raise FeatureRpcError("INVALID", "Nothing to set")
    from flowly.exec.approvals import ExecApprovalStore
    from flowly.exec.types import AllowlistEntry

    store = ExecApprovalStore()
    cfg = store.load()
    if security is not None:
        cfg.security = security
    if ask is not None:
        cfg.ask = ask
    if allowlist is not None:
        entries = []
        for item in allowlist:
            pattern = item.get("pattern") if isinstance(item, dict) else item
            if not isinstance(pattern, str) or not pattern.strip():
                raise FeatureRpcError("INVALID", "allowlist entries need a pattern")
            entries.append(AllowlistEntry(pattern=pattern.strip()))
        cfg.allowlist = entries
    store.save()
    return _exec_policy_payload(store)


def exec_policy_allowlist_remove(params: dict) -> dict:
    """Drop a pattern from the exec allowlist."""
    pattern = params.get("pattern") or ""
    if not pattern:
        raise FeatureRpcError("INVALID", "Missing pattern")
    from flowly.exec.approvals import ExecApprovalStore

    store = ExecApprovalStore()
    store.load()
    removed = store.remove_from_allowlist(pattern)
    payload = _exec_policy_payload(store)
    payload["removed"] = removed
    return payload


# ── Codex policy (kept for the apps' access presets) ────────────────────────
# tools.codexSession.approvalPolicy / sandbox once set the in-turn Codex
# runtime. Codex runs as a code session now, with its own permission setting
# (flowly.code_sessions.permissions); these two values are only stored, so
# Desktop, iOS and Android can still read back which access preset an agent
# is on (they match exec.policy and codex.policy together). A change never
# restarts the agent: there is nothing running that would pick it up.

_CODEX_APPROVAL = ("on-request", "never", "auto-review", "granular")
_CODEX_SANDBOX = ("read-only", "workspace-write", "full-access")


def codex_policy_get() -> dict:
    """The stored Codex approval policy + sandbox (the access preset's Codex half)."""
    from flowly.config.loader import load_config

    cs = load_config().tools.codex_session
    return {
        "enabled": cs.enabled,
        "sandbox": cs.sandbox,
        "approvalPolicy": cs.approval_policy,
        "exposeFlowlyTools": cs.expose_flowly_tools,
    }


async def codex_policy_set(params: dict) -> dict:
    """Store tools.codexSession.approvalPolicy / sandbox (the access preset's Codex half)."""
    approval = params.get("approvalPolicy")
    sandbox = params.get("sandbox")
    if approval is not None and approval not in _CODEX_APPROVAL:
        raise FeatureRpcError("INVALID", "Invalid approvalPolicy")
    if sandbox is not None and sandbox not in _CODEX_SANDBOX:
        raise FeatureRpcError("INVALID", "Invalid sandbox")
    if approval is None and sandbox is None:
        raise FeatureRpcError("INVALID", "Nothing to set")

    from flowly.config.loader import load_config, save_config

    cfg = load_config()
    if approval is not None:
        cfg.tools.codex_session.approval_policy = approval
    if sandbox is not None:
        cfg.tools.codex_session.sandbox = sandbox
    save_config(cfg)
    return {"ok": True, "willRestart": False}


# ── Providers (BYOK) ─────────────────────────────────────────────────────────

# Display metadata for the desktop's BYOK panel. ``keyable`` = takes a raw API
# key (the rest are account/OAuth based). Slugs MUST match ProvidersConfig.
# Labels match the corresponding IntegrationCard in integrations/registry.py.
_PROVIDER_SLOTS = (
    ("flowly", "Flowly Account", False),
    ("anthropic", "Anthropic", True),
    ("openai", "OpenAI", True),
    ("openai_codex", "ChatGPT subscription", False),
    ("claude_code", "Claude Code (your Claude plan)", False),
    ("openrouter", "OpenRouter", True),
    ("gemini", "Google Gemini", True),
    ("groq", "Groq", True),
    ("xai", "xAI (Grok API)", True),
    ("xai_oauth", "xAI Grok OAuth", False),
    ("zai_coding", "Z.AI GLM Coding Plan", True),
    ("zhipu", "Zhipu GLM", True),
    ("sakana", "Sakana Fugu", True),
    ("ollama", "Ollama (local)", False),
    ("vllm", "Local OpenAI-compatible", False),
)


#: What each provider is, for the app's list: ``account`` (Flowly credit),
#: ``subscription`` (signed in to a plan), ``key`` (an API key), ``url`` (a
#: model server: Ollama, LM Studio, any self-hosted OpenAI-compatible address).
#: ``login``: how a subscription signs in from the app —
#: ``device`` (a code approved on any device; flowly/auth/provider_login.py) or
#: ``loopback`` (a browser on the agent's own machine only; none today: xAI's
#: Grok sign-in moved to a device code so a phone signs in the agent too) or
#: ``cli`` (Claude Code's own sign-in, started on the agent's computer; the
#: row sets it per computer, flowly/claude_code/availability.py).
_PROVIDER_KINDS: dict[str, tuple[str, str | None]] = {
    "flowly": ("account", None),
    "openai_codex": ("subscription", "device"),
    "xai_oauth": ("subscription", "device"),
    "zai_coding": ("subscription", None),
    "claude_code": ("subscription", None),
    # Model servers on the agent's computer (provider.local lists their models).
    # ``url`` like the self-hosted row always was: every app shows a ``url`` row
    # only once it is set up or in use. (A new kind would show in the iOS and
    # Android lists, which treat an unknown kind as one more provider.)
    "ollama": ("url", None),
    "vllm": ("url", None),
}


def provider_list() -> dict:
    """Every configurable LLM provider with status — **no secrets**. The desktop
    BYOK panel reads this instead of ``config.get`` so raw API keys never cross
    the wire: we report only presence (``hasKey``), the explicit sticky
    ``active`` choice, and the resolved provider (key + human-readable source)."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider

    cfg = load_config()
    resolved = resolve_active_provider(cfg)
    explicit = (cfg.providers.active or "").strip()
    providers = []
    for key, name, keyable in _PROVIDER_SLOTS:
        slot = getattr(cfg.providers, key, None)
        if key == "flowly":
            # "Configured" = a Desktop-pushed account credential is present
            # (account_key, or the legacy serverId+authToken pair).
            fl = cfg.providers.flowly
            has_key = bool(
                (getattr(fl, "account_key", "") or "").strip()
                or (
                    (getattr(fl, "server_id", "") or "").strip()
                    and (getattr(fl, "auth_token", "") or "").strip()
                )
            )
        elif key == "zai_coding":
            try:
                from flowly.auth.zai_coding import resolve_runtime_credentials

                has_key = resolve_runtime_credentials(config=cfg) is not None
            except Exception:
                has_key = False
        elif key == "xai_oauth":
            try:
                from flowly.auth.xai_oauth import resolve_runtime_credentials

                has_key = resolve_runtime_credentials(config=cfg) is not None
            except Exception:
                has_key = False
        elif key == "openai_codex":
            try:
                from flowly.auth.openai_codex import resolve_runtime_credentials

                has_key = resolve_runtime_credentials(config=cfg) is not None
            except Exception:
                has_key = False
        elif key == "claude_code":
            from flowly.claude_code.availability import row_state

            claude_code_row = row_state(getattr(cfg.providers, "claude_code", None))
            has_key = claude_code_row["hasKey"]
        elif key == "ollama":
            has_key = bool(
                (cfg.providers.active or "").strip() == "ollama"
                or (getattr(slot, "api_base", None) or "").strip()
            )
        elif key == "vllm":
            # Generic local endpoint: api_base is the required field (no
            # default across LM Studio/vLLM/llama.cpp), api_key is optional —
            # so "configured" means api_base is set, not that a key exists.
            has_key = bool((getattr(slot, "api_base", None) or "").strip())
        else:
            has_key = bool(getattr(slot, "api_key", "")) if keyable else True
        kind, login = _PROVIDER_KINDS.get(key, ("key", None))
        if key == "claude_code":
            login = claude_code_row["login"]
        providers.append(
            {
                "key": key,
                "name": name,
                "keyable": keyable,
                "kind": kind,
                "login": login,
                # A sign-in is the computer's: every agent on it runs on it
                # (flowly/auth/shared_signin.py). Older Core kept it with the main agent.
                # Claude Code's is too, on any computer: it lives in Claude Code.
                "shared": login is not None or key == "claude_code",
                "hasKey": has_key,
                "apiBase": getattr(slot, "api_base", None),
                "isActive": resolved is not None and resolved.key == key,
            }
        )
        if key == "claude_code":
            # Only this row: an app offers "install Claude Code" when False.
            providers[-1]["installed"] = claude_code_row["installed"]
    return {
        "providers": providers,
        "active": explicit or None,
        "resolved": None if resolved is None else {"key": resolved.key, "source": resolved.source},
    }


async def provider_list_rpc() -> dict:
    """``provider.list``: reads Claude Code's sign-in state first when the kept
    one is stale, so the sync list never starts a process on the event loop."""
    from loguru import logger

    from flowly.claude_code.availability import claude_bin_for, refresh_status, sandboxed
    from flowly.config.loader import load_config

    try:
        claude_bin = claude_bin_for(getattr(load_config().providers, "claude_code", None))
        if claude_bin is not None and not sandboxed():
            await refresh_status(claude_bin)
    except Exception as exc:  # noqa: BLE001 — the list must still answer
        logger.debug("claude code status not read: {}", type(exc).__name__)
    return provider_list()


async def provider_set(params: dict) -> dict:
    """Switch the explicit active provider (``providers.active``). Empty string
    clears it (back to the cascade). Live-reloads the running provider when the
    host wired :func:`set_provider_reload_callback`; otherwise ``willRestart``."""
    key = params.get("key")
    if not isinstance(key, str):
        raise FeatureRpcError("INVALID", "key must be a string")
    key = key.strip()
    from flowly.integrations.active_provider import set_active_provider

    try:
        # Also auto-fixes agents.defaults.model when the new provider can't
        # serve the current one (returns the applied model, else None).
        model_changed = set_active_provider(key)
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc))
    from flowly.integrations import model_catalog

    model_catalog.flush_cache()
    if await _live_provider_reload_succeeded():
        return {"ok": True, "key": key, "model": model_changed, "willRestart": False}
    return {"ok": True, "key": key, "model": model_changed, "willRestart": True}


async def provider_set_key(params: dict) -> dict:
    """Set or clear a provider's BYOK API key (``value=""`` clears it). Never
    echoes the key back — returns presence only. Flushes the model catalogue
    cache (so the picker refetches with the new credential) and live-reloads."""
    key = params.get("key")
    if not isinstance(key, str) or not key.strip():
        raise FeatureRpcError("INVALID", "key must be a non-empty string")
    key = key.strip()
    value = _provider_key_value(key, params)
    if key == "zai_coding":
        from flowly.auth import zai_coding
        from flowly.config.loader import load_config, save_config

        cfg = load_config()
        cfg.providers.zai_coding.enabled = True
        cfg.providers.zai_coding.api_base = zai_coding.DEFAULT_ZAI_CODING_BASE_URL
        save_config(cfg)
        if value:
            zai_coding.save_api_key(value)
        else:
            zai_coding.clear_token_payload()
        from flowly.integrations import model_catalog

        model_catalog.flush_cache()
        has_key = zai_coding.resolve_runtime_credentials(config=load_config()) is not None
        if await _live_provider_reload_succeeded():
            return {"ok": True, "key": key, "hasKey": has_key, "willRestart": False}
        return {"ok": True, "key": key, "hasKey": has_key, "willRestart": True}
    from flowly.config.loader import load_config, save_config

    cfg = load_config()
    slot = getattr(cfg.providers, key, None)
    if slot is None or not hasattr(slot, "api_key"):
        raise FeatureRpcError("INVALID", f"provider '{key}' has no API key slot")
    slot.api_key = value
    save_config(cfg)
    from flowly.integrations import model_catalog

    model_catalog.flush_cache()
    if await _live_provider_reload_succeeded():
        return {"ok": True, "key": key, "hasKey": bool(value), "willRestart": False}
    return {"ok": True, "key": key, "hasKey": bool(value), "willRestart": True}


#: The one name a sealed provider key travels under (flowly/secrets/envelope.py).
PROVIDER_KEY_NAME = "PROVIDER_KEY"


def provider_key_request(key: str) -> str:
    """The ``requestId`` a provider key is sealed for: binds it to that provider."""
    return f"provider:{key}"


def _provider_key_value(key: str, params: dict) -> str:
    """The key ``provider.set_key`` saves: opened from ``sealed`` (sealed in the
    app to this agent's secrets key, so the Flowly server between them cannot
    read it), else the plain ``value`` local callers send (CLI, the old desktop
    over IPC); the server channel refuses a plain one (KEY_NOT_SEALED)."""
    if params.get("sealed") is None:
        value = params.get("value", "")
        if not isinstance(value, str):
            raise FeatureRpcError("INVALID", "value must be a string")
        return value.strip()
    from flowly.secrets import envelope
    from flowly.secrets.vault import get_vault

    data = get_vault().load_or_create()
    if params.get("kid") != data.kid:
        raise FeatureRpcError("KEY_CHANGED", "This agent's key changed; seal the key again.")
    try:
        opened = envelope.open_sealed(params.get("sealed"), data.private_key, kid=data.kid,
                                      request_id=provider_key_request(key), names=[PROVIDER_KEY_NAME])
    except envelope.EnvelopeError:
        raise FeatureRpcError("DECRYPT_FAILED", "The key could not be opened.") from None
    return opened.values[PROVIDER_KEY_NAME].strip()


async def _provider_signed_in() -> None:
    """After a subscription signs in: the catalogue may list more models, and
    the running provider picks up the new credential."""
    from flowly.integrations import model_catalog

    model_catalog.flush_cache()
    await _live_provider_reload_succeeded()


async def provider_login_start(params: dict) -> dict:
    """Begin signing in to a subscription (``{key}``): ``{loginId, userCode,
    verificationUrl, expiresIn, state}`` (flowly/auth/provider_login.py)."""
    from flowly.auth import provider_login

    key = params.get("key")
    if not isinstance(key, str) or not key.strip():
        raise FeatureRpcError("INVALID", "key must be a non-empty string")
    try:
        return await provider_login.start(key.strip(), on_signed_in=_provider_signed_in)
    except provider_login.ProviderLoginError as exc:
        raise FeatureRpcError(exc.code, exc.message) from None


def _login_id(params: dict) -> str:
    login_id = params.get("loginId")
    if not isinstance(login_id, str) or not login_id:
        raise FeatureRpcError("INVALID", "loginId must be a non-empty string")
    return login_id


def provider_login_status(params: dict) -> dict:
    from flowly.auth import provider_login

    try:
        return provider_login.status(_login_id(params))
    except provider_login.ProviderLoginError as exc:
        raise FeatureRpcError(exc.code, exc.message) from None


def provider_login_cancel(params: dict) -> dict:
    from flowly.auth import provider_login

    try:
        return provider_login.cancel(_login_id(params))
    except provider_login.ProviderLoginError as exc:
        raise FeatureRpcError(exc.code, exc.message) from None


async def provider_local(params: dict) -> dict:
    """Model servers on the agent's computer (Ollama, LM Studio): whether each
    is installed and running, and the models it holds, each with whether it
    calls tools, whether its trained window can hold the agent
    (``maxContextOk``) and whether the context the server runs it with does
    (``contextOk``), against ``requiredContext``: what this agent needs,
    measured from its own requests (``requiredMeasured``; before the first
    request, a cautious default). ``recommendedContext`` is the size to set
    where the owner sets it (Ollama). No secrets; a machine without the
    servers answers two that are off, at once
    (flowly/integrations/local_models.py, flowly/compaction/window_need.py)."""
    from flowly.compaction.window_need import load_size
    from flowly.integrations import local_models

    need, measured = local_models.agent_need()
    return {
        "servers": await local_models.scan(required=need),
        "requiredContext": need,
        "requiredMeasured": measured,
        "recommendedContext": load_size(need, None),
        # The name apps before 2026-11-06 read.
        "minContext": need,
    }


async def provider_use_local(params: dict) -> dict:
    """Run the agent on a model of a server on its computer, in one step:
    ``{server: "ollama" | "lmstudio", model}``.

    Nothing is written unless the agent can run on it:

    - the server is running (``UNREACHABLE``) and holds the model
      (``NOT_FOUND``);
    - the model's trained window holds what this agent needs
      (``CONTEXT_TOO_SMALL``);
    - the model loads (``LOAD_FAILED``, with the server's own reason: a model
      too big for this computer fails here, not mid-conversation). LM Studio
      loads it with the context the agent needs; Ollama with its own;
    - the server then runs it with enough context (``CONTEXT_NOT_APPLIED``:
      Ollama's context setting is lower; set it to ``recommendedContext``).

    Then the provider slot's address, the active provider and the default
    model are written together and the agent reloads once. Reasoning effort
    and service tier go back to their defaults: those of a cloud model mean
    nothing to a local one.
    """
    from flowly.compaction.window_need import load_size
    from flowly.integrations import local_models

    server_id = params.get("server")
    model = params.get("model")
    server = local_models.server_by_id(server_id) if isinstance(server_id, str) else None
    if server is None:
        raise FeatureRpcError("INVALID", "server must be 'ollama' or 'lmstudio'")
    if not isinstance(model, str) or not model.strip() or len(model) > 300:
        raise FeatureRpcError("INVALID", "model must be a non-empty string")
    model = model.strip()
    need, _measured = local_models.agent_need()
    found = await local_models.scan_server(server, required=need)
    if not found["running"]:
        raise FeatureRpcError("UNREACHABLE", f"{server.name} is not running on this computer")
    listed = next((m for m in found["models"] if m["id"] == model), None)
    if listed is None:
        raise FeatureRpcError("NOT_FOUND", f"{server.name} has no model named {model}")
    if listed.get("maxContextOk") is False:
        raise FeatureRpcError(
            "CONTEXT_TOO_SMALL",
            f"{model} holds at most {listed['maxContext']:,} tokens of context; your agent needs {need:,}.",
        )
    try:
        context = await local_models.load(server, model, required=need)
    except local_models.LocalServerError as exc:
        raise FeatureRpcError(exc.code, exc.message) from None
    context = context or listed.get("context")
    if context is not None and context < need:
        raise FeatureRpcError(
            "CONTEXT_NOT_APPLIED",
            f"{server.name} runs {model} with {context:,} tokens of context; your agent needs {need:,}. "
            f"Set its context length to {load_size(need, None):,} or more, then pick the model again.",
        )

    from flowly.config.loader import load_config, save_config
    from flowly.integrations.active_provider import set_active_provider

    set_active_provider(server.slot)
    cfg = load_config()
    slot = getattr(cfg.providers, server.slot)
    slot.api_base = server.base
    cfg.agents.defaults.model = model
    cfg.agents.defaults.reasoning_effort = ""
    cfg.agents.defaults.service_tier = ""
    save_config(cfg)
    from flowly.integrations import model_catalog

    model_catalog.flush_cache()
    result = {
        "ok": True,
        "server": server.id,
        "key": server.slot,
        "model": model,
        "tools": listed.get("tools"),
        "context": context,
        "requiredContext": need,
        "contextOk": None if context is None else context >= need,
    }
    if await _live_provider_reload_succeeded():
        return {**result, "willRestart": False}
    return {**result, "willRestart": True}


async def provider_set_base(params: dict) -> dict:
    """Set or clear a provider's ``api_base`` (``value=""`` clears it).

    For local providers (ollama / vllm) the base URL — not an API key — is the
    primary field: ``provider_list`` reports them configured by base presence,
    so this is the write path that matches it. Symmetric with
    :func:`provider_set_key`; flushes the model-catalogue cache and live-reloads.
    """
    key = params.get("key")
    value = params.get("value", "")
    if not isinstance(key, str) or not key.strip():
        raise FeatureRpcError("INVALID", "key must be a non-empty string")
    if not isinstance(value, str):
        raise FeatureRpcError("INVALID", "value must be a string")
    key = key.strip()
    value = value.strip().rstrip("/")
    from flowly.config.loader import load_config, save_config
    cfg = load_config()
    slot = getattr(cfg.providers, key, None)
    if slot is None or not hasattr(slot, "api_base"):
        raise FeatureRpcError("INVALID", f"provider '{key}' has no api_base slot")
    slot.api_base = value
    save_config(cfg)
    from flowly.integrations import model_catalog
    model_catalog.flush_cache()
    if await _live_provider_reload_succeeded():
        return {"ok": True, "key": key, "hasBase": bool(value), "willRestart": False}
    return {"ok": True, "key": key, "hasBase": bool(value), "willRestart": True}


async def provider_set_flowly_account(params: dict) -> dict:
    """Persist a Flowly account credential pushed by the Desktop app — the ONLY
    minter. Enables the ``flowly`` hosted provider (billed to the account) as
    the LLM-proxy bearer, WITHOUT joining the relay (``channels.web`` is left
    untouched, so a gateway bot stays a pure gateway).

    Accepts an ``accountKey`` (an ``flw_…`` account API key — the canonical,
    server-record-free path) and/or a legacy ``serverId`` + ``authToken`` pair.
    Pass empty strings to clear. Never echoes the credential back."""
    account_key = params.get("accountKey", "")
    server_id = params.get("serverId", "")
    auth_token = params.get("authToken", "")
    if not all(isinstance(v, str) for v in (account_key, server_id, auth_token)):
        raise FeatureRpcError("INVALID", "credentials must be strings")
    account_key = account_key.strip()
    server_id = server_id.strip()
    auth_token = auth_token.strip()
    from flowly.config.loader import load_config, save_config

    cfg = load_config()
    flowly = cfg.providers.flowly
    previous = (
        (flowly.account_key or "").strip(),
        (getattr(flowly, "account_key_owner_uid", "") or "").strip(),
        (getattr(flowly, "account_key_id", "") or "").strip(),
        (getattr(flowly, "account_key_origin", "") or "").strip(),
        (flowly.server_id or "").strip(),
        (flowly.auth_token or "").strip(),
    )
    incoming_key_changed = previous[0] != account_key
    flowly.account_key = account_key
    # Legacy Desktop clients send no ownership tuple. Preserve metadata only
    # when they idempotently re-send the exact same bearer; a different/empty
    # bearer must never inherit the previous key's owner.
    if incoming_key_changed or not account_key:
        flowly.account_key_owner_uid = ""
        flowly.account_key_id = ""
        flowly.account_key_origin = ""
    flowly.server_id = server_id
    flowly.auth_token = auth_token
    current = (
        (flowly.account_key or "").strip(),
        (getattr(flowly, "account_key_owner_uid", "") or "").strip(),
        (getattr(flowly, "account_key_id", "") or "").strip(),
        (getattr(flowly, "account_key_origin", "") or "").strip(),
        (flowly.server_id or "").strip(),
        (flowly.auth_token or "").strip(),
    )
    changed = current != previous
    if changed:
        save_config(cfg)
    from flowly.integrations import model_catalog

    if changed:
        model_catalog.flush_cache()
    has = bool(account_key or (server_id and auth_token))
    if not changed:
        return {
            "ok": True,
            "changed": False,
            "hasCredential": has,
            "willRestart": False,
        }
    if _provider_reload_cb is not None:
        try:
            await _provider_reload_cb()
            return {
                "ok": True,
                "changed": True,
                "hasCredential": has,
                "willRestart": False,
            }
        except Exception:
            pass
    return {
        "ok": True,
        "changed": True,
        "hasCredential": has,
        "willRestart": True,
    }


async def provider_bind_flowly_account(params: dict) -> dict:
    """Atomically install/remove a Desktop-managed Flowly account credential.

    ``expectedAccountKeyId`` is a compare-and-set guard. An empty expectation
    means "only if no Flowly credential exists"; a non-empty expectation means
    "only if this exact managed key is still installed". A stale Desktop can
    therefore never overwrite or remove a credential installed later by CLI or
    another account. No secret or current key id is returned.
    """
    action = params.get("action")
    expected_present = "expectedAccountKeyId" in params
    expected_key_id = params.get("expectedAccountKeyId")
    if action not in {"install", "remove"}:
        raise FeatureRpcError("INVALID", "action must be 'install' or 'remove'")
    if not expected_present or not isinstance(expected_key_id, str):
        raise FeatureRpcError("INVALID", "expectedAccountKeyId must be a string")
    expected_key_id = expected_key_id.strip()
    if len(expected_key_id) > 128:
        raise FeatureRpcError("INVALID", "expectedAccountKeyId is too long")
    if action == "install" and expected_key_id:
        raise FeatureRpcError(
            "INVALID", "install requires an observed-empty Flowly credential slot"
        )
    if action == "remove" and not expected_key_id:
        raise FeatureRpcError(
            "INVALID", "remove requires the managed account key id"
        )

    from flowly.config.loader import load_config, save_config

    cfg = load_config()
    flowly = cfg.providers.flowly
    current_key = (flowly.account_key or "").strip()
    current_key_id = (
        (getattr(flowly, "account_key_id", "") or "").strip()
        if current_key
        else ""
    )
    current_server_id = (flowly.server_id or "").strip()
    current_auth_token = (flowly.auth_token or "").strip()
    has_current = bool(
        current_key or (current_server_id and current_auth_token)
    )
    expectation_matches = (
        not has_current
        if not expected_key_id
        else bool(current_key_id and current_key_id == expected_key_id)
    )
    if not expectation_matches:
        return {
            "ok": True,
            "changed": False,
            "conflict": True,
            "hasCredential": has_current,
            "willRestart": False,
        }

    if action == "install":
        account_key = params.get("accountKey")
        account_key_id = params.get("accountKeyId")
        account_owner_uid = params.get("accountOwnerUid")
        if not all(
            isinstance(value, str)
            for value in (account_key, account_key_id, account_owner_uid)
        ):
            raise FeatureRpcError(
                "INVALID", "accountKey, accountKeyId and accountOwnerUid must be strings"
            )
        account_key = account_key.strip()
        account_key_id = account_key_id.strip()
        account_owner_uid = account_owner_uid.strip()
        if not account_key.startswith("flw_") or len(account_key) > 256:
            raise FeatureRpcError("INVALID", "accountKey is invalid")
        if not account_key_id or len(account_key_id) > 128:
            raise FeatureRpcError("INVALID", "accountKeyId is invalid")
        if not account_owner_uid or len(account_owner_uid) > 256:
            raise FeatureRpcError("INVALID", "accountOwnerUid is invalid")

        flowly.account_key = account_key
        flowly.account_key_owner_uid = account_owner_uid
        flowly.account_key_id = account_key_id
        flowly.account_key_origin = "desktop"
        flowly.server_id = ""
        flowly.auth_token = ""
        flowly.enabled = True
    else:
        flowly.account_key = ""
        flowly.account_key_owner_uid = ""
        flowly.account_key_id = ""
        flowly.account_key_origin = ""
        flowly.server_id = ""
        flowly.auth_token = ""
        flowly.enabled = False
        if (cfg.providers.active or "").strip() == "flowly":
            cfg.providers.active = ""

    save_config(cfg)
    from flowly.integrations import model_catalog

    model_catalog.flush_cache()
    has = action == "install"
    result = {
        "ok": True,
        "changed": True,
        "conflict": False,
        "hasCredential": has,
    }
    if await _live_provider_reload_succeeded():
        return {**result, "willRestart": False}
    return {**result, "willRestart": True}


# ── Artifacts ────────────────────────────────────────────────────────────────
# Same store + same filtering the gateway's WS handlers use, exposed through
# feature_rpc so RELAY-connected desktops get the Artifacts tab too (the direct
# gateway already serves artifacts.* on its own WS dispatch — these handlers
# make the surface transport-agnostic).


def _artifact_store():
    from flowly.artifacts.store import get_store

    return get_store()


_artifact_change_callback = None


def set_artifact_change_callback(callback) -> None:
    global _artifact_change_callback
    _artifact_change_callback = callback


async def _artifact_changed(event: str, data: dict, scope) -> None:
    from flowly.live_voice.events import EventAccess, event_access_scope

    if _artifact_change_callback is None:
        return
    access = EventAccess(scopes=(scope,), canonical=event != 'artifact.deleted') if scope is not None else EventAccess(blocked=True)
    with event_access_scope(access):
        try:
            result = _artifact_change_callback(event, data)
            if _inspect.isawaitable(result):
                await result
        except Exception as error:
            from loguru import logger

            logger.warning('Artifact change delivery failed ({})', type(error).__name__)


def artifacts_list(params: dict) -> dict:
    """Artifact summaries with ownership/internal filtering before pagination."""
    from flowly.artifacts.summary import artifact_summary

    store = _artifact_store()
    limit = max(1, min(int(params.get("limit", 50) or 50), 200))
    include_internal = bool(params.get("includeInternal", False))
    results = store.list(
        type=params.get("type"),
        pinned=params.get("pinned"),
        search=params.get("search"),
        session_key=params.get("sessionKey"),
        limit=limit,
        offset=int(params.get("offset", 0) or 0),
        include_internal=include_internal,
    )
    return {"artifacts": [artifact_summary(a) for a in results]}


def artifacts_get(params: dict) -> dict:
    """One artifact WITH content. Large content is sliced (offset/limit caps at
    200k chars per call) so a multi-MB artifact can't blow the relay frame."""
    artifact_id = str(params.get("id", "") or "")
    if not artifact_id:
        raise FeatureRpcError("INVALID", "id required")
    artifact = _artifact_store().get(artifact_id)
    if not artifact:
        raise FeatureRpcError("NOT_FOUND", "Artifact not found")
    offset = max(0, int(params.get("offset", 0) or 0))
    limit = max(1, min(int(params.get("limit", 200_000) or 200_000), 200_000))
    content = artifact.get("content", "") or ""
    if offset or len(content) > offset + limit:
        artifact = {
            **artifact,
            "content": content[offset : offset + limit],
            "content_range": {
                "offset": offset,
                "limit": limit,
                "total": len(content),
                "has_more": len(content) > offset + limit,
            },
        }
    return {"artifact": artifact}


async def artifacts_update(params: dict) -> dict:
    """Edit title/content/tags/size — the desktop modal's save path."""
    artifact_id = str(params.get("id", "") or "")
    if not artifact_id:
        raise FeatureRpcError("INVALID", "id required")
    store = _artifact_store()
    scope = store.control_scope(artifact_id)
    artifact = store.update(
        artifact_id,
        title=params.get("title"),
        content=params.get("content"),
        metadata=params.get("metadata"),
        data_bindings=params.get("dataBindings"),
        pinned=params.get("pinned"),
        dashboard_size=params.get("dashboardSize"),
        tags=params.get("tags"),
    )
    if not artifact:
        raise FeatureRpcError("NOT_FOUND", "Artifact not found")
    await _artifact_changed('artifact.updated', artifact, scope)
    return {"artifact": artifact}


async def artifacts_delete(params: dict) -> dict:
    artifact_id = str(params.get("id", "") or "")
    if not artifact_id:
        raise FeatureRpcError("INVALID", "id required")
    store = _artifact_store()
    scope = store.control_scope(artifact_id)
    deleted = store.delete(artifact_id)
    if deleted:
        await _artifact_changed('artifact.deleted', {'id': artifact_id}, scope)
    return {'ok': deleted}


async def artifacts_pin(params: dict) -> dict:
    artifact_id = str(params.get("id", "") or "")
    if not artifact_id:
        raise FeatureRpcError("INVALID", "id required")
    store = _artifact_store()
    scope = store.control_scope(artifact_id)
    artifact = store.pin(artifact_id, bool(params.get("pinned", True)))
    if not artifact:
        raise FeatureRpcError("NOT_FOUND", "Artifact not found")
    await _artifact_changed('artifact.updated', artifact, scope)
    return {"artifact": artifact}


def artifacts_versions(params: dict) -> dict:
    artifact_id = str(params.get("id", "") or "")
    if not artifact_id:
        raise FeatureRpcError("INVALID", "id required")
    return {"versions": _artifact_store().get_versions(artifact_id)}


# ── Media library ────────────────────────────────────────────────────────────
# The gallery surface: everything this agent produced or was handed, browsable
# without opening the chat that produced it.
#
# Two properties are worth stating up front, because they are why this block is
# so small.
#
# There is NO new delivery path. Every item carries the same ``mediaId`` a chat
# bubble does, and clients resolve it through the doors they already use — a
# hosted URL, a direct-gateway ticket, or the relay bridge. The library lists;
# the existing transport serves.
#
# And these five entries in ``_DISPATCH`` reach every surface at once. The
# direct gateway falls through to this dispatch generically for anything in
# ``FEATURE_METHODS`` (``gateway/server.py``), and the relay serves the same
# table — so desktop-local, desktop-remote, iOS-gateway and iOS-relay all light
# up together, with no per-method WS branch to keep in step.


def _media_library():
    from flowly.media.library import get_library

    return get_library()


def _media_library_id(params: dict) -> str:
    media_id = str(params.get("id", "") or "")
    if not media_id:
        raise FeatureRpcError("INVALID", "id required")
    return media_id


def media_library_list(params: dict) -> dict:
    """A page of the library, newest first, starred floated to the top.

    ``withThumbs`` inlines a small JPEG per item so a grid paints in one
    round-trip. That matters most on the relay, where a per-tile fetch would be
    a per-tile round-trip through the cloud; the page cap keeps the payload
    inside the relay's frame budget.
    """
    from flowly.media.library import SOURCES

    library = _media_library()
    kind = str(params.get("kind", "") or "") or None
    source = str(params.get("source", "") or "") or None
    if source is not None and source not in SOURCES:
        raise FeatureRpcError("INVALID", f"unknown source: {source}")

    starred = params.get("starred")
    items, total = library.list(
        kind=kind,
        source=source,
        search=str(params.get("search", "") or "") or None,
        session_key=str(params.get("sessionKey", "") or "") or None,
        starred=bool(starred) if starred is not None else None,
        include_expired=bool(params.get("includeExpired", False)),
        limit=int(params.get("limit", 50) or 50),
        offset=int(params.get("offset", 0) or 0),
        with_thumbs=bool(params.get("withThumbs", False)),
    )
    return {"items": items, "total": total}


def media_library_get(params: dict) -> dict:
    item = _media_library().get(_media_library_id(params))
    if item is None:
        raise FeatureRpcError("NOT_FOUND", "Media not found")
    return {"item": item}


async def media_library_star(params: dict) -> dict:
    from flowly.media.library import notify_change

    item = _media_library().star(
        _media_library_id(params), bool(params.get("starred", True))
    )
    if item is None:
        raise FeatureRpcError("NOT_FOUND", "Media not found")
    # Broadcast so a second window — or the phone — reorders too. One client
    # changing something the others are also looking at is the normal case here.
    await notify_change(starred=1)
    return {"item": item}


async def media_library_delete(params: dict) -> dict:
    """Delete the row AND the bytes — file, poster sidecar, cached thumbnail.

    The chat bubble that referenced this media then renders the ``expired``
    placeholder that already exists for retention-pruned files, so "the media is
    gone" looks the same however it went.
    """
    from flowly.media.library import notify_change

    deleted = _media_library().delete(_media_library_id(params))
    if deleted:
        await notify_change(deleted=1)
    return {"ok": deleted}


def media_library_stats(params: dict) -> dict:
    """Counts, bytes and the retention settings that govern them.

    Bundling retention here is deliberate: it is the first surface that can
    show a user what their media actually costs, and a number without the knob
    that controls it is only half an answer.
    """
    from flowly.config.loader import load_config

    retention = load_config().media.retention
    return {
        **_media_library().stats(),
        "retention": {
            "enabled": retention.enabled,
            "retentionDays": retention.retention_days,
            "imageMaxSizeMb": retention.image_max_size_mb,
            "videoMaxSizeMb": retention.video_max_size_mb,
            "audioMaxSizeMb": retention.audio_max_size_mb,
        },
    }


# ── Flowlets ─────────────────────────────────────────────────────────────────
# Agent-generated dynamic mini-screens. Read + interact over BOTH transports.
# Creation/definition edits are agent-only (via the flowlet tool); the client
# surface is list / get / state / action / pin / delete — the same shape the
# artifact surface uses (no client-side authoring). `flowlets.action` is the
# deterministic tap handler: it never calls the LLM.


def _flowlet_store():
    from flowly.flowlets.store import get_store

    return get_store()


def _flowlet_values(flowlet: dict, tz: Any = None) -> dict:
    """Live values, computed in ``tz`` or the flowlet's remembered device zone."""
    from flowly.flowlets import queries
    from flowly.flowlets.store import now_ms
    from flowly.flowlets.zones import zone_for

    store = _flowlet_store()
    return queries.resolve_values(
        flowlet["definition"],
        store.get_state(flowlet["id"]),
        store.get_events(flowlet["id"]),
        now_ms(),
        tz if tz is not None else zone_for(flowlet),
    )


def _flowlet_zone(flowlet: dict, params: dict) -> Any:
    """Adopt the zone a client sent (``tz``) and return the one to compute in."""
    from flowly.flowlets.zones import adopt_client_zone

    return adopt_client_zone(_flowlet_store(), flowlet, params)


async def _broadcast_flowlet_state(flowlet_id: str, values: dict, rev: int,
                                   preview: Any = None) -> None:
    """Fan fresh values out to every other client. ``rev`` lets each one drop a
    map older than what it already shows."""
    if _flowlet_broadcast_cb is None:
        return
    data: dict = {"id": flowlet_id, "values": values, "rev": rev}
    if preview is not None:
        data["preview"] = preview
    try:
        await _flowlet_broadcast_cb("flowlet.state", data)
    except Exception:
        pass


def _flowlet_summary(flowlet: dict, values: dict | None = None) -> dict:
    s = {
        "id": flowlet["id"],
        "name": flowlet.get("name"),
        "icon": flowlet.get("icon"),
        "accent": flowlet.get("accent"),
        "pinned": flowlet.get("pinned"),
        "version": flowlet.get("version"),
        "rev": flowlet.get("rev", 0),
        "catalog": flowlet.get("catalog"),
        "updatedAt": flowlet.get("updated_at"),
    }
    if values is not None:
        s["values"] = values
        from flowly.flowlets.card import preview_for

        preview = preview_for(flowlet, values, _flowlet_store())
        if preview is not None:
            s["preview"] = preview
    return s


def flowlets_list(params: dict) -> dict:
    """Flowlet cards with their current live values (so a card can show progress
    without opening the screen). No full definition — that comes from get."""
    store = _flowlet_store()
    limit = max(1, min(int(params.get("limit", 50) or 50), 200))
    out = []
    for f in store.list(limit=limit):
        try:
            out.append(_flowlet_summary(f, _flowlet_values(f)))
        except Exception:
            out.append(_flowlet_summary(f))
    return {"flowlets": out}


def flowlets_get(params: dict) -> dict:
    """One flowlet WITH its definition and current values — what a client needs
    to render the full screen."""
    flowlet_id = str(params.get("id", "") or "")
    if not flowlet_id:
        raise FeatureRpcError("INVALID", "id required")
    store = _flowlet_store()
    flowlet = store.get(flowlet_id)
    if not flowlet:
        raise FeatureRpcError("NOT_FOUND", "Flowlet not found")
    zone = _flowlet_zone(flowlet, params)
    # Opening the screen refreshes its due data sources in the background — the
    # fresh values arrive as a `flowlet.state` broadcast a moment later.
    if _flowlet_refresh_cb is not None and (flowlet.get("definition") or {}).get("sources"):
        try:
            import asyncio as _asyncio

            _asyncio.get_running_loop().create_task(_flowlet_refresh_cb(flowlet_id, False))
        except Exception:
            pass  # no loop / best-effort
    # Serving-time guarantees (never persisted) live in one place shared with
    # the action path: composites expand, ids are assigned, list rows become
    # editable, photo lists display photos, a title-only header is dropped.
    from flowly.flowlets.normalize import served_definition

    definition = served_definition(flowlet["definition"], flowlet.get("name"))
    return {
        "flowlet": {
            "id": flowlet["id"],
            "name": flowlet["name"],
            "icon": flowlet.get("icon"),
            "accent": flowlet.get("accent"),
            "pinned": flowlet.get("pinned"),
            "version": flowlet.get("version"),
            "catalog": flowlet.get("catalog"),
            "definition": definition,
            "updatedAt": flowlet.get("updated_at"),
        },
        "values": _flowlet_values(flowlet, zone),
        "rev": store.rev(flowlet_id),
    }


async def flowlets_refresh(params: dict) -> dict:
    """Force-refresh a flowlet's live data sources (a pull-to-refresh tap).
    Returns the freshly-resolved values; a `flowlet.state` broadcast also fans
    the update to the other clients."""
    flowlet_id = str(params.get("id", "") or "")
    if not flowlet_id:
        raise FeatureRpcError("INVALID", "id required")
    flowlet = _flowlet_store().get(flowlet_id)
    if not flowlet:
        raise FeatureRpcError("NOT_FOUND", "Flowlet not found")
    refreshed = 0
    if _flowlet_refresh_cb is not None:
        try:
            refreshed = await _flowlet_refresh_cb(flowlet_id, True)
        except Exception as exc:
            raise FeatureRpcError("UNAVAILABLE", f"couldn't refresh: {exc}")
    store = _flowlet_store()
    fresh = store.get(flowlet_id) or flowlet  # re-read post-refresh
    zone = _flowlet_zone(fresh, params)
    return {"id": flowlet_id, "refreshed": refreshed,
            "values": _flowlet_values(fresh, zone), "rev": store.rev(flowlet_id)}


def flowlets_state(params: dict) -> dict:
    """Just the live values — the poll fallback when a client can't get the
    pushed ``flowlet.state`` event."""
    flowlet_id = str(params.get("id", "") or "")
    if not flowlet_id:
        raise FeatureRpcError("INVALID", "id required")
    store = _flowlet_store()
    flowlet = store.get(flowlet_id)
    if not flowlet:
        raise FeatureRpcError("NOT_FOUND", "Flowlet not found")
    zone = _flowlet_zone(flowlet, params)
    return {"id": flowlet_id, "values": _flowlet_values(flowlet, zone), "rev": store.rev(flowlet_id)}


async def flowlets_action(params: dict) -> dict:
    """Apply a user tap deterministically (no LLM). ``{id, componentId, value?}``.
    Returns the new values; the transport also broadcasts ``flowlet.state`` so
    the OTHER connected clients update too (the caller gets it in this reply)."""
    from flowly.flowlets.actions import FlowletActionError, apply_action

    store = _flowlet_store()
    flowlet_id = str(params.get("id", "") or "")
    component_id = str(params.get("componentId", "") or "")
    if not flowlet_id or not component_id:
        raise FeatureRpcError("INVALID", "id and componentId required")
    # A tapped `agent` op runs a paid model turn — throttle it (every other
    # model path already is). Best-effort component lookup; a component in a
    # drill screen isn't found here and simply isn't throttled (rare).
    from flowly.flowlets.actions import _find_component

    _fl = store.get(flowlet_id)
    _comp = _find_component(_fl.get("definition") or {}, component_id) if _fl else None
    if ((_comp or {}).get("action") or {}).get("op") == "agent" and not _agent_action_rate_ok(
        flowlet_id
    ):
        raise FeatureRpcError("RATE_LIMITED", "too many requests; try again in a moment")
    if _fl is None:
        raise FeatureRpcError("NOT_FOUND", f"flowlet '{flowlet_id}' not found")
    op_id = params.get("opId")
    try:
        result = await apply_action(
            store,
            flowlet_id,
            component_id,
            value=params.get("value"),
            agent_runner=_flowlet_agent_runner_cb,
            tz=_flowlet_zone(_fl, params),
            op_id=str(op_id) if op_id else None,
        )
    except FlowletActionError as exc:
        raise FeatureRpcError(exc.code, exc.message)
    if result.get("duplicate"):
        return result  # a retried tap: nothing changed, nothing to fan out
    # Recompute the card headline so list tiles update live (not just the open
    # screen) — carry it in both the reply and the broadcast.
    from flowly.flowlets.card import preview_for

    flowlet = store.get(flowlet_id)
    preview = preview_for(flowlet, result["values"], store) if flowlet else None
    if preview is not None:
        result["preview"] = preview
    await _broadcast_flowlet_state(flowlet_id, result["values"], result["rev"], preview)
    # Evaluate reactive watches immediately (goal celebration / threshold nudge
    # shouldn't wait for the next heartbeat). Best-effort — never fail the tap.
    if _flowlet_watch_hook_cb is not None:
        try:
            await _flowlet_watch_hook_cb(flowlet_id)
        except Exception:
            pass
    return result


def _decode_capture_image(image: Any, max_bytes: int) -> bytes | None:
    """A ``data:image/…;base64,…`` URI or bare base64 → the raw JPEG bytes.

    Rejects (returns None) BEFORE decoding when the base64 is too long (so a
    hostile frame can't force an oversized transient decode), and after decoding
    when the bytes aren't a JPEG (the only format our clients produce, and what
    ``flowlets.attachment`` serves) — no arbitrary blob can be stored/served.
    """
    if not isinstance(image, str) or not image:
        return None
    b64 = image
    if b64.startswith("data:"):
        comma = b64.find(",")
        if comma == -1:
            return None
        b64 = b64[comma + 1 :]
    # base64 is 4 chars per 3 bytes; reject before allocating the decode.
    if len(b64) > (max_bytes * 4) // 3 + 4:
        return None
    try:
        import base64 as _b64

        data = _b64.b64decode(b64, validate=False)
    except Exception:
        return None
    if len(data) > max_bytes or not data.startswith(b"\xff\xd8\xff"):  # JPEG magic
        return None
    return data


# Rolling-window capture rate limit (a vision turn is a paid call). In-process,
# monotonic; single-user bot, so a plain per-flowlet + global list is enough.
_capture_hits: dict[str, list[float]] = {}
_capture_hits_global: list[float] = []

# Same idea for tapped `agent` action ops (also paid model turns).
_agent_action_hits: dict[str, list[float]] = {}
_agent_action_hits_global: list[float] = []


def _agent_action_rate_ok(flowlet_id: str) -> bool:
    import time as _time
    from flowly.flowlets import catalog as _fcat

    now = _time.monotonic()
    cutoff = now - _fcat.AGENT_ACTION_WINDOW_S
    g = [t for t in _agent_action_hits_global if t >= cutoff]
    f = [t for t in _agent_action_hits.get(flowlet_id, []) if t >= cutoff]
    if len(g) >= _fcat.MAX_AGENT_ACTIONS_GLOBAL_PER_WINDOW:
        _agent_action_hits_global[:] = g
        return False
    if len(f) >= _fcat.MAX_AGENT_ACTIONS_PER_FLOWLET_PER_WINDOW:
        _agent_action_hits[flowlet_id] = f
        return False
    g.append(now)
    f.append(now)
    _agent_action_hits_global[:] = g
    _agent_action_hits[flowlet_id] = f
    return True


def _capture_rate_ok(flowlet_id: str) -> bool:
    import time as _time
    from flowly.flowlets import catalog as _fcat

    now = _time.monotonic()
    cutoff = now - _fcat.CAPTURE_WINDOW_S
    g = [t for t in _capture_hits_global if t >= cutoff]
    f = [t for t in _capture_hits.get(flowlet_id, []) if t >= cutoff]
    if len(g) >= _fcat.MAX_CAPTURES_GLOBAL_PER_WINDOW:
        _capture_hits_global[:] = g
        return False
    if len(f) >= _fcat.MAX_CAPTURES_PER_FLOWLET_PER_WINDOW:
        _capture_hits[flowlet_id] = f
        return False
    g.append(now)
    f.append(now)
    _capture_hits_global[:] = g
    _capture_hits[flowlet_id] = f
    return True


async def flowlets_capture(params: dict) -> dict:
    """A `photo` tap: the client sends a downscaled image; the bot interprets it
    (one isolated model turn) into a new list item and broadcasts the update.
    ``{id, componentId, image}`` → ``{id, values, preview?}``."""
    from flowly.flowlets.actions import _find_component
    from flowly.flowlets import catalog as _fcat
    from flowly.flowlets.vision import FlowletCaptureError, apply_capture

    store = _flowlet_store()
    flowlet_id = str(params.get("id", "") or "")
    component_id = str(params.get("componentId", "") or "")
    if not flowlet_id or not component_id:
        raise FeatureRpcError("INVALID", "id and componentId required")
    data = _decode_capture_image(params.get("image"), _fcat.MAX_IMAGE_BYTES)
    if data is None:
        raise FeatureRpcError("INVALID", "image must be a base64 JPEG within the size limit")
    if not _capture_rate_ok(flowlet_id):
        raise FeatureRpcError("RATE_LIMITED", "too many photo captures — try again in a moment")
    flowlet = store.get(flowlet_id)
    if not flowlet:
        raise FeatureRpcError("NOT_FOUND", f"flowlet '{flowlet_id}' not found")
    from flowly.flowlets.normalize import served_definition

    component = _find_component(served_definition(flowlet["definition"], flowlet.get("name")),
                                component_id)
    if not component:
        raise FeatureRpcError("NOT_FOUND", f"component '{component_id}' not found")
    op_id = str(params.get("opId") or "")
    if op_id and not store.claim_op(flowlet_id, op_id):
        # A retried upload: the photo was already read and saved once.
        return {"id": flowlet_id, "values": _flowlet_values(flowlet), "rev": store.rev(flowlet_id),
                "duplicate": True}
    try:
        values = await apply_capture(
            store, flowlet, component, data, runner=_flowlet_vision_runner_cb,
            tz=_flowlet_zone(flowlet, params),
        )
    except FlowletCaptureError as exc:
        if op_id:
            store.release_op(flowlet_id, op_id)
        raise FeatureRpcError(exc.code, exc.message)
    rev = store.rev(flowlet_id)

    from flowly.flowlets.card import preview_for

    preview = preview_for(store.get(flowlet_id) or flowlet, values, store)
    result = {"id": flowlet_id, "values": values, "rev": rev}
    if preview is not None:
        result["preview"] = preview
    await _broadcast_flowlet_state(flowlet_id, values, rev, preview)
    return result


async def flowlets_item_remove(params: dict) -> dict:
    """Delete one row from a list — the client's swipe-to-delete. ``{id, source,
    itemId}`` → ``{id, values, preview?}``. A list a data source owns is
    read-only, so a client can't swipe-delete it."""
    from flowly.flowlets.actions import remove_list_item

    store = _flowlet_store()
    flowlet_id = str(params.get("id", "") or "")
    source = str(params.get("source", "") or "")
    item_id = str(params.get("itemId", "") or "")
    if not flowlet_id or not source or not item_id:
        raise FeatureRpcError("INVALID", "id, source and itemId required")
    flowlet = store.get(flowlet_id)
    if not flowlet:
        raise FeatureRpcError("NOT_FOUND", f"flowlet '{flowlet_id}' not found")
    defn = flowlet.get("definition") or {}
    spec = (defn.get("state") or {}).get(source)
    if not isinstance(spec, dict) or spec.get("type") != "list":
        raise FeatureRpcError("INVALID", f"'{source}' is not a list")
    if spec.get("source"):
        raise FeatureRpcError("INVALID", f"'{source}' is owned by a data source and is read-only")
    try:
        remove_list_item(store, flowlet_id, defn, source, item_id)
    except Exception as exc:  # noqa: BLE001
        raise FeatureRpcError("INVALID", str(exc))

    from flowly.flowlets.card import preview_for

    values = _flowlet_values(flowlet, _flowlet_zone(flowlet, params))
    rev = store.rev(flowlet_id)
    preview = preview_for(flowlet, values, store)
    result = {"id": flowlet_id, "values": values, "rev": rev}
    if preview is not None:
        result["preview"] = preview
    await _broadcast_flowlet_state(flowlet_id, values, rev, preview)
    return result


def flowlets_attachment(params: dict) -> dict:
    """Serve a stored photo (base64) so remote clients can render an `image`
    field. ``{id, attachmentId}`` → ``{id, mime, data}``."""
    store = _flowlet_store()
    flowlet_id = str(params.get("id", "") or "")
    att_id = str(params.get("attachmentId", "") or "")
    if not flowlet_id or not att_id:
        raise FeatureRpcError("INVALID", "id and attachmentId required")
    # Defense in depth: the store guards the path too, but bind serving to a real
    # flowlet so a client can't probe arbitrary ids.
    if store.get(flowlet_id) is None:
        raise FeatureRpcError("NOT_FOUND", "attachment not found")
    data = store.get_attachment(flowlet_id, att_id)
    if data is None:
        raise FeatureRpcError("NOT_FOUND", "attachment not found")
    import base64 as _b64

    return {"id": att_id, "mime": "image/jpeg", "data": _b64.b64encode(data).decode("ascii")}


def flowlets_pin(params: dict) -> dict:
    flowlet_id = str(params.get("id", "") or "")
    if not flowlet_id:
        raise FeatureRpcError("INVALID", "id required")
    flowlet = _flowlet_store().pin(flowlet_id, bool(params.get("pinned", True)))
    if not flowlet:
        raise FeatureRpcError("NOT_FOUND", "Flowlet not found")
    return {"ok": True, "flowlet": _flowlet_summary(flowlet)}


async def flowlets_delete(params: dict) -> dict:
    flowlet_id = str(params.get("id", "") or "")
    if not flowlet_id:
        raise FeatureRpcError("INVALID", "id required")
    ok = _flowlet_store().delete(flowlet_id)
    if ok and _flowlet_broadcast_cb is not None:
        try:
            await _flowlet_broadcast_cb("flowlet.deleted", {"id": flowlet_id})
        except Exception:
            pass
    return {"ok": ok}


def flowlets_templates(params: dict) -> dict:
    """The ready-made flowlets a client can offer, localized to the caller's own
    language. Cards only — a picker never needs the definitions.
    ``{lang?}`` → ``{templates: [{id, title, description, icon, accent}]}``."""
    from flowly.flowlets.templates import list_templates

    return {"templates": list_templates(params.get("lang"))}


async def flowlets_create_from_template(params: dict) -> dict:
    """Instantiate a template as an ORDINARY flowlet the user owns — no lasting
    link back, so the agent can reshape it afterwards like any other screen.
    ``{templateId, lang?, pinned?}`` → ``{flowlet}`` (list's summary shape).

    Mirrors the authoring tool's create path exactly — assign ids, validate,
    store, broadcast — so a templated flowlet is indistinguishable from one the
    agent wrote."""
    from flowly.flowlets.normalize import assign_missing_ids
    from flowly.flowlets.schema import FlowletValidationError, validate_definition
    from flowly.flowlets.templates import build_template

    template_id = str(params.get("templateId", "") or "")
    if not template_id:
        raise FeatureRpcError("INVALID", "templateId required")
    try:
        definition = build_template(template_id, params.get("lang"))
    except KeyError:
        raise FeatureRpcError("NOT_FOUND", f"template '{template_id}' not found")
    definition = assign_missing_ids(definition)
    try:
        validate_definition(definition)
    except FlowletValidationError as exc:
        raise FeatureRpcError("INVALID", str(exc))

    flowlet = _flowlet_store().create(
        name=str(definition.get("name") or template_id),
        definition=definition,
        icon=definition.get("icon"),
        accent=definition.get("accent"),
        catalog=int(definition.get("catalog") or 3),
        pinned=bool(params.get("pinned", False)),
    )
    try:
        summary = _flowlet_summary(flowlet, _flowlet_values(flowlet))
    except Exception:
        summary = _flowlet_summary(flowlet)
    if _flowlet_broadcast_cb is not None:
        try:
            await _flowlet_broadcast_cb("flowlet.created", summary)
        except Exception:
            pass
    return {"flowlet": summary}


# ── Logs ─────────────────────────────────────────────────────────────────────


def _require_log_reader() -> None:
    """The gateway log is the machine's: its owner and in-process callers read
    it, an account that was only given voice or chat access does not."""
    from flowly.live_voice.authority import current_request_owner

    owner = current_request_owner()
    if owner is not None and owner.uid is not None:
        raise FeatureRpcError("FORBIDDEN", "Only this machine's owner can read its logs.")


def _log_cursor(params: dict) -> tuple[int | None, str | None]:
    cursor = params.get("cursor")
    cursor = int(cursor) if isinstance(cursor, (int, float)) and not isinstance(cursor, bool) and cursor >= 0 else None
    file = params.get("file")
    return cursor, file if isinstance(file, str) and len(file) <= 256 else None


def logs_tail(params: dict) -> dict:
    """Raw lines of the gateway's log, newest last (pull model: clients poll).

    Params: ``lines`` (default 200, cap 500), ``cursor`` and ``file`` from a
    previous reply. With both, only lines written since are returned; another
    file (daily rotation) or a cursor past the end starts from the tail again.
    Only complete lines are returned, redacted like ``logs.events``. Returns
    ``{lines, cursor, file, available}``. Clients that predate ``file`` keep
    working: without it every call is a fresh tail."""
    from pathlib import Path

    from flowly.gateway_logs.events import read_tail
    from flowly.gateway_logs.redact import redact

    _require_log_reader()
    limit = params.get("lines", 200)
    limit = max(1, min(int(limit) if isinstance(limit, (int, float)) else 200, 500))
    cursor, file = _log_cursor(params)
    # A client that predates ``file`` sends a bare cursor: honour it against
    # the current file, as before.
    tail = _tail_without_file(cursor) if cursor is not None and file is None else read_tail(cursor, file)
    home = str(Path.home())
    return {"lines": [redact(text, home) for _offset, text in tail.lines][-limit:], "cursor": tail.cursor,
            "file": tail.file_id, "available": tail.available}


def _tail_without_file(cursor: int):
    from flowly.gateway_logs.events import read_tail
    from flowly.gateway_logs.files import current_log_file, file_id

    path = current_log_file()
    try:
        identity = file_id(path) if path is not None else None
    except OSError:
        identity = None
    return read_tail(cursor, identity, path=path)


def logs_events(params: dict) -> dict:
    """The gateway's log as events: ``{events, cursor, file, available, reset}``.

    Each event: ``id, ts (ms), level, source, message``, optional ``detail``
    (a traceback or continuation), ``code`` + ``params`` for situations clients
    explain in plain words, ``notable`` (worth showing by default),
    ``signature`` (the same thing again) and ``count`` / ``firstTs`` when
    repeats in this read were collapsed. Text is redacted (credentials, home
    directory, full identifiers). Debug lines are never served.

    ``view``: ``notable`` (default: lifecycle moments and problems),
    ``issues`` (warnings and errors) or ``technical`` (every line). ``limit``:
    1–500 (200), newest kept. ``reset`` says the client should replace what it
    shows rather than append (first read, rotation, truncation)."""
    from flowly.gateway_logs import events as log_events

    _require_log_reader()
    view = params.get("view", "notable")
    if view not in ("notable", "issues", "technical"):
        raise FeatureRpcError("INVALID_PARAMS", "view must be 'notable', 'issues' or 'technical'.")
    limit = params.get("limit", 200)
    if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 500:
        raise FeatureRpcError("INVALID_PARAMS", "limit must be a whole number from 1 to 500.")
    cursor, file = _log_cursor(params)
    tail = log_events.read_tail(cursor, file)
    parsed = [event for event in log_events.parse(tail.lines, tail.file_id) if event["level"] != "debug"]
    if view == "notable":
        parsed = [event for event in parsed if event["notable"]]
    elif view == "issues":
        parsed = [event for event in parsed if event["level"] in log_events.ISSUE_LEVELS]
    return {"events": log_events.collapse(parsed)[-limit:], "cursor": tail.cursor, "file": tail.file_id,
            "available": tail.available, "reset": tail.reset}


# ── Skills ──────────────────────────────────────────────────────────────────


def _skills_home() -> Path:
    """The agent's own skills folder (its built-in copies, installs and its own)."""
    return get_flowly_home() / "skills"


def _skill_frontmatter(skill_file: Path) -> dict:
    out: dict = {"category": "", "tags": [], "description": ""}
    try:
        text = skill_file.read_text(encoding="utf-8")
    except Exception:
        return out
    from flowly.skills import frontmatter

    data, _ = frontmatter.parse(text)
    out["category"] = frontmatter.text(data.get("category"))
    out["description"] = frontmatter.text(data.get("description"))
    tags = data.get("tags")
    if isinstance(tags, str):  # one line, read without YAML: "[a, b]"
        tags = [t.strip().strip("\"'") for t in tags.strip("[]").split(",")]
    if isinstance(tags, list):
        out["tags"] = [tag for tag in (frontmatter.text(t) for t in tags) if tag]
    return out


def skills_list() -> dict:
    """The agent's skills in the shape the apps' Skills pages read.

    Every skill it has, on or off (``enabled``), with where it came from
    (``source``: bundled / marketplace / local) and whether the apps may
    remove it (``removable``: a built-in copy or a marketplace install in
    the agent's own folder; the owner's own skills are turned off, never
    deleted from here). ``removedBuiltIns`` are the built-ins the owner
    removed that this Flowly still ships, which ``skills.restore`` brings back.
    """
    from flowly.agent.skills import SkillsLoader
    from flowly.skills import state

    managed = _skills_home()
    loader = SkillsLoader(workspace_dir(), managed_skills_dir=managed)
    off = state.disabled(managed)
    skills = []
    for s in loader.list_skills(filter_unavailable=False, include_disabled=True):
        name = s.get("name", "")
        path = Path(s["path"]) if s.get("path") else None
        fm = _skill_frontmatter(path) if path else {"category": "", "tags": [], "description": ""}
        source = (
            state.provenance(managed, name, path.parent)
            if path is not None and s.get("source") != "workspace"
            else state.LOCAL
        )
        in_managed = path is not None and path.parent.parent.resolve() == managed.resolve()
        skills.append(
            {
                "slug": name,
                "name": name,
                "description": fm.get("description") or "",
                "category": fm.get("category") or "General",
                "tags": fm.get("tags") or [],
                "source": source,
                "isLocal": source == state.LOCAL,
                "installed": True,
                "enabled": name not in off,
                "removable": in_managed and source in (state.BUNDLED, state.MARKETPLACE),
            }
        )
    removed = []
    for name in state.removed_builtins(managed):
        fm = _skill_frontmatter(state.BUNDLED_DIR / name / "SKILL.md")
        removed.append({
            "slug": name,
            "name": name,
            "description": fm.get("description") or "",
            "category": fm.get("category") or "General",
        })
    return {"skills": skills, "removedBuiltIns": removed}


async def skills_install(params: dict) -> dict:
    """Install one managed skill into the active profile.

    ``source`` accepts the same registry slug, GitHub reference, URL or local
    path as ``flowly skills install`` (a named agent's call through the profile
    host carries a registry slug only). The explicit managed directory keeps
    profile runtimes isolated even when ``SkillManager`` was imported before
    ``FLOWLY_HOME`` was rebound for the profile. Every install passes the
    safety scan (``flowly.hub.guard``): a refused skill is SKILL_BLOCKED, with
    the reason, and nothing is written. A caution verdict is never accepted
    over the wire; only the owner's CLI can accept one.

    Never a restart: the agent reads its skills folder on every turn and the
    cached index is dropped here, as ``skills.toggle`` and ``skills.restore``
    do. ``willRestart`` stays in the answer, always false, for apps that read it.
    """
    source = str(params.get("source") or "").strip()
    if not source:
        raise FeatureRpcError("INVALID", "source is required")

    def _install():
        from flowly.agent.skills import clear_skills_snapshot
        from flowly.hub.manager import SkillManager

        with SkillManager(
            managed_dir=get_flowly_home() / "skills",
            workspace_dir=workspace_dir(),
        ) as manager:
            result = manager.install(source, force=bool(params.get("force")))
        if result is not None:
            clear_skills_snapshot()
        return result

    from flowly.hub.guard import SkillBlocked

    try:
        result = await asyncio.to_thread(_install)
    except SkillBlocked as blocked:
        raise FeatureRpcError(blocked.code, blocked.reason) from None
    if result is None:
        raise FeatureRpcError("INSTALL_FAILED", f"could not install skill: {source}")
    return {
        "ok": True,
        "skill": result.to_dict(),
        "willRestart": False,
    }


def _skill_slug_param(params: dict, *keys: str) -> str:
    for key in keys:
        value = params.get(key)
        if isinstance(value, str) and value.strip():
            slug = value.strip()
            if "/" in slug or "\\" in slug or slug.startswith(".") or len(slug) > 128:
                raise FeatureRpcError("INVALID", "a skill's name is required")
            return slug
    raise FeatureRpcError("INVALID", "slug is required")


async def skills_remove(params: dict) -> dict:
    """Remove a built-in copy or a marketplace install from the agent's folder.

    A removed built-in stays removed (the package's copy is not loaded in its
    place) until ``skills.restore``. The owner's own skills are never deleted
    here (NOT_REMOVABLE): they can be turned off with ``skills.toggle``.
    Never a restart (see ``skills_install``).
    """
    slug = _skill_slug_param(params, "slug", "name")

    def _remove() -> str:
        from flowly.agent.skills import SkillsLoader, clear_skills_snapshot
        from flowly.hub.manager import SkillManager
        from flowly.skills import state

        managed = _skills_home()
        skill_file = SkillsLoader(workspace_dir(), managed_skills_dir=managed).skill_file(
            slug, include_disabled=True
        )
        if skill_file is None:
            raise FeatureRpcError("NOT_FOUND", f"skill not found: {slug}")
        source = state.provenance(managed, slug, skill_file.parent)
        if skill_file.parent.parent.resolve() != managed.resolve() or source not in (
            state.BUNDLED, state.MARKETPLACE,
        ):
            raise FeatureRpcError(
                "NOT_REMOVABLE",
                "Only a built-in or marketplace skill is removed here; your own skills can be turned off.",
            )
        with SkillManager(managed_dir=managed, workspace_dir=workspace_dir()) as manager:
            if not manager.remove(slug):
                raise FeatureRpcError("NOT_FOUND", f"skill not found: {slug}")
        # A skill put back later starts on, as a new one would.
        if slug in state.disabled(managed):
            state.set_enabled(managed, slug, True)
        clear_skills_snapshot()
        return source

    source = await asyncio.to_thread(_remove)
    return {
        "ok": True,
        "restorable": source == "bundled",
        "willRestart": False,
    }


async def skills_toggle(params: dict) -> dict:
    """Turn one of the agent's skills on or off (kept on disk either way)."""
    slug = _skill_slug_param(params, "slug", "name")
    enabled = params.get("enabled")
    if not isinstance(enabled, bool):
        raise FeatureRpcError("INVALID", "enabled must be true or false")

    def _toggle() -> None:
        from flowly.agent.skills import SkillsLoader, clear_skills_snapshot
        from flowly.hub.manager import audit_skill
        from flowly.skills import state

        managed = _skills_home()
        if SkillsLoader(workspace_dir(), managed_skills_dir=managed).skill_file(
            slug, include_disabled=True
        ) is None:
            raise FeatureRpcError("NOT_FOUND", f"skill not found: {slug}")
        state.set_enabled(managed, slug, enabled)
        clear_skills_snapshot()
        audit_skill("enable" if enabled else "disable", slug, "", None, "Changed by the owner.")

    await asyncio.to_thread(_toggle)
    return {"ok": True, "slug": slug, "enabled": enabled}


async def skills_restore(params: dict) -> dict:
    """Bring back a built-in the owner removed, as this Flowly ships it."""
    slug = _skill_slug_param(params, "slug", "name")

    def _restore() -> bool:
        from flowly.agent.skills import clear_skills_snapshot
        from flowly.hub.manager import audit_skill
        from flowly.skills import state

        if not state.restore_builtin(_skills_home(), slug):
            return False
        clear_skills_snapshot()
        audit_skill("restore", slug, "bundled", None, "Restored by the owner.")
        return True

    if not await asyncio.to_thread(_restore):
        raise FeatureRpcError("NOT_FOUND", f"no removed built-in skill named {slug}")
    return {"ok": True, "slug": slug}


async def skills_preview(params: dict) -> dict:
    """What installing ``source`` would add and the safety scan's verdict; installs nothing."""
    source = str(params.get("source") or "").strip()
    if not source:
        raise FeatureRpcError("INVALID", "source is required")

    def _preview():
        from flowly.hub.manager import SkillManager

        with SkillManager(managed_dir=_skills_home(), workspace_dir=workspace_dir()) as manager:
            return manager.preview(source)

    result = await asyncio.to_thread(_preview)
    if result is None:
        raise FeatureRpcError("NOT_FOUND", f"could not fetch skill: {source}")
    return {"ok": True, **result}


# ── Knowledge graph ─────────────────────────────────────────────────────────


def kg_graph() -> dict:
    """Dump knowledge-graph entities + triples (read-only)."""
    import sqlite3

    db = state_db("knowledge_graph.sqlite3")
    if not db.exists():
        return {"entities": [], "triples": []}
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        conn.row_factory = sqlite3.Row
        entities = [
            dict(r) for r in conn.execute("SELECT id, name, type, properties FROM entities")
        ]
        triples = []
        for r in conn.execute(
            "SELECT t.id, s.name AS subject, t.predicate, o.name AS object, "
            "t.valid_from, t.valid_to, t.confidence FROM triples t "
            "JOIN entities s ON t.subject = s.id JOIN entities o ON t.object = o.id"
        ):
            d = dict(r)
            d["current"] = d.get("valid_to") is None
            triples.append(d)
    finally:
        conn.close()
    return {"entities": entities, "triples": triples}


def kg_delete_entity(params: dict) -> dict:
    """Delete an entity and its incident triples + aliases."""
    import sqlite3

    entity_id = params.get("id")
    if entity_id is None:
        raise FeatureRpcError("INVALID", "id required")
    db = state_db("knowledge_graph.sqlite3")
    if not db.exists():
        return {"ok": True}
    conn = sqlite3.connect(db)
    try:
        conn.execute("BEGIN")
        conn.execute("DELETE FROM triples WHERE subject = ? OR object = ?", (entity_id, entity_id))
        try:
            conn.execute("DELETE FROM aliases WHERE entity_id = ?", (entity_id,))
        except sqlite3.OperationalError:
            pass
        conn.execute("DELETE FROM entities WHERE id = ?", (entity_id,))
        conn.commit()
    finally:
        conn.close()
    return {"ok": True}


# ── Sessions (Activity → Sessions) ──────────────────────────────────────────


def _session_metadata(path) -> dict:
    """Session metadata from the opening JSONL line, or an empty dictionary."""
    try:
        with path.open("r", encoding="utf-8") as fh:
            first = fh.readline().strip()
        if not first:
            return {}
        meta = json.loads(first)
        if meta.get("_type") != "metadata":
            return {}
        value = meta.get("metadata")
        return value if isinstance(value, dict) else {}
    except Exception:
        return {}


def _session_title(path) -> str | None:
    """Auto-generated chat title from a session's metadata line."""
    title = _session_metadata(path).get("title")
    return title if isinstance(title, str) and title.strip() else None


_SESSIONS_CURSOR = re.compile(r"v1:(\d{1,20}):([^/\\\x00-\x1f]{1,255})")


def _sessions_cursor(params: dict, key: str) -> tuple[int, str] | None:
    raw = params.get(key)
    if raw is None:
        return None
    match = _SESSIONS_CURSOR.fullmatch(raw) if isinstance(raw, str) else None
    if match is None:
        raise FeatureRpcError("INVALID_PARAMS", f"{key} must be a cursor from a previous sessions.list page.")
    return int(match.group(1)), match.group(2)


def _session_row(p, st, waiting: dict) -> dict | None:
    """One conversation's list row, or None when this caller may not see it."""
    from flowly.agent.inflight import get as _inflight_get
    from flowly.live_voice.authority import current_request_owner
    from flowly.session.keys import read_session_header, session_key_from_header
    from flowly.session.ownership import require_session_file, session_visible

    base = p.stem
    sep = base.find("_")
    if sep == -1:
        channel, chat_id = "unknown", base
    else:
        channel, chat_id = base[:sep], base[sep + 1 :]
    header = read_session_header(p)
    key = session_key_from_header(p, header)
    modified_ms = int(st.st_mtime * 1000)
    # A session is "running" right now iff the in-flight registry still holds
    # its turn (begin() on chat.send, finish() at true run completion), so
    # every client surfaces a live "working" indicator from runtime state.
    # Auto-generated descriptive title, so every
    # relay client can show the SAME name the gateway/CLI surfaces
    # instead of a random session-key suffix. The client writes it
    # to its (encrypted) Firestore conversation doc; the relay
    # itself is untouched — this only enriches the RPC payload.
    metadata = header.get('metadata') if current_request_owner() is None else require_session_file(p, key)
    if metadata is None or not session_visible(key, metadata):
        return None
    raw_title = metadata.get("title")
    title = raw_title if isinstance(raw_title, str) and raw_title.strip() else None
    raw_completion_id = metadata.get("last_assistant_run_id")
    last_assistant_run_id = (
        raw_completion_id.strip()
        if isinstance(raw_completion_id, str) and raw_completion_id.strip()
        else None
    )
    # Its last words, as its row shows them: kept in the header on every save,
    # else read from the end of a file saved before that (flowly/session/preview.py).
    from flowly.session.preview import tail_preview

    kept = metadata.get("last_message")
    preview = kept if isinstance(kept, dict) and isinstance(kept.get("text"), str) else tail_preview(p)
    raw_completed_at = metadata.get("last_assistant_at")
    last_assistant_at = (
        raw_completed_at
        if isinstance(raw_completed_at, (str, int, float))
        and not isinstance(raw_completed_at, bool)
        else None
    )
    return {
        "key": key,
        "fileName": p.name,
        "sizeBytes": st.st_size,
        "modifiedAt": modified_ms,
        "channel": channel,
        "chatId": chat_id,
        "title": title,
        **({"kind": "voice", "voiceConversationId": metadata.get("voiceConversationId")}
           if metadata.get("kind") == "voice" else {}),
        # Superset fields for the TUI gateway client (which reads
        # ``displayName`` / ``updatedAt``). Same content, one shape
        # serves every client + transport.
        "displayName": title or (key.split(":", 1)[-1] if ":" in key else key),
        "updatedAt": modified_ms,
        "lastAssistantRunId": last_assistant_run_id,
        "lastAssistantAt": last_assistant_at,
        "lastMessage": preview["text"] if preview else None,
        "lastMessageRole": preview["role"] if preview else None,
        # True while a turn for this session is in flight — drives the
        # client's "running" shimmer. Old clients ignore the field.
        "running": _inflight_get(key) is not None,
        # Set while the conversation waits for the owner:
        # {kind: approval|question|plan|connection, since (ms),
        # count}. Absent otherwise; old clients ignore it.
        **({"needsInput": waiting[key]} if key in waiting else {}),
        # Conversation-scoped model selection. This is safe to
        # expose (it is a public model id, never a credential)
        # and lets local profile clients label each chat
        # without opening every JSONL file a second time.
        "modelOverride": (
            str(metadata.get("model_override") or "").strip()
            or None
        ),
    }


def sessions_list(params: dict | None = None) -> dict:
    """Conversation sessions, newest first — mirrors the desktop's
    activity:sessions-list (key/fileName/sizeBytes/modifiedAt/channel/chatId).

    Without ``limit`` the whole list (what every client before paging asks
    for). With ``limit`` (1–200) one page: ``{sessions, next}``, where
    ``next`` is the cursor to pass as ``before`` for the page after it, or
    None at the end. ``through`` stops at the row a cursor names, including
    it, so a client that has scrolled can refresh everything down to the end
    of the first page it loaded, however many conversations arrived since;
    with ``before`` too it reads on between two cursors.

    A cursor is a position (modification time, file name), not an offset: a
    conversation that gets a message moves to the top, and the pages after a
    cursor neither skip nor repeat a row. Only the page's own session
    headers are read; the rest of the list costs a directory listing.
    """
    params = params or {}
    limit = _activity_int(params, "limit", default=None, low=1, high=200)
    before = _sessions_cursor(params, "before") if limit is not None else None
    through = _sessions_cursor(params, "through") if limit is not None else None
    sessions_dir = get_flowly_home() / "sessions"
    # What each conversation is waiting on from the owner (an approval, a
    # question, a plan, a connection), read once for the whole list.
    waiting = _pending_inputs()
    entries = []
    if sessions_dir.exists():
        from flowly.session.manager import iter_session_files

        for p in iter_session_files(sessions_dir):
            try:
                st = p.stat()
            except OSError:
                continue
            entries.append((st.st_mtime_ns, p.name, p, st))
    entries.sort(key=lambda entry: (entry[0], entry[1]), reverse=True)
    if before is not None:
        entries = [entry for entry in entries if (entry[0], entry[1]) < before]
    if through is not None:
        entries = [entry for entry in entries if (entry[0], entry[1]) >= through]
    out = []
    next_cursor = None
    for index, (mtime_ns, name, p, st) in enumerate(entries):
        if limit is not None and len(out) == limit:
            previous = entries[index - 1]
            next_cursor = f"v1:{previous[0]}:{previous[1]}"
            break
        try:
            row = _session_row(p, st, waiting)
        except Exception:
            continue
        if row is not None:
            out.append(row)
    out = _with_chat_calls(out, sessions_dir, first_page=before is None)
    if limit is None:
        return {"sessions": out}
    return {"sessions": out, "next": next_cursor}


def _with_chat_calls(rows: list[dict], sessions_dir, *, first_page: bool = True) -> list[dict]:
    """The page with what its chats' voice calls say (flowly/live_voice/chat_calls.py)."""
    # No call at all on this machine: nothing to read (the list is asked for every few seconds).
    if not sessions_dir.exists() or next(sessions_dir.glob("desktop_voice_*.jsonl"), None) is None:
        return rows
    from loguru import logger

    from flowly.live_voice.chat_calls import with_chat_calls
    from flowly.session.manager import SessionManager

    try:
        sessions = SessionManager(get_flowly_home() / "workspace")
        return with_chat_calls(rows, sessions, lambda key: sessions._get_session_path(key).exists(), first_page=first_page)
    except Exception:  # noqa: BLE001 - the list shows without its calls rather than not at all
        logger.exception("sessions.list: voice calls not added")
        return rows


def _pending_inputs() -> dict:
    from flowly.session.attention import pending_inputs

    requests: list = []
    service = _mcp_connection_service
    if service is not None:
        try:
            requests = service.chat.pending(None).get("requests", [])
        except Exception:  # noqa: BLE001 — the other waits still count
            requests = []
    return pending_inputs(requests)


def sessions_attention() -> dict:
    """``{sessions: {sessionKey: {kind, since, count}}}`` — only the
    conversations waiting for the owner. What ``sessions.list`` carries per
    row, without reading every session file: the profile host asks a bot this
    to show "needs you" on the bot itself.

    An account-scoped request sees only the conversations ``sessions.list``
    would show it; a key it may not open is left out, not just its row."""
    waiting = _pending_inputs()
    visible = _session_visibility()
    return {"sessions": {key: wait for key, wait in waiting.items() if visible(key)}}


def _session_visibility():
    """A predicate: may the current request see this conversation?

    In-process callers see everything. An account-scoped request sees what
    ``sessions.list`` would show it; a conversation whose file cannot be read
    is not shown. The answer is kept per key for the one request.
    """
    from flowly.live_voice.authority import current_request_owner

    if current_request_owner() is None:
        return lambda _key: True
    from flowly.session.ownership import read_session_metadata, session_visible
    from flowly.utils.helpers import safe_filename

    sessions_dir = get_flowly_home() / "sessions"
    known: dict[str, bool] = {}

    def visible(key: str) -> bool:
        if key not in known:
            try:
                path = sessions_dir / (safe_filename(key.replace(":", "_")) + ".jsonl")
                metadata = read_session_metadata(path, key)
                known[key] = session_visible(key, metadata if metadata is not None else {})
            except Exception:  # noqa: BLE001 — unreadable means not shown
                known[key] = False
        return known[key]

    return visible


# ── Activity: the bot's tasks ──────

_activity_pruned = False


def _activity_now() -> dict[str, Any]:
    """What is only true right now: running turns, conversations waiting on
    the owner, and what each running turn is doing."""
    from flowly.activity import get_activity_recorder

    recorder = get_activity_recorder()
    return {"running_ids": recorder.active_ids(), "waiting_keys": set(_pending_inputs()),
            "live_steps": recorder.live_steps()}


def _activity_int(params: dict, key: str, *, default: int | None, low: int, high: int) -> int | None:
    value = params.get(key, default)
    if value is None and default is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or not low <= value <= high:
        raise FeatureRpcError("INVALID_PARAMS", f"{key} must be a whole number from {low} to {high}.")
    return value


def activity_list(params: dict) -> dict:
    """Newest tasks first: ``{items, nextBefore, seenBefore}``.

    ``before`` pages back from a task's ``startedAt``; ``limit`` is 1–100."""
    global _activity_pruned
    from flowly.activity import journal, store

    limit = _activity_int(params, "limit", default=30, low=1, high=100)
    before = _activity_int(params, "before", default=None, low=0, high=2**53)
    if not _activity_pruned:
        _activity_pruned = True
        try:
            from flowly.config.loader import load_config

            store.prune(load_config().activity.retention_days)
        except Exception:  # noqa: BLE001 — retention is housekeeping
            pass
    return journal.list_tasks(limit=limit, before=before, visible=_session_visibility(), **_activity_now())


def activity_get(params: dict) -> dict:
    """One task in full, with its steps: ``{task}``. ``runningSteps: true``
    adds the call still running, last, marked ``running``."""
    from flowly.activity import journal

    task_id = params.get("id")
    if not isinstance(task_id, str) or not 1 <= len(task_id) <= 128 or any(ord(c) < 32 for c in task_id):
        raise FeatureRpcError("INVALID_PARAMS", "A task id is required.")
    task = journal.get_task(task_id, visible=_session_visibility(), running_steps=params.get("runningSteps") is True,
                            **_activity_now())
    if task is None:
        raise FeatureRpcError("NOT_FOUND", "This task is no longer in the activity log.")
    return {"task": task}


def activity_step(params: dict) -> dict:
    """One step of a task in full, with its call's arguments and result: ``{step}``."""
    from flowly.activity import get_activity_recorder, journal

    task_id = params.get("id")
    if not isinstance(task_id, str) or not 1 <= len(task_id) <= 128 or any(ord(c) < 32 for c in task_id):
        raise FeatureRpcError("INVALID_PARAMS", "A task id is required.")
    index = _activity_int(params, "index", default=None, low=0, high=10_000)
    if index is None:
        raise FeatureRpcError("INVALID_PARAMS", "index is required.")
    step = journal.get_step(task_id, index, visible=_session_visibility(),
                            from_memory=get_activity_recorder().step_detail, **_activity_now())
    if step is None:
        raise FeatureRpcError("NOT_FOUND", "This step is no longer in the activity log.")
    return {"step": step}


def activity_seen(params: dict) -> dict:
    """The owner has seen every task up to ``before`` (ms): ``{seenBefore}``."""
    from flowly.activity import journal

    before = _activity_int(params, "before", default=None, low=0, high=2**53)
    if before is None:
        raise FeatureRpcError("INVALID_PARAMS", "before is required.")
    return {"seenBefore": journal.mark_seen(before)}


def sessions_read(params: dict) -> dict:
    """A session's messages (jsonl lines) — key ``:`` → ``_`` filename."""
    from flowly.session.manager import session_file_lock
    from flowly.session.ownership import require_session_file
    from flowly.utils.helpers import safe_filename

    key = params.get("key") or params.get("sessionKey") or ""
    if not isinstance(key, str) or len(key) > 512 or any(char in key for char in ('/', '\\', '\x00')):
        raise FeatureRpcError('INVALID_PARAMS', 'Invalid conversation identity.')
    file_name = safe_filename(key.replace(':', '_')) + '.jsonl'
    path = get_flowly_home() / "sessions" / file_name
    messages = []
    with session_file_lock(path):
        require_session_file(path, key)
        if path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    messages.append(json.loads(line))
                except Exception:
                    continue
    return {"messages": messages}


# ── Audit (Activity → Audit) ────────────────────────────────────────────────


def audit_list(params: dict) -> dict:
    """Audit entries with filter + pagination — ``{success, entries, total,
    has_more, next_offset}`` (the desktop audit hook's shape)."""
    from flowly.audit.reader import read_entries

    try:
        limit = int(params.get("limit", 50))
    except (TypeError, ValueError):
        limit = 50
    try:
        offset = int(params.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    result = read_entries(
        audit_dir(),
        date=params.get("date") or None,
        tool=params.get("tool") or None,
        status=params.get("status") or None,
        search=params.get("search") or None,
        limit=limit,
        offset=offset,
    )
    payload: dict[str, Any] = {"success": True}
    payload.update(result if isinstance(result, dict) else {})
    return payload


def audit_stats() -> dict:
    """Folder-level audit stats (+ retention/size/enabled from config)."""
    from flowly.audit.reader import get_stats

    stats = get_stats(audit_dir())
    payload: dict[str, Any] = {"success": True}
    payload.update(stats if isinstance(stats, dict) else {})
    try:
        from flowly.config.loader import load_config

        cfg = load_config()
        payload["retention_days"] = cfg.audit.retention_days
        payload["max_size_mb"] = cfg.audit.max_size_mb
        payload["enabled"] = cfg.audit.enabled
    except Exception:
        pass
    return payload


def audit_clear() -> dict:
    """Delete every audit file (the desktop UI does the confirmation)."""
    d = audit_dir()
    if d.exists():
        for p in d.iterdir():
            if p.is_file():
                try:
                    p.unlink()
                except Exception:
                    pass
    return {"success": True}


# ── Retired: user-defined assistants and specialist models ──────────────────
#
# The main agent writes each subagent's brief itself; there are no stored
# researcher/writer/coder specialists or owner-made assistants any more. An
# older client still asks for them, so the reads answer "none" and the writes
# say plainly that the feature is gone instead of failing as unknown methods.
# Assistant files an owner made earlier stay on disk untouched.

_RETIRED_AGENTS_MESSAGE = (
    "Custom agents were retired: the agent now creates a subagent for a task itself."
)


def assistants_list_retired() -> dict:
    return {"assistants": [], "retired": True}


def subagents_assistants_retired(params: dict) -> dict:
    return {"assistants": [], "retired": True}


def agents_feature_retired(params: dict) -> dict:
    raise FeatureRpcError("FEATURE_RETIRED", _RETIRED_AGENTS_MESSAGE)


# ── Pairing (Telegram / WhatsApp device approval) ───────────────────────────


def pairing_list(params: dict) -> dict:
    """Pending pairing requests for a channel."""
    channel = params.get("channel", "telegram")
    if channel not in _PAIRING_CHANNELS:
        raise FeatureRpcError("INVALID", f"unknown pairing channel: {channel}")
    from flowly.pairing.store import list_pairing_requests

    reqs = list_pairing_requests(channel)
    return {
        "requests": [
            {
                "id": r.id,
                "code": r.code,
                "createdAt": r.created_at,
                "lastSeenAt": getattr(r, "last_seen_at", None),
                "meta": getattr(r, "meta", {}) or {},
            }
            for r in reqs
        ]
    }


def gmail_set_credentials(params: dict) -> dict:
    """Write Gmail OAuth credentials pushed by a client over the feature RPC —
    the transport-native alternative to the web app's SSH delivery, so Gmail
    works the same on a relay bot OR a self-hosted gateway (neither of which
    necessarily has SSH/IP on record). The client obtains the tokens from the
    web OAuth flow and pushes them here; the bot never sees the user's password.

    Expects ``credentials`` with at least ``refresh_token`` (plus the usual
    ``access_token`` / ``expiry`` / ``client_id`` / ``client_secret`` /
    ``email``). Returns ``willRestart`` so the email channel picks them up.
    """
    creds = params.get("credentials")
    if not isinstance(creds, dict):
        raise FeatureRpcError("INVALID", "credentials must be an object")
    if not isinstance(creds.get("refresh_token"), str) or not creds["refresh_token"].strip():
        raise FeatureRpcError("INVALID", "credentials.refresh_token is required")
    from flowly.channels.gmail_auth import save_credentials

    save_credentials(creds)
    return {"ok": True, "willRestart": True}


def _subagent_registry():
    registry = _registry()
    if registry is None:
        raise FeatureRpcError("UNAVAILABLE", "Task history is unavailable")
    try:
        registry._load_from_disk()
    except Exception as exc:
        raise FeatureRpcError("UNAVAILABLE", "Task history could not be read") from exc
    return registry


def _subagent_record(params: dict, *, allow_prefix: bool = False):
    run_id = params.get("runId")
    if not isinstance(run_id, str) or not run_id or len(run_id) > 200:
        raise FeatureRpcError("INVALID", "runId is required")
    registry = _subagent_registry()
    record = registry.get(run_id)
    if record is None and allow_prefix:
        matches = [r for r in registry.all() if r.run_id.startswith(run_id)]
        if len(matches) > 1:
            raise FeatureRpcError("CONFLICT", "Task ID is ambiguous")
        record = matches[0] if matches else None
    if record is None:
        raise FeatureRpcError("NOT_FOUND", "Task not found")
    return registry, record


def subagents_list(params: dict) -> dict:
    """Versioned full snapshot by default; optional stable cursor pagination."""
    import base64
    import math

    from flowly.agent.subagent_observation import run_view

    _validate_subagent_event_version(params)

    registry = _subagent_registry()
    records = registry.all()
    status = params.get("status")
    filters = {
        "running": lambda r: r.ended_at is None,
        "completed": lambda r: r.outcome == "ok",
        "failed": lambda r: r.outcome in ("error", "timeout"),
        "stopped": lambda r: r.outcome in ("cancelled", "interrupted"),
    }
    if status not in (None, "all", *filters):
        raise FeatureRpcError("INVALID", "Invalid task status")
    counts = {name: sum(predicate(r) for r in records) for name, predicate in filters.items()}
    if status in filters:
        records = [r for r in records if filters[status](r)]
    records.sort(key=lambda r: (r.created_at, r.run_id), reverse=True)
    cursor = params.get("cursor")
    if cursor is not None:
        try:
            if not isinstance(cursor, str) or len(cursor) > 1024:
                raise ValueError()
            created_at, run_id = json.loads(base64.urlsafe_b64decode(cursor))
            if type(created_at) not in (int, float) or not math.isfinite(created_at) or not isinstance(run_id, str):
                raise ValueError()
            records = [r for r in records if (r.created_at, r.run_id) < (created_at, run_id)]
        except Exception as exc:
            raise FeatureRpcError("INVALID", "Invalid task cursor") from exc
    limit = params.get("limit")
    if limit is not None and (type(limit) is not int or not 1 <= limit <= 200):
        raise FeatureRpcError("INVALID", "limit must be between 1 and 200")
    page = records if limit is None else records[:limit]
    next_cursor = None
    if page and len(page) < len(records):
        last = page[-1]
        next_cursor = base64.urlsafe_b64encode(json.dumps([last.created_at, last.run_id]).encode()).decode()
    return {"schemaVersion": 2, "tasks": [run_view(r, thread=_thread_of(registry, r)) for r in page],
            "counts": counts, "nextCursor": next_cursor}


def subagents_get(params: dict) -> dict:
    from flowly.agent.subagent_observation import run_view
    _validate_subagent_event_version(params)
    registry, record = _subagent_record(params)
    return {"schemaVersion": 2, "task": run_view(record, detail=True, thread=_thread_of(registry, record))}


def _validate_subagent_event_version(params: dict) -> None:
    from flowly.agent.subagent_observation import event_version
    try:
        event_version(params)
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc)) from exc


def subagents_result(params: dict) -> dict:
    registry, record = _subagent_record(params)
    try:
        return registry.read_result(record.run_id, params.get("offset", 0), params.get("limit", 32000))
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc)) from exc
    except FileNotFoundError as exc:
        raise FeatureRpcError("NOT_FOUND", "No saved result is available for this task") from exc
    except OSError as exc:
        raise FeatureRpcError("UNAVAILABLE", "The task result could not be read") from exc


def subagents_transcript(params: dict) -> dict:
    """A run's transcript, for the owner opening a subagent from the chat.

    Params: ``runId``; ``after`` (default 0) — return steps after this
    sequence number, so a client polls with the ``nextSeq`` it last got;
    ``limit`` (default 200, max 1000). ``done`` tells whether the run ended.
    """
    # A client may still hold an 8-character id from an older notice.
    registry, record = _subagent_record(params, allow_prefix=True)
    after = params.get("after", 0)
    limit = params.get("limit", 200)
    try:
        page = registry.read_transcript(record.run_id, after, limit)
    except ValueError as exc:
        raise FeatureRpcError("INVALID", str(exc)) from exc
    except FileNotFoundError as exc:
        raise FeatureRpcError("NOT_FOUND", "No such task") from exc
    except OSError as exc:
        raise FeatureRpcError("UNAVAILABLE", "The task transcript could not be read") from exc
    from flowly.agent.subagent_observation import run_view
    return {"schemaVersion": 2, "task": run_view(record, thread=_thread_of(registry, record)), **page}


def _thread_of(registry, record):
    getter = getattr(registry, "get_thread", None)
    if not record.thread_id or getter is None:
        return None
    return getter(record.thread_id)


def _subagent_thread(params: dict):
    """The thread a ``subagents.history`` call names (``threadId`` or ``runId``)."""
    from flowly.agent.subagent_threads import is_thread_id

    thread_id, run_id = params.get("threadId"), params.get("runId")
    if thread_id is None and run_id is None:
        raise FeatureRpcError("INVALID", "threadId or runId is required")
    for value in (thread_id, run_id):
        if value is not None and not is_thread_id(value):
            raise FeatureRpcError("INVALID", "threadId and runId must be subagent ids")
    registry = _subagent_registry()
    record = registry.get(run_id) if run_id is not None else None
    if run_id is not None and record is None:
        raise FeatureRpcError("NOT_FOUND", "Task not found")
    if record is not None:
        if thread_id is not None and record.thread_id != thread_id:
            raise FeatureRpcError("INVALID", "runId is not a run of threadId")
        thread_id = record.thread_id or None
        if thread_id is None:
            if record.kind == "subagent" and record.origin != "system":
                # From before subagents kept their conversation: its
                # transcript (subagents.transcript) is what there is.
                raise FeatureRpcError(
                    "SUBAGENT_THREAD_LEGACY",
                    "This subagent ran before its conversation was kept; its transcript is available.",
                )
            raise FeatureRpcError("NOT_FOUND", "This task has no conversation")
    thread = registry.get_thread(thread_id)
    if thread is None:
        legacy = registry.get(thread_id)
        if legacy is not None and not legacy.thread_id and legacy.kind == "subagent" and legacy.origin != "system":
            raise FeatureRpcError(
                "SUBAGENT_THREAD_LEGACY",
                "This subagent ran before its conversation was kept; its transcript is available.",
            )
        raise FeatureRpcError("NOT_FOUND", "Subagent not found")
    _require_parent_visible(thread.parent_session_key)
    return registry, thread


def _require_parent_visible(parent_session_key: str) -> None:
    """A subagent's conversation is readable by whoever may read the one that started it."""
    from flowly.session.ownership import require_session_file
    from flowly.utils.helpers import safe_filename

    if any(char in parent_session_key for char in ('/', '\\', '\x00')):
        raise FeatureRpcError("NOT_FOUND", "Subagent not found")
    path = get_flowly_home() / "sessions" / (safe_filename(parent_session_key.replace(':', '_')) + '.jsonl')
    require_session_file(path, parent_session_key)


def subagent_thread_rows(session_key: str):
    """``(display rows, thread)`` of the subagent conversation ``subagent:<threadId>``; read only."""
    from flowly.agent.subagent_threads import THREAD_KEY_PREFIX

    thread_id = session_key.strip()[len(THREAD_KEY_PREFIX):]
    registry, thread = _subagent_thread({"threadId": thread_id})
    try:
        rows = registry.thread_store.display_rows(thread.thread_id)
    except OSError as exc:
        raise FeatureRpcError("UNAVAILABLE", "The subagent's conversation could not be read") from exc
    return rows, thread


def _history_attachments(media_paths: list, media_assets: Any) -> list[dict]:
    """A history row's files as a chat history shows them (small previews,
    a media id for the original): the files the owner attached to a code
    session's task."""
    try:
        from flowly.gateway.server import _assets_index, _reply_media_attachments
    except ImportError:  # pragma: no cover — a host without the gateway shows no previews
        return []
    return _reply_media_attachments(media_paths, _assets_index(media_assets))


def subagents_history(params: dict) -> dict:
    """A subagent's conversation, page by page (read only).

    Params: ``threadId`` or ``runId`` (a run of the thread); ``limit``
    (1–200, default 50); ``before`` — the cursor of the page last returned,
    for the one before it. Rows are ``chat.history`` rows, oldest first, plus
    what a subagent turn says (``kind: "subagent_task" | "agent_note"``,
    ``author``, ``turn``, tool ``status``, a turn's ``outcome``). A turn
    appears once its run has ended; the running one is ``chat.inflight``'s.
    A subagent from before conversations were kept answers
    ``SUBAGENT_THREAD_LEGACY`` (its transcript is still there).
    """
    from flowly.agent.subagent_observation import run_view
    from flowly.agent.subagent_threads import thread_view
    from flowly.session.history_page import HistoryPageError, history_page
    from flowly.session.history_rows import project_rows, subagent_history_row

    registry, thread = _subagent_thread(params)
    page_params: dict = {"limit": params.get("limit", 50)}
    if params.get("before") is not None:
        page_params["before"] = params["before"]
    try:
        rows = registry.thread_store.display_rows(thread.thread_id)
    except OSError as exc:
        raise FeatureRpcError("UNAVAILABLE", "The subagent's conversation could not be read") from exc
    try:
        page, info = history_page(rows, thread.child_session_key, page_params)
    except HistoryPageError as exc:
        raise FeatureRpcError(exc.code, str(exc)) from exc
    runs = [run_view(run, thread=thread) for run in registry.runs_of_thread(thread)]
    return {
        "schemaVersion": 1,
        "thread": thread_view(thread, runs),
        "sessionKey": thread.child_session_key,
        "readOnly": True,
        "messages": project_rows([subagent_history_row(m, attachments=_history_attachments) for m in page]),
        "historyPageVersion": info.get("historyPageVersion", 1),
        "hasOlder": bool(info.get("hasOlder")),
        "before": info.get("before"),
    }


def subagents_watch(params: dict) -> dict:
    """Receive a subagent's running turns live, and what its running turn did so far.

    Params: ``threadId``. Allowed to whoever may read the conversation that
    started it (as ``subagents.history``). The transport binds the caller
    for ``leaseSeconds``: calling again renews it (clients do so about every
    90 s), ``subagents.unwatch`` or a disconnect ends it. While bound, every
    turn of the thread streams to the caller as its own chat events under
    ``sessionKey`` (``subagent:<threadId>``) — on the relay inside
    ``subagent.stream`` envelopes.

    ``inflight`` is the running turn so far (``chat.inflight``'s entry: the
    task as ``prompt``, text, steps, tool progress), taken in the same step as
    the binding, so the stream continues exactly where it ends; null when
    nothing runs. ``compaction`` is a summary in progress, as in
    ``chat.inflight``.
    """
    import time as _time

    from flowly.agent import compaction_status
    from flowly.agent.inflight import get as _inflight_get
    from flowly.agent.subagent_stream import STREAM_VERSION, WATCH_LEASE_SECONDS

    if params.get("threadId") is None:
        raise FeatureRpcError("INVALID", "threadId is required")
    _, thread = _subagent_thread({"threadId": params.get("threadId")})
    key = thread.child_session_key
    return {
        "schemaVersion": 1,
        "ok": True,
        "watching": True,
        "threadId": thread.thread_id,
        "sessionKey": key,
        "status": thread.status,
        "activeRunId": thread.active_run_id,
        "leaseSeconds": int(WATCH_LEASE_SECONDS),
        "streamVersion": STREAM_VERSION,
        "inflight": _inflight_get(key),
        "compaction": compaction_status.get(key, _time.time()),
    }


def subagents_unwatch(params: dict) -> dict:
    """Stop receiving a subagent's turns live (``subagents.watch``). Idempotent."""
    from flowly.agent.subagent_threads import is_thread_id, thread_session_key

    thread_id = params.get("threadId")
    if not is_thread_id(thread_id):
        raise FeatureRpcError("INVALID", "threadId must be a subagent id")
    return {"schemaVersion": 1, "ok": True, "watching": False, "threadId": thread_id,
            "sessionKey": thread_session_key(thread_id)}


def subagents_stats(params: dict) -> dict:
    """How this bot's subagents went over a period: runs, outcomes, time, tokens.

    Params: ``days`` (1–365, default 30); ``includeSystem`` (default false —
    the agent's own upkeep, such as self-review, is left out). Read from the
    metric lines each ended run leaves (flowly/agent/subagent_metrics.py),
    which outlive the runs themselves.
    """
    from pathlib import Path

    from flowly.agent.subagent_metrics import metrics_path, read_metrics, summarize

    days = params.get("days", 30)
    if type(days) is not int or not 1 <= days <= 365:
        raise FeatureRpcError("INVALID", "days must be a whole number from 1 to 365")
    include_system = params.get("includeSystem", False)
    if not isinstance(include_system, bool):
        raise FeatureRpcError("INVALID", "includeSystem must be true or false")
    registry = _subagent_registry()
    try:
        rows = read_metrics(metrics_path(Path(registry._path)))
    except OSError as exc:
        raise FeatureRpcError("UNAVAILABLE", "Subagent metrics could not be read") from exc
    return {"schemaVersion": 1, **summarize(rows, days=days, include_system=include_system)}


async def subagents_cancel(params: dict) -> dict:
    _, record = _subagent_record(params, allow_prefix=True)
    if record.ended_at is not None:
        return {"ok": True, "runId": record.run_id, "run_id": record.run_id[:8], "status": record.outcome}
    # A task delegated with the retired delegate_to has no live owner in
    # this process: a restart settles it.
    manager = None if record.kind == "delegate" else _subagent_manager()
    if manager is None:
        raise FeatureRpcError("UNAVAILABLE", "This task cannot be stopped here")
    # A client's stop is the owner's: the main agent is told of it.
    result = json.loads(await manager.cancel(record.run_id, by="owner"))
    if result.get("status") == "error":
        raise FeatureRpcError("CONFLICT", result.get("error", "Task state changed"))
    return {"ok": True, "runId": record.run_id, "run_id": record.run_id[:8], "status": record.outcome or result.get("status")}


async def subagents_spawn(params: dict) -> dict:
    """Manually launch a background subagent for an ad-hoc task.

    A user-initiated spawn from a client UI (TUI ``/subagents <task>``). It
    runs a subagent on the bot's model and announces the result back to the
    origin session asynchronously, so the chat the user spawned from receives
    the answer when it's ready.

    Params:
      ``task`` (required) — what the subagent should do.
      ``sessionKey`` — origin session ("channel:chat_id"); the result is
        announced here. Defaults to ``cli:direct``.

    Returns ``{"ok": True, "runId": <id>, "displayName": <name>}``.
    """
    task = params.get("task")
    if not isinstance(task, str) or not task.strip():
        raise FeatureRpcError("INVALID", "task must be a non-empty string")
    task = task.strip()

    manager = _subagent_manager()
    if manager is None:
        raise FeatureRpcError(
            "UNAVAILABLE", "manual spawn needs a live gateway (not available here)"
        )

    # Split "channel:chat_id" so the async result re-enters this exact session
    # (spawn rebuilds parent_session_key as f"{channel}:{chat_id}").
    session_key = str(params.get("sessionKey") or "cli:direct")
    if ":" in session_key:
        origin_channel, origin_chat_id = session_key.split(":", 1)
    else:
        origin_channel, origin_chat_id = "cli", session_key

    raw = await manager.spawn(
        task=task,
        label="manual",
        origin_channel=origin_channel,
        origin_chat_id=origin_chat_id,
        cleanup="keep",
        wait=False,
        # The owner typed this task in a client: it is theirs.
        origin="owner",
    )
    # An async (wait=False) spawn always returns a JSON envelope: on success
    # ``{"status": "dispatched", "run_id": ..., "label": ...}``, on refusal
    # ``{"status": "rejected"|"forbidden"|"error", "error": ...}`` (concurrency
    # cap / recursion guard). Parse the status — DON'T treat every JSON return
    # as a refusal, which would wrongly error out a subagent that did launch.
    payload: dict = {}
    if isinstance(raw, str):
        try:
            payload = json.loads(raw)
        except Exception:
            payload = {}
    status = str(payload.get("status") or "")
    if status in ("rejected", "forbidden", "error", "refused"):
        raise FeatureRpcError(
            "REJECTED",
            str(payload.get("error") or payload.get("message") or "subagent spawn refused"),
        )

    return {
        "ok": True,
        "runId": str(payload.get("run_id") or ""),
        "displayName": str(payload.get("label") or task[:60]),
    }


# ── code sessions (flowly.code_sessions) ────────────────────────────────────
#
# The owner's own door to a code session: which engines can run here, start a
# session in a folder, write into one. The agent's door is the code_session
# tool. A session the owner started, and every turn the owner wrote, reports
# to nobody: the owner watches it through subagents.watch like any subagent.

_CODE_TEXT_MAX = 100_000


def _code_sessions_owner_only() -> None:
    """FORBIDDEN for an account the owner shared voice or chat with.

    A code session works on this computer with the owner's own Claude or
    Codex plan, and the list shows the owner's own work: only the owner
    (Desktop, or their phone through the relay) starts, writes into or lists
    them.
    """
    if has_voice_account():
        raise FeatureRpcError("FORBIDDEN", "Only this computer's owner can use code sessions.")


# Why a code session could not start, as the app says it in the owner's
# language: the folder's refusal (flowly/code_sessions/folders.py) or that
# another session works there or the computer's limit is reached.
_CODE_REFUSALS = {
    "folder_busy": "FOLDER_BUSY",
    "too_many": "TOO_MANY_SESSIONS",
}


def _code_refusal(result: dict, fallback: str) -> str:
    """The RPC error code for a refused code-session start: FOLDER_<WHY>, FOLDER_BUSY, TOO_MANY_SESSIONS or ``fallback``."""
    code = str(result.get("code") or "")
    if code.startswith("folder_") and code != "folder_busy":
        return code.upper()
    return _CODE_REFUSALS.get(code, fallback)


def _code_sessions_ready() -> tuple[Any, Any]:
    """The manager and configuration, or UNAVAILABLE when code sessions are off."""
    from flowly.code_sessions import enabled

    manager = _subagent_manager()
    if manager is None:
        raise FeatureRpcError("UNAVAILABLE", "Code sessions need a running agent.")
    config = manager.code_config()
    if not enabled(config):
        raise FeatureRpcError("UNAVAILABLE", "Code sessions are off.")
    return manager, config


def _code_text(params: dict, key: str, *, limit: int, required: bool = False) -> str:
    value = params.get(key)
    if value is None or value == "":
        if required:
            raise FeatureRpcError("INVALID", f"{key} is required")
        return ""
    if not isinstance(value, str):
        raise FeatureRpcError("INVALID", f"{key} must be a string")
    value = value.strip()
    if required and not value:
        raise FeatureRpcError("INVALID", f"{key} is required")
    if len(value) > limit:
        raise FeatureRpcError("INVALID", f"{key} is too long")
    return value


def _code_files(params: dict) -> list[str]:
    """The files sent with an owner's message to a code session, saved on this
    computer (``attachments``, ``chat.send``'s shape); INVALID when refused."""
    from flowly.code_sessions.files import OwnerFilesRefused, save_owner_files
    from flowly.session.ownership import SessionAccessError

    try:
        return save_owner_files(params.get("attachments"))
    except OwnerFilesRefused as exc:
        raise FeatureRpcError("INVALID", str(exc)) from exc
    except SessionAccessError as exc:
        raise FeatureRpcError("FORBIDDEN", "That file is not one this agent may read.") from exc


def _code_run_view(manager: Any, run_id: str) -> dict | None:
    from flowly.agent.subagent_observation import run_view

    record = manager.registry.get(run_id)
    if record is None:
        return None
    return run_view(record, thread=manager.registry.get_thread(record.thread_id) if record.thread_id else None)


_CODE_SETTINGS_KEYS = ("codeSessions", "code_sessions")


async def _code_settings(*, refresh: bool = False) -> dict:
    from flowly.code_sessions.availability import engine_status, forget_status, platform_reason
    from flowly.config.loader import load_config

    config = load_config()
    section = config.tools.code_sessions
    if refresh:
        forget_status()
    return {
        "enabled": bool(section.enabled),
        "permission": section.permission,
        # What keeps them from running here whatever the switch says (cloud, sandbox, windows).
        "reason": platform_reason() or None,
        "engines": await engine_status(config, as_if_on=True),
        # An account the computer is shared with reads the switch, never turns it.
        "canChange": not has_voice_account(),
    }


async def code_sessions_settings_get(params: dict) -> dict:
    """Code sessions' own setting, for the switch in the agent's Access page.

    ``{"enabled", "permission", "reason", "engines", "canChange"}``: ``reason`` names what
    keeps them from running on this computer whatever the switch says
    (``cloud``, ``windows``; ``sandbox`` until the agent restarts), else
    null; ``engines`` are code.sessions.engines' rows as they would be with
    the switch on (installed, signed in), so the page says what is missing
    before the owner turns it on. Read whether the switch is on or off.
    """
    return await _code_settings(refresh=params.get("refresh") is True)


async def code_sessions_settings_set(params: dict) -> dict:
    """The owner turns code sessions on or off, or sets their default permission.

    Params: ``enabled`` (bool) and/or ``permission`` (``auto`` | ``ask``).
    Written to ``tools.codeSessions`` in config.json and in force at once,
    without a restart: the agent's ``code_session`` tool offers itself only
    while the switch is on, and every code.sessions call reads it. Turned
    off, a session at work finishes its turn and no new one starts.

    Only this computer's owner: an account given voice or chat access cannot
    hand the computer's code to Claude Code or Codex. Turning them on where
    they cannot run (a cloud computer, Windows) is UNAVAILABLE. Returns the
    settings as code.sessions.settings.get gives them.
    """
    from flowly.code_sessions import PERMISSIONS
    from flowly.code_sessions.availability import platform_reason
    from flowly.config.loader import get_config_path
    from flowly.integrations.config_io import _atomic_write_json, _load_raw_or_empty

    _code_sessions_owner_only()
    change: dict[str, Any] = {}
    if "enabled" in params:
        if not isinstance(params["enabled"], bool):
            raise FeatureRpcError("INVALID", "enabled must be true or false")
        change["enabled"] = params["enabled"]
    if "permission" in params:
        if params["permission"] not in PERMISSIONS:
            raise FeatureRpcError("INVALID", "permission is auto or ask.")
        change["permission"] = params["permission"]
    if not change:
        raise FeatureRpcError("INVALID", "Give enabled or permission.")
    reason = platform_reason()
    if change.get("enabled") is True and reason in ("cloud", "windows"):
        where = "a cloud computer" if reason == "cloud" else "Windows yet"
        raise FeatureRpcError("UNAVAILABLE", f"Code sessions do not run on {where}.")

    path = get_config_path()
    raw = _load_raw_or_empty(path)
    tools = raw.get("tools")
    if not isinstance(tools, dict):
        tools = raw["tools"] = {}
    # Keep the key the file already uses (the loader takes both spellings).
    key = next((name for name in _CODE_SETTINGS_KEYS if isinstance(tools.get(name), dict)), _CODE_SETTINGS_KEYS[0])
    section = tools.get(key)
    if not isinstance(section, dict):
        section = tools[key] = {}
    section.update(change)
    _atomic_write_json(path, raw)

    registry = _tool_access_registry()
    if registry is not None:
        try:
            # The tool reads the switch live; its offer is cached briefly.
            registry.invalidate_availability("code_session")
        except Exception:
            from loguru import logger

            logger.debug("code_session availability not dropped", exc_info=True)
    return await _code_settings()


async def code_sessions_engines(params: dict) -> dict:
    """Claude Code and Codex on this computer: installed, signed in, able to run.

    ``{"engines": [{"id", "name", "installed", "signedIn", "available",
    "reason"}]}``; ``reason`` names what stops one (``signed_out``,
    ``missing``, ``cloud``, ``windows``…).
    """
    from flowly.code_sessions.availability import engine_status, forget_status

    _, config = _code_sessions_ready()
    if params.get("refresh") is True:
        # The owner just signed in somewhere: ask the engines again.
        forget_status()
    return {"engines": await engine_status(config)}


async def code_sessions_start(params: dict) -> dict:
    """The owner starts a code session in a folder.

    Params: ``sessionKey`` (the conversation it belongs to), ``engine``,
    ``folder``, ``text`` (the first message), and optionally ``title``,
    ``permission`` (``auto`` | ``ask``), ``model``, ``effort`` and ``adopt``:
    ``{"engine", "sessionId"}`` continues a copy of a session from outside
    Flowly; ``{"engine": "claude_code", "latest": true}`` the folder's latest
    Claude Code session (or a new one when it has none). ``attachments``:
    files sent with the first message, ``chat.send``'s inline shape (at most
    10; never an uploaded ``cdnUrl``, since the engine reads them on this
    computer). They are saved under the home's media folder; the engine gets
    pictures natively and every file's path (flowly/code_sessions/files.py).
    ``silent``: ``true`` when nobody but the caller follows the run (a
    workflow's code step reads its result itself), so the run sends no
    report notice to the conversation; a session the owner starts reports to
    nobody either way.

    ``offer``: the agent's offer (its ``code_session`` call id) the owner
    pressed; pressed again it opens the session it started
    (``"already": true``) instead of starting a second one.

    ``{"ok": true, "runId", "threadId", "run": <run view>}``. INVALID for a
    file that cannot be received; FORBIDDEN for a local path this agent may
    not read.
    """
    _code_sessions_owner_only()
    from flowly.code_sessions import ADOPT_LATEST, ENGINES

    manager, _ = _code_sessions_ready()
    session_key = _code_text(params, "sessionKey", limit=512, required=True)
    engine = _code_text(params, "engine", limit=32, required=True)
    if engine not in ENGINES:
        raise FeatureRpcError("INVALID", "engine is claude_code or codex")
    folder = _code_text(params, "folder", limit=4096, required=True)
    text = _code_text(params, "text", limit=_CODE_TEXT_MAX, required=True)
    title = _code_text(params, "title", limit=200)
    silent = params.get("silent", False)
    if not isinstance(silent, bool):
        raise FeatureRpcError("INVALID", "silent must be true or false")
    media = _code_files(params)
    adopt = ""
    raw_adopt = params.get("adopt")
    if raw_adopt is not None:
        if not isinstance(raw_adopt, dict) or raw_adopt.get("engine") != engine:
            raise FeatureRpcError("INVALID", "adopt must name the same engine")
        if raw_adopt.get("latest") is True:
            adopt = ADOPT_LATEST
        else:
            adopt = _code_text(raw_adopt, "sessionId", limit=128, required=True)
            if adopt == ADOPT_LATEST:
                raise FeatureRpcError("INVALID", "That session id is not one an engine takes.")
    channel, chat_id = session_key.split(":", 1) if ":" in session_key else ("desktop", session_key)
    started = json.loads(await manager.spawn(
        task=text, display_name=title[:80] or None, origin="owner",
        origin_channel=channel, origin_chat_id=chat_id, parent_session_key=session_key,
        engine=engine, cwd=folder, adopt=adopt,
        permission=_code_text(params, "permission", limit=16),
        engine_model=_code_text(params, "model", limit=100),
        engine_effort=_code_text(params, "effort", limit=16),
        written_by="owner",
        media=media,
        silent=silent,
        offer=_code_text(params, "offer", limit=128),
    ))
    if started.get("status") != "started":
        raise FeatureRpcError(_code_refusal(started, "INVALID" if started.get("code") == "settings" else "REJECTED"),
                              str(started.get("error") or "The code session could not start."))
    run_id = str(started["run_id"])
    reply = {"ok": True, "runId": run_id, "threadId": str(started.get("agent_id") or ""),
             "run": _code_run_view(manager, run_id)}
    if started.get("already"):
        reply["already"] = True
    return reply


async def code_sessions_send(params: dict) -> dict:
    """The owner writes into a code session.

    ``text`` and/or ``attachments`` (as in ``code.sessions.start``; files
    alone are a message). ``{"ok": true, "runId", "run"}`` when it starts the
    session's next turn; ``{"ok": true, "queued": true}`` while a turn runs
    (it starts the next one, files and all). INVALID for a subagent that is
    not a code session, a message with neither words nor files, a file that
    cannot be received or a closed session.
    """
    _code_sessions_owner_only()
    from flowly.agent.subagent_threads import is_thread_id

    manager, _ = _code_sessions_ready()
    thread_id = _code_text(params, "threadId", limit=128, required=True)
    if not is_thread_id(thread_id):
        raise FeatureRpcError("INVALID", "threadId is not a session")
    media = _code_files(params)
    text = _code_text(params, "text", limit=_CODE_TEXT_MAX, required=not media)
    result = await manager.owner_turn(thread_id, text, media=media)
    status = result.get("status")
    if status == "started":
        run_id = str(result["run_id"])
        return {"ok": True, "runId": run_id, "run": _code_run_view(manager, run_id)}
    if status == "queued":
        return {"ok": True, "queued": True}
    if status in ("busy", "full"):
        raise FeatureRpcError("CONFLICT", str(result.get("error") or "The session is busy."))
    if status == "rejected":
        raise FeatureRpcError(_code_refusal(result, "REJECTED"),
                              str(result.get("error") or "The session cannot start now."))
    raise FeatureRpcError("INVALID", str(result.get("error") or "This session takes no message."))


async def code_sessions_update(params: dict) -> dict:
    """The owner changes how a session goes on: its model, effort or permission.

    ``threadId`` and any of ``model``, ``effort`` ("" = the engine's own
    default) and ``permission`` ("auto" | "ask"). In force from the
    session's next turn; a running one keeps what it began with. ``{"ok":
    true, "thread": thread view}``. INVALID for a value the engine does not
    take, a subagent that is not a code session, or a closed session.
    """
    _code_sessions_owner_only()
    from flowly.agent.subagent_observation import run_view
    from flowly.agent.subagent_threads import is_thread_id, thread_view
    from flowly.code_sessions import settings_error

    manager, config = _code_sessions_ready()
    thread_id = _code_text(params, "threadId", limit=128, required=True)
    thread = manager.registry.get_thread(thread_id) if is_thread_id(thread_id) else None
    if thread is None or not thread.engine:
        raise FeatureRpcError("INVALID", "threadId is not a code session")
    if thread.status != "open":
        raise FeatureRpcError("INVALID", "This session is closed.")
    given = {key: _code_text(params, key, limit=limit) for key, limit in
             (("model", 100), ("effort", 16), ("permission", 16)) if key in params}
    if not given:
        raise FeatureRpcError("INVALID", "Nothing to change")
    if "permission" in given and not given["permission"]:
        raise FeatureRpcError("INVALID", "permission is auto or ask.")
    refused = settings_error(thread.engine, **given)
    if refused:
        raise FeatureRpcError("INVALID", refused)
    changes = {}
    if "model" in given:
        changes["engine_model"] = given["model"] or await _code_default_model(thread.engine, config)
    if "effort" in given:
        changes["engine_effort"] = given["effort"]
    if "permission" in given:
        changes["permission"] = given["permission"]
    updated = manager.registry.update_thread(thread_id, **changes)
    if updated is None:
        raise FeatureRpcError("UNAVAILABLE", "The session could not be saved.")
    runs = [run_view(run, thread=updated) for run in manager.registry.runs_of_thread(updated)[-1:]]
    return {"ok": True, "thread": thread_view(updated, runs)}


async def _code_default_model(engine: str, config: Any) -> str:
    """The engine's default model by name: an engine's session keeps the model it last ran,
    so going back to the default is asked for, not left out."""
    from flowly.code_sessions.availability import codex_bin
    from flowly.code_sessions.models import ModelsUnavailable, engine_models

    if engine == "claude_code":
        return "default"
    binary = codex_bin(config)
    try:
        rows = await engine_models(engine, binary) if binary else []
    except ModelsUnavailable:
        rows = []
    offered = [row for row in rows if row.get("listed") is not False]
    row = next((r for r in offered if r.get("configured")), None) or next((r for r in offered if r.get("isDefault")), None)
    return str((row or {}).get("id") or "")


async def code_sessions_history(params: dict) -> dict:
    """What was said in a session before Flowly continued it, page by page.

    Params: ``engine`` and ``sessionId`` (a row of ``code.sessions.list``'s
    ``outside``), or ``threadId`` (a Flowly session that continues a copy of
    one: only what came before the copy); ``cursor`` for the page before the
    one last returned; ``limit`` in turns (1-30). ``{"readable", "messages":
    history rows, oldest first, "nextCursor"}``. ``readable`` is false when
    nothing came before, or its record is gone or not understood. UNREADABLE
    when it could not be read now (UNAVAILABLE is code sessions being off).
    """
    _code_sessions_owner_only()
    from flowly.agent.subagent_threads import is_thread_id
    from flowly.code_sessions import ENGINES, settings_error
    from flowly.code_sessions.availability import codex_bin
    from flowly.code_sessions.history import MAX_PAGE_TURNS, PAGE_TURNS, claude_history, codex_history
    from flowly.code_sessions.outside import ListFailed
    from flowly.session.history_rows import history_row, project_rows

    manager, config = _code_sessions_ready()
    limit = params.get("limit", PAGE_TURNS)
    if type(limit) is not int or not 1 <= limit <= MAX_PAGE_TURNS:
        raise FeatureRpcError("INVALID", f"limit is 1 to {MAX_PAGE_TURNS} turns")
    cursor = _code_text(params, "cursor", limit=4096)
    before, own_id = None, ""
    if params.get("threadId"):
        thread_id = _code_text(params, "threadId", limit=128)
        thread = manager.registry.get_thread(thread_id) if is_thread_id(thread_id) else None
        if thread is None or not thread.engine:
            raise FeatureRpcError("INVALID", "threadId is not a code session")
        engine, session_id, before = thread.engine, thread.adopted_from, thread.created_at
        own_id = thread.engine_session_id
    else:
        engine = _code_text(params, "engine", limit=32, required=True)
        session_id = _code_text(params, "sessionId", limit=128, required=True)
        if engine not in ENGINES or settings_error(engine, adopt=session_id):
            raise FeatureRpcError("INVALID", "That is not a session of Claude Code or Codex")
    nothing = {"readable": False, "messages": [], "nextCursor": None}
    if not session_id:
        return nothing
    if engine == "claude_code":
        try:
            page = await claude_history([session_id, own_id], cursor=cursor, limit=limit, before=before)
        except ListFailed as exc:
            raise FeatureRpcError("UNREADABLE", f"This session's messages could not be read ({exc.code}).") from None
        if page is None:
            return nothing
        return {"readable": True, "messages": project_rows([history_row(row) for row in page[0]]),
                "nextCursor": page[1] or None}
    binary = codex_bin(config)
    if binary is None:
        raise FeatureRpcError("UNREADABLE", "Codex is not installed on this computer.")
    try:
        rows, following = await codex_history(binary, session_id, cursor=cursor, limit=limit, before=before)
    except ListFailed as exc:
        raise FeatureRpcError("UNREADABLE", f"Codex did not give this session's messages ({exc.code}).") from None
    return {"readable": True, "messages": project_rows([history_row(row) for row in rows]),
            "nextCursor": following or None}


async def code_sessions_context(params: dict) -> dict:
    """How full a session's context is, when Flowly has not run it since it could tell.

    Params: ``threadId``, or ``engine`` and ``sessionId`` (an outside row).
    ``{"contextUsed", "contextWindow"}`` in tokens, null while unknown. Read
    from that one session's own record, read only
    (``code_sessions.context`` for Claude Code, ``codex_context`` for Codex).
    """
    _code_sessions_owner_only()
    from flowly.agent.subagent_threads import context_fields, is_thread_id
    from flowly.code_sessions import ENGINES, settings_error
    from flowly.code_sessions.availability import codex_bin
    from flowly.code_sessions.codex_context import codex_context
    from flowly.code_sessions.context import claude_context

    manager, config = _code_sessions_ready()
    thread = None
    if params.get("threadId"):
        thread_id = _code_text(params, "threadId", limit=128)
        thread = manager.registry.get_thread(thread_id) if is_thread_id(thread_id) else None
        if thread is None or not thread.engine:
            raise FeatureRpcError("INVALID", "threadId is not a code session")
        engine, session_id = thread.engine, thread.engine_session_id or thread.adopted_from
        known = context_fields(thread)
        if known["contextUsed"] and known["contextWindow"]:
            return known
    else:
        engine = _code_text(params, "engine", limit=32, required=True)
        session_id = _code_text(params, "sessionId", limit=128, required=True)
        if engine not in ENGINES or settings_error(engine, adopt=session_id):
            raise FeatureRpcError("INVALID", "That is not a session of Claude Code or Codex")
    used = window = 0
    if session_id and engine == "claude_code":
        used, window = await claude_context(manager.registry, session_id)
    elif session_id and (binary := codex_bin(config)):
        used, window = await codex_context(binary, session_id)
    if thread is not None and used and window:
        # Unless a turn that ended meanwhile has said it itself.
        now = manager.registry.get_thread(thread.thread_id)
        if now is not None and not now.engine_context_used:
            manager.registry.update_thread(thread.thread_id, engine_context_used=used, engine_context_window=window)
    return {"contextUsed": used or None, "contextWindow": window or None}


#: How long one engine's list is reused: the Desktop list re-reads it as it opens.
_CODE_LIST_TTL_S = 10.0
_code_list_cache: dict[tuple[str, str], tuple[float, Any]] = {}


def _code_list_cached(key: tuple[str, str]) -> Any | None:
    import time as _time

    hit = _code_list_cache.get(key)
    if hit and _time.monotonic() - hit[0] < _CODE_LIST_TTL_S:
        return hit[1]
    return None


def _code_list_keep(key: tuple[str, str], value: Any) -> None:
    import time as _time

    if len(_code_list_cache) > 64:
        _code_list_cache.clear()
    _code_list_cache[key] = (_time.monotonic(), value)


async def code_sessions_models(params: dict) -> dict:
    """The models an engine offers this computer's sign-in, read from the engine.

    Params: ``engine``, optionally ``refresh`` (read it again now).
    ``{"engine", "models": [{"id", "name", "description", "efforts",
    "defaultEffort", "isDefault"}]}``; ``id`` is what a session's ``model``
    takes. UNAVAILABLE when the engine cannot run here or did not answer
    (the client then takes a typed name).
    """
    from flowly.code_sessions import ENGINES
    from flowly.code_sessions.availability import claude_bin, codex_bin, engine_reason
    from flowly.code_sessions.models import ModelsUnavailable, engine_models

    _, config = _code_sessions_ready()
    engine = _code_text(params, "engine", limit=32, required=True)
    if engine not in ENGINES:
        raise FeatureRpcError("INVALID", "engine is claude_code or codex")
    if await engine_reason(config, engine):
        raise FeatureRpcError("UNAVAILABLE", "That engine can't run here.")
    binary = claude_bin(config) if engine == "claude_code" else codex_bin(config)
    if not binary:
        raise FeatureRpcError("UNAVAILABLE", "That engine is not installed.")
    try:
        models = await engine_models(engine, binary, refresh=params.get("refresh") is True)
    except ModelsUnavailable as exc:
        raise FeatureRpcError("UNAVAILABLE", f"The engine did not give its models ({exc.code}).") from None
    return {"engine": engine, "models": models}


async def code_sessions_list(params: dict) -> dict:
    """This computer's code sessions: Flowly's own and the engines' others.

    Params: ``engine`` (only that one) and ``cursor`` (Codex's next page;
    the Claude Code list is not paged). ``refresh: true`` skips the 10 s
    cache. ``{"flowly": [thread view…], "outside": [row…], "nextCursor",
    "errors": {engine: "missing" | "unreadable" | "timeout"}}``. One engine
    failing fills ``errors`` and never fails the other.
    """
    _code_sessions_owner_only()
    from flowly.agent.subagent_observation import run_view
    from flowly.agent.subagent_threads import thread_view
    from flowly.code_sessions import ENGINES
    from flowly.code_sessions import availability, outside

    manager, config = _code_sessions_ready()
    engine = _code_text(params, "engine", limit=32)
    if engine and engine not in ENGINES:
        raise FeatureRpcError("INVALID", "engine is claude_code or codex")
    cursor = _code_text(params, "cursor", limit=1024)
    if cursor and engine not in ("", "codex"):
        raise FeatureRpcError("INVALID", "Only the Codex list has pages")
    refresh = params.get("refresh") is True
    wanted = [engine] if engine else (["codex"] if cursor else list(ENGINES))

    registry = manager.registry
    threads = [t for t in registry.threads() if t.engine and (not engine or t.engine == engine)]
    own_ids = {t.engine_session_id for t in threads if t.engine_session_id}
    flowly_rows = []
    if not cursor:
        for thread in sorted(threads, key=lambda t: t.last_run_ended_at or t.created_at, reverse=True):
            latest = registry.get(thread.runs[-1]) if thread.runs else None
            flowly_rows.append(thread_view(thread, [run_view(latest, thread=thread)] if latest else []))

    outside_rows: list[dict] = []
    errors: dict[str, str] = {}
    next_cursor = ""

    async def claude() -> None:
        binary = availability.claude_bin(config)
        if binary is None:
            errors["claude_code"] = "missing"
            return
        key = ("claude_code", "")
        rows = None if refresh else _code_list_cached(key)
        if rows is None:
            rows = await outside.claude_open_sessions(binary, own_pids=manager.engine_pids(),
                                                      own_session_ids=own_ids)
            _code_list_keep(key, rows)
        outside_rows.extend(r for r in rows if r["sessionId"] not in own_ids)

    async def codex() -> None:
        nonlocal next_cursor
        binary = availability.codex_bin(config)
        if binary is None:
            errors["codex"] = "missing"
            return
        key = ("codex", cursor)
        page = None if refresh else _code_list_cached(key)
        if page is None:
            page = await outside.codex_sessions(binary, own_session_ids=own_ids, cursor=cursor)
            _code_list_keep(key, page)
        rows, next_cursor = page
        outside_rows.extend(r for r in rows if r["sessionId"] not in own_ids)

    async def guarded(name: str, read) -> None:
        try:
            await read()
        except outside.ListFailed as exc:
            errors[name] = exc.code

    await asyncio.gather(*(guarded(name, claude if name == "claude_code" else codex) for name in wanted))
    outside_rows.sort(key=lambda r: r.get("updatedAt") or 0.0, reverse=True)
    return {"flowly": flowly_rows, "outside": outside_rows, "nextCursor": next_cursor or None,
            "errors": errors}


def board_snapshot() -> dict:
    """The shared task board as columns, counts, assignment, and run state.

    Wrapped as ``{"snapshot": <data>}`` to match the legacy gateway WS handler
    (`_ws_rpc_board_snapshot`) this method now shadows in FEATURE_METHODS — the
    TUI client reads ``reply.get("snapshot")``, so the envelope must stay."""
    store, _ = _board()
    if store is None:
        raise FeatureRpcError("UNAVAILABLE", "Board not configured")
    return {"snapshot": store.snapshot()}


async def board_action(params: dict) -> dict:
    """Apply a validated shared-board action over either transport."""
    from flowly.board.actions import apply_board_action

    store, orchestrator = _board()
    result, status = await apply_board_action(store, orchestrator, params)
    if status >= 400 and not result.get("ok"):
        raise FeatureRpcError("BOARD", result.get("error", "board action failed"))
    return result


def board_card(params: dict) -> dict:
    """Full audit detail for ONE card — for the desktop/iOS task-detail view:

    * ``card``: the card with its notes (full result, error, status, timestamps).
    * ``run``:  the linked subagent run's timing + outcome + the **tool trace**
                (every tool call: name, arg/result sizes, status, duration_ms),
                or null if the card hasn't run / the run record is gone.
    """
    store, _ = _board()
    if store is None:
        raise FeatureRpcError("UNAVAILABLE", "Board not configured")
    card_id = (params.get("cardId") or params.get("id") or "").strip()
    if not card_id:
        raise FeatureRpcError("INVALID", "cardId required")
    card = store.get_card(card_id, with_notes=True)
    if card is None:
        return {"card": None, "run": None}

    raw_attempts = store.get_runs(card_id)
    run = None
    reg = _registry()
    rec = None
    if reg is not None:
        run_id = getattr(card, "run_id", None)
        rec = reg.get(run_id) if run_id else None
        # Fallback: cards run before run_id linking (or after a re-run) still have
        # a registry record labelled with the card id — surface its trace too.
        if rec is None:
            rec = reg.latest_by_label(card_id)
    if rec is not None:
        run = {
            "runId": rec.run_id,
            "startedAt": rec.started_at,
            "endedAt": rec.ended_at,
            "outcome": rec.outcome,
            "error": rec.error,
            "model": rec.model,
            "toolTrace": list(rec.tool_trace or []),
        }
    if run is None and raw_attempts:
        latest = raw_attempts[-1]
        profile = str(latest.get("profile") or "")
        worker_run_id = str(latest.get("workerRunId") or "")
        if profile and profile != "default" and worker_run_id:
            run = _board_worker_audit(profile, worker_run_id)
    attempts = [
        {
            "attempt": item["attempt"],
            "status": item["status"],
            "startedAt": item["startedAt"],
            "completedAt": item["completedAt"],
        }
        for item in raw_attempts
    ]
    # Actor and payload are authenticated Board audit data, not model-authored
    # display labels. Preserve them over RPC so clients can resolve stable
    # profile IDs to the current agent directory and explain who performed
    # each action. Older clients safely ignore the additive fields.
    activity = [
        {
            "kind": item["kind"],
            "actor": item["actor"],
            "payload": item["payload"],
            "createdAt": item["createdAt"],
        }
        for item in store.get_events(card_id)
    ]
    return {
        "card": card.to_dict(),
        "run": run,
        "attempts": attempts,
        "activity": activity,
        "dependencies": store.get_dependencies(card_id),
    }


# ── Cron / scheduled jobs ──────────────────────────────────────────────────
# Read/write the SAME CronService the relay's Firestore/web path uses — these
# RPCs are additive (list/add/update/remove/run/output for a desktop+iOS UI over
# relay AND gateway). The relay's cron delivery is untouched.


def _cron_job_to_dict(j, run: dict | None = None) -> dict:
    """Serialize a CronJob to the UI shape (mirrors the jobs.json on-disk form).

    ``run`` is the job's in-flight run record (``CronService.current_run``)
    when it is executing right now, and None otherwise. It rides along in
    ``state`` so one ``cron.list`` answers both "what is scheduled" and "what
    is happening", and ``sessionKey`` tells a client which session to follow
    for the live output.
    """
    return {
        "id": j.id,
        "name": j.name,
        "enabled": j.enabled,
        "lifecycle": j.lifecycle,
        "completedAtMs": j.completed_at_ms,
        "archivedAtMs": j.archived_at_ms,
        "source": j.source,
        "sourceId": j.source_id,
        # The session a run of this job executes under — stable, so a client
        # can subscribe to its live output via ``chat.inflight``.
        "sessionKey": f"cron:{j.id}",
        "schedule": {
            "kind": j.schedule.kind,
            "atMs": j.schedule.at_ms,
            "everyMs": j.schedule.every_ms,
            "expr": j.schedule.expr,
            "tz": j.schedule.tz,
        },
        "payload": {
            "kind": j.payload.kind,
            "message": j.payload.message,
            "deliver": j.payload.deliver,
            "channel": j.payload.channel,
            "to": j.payload.to,
        },
        "state": {
            "nextRunAtMs": j.state.next_run_at_ms,
            "lastRunAtMs": j.state.last_run_at_ms,
            "lastStatus": j.state.last_status,
            "lastError": j.state.last_error,
            "lastDeliveryError": j.state.last_delivery_error,
            "lastOutputError": j.state.last_output_error,
            "lastRunId": j.state.last_run_id,
            "consecutiveFailures": j.state.consecutive_failures,
            "retryAttempt": j.state.retry_attempt,
            "running": run is not None,
            "runId": (run or {}).get("runId"),
            "runStartedAtMs": (run or {}).get("startedAtMs"),
        },
        "origin": (
            {
                "platform": j.origin.platform,
                "chatId": j.origin.chat_id,
                "chatName": j.origin.chat_name,
                "threadId": j.origin.thread_id,
            }
            if j.origin
            else None
        ),
        "createdAtMs": j.created_at_ms,
        "updatedAtMs": j.updated_at_ms,
        "repeatTimes": j.repeat_times,
        "retryMaxAttempts": j.retry_max_attempts,
        "retryBackoffMs": list(j.retry_backoff_ms or []),
        "repeatCompleted": j.repeat_completed,
        "model": j.model,
        "provider": j.provider,
    }


def _refuse_workflow_job(svc, jid: str, *, by_name: bool = True) -> None:
    """Refuse a call that would reach a flow's schedule trigger.

    Those jobs belong to the workflow service (``flowly.workflows.schedule``);
    the owner changes or turns off the flow instead. ``cron.list`` still
    returns them with their ``source`` so a client can leave them out.
    """
    from flowly.agent.tools.cron import reaches_workflow_job

    if reaches_workflow_job(svc, jid, by_name=by_name):
        raise FeatureRpcError("FORBIDDEN", _workflow_job_message())


def _refuse_workflow_source(source: Any) -> None:
    """Only the workflow service makes a job a flow's."""
    from flowly.workflows.schedule import SOURCE as WORKFLOW_SOURCE

    if isinstance(source, str) and source.strip() == WORKFLOW_SOURCE:
        raise FeatureRpcError("FORBIDDEN", _workflow_job_message())


def _workflow_job_message() -> str:
    from flowly.agent.tools.cron import WORKFLOW_JOB_SENTENCE

    return WORKFLOW_JOB_SENTENCE[:1].upper() + WORKFLOW_JOB_SENTENCE[1:]


def cron_list(params: dict) -> dict:
    """All scheduled jobs (enabled + disabled) as ``{jobs: [...], running: [...]}``.

    ``running`` lists the runs executing at this instant; the same records are
    mirrored onto each job's ``state`` so a UI can render a per-row badge
    without cross-referencing.
    """
    svc = _cron()
    if svc is None:
        raise FeatureRpcError("UNAVAILABLE", "Scheduler not configured")
    from flowly.cron.service import _OUTPUT_RETENTION_DAYS
    from flowly.cron.timezone import host_timezone_metadata

    include_disabled = bool(params.get("includeDisabled", True))
    include_archived = bool(params.get("includeArchived", False))
    raw_lifecycles = params.get("lifecycles")
    lifecycles = None
    if isinstance(raw_lifecycles, list):
        lifecycles = {
            str(value) for value in raw_lifecycles
            if str(value) in {"scheduled", "paused", "completed", "archived"}
        }
    jobs = svc.list_jobs(
        include_disabled=include_disabled,
        include_archived=include_archived,
        lifecycles=lifecycles,
    )
    running = {r["jobId"]: r for r in svc.running_runs()}
    return {
        "jobs": [_cron_job_to_dict(j, running.get(j.id)) for j in jobs],
        "running": list(running.values()),
        "retentionDays": max(0, _OUTPUT_RETENTION_DAYS),
        "schedulerTimeZone": host_timezone_metadata(),
    }


def cron_add(params: dict) -> dict:
    """Create a scheduled job. ``schedule`` = ``{kind: at|every|cron, atMs?,
    everyMs?, expr?, tz?}``. ``deliver`` true routes the result to the chat
    (origin), false keeps it on the job (view in the cron UI)."""
    svc = _cron()
    if svc is None:
        raise FeatureRpcError("UNAVAILABLE", "Scheduler not configured")
    from flowly.cron.types import CronSchedule, CronOrigin

    name = (params.get("name") or "").strip()
    message = (params.get("message") or "").strip()
    if not name:
        raise FeatureRpcError("INVALID", "name required")
    _refuse_workflow_source(params.get("source"))

    sched = params.get("schedule") or {}
    try:
        schedule = CronSchedule(
            kind=sched.get("kind"),
            at_ms=sched.get("atMs"),
            every_ms=sched.get("everyMs"),
            expr=sched.get("expr"),
            tz=sched.get("tz"),
        )
    except Exception as e:
        raise FeatureRpcError("INVALID", f"bad schedule: {e}")

    origin = None
    o = params.get("origin")
    if isinstance(o, dict):
        origin = CronOrigin(
            platform=o.get("platform"),
            chat_id=o.get("chatId"),
            chat_name=o.get("chatName"),
            thread_id=o.get("threadId"),
        )

    try:
        job = svc.add_job(
            name=name,
            schedule=schedule,
            message=message,
            deliver=bool(params.get("deliver", True)),
            channel=params.get("channel"),
            to=params.get("to"),
            origin=origin,
            delete_after_run=(schedule.kind == "at"),
            model=params.get("model"),
            provider=params.get("provider"),
            repeat_times=params.get("repeatTimes"),
            retry_max_attempts=int(params.get("retryMaxAttempts", 0) or 0),
            retry_backoff_ms=list(params.get("retryBackoffMs") or []),
            failure_alert_after=int(params.get("failureAlertAfter", 3) or 0),
            failure_alert_cooldown_ms=int(
                params.get("failureAlertCooldownMs", 24 * 60 * 60 * 1000) or 0
            ),
            source=params.get("source"),
            source_id=params.get("sourceId"),
        )
    except ValueError as e:
        raise FeatureRpcError("INVALID", str(e))
    return {"job": _cron_job_to_dict(job, svc.current_run(job.id))}


def cron_remove(params: dict) -> dict:
    """Archive by default; ``purge:true`` permanently deletes cron history."""
    svc = _cron()
    if svc is None:
        raise FeatureRpcError("UNAVAILABLE", "Scheduler not configured")
    jid = str(params.get("id") or "")
    if not jid:
        raise FeatureRpcError("INVALID", "id required")
    _refuse_workflow_job(svc, jid)
    purge = bool(params.get("purge", False))
    ok = svc.remove_job(jid, purge=purge)
    return {"ok": ok, "archived": bool(ok and not purge), "purged": bool(ok and purge)}


def cron_update(params: dict) -> dict:
    """Enable/disable (``enabled``) or patch fields (``updates``) of a job."""
    svc = _cron()
    if svc is None:
        raise FeatureRpcError("UNAVAILABLE", "Scheduler not configured")
    jid = str(params.get("id") or "")
    if not jid:
        raise FeatureRpcError("INVALID", "id required")
    if "enabled" in params:
        _refuse_workflow_job(svc, jid, by_name=False)
        try:
            job = svc.enable_job(jid, bool(params.get("enabled")))
        except ValueError as e:
            raise FeatureRpcError("INVALID", str(e)) from e
    elif isinstance(params.get("updates"), dict):
        _refuse_workflow_job(svc, jid)
        updates = dict(params["updates"])
        _refuse_workflow_source(updates.get("source"))
        if "sourceId" in updates and "source_id" not in updates:
            updates["source_id"] = updates.pop("sourceId")
        schedule = updates.get("schedule")
        if isinstance(schedule, dict):
            from flowly.cron.types import CronSchedule

            try:
                updates["schedule"] = CronSchedule(
                    kind=schedule.get("kind"),
                    at_ms=schedule.get("atMs"),
                    every_ms=schedule.get("everyMs"),
                    expr=schedule.get("expr"),
                    tz=schedule.get("tz"),
                )
            except Exception as e:
                raise FeatureRpcError("INVALID", f"bad schedule: {e}") from e
        try:
            job = svc.update_job(jid, updates)
        except ValueError as e:
            raise FeatureRpcError("INVALID", str(e)) from e
    else:
        raise FeatureRpcError("INVALID", "provide enabled or updates")
    if job is None:
        raise FeatureRpcError("NOT_FOUND", "job not found")
    return {"job": _cron_job_to_dict(job, svc.current_run(job.id))}


#: Strong references to detached ``cron.run`` tasks. Without this the event
#: loop only holds a weak reference and a fire-and-forget run can be garbage
#: collected mid-flight. Entries remove themselves when the run settles.
_cron_run_tasks: set = set()


async def cron_run(params: dict) -> dict:
    """Run a job now (``force`` defaults true so disabled jobs still run).

    ``wait`` (default true) blocks until the run finishes, preserving the
    original contract. Pass false to start the run and return immediately —
    what a UI wants when it intends to watch the output live rather than sit
    on an open request for the length of an agent turn.
    """
    svc = _cron()
    if svc is None:
        raise FeatureRpcError("UNAVAILABLE", "Scheduler not configured")
    jid = str(params.get("id") or "")
    if not jid:
        raise FeatureRpcError("INVALID", "id required")
    force = bool(params.get("force", True))
    _refuse_workflow_job(svc, jid)

    job = next(
        (
            j for j in svc.list_jobs(include_disabled=True, include_archived=True)
            if j.id == jid or j.name == jid
        ),
        None,
    )
    if job is None:
        raise FeatureRpcError("NOT_FOUND", "job not found")
    if job.lifecycle == "archived":
        raise FeatureRpcError("INVALID", "archived jobs cannot be run; reschedule first")
    if not force and not job.enabled:
        return {"ok": False}

    run = svc.reserve_run(job, manual=True)
    if run is None:
        raise FeatureRpcError("BUSY", "job is already running")

    if bool(params.get("wait", True)):
        ok = await svc.run_job(jid, force=force, reserved_run=run)
        return {"ok": ok}

    task = asyncio.create_task(svc.run_job(jid, force=force, reserved_run=run))
    _cron_run_tasks.add(task)
    task.add_done_callback(_cron_run_tasks.discard)
    return {
        "ok": True,
        "started": True,
        "runId": run["runId"],
        "sessionKey": f"cron:{job.id}",
    }


def cron_output(params: dict) -> dict:
    """Run outputs for a job, newest-first, plus the run in progress.

    A settled run is an archived ``.md`` transcript. A run still executing has
    no transcript yet — its partial reply and tool turns live in the in-flight
    registry under the job's session key, and come back as ``live``. Answering
    both from one call keeps a live output view to a single poll, and keeps it
    identical over relay and direct gateway.
    """
    svc = _cron()
    if svc is None:
        raise FeatureRpcError("UNAVAILABLE", "Scheduler not configured")
    jid = str(params.get("id") or "")
    if not jid:
        raise FeatureRpcError("INVALID", "id required")
    try:
        limit = max(1, min(int(params.get("limit", 10) or 10), 50))
    except (TypeError, ValueError):
        limit = 10

    # Accept a name as well as an id, like cron.remove / cron.update do. The
    # archive is keyed by id, so resolve first and fall back to the raw value
    # for a job that no longer exists.
    job = next(
        (
            j for j in svc.list_jobs(include_disabled=True, include_archived=True)
            if j.id == jid or j.name == jid
        ),
        None,
    )
    job_id = job.id if job else jid
    requested_run_id = str(params.get("runId") or "") or None
    try:
        records = svc._read_run_records(job_id, include_content=True)
    except OSError as exc:
        raise FeatureRpcError("IO_ERROR", str(exc)) from exc
    if requested_run_id:
        records = [record for record in records if record.get("runId") == requested_run_id]
    records = records[:limit]

    outputs = [
        {
            "name": Path(str(record.get("outputFile") or record.get("runId"))).stem,
            "runId": record.get("runId"),
            "status": record.get("status"),
            "startedAtMs": record.get("startedAtMs"),
            "completedAtMs": record.get("completedAtMs"),
            "error": record.get("error"),
            "deliveryError": record.get("deliveryError"),
            "expired": bool(record.get("expired")),
            "content": record.get("content"),
        }
        for record in records
    ]
    live = _cron_live_run(svc, job_id)
    if requested_run_id and live and live.get("runId") != requested_run_id:
        live = None

    latest_output_failed = bool(
        job
        and job.state.last_output_error
        and (
            requested_run_id is None
            or requested_run_id == job.state.last_run_id
        )
    )
    if live is not None:
        status = "running"
    elif latest_output_failed:
        status = "error"
    elif outputs and any(not output["expired"] for output in outputs):
        status = "available"
    elif outputs:
        status = "expired"
    elif requested_run_id:
        status = "not_found"
    elif job and job.state.last_run_at_ms is not None:
        status = "expired"
    elif job:
        status = "never_run"
    else:
        status = "not_found"

    identity = None
    if job:
        identity = {
            "id": job.id,
            "name": job.name,
            "lifecycle": job.lifecycle,
            "lastRunId": job.state.last_run_id,
        }
    elif records:
        identity = {
            "id": job_id,
            "name": str(records[0].get("jobName") or job_id),
            "lifecycle": "archived",
            "lastRunId": records[0].get("runId"),
        }

    from flowly.cron.service import _OUTPUT_RETENTION_DAYS

    return {
        "status": status,
        "job": identity,
        "retentionDays": max(0, _OUTPUT_RETENTION_DAYS),
        "error": job.state.last_output_error if status == "error" and job else None,
        "outputs": outputs,
        "live": live,
        "artifacts": _cron_artifacts(job_id),
    }


def _cron_artifacts(job_id: str, limit: int = 20) -> list[dict]:
    """Artifacts this job's runs produced, newest first.

    A scheduled run's real deliverable is often a file rather than a reply —
    a written report, a generated chart. Those are already tagged with the
    run's session key, so the job's whole output history is one query away
    and needs no cron-specific bookkeeping.

    Never fatal: a bot with no artifact store still answers cron.output.
    """
    try:
        from flowly.artifacts.context import is_internal_context_artifact
        from flowly.artifacts.summary import artifact_summary

        rows = _artifact_store().list(
            session_key=f"cron:{job_id}", limit=max(limit * 5, 50)
        )
        visible = [a for a in rows if not is_internal_context_artifact(a)]
        return [artifact_summary(a) for a in visible[:limit]]
    except Exception as e:
        from loguru import logger

        logger.debug(f"cron.output: artifact lookup skipped: {e}")
        return []


def _cron_live_run(svc, job_id: str) -> dict | None:
    """The executing run's partial output, or None when the job is idle.

    The stream is only reported when the registry entry belongs to the run
    that is actually in flight: a leftover entry from a previous run would
    otherwise be replayed as if it were the current one.
    """
    run = svc.current_run(job_id)
    if run is None:
        return None

    from flowly.agent.inflight import get as _inflight_get

    partial = _inflight_get(run["sessionKey"]) or {}
    matched = partial.get("runId") == run["runId"]
    return {
        "runId": run["runId"],
        "sessionKey": run["sessionKey"],
        "startedAtMs": run["startedAtMs"],
        "text": partial.get("text", "") if matched else "",
        "iterations": list(partial.get("iterations", [])) if matched else [],
        # Files already written by this run — visible before it finishes, so a
        # long job that produces its output early doesn't look empty.
        "files": list(run.get("files") or []),
    }


# ── Push notifications (anonymous push-relay) ──────────────────────────────
# A device registers its opaque (pushId, pushSecret) with us so we can forward
# APNs/FCM through the relay for out-of-band deliveries (cron results while the
# app is closed). No Flowly account needed.


def push_register(params: dict) -> dict:
    """Register a device's relay push credentials (from /api/push/register)."""
    from flowly.push.relay_push import get_push_registry

    push_id = (params.get("pushId") or "").strip()
    push_secret = (params.get("pushSecret") or "").strip()
    if not push_id or not push_secret:
        raise FeatureRpcError("INVALID", "pushId and pushSecret required")
    registry = get_push_registry()
    registry.register(
        push_id=push_id,
        push_secret=push_secret,
        gateway_id=(params.get("gatewayId") or "").strip(),
        platform=(params.get("platform") or "ios").strip(),
        kind=(params.get("kind") or "gateway").strip(),
    )
    # The phone's chat island (iOS Live Activities): its update token and its
    # push-to-start token, each registered with the relay on its own. A key
    # sent empty drops that registration; a key not sent leaves it as it is.
    for kind, prefix in (("activity", "activity"), ("activityStart", "activityStart")):
        if f"{prefix}PushId" not in params:
            continue
        registry.set_activity(
            push_id,
            kind,
            str(params.get(f"{prefix}PushId") or "").strip(),
            str(params.get(f"{prefix}PushSecret") or "").strip(),
        )
    return {"ok": True}


def push_unregister(params: dict) -> dict:
    """Drop a device's push registration (logout / disable notifications)."""
    from flowly.push.relay_push import get_push_registry

    pid = (params.get("pushId") or "").strip()
    if pid:
        get_push_registry().unregister(pid)
    return {"ok": True}


def pairing_approve(params: dict) -> dict:
    """Approve a pairing code — same effect as
    ``flowly pairing approve <channel> <code>``."""
    channel = params.get("channel", "telegram")
    code = (params.get("code") or "").strip()
    if channel not in _PAIRING_CHANNELS:
        raise FeatureRpcError("INVALID", f"unknown pairing channel: {channel}")
    if not code:
        raise FeatureRpcError("INVALID", "missing pairing code")
    from flowly.pairing.store import approve_pairing_code

    approved = approve_pairing_code(channel, code)
    return {
        "ok": approved is not None,
        "approved": None
        if approved is None
        else {
            "id": approved.id,
            "code": approved.code,
            "meta": getattr(approved, "meta", {}) or {},
        },
    }


# ── Dispatch table (shared by every transport: relay + direct gateway) ──────
#
# A single source of truth for the feature-RPC surface. Each transport just
# wraps :func:`dispatch` in its own reply envelope + restart scheduling, so
# adding an RPC here lights it up over both relay and gateway at once.

from functools import partial as _partial


def _agenda_handler(name: str):
    """Tracked goals and the agent's agenda (flowly/agenda/rpc.py)."""
    def handle(params: dict) -> dict:
        from flowly.agenda import rpc as agenda_rpc
        from flowly.objectives.store import ObjectiveError

        try:
            return getattr(agenda_rpc, name)(params or {})
        except ObjectiveError as exc:
            raise FeatureRpcError(exc.code, str(exc)) from None
    return handle
import inspect as _inspect


async def gateway_restart() -> dict:
    """Restart the main agent from wherever its owner is (a phone, say).

    The reply is sent before the restart, which the transport schedules once
    ``willRestart`` is acked, so the app hears "restarting" rather than a cut
    connection. A running gateway restarts itself in place, whoever started
    it; only one that cannot (Windows, not the installed service) says so.
    """
    from flowly import self_restart
    from flowly.integrations.service_control import service_runs_this_process

    if not self_restart.available() and not await service_runs_this_process():
        raise FeatureRpcError(
            "RESTART_UNAVAILABLE",
            "This Flowly was started by hand, so it can only be restarted where it runs.",
        )
    return {"ok": True, "willRestart": True}


def _screen_installable() -> bool:
    try:
        from flowly.desktop_runtime.install_plan import host_screen_installable

        return host_screen_installable()
    except Exception as exc:
        # Capability discovery must answer; an unreadable host has no screen to offer.
        from loguru import logger

        logger.debug(f"[screen] capability probe failed: {exc}")
        return False


def system_capabilities() -> dict:
    """Advertise this bot's version + its full feature-method surface.

    A client calls this ONCE on connect and gates its UI on what's actually
    available, prompting the user to update an older bot/desktop instead of
    firing calls that 404 on the gateway or hang until timeout on the relay's
    silent unknown-method path. Served over BOTH transports via the shared
    dispatch. An OLD bot that predates this method simply returns no result
    (UNKNOWN_METHOD on gateway, silence on relay), which the client reads as
    "legacy bot — hide the newer features." ``featureMethods`` includes this
    method itself, so its mere presence already signals a capable bot.
    """
    from flowly import __version__
    from flowly.agent.turn_notes import CHAT_NOTES_VERSION
    from flowly.objectives import events as objective_events
    from flowly.runtime_capabilities import resolve_runtime_capabilities

    runtime = resolve_runtime_capabilities()
    methods = [
        method
        for method in _DISPATCH
        if not (
            method.startswith("board.") and not runtime.owns_shared_board
        )
        and not (
            method.startswith("flowlets.") and not runtime.owns_flowlets
        )
        and not (method.startswith("voice.") and method not in _PER_RUNTIME_VOICE_METHODS and not runtime.owns_shared_board)
        and not (method.startswith("gateway.") and not runtime.owns_shared_board)
    ]

    return {
        "version": __version__,
        "featureMethods": sorted(methods),
        "chatSteeringVersion": 2 if _chat_steering_callback is not None else 0,
        # 1: ``chat.send`` takes ``notes``, what the app adds for the agent
        # apart from the person's words (flowly/agent/turn_notes.py). The
        # Flowly server folds them into the message for a Core without it.
        "chatNotesVersion": CHAT_NOTES_VERSION,
        # 2: ``sessions.list`` pages by cursor (``limit``/``before`` → ``next``).
        # Clients send ``limit`` only to a bot that says so: an old gateway
        # cut its list at ``limit`` and returned no way to the rest.
        "sessionsListVersion": 2,
        # 1: a subagent's running turn streams to whoever ``subagents.watch``es
        # it.
        "subagentStreamVersion": 1,
        # 1: ``objectives.changed`` is raised when the goals change
        # (``flowly/objectives/events.py``); a goals screen then reads again
        # on it and polls only as a fallback.
        "objectivesEventsVersion": 1 if objective_events.announcing() else 0,
        "runtime": {
            "role": runtime.role.value,
            "profile": runtime.profile_name,
        },
        # Whether a profile screen runs or can be installed here. Read over any
        # connection, including one too insecure to carry the screen itself.
        "screen": {"installable": _screen_installable()},
        **({
            "board": {
                "protocolVersion": 2,
                "shared": True,
                "assignment": True,
                "durableRuns": True,
            },
            "voice": {
                "protocolVersion": 1,
                "transcriptVersion": 1,
                "commandVersion": 1,
                "eventCursorVersion": 1,
                "accountAccessVersion": 1,
                "eventLeaseVersion": 1,
                "steerMode": "next_turn",
                # A call can belong to a chat (chat-wire-protocol §7).
                **({"chatBindingVersion": _chat_binding_version()} if _chat_binding_version() else {}),
            },
        } if runtime.owns_shared_board else {}),
    }


# ── media generation models ─────────────────────────────────────────────────
#
# The catalog is read server-side and only the resulting list crosses the wire.
# The provider API key stays here: a picker on Desktop or iOS needs model names,
# not a credential, and shipping one to a client turns every device into a place
# the key can leak from.


def _media_catalog():
    from flowly.config.loader import load_config
    from flowly.media.catalog import ModelCatalog
    from flowly.media.settings import resolve_media_settings

    settings = resolve_media_settings(load_config().tools)
    return ModelCatalog(api_key=settings.api_key), settings


async def media_models_list(params: dict) -> dict:
    """Models for a category (or all), for a picker.

    Never raises on a catalog failure — the underlying loader falls back to a
    stale cache and then to a built-in shortlist, so a picker always opens.
    """
    catalog, settings = _media_catalog()
    category = str(params.get("category") or "").strip() or None
    models = await catalog.list_models(category=category, force=bool(params.get("refresh")))
    return {
        "provider": settings.provider,
        "category": category,
        "models": [m.to_dict() for m in models],
        "defaults": {
            "textToImage": settings.text_to_image,
            "imageToImage": settings.image_to_image,
            "textToVideo": settings.text_to_video,
            "imageToVideo": settings.image_to_video,
        },
    }


async def media_models_search(params: dict) -> dict:
    catalog, settings = _media_catalog()
    category = str(params.get("category") or "").strip() or None
    limit = params.get("limit")
    limit = int(limit) if isinstance(limit, (int, float)) and limit else 50
    models = await catalog.search(
        str(params.get("query") or ""), category=category, limit=max(1, min(limit, 200))
    )
    return {"provider": settings.provider, "models": [m.to_dict() for m in models]}


async def picker_options(params: dict) -> dict:
    """Fill an ``options:<source>`` picker.

    One RPC for every provider-owned list, because the alternative is one RPC
    per provider and a client release each time somebody adds a voice service.
    The client treats ``source`` as opaque and hands it back untouched, so a
    provider added on the bot lights up on Desktop and iOS with no change at
    either end.

    Never raises for an ordinary failure — a bad key, an unreachable service, a
    source this build doesn't know. Those come back as ``{options: [], error}``,
    because a picker that cannot open is worse than one that opens and explains
    why it is empty; the field underneath is a plain text input either way.
    """
    source = str(params.get("source") or "").strip()
    query = str(params.get("query") or "")

    try:
        options = await _resolve_picker_options(source, query)
    except Exception as exc:  # noqa: BLE001 - a picker must still open
        return {"source": source, "options": [], "error": str(exc)}
    return {"source": source, "options": [o.to_dict() for o in options]}


async def _resolve_picker_options(source: str, query: str) -> list:
    """Route one picker source to whoever owns that list."""
    from flowly.config.loader import load_config
    from flowly.voice.providers import elevenlabs
    from flowly.voice.settings import resolve_elevenlabs

    if source.startswith("elevenlabs."):
        key = resolve_elevenlabs(load_config().integrations).api_key
        which = source.split(".", 1)[1]
        if which == "voices":
            return await elevenlabs.list_voices(key, query)
        if which == "speech-models":
            return await elevenlabs.list_speech_models(key, query)
        if which == "music-models":
            return await elevenlabs.list_music_models(key, query)

    raise ValueError("unknown picker source: " + (source or "(none)"))


async def media_models_get(params: dict) -> dict:
    """One model, with the compatibility verdict its schema actually supports.

    ``withSchema`` costs a round-trip to the provider, so it is opt-in — but it
    is the only way to know whether a model can be driven, which is what a
    picker needs before letting someone select it.
    """
    endpoint_id = str(params.get("endpointId") or params.get("id") or "").strip()
    if not endpoint_id:
        raise FeatureRpcError("INVALID_PARAMS", "endpointId is required")
    catalog, _settings = _media_catalog()
    model = await catalog.get(endpoint_id, with_schema=bool(params.get("withSchema")))
    if model is None:
        raise FeatureRpcError("NOT_FOUND", f"unknown model: {endpoint_id}")
    # ``runnable`` is the question a picker is actually asking before it lets
    # someone select something; ``reason`` is what makes a refusal actionable.
    return {
        "model": model.to_dict(),
        "runnable": model.is_runnable,
        "reason": model.incompatibility_reason,
    }


async def media_models_refresh(_params: dict) -> dict:
    """Force a catalog sync — the picker's "check for new models"."""
    catalog, _settings = _media_catalog()
    models = await catalog.list_models(force=True)
    return {"count": len(models)}


# method → (handler, wants_params, restart_aware)
#   wants_params  — call ``handler(params)`` vs ``handler()``
#   restart_aware — a ``willRestart`` in the result means the transport should
#                   ACK then bounce the gateway
_DISPATCH: dict[str, tuple] = {
    "voice.context": (voice_context, True, False),
    "voice.memory.append": (voice_memory_append, True, False),
    "voice.memory.snapshot": (voice_memory_snapshot, True, False),
    "system.capabilities": (system_capabilities, False, False),
    # Only the main agent's gateway restarts itself; a named agent's runtime
    # never exposes it.
    "gateway.restart": (gateway_restart, False, True),
    "connections.list": (connections_list, False, False),
    "presence.report": (presence_report, True, False),
    "connections.secret.get": (connections_secret_get, True, False),
    "connections.set": (connections_set, True, True),
    "gmail.set_credentials": (gmail_set_credentials, True, True),
    "board.snapshot": (board_snapshot, False, False),
    "board.action": (board_action, True, False),
    "subagents.list": (subagents_list, True, False),
    "subagents.get": (subagents_get, True, False),
    "subagents.result": (subagents_result, True, False),
    "subagents.transcript": (subagents_transcript, True, False),
    "subagents.history": (subagents_history, True, False),
    "subagents.watch": (subagents_watch, True, False),
    "subagents.unwatch": (subagents_unwatch, True, False),
    "subagents.cancel": (subagents_cancel, True, False),
    "subagents.stats": (subagents_stats, True, False),
    "subagents.assistants": (subagents_assistants_retired, True, False),
    "subagents.set_model": (agents_feature_retired, True, False),
    "subagents.spawn": (subagents_spawn, True, False),
    "code.sessions.engines": (code_sessions_engines, True, False),
    "code.sessions.start": (code_sessions_start, True, False),
    "code.sessions.send": (code_sessions_send, True, False),
    "code.sessions.list": (code_sessions_list, True, False),
    "code.sessions.update": (code_sessions_update, True, False),
    "code.sessions.history": (code_sessions_history, True, False),
    "code.sessions.context": (code_sessions_context, True, False),
    "code.sessions.models": (code_sessions_models, True, False),
    "code.sessions.settings.get": (code_sessions_settings_get, True, False),
    "code.sessions.settings.set": (code_sessions_settings_set, True, False),
    "board.card": (board_card, True, False),
    "cron.list": (cron_list, True, False),
    "cron.add": (cron_add, True, False),
    "cron.update": (cron_update, True, False),
    "cron.remove": (cron_remove, True, False),
    "cron.run": (cron_run, True, False),
    "cron.output": (cron_output, True, False),
    "push.register": (push_register, True, False),
    "push.unregister": (push_unregister, True, False),
    "chat.inflight": (chat_inflight, True, False),
    "chat.steer": (chat_steer, True, False),
    "goal.get": (goal_get, True, False),
    "goal.pause": (goal_pause, True, False),
    "goal.resume": (goal_resume, True, False),
    "goal.stop": (goal_stop, True, False),
    "chat.compact": (chat_compact, True, False),
    "agent.home.get": (agent_home_get, True, False),
    "agent.template.contents": (agent_template_contents, False, False),
    "agent.template.export": (agent_template_export, True, False),
    "agent.home.setup": (agent_home_setup, True, False),
    "agent.home.introduce": (agent_home_introduce, True, False),
    "plan.get": (plan_get, True, False),
    "plan.list": (plan_list, True, False),
    "plan.resolve": (plan_resolve, True, False),
    "plan.resume": (plan_resume, True, False),
    "plan.cancel": (plan_cancel, True, False),
    "plan.mode.get": (plan_mode_get, True, False),
    "plan.mode.set": (plan_mode_set, True, False),
    "config.get": (config_get, False, False),
    "config.set": (config_set, True, True),
    "tools.access.get": (tools_access_get, False, False),
    "tools.access.set": (tools_access_set, True, True),
    "tools.semantic.status": (semantic_tool_routing_status, False, False),
    "tools.semantic.enable": (semantic_tool_routing_enable, True, True),
    "tools.semantic.dismiss": (semantic_tool_routing_dismiss, True, False),
    "tools.semantic.disable": (semantic_tool_routing_disable, True, True),
    "exec.policy.get": (exec_policy_get, False, False),
    "exec.policy.set": (exec_policy_set, True, False),
    "exec.policy.allowlist.remove": (exec_policy_allowlist_remove, True, False),
    "codex.policy.get": (codex_policy_get, False, False),
    "codex.policy.set": (codex_policy_set, True, True),
    "pet.info": (pet_info, True, False),
    "pet.gallery": (pet_gallery, True, False),
    "pet.select": (pet_select, True, False),
    "pet.disable": (pet_disable, True, False),
    "pet.scale": (pet_scale, True, False),
    "pet.thumb": (pet_thumb, True, False),
    "mcp.capabilities": (mcp_capabilities, False, False),
    "mcp.connections.list": (_mcp_connection_handler("list"), True, False),
    "mcp.connections.action": (_mcp_connection_handler("action"), True, False),
    "mcp.setup.begin": (_mcp_connection_handler("begin"), True, False),
    "mcp.setup.status": (_mcp_connection_handler("status"), True, False),
    "mcp.setup.pending": (_mcp_connection_handler("pending"), True, False),
    "mcp.setup.confirm": (_mcp_connection_handler("confirm"), True, False),
    "mcp.setup.callback": (_mcp_connection_handler("callback"), True, False),
    "mcp.setup.cancel": (_mcp_connection_handler("cancel"), True, False),
    "mcp.setup.cancel_request": (_mcp_connection_handler("cancel_request"), True, False),
    "mcp.access.catalog": (_mcp_connection_handler("access.catalog"), True, False),
    "mcp.access.list": (_mcp_connection_handler("access.list"), True, False),
    "mcp.access.create": (_mcp_connection_handler("access.create"), True, False),
    "mcp.access.revoke": (_mcp_connection_handler("access.revoke"), True, False),
    "mcp.chat.pending": (_mcp_connection_handler("chat.pending"), True, False),
    "mcp.chat.cancel": (_mcp_connection_handler("chat.cancel"), True, False),
    "mcp.list": (mcp_list, False, False),
    "mcp.upsert": (mcp_upsert, True, True),
    "mcp.set_enabled": (mcp_set_enabled, True, True),
    "mcp.remove": (mcp_remove, True, True),
    "mcp.install": (mcp_install, True, True),
    "mcp.test": (mcp_test, True, False),
    "mcp.oauth_start": (mcp_oauth_start, True, True),
    "memory.editor.list": (_partial(memory_editor, "list"), True, False),
    "memory.editor.document": (_partial(memory_editor, "document"), True, False),
    "memory.editor.save": (_partial(memory_editor, "save"), True, False),
    "memory.entries": (memory_entries, False, False),
    "memory.update_user": (memory_update_user, True, False),
    "memory.gov_list": (_partial(memory_gov, "list"), True, False),
    "memory.review": (_partial(memory_gov, "review"), True, False),
    "memory.stats": (_partial(memory_gov, "stats"), True, False),
    "memory.accept": (_partial(memory_gov, "accept"), True, False),
    "memory.reject": (_partial(memory_gov, "reject"), True, False),
    "memory.cleanupClear": (_partial(memory_gov, "cleanupClear"), True, False),
    "memory.correct": (_partial(memory_gov, "correct"), True, False),
    "memory.feedback": (_partial(memory_gov, "feedback"), True, False),
    "memory.recent": (_partial(memory_gov, "recent"), True, False),
    "memory.keptOut": (_partial(memory_gov, "kept_out"), True, False),
    "memory.undo": (_partial(memory_gov, "undo"), True, False),
    "memory.consolidate": (memory_consolidate, True, False),
    "memory.dream": (memory_dream, True, False),
    "memory.import_prompt": (memory_import_prompt, True, False),
    "memory.import": (memory_import, True, False),
    "obsidian.status": (_partial(obsidian_rpc_async, "status"), True, False),
    "obsidian.search": (_partial(obsidian_rpc_async, "search"), True, False),
    "persona.list": (persona_list, False, False),
    "provider.active": (provider_active, False, False),
    "provider.list": (provider_list_rpc, False, False),
    "provider.set": (provider_set, True, True),
    "provider.set_key": (provider_set_key, True, True),
    "provider.login.start": (provider_login_start, True, False),
    "provider.login.status": (provider_login_status, True, False),
    "provider.login.cancel": (provider_login_cancel, True, False),
    "provider.set_base": (provider_set_base, True, True),
    "provider.local": (provider_local, True, False),
    "provider.use_local": (provider_use_local, True, True),
    "provider.set_flowly_account": (provider_set_flowly_account, True, True),
    "provider.bind_flowly_account": (provider_bind_flowly_account, True, True),
    "logs.tail": (logs_tail, True, False),
    "logs.events": (logs_events, True, False),
    "media.library.list": (media_library_list, True, False),
    "media.library.get": (media_library_get, True, False),
    "media.library.star": (media_library_star, True, False),
    "media.library.delete": (media_library_delete, True, False),
    "media.library.stats": (media_library_stats, True, False),
    "artifacts.list": (artifacts_list, True, False),
    "artifacts.get": (artifacts_get, True, False),
    "artifacts.update": (artifacts_update, True, False),
    "artifacts.delete": (artifacts_delete, True, False),
    "artifacts.pin": (artifacts_pin, True, False),
    "artifacts.versions": (artifacts_versions, True, False),
    "flowlets.list": (flowlets_list, True, False),
    "flowlets.get": (flowlets_get, True, False),
    "flowlets.state": (flowlets_state, True, False),
    "flowlets.action": (flowlets_action, True, False),
    "flowlets.refresh": (flowlets_refresh, True, False),
    "flowlets.capture": (flowlets_capture, True, False),
    "flowlets.attachment": (flowlets_attachment, True, False),
    "flowlets.itemRemove": (flowlets_item_remove, True, False),
    "flowlets.pin": (flowlets_pin, True, False),
    "flowlets.delete": (flowlets_delete, True, False),
    "flowlets.templates": (flowlets_templates, True, False),
    "flowlets.createFromTemplate": (flowlets_create_from_template, True, False),
    "model.list": (model_list, True, False),
    "model.set": (model_set, True, True),
    "model.favorites": (model_favorites, False, False),
    "model.favorite": (model_favorite, True, False),
    "assistants.list": (assistants_list_retired, False, False),
    "assistants.reload": (subagents_assistants_retired, True, False),
    "assistants.write": (agents_feature_retired, True, False),
    "assistants.delete": (agents_feature_retired, True, False),
    "skills.list": (skills_list, False, False),
    "skills.install": (skills_install, True, False),
    "skills.remove": (skills_remove, True, False),
    "skills.toggle": (skills_toggle, True, False),
    "skills.restore": (skills_restore, True, False),
    "skills.preview": (skills_preview, True, False),
    "kg.graph": (kg_graph, False, False),
    "kg.delete_entity": (kg_delete_entity, True, False),
    "sessions.list": (sessions_list, True, False),
    "sessions.attention": (sessions_attention, False, False),
    "activity.list": (activity_list, True, False),
    "activity.get": (activity_get, True, False),
    "activity.step": (activity_step, True, False),
    "activity.seen": (activity_seen, True, False),
    "sessions.read": (sessions_read, True, False),
    "objectives.list": (_agenda_handler("objectives_list"), True, False),
    "objectives.update": (_agenda_handler("objectives_update"), True, False),
    "agenda.list": (_agenda_handler("agenda_list"), True, False),
    "agenda.settings.get": (_agenda_handler("agenda_settings_get"), True, False),
    "agenda.settings.set": (_agenda_handler("agenda_settings_set"), True, False),
    "audit.list": (audit_list, True, False),
    "audit.stats": (audit_stats, False, False),
    "audit.clear": (audit_clear, False, False),
    "media.models.list": (media_models_list, True, False),
    "media.models.search": (media_models_search, True, False),
    "media.models.get": (media_models_get, True, False),
    "media.models.refresh": (media_models_refresh, True, False),
    "picker.options": (picker_options, True, False),
    "pairing.list": (pairing_list, True, False),
    "pairing.approve": (pairing_approve, True, False),
}

_DISPATCH.update({method: (_partial(voice_call, method), True, False) for method in _VOICE_METHODS})
_DISPATCH.update({method: (_partial(secrets_call, method), True, False) for method in SECRETS_METHODS})
_DISPATCH.update({method: (_partial(task_request_call, method), True, False)
                  for method in ('chat.requests', 'chat.respond')})
_DISPATCH.update({method: (_partial(work_output_call, method), True, False)
                  for method in ('chat.outputs.list', 'chat.outputs.read')})

#: Every method this module serves. Transports gate on membership.
def _gmail_handler(method: str):
    async def handle(params: dict) -> dict:
        from flowly.integrations.gmail_rpc import gmail_rpc
        # dispatch already verified the transport's identity pin. It is not
        # part of the closed Gmail feature schema or an account permission.
        return await gmail_rpc(method, {key: value for key, value in params.items() if key != "expectedBotId"})
    return handle


from flowly.integrations.gmail_rpc import METHODS as _GMAIL_METHODS

for _gmail_method in _GMAIL_METHODS:
    _DISPATCH[_gmail_method] = (_gmail_handler(_gmail_method), True, False)

FEATURE_METHODS = frozenset(_DISPATCH)

# These surfaces are installation-wide and are owned exclusively by the
# primary/default runtime. Named profile processes consume scoped task work
# through the profile broker; they never expose a second Board or Flowlet API.
_PRIMARY_RUNTIME_METHOD_PREFIXES = ("board.", "flowlets.", "voice.", "gateway.")

# These methods may legitimately wait for a human/browser or a slow server.
# WebSocket transports dispatch them in tracked background tasks so their
# receive loops keep processing control frames, pings, and unrelated RPCs.
LONG_RUNNING_METHODS = frozenset({
    # Status checks call Google; all service reads must overlap on one socket.
    "gmail.status",
    "memory.editor.list",
    "memory.editor.document",
    "memory.editor.save",

    'voice.tasks.requests',
    'voice.tasks.respond',
    # Waits for a possible approval card and then the command itself.
    'voice.exec',
    # Stores up to 25 MB of inline files on this agent.
    'voice.attachments',
    "mcp.test",
    "mcp.oauth_start",
    "mcp.setup.cancel",
    "mcp.setup.cancel_request",
    "mcp.chat.cancel",
    # Explicit opt-in may download and verify ~245 MiB of pinned local assets.
    "tools.semantic.enable",
    # A cold catalog sync walks every category over the network.
    "media.models.refresh",
    # Asks the Claude Code and Codex command lines whether they are signed in.
    "code.sessions.engines",
    "code.sessions.start",
    # Starts a short-lived Codex app-server to read its list.
    "code.sessions.list",
    # Starts Claude Code or a Codex app-server to read its models.
    "code.sessions.models",
    # The same, when a session goes back to the engine's default model.
    "code.sessions.update",
    # Starts a short-lived Codex app-server to read a thread's past turns.
    "code.sessions.history",
    "code.sessions.context",
    # Asks both command lines whether they are signed in, as engines does.
    "code.sessions.settings.get",
    "code.sessions.settings.set",
    # A marketplace download, scanned before anything is written.
    "skills.install",
    "skills.preview",
    # A blocking (``wait``) manual run lasts a whole agent turn. Without this
    # the relay transport's receive loop is stalled for its duration — no
    # pings, no Stop, no other RPC. Detached runs return at once and don't
    # depend on this, but the legacy blocking form does.
    "cron.run",
})


async def dispatch(method: str, params: dict) -> tuple[dict, bool]:
    """Run a feature RPC by name.

    Returns ``(result, needs_restart)``. Raises :class:`FeatureRpcError` for an
    unknown method or a structured handler error; any other exception
    propagates so the transport can map it to an INTERNAL error.
    """
    if isinstance(params, dict) and 'voiceAccess' in params:
        from flowly.live_voice.authority import request_owner_scope

        owner, clean = await resolve_voice_owner(params)
        with request_owner_scope(owner):
            return await dispatch(method, clean)
    entry = _DISPATCH.get(method)
    if entry is None:
        raise FeatureRpcError("UNKNOWN_METHOD", f"unknown feature method: {method}")
    if 'expectedBotId' in params:
        from flowly.session.commands import validate_chat_target

        try:
            validate_chat_target(params)
        except ValueError as exc:
            raise FeatureRpcError('PROFILE_IDENTITY_CHANGED', str(exc)) from exc
        if method in _PER_RUNTIME_VOICE_METHODS:
            # The pin is checked; the strict voice validators accept only
            # their own fields (profiles.rpc adds the pin for a phone).
            params = {key: value for key, value in params.items() if key != 'expectedBotId'}
    if method.startswith(_PRIMARY_RUNTIME_METHOD_PREFIXES) and method not in _PER_RUNTIME_VOICE_METHODS:
        from flowly.runtime_capabilities import resolve_runtime_capabilities

        capabilities = resolve_runtime_capabilities()
        owns_surface = (
            capabilities.owns_shared_board
            if method.startswith(("board.", "voice.", "gateway."))
            else capabilities.owns_flowlets
        )
        if not owns_surface:
            raise FeatureRpcError(
                "UNAVAILABLE",
                "This feature is owned by the primary Flowly runtime.",
            )
    fn, wants_params, restart = entry
    from flowly.session.keys import SubagentThreadReadOnlyError, require_rpc_subagent_access
    from flowly.session.ownership import SessionAccessError, require_rpc_session

    try:
        # A subagent's conversation is written only by the agent that
        # started it: any call but a read naming one is refused here, the
        # one door every transport's feature RPCs pass.
        require_rpc_subagent_access(method, params)
    except SubagentThreadReadOnlyError as error:
        raise FeatureRpcError(error.code, error.message) from None
    try:
        require_rpc_session(method, params)
        result = fn(params) if wants_params else fn()
        if _inspect.isawaitable(result):
            result = await result
    except SessionAccessError as error:
        raise FeatureRpcError(error.code, error.message) from None
    needs_restart = bool(restart and isinstance(result, dict) and result.get("willRestart"))
    return result, needs_restart
