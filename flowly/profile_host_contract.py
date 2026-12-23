"""Wire contract and validation for remote isolated-profile control."""

from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import re
from collections.abc import Callable
from typing import Any
from urllib.parse import urlsplit


class ProfileHostError(RuntimeError):
    """Stable error returned by the profile-host RPC boundary."""

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 terminal_state: str | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.terminal_state = terminal_state


MAX_REQUEST_BYTES = 40 * 1024 * 1024
MAX_PROFILE_MESSAGE_CHARS = 32_000
MAX_PROFILE_HOPS = 3
MAX_ATTACHMENT_B64_CHARS = 34 * 1024 * 1024
MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024

_NON_PUBLIC_ATTACHMENT_HOST_SUFFIXES = (
    ".internal",
    ".invalid",
    ".local",
    ".localhost",
    ".test",
    ".home.arpa",
)

# Deliberately excludes raw global config/secrets, arbitrary CLI execution, and
# legacy MCP installation. Modern MCP setup stays in the selected runtime's
# staged owner-confirmation service; it never falls back to direct config writes.
# Skills install into the named agent's own home from the marketplace registry
# only (a slug, never a GitHub path, URL or folder), through the safety scan.
# The small access-policy projection below is safe to
# expose because it accepts only closed enums and a deny-only toolset list.
PROFILE_RPC_TIMEOUTS: dict[str, int] = {
    "agent.home.get": 30_000,
    "agent.home.setup": 30_000,
    "agent.home.introduce": 30_000,
    "chat.compact": 60_000,
    "subagents.list": 15_000,
    "subagents.get": 15_000,
    "subagents.result": 15_000,
    "subagents.transcript": 15_000,
    # A subagent's conversation, page by page (read only).
    "subagents.history": 15_000,
    # A subagent's running turns, live (the caller is bound to them).
    "subagents.watch": 15_000,
    "subagents.unwatch": 15_000,
    # The owner stopping one subagent from its pill, sidebar or the notch.
    "subagents.cancel": 30_000,
    "subagents.stats": 15_000,
    # Code sessions (flowly.code_sessions): the owner's own door.
    "code.sessions.engines": 30_000,
    "code.sessions.start": 30_000,
    "code.sessions.send": 15_000,
    "code.sessions.list": 30_000,
    "code.sessions.models": 30_000,
    "code.sessions.update": 30_000,
    "code.sessions.history": 30_000,
    "code.sessions.context": 30_000,
    "code.sessions.settings.get": 30_000,
    "code.sessions.settings.set": 30_000,
    "memory.editor.list": 30_000,
    "memory.editor.document": 30_000,
    "memory.editor.save": 30_000,
    # The agent's memory as its owner reviews it: what it learned, the
    # review queue, accept/reject (forget)/correct/feedback, and its profile
    # of the owner. Each runs on the named agent's own governance store.
    "memory.gov_list": 30_000,
    "memory.review": 30_000,
    "memory.stats": 30_000,
    "memory.accept": 30_000,
    "memory.reject": 30_000,
    # Clearing old memories from its one-time cleanup list.
    "memory.cleanupClear": 30_000,
    "memory.correct": 30_000,
    "memory.feedback": 30_000,
    "memory.recent": 30_000,
    # What the gate kept out of memory lately.
    "memory.keptOut": 30_000,
    "memory.undo": 30_000,
    "memory.update_user": 30_000,
    # Tidying and importing call the agent's model.
    "memory.consolidate": 180_000,
    "memory.dream": 180_000,
    "memory.import_prompt": 30_000,
    "memory.import": 180_000,
    # The knowledge graph the agent built from its memory: read, and forget
    # one entity. Each runs on the named agent's own knowledge_graph.sqlite3.
    "kg.graph": 30_000,
    "kg.delete_entity": 30_000,
    # What the owner sees of the main agent, they see of a named one: each of
    # these reads or changes the named agent's own home (media.sqlite, its
    # audit and gateway log, its tool routing).
    "media.library.list": 30_000,
    "media.library.stats": 30_000,
    "media.library.star": 30_000,
    "media.library.delete": 30_000,
    "audit.list": 30_000,
    "audit.stats": 30_000,
    "audit.clear": 30_000,
    "logs.events": 30_000,
    "tools.semantic.status": 30_000,
    "tools.semantic.enable": 60_000,
    "tools.semantic.disable": 60_000,
    # Its settings page: only PROFILE_CONFIG_FIELDS, never the whole
    # config.json (provider keys live there).
    "config.get": 30_000,
    "config.set": 30_000,
    # Artifacts are a primary-owned shared service (shared_service.py): a
    # named agent's are the ones it created, read and changed in the
    # primary's store (ProfileHost.rpc).
    "artifacts.list": 30_000,
    "artifacts.get": 30_000,
    "artifacts.versions": 30_000,
    "artifacts.pin": 30_000,
    "artifacts.update": 30_000,
    "artifacts.delete": 30_000,
    "mcp.capabilities": 30_000,
    "mcp.connections.list": 30_000,
    "mcp.connections.action": 60_000,
    "mcp.setup.begin": 60_000,
    "mcp.setup.status": 30_000,
    "mcp.setup.pending": 30_000,
    "mcp.setup.confirm": 30_000,
    "mcp.setup.callback": 30_000,
    "mcp.setup.cancel": 30_000,
    "mcp.setup.cancel_request": 30_000,
    "mcp.access.catalog": 30_000,
    "mcp.access.list": 30_000,
    "mcp.access.create": 30_000,
    "mcp.access.revoke": 30_000,
    "mcp.chat.pending": 30_000,
    "mcp.chat.cancel": 30_000,
    # The share button (flowly.templates.share): read the agent's own files, no model turn.
    "agent.template.contents": 30_000,
    "agent.template.export": 30_000,
    "gmail.capabilities": 30_000,
    "gmail.status": 30_000,
    "gmail.setup.begin": 60_000,
    "gmail.setup.pending": 30_000,
    "gmail.setup.status": 30_000,
    "gmail.setup.cancel": 30_000,
    "gmail.disconnect": 30_000,
    "gmail.chat.pending": 30_000,
    "gmail.chat.cancel": 60_000,
    "voice.context": 10_000,
    "voice.memory.append": 10_000,
    "voice.memory.snapshot": 10_000,
    # The agent's own skills: list, preview and add from the marketplace,
    # turn on or off, remove, and bring a removed built-in back.
    "skills.list": 30_000,
    "skills.preview": 120_000,
    "skills.install": 180_000,
    "skills.toggle": 30_000,
    "skills.remove": 60_000,
    "skills.restore": 30_000,
    "provider.list": 30_000,
    "provider.active": 30_000,
    "model.list": 60_000,
    # The computer's favourite models (model_favorites.py): one list, read and
    # starred through any agent.
    "model.favorites": 30_000,
    "model.favorite": 30_000,
    "sessions.list": 30_000,
    "activity.list": 30_000,
    "activity.get": 30_000,
    "activity.step": 30_000,
    "activity.seen": 30_000,
    "sessions.delete": 30_000,
    "sessions.model.get": 30_000,
    "sessions.model.set": 30_000,
    "chat.history": 30_000,
    "chat.react": 30_000,
    "chat.card.put": 30_000,
    "chat.command": 30_000,
    "chat.requests": 30_000,
    "chat.respond": 30_000,
    "chat.outputs.list": 30_000,
    "chat.outputs.read": 30_000,
    "chat.inflight": 30_000,
    "chat.send": 60_000,
    "chat.abort": 30_000,
    "chat.steer": 30_000,
    "media.read": 30_000,
    "exec.approval.list": 30_000,
    "exec.approval.resolve": 30_000,
    "exec.policy.get": 30_000,
    "exec.policy.set": 30_000,
    "codex.policy.get": 30_000,
    "codex.policy.set": 30_000,
    "tools.access.get": 30_000,
    "tools.access.set": 30_000,
    "agent.clarify.list": 30_000,
    "secrets.requests": 30_000,
    "secrets.status": 30_000,
    "secrets.list": 30_000,
    "secrets.submit": 30_000,
    "secrets.decline": 30_000,
    "secrets.delete": 30_000,
    "secrets.update": 30_000,
    "agent.clarify.resolve": 30_000,
    "plan.get": 30_000,
    "plan.resolve": 30_000,
    "plan.resume": 60_000,
    "plan.mode.get": 30_000,
    "plan.mode.set": 30_000,
    "goal.get": 30_000,
    "goal.pause": 30_000,
    "goal.resume": 60_000,
    "goal.stop": 30_000,
    "commands.list": 30_000,
    "cron.list": 30_000,
    "cron.add": 30_000,
    "cron.update": 30_000,
    "cron.remove": 30_000,
    "cron.run": 60_000,
    "cron.output": 30_000,
    # A named agent's tracked goals and agenda (flowly/agenda/rpc.py).
    "objectives.list": 30_000,
    "objectives.update": 30_000,
    "agenda.list": 30_000,
    "agenda.settings.get": 30_000,
    "agenda.settings.set": 30_000,
}

