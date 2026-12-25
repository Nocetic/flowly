"""Remote manager for isolated profile gateway processes.

The public/default gateway owns this manager. Named profiles still run as
separate loopback gateway processes with independent homes; the manager only
provides a narrow lifecycle and RPC proxy for authenticated Desktop/iOS
clients.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import math
import os
import re
import secrets
import signal
import time
import uuid
from weakref import WeakValueDictionary
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
from loguru import logger

from flowly.exec.env_scrub import sanitize_subprocess_env
from flowly.gateway_logs.notable import notable
from flowly.profile import (
    MAX_NAMED_PROFILES,
    ProfileLimitError,
    create_profile,
    delete_profile,
    describe_profile,
    ensure_profile_bot_id,
    get_or_create_profile_host_id,
    list_profiles,
    profile_display_names,
    read_profile_settings,
    read_runtime_lease,
    reconcile_runtime_lease,
    resolve_profile_reference,
    set_profile_stopped_by_user,
    update_profile_metadata,
    update_profile_settings,
    validate_profile_name,
)
from flowly.group_talk import GROUP_TALK_CAPABILITY
from flowly.profile_host_contract import (
    MAX_PROFILE_HOPS,
    MAX_PROFILE_MESSAGE_CHARS,
    PROFILE_RPC_TIMEOUTS,
    PROFILE_WORKFLOW_TIMEOUTS,
    REMOTE_SESSION_PREFIXES,
    ProfileHostError,
    bounded_timeout,
    is_internal_profile_session,
    profile_config_view,
    validate_profile_rpc,
)
from flowly.self_restart import RESTART_CLOSE_CODE
from flowly.session.attention import KINDS as _ATTENTION_KINDS, clean_subject, most_urgent
from flowly.workflows.runners.send import DEVICES_WHERE
from flowly.workflows.service import WORKFLOW_EVENT, WORKFLOW_METHODS, WorkflowService

if TYPE_CHECKING:
    from flowly.workflows.host_sources import HostSources
    from flowly.workflows.sources.webhook import WebhookSource


def _artifact_creator(artifact: Any) -> str | None:
    metadata = artifact.get("metadata") if isinstance(artifact, dict) else None
    provenance = metadata.get("flowlyProvenance") if isinstance(metadata, dict) else None
    creator = provenance.get("createdByProfile") if isinstance(provenance, dict) else None
    return creator if isinstance(creator, str) and creator else None


ProfileEventCallback = Callable[[dict[str, Any]], Awaitable[None]]
ProfileRoomEventCallback = Callable[[dict[str, Any]], Awaitable[None]]
ProfileWorkflowEventCallback = Callable[[dict[str, Any]], Awaitable[None]]
PrimaryRpcCallback = Callable[[str, dict[str, Any], float], Awaitable[Any]]
PrimaryEventLeaseCallback = Callable[[bool], None]
TaskStartedCallback = Callable[[str], Awaitable[None] | None]

_READY_PREFIX = "FLOWLY_LOCAL_RUNTIME_READY "
# A named agent's artifact list reads the primary's store this many rows at a
# time, at most this many pages (artifacts.list caps a page at 200).
_ARTIFACT_PAGE = 200
_ARTIFACT_PAGES = 10
_START_TIMEOUT_SECONDS = 90
_STOP_TIMEOUT_SECONDS = 8
_RESTART_POLL_SECONDS = 0.25
_DELETE_CONFIRM_TTL_SECONDS = 60
_DELETE_CONFIRM_MAX = 128
# Keeping the agents running. Flowly Desktop manages its machine's agents (it
# runs them in its sandbox) and says so by renewing a short claim; without a
# current claim this host keeps them itself. The grace gives a Desktop that is
# open time to claim before the host starts anything.
_KEEPER_STARTUP_GRACE_SECONDS = 10.0
_KEEPER_INTERVAL_SECONDS = 30.0
_KEEPER_RETRY_MAX_SECONDS = 600.0
_MANAGER_CLAIM_MIN_MS = 10_000
_MANAGER_CLAIM_MAX_MS = 300_000
# A runtime that answers ``sessions.attention`` advertises this.
_ATTENTION_CAPABILITY = "session-attention-v1"
# Events after which what a bot waits on may have changed. A chat terminal is
# in the list because a chat connection request has no event of its own and
# ends with its turn.
_ATTENTION_EVENTS = frozenset({
    "exec.approval.requested",
    "exec.approval.closed",
    "agent.clarify.requested",
    "agent.clarify.closed",
    "secret.requested",
    "secret.closed",
    "plan.approval.requested",
    "plan.updated",
})
_ATTENTION_CHAT_STATES = frozenset({"final", "aborted", "error"})
# Collapse a burst of events (an approval plus its turn ending) into one read.
_ATTENTION_DEBOUNCE_SECONDS = 0.3
_ATTENTION_RPC_TIMEOUT_SECONDS = 10
_ATTENTION_MAX_SESSIONS = 512
_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07]*(?:\x07|\x1b\\))")
_SAFE_DELEGATED_TOOLS = (
    "read_file",
    "list_dir",
    "memory_search",
    "memory_get",
    "memory_recall",
    "session_search",
    "sessions_list",
    "skill_view",
    # Internal collaboration has no attached approval UI, so it remains
    # read-only. Named profiles can still inspect the installation Board via
    # the authenticated shared-service adapter.
    "board_list",
    "board_get",
    # Correlated follow-ups are safe here: the gateway enforces an explicit
    # profile directory, self-message denial, per-target serialization and a
    # hard three-hop ceiling before forwarding another turn.
    "message_profile",
)
_PROFILE_TASK_DISABLED_TOOLS = (
    "message_profile",
    "spawn",
    "agent_followup",
    "code_session",
    "board_run",
    "board_update",
)

_PROFILE_RUNTIME_ENV_DENY = frozenset({
    "FLOWLY_CWD",
    "FLOWLY_HOME",
    "FLOWLY_PROFILE",
    "FLOWLY_SERVER_ID",
})


def _runtime_command() -> list[str]:
    """Launch the same installed Flowly build as the owning gateway."""
    from flowly.runtime_bundle import python_command

    return [*python_command(), "-m", "flowly.cli.entry"]


def _profile_runtime_environment() -> dict[str, str]:
    """Return a child environment without the owning gateway's credentials.

    A named profile is a separate configuration and credential scope. The
    process still needs ordinary OS/runtime variables, but it must not inherit
    Flowly-managed provider, channel, relay, or gateway secrets from the
    primary gateway. Profile-local config, ``.env`` and keychain scopes remain
    available after ``--profile`` selects the child home.
    """
    env = sanitize_subprocess_env(os.environ)
    for key in _PROFILE_RUNTIME_ENV_DENY:
        env.pop(key, None)
    return env


def _public_profile(name: str) -> dict[str, Any]:
    return ensure_profile_bot_id(name).to_public_dict()


def _public_settings(name: str) -> dict[str, Any]:
    settings = dict(read_profile_settings(name))
    settings.pop("workspace", None)
    return settings


def _model_for_provider(name: str, provider: str) -> str | None:
    """The model a named agent moves to with ``provider`` (``profiles.configure``
    with a provider and no model), as the main agent's ``provider.set`` does
    (``set_active_provider``): its own model, or the one it follows, when the
    provider serves it; else the provider's curated default. ``None`` leaves
    it. Without it a named agent kept the old provider's model, which the new
    one refused on the next message, and the apps showed a model their new
    list did not have (no levels, nothing to pick)."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import DEFAULT_MODELS, _build_for, model_fits_provider

    if not provider:
        return None
    host = load_config()
    model = read_profile_settings(name)["model"] or host.agents.defaults.model or ""
    # The model this agent last chose on that provider comes back with it
    # (model_memory.py), when the provider is set up and still serves it.
    from flowly.integrations.model_memory import recall
    from flowly.profile import describe_profile, _load_config_object

    try:
        recalled = recall(_load_config_object(describe_profile(name).path / "config.json"), provider)
    except Exception:
        recalled = None
    if recalled:
        try:
            if _build_for(host, provider) is not None:
                return recalled if recalled != model else None
        except Exception:
            pass
    fallback = DEFAULT_MODELS.get(provider)
    if not fallback or model.strip().lower() == fallback.lower() or model_fits_provider(model, provider):
        return None
    try:
        usable = _build_for(host, provider) is not None
    except Exception:
        usable = False
    # A provider not set up yet would fall through to another one, which the default would not fit.
    return fallback if usable else None


async def _profile_effort(name: str, params: dict[str, Any]) -> str | None:
    """The reasoning effort ``profiles.configure`` saves for a named agent:
    ``reasoningEffort`` checked against the agent's model (the one being set,
    its own, or the one it follows) and the plan's cap; ``None`` (unchanged)
    for a model change alone: a level the new model lacks runs lowered to the
    nearest one it takes, and comes back on a model that has it."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.integrations.model_catalog import effort_choice, effort_refusal
    from flowly.providers.effort import normalize_effort

    effort: str | None = None
    if "reasoningEffort" in params:
        raw = params["reasoningEffort"]
        effort = normalize_effort(raw)
        if raw.strip() and not effort:
            raise ProfileHostError("INVALID_PARAMS", f"Unknown reasoning effort: {raw.strip()}")
    current = read_profile_settings(name)
    host = load_config()
    model = (params["model"].strip() if "model" in params else "") or current["model"] or host.agents.defaults.model
    provider = (params["provider"].strip() if "provider" in params else "") or current["provider"]
    if not provider:
        active = resolve_active_provider(host)
        provider = active.key if active is not None else ""
    choice = await effort_choice(provider, model)
    if effort:
        refusal = effort_refusal(effort, choice)
        if refusal is not None:
            raise ProfileHostError(*refusal)
        return effort
    return effort


async def _profile_service_tier(name: str, params: dict[str, Any]) -> str | None:
    """The service tier ``profiles.configure`` saves for a named agent, as
    ``_profile_effort`` does the effort: ``serviceTier`` checked against the
    agent's model; for a model change alone, ``""`` when the saved tier is not
    one the new model offers, else ``None`` (unchanged)."""
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.integrations.model_catalog import service_tier_choice, service_tier_refusal
    from flowly.providers.service_tier import normalize_service_tier

    tier: str | None = None
    if "serviceTier" in params:
        raw = params["serviceTier"]
        tier = normalize_service_tier(raw)
        if raw.strip() and not tier:
            raise ProfileHostError("INVALID_PARAMS", f"Invalid service tier: {raw.strip()[:40]}")
    current = read_profile_settings(name)
    host = load_config()
    model = (params["model"].strip() if "model" in params else "") or current["model"] or host.agents.defaults.model
    provider = (params["provider"].strip() if "provider" in params else "") or current["provider"]
    if not provider:
        active = resolve_active_provider(host)
        provider = active.key if active is not None else ""
    tiers = await service_tier_choice(provider, model)
    if tier:
        refusal = service_tier_refusal(tier, tiers)
        if refusal is not None:
            raise ProfileHostError(*refusal)
        return tier
    if tier is None:
        saved = normalize_service_tier(current.get("serviceTier"))
        if saved and tiers is not None and saved not in tiers:
            return ""
    return tier


def _create_template(params: dict[str, Any]) -> dict | None:
    """``profiles.create``'s ``template``, as the Flowly server put it there (PROTOCOL A10)."""
    if params.get("template") is None:
        return None
    from flowly.templates.apply import TemplateError, check_template

    try:
        return check_template(params["template"])
    except TemplateError as exc:
        raise ProfileHostError(exc.code, str(exc)) from exc


def _template_populate(template: dict | None):
    if template is None:
        return None
    from flowly.templates import apply

    # Looked up at call time, so a test can stand in for it.
    return lambda staging: apply.populate_from_template(staging, template)


def _validate_profile_selector(name: str) -> None:
    if name != "default":
        validate_profile_name(name)


def _validate_named_profile(name: str) -> None:
    if name == "default":
        raise ProfileHostError(
            "DEFAULT_PROFILE_DIRECT",
            "The default profile uses the host gateway directly.",
        )
    validate_profile_name(name)


def _autostart_reason(exc: BaseException) -> str:
    """What went wrong starting an agent, in the words the error carries."""
    message = exc.message if isinstance(exc, ProfileHostError) else str(exc)
    return message.strip() or type(exc).__name__


def _required_string(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str):
        raise ProfileHostError("INVALID_PARAMS", f"{key} must be a string.")
    return value


def _optional_string(params: dict[str, Any], key: str, default: str = "") -> str:
    if key not in params:
        return default
    return _required_string(params, key)