# The host's own workflow calls (``flowly.workflows.service.WORKFLOW_METHODS``)
# and how long each may take, in milliseconds. They are not in
# PROFILE_RPC_TIMEOUTS: that list is the calls ``profiles.rpc`` passes into one
# agent, and workflows belong to the host, not to an agent. A call that may
# wait on an agent (a run starting, an approval passed on, a retry) gets the
# longer limit, and the transports run it off their receive loop.
PROFILE_WORKFLOW_TIMEOUTS: dict[str, int] = {
    "profiles.workflows.list": 30_000,
    "profiles.workflows.get": 30_000,
    "profiles.workflows.create": 30_000,
    "profiles.workflows.edit": 30_000,
    "profiles.workflows.delete": 30_000,
    "profiles.workflows.run": 60_000,
    "profiles.workflows.stop": 30_000,
    "profiles.workflows.answer": 60_000,
    "profiles.workflows.retry": 60_000,
    "profiles.workflows.runs.list": 30_000,
    "profiles.workflows.runs.get": 30_000,
    "profiles.workflows.runs.step": 30_000,
    "profiles.workflows.runs.file": 30_000,
    "profiles.workflows.versions.list": 30_000,
    "profiles.workflows.versions.get": 30_000,
    "profiles.workflows.versions.restore": 30_000,
    "profiles.workflows.chat": 30_000,
    "profiles.workflows.sources": 30_000,
    "profiles.workflows.hook": 30_000,
    "profiles.workflows.settings.get": 30_000,
    "profiles.workflows.templates": 30_000,
    "profiles.workflows.settings.set": 30_000,
}
PROFILE_WORKFLOW_SLOW_METHODS = frozenset(
    method for method, limit in PROFILE_WORKFLOW_TIMEOUTS.items() if limit > 30_000
)

_EXEC_SECURITY = {"deny", "allowlist", "full"}
_EXEC_ASK = {"off", "on-miss", "always"}
_CODEX_APPROVAL = {"on-request", "never", "auto-review", "granular"}
_CODEX_SANDBOX = {"read-only", "workspace-write", "full-access"}


REMOTE_SESSION_PREFIXES = ("desktop:", "web:", "ios:", "android:")
_INTERNAL_PROFILE_SESSION_PREFIXES = (
    "desktop:profile-inbox:",
    "desktop:profile-room:",
    "desktop:profile-task:",
    # A workflow step's own conversation (flowly.workflows.models.SESSION_PREFIX).
    "desktop:profile-flow:",
)


def is_internal_profile_session(value: Any) -> bool:
    """Return whether a session belongs to host-only profile orchestration."""
    return isinstance(value, str) and value.startswith(_INTERNAL_PROFILE_SESSION_PREFIXES)


def _validate_session_key(value: Any, *, required: bool = False, method: str = "") -> None:
    if value is None and not required:
        return
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in value)
    ):
        raise ProfileHostError(
            "INVALID_PARAMS",
            "Profile conversation identity is invalid.",
        )
    from flowly.session.keys import (
        SUBAGENT_THREAD_READ_ONLY,
        SUBAGENT_THREAD_READ_ONLY_MESSAGE,
        SUBAGENT_THREAD_READABLE_METHODS,
        is_subagent_thread,
    )

    if is_subagent_thread(value):
        # A named agent's subagent conversation may be read, never written.
        if method in SUBAGENT_THREAD_READABLE_METHODS:
            return
        raise ProfileHostError(SUBAGENT_THREAD_READ_ONLY, SUBAGENT_THREAD_READ_ONLY_MESSAGE)
    if (
        not value.startswith(REMOTE_SESSION_PREFIXES)
        or is_internal_profile_session(value)
    ):
        raise ProfileHostError(
            "REMOTE_SESSION_DENIED",
            "This profile conversation is not available to remote clients.",
        )