def _profile_reply_text(value: Any) -> str:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return value.strip()
    if not isinstance(value, dict):
        return ""
    content = value.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(value.get("text"), str):
        return str(value["text"]).strip()
    if not isinstance(content, list):
        return ""
    return "".join(
        str(block.get("text") or "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    ).strip()


def _tool_activity(event: str, payload: dict[str, Any]) -> dict[str, str] | None:
    """The compact signal an agent's roster draws from: which tool, start or end.

    A directory socket (the apps' strip, agents list and groups) never sees a
    conversation's own events, yet draws every agent as a character that looks
    at a terminal while a command runs and scans while it searches. This is all
    it needs: the tool's name and call id, and when the conversation's turn
    ends (``idle``, which ends whatever it left open). A call's arguments and
    result never leave the conversation.
    """
    scope = payload.get("sessionKey")
    scope = scope[:512] if isinstance(scope, str) else ""
    if event == "chat":
        if payload.get("state") in ("final", "aborted", "error"):
            return {"phase": "idle", "scope": scope}
        return None
    if event not in ("tool.start", "tool.complete"):
        return None
    call_id = payload.get("toolCallId")
    name = payload.get("name")
    if not isinstance(call_id, str) or not isinstance(name, str):
        return None
    call_id, name = call_id.strip(), name.strip()
    if not 0 < len(call_id) <= 256 or not 0 < len(name) <= 128:
        return None
    return {
        "phase": "start" if event == "tool.start" else "end",
        "scope": scope,
        "callId": call_id,
        "name": name,
    }


def _profile_terminal_state(payload: dict[str, Any]) -> str:
    """The gateway emits interrupted turns as final + aborted, with partial text."""
    if payload.get("aborted") is True or payload.get("state") == "aborted":
        return "aborted"
    if payload.get("failed") is True:
        return "error"
    return str(payload.get("state") or "error")


def _check_profile_terminal(payload: dict[str, Any]) -> None:
    state = _profile_terminal_state(payload)
    if state != "final":
        raise ProfileHostError(
            "PROFILE_COLLABORATION_FAILED",
            f"Profile collaboration ended with {state}.",
            terminal_state=state,
        )


def _safe_startup_message(value: str) -> str:
    plain = _ANSI_ESCAPE_RE.sub("", value).strip()
    if "Profile runtime is already active" in plain:
        return (
            "This bot is already running under another Flowly process. "
            "Close that process or restart the bot host, then try again."
        )
    if "No LLM provider available" in plain:
        return "No model provider is configured for this bot. Configure a provider and try again."
    # A traceback may contain local paths, source excerpts, or terminal
    # drawing characters. Never return it across the remote trust boundary.
    if "Traceback" in plain or "╭" in plain or "│" in plain:
        return "The bot runtime could not start. Check the bot host logs and try again."
    final_line = next((line.strip() for line in reversed(plain.splitlines()) if line.strip()), "")
    return final_line[:500] or "The bot runtime could not start."


def _safe_rpc_error_message(value: Any) -> str:
    plain = _ANSI_ESCAPE_RE.sub("", str(value or "")).strip()
    if (
        not plain
        or "Traceback" in plain
        or "\n" in plain
        or re.search(r"(?:^|\s)/(?:Users|home|private|var|tmp|etc)/", plain)
        or re.search(r"[A-Za-z]:\\", plain)
    ):
        return "The bot operation failed inside its isolated runtime."
    return plain[:500]


def _clean_attention(result: Any) -> dict[str, dict[str, Any]]:
    """Keep only well-formed, owner-visible waits from ``sessions.attention``."""
    sessions = result.get("sessions") if isinstance(result, dict) else None
    if not isinstance(sessions, dict):
        return {}
    clean: dict[str, dict[str, Any]] = {}
    for key, wait in sessions.items():
        if len(clean) >= _ATTENTION_MAX_SESSIONS:
            break
        # The same conversations ``sessions.list`` shows through the host: a
        # client can open what it is told needs the owner. Host-only
        # orchestration turns are answered by the host itself.
        if (not isinstance(key, str) or not key.startswith(REMOTE_SESSION_PREFIXES)
                or is_internal_profile_session(key)):
            continue
        if not isinstance(wait, dict) or wait.get("kind") not in _ATTENTION_KINDS:
            continue
        since, count = wait.get("since"), wait.get("count")
        subject = clean_subject(wait.get("subject"))
        clean[key] = {
            "kind": wait["kind"],
            "since": since if isinstance(since, int) and not isinstance(since, bool) and since >= 0 else 0,
            "count": count if isinstance(count, int) and not isinstance(count, bool) and count > 0 else 1,
            **({"subject": subject} if subject else {}),
        }
    return clean


def _lease_listening(lease: dict[str, Any]) -> bool:
    """The lease names where the bot listens. A bot coming back writes its
    new instance first and its port and token a moment later: attaching in
    between was refused as "an older Flowly Desktop runtime" and the host
    stopped the bot it was waiting for."""
    try:
        port = int(lease.get("port") or 0)
    except (TypeError, ValueError):
        return False
    return 1 <= port <= 65_535 and len(str(lease.get("authToken") or "")) >= 32


@dataclass(slots=True)
class _Runtime:
    profile: str
    process: asyncio.subprocess.Process | None
    session: aiohttp.ClientSession
    ws: aiohttp.ClientWebSocketResponse
    instance_id: str
    capabilities: frozenset[str] = frozenset()
    owned: bool = True
    state: str = "connected"
    active_runs: set[str] = field(default_factory=set)
    last_used_at: float = field(default_factory=time.time)
    pending: dict[str, asyncio.Future[Any]] = field(default_factory=dict)
    reader_task: asyncio.Task[None] | None = None
    stdout_task: asyncio.Task[None] | None = None
    stderr_task: asyncio.Task[None] | None = None
    voice_parent_key: str = field(default='', repr=False)
    event_authority: Any = field(default=None, repr=False)
    # What this bot's conversations wait on from the owner, as last read from
    # the runtime's ``sessions.attention``; see ``_refresh_attention``.
    attention: dict[str, Any] = field(default_factory=dict)
    attention_task: asyncio.Task[None] | None = None
    attention_dirty: bool = False


#: Further pages read to fill one remote `sessions.list` page past internal rows.
_SESSIONS_FILL_ROUNDS = 8


def _remote_sessions(sessions: list) -> list:
    """The conversations a remote client may open: no internal collaboration."""
    return [
        session
        for session in sessions
        if isinstance(session, dict)
        and isinstance(session.get("key"), str)
        and session["key"].startswith(REMOTE_SESSION_PREFIXES)
        and not is_internal_profile_session(session["key"])
    ]


def _exchange_sessions(profile: str) -> Any:
    """An agent's chats' store, from the host (flowly/session/exchanges.py)."""
    from flowly.profile import describe_profile, get_flowly_home
    from flowly.session.manager import SessionManager

    home = get_flowly_home() if profile == "default" else describe_profile(profile).path
    return SessionManager(home / "workspace", sessions_dir=home / "sessions")


def _exchange_chat(profile: str, source_key: str | None) -> tuple[Any, str] | None:
    """The chat an agent's row of an exchange goes in, as the server's ``exchangeChat``:
    a named agent's one chat; for the main agent the chat it wrote from, else its latest."""
    from flowly.agent_home import HOME_SESSION
    from flowly.session.exchanges import latest_web_chat, pair_id_of

    sessions = _exchange_sessions(profile)
    if profile != "default":
        return sessions, HOME_SESSION
    if source_key and source_key.startswith("web:") and pair_id_of(source_key) is None:
        return sessions, source_key
    latest = latest_web_chat(sessions)
    return (sessions, latest) if latest else None


# ── workflows: what the host gives the service ──────────────────────

#: A named agent's runtime advertises this when it answers
#: ``runtime.workflow.deliver`` (flowly/cli/gateway_cmd.py).
WORKFLOW_DELIVER_CAPABILITY = "workflow-deliver-v1"
_WORKFLOW_DELIVER = "runtime.workflow.deliver"
_WORKFLOW_DELIVER_TIMEOUT_SECONDS = 60.0
_WORKFLOW_GENERATE = "runtime.workflow.generate"
_NOTICE_TITLE_FALLBACK = "Workflow"
# A step's conversation on disk: ``desktop:profile-flow:<runId>:<nodeId>``, a run id being plain hex.
_SESSION_INDEX = "session_index.sqlite"
_FLOW_SESSION_FILE = re.compile(r"desktop_profile-flow_(?P<run>[0-9a-f]{32})_(?P<node>[A-Za-z0-9_-]+?)(?:\.full)?\.jsonl")


def _a_phone_is_registered() -> bool:
    """Whether any phone takes this computer's notifications."""
    from flowly.push.relay_push import get_push_registry

    return bool(get_push_registry().list())


def _forget_flow_sessions(run_ids: Callable[[], set[str]]) -> None:
    """Delete the conversations of workflow steps whose run is no more.

    Each step's turn leaves one in its agent's home, with whatever the step
    read: a mail, a file. ``run_ids`` is asked only after a home's files were
    listed, so a run that starts meanwhile keeps its own. Blocking; called off
    the loop.
    """
    from flowly.session.indexer import SessionIndexer
    from flowly.session.manager import SessionManager

    for profile in list_profiles():
        home = _profile_home(profile.name)
        folder = home / "sessions" if home is not None else None
        if folder is None or not folder.is_dir():
            continue
        kept = [match for entry in os.scandir(folder) if (match := _FLOW_SESSION_FILE.fullmatch(entry.name))]
        if not kept:
            continue
        held = run_ids()
        gone = {f"desktop:profile-flow:{match['run']}:{match['node']}" for match in kept if match["run"] not in held}
        if not gone:
            continue
        sessions = SessionManager(home / "workspace", sessions_dir=folder)
        index = home / _SESSION_INDEX
        # What was said there is not found by a search either.
        indexer = SessionIndexer(index) if index.exists() else None
        sessions._indexer = indexer
        try:
            for key in gone:
                try:
                    sessions.delete(key)
                except Exception as exc:  # noqa: BLE001 - the next pass tries it again
                    logger.warning("A workflow step's old conversation of {} was not deleted: {}", profile.name, exc)
        finally:
            if indexer is not None:
                indexer.close()


def _owner_zone_name() -> str:
    """The owner's time zone by its IANA name: the one they set for their agent, else this computer's."""
    from flowly.agenda.store import get_agenda_store
    from flowly.cron.timezone import host_timezone_metadata, schedule_timezone

    name = get_agenda_store().settings().get("timezone")
    if isinstance(name, str) and name.strip():
        try:
            schedule_timezone(name.strip())
            return name.strip()
        except ValueError:
            pass
    return host_timezone_metadata().get("id") or ""


def workflow_notice(kind: str, run: Any, wait: Any, flow_name: str) -> Any:
    """The phone notification for a run that waits on the owner or failed.

    ``data`` carries ``workflowId``, ``runId`` and, for a wait, ``waitId``:
    all a phone needs to open the run and answer the wait. Of a mail the
    owner is asked about it says who it goes to and what about, never its
    text: a lock screen is read by whoever holds the phone.
    """
    from flowly.push.notifications import Notice, event_key
    from flowly.workflows.runners.send import mail_line

    data = {"workflowId": run.workflow_id, "runId": run.id}
    if wait is not None:
        data["waitId"] = wait.id
        body = mail_line(wait.question) or wait.question.strip() or "A step is waiting for you."
        key = event_key("workflow", run.id, wait.id)
        if kind == "reminder":
            key = event_key("workflow", run.id, wait.id, "reminder")
            body = f"Still waiting for you: {body}"
    elif kind == "failed":
        key = event_key("workflow", run.id, "failed")
        reason = run.error.strip()
        body = f"Failed: {reason}" if reason else "Failed."
    else:
        key = event_key("workflow", run.id, kind)
        body = "Needs you. Open Flowly to see it."
    return Notice(kind="workflow", key=key, title=flow_name.strip() or _NOTICE_TITLE_FALLBACK, body=body, data=data)


def _host_config_path() -> Path:
    from flowly.config.loader import get_config_path

    return get_config_path()


def _read_config(path: Path) -> Any:
    """``path`` read as a ``Config`` (defaults when there is no file), or None when it is unreadable.

    Read without ``load_config``'s self-healing: this host reads other agents'
    files and must never move or rewrite them.
    """
    from flowly.config.loader import convert_keys
    from flowly.config.schema import Config

    if not path.exists():
        return Config()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    try:
        return Config.model_validate(convert_keys(data))
    except ValueError:
        return None


def _profile_home(name: str) -> Path | None:
    """The folder an agent's config and secrets are in, or None when it is gone."""
    try:
        return _host_config_path().parent if name == "default" else describe_profile(name).path
    except (FileNotFoundError, ValueError):
        return None


def _profile_config(name: str) -> Any:
    try:
        path = _host_config_path() if name == "default" else describe_profile(name).path / "config.json"
    except (FileNotFoundError, ValueError):
        return None
    return _read_config(path)


def _workflows_switch_on() -> bool:
    from flowly.workflows import enabled

    config = _read_config(_host_config_path())
    return config is not None and enabled(config)


def _save_switch(path: tuple[str, ...], value: bool) -> None:
    """Write one switch into the host's config.json, as code sessions save theirs.

    A config.json that cannot be read is left as it is (the call is refused):
    writing the switch alone would throw away everything else in it.
    """
    from flowly.config.transaction import ConfigSnapshot
    from flowly.integrations.config_io import _atomic_write_json, _load_raw_or_empty

    file = _host_config_path()
    raw = _load_raw_or_empty(file)
    if not isinstance(raw, ConfigSnapshot):
        raise ValueError(f"{file} could not be read; it was left as it is.")
    section = raw
    for name in path[:-1]:
        if not isinstance(section.get(name), dict):
            section[name] = {}
        section = section[name]
    section[path[-1]] = value
    _atomic_write_json(file, raw)


def _save_workflows_switch(value: bool) -> None:
    _save_switch(("workflows", "enabled"), value)


_free_talk_read: tuple[tuple[str, int, int], bool] | None = None


def _free_talk_switch_on() -> bool:
    """``groups.freeTalk.enabled``, read again only when config.json changed:
    every update of a talking group asks."""
    global _free_talk_read
    path = _host_config_path()
    try:
        info = path.stat()
        seen = (str(path), info.st_mtime_ns, info.st_size)
    except OSError:
        return False
    if _free_talk_read is None or _free_talk_read[0] != seen:
        config = _read_config(path)
        _free_talk_read = (seen, config is not None and config.groups.free_talk.enabled is True)
    return _free_talk_read[1]


def _channel_enabled(config: Any, channel: str) -> bool:
    """Whether ``config`` turns ``channel`` on (what a named agent's channels start from)."""
    channels = config.channels
    if channel == "web":
        return bool(channels.flowly_server.enabled or channels.web.enabled)
    if channel not in type(channels).model_fields:
        return False
    return getattr(getattr(channels, channel), "enabled", False) is True


def _code_refusal(config: Any) -> str:
    """Why code sessions cannot run for an agent with ``config``, or ""."""
    from flowly.code_sessions import enabled as code_sessions_on
    from flowly.code_sessions.availability import platform_reason

    if config is None:
        return "its settings could not be read."
    if not code_sessions_on(config):
        return "turn them on in the agent's Access page."
    reason = platform_reason()
    if reason == "cloud":
        return "they do not run on a cloud computer."
    if reason == "windows":
        return "they do not run on Windows yet."
    return ""


def _folder_refusal(profile: str, folder: str) -> str:
    """Why a code session may not work in ``folder`` (the code sessions' own rule), or ""."""
    from flowly.code_sessions.folders import FolderRefused, resolve_folder

    try:
        resolve_folder(folder)
    except FolderRefused as exc:
        return exc.reason
    except OSError:
        return "The folder cannot be opened."
    return ""


def _file_refusal(profile: str, config: Any, path: str, action: str) -> str:
    """Why ``profile``'s file step may not ``action`` ``path`` (``flowly.workflows.file_rules``), or "".

    Judged as that agent's own gateway judges it when the step runs: its home,
    its workspace and its file rules, with the path's links followed as they
    are now. The step is judged again when it runs.
    """
    from flowly.profile import default_home
    from flowly.workflows.file_rules import FileScope, refusal

    if config is None:
        return "the agent's settings could not be read."
    try:
        home = describe_profile(profile).path
    except (FileNotFoundError, ValueError):
        return "this agent no longer exists."
    scope = FileScope(
        workspace=config.workspace_path, flowly_home=home, flowly_root=default_home(), profile=profile,
    )
    try:
        real = Path(os.path.realpath(path))
    except (OSError, ValueError):
        return "the path cannot be read."
    return refusal(real, action, scope)


def _prompt_threat(text: str) -> str:
    """The name of the first injection signal in ``text`` (the scheduler's scan), or ""."""
    from flowly.cron.guard import _find_threats

    findings = _find_threats(text)
    return findings[0].replace("_", " ") if findings else ""


def _files_sentence(files: list[str]) -> str:
    names = ", ".join(Path(path).name for path in files[:3])
    more = f" and {len(files) - 3} more" if len(files) > 3 else ""
    return f"Files from a workflow: {names}{more}."


class ProfileHost:
    """Own and proxy named profile gateways for authenticated clients."""

    TASK_GOAL_POLL_SECONDS = 1.0
    # Workflows are served once the owning gateway hands over its scheduler
    # (``enable_workflows``); until then this host neither serves nor
    # advertises them.
    _workflows: WorkflowService | None = None
    _channel_running: Callable[[str], bool] | None = None
    _workflow_sources: HostSources | None = None

    def __init__(
        self,
        on_event: ProfileEventCallback | None = None,
        on_room_event: ProfileRoomEventCallback | None = None,
        primary_rpc: PrimaryRpcCallback | None = None,
        primary_event_lease: PrimaryEventLeaseCallback | None = None,
        autostart: bool = False,
        on_workflow_event: ProfileWorkflowEventCallback | None = None,
    ):
        self.host_id = get_or_create_profile_host_id()
        # Whether this host keeps the owner's agents running: it starts them
        # when it comes up and brings back any that stop on their own, unless
        # Flowly Desktop currently claims them (``profiles.manager.claim``).
        self._autostart = autostart
        self._keeper_task: asyncio.Task[None] | None = None
        self._manager_claim_until = 0.0
        # name -> (reason last reported, monotonic time of the next try, delay)
        self._keeper_failures: dict[str, tuple[str, float, float]] = {}
        self._event_subscribers: dict[str, ProfileEventCallback] = {}
        if on_event is not None:
            self._event_subscribers["owner"] = on_event
        self._primary_rpc = primary_rpc
        self._primary_event_lease = primary_event_lease
        self._default_event_leases: set[str] = set()
        self._runtimes: dict[str, _Runtime] = {}
        self._starting: dict[str, asyncio.Task[_Runtime]] = {}
        self._closing: dict[str, asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._delete_confirmations: dict[str, tuple[str, float]] = {}
        self._broker_waiters: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}
        self._interactive_task_sessions: dict[tuple[str, str], str] = {}
        self._terminal_events: dict[tuple[str, str], dict[str, Any]] = {}
        # Conversations the roster already heard begin a turn (see
        # ``_roster_turn``); insertion-ordered, so the oldest go first.
        self._roster_turns: dict[tuple[str, str], None] = {}
        self._broker_target_locks: dict[str, asyncio.Lock] = {}
        self._profile_message_requests: dict[
            tuple[str, str], tuple[str, str, asyncio.Task[Any]]
        ] = {}
        self._task_target_locks: dict[str, asyncio.Lock] = {}
        self._voice_task_locks: WeakValueDictionary[tuple[str, str], asyncio.Lock] = WeakValueDictionary()
        self._shared_service_locks: dict[str, asyncio.Lock] = {}
        self._broker_sessions: dict[tuple[str, str], str] = {}
        # Private, bounded audit state for hidden Board worker turns.  These
        # events never enter public profile streams or session lists; the
        # primary Board may query a sanitized projection by opaque run id.
        self._task_audits: dict[tuple[str, str], dict[str, Any]] = {}
        self._task_audit_sessions: dict[tuple[str, str], dict[str, Any]] = {}
        self._background_tasks: set[asyncio.Task[Any]] = set()
        self._closed = False
        self._manager_instance = str(uuid.uuid4())
        # Room updates fan out to every attached transport. The constructor
        # slot stays as the owning gateway's subscription so nothing has to
        # register itself twice; other transports add their own.
        self._room_event_subscribers: dict[str, ProfileRoomEventCallback] = {}
        if on_room_event is not None:
            self._room_event_subscribers["owner"] = on_room_event
        # Workflow updates fan out the same way, to every attached transport.
        self._workflow_event_subscribers: dict[str, ProfileWorkflowEventCallback] = {}
        if on_workflow_event is not None:
            self._workflow_event_subscribers["owner"] = on_workflow_event
        from flowly.profile_rooms import ProfileRoomService

        self._rooms = ProfileRoomService(
            target_rpc=self._target_rpc,
            target_prepare=self._prepare_room_member,
            profile_directory=lambda: [profile.name for profile in list_profiles()],
            # The names their owner reads, so a group's members address each
            # other the way the person watching them does.
            profile_labels=profile_display_names,
            on_event=self._emit_room,
            target_is_running=lambda name: self._runtime_is_open(
                self._runtimes.get(name)
            ),
            free_talk_on=_free_talk_switch_on,
            save_free_talk=lambda value: _save_switch(("groups", "freeTalk", "enabled"), value),
        )

    def collaboration_binding(
        self,
        source: str,
        session_key: str,
        run_id: str,
        *,
        correlation_id: str | None = None,
        hop: int = 0,
        turn_origin: str = "user",
    ):
        """Mint host authority without relying on the originating application."""
        from flowly.profile_collaboration import ProfileRunBinding

        if self._closed:
            raise ProfileHostError("PROFILE_HOST_UNAVAILABLE", "The agent host is stopping.")
        directory = tuple(profile.name for profile in list_profiles())
        if source not in directory:
            raise ProfileHostError("PROFILE_SOURCE_INVALID", "The source profile is not on this host.")
        return ProfileRunBinding(
            client_id="", session_key=session_key, current_profile=source,
            available_profiles=directory, correlation_id=correlation_id or run_id,
            hop=hop, turn_origin=turn_origin, run_id=run_id, broker=self._broker,
        )

    @property
    def workflows(self) -> WorkflowService | None:
        """This host's workflow service, once the gateway has enabled it."""
        return self._workflows

    def enable_workflows(
        self,
        *,
        cron: Any,
        channel_running: Callable[[str], bool] | None = None,
        local_hook_url: Callable[[str], str] | None = None,
        public_hook_url: Callable[[str], str | None] | None = None,
        public_hooks: Callable[[], bool] | None = None,
        store_path: Path | None = None,
    ) -> WorkflowService:
        """Serve workflows from this host, with the host's own scheduler.

        ``cron`` is the primary gateway's ``CronService`` (a flow's schedule
        triggers are jobs there). ``channel_running(name)`` says whether the
        main agent's channel adapter of that name is running; a named
        agent's channels are read from its config. ``local_hook_url`` and
        ``public_hook_url`` make a start's web address from its token, on this
        gateway and on the Flowly server; ``public_hooks`` says whether the
        server has one now. The store is the host
        home's ``workflows/workflows.sqlite3``, beside the groups' store.
        Whether the feature is on is the host config's ``workflows.enabled``,
        read on every call. Called once; a second call returns the service.
        """
        if self._workflows is not None:
            return self._workflows
        if self._closed:
            raise ProfileHostError("HOST_STOPPED", "The profile host is shutting down.")
        from flowly.profile import default_home
        from flowly.workflows.host_sources import HostSources

        self._channel_running = channel_running
        sources = HostSources(
            profiles=lambda: [profile.name for profile in list_profiles()],
            config_of=_profile_config,
            channel_enabled=_channel_enabled,
            channel_running=channel_running,
            local_hook_url=local_hook_url,
            public_hook_url=public_hook_url,
            public_hooks=public_hooks,
        )
        self._workflows = WorkflowService(
            target_rpc=self._target_rpc,
            profile_directory=lambda: [profile.name for profile in list_profiles()],
            on_event=self._emit_workflow,
            store_path=store_path or (default_home() / "workflows" / "workflows.sqlite3"),
            cron=cron,
            deliver=self._deliver_workflow_message,
            notify=self._notify_workflow,
            is_enabled=_workflows_switch_on,
            set_enabled=_save_workflows_switch,
            check_env=self._workflow_check_env,
            generate=self._workflow_media_call,
            prepare=self._prepare_room_member,
            sources=sources.all,
            list_sources=sources.listing,
            hook_address=sources.hook_address,
            owner_zone=_owner_zone_name,
            forget_sessions=_forget_flow_sessions,
        )
        sources.bind(self._workflows)
        self._workflow_sources = sources
        return self._workflows

    @property
    def workflow_hooks(self) -> WebhookSource | None:
        """What answers a request to a flow's web address, once workflows are served."""
        return self._workflow_sources.hooks if self._workflow_sources is not None else None

    async def offer_workflow_message(self, profile: str, message: Any) -> bool:
        """A message in ``profile``'s channel, for the flows that start from it; True when one took it.

        A named agent's comes only from the socket this host opened to it, and
        the profile is that connection's, never one the frame names.
        """
        if self._closed or self._workflow_sources is None:
            return False
        return await self._workflow_sources.messages.offer(profile, message)

    async def _handle_workflow_message(self, source: _Runtime, frame: dict[str, Any]) -> None:
        """A named agent's message, read from this host's own connection to it, answered on that connection.

        An agent that asks (the frame has an ``id``) hears whether a flow took
        the message; one that does not ask is not answered.
        """
        try:
            taken = await self.offer_workflow_message(source.profile, frame.get("message"))
        except Exception as exc:
            logger.warning("[Workflows] A message of {} was not heard: {}", source.profile, type(exc).__name__)
            taken = False
        request_id = frame.get("id")
        if not isinstance(request_id, str) or not request_id:
            return
        try:
            if not source.ws.closed:
                await source.ws.send_json({"type": "workflow_result", "id": request_id, "result": {"taken": taken}})
        except Exception:
            logger.debug("Workflow message result could not return to {}", source.profile)

    def start_workflows(self) -> None:
        """Resume the runs and bring the schedules in step, in the background (the gateway is serving)."""
        service = self._workflows
        if service is None or self._closed:
            return
        self._spawn_background(service.start(), name="workflows-start")

    def capabilities(self) -> dict[str, Any]:
        room_capabilities = self._rooms.capabilities()
        workflows = self._workflows
        events = ["profile.event", "profile.room"]
        workflow_methods: list[str] = []
        if workflows is not None:
            events.append(WORKFLOW_EVENT)
            workflow_methods = list(workflows.methods)
        capabilities = {
            "version": 2,
            "identityGuardVersion": 1,
            "workOutputVersion": 1,
            "goalBindingVersion": 1,
            "hostId": self.host_id,
            "methods": [
                "profiles.capabilities",
                "profiles.list",
                "profiles.create",
                "profiles.settings",
                "profiles.configure",
                "profiles.delete.prepare",
                "profiles.delete.commit",
                "profiles.statuses",
                "profiles.connect",
                "profiles.stop",
                "profiles.manager.claim",
                "profiles.rpc",
                "profiles.cron.notify",
                "profiles.agenda.notify",
                *self._rooms.methods,
                *workflow_methods,
            ],
            "profileRpcMethods": sorted(PROFILE_RPC_TIMEOUTS),
            "rpcIdentityGuard": True,
            # profiles.rpc {ifRunning: true}: read an agent only while it is
            # up, never start it (PROFILE_NOT_RUNNING otherwise).
            "rpcIfRunning": True,
            "events": events,
            "storageMode": "profile-local",
            "processIsolation": "per-profile-gateway",
            "defaultProfileRpc": "direct",
            "wrappedDefaultProfileRpc": True,
            # Every agent may run at once; the only bound is how many exist.
            "maxConcurrentRuntimes": MAX_NAMED_PROFILES,
            "maxNamedProfiles": MAX_NAMED_PROFILES,
            "profileReadiness": True,
            # profiles.create takes a ``template`` (1); every agent answers
            # ``agent.template.contents`` / ``.export`` for the share button (2).
            "templates": {"version": 2},
            "profileMessaging": {"authority": "gateway", "version": 1},
            "credentialPolicies": {
                "namedProfile": "isolated",
                "supported": ["isolated"],
                "sharedCredentialBroker": False,
            },
            # An agent runs until its owner stops it: it is never stopped for
            # being idle or to make room, and an owner's stop survives restarts
            # (only profiles.connect starts a stopped agent again). Agents run
            # alongside this host and stop with it.
            "runtimePolicy": {
                "strategy": "always-on",
                "queuesWhileBusy": True,
                "idleEviction": False,
                "autostart": self._autostart,
                "managerClaim": True,
                "stickyStop": True,
            },
            "roomModes": room_capabilities["modes"],
            "roomLimits": {
                "maxMembers": room_capabilities["maxMembers"],
                "councilRounds": room_capabilities["councilRounds"],
                "councilTurns": room_capabilities["councilTurns"],
            },
            "roomStorage": {
                "engine": room_capabilities["storage"],
                "legacyMigration": room_capabilities["legacyJsonMigration"],
            },
            "roomPrewarm": True,
            # A message sent with ``messageId`` is taken once, however often it is sent.
            "roomMessageIds": room_capabilities["messageIds"],
            **({"roomFreeTalk": free_talk} if (free_talk := self._rooms.free_talk_capability()) else {}),
            "profileFeatures": [
                "isolated-workspace",
                "isolated-memory",
                "isolated-sessions",
                "isolated-skills",
                "isolated-credentials",
                "isolated-routines",
                "shared-board",
                "shared-artifacts",
                "profile-messaging",
                "access-policy",
            ],
        }
        if workflows is not None:
            # Only a host that serves workflows says so; an older Desktop
            # ignores the key, a newer one reads ``events``.
            capabilities["workflows"] = {
                **workflows.capabilities(),
                "timeoutsMs": dict(PROFILE_WORKFLOW_TIMEOUTS),
            }
        return capabilities

    def subscribe_events(self, callback: ProfileEventCallback) -> str:
        """Register an isolated event consumer and return its opaque lease id."""
        token = secrets.token_urlsafe(18)
        self._event_subscribers[token] = callback
        return token

    def unsubscribe_events(self, token: str) -> None:
        self._event_subscribers.pop(token, None)

    def subscribe_room_events(self, callback: ProfileRoomEventCallback) -> str:
        """Register a transport that carries group updates, by lease id.

        Groups are watched from more than one place at once — a desktop on
        the gateway socket, a phone on the relay — so every attached
        transport gets its own subscription rather than competing for one.
        """
        token = secrets.token_urlsafe(18)
        self._room_event_subscribers[token] = callback
        return token

    def unsubscribe_room_events(self, token: str) -> None:
        self._room_event_subscribers.pop(token, None)

    def subscribe_workflow_events(self, callback: ProfileWorkflowEventCallback) -> str:
        """Register a transport that carries ``profile.workflow``, by lease id.

        Like groups, workflows are watched from more than one place at once
        (Desktop on the gateway socket, a phone on the relay), so every
        transport subscribes for itself.
        """
        token = secrets.token_urlsafe(18)
        self._workflow_event_subscribers[token] = callback
        return token

    def unsubscribe_workflow_events(self, token: str) -> None:
        self._workflow_event_subscribers.pop(token, None)

    def retain_default_events(self, owner: str) -> None:
        """Keep the private primary-profile event sink alive for one consumer.

        ``owner`` is assigned by the authenticated transport (never by request
        params). A set, rather than a counter, makes reconnect/disconnect cleanup
        idempotent and prevents an imbalanced release from silencing another
        device's stream.
        """
        if not owner or owner in self._default_event_leases:
            return
        was_empty = not self._default_event_leases
        self._default_event_leases.add(owner)
        if was_empty and self._primary_event_lease is not None:
            self._primary_event_lease(True)

    def release_default_events(self, owner: str) -> None:
        if owner not in self._default_event_leases:
            return
        self._default_event_leases.discard(owner)
        if not self._default_event_leases and self._primary_event_lease is not None:
            self._primary_event_lease(False)

    async def dispatch(self, method: str, params: Any) -> Any:
        """Serve one public profile-host operation from either transport."""
        if not isinstance(params, dict):
            raise ProfileHostError(
                "INVALID_PARAMS", "Profile request parameters must be an object."
            )
        if method == "profiles.capabilities":
            return self.capabilities()
        if method == "profiles.list":
            return await self.list()
        if method == "profiles.create":
            return await self.create(params)
        if method == "profiles.settings":
            return await self.settings(_required_string(params, "name").strip())
        if method == "profiles.configure":
            return await self.configure(params)
        if method == "profiles.delete.prepare":
            return await self.prepare_delete(_required_string(params, "name").strip())
        if method == "profiles.delete.commit":
            confirmation = params.get("confirmation")
            if not isinstance(confirmation, str):
                raise ProfileHostError(
                    "INVALID_PARAMS", "Bot deletion confirmation must be a string."
                )
            return await self.commit_delete(
                _required_string(params, "name").strip(), confirmation
            )
        if method == "profiles.statuses":
            return await self.statuses()
        if method == "profiles.connect":
            # ``explicit: false`` is an app opening something of the agent (its
            # chat), not the owner pressing Start: it must not undo their stop.
            return await self.connect(
                _required_string(params, "name").strip(),
                explicit=params.get("explicit") is not False,
            )
        if method == "profiles.manager.claim":
            return self.claim_management(params.get("ttlMs") if isinstance(params, dict) else None)
        if method == "profiles.stop":
            return await self.stop(_required_string(params, "name").strip(), by_user=True)
        if method == "profiles.agenda.notify":
            from flowly.push.profile_agenda_push import notify_profile_agenda

            return await notify_profile_agenda(
                self.host_id,
                _required_string(params, "name").strip(),
                _required_string(params, "itemId"),
            )
        if method == "profiles.cron.notify":
            from flowly.push.profile_cron_push import notify_profile_cron

            return await notify_profile_cron(
                self.host_id,
                _required_string(params, "name").strip(),
                _required_string(params, "jobId"),
                _required_string(params, "runId"),
            )
        if method == "profiles.rpc":
            if_running = params.get("ifRunning", False)
            if not isinstance(if_running, bool):
                raise ProfileHostError("INVALID_PARAMS", "ifRunning must be true or false.")
            return await self.rpc(
                _required_string(params, "name").strip(),
                params.get("method"),
                params.get("params"),
                params.get("timeoutMs"),
                expected_host_id=params.get("expectedHostId"),
                expected_bot_id=params.get("expectedBotId"),
                if_running=if_running,
            )
        if method in self._rooms.methods:
            if params.get("expectedHostId") not in (None, self.host_id):
                # Written for a group on another computer, which may have one
                # of the same id here (a copied home). Checked before anything
                # is done: a message may start a paid run.
                raise ProfileHostError("ROOM_NOT_FOUND", "This group is on another computer.")
            result = await self._rooms.dispatch(method, params)
            return {"hostId": self.host_id, **result}
        if method in WORKFLOW_METHODS:
            return await self._dispatch_workflow(method, params)
        raise ProfileHostError(
            "METHOD_NOT_ALLOWED", "This profile-host operation is not available."
        )

    async def _dispatch_workflow(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """One ``profiles.workflows.*`` call from an app, answered with this host's id."""
        from flowly.live_voice.authority import current_request_owner

        service = self._workflows
        if service is None:
            raise ProfileHostError("METHOD_NOT_ALLOWED", "This profile-host operation is not available.")
        owner = current_request_owner()
        if owner is not None and owner.uid is not None:
            # Flows run steps, send messages and start code sessions on this
            # computer on its owner's word: an account given voice or chat
            # access does not reach them.
            raise ProfileHostError("NOT_ALLOWED", "Only this computer's owner manages its workflows.")
        return {"hostId": self.host_id, **await service.dispatch(method, params)}

    async def list(self) -> dict[str, Any]:
        return {
            "hostId": self.host_id,
            "profiles": [_public_profile(profile.name) for profile in list_profiles()],
        }

    async def statuses(self) -> dict[str, Any]:
        return {
            "hostId": self.host_id,
            "statuses": [self.status(profile.name) for profile in list_profiles()],
        }

    def status(self, name: str) -> dict[str, Any]:
        _validate_profile_selector(name)
        bot_id = str(_public_profile(name).get("botId") or "")
        if name == "default":
            return {
                "profile": name,
                "botId": bot_id,
                "state": "connected",
                "owned": False,
                "activeRuns": 0,
            }
        runtime = self._runtimes.get(name)
        if runtime is None:
            if name in self._closing:
                return {
                    "profile": name,
                    "botId": bot_id,
                    "state": "stopping",
                    "owned": True,
                    "activeRuns": 0,
                }
            profile = describe_profile(name)
            external = reconcile_runtime_lease(profile.path, profile_name=name)
            if external:
                return {
                    "profile": name,
                    "botId": bot_id,
                    "state": "external",
                    "owned": False,
                    "activeRuns": 0,
                }
            return {
                "profile": name,
                "botId": bot_id,
                "state": "starting" if name in self._starting else "stopped",
                "owned": True,
                "activeRuns": 0,
            }
        return {
            "profile": name,
            "botId": bot_id,
            "state": runtime.state,
            "owned": runtime.owned,
            "activeRuns": len(runtime.active_runs),
            "lastUsedAt": int(runtime.last_used_at * 1000),
            **({"needsInput": urgent} if (urgent := most_urgent(runtime.attention)) else {}),
        }

    def has_active_turns(self) -> bool:
        """A named agent is in a turn: a run its runtime reported and has not
        ended, or an internal turn one agent asked of another. Read by the
        cloud machine's power probe (flowly/power/monitor.py)."""
        return bool(self._broker_sessions) or any(
            runtime.active_runs for runtime in list(self._runtimes.values())
        )

    async def create(self, params: dict[str, Any]) -> dict[str, Any]:
        name = _required_string(params, "name").strip()
        validate_profile_name(name)
        credential_policy = _optional_string(
            params, "credentialPolicy", "isolated"
        ).strip()
        if credential_policy != "isolated":
            raise ProfileHostError(
                "CREDENTIAL_POLICY_UNSUPPORTED",
                "Named bots currently require isolated credentials.",
            )
        clone_from = params.get("cloneFrom", "default")
        if clone_from is not None:
            if not isinstance(clone_from, str):
                raise ProfileHostError("INVALID_PARAMS", "cloneFrom must be a bot name or null.")
            clone_from = clone_from.strip()
            _validate_profile_selector(clone_from)
        template = _create_template(params)
        # What the owner typed in the form wins; the template fills the rest.
        made = template["recipe"]["profile"] if template else {}
        soul = _required_string(params, "soul") if "soul" in params else (made.get("soul") or None)
        try:
            create_profile(
                name,
                clone_from=clone_from,
                clone_all=False,
                display_name=_optional_string(params, "displayName").strip() or made.get("displayName", ""),
                description=_optional_string(params, "description").strip() or made.get("description", ""),
                local_runtime=True,
                provider=_required_string(params, "provider").strip() if "provider" in params else None,
                model=_required_string(params, "model").strip() if "model" in params else None,
                soul=soul,
                mark_text=_optional_string(params, "markText"),
                mark_tone=_optional_string(params, "markTone") or made.get("markTone", ""),
                mark_seed=params.get("markSeed"),
                mark_shape=_optional_string(params, "markShape") or made.get("markShape", ""),
                populate=_template_populate(template),
            )
        except ProfileLimitError as exc:
            raise ProfileHostError("PROFILE_LIMIT", str(exc)) from exc
        profile = _public_profile(name)
        settings = _public_settings(name)
        provider = str(settings.get("provider") or "").strip()
        readiness = (
            {
                "runnable": False,
                "authStatus": "login-required",
                "needsLogin": True,
                "missingCapabilities": ["provider-auth"],
                "credentialPolicy": credential_policy,
            }
            if provider == "xai_oauth"
            else {
                # API-key and account-backed providers are resolved by the
                # runtime because their cascade may span config, environment
                # and account state. Do not claim a credential was verified
                # when creation intentionally performs no provider calls.
                "runnable": None,
                "authStatus": "runtime-check-required",
                "needsLogin": False,
                "missingCapabilities": [],
                "credentialPolicy": credential_policy,
            }
        )
        await self._emit(name, "directory", {"action": "created", "profile": profile})
        return {"ok": True, "profile": profile, "readiness": readiness}

    async def settings(self, name: str) -> dict[str, Any]:
        _validate_profile_selector(name)
        return {"settings": _public_settings(name)}

    async def configure(self, params: dict[str, Any]) -> dict[str, Any]:
        name = _required_string(params, "name").strip()
        _validate_profile_selector(name)
        mutable_fields = {
            "provider", "model", "soul", "reasoningEffort", "serviceTier", "displayName", "description",
            "markText", "markTone", "markShape",
        }
        runtime_fields = ("provider", "model", "soul", "reasoningEffort", "serviceTier")
        if not mutable_fields.intersection(params):
            raise ProfileHostError("INVALID_PARAMS", "No bot settings were provided.")
        for field_name in mutable_fields.intersection(params):
            _required_string(params, field_name)
        if name == "default" and any(field in params for field in runtime_fields):
            raise ProfileHostError(
                "DEFAULT_PROFILE_DIRECT",
                "Change the default profile through the host gateway settings.",
            )
        effort = await _profile_effort(name, params) if (
            "model" in params or "reasoningEffort" in params
        ) else None
        tier = await _profile_service_tier(name, params) if (
            "model" in params or "serviceTier" in params
        ) else None
        if any(field in params for field in runtime_fields):
            runtime = self._runtimes.get(name)
            has_internal_turn = any(profile == name for profile, _session in self._broker_sessions)
            if (runtime and runtime.active_runs) or has_internal_turn:
                raise ProfileHostError(
                    "PROFILE_BUSY",
                    "Finish or stop the active turn before changing this profile's runtime settings.",
                    retryable=True,
                )
            await self.stop(name)
            model = params["model"].strip() if "model" in params else None
            if model is None and "provider" in params:
                model = _model_for_provider(name, params["provider"].strip())
            update_profile_settings(
                name,
                provider=params["provider"].strip() if "provider" in params else None,
                model=model,
                soul=params["soul"] if "soul" in params else None,
                reasoning_effort=effort,
                service_tier=tier,
            )
        if any(
            field in params
            for field in ("displayName", "description", "markText", "markTone", "markSeed", "markShape")
        ):
            update_profile_metadata(
                name,
                display_name=params["displayName"] if "displayName" in params else None,
                description=params["description"] if "description" in params else None,
                mark_text=params["markText"] if "markText" in params else None,
                mark_tone=params["markTone"] if "markTone" in params else None,
                mark_seed=params["markSeed"] if "markSeed" in params else None,
                mark_shape=params["markShape"] if "markShape" in params else None,
            )
        profile = _public_profile(name)
        await self._emit(name, "directory", {"action": "updated", "profile": profile})
        return {"ok": True, "profile": profile, "settings": _public_settings(name)}

    async def prepare_delete(self, name: str) -> dict[str, Any]:
        _validate_profile_selector(name)
        if name == "default":
            raise ProfileHostError("DEFAULT_PROFILE", "The default profile cannot be deleted.")
        profile = _public_profile(name)
        now = time.monotonic()
        for key, (_bot_id, expires_at) in list(self._delete_confirmations.items()):
            if expires_at < now:
                self._delete_confirmations.pop(key, None)
        while len(self._delete_confirmations) >= _DELETE_CONFIRM_MAX:
            self._delete_confirmations.pop(next(iter(self._delete_confirmations)))
        nonce = secrets.token_urlsafe(32)
        self._delete_confirmations[nonce] = (
            str(profile["botId"]),
            now + _DELETE_CONFIRM_TTL_SECONDS,
        )
        return {
            "confirmation": nonce,
            "expiresInSeconds": _DELETE_CONFIRM_TTL_SECONDS,
            "profile": profile,
        }

    async def commit_delete(self, name: str, confirmation: str) -> dict[str, Any]:
        _validate_profile_selector(name)
        expected = self._delete_confirmations.pop(confirmation, None)
        current = _public_profile(name)
        if (
            expected is None
            or expected[1] < time.monotonic()
            or expected[0] != current.get("botId")
        ):
            raise ProfileHostError(
                "DELETE_CONFIRMATION_INVALID",
                "Bot deletion confirmation expired. Review the bot and try again.",
            )
        from flowly.desktop_runtime.authority import ScreenError
        from flowly.desktop_runtime.profile_lifecycle import assert_screen_removable

        try:
            await asyncio.to_thread(assert_screen_removable, describe_profile(name).path)
            await self.stop(name)
            await asyncio.to_thread(delete_profile, name, expected_bot_id=current["botId"])
        except ScreenError as exc:
            raise ProfileHostError(
                exc.code, ("Profile identity changed. Review the profile before trying again."
                           if exc.code == "PROFILE_IDENTITY_CHANGED"
                           else "Stop or recover this profile's screen before deleting the profile."), retryable=True,
            ) from None
        await self._rooms.remove_profile(name)
        await self._emit(name, "directory", {"action": "deleted", "botId": current["botId"]})
        return {"ok": True, "deleted": name, "botId": current["botId"]}

    async def connect(self, name: str, *, explicit: bool = True) -> dict[str, Any]:
        """Make the agent ready. ``explicit`` is the owner's own start, the one
        way an agent they stopped runs again; otherwise a stopped agent stays
        stopped and this raises PROFILE_STOPPED."""
        _validate_profile_selector(name)
        if name == "default":
            if self._primary_rpc is None:
                raise ProfileHostError(
                    "DEFAULT_PROFILE_UNAVAILABLE",
                    "The default profile is not available right now.",
                    retryable=True,
                )
        else:
            await self._ensure_runtime(name, explicit=explicit)
        return {"status": self.status(name)}

    async def _prepare_room_member(self, name: str) -> dict[str, Any]:
        """Ready a group member without overriding its owner's stop."""
        _validate_profile_selector(name)
        if name != "default":
            await self._ensure_runtime(name)
        return {"status": self.status(name)}

    def claim_management(self, ttl_ms: Any) -> dict[str, Any]:
        """Flowly Desktop manages this machine's agents for the next ``ttl_ms``.

        Desktop runs its agents in its own sandbox, so while its claim is
        current this host leaves starting them to it. Desktop renews the claim
        while it is connected; once it lapses (Desktop quit, or lost the
        gateway) this host keeps the agents running itself.
        """
        try:
            ttl = int(ttl_ms)
        except (TypeError, ValueError):
            raise ProfileHostError("INVALID_PARAMS", "ttlMs must be a number of milliseconds.") from None
        ttl = max(_MANAGER_CLAIM_MIN_MS, min(ttl, _MANAGER_CLAIM_MAX_MS))
        self._manager_claim_until = time.monotonic() + ttl / 1000
        return {"ok": True, "ttlMs": ttl}

    def _desktop_manages_agents(self) -> bool:
        return time.monotonic() < self._manager_claim_until

    async def stop(self, name: str, *, by_user: bool = False) -> dict[str, Any]:
        """Stop an agent's runtime.

        ``by_user`` is the owner's own stop: the agent then stays stopped,
        across restarts, until it is started again. A stop Flowly makes for
        its own reasons (before a delete or a change) is not remembered.
        """
        _validate_profile_selector(name)
        await self._rooms.stop_for_profile(name)
        if name == "default":
            return {"ok": True, "status": self.status(name)}
        if name not in self._runtimes:
            profile = describe_profile(name)
            if reconcile_runtime_lease(profile.path, profile_name=name):
                # Attach through the authenticated lease first.  This gives us
                # compare-and-stop semantics instead of signalling an
                # unverified PID from a second manager.
                await self._ensure_runtime(name)
        closing = self._closing.get(name)
        if closing is not None:
            await asyncio.gather(asyncio.shield(closing), return_exceptions=True)
        async with self._lock(name):
            starting = self._starting.get(name)
            if starting:
                starting.cancel()
                await asyncio.gather(starting, return_exceptions=True)
            runtime = self._runtimes.get(name)
            if runtime is not None:
                if runtime.active_runs:
                    raise ProfileHostError(
                        "PROFILE_BUSY",
                        "Finish or stop the active turn before changing this bot.",
                        retryable=True,
                    )
                # Even the process owner can miss a turn started by another
                # authenticated manager.  Ask the runtime itself before every
                # mutation/explicit stop; its active-task registry is the only
                # complete authority across all connected clients.
                await self._request_runtime_stop(runtime)
                self._runtimes.pop(name, None)
                await self._close_runtime(runtime)
                if not runtime.owned:
                    await self._wait_for_runtime_release(name, runtime.instance_id)
            else:
                profile = describe_profile(name)
                if reconcile_runtime_lease(profile.path, profile_name=name):
                    raise ProfileHostError(
                        "PROFILE_RUNTIME_CHANGED",
                        "The bot runtime changed while Flowly was preparing to stop it. Try again.",
                        retryable=True,
                    )
            if by_user:
                # Before the lock is given up: a message that waited for it
                # would start the agent again.
                await asyncio.to_thread(set_profile_stopped_by_user, name, True)
        await self._emit(name, "connection", {"state": "stopped", **({"byUser": True} if by_user else {})})
        return {"ok": True, "status": self.status(name)}

    async def _request_runtime_stop(self, runtime: _Runtime) -> None:
        """Ask the exact runtime to stop itself after an authenticated ACK."""
        if "cooperative-stop-v1" not in runtime.capabilities:
            raise ProfileHostError(
                "PROFILE_RUNTIME_UPGRADE_REQUIRED",
                "Restart this bot with the latest Flowly Desktop before changing it.",
            )
        result = await self._rpc(
            runtime,
            "runtime.stop",
            {"instanceId": runtime.instance_id, "reason": "profile-mutation"},
            15,
        )
        if (
            not isinstance(result, dict)
            or result.get("ok") is not True
            or result.get("stopping") is not True
            or str(result.get("instanceId") or "") != runtime.instance_id
        ):
            raise ProfileHostError(
                "PROFILE_STOP_UNCONFIRMED",
                "The bot did not confirm a safe runtime stop.",
                retryable=True,
            )

    async def _wait_for_runtime_release(self, name: str, instance_id: str) -> None:
        """Wait for the acknowledged process to release its lease, fail closed on replacement."""
        profile = describe_profile(name)
        deadline = asyncio.get_running_loop().time() + 15
        while True:
            lease = reconcile_runtime_lease(profile.path, profile_name=name)
            if lease is None:
                return
            if str(lease.get("instanceId") or "") != instance_id:
                raise ProfileHostError(
                    "PROFILE_RUNTIME_CHANGED",
                    "The bot restarted while Flowly was preparing the change. Try again.",
                    retryable=True,
                )
            if asyncio.get_running_loop().time() >= deadline:
                raise ProfileHostError(
                    "PROFILE_STOP_TIMEOUT",
                    "The bot did not stop in time. Try again.",
                    retryable=True,
                )
            await asyncio.sleep(0.05)

    async def rpc(
        self,
        name: str,
        method: Any,
        params: Any = None,
        timeout_ms: Any = None,
        *,
        expected_host_id: Any = None,
        expected_bot_id: Any = None,
        if_running: bool = False,
    ) -> Any:
        """Run one allowed method on an agent of this host.

        ``if_running`` reads an agent only when it is already up: a stopped
        or not-yet-started agent answers PROFILE_NOT_RUNNING instead of being
        started. What follows agents in the background (a subagent's live
        conversation, renewed every minute or so) must never wake one.
        """
        _validate_profile_selector(name)
        method, safe = validate_profile_rpc(method, params)
        if method == "subagents.unwatch":
            # The agent's runtime knows one watcher for every client of this
            # host: the host's own socket. Releasing it for one client would
            # cut the others; each client's own binding is released by its
            # transport, and the runtime's lease runs out once nobody renews it.
            from flowly.agent.subagent_threads import thread_session_key

            return {"schemaVersion": 1, "ok": True, "watching": False,
                    "threadId": safe["threadId"], "sessionKey": thread_session_key(safe["threadId"])}
        if method in {"subagents.list", "subagents.get"}:
            # The shared runtime socket carries canonical events internally.
            # Each external gateway/relay reader selects its own wire version.
            # Old runtimes ignore the additive parameter and keep legacy events.
            safe["eventVersion"] = 2
        guarded = expected_host_id is not None or expected_bot_id is not None
        if method.startswith(("mcp.", "gmail.", "memory.", "skills.")) and not guarded:
            raise ProfileHostError("INVALID_PARAMS", "This operation requires the selected profile identities.")
        if guarded:
            if not isinstance(expected_host_id, str) or not expected_host_id or not isinstance(expected_bot_id, str) or not expected_bot_id:
                raise ProfileHostError("INVALID_PARAMS", "Both expected profile identities are required.")
            if expected_host_id != self.host_id:
                raise ProfileHostError("PROFILE_IDENTITY_CHANGED", "The selected host identity changed.")
            self._check_rpc_profile_identity(name, expected_bot_id)
            safe['expectedBotId'] = expected_bot_id
        if method == "chat.send":
            directory = [profile.name for profile in list_profiles()]
            mentions = safe.get("profileMentions")
            if not isinstance(mentions, list):
                mentions = []
            safe["profileDirectory"] = directory
            safe["profileMentions"] = [
                item for item in mentions
                if isinstance(item, str) and item in directory and item != name
            ]
            # Identity and authority are assigned by the host, never trusted
            # from a remote renderer/mobile client.
            safe.pop("profileMessageContext", None)
            safe.pop("allowedTools", None)
            safe.pop("disabledTools", None)
            safe["turnOrigin"] = "user"
            # A voice call asking this agent (chat-wire-protocol §7.5): this
            # host knows its calls; the agent's runtime trusts only what it assigns.
            from flowly.live_voice.chat_binding import host_assigned_origin

            try:
                safe.update(host_assigned_origin(safe))
            except ValueError as exc:
                raise ProfileHostError("INVALID_PARAMS", str(exc)) from None
        if method.startswith("artifacts.") and name != "default":
            return await self._profile_artifacts(name, method, safe, bounded_timeout(method, timeout_ms))
        target_options: dict[str, Any] = {"expected_bot_id": expected_bot_id} if guarded else {}
        if if_running:
            target_options["if_running"] = True
        result = await self._target_rpc(
            name, method, safe, bounded_timeout(method, timeout_ms), **target_options
        )
        if expected_bot_id is not None and ensure_profile_bot_id(name).bot_id != expected_bot_id:
            raise ProfileHostError('PROFILE_IDENTITY_CHANGED', 'The selected agent has changed.')
        if method == "config.get" and isinstance(result, dict):
            # Only the settings page's fields leave the agent (PROFILE_CONFIG_FIELDS).
            return {"config": profile_config_view(result.get("config"))}
        if method == "sessions.list" and isinstance(result, dict):
            sessions = result.get("sessions")
            if isinstance(sessions, list):
                rows = _remote_sessions(sessions)
                # A page is cut before this filter, so a page of internal
                # sessions would come back short or empty while older
                # conversations remain. Read on until it is full; the
                # cursor stays the agent's, so no row is skipped or repeated.
                limit, cursor = safe.get("limit"), result.get("next")
                for _ in range(_SESSIONS_FILL_ROUNDS):
                    if not isinstance(limit, int) or len(rows) >= limit or not isinstance(cursor, str):
                        break
                    more = await self._target_rpc(
                        name, method, {**safe, "before": cursor}, bounded_timeout(method, timeout_ms),
                        **target_options,
                    )
                    if not isinstance(more, dict) or not isinstance(more.get("sessions"), list):
                        break
                    rows += _remote_sessions(more["sessions"])
                    cursor = more.get("next")
                if expected_bot_id is not None and ensure_profile_bot_id(name).bot_id != expected_bot_id:
                    raise ProfileHostError('PROFILE_IDENTITY_CHANGED', 'The selected agent has changed.')
                result = {**result, "sessions": rows, **({"next": cursor} if "next" in result else {})}
        return result

    async def run_task(
        self,
        name: str,
        *,
        task_id: str,
        prompt: str,
        idempotency_key: str,
        timeout: float = 1800.0,
        on_started: TaskStartedCallback | None = None,
        interactive: bool = False,
        expected_bot_id: str | None = None,
        on_next_instruction: Callable[[str], dict | None] | None = None,
    ) -> dict[str, Any]:
        """Run a dispatcher-owned task in the selected profile.

        This is an internal broker operation, deliberately absent from the
        public profile-host method table. The primary Board owns identity,
        retries, and completion; the worker receives only task text and its
        ordinary sandboxed profile capabilities.
        Interactive voice work uses a visible session, including on the
        default profile, and keeps ordinary user questions and approvals.
        """
        if name != "default" or not interactive:
            _validate_named_profile(name)
        task_id = str(task_id or "").strip()
        prompt = str(prompt or "").strip()
        idempotency_key = str(idempotency_key or "").strip()
        if not task_id or len(task_id) > 128 or not re.fullmatch(r"[A-Za-z0-9_.:-]+", task_id):
            raise ProfileHostError("TASK_INVALID", "The Board task identity is invalid.")
        task_prefix = (
            "You are executing an assigned Flowly Board task. Work on the "
            "task completely, use your profile capabilities when useful, "
            "and return a concise final handoff with results, files changed, "
            "verification, and any blocker. Do not delegate this task to "
            "another profile.\n\nTask:\n"
        )
        task_message = prompt if interactive else f"{task_prefix}{prompt}"
        if not prompt or len(task_message) > MAX_PROFILE_MESSAGE_CHARS:
            raise ProfileHostError(
                "TASK_INVALID",
                "The Board task must contain 1–32,000 characters.",
            )
        if (
            not idempotency_key
            or len(idempotency_key) > 128
            or any(ord(char) < 0x20 for char in idempotency_key)
        ):
            raise ProfileHostError("TASK_INVALID", "The task run identity is invalid.")
        try:
            timeout = float(timeout)
        except (TypeError, ValueError) as exc:
            raise ProfileHostError("TASK_INVALID", "The task timeout is invalid.") from exc
        if not math.isfinite(timeout):
            raise ProfileHostError("TASK_INVALID", "The task timeout is invalid.")
        timeout = max(30.0, min(timeout, 3600.0))
        session_suffix = hashlib.sha256(task_id.encode()).hexdigest()[:24]
        session_key = f"desktop:voice-work:{task_id}" if interactive else f"desktop:profile-task:{session_suffix}"
        correlation_id = f"task:{task_id}:{idempotency_key}"
        task_scope = {
            "sessionKey": session_key,
            **({"expectedBotId": expected_bot_id} if expected_bot_id is not None else {}),
        }

        # Keep repeated instructions for one chat ordered, while independent
        # chats on this agent can run together. Weak entries retire idle chats.
        task_lock = (self._voice_task_locks.setdefault((name, session_key), asyncio.Lock())
                     if interactive else self._task_target_locks.setdefault(name, asyncio.Lock()))
        async with task_lock:
            if expected_bot_id is not None:
                try:
                    matches = ensure_profile_bot_id(name).bot_id == expected_bot_id
                except (ValueError, FileNotFoundError):
                    matches = False
                if not matches:
                    raise ProfileHostError("TASK_TARGET_CHANGED", "The assigned agent identity has changed.")
            if interactive:
                reservation = await self._target_rpc(name, 'runtime.voice.reserve', task_scope, 30)
                if (not isinstance(reservation, dict) or reservation.get('reserved') is not True
                        or reservation.get('sessionKey') != session_key):
                    raise ProfileHostError('VOICE_AUTH_UNAVAILABLE', 'The task session owner could not be established.')
            tracked_sessions = self._interactive_task_sessions if interactive else self._broker_sessions
            tracked_sessions[(name, session_key)] = correlation_id
            try:
                model = str(_public_settings(name).get("model") or "") or None
            except Exception:
                model = None
            audit: dict[str, Any] = {
                "runId": "",
                "startedAt": time.time(),
                "endedAt": None,
                "outcome": None,
                "error": None,
                "model": model,
                "toolTrace": [],
                "awaitingGoal": interactive,
            }
            self._task_audit_sessions[(name, session_key)] = audit
            run_id = ""
            try:
                while True:
                    deadline = asyncio.get_running_loop().time() + timeout
                    accepted = await self._target_rpc(name, "chat.send", {
                        "sessionKey": session_key,
                        "message": task_message,
                        "thinking": False,
                        **({"queueForNextTurn": True} if interactive else {}),
                        "idempotencyKey": idempotency_key,
                        "profileDirectory": [],
                        "profileMentions": [],
                        "disabledTools": [] if interactive else list(_PROFILE_TASK_DISABLED_TOOLS),
                        "turnOrigin": "user" if interactive else "task",
                        **({"expectedBotId": expected_bot_id} if expected_bot_id is not None else {}),
                    }, 60)
                    run_id = str((accepted or {}).get("runId") or "")
                    if not run_id:
                        raise ProfileHostError(
                            "TASK_START_FAILED",
                            "The assigned bot did not accept the task.",
                            retryable=True,
                        )
                    audit["runId"] = run_id
                    self._task_audits[(name, run_id)] = audit
                    while len(self._task_audits) > 256:
                        self._task_audits.pop(next(iter(self._task_audits)))
                    receipt_status = (accepted or {}).get("status")
                    if receipt_status == "status_unknown":
                        raise ProfileHostError(
                            "TASK_RESULT_UNKNOWN",
                            "The accepted task's outcome could not be verified. Check its work conversation.",
                        )
                    key = (name, run_id)
                    if interactive:
                        if receipt_status not in {None, 'accepted', 'running', 'completed', 'aborted', 'error'}:
                            raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The queued task receipt is not supported.')
                        while receipt_status in {None, 'accepted'} and key not in self._terminal_events:
                            remaining = deadline - asyncio.get_running_loop().time()
                            if remaining <= 0:
                                await self._target_rpc(name, 'chat.abort', {**task_scope, 'runId': run_id}, 30)
                                raise ProfileHostError('TASK_TIMEOUT', 'The queued task did not start before its timeout.')
                            await asyncio.sleep(min(self.TASK_GOAL_POLL_SECONDS, remaining))
                            receipt = await self._target_rpc(name, 'chat.command', {**task_scope, 'runId': run_id}, 30)
                            receipt_status = receipt.get('status')
                            if receipt_status not in {'accepted', 'running', 'completed', 'aborted', 'error'}:
                                raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The queued task could not be verified.')
                    cached_terminal = self._terminal_events.get(key)
                    can_ack_start = not interactive or (
                        receipt_status not in {'aborted', 'error'}
                        and (cached_terminal is None or _profile_terminal_state(cached_terminal) == 'final')
                    )
                    if on_started is not None and can_ack_start:
                        try:
                            started_result = on_started(run_id)
                            if asyncio.iscoroutine(started_result):
                                await started_result
                        except Exception as exc:
                            # Audit linkage is best-effort and must never abort an
                            # already accepted worker turn. The completion path
                            # performs the same link again as a fallback.
                            logger.warning(
                                "Could not link Board task {} to worker run {}: {}",
                                task_id,
                                run_id,
                                exc,
                            )
                    key = (name, run_id)
                    terminal = self._terminal_events.pop(key, None)
                    if receipt_status in ("aborted", "error"):
                        terminal = {"state": receipt_status}
                    if receipt_status == "completed" and terminal is None:
                        history = await self._target_rpc(name, "chat.history", task_scope, 30)
                        messages = history.get("messages", []) if isinstance(history, dict) else []
                        completed = next((m for m in reversed(messages) if isinstance(m, dict)
                            and m.get("role") == "assistant" and m.get("runId") == run_id), None)
                        if completed is None:
                            raise ProfileHostError("TASK_RESULT_UNKNOWN", "The completed task's response is unavailable.")
                        terminal = {"state": "final", "message": completed, "aborted": completed.get("aborted", False)}
                    if terminal is None:
                        waiter = asyncio.get_running_loop().create_future()
                        self._broker_waiters[key] = waiter
                        try:
                            terminal = await asyncio.wait_for(waiter, timeout=timeout)
                        except asyncio.TimeoutError as exc:
                            await self._target_rpc(name, "chat.abort", {**task_scope, "runId": run_id}, 30)
                            raise ProfileHostError(
                                "TASK_TIMEOUT",
                                "The assigned bot did not finish before the task timeout.",
                                retryable=True,
                            ) from exc
                        finally:
                            self._broker_waiters.pop(key, None)
                            self._terminal_events.pop(key, None)
                    _check_profile_terminal(terminal)
                    response = _profile_reply_text(terminal.get("message"))
                    if not response:
                        raise ProfileHostError('TASK_EMPTY_RESPONSE', 'The assigned agent completed without a task handoff.')
                    completed_run_id = run_id
                    if interactive:
                        goal_binding = await self._task_goal_binding(name, task_scope, run_id)
                        response, completed_run_id, next_command = await self._follow_task_goal(
                            name, task_scope, goal_binding=goal_binding,
                            run_id=run_id, response=response, deadline=deadline,
                            next_instruction=(lambda: on_next_instruction(idempotency_key)) if on_next_instruction else None,
                        )
                        if next_command is not None:
                            idempotency_key = next_command['commandId']
                            task_message = next_command['text']
                            continue
                    break
                if not response:
                    raise ProfileHostError(
                        "TASK_EMPTY_RESPONSE",
                        "The assigned bot completed without a task handoff.",
                    )
                if audit["endedAt"] is None:
                    audit.update({"outcome": "ok", "endedAt": time.time()})
                return {
                    "runId": run_id, "response": response,
                    **({"completedRunId": completed_run_id} if completed_run_id != run_id else {}),
                }
            except ProfileHostError as exc:
                if audit["endedAt"] is None:
                    audit.update({
                        "outcome": exc.terminal_state or (
                            "unknown" if exc.code == "TASK_RESULT_UNKNOWN" else "error"
                        ),
                        "endedAt": time.time(), "error": exc.code,
                    })
                raise
            except asyncio.CancelledError:
                if run_id:
                    try:
                        await self._target_rpc(name, "chat.abort", {**task_scope, "runId": run_id}, 30)
                    except Exception:
                        logger.debug("Could not abort cancelled Board task {}", task_id)
                raise
            finally:
                tracked_sessions.pop((name, session_key), None)
                self._task_audit_sessions.pop((name, session_key), None)

    async def _task_goal_snapshot(self, profile: str, scope: dict) -> dict | None:
        result = await self._target_rpc(profile, 'goal.get', scope, 30)
        if not isinstance(result, dict) or 'goal' not in result:
            raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal could not be verified.')
        goal = result['goal']
        if goal is not None and (
            not isinstance(goal, dict) or not isinstance(goal.get('goalId'), str)
            or not goal['goalId'] or goal.get('status') not in {'active', 'paused', 'done', 'cleared'}
            or type(goal.get('revision')) is not int or goal['revision'] < 0
        ):
            raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal could not be verified.')
        return goal

    async def _follow_task_goal(
        self, profile: str, scope: dict, *, goal_binding: dict,
        run_id: str, response: str, deadline: float,
        next_instruction: Callable[[], dict | None] | None = None,
    ) -> tuple[str, str, dict | None]:
        """Keep the task open beyond its first reply, using durable goal proof.

        Audio/connection state is irrelevant here. A goal cleared or replaced
        by another surface is never inferred to have succeeded, and history
        fallback resolves only the run the goal evaluator actually consumed.
        """
        def next_command() -> dict | None:
            command = next_instruction() if next_instruction else None
            if command is not None and (
                not isinstance(command, dict) or not isinstance(command.get('commandId'), str)
                or not 1 <= len(command['commandId']) <= 128
                or not isinstance(command.get('text'), str) or not command['text'].strip()
                or len(command['text']) > MAX_PROFILE_MESSAGE_CHARS
            ):
                raise ProfileHostError('TASK_INVALID', 'The queued task instruction is invalid.')
            return command

        command = next_command()
        if command is not None:
            return response, run_id, command
        if goal_binding['state'] == 'none':
            return response, run_id, None
        goal_id = goal_binding['goalId']

        async def bound_goal() -> dict:
            current = await self._task_goal_snapshot(profile, scope)
            if current is None or current['goalId'] != goal_id:
                current = await self._task_goal_snapshot(profile, {**scope, 'goalId': goal_id})
                if current is None or current['status'] not in {'done', 'cleared'}:
                    raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal changed. Check its work conversation.')
            if current['goalId'] != goal_id or current['revision'] < goal_binding['revision']:
                raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal could not be verified.')
            return current

        goal = await bound_goal()
        while True:
            if goal is None or goal['goalId'] != goal_id:
                raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal changed. Check its work conversation.')
            if goal['status'] == 'paused':
                raise ProfileHostError('TASK_GOAL_PAUSED', 'The task goal is paused. Review its work conversation before continuing.')
            if goal['status'] == 'cleared':
                raise ProfileHostError('TASK_GOAL_CANCELLED', 'The task goal was stopped.', terminal_state='aborted')
            if goal['status'] == 'done':
                final_run_id = goal.get('lastRunId')
                if not isinstance(final_run_id, str) or not final_run_id:
                    raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The completed goal has no verified response identity.')
                final_binding = await self._task_goal_binding(profile, scope, final_run_id)
                if final_binding.get('goalId') != goal_id or final_binding['state'] != 'goal':
                    raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The goal response belongs to a different execution.')
                terminal = ({'state': 'final', 'message': {'content': response}} if final_run_id == run_id else
                            self._terminal_events.pop((profile, final_run_id), None))
                if terminal is None:
                    history = await self._target_rpc(profile, 'chat.history', scope, 30)
                    messages = history.get('messages', []) if isinstance(history, dict) else []
                    message = next((m for m in reversed(messages) if isinstance(m, dict)
                        and m.get('role') == 'assistant' and m.get('runId') == final_run_id), None)
                    if message is None:
                        raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The completed goal response is unavailable.')
                    terminal = {
                        'state': 'final', 'message': message,
                        'aborted': message.get('aborted', False), 'failed': message.get('failed', False),
                    }
                _check_profile_terminal(terminal)
                fresh = await bound_goal()
                if (fresh['revision'] == goal['revision'] and fresh['status'] == 'done'
                        and fresh.get('lastRunId') == final_run_id):
                    return _profile_reply_text(terminal.get('message')), final_run_id, None
                goal = fresh
                continue
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal is still active. Check its work conversation.')
            await asyncio.sleep(min(self.TASK_GOAL_POLL_SECONDS, remaining))
            command = next_command()
            if command is not None:
                return response, run_id, command
            goal = await bound_goal()

    async def _task_goal_binding(self, profile: str, scope: dict, run_id: str) -> dict:
        receipt = await self._target_rpc(profile, 'chat.command', {**scope, 'runId': run_id}, 30)
        if not isinstance(receipt, dict) or receipt.get('runId') != run_id:
            raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task execution receipt could not be verified.')
        if receipt.get('status') in {'error', 'aborted'}:
            _check_profile_terminal({'state': receipt['status']})
        binding = receipt.get('goalBinding')
        if (receipt.get('status') != 'completed' or not isinstance(binding, dict)
                or type(binding.get('version')) is not int or binding['version'] != 1
                or binding.get('state') not in {'none', 'goal'}):
            raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal binding is unavailable. Check its work conversation.')
        if binding['state'] == 'goal' and (
            not isinstance(binding.get('goalId'), str) or not binding['goalId'] or len(binding['goalId']) > 512
            or type(binding.get('revision')) is not int or binding['revision'] < 0
        ):
            raise ProfileHostError('TASK_RESULT_UNKNOWN', 'The task goal binding could not be verified.')
        return binding

    async def reconcile_task(self, *, profile: str, task_id: str, run_id: str, expected_bot_id: str) -> dict:
        """Inspect a voice task without starting a profile, model or new command."""
        from flowly.live_voice.recovery import read_task_result
        from flowly.profile import describe_profile

        if (not isinstance(task_id, str) or not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', task_id)
                or not isinstance(run_id, str) or not 1 <= len(run_id) <= 512
                or any(ord(char) < 32 or ord(char) == 127 for char in run_id)):
            raise ProfileHostError('TASK_INVALID', 'Task identity is invalid.')
        before = describe_profile(profile)
        if not expected_bot_id or before.bot_id != expected_bot_id:
            raise ProfileHostError('TASK_TARGET_CHANGED', 'The assigned agent identity has changed.')
        try:
            result = await asyncio.to_thread(read_task_result, before.path, f'desktop:voice-work:{task_id}', run_id)
        except Exception:
            logger.debug('Could not verify durable evidence for task {}', task_id, exc_info=True)
            result = {'runId': run_id, 'status': 'status_unknown'}
        after = describe_profile(profile)
        if after.bot_id != expected_bot_id or before.path != after.path:
            raise ProfileHostError('TASK_TARGET_CHANGED', 'The assigned agent identity has changed.')
        return result

    async def stop_task(self, *, profile: str, task_id: str, run_id: str | None,
                        expected_bot_id: str, goal_binding: dict | None = None,
                        on_goal_binding: Callable[[dict], dict] | None = None) -> dict:
        """Stop the task's goal and verify its worker, without cancelling its waiter."""
        if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,128}', task_id):
            raise ProfileHostError('TASK_INVALID', 'Task identity is invalid.')
        if ensure_profile_bot_id(profile).bot_id != expected_bot_id:
            raise ProfileHostError('TASK_TARGET_CHANGED', 'The assigned agent identity has changed.')
        params = {'sessionKey': f'desktop:voice-work:{task_id}', 'expectedBotId': expected_bot_id}
        if not run_id:
            return {'status': 'status_unknown'}
        lookup = {**params, 'runId': run_id}
        receipt = await self._target_rpc(profile, 'chat.command', lookup, 30)
        if receipt.get('status') == 'not_found':
            return {'status': 'status_unknown'}
        if receipt.get('status') in {'accepted', 'running'}:
            await self._target_rpc(profile, 'chat.abort', lookup, 30)
            receipt = await self._target_rpc(profile, 'chat.command', lookup, 30)
        goal = await self._task_goal_snapshot(profile, params)
        execution = receipt.get('goalBinding')
        if (isinstance(execution, dict) and type(execution.get('version')) is int
                and execution['version'] == 1 and execution.get('state') in {'none', 'goal', 'pending'}):
            if execution['state'] == 'none':
                if goal_binding is not None and goal_binding.get('goalId') is not None:
                    return {'status': 'status_unknown'}
                # This command never owned a standing goal. A later goal or
                # independent user turn must neither be stopped nor adopted.
                snapshot = await self._target_rpc(profile, 'chat.inflight', params, 30)
                active = snapshot.get('inflight')
                if active and active.get('runId') == run_id:
                    return {'status': 'stopping'}
                worker_status = receipt.get('status')
                if worker_status in {'completed', 'aborted', 'error'}:
                    return {'status': 'stopped', 'workerStatus': worker_status}
                return {'status': 'stopping' if worker_status in {'accepted', 'running'} else 'status_unknown'}
            bound_id = execution.get('goalId')
            if execution['state'] == 'pending' and not bound_id and goal and goal.get('createdByRunId') == run_id:
                bound_id = goal['goalId']
            if not isinstance(bound_id, str) or not bound_id or len(bound_id) > 512:
                return {'status': 'stopping' if receipt.get('status') in {'accepted', 'running'} else 'status_unknown'}
            if goal_binding is not None and goal_binding.get('goalId') != bound_id:
                return {'status': 'status_unknown'}
            if goal is None or goal['goalId'] != bound_id:
                proof = await self._task_goal_snapshot(profile, {**params, 'goalId': bound_id})
                if (proof is None or proof['goalId'] != bound_id or proof['status'] not in {'done', 'cleared'}
                        or receipt.get('status') not in {'completed', 'aborted', 'error'}):
                    return {'status': 'status_unknown'}
                if proof['status'] == 'done':
                    final_run = proof.get('lastRunId')
                    if not isinstance(final_run, str) or not final_run:
                        return {'status': 'status_unknown'}
                    final_binding = await self._task_goal_binding(profile, params, final_run)
                    if final_binding.get('goalId') != bound_id:
                        return {'status': 'status_unknown'}
                    return {'status': 'stopped', 'workerStatus': 'completed'}
                return {'status': 'stopped', 'workerStatus': 'aborted'}
        elif goal_binding is None:
            # A legacy receipt cannot authorize stopping whatever goal happens
            # to be current. Already persisted cancellation bindings stay pinned.
            return {'status': 'status_unknown'}
        if goal_binding is None:
            candidate = {
                'goalId': goal['goalId'] if goal else None,
                'statusAtRequest': goal['status'] if goal else None,
            }
            goal_binding = on_goal_binding(candidate) if on_goal_binding else candidate
        if (goal['goalId'] if goal else None) != goal_binding.get('goalId'):
            return {'status': 'status_unknown'}
        if goal and goal['status'] in {'active', 'paused'}:
            try:
                await self._target_rpc(profile, 'goal.stop', {
                    **params, 'expectedGoalId': goal['goalId'], 'expectedRevision': goal['revision'],
                }, 30)
            except ProfileHostError as exc:
                if exc.code in {'GOAL_NOT_FOUND', 'GOAL_STATE_CHANGED'}:
                    # Reconciliation may re-read the pinned generation. It
                    # must never retry by silently adopting a replacement.
                    return {'status': 'status_unknown'}
                raise
        snapshot = await self._target_rpc(profile, 'chat.inflight', params, 30)
        goal = snapshot.get('goal')
        if (goal.get('goalId') if goal else None) != goal_binding.get('goalId'):
            return {'status': 'status_unknown'}
        active = snapshot.get('inflight')
        owns_active_turn = active and (active.get('runId') == run_id or active.get('goalRun') is not False)
        if owns_active_turn or (goal and goal.get('status') not in {'done', 'cleared'}):
            return {'status': 'stopping'}
        worker_status = receipt.get('status')
        if goal and goal.get('status') == 'cleared' and worker_status == 'completed':
            if goal_binding.get('statusAtRequest') not in {'active', 'paused'}:
                return {'status': 'status_unknown'}
            # The first turn finished but the task's standing goal was stopped.
            worker_status = 'aborted'
        if worker_status in {'completed', 'aborted', 'error'}:
            return {'status': 'stopped', 'workerStatus': worker_status}
        return {'status': 'stopping' if worker_status in {'accepted', 'running'} else 'status_unknown'}

    def task_audit(self, profile: str, run_id: str) -> dict[str, Any] | None:
        """Return the content-free audit projection for one Board run."""
        audit = self._task_audits.get((profile, run_id))
        if audit is None:
            return None
        return {
            "runId": run_id,
            "startedAt": audit.get("startedAt"),
            "endedAt": audit.get("endedAt"),
            "outcome": audit.get("outcome"),
            "error": audit.get("error"),
            "model": audit.get("model"),
            "toolTrace": [dict(item) for item in audit.get("toolTrace", [])],
        }

    def start_keeping_agents(self) -> None:
        """Keep the owner's agents running while this host runs.

        Called once the gateway is serving. After a short grace (time for an
        open Desktop to claim them), and then every so often, it starts every
        agent its owner has not stopped that is not running: on boot, after
        a crash, or once Desktop has quit. Does nothing on a host that does
        not keep agents (see ``autostart``).
        """
        if not self._autostart or self._closed or self._keeper_task is not None:
            return
        self._keeper_task = asyncio.create_task(self._keep_agents(), name="profile-keeper")
        self._background_tasks.add(self._keeper_task)
        self._keeper_task.add_done_callback(self._background_tasks.discard)

    async def _keep_agents(self) -> None:
        await asyncio.sleep(_KEEPER_STARTUP_GRACE_SECONDS)
        while not self._closed:
            if not self._desktop_manages_agents():
                await self._start_wanted_agents()
            await asyncio.sleep(_KEEPER_INTERVAL_SECONDS)

    async def _start_wanted_agents(self) -> None:
        """One pass: start every agent that should run and does not."""
        try:
            profiles = await asyncio.to_thread(list_profiles)
        except Exception as exc:  # noqa: BLE001 — an unreadable directory must not stop the gateway
            self._report_keeper_failure("", f"{type(exc).__name__}: {exc}")
            return
        self._keeper_failures.pop("", None)
        wanted = [
            profile.name for profile in profiles
            if not profile.is_default and profile.has_config and not profile.stopped_by_user
        ]
        # Forget agents that were deleted or stopped by their owner.
        for name in list(self._keeper_failures):
            if name and name not in wanted:
                self._keeper_failures.pop(name, None)
        started = 0
        # One at a time: each start spawns a process and loads a model client,
        # and a host coming up with every agent at once would stall itself.
        for name in wanted:
            if self._closed or self._desktop_manages_agents():
                return
            if self._runtime_is_open(self._runtimes.get(name)) or name in self._starting:
                continue
            failure = self._keeper_failures.get(name)
            if failure is not None and time.monotonic() < failure[1]:
                continue
            try:
                # The owner may have stopped (or deleted) it while the agents
                # before it were starting; their word wins over this list.
                if (await asyncio.to_thread(describe_profile, name)).stopped_by_user:
                    continue
                await self._ensure_runtime(name)
            except asyncio.CancelledError:
                raise
            except FileNotFoundError:
                continue  # deleted meanwhile: nothing to start, nothing wrong
            except Exception as exc:  # noqa: BLE001 — one agent must not keep the others down
                self._report_keeper_failure(name, _autostart_reason(exc))
                continue
            self._keeper_failures.pop(name, None)
            started += 1
        if started:
            notable("agents.started", count=started)

    def _report_keeper_failure(self, name: str, reason: str) -> None:
        """Record a failed start and back off; log it only when it changes.

        An agent that cannot start (a missing key, say) would otherwise write
        the same problem into the log every pass. It is retried less and less
        often, and reported again only if the reason changes.
        """
        previous = self._keeper_failures.get(name)
        delay = _KEEPER_INTERVAL_SECONDS if previous is None else min(previous[2] * 2, _KEEPER_RETRY_MAX_SECONDS)
        self._keeper_failures[name] = (reason, time.monotonic() + delay, delay)
        if previous is not None and previous[0] == reason:
            return
        if name:
            notable("agent.start_failed", name=name, reason=reason)
        else:
            notable("agents.autostart_failed", reason=reason)

    async def shutdown(self) -> None:
        if self._closed:
            return
        if self._workflows is not None:
            # Running steps keep what they are tied to for the next start.
            await self._workflows.shutdown()
        await self._rooms.shutdown()
        self._closed = True
        starters = list(self._starting.values())
        for task in starters:
            task.cancel()
        await asyncio.gather(*starters, return_exceptions=True)
        closers = list(self._closing.values())
        await asyncio.gather(*closers, return_exceptions=True)
        self._closing.clear()
        runtimes = list(self._runtimes.values())
        self._runtimes.clear()
        for waiter in self._broker_waiters.values():
            if not waiter.done():
                waiter.set_exception(ProfileHostError(
                    "HOST_STOPPED", "The profile host is shutting down."
                ))
        self._broker_waiters.clear()
        self._broker_sessions.clear()
        self._task_audits.clear()
        self._task_audit_sessions.clear()
        self._default_event_leases.clear()
        if self._primary_event_lease is not None:
            self._primary_event_lease(False)
        background = list(self._background_tasks)
        for task in background:
            task.cancel()
        await asyncio.gather(*background, return_exceptions=True)
        await asyncio.gather(*(self._close_runtime(runtime) for runtime in runtimes), return_exceptions=True)

    def _lock(self, name: str) -> asyncio.Lock:
        lock = self._locks.get(name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[name] = lock
        return lock

    async def _ensure_runtime(self, name: str, *, explicit: bool = False) -> _Runtime:
        """The agent's runtime: the open one, an attach to a live one, or a start.

        Only an ``explicit`` start (the owner's own) runs an agent its owner
        stopped. Anything else (a read, a delegated task, a group message, the
        keeper) gets PROFILE_STOPPED instead, so a stop stays a stop.
        """
        runtime = await self._open_or_start(name, explicit=explicit)
        if explicit and describe_profile(name).stopped_by_user:
            # The owner started it again: their stop is over, also when it
            # was found running.
            await asyncio.to_thread(set_profile_stopped_by_user, name, False)
        return runtime

    async def _open_or_start(self, name: str, *, explicit: bool) -> _Runtime:
        if self._closed:
            raise ProfileHostError("HOST_STOPPED", "The profile host is shutting down.")
        _validate_named_profile(name)
        describe_profile(name)  # (Raises for one that is not there.)
        current = self._runtimes.get(name)
        if self._runtime_is_open(current):
            assert current is not None
            return current
        pending = self._starting.get(name)
        if pending:
            return await pending
        async with self._lock(name):
            while True:
                current = self._runtimes.get(name)
                if self._runtime_is_open(current):
                    assert current is not None
                    return current
                closing = self._closing.get(name)
                if closing is not None:
                    await asyncio.gather(asyncio.shield(closing), return_exceptions=True)
                    continue
                pending = self._starting.get(name)
                if pending is not None:
                    break
                # Read now: the owner may have stopped it while this waited.
                profile = describe_profile(name)
                lease = reconcile_runtime_lease(profile.path, profile_name=name)
                if lease is None and profile.stopped_by_user and not explicit:
                    raise ProfileHostError(
                        "PROFILE_STOPPED",
                        "This agent is stopped. Start it to use it.",
                    )
                pending = asyncio.create_task(
                    self._attach_runtime(name, lease)
                    if lease
                    else self._start_runtime(name),
                    name=f"profile-{'attach' if lease else 'start'}:{name}",
                )
                self._starting[name] = pending
                break
        try:
            runtime = await pending
        finally:
            if self._starting.get(name) is pending:
                self._starting.pop(name, None)
        return runtime

    @staticmethod
    def _runtime_is_open(runtime: _Runtime | None) -> bool:
        return bool(
            runtime is not None
            and not runtime.ws.closed
            and (runtime.process is None or runtime.process.returncode is None)
        )

    async def _open_runtime_transport(
        self,
        *,
        port: int,
        token: str,
        error_code: str,
        error_message: str,
    ) -> tuple[aiohttp.ClientSession, aiohttp.ClientWebSocketResponse]:
        """Open one authenticated loopback socket without exposing its token."""
        session = aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=None))
        try:
            async with session.post(
                f"http://127.0.0.1:{port}/api/auth/ws-ticket",
                headers={"Authorization": f"Bearer {token}"},
            ) as response:
                if response.status != 200:
                    raise ProfileHostError(error_code, error_message, retryable=True)
                ticket = str((await response.json()).get("ticket") or "")
            if not ticket:
                raise ProfileHostError(error_code, error_message, retryable=True)
            ws = await session.ws_connect(
                f"http://127.0.0.1:{port}/ws?ticket={ticket}",
                max_msg_size=40 * 1024 * 1024,
            )
            return session, ws
        except BaseException:
            await session.close()
            raise

    async def _attach_runtime(
        self,
        name: str,
        lease: dict[str, Any],
        *,
        recheck: Callable[[Path], dict | None] | None = None,
    ) -> _Runtime:
        """Attach to a live Desktop-owned gateway instead of spawning twice.

        The runtime lease is owner-only and authenticated.  Attaching never
        transfers lifecycle ownership: shutdown closes this manager's socket,
        while ``profiles.stop`` continues to reject attempts to terminate the
        Desktop-owned process.
        """
        await self._emit(name, "connection", {"state": "starting"})
        instance_id = str(lease.get("instanceId") or "")
        token = str(lease.get("authToken") or "")
        raw_capabilities = lease.get("capabilities")
        capabilities = frozenset(
            capability
            for capability in raw_capabilities
            if isinstance(capability, str) and capability
        ) if isinstance(raw_capabilities, list) and len(raw_capabilities) <= 64 else frozenset()
        parent_key = self._parent_authority_key(lease, capabilities)
        try:
            port = int(lease.get("port") or 0)
        except (TypeError, ValueError):
            port = 0
        if (
            not instance_id
            or not 1 <= port <= 65_535
            or not 32 <= len(token) <= 512
            or any(ord(char) < 0x21 or ord(char) == 0x7F for char in token)
        ):
            raise ProfileHostError(
                "PROFILE_OWNERSHIP_CONFLICT",
                "This bot is running in an older Flowly Desktop runtime. Restart the bot in Desktop, then try again.",
            )

        session: aiohttp.ClientSession | None = None
        ws: aiohttp.ClientWebSocketResponse | None = None
        try:
            session, ws = await self._open_runtime_transport(
                port=port,
                token=token,
                error_code="PROFILE_ATTACH_FAILED",
                error_message="The running bot did not accept a secure manager connection.",
            )
            profile = describe_profile(name)
            current = (
                recheck(profile.path)
                if recheck is not None
                else reconcile_runtime_lease(profile.path, profile_name=name)
            )
            if (
                not current
                or str(current.get("instanceId") or "") != instance_id
                or int(current.get("port") or 0) != port
                or not secrets.compare_digest(
                    str(current.get("authToken") or ""), token
                )
                or (parent_key and not secrets.compare_digest(str(current.get('voiceParentKey') or ''), parent_key))
            ):
                raise ProfileHostError(
                    "PROFILE_RUNTIME_CHANGED",
                    "The bot restarted while Flowly was connecting. Try again.",
                    retryable=True,
                )
            runtime = _Runtime(
                profile=name,
                process=None,
                session=session,
                ws=ws,
                instance_id=instance_id,
                capabilities=capabilities,
                voice_parent_key=parent_key,
                owned=False,
            )
            runtime.reader_task = asyncio.create_task(
                self._read_runtime(runtime), name=f"profile-reader:{name}"
            )
            self._runtimes[name] = runtime
            await self._emit(name, "connection", {"state": "connected"})
            # Something may already be waiting from before this connection.
            self._schedule_attention_refresh(runtime)
            # This bot is up for its own reasons, which makes it the free
            # moment to settle what groups left behind on it — a membership
            # it lost while stopped, a group deleted the same way, a delete
            # that only got half done. Never a reason to fail the start.
            self._spawn_background(
                self._rooms.retire_orphaned_sessions(name),
                name=f"profile-room-sweep:{name}",
            )
            self._spawn_background(
                self._rooms.retire_orphaned_media(),
                name="profile-room-media-sweep",
            )
            self._spawn_background(
                self._rooms.reclaim_store_space(),
                name="profile-room-space-reclaim",
            )
            return runtime
        except BaseException as exc:
            if ws is not None:
                await ws.close()
            if session is not None:
                await session.close()
            message = (
                exc.message
                if isinstance(exc, ProfileHostError)
                else "The running bot could not be reached securely."
            )
            logger.warning("Could not attach to existing profile runtime {}: {}", name, message)
            await self._emit(name, "error", {"message": message})
            if isinstance(exc, ProfileHostError):
                raise
            raise ProfileHostError(
                "PROFILE_ATTACH_FAILED", message, retryable=True
            ) from exc

    async def _start_runtime(self, name: str) -> _Runtime:
        await self._emit(name, "connection", {"state": "starting"})
        try:
            # A key entered once on the main agent reaches every agent (profile_connections).
            from flowly.profile_connections import sync_provider_keys

            await asyncio.to_thread(sync_provider_keys, name)
        except Exception as exc:
            logger.warning("[Profiles] {} starts without the computer's keys ({})", name, type(exc).__name__)
        env = _profile_runtime_environment()
        env.update({
            "FLOWLY_DESKTOP_MANAGER_PID": str(os.getpid()),
            "FLOWLY_DESKTOP_MANAGER_INSTANCE": self._manager_instance,
        })
        try:
            from flowly.profile import _process_identity

            identity = _process_identity(os.getpid())
            if identity:
                env["FLOWLY_DESKTOP_MANAGER_IDENTITY"] = identity
        except Exception:
            pass
        from flowly.desktop_runtime.agent_scope import agent_scope_command

        # A root host gives each named agent a cgroup of its own, so its screen
        # can admit it and no other agent (agent_scope, devtools_guard).
        command = await asyncio.to_thread(
            agent_scope_command, [*_runtime_command(), "--profile", name, "serve", "--port", "0"], name
        )
        process = await asyncio.create_subprocess_exec(
            *command,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            start_new_session=os.name != "nt",
        )
        stderr_tail = bytearray()
        stdout_tail = bytearray()

        async def drain_stderr() -> None:
            assert process.stderr is not None
            while chunk := await process.stderr.read(4096):
                stderr_tail.extend(chunk)
                if len(stderr_tail) > 8192:
                    del stderr_tail[:-8192]

        stderr_task = asyncio.create_task(drain_stderr(), name=f"profile-stderr:{name}")
        try:
            ready = await asyncio.wait_for(
                self._read_ready(process, name, stdout_tail),
                _START_TIMEOUT_SECONDS,
            )
            token = str(ready.get("token") or "")
            port = int(ready.get("port") or 0)
            if not token or not 1 <= port <= 65535:
                raise ProfileHostError("STARTUP_INVALID", "Profile runtime returned invalid startup data.")
            raw_capabilities = ready.get('capabilities')
            capabilities = frozenset(value for value in raw_capabilities if isinstance(value, str)) if isinstance(raw_capabilities, list) else frozenset()
            parent_key = ''
            if 'voice-owner-hop-v1' in capabilities:
                lease = reconcile_runtime_lease(describe_profile(name).path, profile_name=name)
                if (not lease or lease.get('instanceId') != ready.get('instanceId')
                        or lease.get('pid') != process.pid or lease.get('port') != port
                        or not secrets.compare_digest(str(lease.get('authToken') or ''), token)):
                    raise ProfileHostError('PROFILE_RUNTIME_CHANGED', 'The profile runtime identity changed during startup.')
                parent_key = self._parent_authority_key(lease, capabilities)
            session, ws = await self._open_runtime_transport(
                port=port,
                token=token,
                error_code="STARTUP_AUTH",
                error_message="Profile runtime rejected its manager connection.",
            )
            runtime = _Runtime(
                profile=name,
                process=process,
                session=session,
                ws=ws,
                instance_id=str(ready.get("instanceId") or ""),
                voice_parent_key=parent_key,
                capabilities=capabilities,
                stderr_task=stderr_task,
            )
            runtime.stdout_task = asyncio.create_task(
                self._drain_stream(process.stdout), name=f"profile-stdout:{name}"
            )
            runtime.reader_task = asyncio.create_task(
                self._read_runtime(runtime), name=f"profile-reader:{name}"
            )
            self._runtimes[name] = runtime
            await self._emit(name, "connection", {"state": "connected"})
            # Something may already be waiting from before this connection.
            self._schedule_attention_refresh(runtime)
            # This bot is up for its own reasons, which makes it the free
            # moment to settle what groups left behind on it — a membership
            # it lost while stopped, a group deleted the same way, a delete
            # that only got half done. Never a reason to fail the start.
            self._spawn_background(
                self._rooms.retire_orphaned_sessions(name),
                name=f"profile-room-sweep:{name}",
            )
            self._spawn_background(
                self._rooms.retire_orphaned_media(),
                name="profile-room-media-sweep",
            )
            self._spawn_background(
                self._rooms.reclaim_store_space(),
                name="profile-room-space-reclaim",
            )
            return runtime
        except BaseException as exc:
            await self._terminate_process(process)
            # Once the process exits its stderr pipe reaches EOF. Let the
            # drainer consume that tail before cancellation; otherwise a fast
            # startup failure races us and the only actionable line is lost.
            await asyncio.gather(stderr_task, return_exceptions=True)
            detail = bytes(stderr_tail or stdout_tail).decode("utf-8", "replace").strip()
            message = _safe_startup_message(detail or str(exc))
            logger.error("Profile runtime {} failed during startup: {}", name, message)
            await self._emit(name, "error", {"message": message})
            if isinstance(exc, ProfileHostError):
                if exc.code == "PROFILE_START_FAILED" and detail:
                    raise ProfileHostError(
                        exc.code,
                        message,
                        retryable=exc.retryable,
                    ) from exc
                raise
            raise ProfileHostError("PROFILE_START_FAILED", message, retryable=True) from exc

    async def _read_ready(
        self,
        process: asyncio.subprocess.Process,
        name: str,
        stdout_tail: bytearray,
    ) -> dict[str, Any]:
        assert process.stdout is not None
        while True:
            line = await process.stdout.readline()
            if not line:
                code = await process.wait()
                raise ProfileHostError(
                    "PROFILE_START_FAILED",
                    f"Profile runtime exited before startup ({code}).",
                    retryable=True,
                )
            text = line.decode("utf-8", "replace").strip()
            if not text.startswith(_READY_PREFIX):
                stdout_tail.extend(line)
                if len(stdout_tail) > 8192:
                    del stdout_tail[:-8192]
                continue
            try:
                ready = json.loads(text[len(_READY_PREFIX):])
            except json.JSONDecodeError as exc:
                raise ProfileHostError("STARTUP_INVALID", "Profile runtime returned malformed startup data.") from exc
            if not isinstance(ready, dict) or ready.get("profile") != name:
                raise ProfileHostError("STARTUP_INVALID", "Profile runtime identity did not match the requested bot.")
            return ready

    async def _drain_stream(self, stream: asyncio.StreamReader | None) -> None:
        if stream is None:
            return
        while await stream.read(4096):
            pass

    @staticmethod
    def _parent_authority_key(lease: dict, capabilities: frozenset[str]) -> str:
        from flowly.live_voice.authority import valid_parent_key

        if 'voice-owner-hop-v1' not in capabilities:
            return ''
        key = lease.get('voiceParentKey')
        if not valid_parent_key(key):
            raise ProfileHostError('VOICE_AUTH_UNAVAILABLE', 'The profile runtime cannot preserve voice account identity. Restart it after updating.')
        return key

    async def _rpc(self, runtime: _Runtime, method: str, params: dict[str, Any], timeout: float) -> Any:
        from flowly.live_voice.authority import (
            VoiceAuthorityError,
            current_request_owner,
            sign_profile_hop,
        )

        if runtime.ws.closed:
            raise ProfileHostError("PROFILE_OFFLINE", "The profile runtime is offline.", retryable=True)
        runtime.last_used_at = time.time()
        request_id = secrets.token_urlsafe(18)
        frame = {'type': 'rpc', 'id': request_id, 'method': method, 'params': params}
        owner = current_request_owner()
        if ((method == 'runtime.voice.reserve' or (owner is not None and owner.uid is not None))
                and 'voice-owner-events-v1' not in runtime.capabilities):
            raise ProfileHostError('VOICE_AUTH_UNAVAILABLE', 'Update the profile runtime before opening account-owned voice work.')
        if 'voice-owner-hop-v1' in runtime.capabilities:
            try:
                frame['voiceAuthority'] = sign_profile_hop(runtime.voice_parent_key, runtime.instance_id,
                                                         request_id, method, params, owner)
            except VoiceAuthorityError as exc:
                raise ProfileHostError(exc.code, str(exc)) from None
        elif method == 'runtime.voice.reserve' or (owner is not None and owner.uid is not None):
            raise ProfileHostError('VOICE_AUTH_UNAVAILABLE', 'Update the profile runtime before opening account-owned voice work.')
        future = asyncio.get_running_loop().create_future()
        runtime.pending[request_id] = future
        try:
            await runtime.ws.send_json(frame)
            return await asyncio.wait_for(future, timeout)
        except asyncio.TimeoutError as exc:
            raise ProfileHostError("PROFILE_RPC_TIMEOUT", "The profile operation timed out.", retryable=True) from exc
        finally:
            runtime.pending.pop(request_id, None)
            runtime.last_used_at = time.time()

    async def _read_runtime(self, runtime: _Runtime) -> None:
        try:
            async for message in runtime.ws:
                if self._runtimes.get(runtime.profile) is not runtime:
                    break
                if message.type != aiohttp.WSMsgType.TEXT:
                    if message.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR):
                        break
                    continue
                try:
                    frame = json.loads(message.data)
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                if frame.get("type") == "rpc":
                    self._resolve_rpc(runtime, frame)
                elif frame.get("type") == "event":
                    await self._handle_runtime_event(runtime, frame)
                elif frame.get("type") == "profile_message_request":
                    self._spawn_background(
                        self._handle_broker_request(runtime, frame),
                        name=f"profile-broker:{runtime.profile}",
                    )
                elif frame.get("type") == "shared_service_request":
                    self._spawn_background(
                        self._handle_shared_service_request(runtime, frame),
                        name=f"shared-service:{runtime.profile}",
                    )
                elif frame.get("type") == "workflow_request":
                    self._spawn_background(
                        self._handle_workflow_request(runtime, frame),
                        name=f"workflow-agent:{runtime.profile}",
                    )
                elif frame.get("type") == "workflow_message":
                    self._spawn_background(
                        self._handle_workflow_message(runtime, frame),
                        name=f"workflow-message:{runtime.profile}",
                    )
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Profile runtime reader failed for {}", runtime.profile)
        finally:
            owns_runtime = self._runtimes.get(runtime.profile) is runtime
            # The bot is restarting itself in place (a settings change): its
            # process stays, so it is waited for, never stopped.
            restarting = (
                owns_runtime
                and not self._closed
                and runtime.ws.close_code == RESTART_CLOSE_CODE
            )
            # Only the link dropped: the bot runs on, its turn with it. A host
            # starved of CPU (a throttled cloud machine, 2026-11-17) missed the
            # bot's ping, the bot closed the socket, and this stopped the bot
            # mid-turn: the turn was lost and the app showed it running.
            reconnecting = (
                owns_runtime
                and not self._closed
                and not restarting
                and runtime.process is not None
                and runtime.process.returncode is None
            )
            if owns_runtime:
                self._runtimes.pop(runtime.profile, None)
                if self._workflows is not None:
                    self._workflows.agent_gone(runtime.profile)
            if owns_runtime and not self._closed:
                await self._emit(
                    runtime.profile, "connection",
                    {"state": "starting" if restarting or reconnecting else "error"},
                )
            for future in runtime.pending.values():
                if not future.done():
                    future.set_exception(ProfileHostError(
                        "PROFILE_OFFLINE", "The profile runtime disconnected.", retryable=True
                    ))
            if restarting:
                self._follow_restart(runtime)
            elif reconnecting:
                self._follow_restart(runtime, same_instance=True)
            elif owns_runtime:
                await self._close_runtime(runtime)

    def _resolve_rpc(self, runtime: _Runtime, frame: dict[str, Any]) -> None:
        future = runtime.pending.get(str(frame.get("id") or ""))
        if future is None or future.done():
            return
        error = frame.get("error")
        if isinstance(error, dict):
            future.set_exception(ProfileHostError(
                str(error.get("code") or "PROFILE_RPC_FAILED"),
                _safe_rpc_error_message(error.get("message")),
                retryable=bool(error.get("retryable", False)),
            ))
        else:
            future.set_result(frame.get("result"))

    async def _handle_event(self, runtime: _Runtime, event: str, data: Any) -> None:
        await self._handle_profile_event(runtime.profile, event, data, runtime=runtime)

    async def _handle_runtime_event(self, runtime: _Runtime, frame: dict) -> None:
        """Validate the source before it can update waiters, audits or rooms."""
        from flowly.live_voice.authority import HOST_OWNER, VoiceAuthorityError, request_owner_scope
        from flowly.live_voice.event_transport import ProfileEventVerifier
        from flowly.live_voice.events import EventAccess, event_access_scope
        from flowly.profile import describe_profile
        from flowly.session.ownership import SessionAccessError

        try:
            directory = describe_profile(runtime.profile).path / 'sessions'
            if 'voice-owner-events-v1' in runtime.capabilities:
                if runtime.event_authority is None:
                    runtime.event_authority = ProfileEventVerifier(runtime.instance_id, key=runtime.voice_parent_key)
                event = runtime.event_authority.verify(frame, sessions_dir=directory)
                access = event.access
            else:
                # A legacy runtime cannot attest any owned session. Shared
                # sessions continue to work without projecting reader identity.
                data = frame.get('data')
                key = (data.get('sessionKey') or data.get('session_key')) if isinstance(data, dict) else None
                with request_owner_scope(HOST_OWNER):
                    access = EventAccess.capture(key, sessions_dir=directory) if key else EventAccess(owner=HOST_OWNER)
                if any(scope.owner is not None for scope in access.scopes):
                    return
                event = frame
            owner = access.producer()
            if not access.permits(owner):
                return
        except (VoiceAuthorityError, SessionAccessError, OSError, ValueError) as exc:
            reason = getattr(exc, 'reason', '') or type(exc).__name__
            logger.warning('Profile event authority could not be verified for {}: {} ({})',
                           runtime.profile, reason, frame.get('event') or '?')
            # What it said is gone, and it may have been the request for an
            # approval or an answer (2026-11-17: the agent then waited on one
            # nobody saw). What the bot waits on is read again from the bot.
            self._schedule_attention_refresh(runtime)
            return
        with request_owner_scope(owner), event_access_scope(access):
            await self._handle_event(runtime, str(event.get('event') or ''), event.get('data'))

    async def handle_primary_frame(self, frame: dict[str, Any]) -> None:
        """Consume a frame from the host gateway's private in-process client."""
        from flowly.live_voice.authority import HOST_OWNER, VoiceAuthorityError, request_owner_scope
        from flowly.live_voice.events import (
            EventAccess,
            ScopedEvent,
            current_event_access,
            event_access_scope,
        )

        if frame.get('type') != 'event':
            return
        access = frame.access if isinstance(frame, ScopedEvent) else current_event_access()
        if access is None:
            data = frame.get('data')
            key = (data.get('sessionKey') or data.get('session_key')) if isinstance(data, dict) else None
            with request_owner_scope(HOST_OWNER):
                access = EventAccess.capture(key)
        try:
            owner = access.producer()
            if not access.permits(owner):
                return
        except VoiceAuthorityError:
            return
        with request_owner_scope(owner), event_access_scope(access):
            await self._handle_primary_frame_event(frame)

    async def announce_primary_objectives(self, data: dict[str, Any]) -> None:
        """The main agent's goals changed: tell every app showing this host.

        Unlike the main agent's other events this needs no lease: it carries
        no content, and a remote goals panel that reads them only through
        ``profiles.rpc`` holds none (``flowly/objectives/events.py``).
        """
        await self._emit("default", "objectives.changed", data)

    async def _handle_primary_frame_event(self, frame: dict[str, Any]) -> None:
        if frame.get("type") == "event":
            payload = frame.get("data")
            if not isinstance(payload, dict):
                return
            if frame.get("event") == "objectives.changed":
                # Announced once by the runtime (announce_primary_objectives).
                return
            session_key = str(payload.get("sessionKey") or "")
            run_id = str(payload.get("runId") or "")
            if not self._default_event_leases and (
                ("default", session_key) not in self._broker_sessions
                and ("default", session_key) not in self._interactive_task_sessions
                and ("default", run_id) not in self._broker_waiters
                and ("default", run_id) not in self._terminal_events
                and not self._rooms.accepts_event("default", session_key, run_id)
                and not (
                    self._workflows is not None
                    and self._workflows.accepts_event("default", session_key, run_id)
                )
            ):
                return
            await self._handle_profile_event(
                "default",
                str(frame.get("event") or ""),
                payload,
            )

    async def _handle_profile_event(
        self,
        profile: str,
        event: str,
        data: Any,
        *,
        runtime: _Runtime | None = None,
    ) -> None:
        payload = data if isinstance(data, dict) else {}
        run_id = str(payload.get("runId") or "")
        session_key = str(payload.get("sessionKey") or "")
        from flowly.session.keys import is_subagent_thread

        if is_subagent_thread(session_key):
            # A subagent's running turn, live, for whoever watches it: not the
            # agent's own turn (no busy state, no waits it settles, no roster
            # activity, no attention refresh) and never a group's.
            if runtime is not None:
                runtime.last_used_at = time.time()
            await self._emit(profile, event, payload)
            return
        if event == "cron.completed" and profile != "default":
            # Push belongs to the primary host, independently of phone sockets
            # or Desktop windows. Keep network I/O off the runtime reader.
            self._spawn_background(
                self._notify_cron_completion({
                    "name": profile,
                    "jobId": payload.get("jobId"),
                    "runId": payload.get("runId"),
                }),
                name=f"profile-cron-push:{profile}:{run_id}",
            )
        if event == "agenda.delivered" and profile != "default":
            # A message the agent wrote first: the phone rings from here, the
            # primary host, which holds the device registrations.
            self._spawn_background(
                self._notify_agenda_delivery({"name": profile, "itemId": payload.get("itemId")}),
                name=f"profile-agenda-push:{profile}:{payload.get('itemId')}",
            )
        internal_turn = bool(self._broker_sessions.get((profile, session_key)))
        if internal_turn or (profile, session_key) in self._interactive_task_sessions:
            self._capture_task_audit_event(profile, session_key, event, payload)
        if runtime is not None and event == "agent" and run_id:
            runtime.active_runs.add(run_id)
        if event == "chat" and run_id:
            if payload.get("state") in ("final", "aborted", "error"):
                self._cancel_profile_message_requests(profile, session_key, run_id)
                if runtime is not None:
                    runtime.active_runs.discard(run_id)
                key = (profile, run_id)
                waiter = self._broker_waiters.get(key)
                if (waiter is not None or (profile, session_key) in self._broker_sessions
                        or (profile, session_key) in self._interactive_task_sessions):
                    self._terminal_events[key] = payload
                    if len(self._terminal_events) > 256:
                        self._terminal_events.pop(next(iter(self._terminal_events)))
                if waiter is not None and not waiter.done():
                    # Cached and awaited terminals must use the same consumer
                    # validation, regardless of whether the event beat the ACK.
                    waiter.set_result(payload)
            elif runtime is not None:
                runtime.active_runs.add(run_id)
        if runtime is not None:
            runtime.last_used_at = time.time()
            if event in _ATTENTION_EVENTS or (
                event == "chat" and payload.get("state") in _ATTENTION_CHAT_STATES
            ):
                self._schedule_attention_refresh(runtime)
        if not internal_turn:
            # Before the group-room hand-off: an agent working in a group is
            # still that agent working, and its character shows it.
            turn = self._roster_turn(profile, event, payload)
            if turn is not None:
                await self._emit(profile, "tool.activity", turn)
            activity = _tool_activity(event, payload)
            if activity is not None:
                await self._emit(profile, "tool.activity", activity)
        # A workflow step's conversation is the service's: its turn's events,
        # approvals and questions go to the run, never out as the agent's own
        # (and never to the auto-deny below). ``subagent.*`` events are read
        # by the code runner and still go out to the session lists.
        workflows = self._workflows
        if workflows is not None and await workflows.handle_profile_event(profile, event, payload):
            return
        if await self._rooms.handle_profile_event(profile, event, payload):
            return
        if event == "exec.approval.requested" and payload.get("id"):
            if internal_turn:
                self._spawn_background(self._resolve_internal_prompt(
                    profile,
                    "exec.approval.resolve",
                    {"id": payload["id"], "decision": "deny"},
                ), name=f"profile-approval:{profile}")
        elif event == "agent.clarify.requested" and payload.get("id"):
            if internal_turn:
                self._spawn_background(self._resolve_internal_prompt(
                    profile,
                    "agent.clarify.resolve",
                    {
                        "id": payload["id"],
                        "answer": (
                            "Return the question to the source bot; no user is attached "
                            "to this internal turn."
                        ),
                    },
                ), name=f"profile-clarify:{profile}")
        # Internal collaboration and Board-worker sessions are deliberately
        # absent from public session lists. Their live events must be private
        # too, otherwise remote clients can momentarily render hidden turns or
        # count them as user conversations. The primary Board publishes the
        # durable task state and completion notification instead.
        if not internal_turn:
            await self._emit(profile, event, payload)

    def _roster_turn(self, profile: str, event: str, payload: dict[str, Any]) -> dict[str, str] | None:
        """``{"phase": "turn", "scope": …}`` the first time a conversation's
        turn shows life, so the roster draws the agent at work from the start
        of its turn rather than from its first tool call. A turn's end
        (``idle``) forgets the conversation. Clients that predate the phase
        ignore it."""
        scope = payload.get("sessionKey")
        if not isinstance(scope, str) or not scope.strip():
            return None
        scope = scope[:512]
        key = (profile, scope)
        if event == "chat" and payload.get("state") in ("final", "aborted", "error"):
            self._roster_turns.pop(key, None)
            return None
        alive = event in ("agent", "tool.start") or (
            event == "chat" and payload.get("state") in ("iteration_step", "tool_progress", "run_started")
        )
        if not alive or key in self._roster_turns:
            return None
        self._roster_turns[key] = None
        while len(self._roster_turns) > 512:
            self._roster_turns.pop(next(iter(self._roster_turns)))
        return {"phase": "turn", "scope": scope}

    def _capture_task_audit_event(
        self,
        profile: str,
        session_key: str,
        event: str,
        payload: dict[str, Any],
    ) -> None:
        """Accumulate sanitized lifecycle metadata for a Board turn."""
        audit = self._task_audit_sessions.get((profile, session_key))
        if audit is None:
            return
        if event == "chat" and payload.get("state") in ("final", "aborted", "error"):
            if audit.get("awaitingGoal"):
                # A turn terminal is not a task terminal while a standing goal
                # may still be evaluating or scheduling its next turn.
                return
            state = _profile_terminal_state(payload)
            if state == "final" and not _profile_reply_text(payload.get("message")):
                state = "error"
            audit["endedAt"] = time.time()
            audit["outcome"] = "ok" if state == "final" else state
            if state != "final":
                audit["error"] = "The assigned agent run ended before completion."
            return
        if event not in ("tool.start", "tool.complete"):
            return
        tool_call_id = str(payload.get("toolCallId") or "")
        trace = audit.setdefault("toolTrace", [])
        if event == "tool.start":
            args = payload.get("args")
            try:
                args_bytes = len(json.dumps(args, separators=(",", ":")).encode())
            except (TypeError, ValueError):
                args_bytes = None
            trace.append({
                "id": tool_call_id,
                "tool": str(payload.get("name") or "") or None,
                "args_bytes": args_bytes,
                "status": "running",
                "duration_ms": None,
            })
            if len(trace) > 256:
                del trace[:-256]
            return
        entry = next(
            (item for item in reversed(trace) if item.get("id") == tool_call_id),
            None,
        )
        if entry is None:
            entry = {
                "id": tool_call_id,
                "tool": str(payload.get("name") or "") or None,
                "args_bytes": None,
            }
            trace.append(entry)
        entry["status"] = "ok" if payload.get("success") else "error"
        duration = payload.get("durationMs")
        entry["duration_ms"] = duration if isinstance(duration, int) else None

    async def _notify_agenda_delivery(self, params: dict[str, Any]) -> None:
        try:
            await self.dispatch("profiles.agenda.notify", params)
        except Exception:
            # Notification failures must not break the runtime event reader.
            logger.warning("Profile agenda push could not be dispatched for {}", params.get("name"))

    async def _notify_cron_completion(self, params: dict[str, Any]) -> None:
        try:
            await self.dispatch("profiles.cron.notify", params)
        except Exception:
            # Notification failures must not break the runtime event reader.
            logger.warning("Profile cron push could not be dispatched for {}", params.get("name"))

    def _schedule_attention_refresh(self, runtime: _Runtime) -> None:
        """Re-read what this bot waits on, soon, if its runtime can say.

        Events only say *that* something may have changed; the runtime's
        ``sessions.attention`` says what is true, so a missed or reordered
        event cannot leave a stale badge behind. Never starts a runtime.
        """
        if _ATTENTION_CAPABILITY not in runtime.capabilities:
            return
        runtime.attention_dirty = True
        if runtime.attention_task is None or runtime.attention_task.done():
            runtime.attention_task = asyncio.create_task(
                self._refresh_attention(runtime),
                name=f"profile-attention:{runtime.profile}",
            )
            self._background_tasks.add(runtime.attention_task)
            runtime.attention_task.add_done_callback(self._background_tasks.discard)

    async def _refresh_attention(self, runtime: _Runtime) -> None:
        while runtime.attention_dirty:
            await asyncio.sleep(_ATTENTION_DEBOUNCE_SECONDS)
            runtime.attention_dirty = False
            if self._runtimes.get(runtime.profile) is not runtime or not self._runtime_is_open(runtime):
                return
            # A status read is not use; it must not keep an idle bot alive.
            last_used_at = runtime.last_used_at
            try:
                result = await self._rpc(runtime, "sessions.attention", {}, _ATTENTION_RPC_TIMEOUT_SECONDS)
            except Exception as exc:  # noqa: BLE001 — a failed read keeps the last answer
                logger.debug("Profile attention unavailable for {}: {}", runtime.profile, exc)
                continue
            finally:
                runtime.last_used_at = last_used_at
            if self._runtimes.get(runtime.profile) is not runtime:
                return
            before = most_urgent(runtime.attention)
            runtime.attention = _clean_attention(result)
            after = most_urgent(runtime.attention)
            if after != before:
                await self._emit(runtime.profile, "needsInput", {"needsInput": after})

    def _spawn_background(self, coroutine: Awaitable[Any], *, name: str) -> None:
        task = asyncio.create_task(coroutine, name=name)
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def _resolve_internal_prompt(
        self,
        profile: str,
        method: str,
        params: dict[str, Any],
    ) -> None:
        try:
            await self._target_rpc(profile, method, params, 30)
        except Exception:
            logger.debug("Could not auto-resolve internal {} for {}", method, profile)

    async def _handle_broker_request(self, source: _Runtime, frame: dict[str, Any]) -> None:
        request_id = str(frame.get("id") or "")
        key = (source.profile, request_id)
        if key in self._profile_message_requests:
            # The original request will respond on this socket. A repeated
            # frame must not execute the same message a second time.
            return
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        task = asyncio.current_task()
        assert task is not None
        self._profile_message_requests[key] = (
            str(params.get("sourceSessionKey") or ""),
            str(params.get("sourceRunId") or ""),
            task,
        )
        try:
            await self._respond_to_broker_request(source, frame)
        finally:
            self._profile_message_requests.pop(key, None)

    def _cancel_profile_message_requests(
        self, profile: str, session_key: str | None = None, run_id: str | None = None,
    ) -> None:
        for (source, _request_id), (session, run, task) in tuple(self._profile_message_requests.items()):
            if source != profile or (session_key is not None and session != session_key):
                continue
            # Older controllers omit sourceRunId. Never cancel by session
            # alone: a late terminal from the previous turn can arrive after
            # the next turn has already started in that same conversation.
            if run_id is not None and run != run_id:
                continue
            task.cancel()

    async def _respond_to_broker_request(self, source: _Runtime, frame: dict[str, Any]) -> None:
        request_id = str(frame.get("id") or "")
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        try:
            result = await self._broker(source.profile, {**params, "requestId": request_id})
            response = {"type": "profile_message_result", "id": request_id, "result": result}
        except ProfileHostError as exc:
            response = {
                "type": "profile_message_result",
                "id": request_id,
                "error": {"code": exc.code, "message": exc.message},
            }
        except Exception:
            logger.exception("Profile collaboration failed for {}", source.profile)
            response = {
                "type": "profile_message_result",
                "id": request_id,
                "error": {
                    "code": "PROFILE_COLLABORATION_FAILED",
                    "message": "The bot collaboration could not be completed.",
                },
            }
        try:
            if not source.ws.closed:
                await source.ws.send_json(response)
        except Exception:
            logger.debug("Profile collaboration result could not return to {}", source.profile)

    async def _handle_shared_service_request(
        self,
        source: _Runtime,
        frame: dict[str, Any],
    ) -> None:
        """Forward one closed-vocabulary request to the primary runtime."""
        from flowly.shared_service import SharedServiceError, validate_shared_service_request

        request_id = str(frame.get("id") or "")
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        try:
            if str(params.get("sourceProfile") or "").strip() != source.profile:
                raise SharedServiceError(
                    "SHARED_SOURCE_INVALID",
                    "Shared service source failed validation.",
                )
            canonical = validate_shared_service_request(params)
            if self._primary_rpc is None:
                raise SharedServiceError(
                    "SHARED_BROKER_UNAVAILABLE",
                    "The primary shared-service broker is unavailable.",
                )
            async with self._shared_service_locks.setdefault(
                str(canonical["service"]), asyncio.Lock()
            ):
                result = await self._primary_rpc("shared.invoke", canonical, 600)
            response = {
                "type": "shared_service_result",
                "id": request_id,
                "result": result,
            }
        except SharedServiceError as exc:
            response = {
                "type": "shared_service_result",
                "id": request_id,
                "error": {"code": exc.code, "message": exc.message},
            }
        except ProfileHostError as exc:
            response = {
                "type": "shared_service_result",
                "id": request_id,
                "error": {"code": exc.code, "message": exc.message},
            }
        except Exception:
            logger.exception("Shared service failed for {}", source.profile)
            response = {
                "type": "shared_service_result",
                "id": request_id,
                "error": {
                    "code": "SHARED_SERVICE_FAILED",
                    "message": "The shared service operation could not be completed.",
                },
            }
        try:
            if not source.ws.closed:
                await source.ws.send_json(response)
        except Exception:
            logger.debug("Shared service result could not return to {}", source.profile)

    async def _handle_workflow_request(self, source: _Runtime, frame: dict[str, Any]) -> None:
        """A named agent's ``workflow`` tool call, read from this host's own connection to it.

        Only frames on ``source.ws`` reach here: the socket this host opened
        to that agent's gateway with the agent's token, which no app, relay
        or other agent writes to. The service is called as the agent, with
        the agent tool's methods only, in a fresh context (no account scope).
        """
        from flowly.agent.tools.workflow import AGENT_METHODS, NOT_SERVED, detached

        request_id = str(frame.get("id") or "")
        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        method = params.get("method")
        call_params = params.get("params")
        try:
            service = self._workflows
            if self._closed or service is None:
                raise ProfileHostError("UNAVAILABLE", NOT_SERVED, retryable=True)
            if method not in AGENT_METHODS:
                raise ProfileHostError("METHOD_NOT_ALLOWED", "This workflow operation is not available to an agent.")
            if not isinstance(call_params, dict):
                raise ProfileHostError("INVALID", "A workflow call's parameters must be an object.")
            logger.info("[Workflows] Agent {} calls {}", source.profile, method)
            result = await detached(
                service.dispatch, method, call_params, by="agent", agent=source.profile)
            response: dict[str, Any] = {"type": "workflow_result", "id": request_id, "result": result}
        except ProfileHostError as exc:
            details = getattr(exc, "details", None)
            response = {"type": "workflow_result", "id": request_id, "error": {
                "code": exc.code, "message": exc.message, "retryable": exc.retryable,
                "details": dict(details) if isinstance(details, dict) else {},
            }}
        except Exception:
            logger.exception("Workflow call from {} failed", source.profile)
            response = {"type": "workflow_result", "id": request_id, "error": {
                "code": "UNAVAILABLE", "message": "The workflow call could not be completed. Try again in a moment.",
                "retryable": True, "details": {},
            }}
        try:
            if not source.ws.closed:
                await source.ws.send_json(response)
        except Exception:
            logger.debug("Workflow result could not return to {}", source.profile)

    async def _broker(self, source_profile: str, params: dict[str, Any]) -> dict[str, Any]:
        if self._closed:
            raise ProfileHostError("PROFILE_HOST_UNAVAILABLE", "The agent host is stopping.")
        if str(params.get("sourceProfile") or "").strip() != source_profile:
            raise ProfileHostError("PROFILE_SOURCE_INVALID", "Profile message source failed validation.")
        target = str(params.get("targetProfile") or "").strip()
        message = str(params.get("message") or "").strip()
        source_session = str(params.get("sourceSessionKey") or "").strip()
        raw_hop = params.get("hop")
        if not isinstance(raw_hop, int) or isinstance(raw_hop, bool):
            raise ProfileHostError("PROFILE_CONTEXT_INVALID", "Profile collaboration context is invalid.")
        hop = raw_hop
        correlation_id = str(params.get("correlationId") or uuid.uuid4())
        available = {profile.name for profile in list_profiles()}
        if target not in available:
            # The caller was asked for an id and may still arrive with the name
            # the user said. Accept it when exactly one bot answers to it —
            # display names are not unique, and two bots called Friday must
            # produce an error rather than a coin flip about which one gets the
            # message.
            resolved = resolve_profile_reference(target)
            if resolved is None:
                raise ProfileHostError("PROFILE_NOT_FOUND", f"Unknown profile '{target}'.")
            target = resolved
        if target == source_profile:
            raise ProfileHostError("PROFILE_SELF_MESSAGE", "A profile cannot message itself.")
        if not message or len(message) > MAX_PROFILE_MESSAGE_CHARS:
            raise ProfileHostError("PROFILE_MESSAGE_INVALID", "Profile message must contain 1–32,000 characters.")
        if (
            not source_session
            or len(source_session) > 256
            or not correlation_id
            or len(correlation_id) > 128
            or hop < 1
            or hop > MAX_PROFILE_HOPS
        ):
            raise ProfileHostError("PROFILE_CONTEXT_INVALID", "Profile collaboration context is invalid.")
        source_session_id = hashlib.sha256(source_session.encode()).hexdigest()[:16]
        target_session = f"desktop:profile-inbox:{source_profile}:{source_session_id}"
        target_lock = self._broker_target_locks.setdefault(target, asyncio.Lock())
        if hop > 1 and target_lock.locked():
            # Nested requests must never wait behind a target that may itself
            # be waiting for this source. This also breaks cross-run cycles.
            raise ProfileHostError(
                "PROFILE_COLLABORATION_BUSY",
                f"Profile '{target}' is already handling another agent request.",
                retryable=True,
            )
        async with target_lock:
            if self._closed:
                raise ProfileHostError("PROFILE_HOST_UNAVAILABLE", "The agent host is stopping.")
            return await self._run_broker_turn(
                source_profile=source_profile,
                source_session=source_session,
                target=target,
                target_session=target_session,
                message=message,
                correlation_id=correlation_id,
                hop=hop,
                available=available,
                request_id=str(params.get("requestId") or uuid.uuid4()),
            )

    async def _run_broker_turn(
        self,
        *,
        source_profile: str,
        source_session: str = "",
        target: str,
        target_session: str,
        message: str,
        correlation_id: str,
        hop: int,
        available: set[str],
        request_id: str,
    ) -> dict[str, Any]:
        self._broker_sessions[(target, target_session)] = correlation_id
        # A correlation describes the parent turn, not one message. Distinct
        # calls in that turn must not reuse a child's idempotency/run key.
        run_id = "profile-" + hashlib.sha256(
            f"{source_profile}:{target_session}:{request_id}".encode()
        ).hexdigest()[:32]
        try:
            accepted = await self._target_rpc(target, "chat.send", {
                "sessionKey": target_session,
                "message": message,
                "thinking": False,
                "idempotencyKey": run_id,
                "profileDirectory": sorted(available),
                "profileMentions": [],
                "profileMessageContext": {
                    "sourceProfile": source_profile,
                    "correlationId": correlation_id,
                    "hop": hop,
                },
                "allowedTools": list(_SAFE_DELEGATED_TOOLS),
                "turnOrigin": "profile",
            }, 60)
            run_id = str((accepted or {}).get("runId") or "")
            if not run_id:
                raise ProfileHostError(
                    "PROFILE_COLLABORATION_FAILED",
                    "Target profile did not accept the collaboration turn.",
                )
            # correlationId: the source's turn, which groups its messages to one agent.
            # targetSessionKey: the private inbox session the target answers in.
            exchange = {"exchangeId": run_id, "correlationId": correlation_id, "source": source_profile,
                        "target": target, "sourceSessionKey": source_session,
                        "targetSessionKey": target_session}
            await self._emit_exchange(target, {**exchange, "phase": "started", "message": message})
            try:
                reply = await self._await_broker_reply(target, run_id)
            except asyncio.CancelledError:
                await self._emit_exchange(target, {**exchange, "phase": "ended", "outcome": "aborted"})
                raise
            except ProfileHostError as exc:
                await self._emit_exchange(target, {**exchange, "phase": "ended", "outcome": "error",
                                                   "errorCode": exc.code})
                raise
            await self._emit_exchange(target, {**exchange, "phase": "ended", "outcome": "replied",
                                               "reply": reply})
            return {
                "ok": True,
                "targetProfile": target,
                "runId": run_id,
                "response": reply,
                "correlationId": correlation_id,
                "hop": hop,
            }
        except asyncio.CancelledError:
            # Also use the requested id if cancellation won the race with the
            # ACK. The gateway may already have accepted and started that run.
            await self._abort_broker_turn(target, run_id)
            raise
        finally:
            self._broker_sessions.pop((target, target_session), None)

    async def _emit_exchange(self, target: str, data: dict[str, Any]) -> None:
        """One message between two agents, for the apps (``agent.exchange``).

        The inbox turn itself stays private (its live events never leave the
        host); this is the exchange's record: who asked whom what, and what came
        back. ``started`` once the target took it, ``ended`` with its outcome.
        Sent under the target, the agent that is now working. Kept here too
        (flowly/session/exchanges.py), and its rows told to the two agents'
        chats (``chat.card``): a home that keeps no chats on the Flowly
        server has them from here alone."""
        stamped = {**data, "at": math.ceil(time.time() * 1000)}
        await self._emit(target, "agent.exchange", stamped)
        self._keep_exchange_soon(stamped)

    def _keep_exchange_soon(self, exchange: dict[str, Any]) -> None:
        """Kept after the ones before it, never in the exchange's way (its reply is awaited at once)."""
        before = getattr(self, "_exchange_records", None)

        async def keep() -> None:
            if before is not None:
                with contextlib.suppress(BaseException):
                    await before
            await self._keep_exchange(exchange)

        self._exchange_records = asyncio.create_task(keep())

    async def _keep_exchange(self, exchange: dict[str, Any]) -> None:
        from flowly.session.cards import announce
        from flowly.session.exchanges import record_exchange

        try:
            put = await asyncio.to_thread(record_exchange, exchange, main=_exchange_sessions("default"),
                                          chat_of=_exchange_chat)
        except Exception:  # noqa: BLE001 - the exchange itself goes on; only its record is missing
            logger.exception("Agent exchange not kept")
            return
        for profile, key, card in put:
            data = {"sessionKey": key, "card": card}
            if profile == "default":
                await announce(key, card)
            else:
                await self._emit(profile, "chat.card", data)

    async def _await_broker_reply(self, target: str, run_id: str) -> str:
        """The target's reply text, or a ProfileHostError (timeout, error, empty)."""
        key = (target, run_id)
        terminal = self._terminal_events.pop(key, None)
        if terminal is None:
            waiter = asyncio.get_running_loop().create_future()
            self._broker_waiters[key] = waiter
            try:
                terminal = await asyncio.wait_for(waiter, timeout=600)
            except asyncio.TimeoutError as exc:
                await self._abort_broker_turn(target, run_id)
                raise ProfileHostError(
                    "PROFILE_RESPONSE_TIMEOUT",
                    f"Profile '{target}' did not respond in time.",
                ) from exc
            finally:
                self._broker_waiters.pop(key, None)
                self._terminal_events.pop(key, None)
        _check_profile_terminal(terminal)
        response = _profile_reply_text(terminal.get("message"))
        if not response:
            raise ProfileHostError(
                "PROFILE_EMPTY_RESPONSE",
                f"Profile '{target}' returned an empty response.",
            )
        return response

    async def _abort_broker_turn(self, target: str, run_id: str) -> None:
        try:
            await asyncio.wait_for(
                self._target_rpc(target, "chat.abort", {"runId": run_id}, 30),
                timeout=30,
            )
        except Exception:
            logger.debug("Could not abort cancelled profile collaboration {}", run_id)

    def _check_rpc_profile_identity(self, name: str, expected_bot_id: str) -> None:
        if _public_profile(name).get("botId") != expected_bot_id:
            raise ProfileHostError("PROFILE_IDENTITY_CHANGED", "The selected profile identity changed.")

    async def _profile_artifacts(
        self, name: str, method: str, params: dict[str, Any], timeout: float,
    ) -> Any:
        """A named agent's artifacts: the ones it created in the primary's shared
        store (shared_service.py writes ``createdByProfile``). Another agent's
        artifact answers NOT_FOUND, as a missing one does."""
        if self._primary_rpc is None:
            raise ProfileHostError(
                "DEFAULT_PROFILE_UNAVAILABLE", "Artifacts are not available right now.", retryable=True,
            )
        forwarded = {key: value for key, value in params.items() if key not in {"expectedBotId", "expectedHostId"}}
        if method == "artifacts.list":
            # The primary pages the whole store; read on until this agent's page is full.
            try:
                limit = max(1, min(int(forwarded.get("limit", 50) or 50), _ARTIFACT_PAGE))
                skip = max(0, int(forwarded.get("offset", 0) or 0))
            except (TypeError, ValueError):
                raise ProfileHostError("INVALID_PARAMS", "Artifact paging is invalid.") from None
            mine: list[dict[str, Any]] = []
            for page in range(_ARTIFACT_PAGES):
                result = await self._primary_rpc(
                    method, {**forwarded, "limit": _ARTIFACT_PAGE, "offset": page * _ARTIFACT_PAGE}, timeout,
                )
                rows = result.get("artifacts") if isinstance(result, dict) else None
                if not isinstance(rows, list):
                    break
                mine += [row for row in rows if _artifact_creator(row) == name]
                if len(rows) < _ARTIFACT_PAGE or len(mine) >= skip + limit:
                    break
            return {"artifacts": mine[skip:skip + limit]}
        artifact_id = forwarded.get("id")
        if not isinstance(artifact_id, str) or not artifact_id:
            raise ProfileHostError("INVALID_PARAMS", "An artifact id is required.")
        found = await self._primary_rpc("artifacts.get", {"id": artifact_id, "limit": 1}, timeout)
        artifact = found.get("artifact") if isinstance(found, dict) else None
        if not isinstance(artifact, dict) or _artifact_creator(artifact) != name:
            raise ProfileHostError("NOT_FOUND", "Artifact not found")
        return await self._primary_rpc(method, forwarded, timeout)

    async def _target_rpc(
        self,
        target: str,
        method: str,
        params: dict[str, Any],
        timeout: float,
        *,
        expected_bot_id: str | None = None,
        if_running: bool = False,
    ) -> Any:
        expected = params.get('expectedBotId')
        if expected is not None and ensure_profile_bot_id(target).bot_id != expected:
            raise ProfileHostError('PROFILE_IDENTITY_CHANGED', 'The selected agent has changed.')
        if target == "default":
            if expected_bot_id is not None:
                self._check_rpc_profile_identity(target, expected_bot_id)
            if self._primary_rpc is None:
                raise ProfileHostError(
                    "DEFAULT_PROFILE_UNAVAILABLE",
                    "The default profile is not available to bot collaboration.",
                    retryable=True,
                )
            return await self._primary_rpc(method, params, timeout)
        if method == "chat.abort":
            target_runtime = self._runtimes.get(target)
            if not self._runtime_is_open(target_runtime):
                # Stop is never a reason to start or restart an agent.
                return {"aborted": False, "offline": True}
        elif if_running:
            target_runtime = self._runtimes.get(target)
            if not self._runtime_is_open(target_runtime):
                # A read that follows an agent in the background never wakes it.
                raise ProfileHostError("PROFILE_NOT_RUNNING", "The agent is not running.")
        else:
            target_runtime = await self._ensure_runtime(target)
        # Runtime startup can yield while a profile is deleted/re-created.
        # Recheck immediately before sending to the captured runtime socket.
        if expected_bot_id is not None:
            self._check_rpc_profile_identity(target, expected_bot_id)
        if expected is not None and ensure_profile_bot_id(target).bot_id != expected:
            raise ProfileHostError('PROFILE_IDENTITY_CHANGED', 'The selected agent has changed.')
        if params.get("groupTalk") and GROUP_TALK_CAPABILITY not in target_runtime.capabilities:
            # It would answer with every tool it has. Asked before it is called:
            # nobody may be watching, and a turn that began has already acted.
            raise ProfileHostError(
                "ROOM_MEMBER_FAILED", "This agent runs an older version of Flowly. Restart it to join."
            )
        result = await self._rpc(target_runtime, method, params, timeout)
        if method == "chat.send" and isinstance(result, dict):
            run_id = str(result.get("runId") or "")
            if run_id and (target, run_id) not in self._terminal_events:
                target_runtime.active_runs.add(run_id)
        return result

    async def _close_runtime(self, runtime: _Runtime, *, keep_process: bool = False) -> None:
        self._cancel_profile_message_requests(runtime.profile)
        for future in runtime.pending.values():
            if not future.done():
                future.set_exception(ProfileHostError("PROFILE_STOPPED", "The profile runtime was stopped."))
        runtime.pending.clear()
        current = asyncio.current_task()
        if runtime.attention_task and runtime.attention_task is not current:
            runtime.attention_task.cancel()
        runtime.attention = {}
        if runtime.reader_task and runtime.reader_task is not current:
            runtime.reader_task.cancel()
        await runtime.ws.close()
        await runtime.session.close()
        if runtime.owned and runtime.process is not None and not keep_process:
            await self._terminate_process(runtime.process)
        # A kept process keeps its pipes read, or a full one would block it.
        streams = () if keep_process else (runtime.stdout_task, runtime.stderr_task)
        tasks = [
            task for task in (runtime.reader_task, *streams)
            if task and task is not current
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _follow_restart(self, old: _Runtime, *, same_instance: bool = False) -> None:
        """Wait for a bot restarting itself in place, then take it back; or,
        with ``same_instance``, connect again to a bot whose link alone dropped.

        It counts as starting meanwhile, so a request for it waits for it
        instead of spawning a second process next to the one coming back.
        """
        name = old.profile
        task = asyncio.create_task(
            self._reattach_restarted(old, same_instance=same_instance), name=f"profile-restart:{name}"
        )
        self._starting[name] = task
        self._background_tasks.add(task)

        def done(finished: asyncio.Task[_Runtime]) -> None:
            self._background_tasks.discard(finished)
            if self._starting.get(name) is finished:
                self._starting.pop(name, None)
            if not finished.cancelled() and finished.exception() is not None:
                logger.warning("Profile runtime {} did not come back after restarting: {}", name, finished.exception())

        task.add_done_callback(done)

    async def _reattach_restarted(self, old: _Runtime, *, same_instance: bool = False) -> _Runtime:
        name = old.profile
        process = old.process
        await self._close_runtime(old, keep_process=True)
        attaching = False
        try:
            profile_dir = describe_profile(name).path
            deadline = time.monotonic() + _START_TIMEOUT_SECONDS
            while True:
                if self._closed:
                    raise ProfileHostError("HOST_STOPPED", "The profile host is shutting down.")
                if process is not None and process.returncode is not None:
                    raise ProfileHostError("PROFILE_START_FAILED", "The bot stopped while restarting.", retryable=True)
                # Read, never reconcile: reconciling retires a runtime this
                # host started, which the restarted one still is.
                lease = await asyncio.to_thread(read_runtime_lease, profile_dir)
                if (
                    lease
                    # A restart comes back as a new instance; a dropped link is still the same one.
                    and (str(lease.get("instanceId") or "") == old.instance_id) == same_instance
                    and (process is None or lease.get("pid") == process.pid)
                    and _lease_listening(lease)
                ):
                    attaching = True
                    try:
                        runtime = await self._attach_runtime(name, lease, recheck=read_runtime_lease)
                        break
                    except ProfileHostError as exc:
                        # Still too busy to answer (the stall that dropped the link): try again while there is time.
                        if not (same_instance and exc.retryable and time.monotonic() < deadline):
                            raise
                        attaching = False
                if time.monotonic() >= deadline:
                    raise ProfileHostError(
                        "PROFILE_START_FAILED", "The bot did not come back after restarting.", retryable=True
                    )
                await asyncio.sleep(_RESTART_POLL_SECONDS)
        except BaseException as exc:
            if old.owned and process is not None:
                await self._terminate_process(process)
            for task in (old.stdout_task, old.stderr_task):
                if task is not None:
                    task.cancel()
            # An attach reports its own failure.
            if not attaching and isinstance(exc, ProfileHostError) and exc.code != "HOST_STOPPED":
                await self._emit(name, "error", {"message": exc.message})
            raise
        runtime.owned = old.owned
        runtime.process = process
        runtime.stdout_task = old.stdout_task
        runtime.stderr_task = old.stderr_task
        return runtime

    async def _terminate_process(self, process: asyncio.subprocess.Process) -> None:
        if process.returncode is not None:
            return
        try:
            if os.name != "nt" and process.pid:
                os.killpg(process.pid, signal.SIGTERM)
            else:
                process.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(process.wait(), _STOP_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            try:
                if os.name != "nt" and process.pid:
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            except ProcessLookupError:
                return
            await process.wait()

    def event_envelope(self, profile: str, event_type: str, data: Any) -> dict[str, Any]:
        """One agent's event as every transport carries it (``profile.event``'s data)."""
        bot_id = ""
        if isinstance(data, dict):
            bot_id = str(data.get("botId") or "")
        if not bot_id:
            try:
                bot_id = str(_public_profile(profile).get("botId") or "")
            except (FileNotFoundError, ValueError):
                pass
        return {
            "hostId": self.host_id,
            "profile": profile,
            "botId": bot_id,
            "type": event_type,
            "data": data,
        }

    def person_message_envelope(
        self, profile: str, session_key: str, params: Any, receipt: Any,
    ) -> dict[str, Any] | None:
        """A person's message a named agent just took in one of its chats, for the chat's other views.

        Every view bound to the chat hears the agent's reply; the person's
        words went only to the app that sent them, so another app showed the
        reply under no question until it read the history again. Told as the
        run's ``user`` state, the shape the main agent's chat has
        (``GatewayServer._tell_other_views``). None for a resend (told the
        first time), a message with no words, or the main agent (its own
        gateway tells its views).
        """
        if profile in ("", "default") or not session_key:
            return None
        if not isinstance(params, dict) or not isinstance(receipt, dict) or receipt.get("replayed") is True:
            return None
        run_id = str(receipt.get("runId") or "")
        text = params.get("message")
        if not run_id or not isinstance(text, str) or not text.strip():
            return None
        return self.event_envelope(profile, "chat", {
            "state": "user",
            "runId": run_id,
            "sessionKey": session_key,
            "message": {"role": "user", "content": [{"type": "text", "text": text}]},
        })

    async def _emit(self, profile: str, event_type: str, data: Any) -> None:
        subscribers = tuple(self._event_subscribers.values())
        if not subscribers:
            return
        envelope = self.event_envelope(profile, event_type, data)
        for callback in subscribers:
            try:
                await callback(envelope)
            except Exception:
                logger.exception("Profile host event callback failed")

    async def _emit_room(self, data: dict[str, Any]) -> None:
        """Publish one host-owned group update to every attached transport.

        A group is reachable over more than one transport at once — a desktop
        on the gateway socket and a phone on the relay are ordinary — so this
        is a fan-out rather than a single sink. One consumer raising must not
        cost the others their update, which is why each is called in its own
        try.
        """
        envelope = {"hostId": self.host_id, **data}
        for callback in list(self._room_event_subscribers.values()):
            try:
                await callback(envelope)
            except Exception:
                logger.exception("Profile room event callback failed")

    # ── workflows ───────────────────────────────────────────────────

    async def _emit_workflow(self, data: dict[str, Any]) -> None:
        """Publish one ``profile.workflow`` payload, with this host's id, to every transport."""
        envelope = {"hostId": self.host_id, **data}
        for callback in list(self._workflow_event_subscribers.values()):
            try:
                await callback(envelope)
            except Exception:
                logger.exception("Profile workflow event callback failed")

    async def _deliver_workflow_message(
        self, target: dict[str, Any], text: str, files: list[str],
    ) -> dict[str, Any]:
        """A ``send`` step's delivery: ``{"delivered": True, "where"}`` only when it plainly went.

        A channel target goes through the agent that owns the channel, with
        the host-only ``runtime.workflow.deliver`` (the main agent through
        this gateway's private socket, a named agent signed as its parent);
        that agent hands it to its running channel adapter. A ``devices``
        target is a notification to the owner's phones. Anything less than a
        confirmed delivery is ``{"delivered": False, "error": <sentence>}``,
        which fails the step; nothing here sends twice.
        """
        if target.get("kind") == "devices":
            run = {key: target[key] for key in ("workflowId", "runId") if isinstance(target.get(key), str)}
            return await self._push_workflow_message(text, files, run)
        if target.get("kind") == "email":
            # From the main agent's Gmail, whose home this host runs in. The
            # owner has seen and allowed exactly this mail (runners/send.py).
            from flowly.integrations.gmail_send import send_approved

            return await send_approved(target, text, files)
        profile = str(target.get("profile") or "")
        channel = str(target.get("channel") or "")
        to = str(target.get("to") or "")
        params = {"channel": channel, "to": to, "text": text, "files": list(files)}
        try:
            if profile == "default":
                result = await self._target_rpc(profile, _WORKFLOW_DELIVER, params, _WORKFLOW_DELIVER_TIMEOUT_SECONDS)
            else:
                runtime = await self._ensure_runtime(profile)
                if WORKFLOW_DELIVER_CAPABILITY not in runtime.capabilities:
                    return {
                        "delivered": False,
                        "error": (
                            f'Agent "{profile}" runs an older Flowly that cannot send for a workflow. '
                            "Restart it, then run the step again."
                        ),
                    }
                result = await self._rpc(runtime, _WORKFLOW_DELIVER, params, _WORKFLOW_DELIVER_TIMEOUT_SECONDS)
        except ProfileHostError as exc:
            return {"delivered": False, "error": f'The message was not sent through agent "{profile}": {exc.message}'}
        except asyncio.TimeoutError:
            # Never retried on its own: the message may have gone out.
            return {
                "delivered": False,
                "error": f'Agent "{profile}" did not confirm the message in time; check {channel} before running it again.',
            }
        except (FileNotFoundError, ValueError):
            return {"delivered": False, "error": f'Agent "{profile}" no longer exists.'}
        if not isinstance(result, dict) or result.get("delivered") is not True:
            said = result.get("error") if isinstance(result, dict) else None
            return {
                "delivered": False,
                "error": said.strip() if isinstance(said, str) and said.strip()
                else f'Agent "{profile}" did not confirm that the message was sent.',
            }
        where = result.get("where")
        return {
            "delivered": True,
            "where": where.strip() if isinstance(where, str) and where.strip() else f"{channel} {to}",
        }

    async def _workflow_media_call(
        self, profile: str, method: str, params: dict[str, Any], timeout: float,
    ) -> Any:
        """A picture or video step's private call into its agent (``runtime.workflow.generate`` / ``.stop``).

        The main agent through this gateway's private socket, a named agent
        signed as its parent, as a ``send`` step's delivery goes. Raises
        ``NotSent`` when the call never left, so the step knows nothing was
        made; any other error is an answer that was lost. Taking up a job
        after a restart, and stopping one, never start an agent: a job it
        could know of runs only on a running one.
        """
        from flowly.workflows.runners.media import CAPABILITY, NotSent

        attaching = method != _WORKFLOW_GENERATE or params.get("attach") is True
        if profile == "default":
            try:
                return await self._target_rpc(profile, method, params, timeout)
            except ProfileHostError as exc:
                if exc.code == "DEFAULT_PROFILE_UNAVAILABLE":
                    raise NotSent("The main agent is not available right now; run the step again.") from exc
                raise
        if attaching:
            runtime = self._runtimes.get(profile)
            if not self._runtime_is_open(runtime):
                raise NotSent(f'Agent "{profile}" is not running.')
        else:
            try:
                runtime = await self._ensure_runtime(profile)
            except asyncio.CancelledError:
                raise
            except (FileNotFoundError, ValueError) as exc:
                raise NotSent(f'Agent "{profile}" no longer exists.') from exc
            except ProfileHostError as exc:
                raise NotSent(f'Agent "{profile}" could not be started: {exc.message}') from exc
        assert runtime is not None
        if CAPABILITY not in runtime.capabilities:
            raise NotSent(
                f'Agent "{profile}" runs an older Flowly that cannot make pictures or videos for a flow. '
                "Restart it, then run the step again."
            )
        try:
            return await self._rpc(runtime, method, params, timeout)
        except ProfileHostError as exc:
            # Refused before the frame was sent.
            if exc.code in ("PROFILE_OFFLINE", "VOICE_AUTH_UNAVAILABLE"):
                raise NotSent(f'Agent "{profile}" could not be reached; run the step again.') from exc
            raise

    async def _push_workflow_message(
        self, text: str, files: list[str], run: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        """A ``send`` step to the owner's devices: delivered when at least one phone took it.

        A notification cannot hold a file: it names the files, and ``run``
        (``workflowId`` and ``runId``) makes it open the run they are shown in.
        """
        from flowly.push import notifications

        said = text.strip()
        body = " ".join(part for part in (said, _files_sentence(files) if files else "") if part)
        notice = notifications.Notice(
            kind="workflow", key=notifications.unique_key("workflow-send"),
            title=notifications.agent_name(), body=body, data=dict(run or {}),
        )
        try:
            summary = await notifications.send_now(notice)
        except Exception as exc:  # noqa: BLE001 - said to the owner as a failed step
            logger.warning("Workflow push to devices failed: {}", type(exc).__name__)
            return {"delivered": False, "error": "The notification could not be sent to your phone."}
        sent = summary.get("sent", 0) if isinstance(summary, dict) else 0
        if isinstance(sent, int) and sent > 0:
            return {"delivered": True, "where": DEVICES_WHERE}
        if not summary:
            return {
                "delivered": False,
                "error": "No phone gets Flowly's notifications yet: sign in to Flowly on your phone, "
                "then run the step again.",
            }
        return {"delivered": False, "error": "No phone took the notification; run the step again later."}

    def _open_wait(self, wait_id: str) -> bool:
        """Whether a flow's question still waits for its owner."""
        return self._workflows is not None and self._workflows.waits_for_owner(wait_id)

    async def _notify_workflow(self, kind: str, run: Any, wait: Any, flow_name: str) -> None:
        """Tell the owner's phones that a run waits on them or failed, off the engine's path.

        While they are at a computer the question is on its screen: the phone
        rings only when it is still unanswered a while later, as for an
        agent's approval (``notifications.APPROVAL_PUSH_DELAY_SECONDS``).
        """
        from flowly.push import notifications, presence

        notice = workflow_notice(kind, run, wait, flow_name)
        if wait is not None and presence.owner_at_computer():
            wait_id = wait.id
            notifications.schedule(notice, notifications.APPROVAL_PUSH_DELAY_SECONDS, still=lambda: self._open_wait(wait_id))
            return
        self._spawn_background(notifications.deliver(notice), name=f"workflow-push:{notice.key}")

    def _workflow_check_env(self) -> Any:
        """What the save checks read: the agents, their code switch and folders, their channels."""
        from flowly.workflows.host_sources import github_token, gmail_account
        from flowly.workflows.media import MediaReady, media_readiness
        from flowly.workflows.validate import CheckEnv

        names = frozenset(profile.name for profile in list_profiles())
        configs: dict[str, Any] = {}

        def config_of(name: str) -> Any:
            if name not in configs:
                configs[name] = _profile_config(name)
            return configs[name]

        def code_ready(name: str) -> str:
            return _code_refusal(config_of(name))

        def channel_connected(name: str, channel: str) -> bool:
            running = self._channel_running
            if name == "default" and running is not None:
                return running(channel) is True
            config = config_of(name)
            return config is not None and _channel_enabled(config, channel)

        def github_connected() -> bool:
            return bool(github_token(config_of("default")))

        def file_allowed(name: str, path: str, action: str) -> str:
            return _file_refusal(name, config_of(name), path, action)
        def media_ready(name: str) -> Any:
            # Read from the agent's config alone; its saved secrets stay closed.
            config = config_of(name)
            home = _profile_home(name)
            if config is None or home is None:
                return MediaReady()
            from flowly.secrets.vault import VAULT_FILE

            return media_readiness(config.tools, key_may_be_saved=(home / "secrets" / VAULT_FILE).exists())

        return CheckEnv(
            profiles=names,
            code_ready=code_ready,
            folder_allowed=_folder_refusal,
            channel_connected=channel_connected,
            email_connected=lambda: gmail_account() is not None,
            github_connected=github_connected,
            media_ready=media_ready,
            phone_ready=_a_phone_is_registered,
            scan=_prompt_threat,
            file_allowed=file_allowed,
        )