def _validate_remote_attachment_url(value: Any) -> str:
    if (
        not isinstance(value, str)
        or value != value.strip()
        or len(value) > 4096
        or any(ord(char) < 0x20 for char in value)
    ):
        raise ProfileHostError("INVALID_PARAMS", "Attachment URL is invalid.")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise ProfileHostError("INVALID_PARAMS", "Attachment URL is invalid.") from exc
    hostname = (parsed.hostname or "").rstrip(".").lower()
    if (
        parsed.scheme != "https"
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
        or port not in (None, 443)
        or hostname == "localhost"
        or "." not in hostname
        or hostname.endswith(_NON_PUBLIC_ATTACHMENT_HOST_SUFFIXES)
    ):
        raise ProfileHostError(
            "REMOTE_ATTACHMENT_URL_DENIED",
            "Remote bot attachments must use a public HTTPS media URL.",
        )
    try:
        address = ipaddress.ip_address(hostname)
    except ValueError:
        pass
    else:
        if not address.is_global:
            raise ProfileHostError(
                "REMOTE_ATTACHMENT_URL_DENIED",
                "Remote bot attachments cannot target a private network address.",
            )
    return value


def _validate_attachment_content(value: Any) -> str:
    if not isinstance(value, str) or len(value) > MAX_ATTACHMENT_B64_CHARS:
        raise ProfileHostError(
            "INVALID_PARAMS",
            "Attachment content is invalid or too large.",
        )
    encoded = value
    if value.startswith("data:"):
        header, separator, encoded = value.partition(",")
        if not separator or ";base64" not in header.lower():
            raise ProfileHostError("INVALID_PARAMS", "Attachment content is invalid.")
    try:
        decoded = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ProfileHostError("INVALID_PARAMS", "Attachment content is invalid.") from exc
    if len(decoded) > MAX_ATTACHMENT_BYTES:
        raise ProfileHostError(
            "REQUEST_TOO_LARGE",
            "A remote attachment can contain up to 25 MB.",
        )
    return value


def _sanitize_remote_attachment(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ProfileHostError("INVALID_PARAMS", "Attachment is invalid.")
    if value.get("filePath"):
        raise ProfileHostError(
            "REMOTE_FILE_PATH_DENIED",
            "Remote profile messages must upload file content, not host file paths.",
        )
    filename = value.get("fileName", "")
    mime_type = value.get("mimeType", "application/octet-stream")
    if (
        not isinstance(filename, str)
        or not filename
        or len(filename) > 255
        or any(ord(char) < 0x20 or ord(char) == 0x7F for char in filename)
        or "/" in filename
        or "\\" in filename
        or not isinstance(mime_type, str)
        or not mime_type
        or len(mime_type) > 255
        or any(ord(char) < 0x20 for char in mime_type)
    ):
        raise ProfileHostError("INVALID_PARAMS", "Attachment metadata is invalid.")
    content = value.get("content")
    cdn_url = value.get("cdnUrl")
    if bool(content) == bool(cdn_url):
        raise ProfileHostError(
            "INVALID_PARAMS",
            "Remote attachments must include either uploaded content or a media URL.",
        )
    sanitized: dict[str, Any] = {"fileName": filename, "mimeType": mime_type}
    if content:
        sanitized["content"] = _validate_attachment_content(content)
    else:
        sanitized["cdnUrl"] = _validate_remote_attachment_url(cdn_url)
    return sanitized


def _require_exact_keys(value: dict[str, Any], expected: set[str]) -> None:
    if set(value) != expected:
        raise ProfileHostError(
            "INVALID_PARAMS",
            "Profile policy request parameters are invalid.",
        )


def _validate_access_policy(method: str, value: dict[str, Any]) -> dict[str, Any]:
    if method in {"tools.access.get", "exec.policy.get", "codex.policy.get"}:
        _require_exact_keys(value, set())
        return {}
    if method == "tools.access.set":
        _require_exact_keys(value, {"disabledToolsets"})
        disabled = value.get("disabledToolsets")
        if (
            not isinstance(disabled, list)
            or len(disabled) > 64
            or any(
                not isinstance(name, str)
                or not name
                or name != name.strip()
                or len(name) > 64
                or any(
                    not (char.isascii() and (char.isalnum() or char in "._-"))
                    for char in name
                )
                for name in disabled
            )
        ):
            raise ProfileHostError(
                "INVALID_PARAMS",
                "Tool access policy is invalid.",
            )
        return {"disabledToolsets": list(dict.fromkeys(disabled))}
    if method == "exec.policy.set":
        _require_exact_keys(value, {"security", "ask"})
        if value.get("security") not in _EXEC_SECURITY or value.get("ask") not in _EXEC_ASK:
            raise ProfileHostError(
                "INVALID_PARAMS",
                "Execution approval policy is invalid.",
            )
        return {"security": value["security"], "ask": value["ask"]}
    if method == "codex.policy.set":
        _require_exact_keys(value, {"approvalPolicy", "sandbox"})
        if (
            value.get("approvalPolicy") not in _CODEX_APPROVAL
            or value.get("sandbox") not in _CODEX_SANDBOX
        ):
            raise ProfileHostError(
                "INVALID_PARAMS",
                "Codex approval policy is invalid.",
            )
        return {
            "approvalPolicy": value["approvalPolicy"],
            "sandbox": value["sandbox"],
        }
    return value


def profile_rpc_session_key(method: str, params: dict[str, Any]) -> str:
    """The conversation a validated profile call is about, or "".

    Every ``agent.home.*`` call is about the agent's home conversation, though
    none carries its key: the introduction it starts streams there, and the
    caller must be watching it before the first words are sent. A
    ``subagents.watch`` is about the subagent's conversation, whose events the
    caller then receives (``subagents.unwatch`` binds nothing: see
    :func:`profile_rpc_unwatched_key`).
    """
    if method.startswith("agent.home."):
        from flowly.agent_home import HOME_SESSION

        return HOME_SESSION
    if method == "subagents.watch":
        return _subagent_watch_key(params)
    if method == "subagents.unwatch":
        return ""
    session_key = params.get("sessionKey")
    return session_key if isinstance(session_key, str) else ""


def profile_rpc_unwatched_key(method: str, params: Any) -> str:
    """The subagent conversation a validated ``subagents.unwatch`` releases, or ""."""
    if method != "subagents.unwatch" or not isinstance(params, dict):
        return ""
    return _subagent_watch_key(params)


def _subagent_watch_key(params: dict[str, Any]) -> str:
    from flowly.agent.subagent_threads import is_thread_id, thread_session_key

    thread_id = params.get("threadId")
    return thread_session_key(thread_id) if is_thread_id(thread_id) else ""


_SKILL_SLUG_CHARS = frozenset("abcdefghijklmnopqrstuvwxyz0123456789-_.")
_SKILL_VERSION_CHARS = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789.-+_")


def _skill_slug(value: Any) -> str | None:
    if not isinstance(value, str) or not 1 <= len(value) <= 128:
        return None
    if value[0] in "._-" or ".." in value or set(value) - _SKILL_SLUG_CHARS:
        return None
    return value


def _validate_skills_request(method: str, value: dict[str, Any]) -> dict[str, Any]:
    """A named agent's skills: marketplace slugs only, never a restart.

    The agent's runtime clears its skills cache itself, so a remote call never
    asks it to restart; and the reinstall/accept flags stay with the owner's CLI.
    """
    if method == "skills.list":
        return {}
    if method in {"skills.remove", "skills.restore", "skills.toggle"}:
        slug = _skill_slug(value.get("slug"))
        if slug is None:
            raise ProfileHostError("INVALID_PARAMS", "A skill's name is required.")
        if method == "skills.toggle":
            enabled = value.get("enabled")
            if not isinstance(enabled, bool):
                raise ProfileHostError("INVALID_PARAMS", "A skill is turned on or off.")
            return {"slug": slug, "enabled": enabled}
        if method == "skills.restore":
            return {"slug": slug}
        return {"slug": slug, "restart": False}
    source = value.get("source")
    slug, _, version = source.partition("@") if isinstance(source, str) else ("", "", "")
    if _skill_slug(slug) is None or (
        version and (len(version) > 32 or set(version) - _SKILL_VERSION_CHARS)
    ) or (isinstance(source, str) and source.endswith("@")):
        raise ProfileHostError(
            "INVALID_PARAMS",
            "A named agent installs skills from the marketplace by name only.",
        )
    if method == "skills.preview":
        return {"source": source}
    return {"source": source, "restart": False}


# A named agent's settings page (Desktop's agent-config.ts): what it shows,
# and which of those it changes, each with the values it may take. The
# rest of config.json never leaves the agent's machine through the host.
_COMMIT_MODES = frozenset({"selective", "manual", "aggressive"})
PROFILE_CONFIG_FIELDS: dict[tuple[str, ...], Callable[[Any], bool] | None] = {
    ("notifications", "preview"): lambda value: value in ("full", "minimal"),
    ("agents", "defaults", "memoryDreaming", "enabled"): lambda value: isinstance(value, bool),
    ("agents", "defaults", "memoryDreaming", "autoConsolidate"): lambda value: isinstance(value, bool),
    ("agents", "defaults", "memoryDreaming", "commitMode"): lambda value: value in _COMMIT_MODES,
    ("agents", "defaults", "skillImprovement", "enabled"): lambda value: isinstance(value, bool),
    ("tools", "artifact", "enabled"): lambda value: isinstance(value, bool),
    # Shown, not changed from here.
    ("agents", "defaults", "persona"): None,
    ("agents", "defaults", "llmTimeoutSeconds"): None,
}


def _snake(key: str) -> str:
    return re.sub(r"(?<!^)(?=[A-Z])", "_", key).lower()


def profile_config_view(config: Any) -> dict[str, Any]:
    """The named agent's settings, as config.get answers them: only
    PROFILE_CONFIG_FIELDS (camelCase; a snake_case key on disk is read too)."""
    view: dict[str, Any] = {}
    for path in PROFILE_CONFIG_FIELDS:
        node: Any = config
        for key in path:
            if not isinstance(node, dict):
                node = None
                break
            node = node.get(key, node.get(_snake(key)))
        if node is None or isinstance(node, (dict, list)):
            continue
        target = view
        for key in path[:-1]:
            target = target.setdefault(key, {})
        target[path[-1]] = node
    return view


def _config_leaves(value: dict[str, Any], prefix: tuple[str, ...] = ()) -> list[tuple[tuple[str, ...], Any]]:
    leaves: list[tuple[tuple[str, ...], Any]] = []
    for key, item in value.items():
        path = (*prefix, key)
        if isinstance(item, dict) and item:
            leaves.extend(_config_leaves(item, path))
        else:
            leaves.append((path, item))
    return leaves


def _validate_config_request(method: str, value: dict[str, Any]) -> dict[str, Any]:
    if method == "config.get":
        return {}
    patch = value.get("config")
    restart = value.get("restart", False)
    if not isinstance(patch, dict) or not patch or set(value) - {"config", "restart"} or not isinstance(restart, bool):
        raise ProfileHostError("INVALID_PARAMS", "A named agent's settings change is invalid.")
    for path, item in _config_leaves(patch):
        check = PROFILE_CONFIG_FIELDS.get(path)
        if check is None or not check(item):
            raise ProfileHostError(
                "INVALID_PARAMS", "This setting cannot be changed for a named agent from here."
            )
    return {"config": patch, "restart": restart}


def validate_profile_rpc(method: Any, params: Any) -> tuple[str, dict[str, Any]]:
    if not isinstance(method, str) or method not in PROFILE_RPC_TIMEOUTS:
        raise ProfileHostError(
            "METHOD_NOT_ALLOWED",
            "This operation is not available through the profile host.",
        )
    if params is None:
        value: dict[str, Any] = {}
    elif isinstance(params, dict):
        value = dict(params)
    else:
        raise ProfileHostError("INVALID_PARAMS", "Profile request parameters are invalid.")
    try:
        size = len(json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode())
    except (TypeError, ValueError) as exc:
        raise ProfileHostError("INVALID_PARAMS", "Profile request parameters are invalid.") from exc
    if size > MAX_REQUEST_BYTES:
        raise ProfileHostError("REQUEST_TOO_LARGE", "Profile request is too large.")
    value = _validate_access_policy(method, value)
    if method in {"config.get", "config.set"}:
        value = _validate_config_request(method, value)
    if method.startswith("skills."):
        value = _validate_skills_request(method, value)
    if method.startswith("agent.home."):
        from flowly.agent_home import AgentHomeError, validate_request
        try:
            validate_request(method, value)
        except AgentHomeError as exc:
            raise ProfileHostError(exc.code, str(exc)) from exc
    if method in {"subagents.list", "subagents.get"}:
        from flowly.agent.subagent_observation import event_version
        try:
            event_version(value)
        except ValueError as exc:
            raise ProfileHostError("INVALID_PARAMS", str(exc)) from exc
    if method in {"subagents.watch", "subagents.unwatch"}:
        from flowly.agent.subagent_threads import is_thread_id

        if set(value) - {"threadId"} or not is_thread_id(value.get("threadId")):
            raise ProfileHostError("INVALID_PARAMS", "A subagent's thread id is required.")
    if method == 'goal.get' and 'goalId' in value:
        goal_id = value['goalId']
        if (not isinstance(goal_id, str) or not 1 <= len(goal_id) <= 512
                or any(ord(char) < 32 or ord(char) == 127 for char in goal_id)):
            raise ProfileHostError('INVALID_PARAMS', 'A valid goal identity is required.')
    if method in {"chat.outputs.list", "chat.outputs.read"}:
        from flowly.live_voice.outputs import validate_output_request
        from flowly.live_voice.sessions import VoiceError

        try:
            value = validate_output_request(method, value)
        except VoiceError as exc:
            raise ProfileHostError(exc.code, str(exc)) from exc
    if method == "voice.context":
        from flowly.live_voice.context import validate_context
        from flowly.live_voice.sessions import VoiceError

        try:
            value = validate_context(value)
        except VoiceError as exc:
            raise ProfileHostError(exc.code, str(exc)) from exc
    if method == "voice.memory.snapshot":
        from flowly.live_voice.memory_snapshot import validate_snapshot
        from flowly.live_voice.sessions import VoiceError

        try:
            value = validate_snapshot(value)
        except VoiceError as exc:
            raise ProfileHostError(exc.code, str(exc)) from exc
    if method == "voice.memory.append":
        from flowly.live_voice.memory import validate_memory_append
        from flowly.live_voice.sessions import VoiceError

        try:
            value = validate_memory_append(value)
        except VoiceError as exc:
            raise ProfileHostError(exc.code, str(exc)) from exc
    session_key_methods = {
        "chat.compact",
        "chat.history",
        "chat.react",
        "chat.card.put",
        "chat.inflight",
        "chat.send",
        "chat.steer",
        "sessions.model.get",
        "sessions.model.set",
    }
    if method in session_key_methods:
        _validate_session_key(value.get("sessionKey"), required=True, method=method)
    elif "sessionKey" in value:
        _validate_session_key(value.get("sessionKey"), method=method)
    if method == "sessions.delete":
        if "key" in value and "sessionKey" in value and value["key"] != value["sessionKey"]:
            raise ProfileHostError("INVALID_PARAMS", "Conversation targets do not match.")
        _validate_session_key(value.get("sessionKey") or value.get("key"), required=True, method=method)
    from flowly.session.keys import SubagentThreadReadOnlyError, require_rpc_subagent_access

    try:
        require_rpc_subagent_access(method, value)
    except SubagentThreadReadOnlyError as exc:
        raise ProfileHostError(exc.code, exc.message) from None
    if method == "media.read":
        media_id = value.get("mediaId")
        offset = value.get("offset", 0)
        length = value.get("length", 0)
        if (
            not isinstance(media_id, str)
            or not media_id
            or len(media_id) > 255
            or media_id.startswith(".")
            or ".." in media_id
            or "/" in media_id
            or "\\" in media_id
            or any(ord(char) < 0x20 or ord(char) == 0x7F for char in media_id)
            or not isinstance(offset, int)
            or isinstance(offset, bool)
            or offset < 0
            or not isinstance(length, int)
            or isinstance(length, bool)
            or not 0 <= length <= 1024 * 1024
        ):
            raise ProfileHostError(
                "INVALID_PARAMS",
                "Profile media request is invalid.",
            )
        value = {"mediaId": media_id, "offset": offset, "length": length}
    if method in {"chat.send", "chat.steer"}:
        # Remote clients may upload bytes, but they may never select paths or
        # browser registrations on the machine that owns the bot host. A bot's
        # running profile screen is its browser without any selection.
        if value.get("cwd") is not None or value.get("browserAccess") is not None:
            raise ProfileHostError(
                "REMOTE_HOST_ACCESS_DENIED",
                "Remote bot messages cannot select host folders or browser sessions.",
            )
        attachments = value.get("attachments")
        if attachments is None:
            attachments = []
        if not isinstance(attachments, list):
            raise ProfileHostError("INVALID_PARAMS", "Attachments must be an array.")
        if len(attachments) > 10:
            raise ProfileHostError("INVALID_PARAMS", "A message can include up to 10 files.")
        value["attachments"] = [
            _sanitize_remote_attachment(attachment) for attachment in attachments
        ]
        message = value.get("message", "")
        if not isinstance(message, str) or len(message) > MAX_PROFILE_MESSAGE_CHARS:
            raise ProfileHostError(
                "INVALID_PARAMS",
                "A bot message can contain up to 32,000 characters.",
            )
        notes: list[str] = []
        if method == "chat.send":
            # The Flowly server's notes for the turn (turn_notes): a reaction
            # that asks the agent to answer comes with notes and no words.
            from flowly.agent.turn_notes import turn_notes

            try:
                notes = turn_notes(value)
            except ValueError as exc:
                raise ProfileHostError("INVALID_PARAMS", str(exc)) from None
            if "notes" in value:
                value["notes"] = notes
        if not message and not attachments and not notes:
            raise ProfileHostError("INVALID_PARAMS", "A bot message cannot be empty.")
        if value.get("setupAnswer") is not None:
            from flowly.agent_home import AgentHomeError, validate_setup_answer
            try:
                value["setupAnswer"] = validate_setup_answer(value["setupAnswer"])
            except AgentHomeError as exc:
                raise ProfileHostError(exc.code, str(exc)) from exc
        idempotency_key = value.get("idempotencyKey")
        if idempotency_key is not None and (
            not isinstance(idempotency_key, str)
            or not idempotency_key
            or idempotency_key != idempotency_key.strip()
            or len(idempotency_key) > 128
            or any(
                ord(char) < 0x20 or ord(char) == 0x7F
                for char in idempotency_key
            )
        ):
            raise ProfileHostError("INVALID_PARAMS", "Message identity is invalid.")
    return method, value


def bounded_timeout(method: str, requested: Any) -> float:
    maximum = PROFILE_RPC_TIMEOUTS[method]
    if isinstance(requested, (int, float)) and not isinstance(requested, bool):
        milliseconds = max(1_000, min(int(requested), maximum))
    else:
        milliseconds = maximum
    return milliseconds / 1000
