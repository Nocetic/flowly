"""Host-owned group conversations for isolated profiles."""

from __future__ import annotations

import asyncio
import base64
import binascii
import hashlib
import inspect
import json
import mimetypes
import os
import re
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from loguru import logger

from flowly import profile_room_talk as talk
from flowly.group_talk import TALK_TOOLS
from flowly.profile import default_home
from flowly.utils.display_text import bounded_tool_result
from flowly.profile_host_contract import MAX_PROFILE_MESSAGE_CHARS, ProfileHostError
from flowly.profile_room_store import (
    RoomStoreConflictError,
    RoomStoreError,
    RoomStoreInvalidError,
    RoomStoreLimitError,
    SQLiteRoomStore,
    assign_message_sequences,
    canonical_room_json,
    ensure_message_sequences,
    media_ids,
    next_room_sequence,
    room_fingerprints,
)

TargetRpc = Callable[[str, str, dict[str, Any], float], Awaitable[Any]]
TargetPrepare = Callable[[str], Awaitable[Any]]
ProfileDirectory = Callable[[], list[str]]
TargetIsRunning = Callable[[str], bool]
RoomEventCallback = Callable[[dict[str, Any]], Awaitable[None]]

_STORE_VERSION = 1
_MAX_ROOMS = 200
_MAX_MEMBERS = 6
_MAX_MESSAGES = 1_000
# What the live window costs to hold, rather than how many rows it has. The
# window is deep-copied into every snapshot and carried in every full update,
# so its weight — not its length — is what a room actually spends.
_RESIDENT_WINDOW_BYTES = 2 * 1024 * 1024
# Kept however heavy they are: a room whose last turns are enormous must still
# show the turn the reader is having.
_MIN_RESIDENT_MESSAGES = 30
# Charged per message for identity, timestamps and role — the parts that do
# not vary enough to be worth measuring.
_MESSAGE_WEIGHT_OVERHEAD = 256
_MAX_CONTEXT_MESSAGES = 40
_DEFAULT_HISTORY_PAGE = 50
_MAX_HISTORY_PAGE = 100
_MAX_HISTORY_CURSOR_CHARS = 512
_MAX_SUMMARY_CONTENT_CHARS = 512
_MAX_LEGACY_STORE_BYTES = 16 * 1024 * 1024
_MAX_TOOL_CALLS = 8
_TOOL_TERMINAL_STATES = frozenset({"completed", "failed", "stopped", "unknown"})
_TOOL_EXECUTION_STATES = _TOOL_TERMINAL_STATES | {"queued", "running"}
_MAX_ATTACHMENTS = 10
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_MAX_ATTACHMENT_B64_CHARS = ((_MAX_ATTACHMENT_BYTES + 2) // 3) * 4
_MAX_THUMBNAIL_BYTES = 256 * 1024
_MEDIA_READ_CHUNK_BYTES = 1024 * 1024
#: Marks the files in the shared media directory that belong to a group rather
#: than to media generation. Public because the generated-media sweeper has to
#: be told to leave them alone: it prunes by age and by budget, and a group
#: attachment's life is the life of the message carrying it, which no clock can
#: infer. See ``flowly.media.retention.prune_media(owned_elsewhere=…)``.
GROUP_MEDIA_PREFIX = "group-"
# Per-member usage rows one room keeps. A room holds six members at a time,
# so this is headroom for a roster that churns rather than a policy anybody
# should feel. Room-wide totals are counted separately and never capped, so a
# room's cost stays complete even once its breakdown stops taking new names.
# What one room's attachments may reach before the owner is told. Not a cap:
# nothing is deleted at this line, or at any line. Files somebody put in a
# conversation are theirs, and a product that says a memory of your world is
# not one that quietly throws parts of it away — but neither should it let a
# disk fill without ever mentioning it.
_ROOM_MEDIA_NOTICE_BYTES = 500 * 1024 * 1024
_MAX_USAGE_MEMBERS = 24
# Cumulative counters saturate instead of overflowing. These numbers cross the
# wire as JSON and land in a browser and a phone, where they become doubles —
# staying inside 2**53 keeps a total that the other side can still add up.
_MAX_USAGE_TOKENS = 2**53 - 1
# Room-side name ← the provider dialect the terminal frame speaks. Kept as one
# table so the fold, the validator, and the projection cannot drift apart.
_USAGE_FIELDS: tuple[tuple[str, str], ...] = (
    ("inputTokens", "prompt_tokens"),
    ("outputTokens", "completion_tokens"),
    ("cacheReadTokens", "cache_read_tokens"),
    ("cacheWriteTokens", "cache_write_tokens"),
)
_MAX_USAGE_MODEL_CHARS = 200
_MAX_COUNCIL_ROUNDS = 3
_MAX_COUNCIL_TURNS = 10
_MEMBER_TIMEOUT_SECONDS = 600.0
_UNCHANGED: Any = object()
#: The states of a member whose turn is not over.
_MEMBER_AT_WORK = frozenset({"queued", "running", "needs_user"})
_SESSION_PREFIX = "desktop:profile-room:"
_PROFILE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MEDIA_SETTLE_SECONDS = 600
_STORE_RETRY_SECONDS = 0.5
#: Between tries to reach a member that is to stop and whose link is down.
_ABORT_PAUSES = (0, 2, 5, 10, 20, 40, 60, 60, 60)
_MENTION_RE = re.compile(r"(^|[\s([{])@([a-z0-9][a-z0-9._-]*)", re.IGNORECASE)
_CODE_RE = re.compile(r"```[\s\S]*?```|`[^`\n]*`")
_HISTORY_CURSOR_RE = re.compile(r"^[A-Za-z0-9_-]+$")
_GROUP_NON_EXECUTOR_DISABLED_TOOLS = ["board_add", "board_update", "board_run"]
#: Group failures a PERSON can cause and will read. Clients translate by code
#: and show the server's own sentence underneath as detail, so a code needs a
#: good translation rather than a unique message — the seven ways a store can
#: be unreadable are one sentence to whoever is holding the phone, and seven
#: to whoever is reading a log.
#:
#: Everything not listed here is a malformed payload: it means a client sent
#: something wrong, the person who sees it is the one debugging the client,
#: and English is the right language for that.
#:
#: ``test_every_group_error_is_placed`` fails when a new code appears in
#: neither list, so the decision cannot be skipped by accident.
ROOM_ERROR_CODES: tuple[str, ...] = (
    "HOST_STOPPED",
    "METHOD_NOT_ALLOWED",
    "PROFILE_NOT_FOUND",
    "ROOM_ATTACHMENT_TOO_LARGE",
    "ROOM_BUSY",
    "ROOM_BUSY_DELETE",
    "ROOM_BUSY_MEMBERS",
    "ROOM_CURSOR_INVALID",
    "ROOM_FREE_TALK_OFF",
    "ROOM_HISTORY_UNAVAILABLE",
    "ROOM_INVALID",
    "ROOM_LIMIT",
    "ROOM_LIMIT_IMPORT",
    "ROOM_MEMBERS_INVALID",
    "ROOM_MEMBERS_TOO_FEW",
    "ROOM_MEMBER_FAILED",
    "ROOM_NOTHING_TO_CONTINUE",
    "ROOM_NOT_FOUND",
    "ROOM_REQUEST_CLOSED",
    "ROOM_START_FAILED",
    "ROOM_STOPPED",
    "ROOM_STORE_CONFLICT",
    "ROOM_STORE_INVALID",
    "ROOM_STORE_LIMIT",
)

#: Codes that only a wrong request produces. Left in English deliberately.
ROOM_DEVELOPER_ERROR_CODES: tuple[str, ...] = (
    "INVALID_PARAMS",
)

PROFILE_ROOM_METHODS = (
    "profiles.rooms.list",
    "profiles.rooms.get",
    "profiles.rooms.history",
    "profiles.rooms.import",
    "profiles.rooms.create",
    "profiles.rooms.update",
    "profiles.rooms.delete",
    "profiles.rooms.prepare",
    "profiles.rooms.send",
    "profiles.rooms.stop",
    "profiles.rooms.continue",
    "profiles.rooms.settings.set",
    "profiles.rooms.approval.resolve",
    "profiles.rooms.clarify.resolve",
    "profiles.rooms.storage",
)
_TOOL_ARGUMENT_KEYS: dict[str, tuple[str, ...]] = {
    "exec": ("command", "cmd", "cwd"),
    "read_file": ("path", "file_path", "uri"),
    "write_file": ("path", "file_path"),
    "edit_file": ("path", "file_path"),
    "list_dir": ("path", "directory", "dir", "uri"),
    "web_search": ("query", "q"),
    "web_fetch": ("url",),
    "browser_tab": ("action", "url", "query"),
    "artifact": ("action", "artifact_id", "title", "type"),
    "board_add": ("title", "assignee_profile"),
    "board_list": ("status", "assignee_profile"),
    "board_get": ("card_id",),
    "board_update": ("card_id", "status", "title", "assignee_profile"),
    "board_run": ("card_id", "goal"),
    "process": ("action", "pid", "command"),
    "cron": ("action", "name"),
    "memory_search": ("query", "key", "id"),
    "memory_get": ("key", "id"),
    "memory_recall": ("query", "key", "id"),
    "session_search": ("query", "search_query", "q", "term"),
    "skill_view": ("name", "skill"),
}


def _consume_abandoned_commit(commit: "asyncio.Future[None]") -> None:
    """Retrieve the outcome of a write whose caller was cancelled."""
    if commit.cancelled():
        return
    exc = commit.exception()
    if exc is not None:
        logger.warning("Abandoned room commit finished with: {!r}", exc)


def _utf16_units(text: str) -> int:
    """How long a text is to the apps, which count UTF-16 units: an emoji is two."""
    return len(text) + sum(1 for char in text if ord(char) > 0xFFFF)


def _clip_utf16(text: str, maximum: int) -> str:
    """The longest prefix of ``text`` the apps count as at most ``maximum``."""
    if len(text) * 2 <= maximum or _utf16_units(text) <= maximum:
        return text
    used = 0
    for index, char in enumerate(text):
        used += 2 if ord(char) > 0xFFFF else 1
        if used > maximum:
            return text[:index]
    return text


def _reply_parts(text: str) -> list[str]:
    """A member's reply as the messages that carry it, whole.

    A message has a length every reader enforces, this host's own loader
    included: one stored past it made the database unreadable at the next
    start. A longer reply therefore goes on in a second message, broken at a
    line or a word where there is one near the end.
    """
    rest = text.replace("\x00", "").strip()
    parts: list[str] = []
    while rest:
        head = _clip_utf16(rest, MAX_PROFILE_MESSAGE_CHARS)
        if len(head) < len(rest):
            for mark in ("\n\n", "\n", " "):
                cut = head.rfind(mark)
                if cut >= len(head) * 3 // 4:
                    head = head[:cut]
                    break
        part = head.strip()
        if part:
            parts.append(part)
        rest = rest[len(head):].lstrip()
    return parts


def _wire_messages(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A copy of messages for an app, each within the length it accepts.

    Only a record from before replies were split is ever cut here, and only
    what is shown: the store keeps all of it.
    """
    copied: list[dict[str, Any]] = json.loads(json.dumps(messages))
    for message in copied:
        content = message.get("content")
        if isinstance(content, str) and _utf16_units(content) > MAX_PROFILE_MESSAGE_CHARS:
            message["content"] = _clip_utf16(content, MAX_PROFILE_MESSAGE_CHARS - 1) + "\u2026"
    return copied


def _message_weight(message: dict[str, Any]) -> int:
    """What one message costs to keep resident, in bytes.

    Content and tool arguments are what actually vary — a file listing or a
    diff is thousands of times heavier than "ok" — so they are measured, and
    everything else is charged a flat overhead rather than serialized. An
    attachment's bytes never live in the message, but its inline thumbnail
    does, which is why that one is counted.
    """
    weight = _MESSAGE_WEIGHT_OVERHEAD + len(str(message.get("content") or ""))
    for call in message.get("toolCalls") or []:
        if isinstance(call, dict):
            weight += len(str(call.get("argumentsJson") or ""))
            weight += len(str(call.get("result") or ""))
    for attachment in message.get("attachments") or []:
        if isinstance(attachment, dict):
            weight += len(str(attachment.get("thumbnail") or ""))
    return weight


def _resident_trim_count(messages: list[dict[str, Any]]) -> int:
    """How many of the oldest messages have to leave the live window.

    Counting messages is the wrong measure and quietly so: a thousand short
    replies and a thousand carrying file listings are the same number and
    nowhere near the same room. The window is a residency budget — it is
    copied on every snapshot and carried in every full update — so it is
    spent in bytes, with a floor of recent messages that is never traded away
    however heavy they are, and the old count kept as a hard ceiling.
    """
    if len(messages) <= _MIN_RESIDENT_MESSAGES:
        return 0
    kept = 0
    weight = 0
    for message in reversed(messages):
        weight += _message_weight(message)
        if kept >= _MIN_RESIDENT_MESSAGES and weight > _RESIDENT_WINDOW_BYTES:
            break
        kept += 1
        if kept >= _MAX_MESSAGES:
            break
    return max(0, len(messages) - kept)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _session_key(room_id: str) -> str:
    return f"{_SESSION_PREFIX}{room_id}"


def _room_id_from_session(value: Any) -> str:
    if not isinstance(value, str) or not value.startswith(_SESSION_PREFIX):
        return ""
    try:
        return str(uuid.UUID(value[len(_SESSION_PREFIX):]))
    except (ValueError, AttributeError):
        return ""


def _room_id(value: Any) -> str:
    if not isinstance(value, str):
        raise ProfileHostError("ROOM_INVALID", "The group identity is invalid.")
    try:
        return str(uuid.UUID(value))
    except ValueError as exc:
        raise ProfileHostError("ROOM_INVALID", "The group identity is invalid.") from exc


def _include_messages(params: dict[str, Any]) -> bool:
    value = params.get("includeMessages", True)
    if not isinstance(value, bool):
        raise ProfileHostError("INVALID_PARAMS", "includeMessages must be a boolean.")
    return value


def _history_limit(value: Any) -> int:
    if value is None:
        return _DEFAULT_HISTORY_PAGE
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= _MAX_HISTORY_PAGE:
        raise ProfileHostError(
            "INVALID_PARAMS",
            f"Group history limit must be between 1 and {_MAX_HISTORY_PAGE}.",
        )
    return value


def _encode_history_cursor(room_id: str, before_seq: int) -> str:
    """Name a boundary by sequence rather than by the message sitting on it.

    A message-id boundary stops resolving the moment that message leaves the
    window, which made every deep scroll one retention pass away from an
    unrecoverable error. A sequence is a coordinate in a space that only ever
    grows, so ``seq < before`` keeps answering the same question forever.
    """
    payload = json.dumps(
        {"v": 2, "r": room_id, "s": int(before_seq)},
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_history_cursor(value: Any, room_id: str) -> int | None:
    if value is None:
        return None
    if (
        not isinstance(value, str)
        or not value
        or len(value) > _MAX_HISTORY_CURSOR_CHARS
        or not _HISTORY_CURSOR_RE.fullmatch(value)
    ):
        raise ProfileHostError("ROOM_CURSOR_INVALID", "The group history cursor is invalid.")
    try:
        padding = "=" * (-len(value) % 4)
        decoded = base64.urlsafe_b64decode(value + padding)
        if len(decoded) > 256:
            raise ValueError("oversized cursor")
        payload = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, json.JSONDecodeError, binascii.Error) as exc:
        raise ProfileHostError("ROOM_CURSOR_INVALID", "The group history cursor is invalid.") from exc
    if (
        not isinstance(payload, dict)
        or payload.get("v") != 2
        or payload.get("r") != room_id
        or set(payload) != {"v", "r", "s"}
    ):
        raise ProfileHostError("ROOM_CURSOR_INVALID", "The group history cursor is invalid.")
    before_seq = payload.get("s")
    if isinstance(before_seq, bool) or not isinstance(before_seq, int) or before_seq < 0:
        raise ProfileHostError("ROOM_CURSOR_INVALID", "The group history cursor is invalid.")
    return before_seq


def _bounded_text(value: Any, *, label: str, maximum: int, empty: bool = False) -> str:
    if not isinstance(value, str) or "\x00" in value or len(value) > maximum:
        raise ProfileHostError("INVALID_PARAMS", f"{label} is invalid.")
    clean = value.strip()
    if not clean and not empty:
        raise ProfileHostError("INVALID_PARAMS", f"{label} is required.")
    return clean


def _safe_questions(value: Any) -> list[dict[str, Any]]:
    """A member's clarify questions (flowly.clarify.wire), as a room keeps them."""
    from flowly.clarify.types import MAX_CHOICES, MAX_QUESTIONS

    if not isinstance(value, list):
        return []
    questions: list[dict[str, Any]] = []
    for item in value[:MAX_QUESTIONS]:
        if not isinstance(item, dict):
            continue
        question_id, number, text = item.get("id"), item.get("number"), item.get("question")
        if (not isinstance(question_id, str) or not re.fullmatch(r"q[1-9]", question_id)
                or not isinstance(number, int) or isinstance(number, bool)
                or not isinstance(text, str) or not text):
            continue
        choices = item.get("choices")
        questions.append({
            "id": question_id,
            "number": number,
            "question": text[:32_000],
            # Whole, not cut: a surface sends a picked choice back verbatim.
            "choices": [choice for choice in choices[:MAX_CHOICES] if isinstance(choice, str)]
            if isinstance(choices, list) else None,
            "multiple": item.get("multiple") is True,
        })
    return questions


def _final_message(payload: dict[str, Any]) -> dict[str, Any]:
    value: Any = payload.get("message", payload.get("content"))
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return {"content": value}
    return value if isinstance(value, dict) else {}


def _final_text(payload: dict[str, Any]) -> str:
    value = _final_message(payload)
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


def _project_arguments(name: str, raw: Any) -> str:
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except json.JSONDecodeError:
            raw = {}
    source = raw if isinstance(raw, dict) else {}
    projected: dict[str, Any] = {}
    for key in _TOOL_ARGUMENT_KEYS.get(name, ()):
        value = source.get(key)
        if isinstance(value, str):
            projected[key] = value[:512]
        elif isinstance(value, (bool, int, float)):
            projected[key] = value
    encoded = json.dumps(projected, ensure_ascii=False, separators=(",", ":"))
    # Escapes can outgrow the bound. Cut JSON is not JSON, and the loader
    # refuses it: a headline with no argument is the honest short form.
    return encoded if len(encoded) <= 8192 else "{}"


MEMBER_POLICY_ALWAYS = "always"
MEMBER_POLICY_MENTIONED = "mentioned"
MEMBER_POLICIES = (MEMBER_POLICY_ALWAYS, MEMBER_POLICY_MENTIONED)


def _member_policies(members: list[str], raw: Any) -> dict[str, str]:
    """Every member's reply policy, keyed by name — always the full set.

    Lenient by design, and the only place the shape is decided. Four callers
    have to keep policies agreed with membership (create, update, import, and
    a profile being deleted out from under a group); each of them getting the
    pruning right independently is how the two drift apart. Building the map
    from ``members`` every time makes the agreement structural instead: a
    policy for somebody who is not in the group cannot survive, and a member
    without one cannot go missing.

    Anything unrecognised reads as ``always``, which is what a group did
    before policies existed. A store somebody edited by hand is a group that
    answers, not a group that fails to open.
    """
    source = raw if isinstance(raw, dict) else {}
    policies: dict[str, str] = {}
    for member in members:
        value = source.get(member)
        policies[member] = (
            value if isinstance(value, str) and value in MEMBER_POLICIES
            else MEMBER_POLICY_ALWAYS
        )
    return policies


def _clean_member_policies(members: list[str], raw: Any) -> dict[str, str]:
    """What a client sent, refused rather than quietly reinterpreted.

    The lenient reading above is right for data already stored and wrong for
    a request: a client that sends ``"whenever"`` has a bug, and answering
    every message instead of saying so hides it. Delegates once validated, so
    there is still only one place that decides the shape.

    A policy naming somebody who is not a member is not an error — an editor
    that removes a member and rewrites the policies in one call is doing
    exactly that, and it means nothing more than the member being gone.
    """
    if raw is not None:
        if not isinstance(raw, dict):
            raise ProfileHostError(
                "INVALID_PARAMS", "Group reply settings are invalid."
            )
        for key, value in raw.items():
            if not isinstance(key, str):
                raise ProfileHostError(
                    "INVALID_PARAMS", "Group reply settings are invalid."
                )
            if key in members and (
                not isinstance(value, str) or value not in MEMBER_POLICIES
            ):
                raise ProfileHostError(
                    "INVALID_PARAMS", "Group reply settings are invalid."
                )
    return _member_policies(members, raw)


_PASS_RE = re.compile(r"\(?\s*pass\s*\)?\.?", re.IGNORECASE)


def _is_pass(text: str) -> bool:
    """A member saying it has nothing to add."""
    return bool(_PASS_RE.fullmatch(text))


def _may_be_pass(text: str) -> bool:
    """Whether a reply still being written could turn out to be a pass, which
    no app shows: a moment of "(pas" on screen is a message that never was."""
    said = re.sub(r"\s+", "", text).lower()
    return "(pass).".startswith(said) or "pass).".startswith(said)


def _member_failure_text(exc: BaseException, fallback: str) -> str:
    """What a reader is told when a member fails.

    A named failure carries a sentence written for the person reading it.
    Anything else carries a Python exception, and putting that on screen is how
    somebody was shown an errno and an absolute path at the moment they most
    needed something they could act on. The detail belongs in the log, beside
    the member it happened to.
    """
    if isinstance(exc, ProfileHostError):
        return exc.message[:500] or fallback
    return fallback


def _after(stamp: str) -> str:
    """Now, and in any case later than ``stamp``."""
    now = _now()
    if now > stamp:
        return now
    later = datetime.fromisoformat(stamp.replace("Z", "+00:00")) + timedelta(milliseconds=1)
    return later.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _log_member_failure(room_id: str, profile: str, exc: BaseException) -> None:
    """A named failure in one line; anything else with where it came from.

    An owner stopping an agent is an everyday thing, and a page of stack frames
    for it read as a crash.
    """
    if isinstance(exc, ProfileHostError):
        logger.warning(
            "Group member {} did not finish its turn in room {}: {} ({})",
            profile, room_id, exc.message, exc.code,
        )
        return
    logger.opt(exception=exc).error(
        "Group member {} failed mid-turn in room {}", profile, room_id
    )


def _parse_mentions(
    text: str,
    members: list[str],
    labels: dict[str, str] | None = None,
) -> tuple[bool, set[str]]:
    """Who a message addressed, by id or by the name its owner reads.

    Members are addressed by id on the wire, and every client's composer turns
    the name somebody typed into one before sending. A bot writing inside the
    group has no composer: it sees the transcript and writes what it sees. So
    the label has to resolve too, or a member naming another member is simply
    not heard — which is the whole of how a sequential group hands off.

    A label two members answer to resolves to neither. Ids are unique and
    display names are not, and pulling the wrong bot into a turn is worse than
    not hearing the mention.
    """
    aliases: dict[str, str] = {}
    ambiguous: set[str] = set()

    def offer(handle: str, member: str) -> None:
        key = handle.strip().lower()
        if not key or key in ambiguous:
            return
        existing = aliases.get(key)
        if existing is not None and existing != member:
            aliases.pop(key, None)
            ambiguous.add(key)
            return
        aliases[key] = member

    for member in members:
        for label in {(labels or {}).get(member, ""), member}:
            if not label:
                continue
            lowered = label.lower()
            offer(lowered, member)
            offer(re.sub(r"[._-]+", "", lowered), member)
            # Display names carry spaces; a mention cannot, so "Chief of Staff"
            # is reachable as @chiefofstaff the way an id with dashes is.
            offer(re.sub(r"[\s._-]+", "", lowered), member)
    everyone = False
    selected: set[str] = set()
    for match in _MENTION_RE.finditer(_CODE_RE.sub(" ", text)):
        handle = match.group(2).lower()
        if handle in {"everyone", "all"}:
            everyone = True
            continue
        member = aliases.get(handle) or aliases.get(re.sub(r"[._-]+", "", handle))
        if member:
            selected.add(member)
    return everyone, selected


def _sanitize_attachments(value: Any) -> list[dict[str, str]]:
    """Validate a remote group attachment payload without persisting bytes.

    Group rooms are host-owned and can be reached through the relay, so native
    client paths must never cross this boundary. Inline bytes or an HTTPS CDN
    URL are accepted, bounded, and later fanned out only to the responders for
    this turn. The durable room transcript receives metadata separately.
    """
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > _MAX_ATTACHMENTS:
        raise ProfileHostError(
            "INVALID_PARAMS", f"A group message can include up to {_MAX_ATTACHMENTS} files."
        )

    clean: list[dict[str, str]] = []
    inline_bytes = 0
    for raw in value:
        if not isinstance(raw, dict):
            raise ProfileHostError("INVALID_PARAMS", "A group attachment is invalid.")
        file_name = _bounded_text(
            raw.get("fileName"), label="Attachment name", maximum=255
        )
        mime_type = _bounded_text(
            raw.get("mimeType"), label="Attachment type", maximum=128
        )
        attachment = {"fileName": file_name, "mimeType": mime_type}

        content = raw.get("content")
        cdn_url = raw.get("cdnUrl")
        if isinstance(content, str) and content:
            encoded = content
            if content.startswith("data:") and "," in content:
                encoded = content.split(",", 1)[1]
            if len(encoded) > _MAX_ATTACHMENT_B64_CHARS:
                raise ProfileHostError("ROOM_ATTACHMENT_TOO_LARGE", "A group attachment is too large.")
            try:
                decoded = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ProfileHostError(
                    "INVALID_PARAMS", "A group attachment contains invalid file data."
                ) from exc
            inline_bytes += len(decoded)
            if inline_bytes > _MAX_ATTACHMENT_BYTES:
                raise ProfileHostError(
                    "INVALID_PARAMS", "Group attachments exceed the 25 MB message limit."
                )
            attachment["content"] = encoded
        elif isinstance(cdn_url, str) and cdn_url:
            if len(cdn_url) > 4_096:
                raise ProfileHostError("INVALID_PARAMS", "A group attachment URL is invalid.")
            parsed = urlsplit(cdn_url)
            if parsed.scheme.lower() != "https" or not parsed.netloc or parsed.username or parsed.password:
                raise ProfileHostError("INVALID_PARAMS", "A group attachment URL is invalid.")
            attachment["cdnUrl"] = cdn_url
        else:
            raise ProfileHostError(
                "INVALID_PARAMS", "A group attachment has no remotely readable content."
            )
        thumbnail = raw.get("thumbnail")
        if isinstance(thumbnail, str) and thumbnail:
            if len(thumbnail) > ((_MAX_THUMBNAIL_BYTES + 2) // 3) * 4:
                raise ProfileHostError("INVALID_PARAMS", "A group attachment thumbnail is invalid.")
            try:
                preview = base64.b64decode(thumbnail, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ProfileHostError(
                    "INVALID_PARAMS", "A group attachment thumbnail is invalid."
                ) from exc
            if not preview or len(preview) > _MAX_THUMBNAIL_BYTES:
                raise ProfileHostError("INVALID_PARAMS", "A group attachment thumbnail is invalid.")
            attachment["thumbnail"] = base64.b64encode(preview).decode("ascii")
        clean.append(attachment)
    return clean


def _attachment_kind(mime_type: str) -> str:
    if mime_type.startswith("image/"):
        return "image"
    if mime_type.startswith("video/"):
        return "video"
    if mime_type.startswith("audio/"):
        return "audio"
    return "file"


def _safe_attachment_suffix(file_name: str, mime_type: str) -> str:
    suffix = Path(file_name).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", suffix):
        suffix = mimetypes.guess_extension(mime_type, strict=False) or ""
    return suffix if re.fullmatch(r"\.[a-z0-9]{1,10}", suffix) else ""


def _image_thumbnail(path: Path) -> str | None:
    """Return a bounded JPEG preview without making room history carry originals."""
    try:
        from flowly.channels.web import _compress_image_for_transport

        compressed = _compress_image_for_transport(
            path,
            max_dimension=512,
            target_bytes=48 * 1024,
            initial_quality=78,
        )
    except Exception:
        return None
    if compressed is None:
        return None
    encoded = base64.b64encode(compressed[0]).decode("ascii")
    return encoded if len(compressed[0]) <= _MAX_THUMBNAIL_BYTES else None


def _durable_attachment(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("invalid attachment")
    file_name = value.get("fileName")
    mime_type = value.get("mimeType")
    if (
        not isinstance(file_name, str)
        or not file_name
        or len(file_name) > 255
        or "\x00" in file_name
        or not isinstance(mime_type, str)
        or not mime_type
        or len(mime_type) > 128
        or "\x00" in mime_type
    ):
        raise ValueError("invalid attachment")
    clean: dict[str, Any] = {"fileName": file_name, "mimeType": mime_type}
    media_id = value.get("mediaId")
    if media_id is not None:
        if (
            not isinstance(media_id, str)
            or not media_id.startswith(GROUP_MEDIA_PREFIX)
            or len(media_id) > 255
            or media_id != Path(media_id).name
            or "\x00" in media_id
        ):
            raise ValueError("invalid attachment media id")
        clean["mediaId"] = media_id
    cdn_url = value.get("cdnUrl")
    if cdn_url is not None:
        if not isinstance(cdn_url, str) or len(cdn_url) > 4_096:
            raise ValueError("invalid attachment url")
        parsed = urlsplit(cdn_url)
        if parsed.scheme.lower() != "https" or not parsed.netloc or parsed.username or parsed.password:
            raise ValueError("invalid attachment url")
        clean["cdnUrl"] = cdn_url
    thumbnail = value.get("thumbnail")
    if thumbnail is not None:
        if not isinstance(thumbnail, str) or len(thumbnail) > ((_MAX_THUMBNAIL_BYTES + 2) // 3) * 4:
            raise ValueError("invalid attachment thumbnail")
        try:
            decoded = base64.b64decode(thumbnail, validate=True)
        except (binascii.Error, ValueError) as exc:
            raise ValueError("invalid attachment thumbnail") from exc
        if not decoded or len(decoded) > _MAX_THUMBNAIL_BYTES:
            raise ValueError("invalid attachment thumbnail")
        clean["thumbnail"] = base64.b64encode(decoded).decode("ascii")
    kind = value.get("kind")
    if kind is not None:
        if kind not in {"image", "video", "audio", "file"}:
            raise ValueError("invalid attachment kind")
        clean["kind"] = kind
    size = value.get("size")
    if size is not None:
        if not isinstance(size, int) or isinstance(size, bool) or not 0 <= size <= _MAX_ATTACHMENT_BYTES:
            raise ValueError("invalid attachment size")
        clean["size"] = size
    status = value.get("status")
    if status is not None:
        if status not in {"ready", "failed", "expired"}:
            raise ValueError("invalid attachment status")
        clean["status"] = status
    for key in ("durationMs", "width", "height"):
        metric = value.get(key)
        if metric is not None:
            if (
                not isinstance(metric, int)
                or isinstance(metric, bool)
                or metric < 0
                or metric > 2_147_483_647
            ):
                raise ValueError(f"invalid attachment {key}")
            clean[key] = metric
    return clean


def _usage_int(value: Any) -> int:
    """One stored counter, or zero. Never raises, never negative."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return 0
    return min(value, _MAX_USAGE_TOKENS)


def _empty_usage() -> dict[str, Any]:
    return {"turns": 0, "members": {}, **{name: 0 for name, _wire in _USAGE_FIELDS}}


def _terminal_usage(terminal: Any) -> tuple[dict[str, int], str] | None:
    """The token counts a member's final frame carried, if it carried any.

    The frame arrives in the provider's dialect (``prompt_tokens``) because it
    is forwarded verbatim from the gateway, while a room speaks camelCase
    everywhere else. ``prompt_tokens`` INCLUDES whatever came from cache — the
    provider adapter is explicit about this — so the two land side by side
    rather than summed, and pricing subtracts one from the other. A frame with
    nothing but zeros folds nothing: it means the provider stayed silent, not
    that a turn was free.
    """
    if not isinstance(terminal, dict):
        return None
    # TWO SHAPES, both real. A gateway nests the counts inside the assistant
    # message it is delivering; the relay bridge lifts them to the top of the
    # frame so a browser can read them without unwrapping. A group member can
    # be reached either way, and reading only one of them is how this shipped
    # counting nothing at all.
    #
    # ``spentUsage`` is what every model call of the turn cost, a failed or a
    # stopped turn's too. ``usage`` describes the last call alone, which for a
    # member that looked something up left out most of what it spent.
    raw = terminal.get("spentUsage")
    if not isinstance(raw, dict):
        raw = terminal.get("usage")
    if not isinstance(raw, dict):
        message = terminal.get("message")
        raw = message.get("usage") if isinstance(message, dict) else None
    if not isinstance(raw, dict):
        return None
    counts = {name: _usage_int(raw.get(wire)) for name, wire in _USAGE_FIELDS}
    if not any(counts.values()):
        return None
    model = terminal.get("model")
    return counts, model[:_MAX_USAGE_MODEL_CHARS] if isinstance(model, str) else ""


def _load_usage(value: Any) -> dict[str, Any]:
    """Read a room's stored usage. Never raises.

    Every other loader here refuses a malformed record, and rightly — a
    transcript that cannot be trusted must not be shown. A cost meter is not
    that. Nothing about a group depends on it, so a counter that will not
    parse restarts at zero rather than making an intact room unopenable.
    """
    usage = _empty_usage()
    if not isinstance(value, dict):
        return usage
    usage["turns"] = _usage_int(value.get("turns"))
    for name, _wire in _USAGE_FIELDS:
        usage[name] = _usage_int(value.get(name))
    members = value.get("members")
    if isinstance(members, dict):
        for profile, raw in list(members.items())[:_MAX_USAGE_MEMBERS]:
            if not isinstance(profile, str) or not _PROFILE_RE.match(profile):
                continue
            if not isinstance(raw, dict):
                continue
            model = raw.get("model")
            usage["members"][profile] = {
                "calls": _usage_int(raw.get("calls")),
                "model": model[:_MAX_USAGE_MODEL_CHARS] if isinstance(model, str) else "",
                **{name: _usage_int(raw.get(name)) for name, _wire in _USAGE_FIELDS},
            }
    return usage


def _model_cost(model: str, row: dict[str, Any]) -> float | None:
    """USD for one member's tokens, or ``None`` when the model has no price.

    Cached input is billed at the cache price when the catalogue quotes one
    and at the input price when it does not — no quote is not a discount, and
    an estimate that stays high is the safe direction to be wrong in. The
    arithmetic deliberately mirrors the TUI's per-turn estimate: two surfaces
    describing the same conversation must not disagree about what it cost.

    The catalogue is a cache that may be cold, which is exactly why nothing
    here is ever stored. An unpriced room becomes priced the moment the
    catalogue warms, without a single stored number changing.
    """
    if not model:
        return None
    try:
        from flowly.integrations.model_catalog import (
            get_cache_read_pricing,
            get_pricing,
        )
        pricing = get_pricing(model)
        cache_price = get_cache_read_pricing(model)
    except Exception:
        return None
    if pricing is None:
        return None
    price_in, price_out = pricing
    total_input = _usage_int(row.get("inputTokens"))
    cached = min(_usage_int(row.get("cacheReadTokens")), total_input)
    return (
        (total_input - cached) * (price_in or 0)
        + cached * ((price_in or 0) if cache_price is None else cache_price)
        + _usage_int(row.get("outputTokens")) * (price_out or 0)
    ) / 1_000_000


class ProfileRoomService:
    def __init__(
        self,
        *,
        target_rpc: TargetRpc,
        target_prepare: TargetPrepare | None = None,
        profile_directory: ProfileDirectory,
        profile_labels: Callable[[], dict[str, str]] | None = None,
        on_event: RoomEventCallback | None,
        store_path: Path | None = None,
        member_timeout: float = _MEMBER_TIMEOUT_SECONDS,
        target_is_running: TargetIsRunning | None = None,
        free_talk_on: Callable[[], bool] | None = None,
        save_free_talk: Callable[[bool], None] | None = None,
    ) -> None:
        self._target_rpc = target_rpc
        self._free_talk_switch = free_talk_on or (lambda: False)
        self._save_free_talk = save_free_talk
        # What the owner wrote into a conversation that is going, by group:
        # who it addressed, for the run that starts at the next reply's end.
        self._joined: dict[str, dict[str, list[str]]] = {}
        # Whether a member is already up. Tidying a group must never be a
        # reason to start a bot: a cold member's leftovers are reconciled the
        # next time it runs for a reason of its own.
        self._target_is_running = target_is_running
        self._target_prepare = target_prepare
        self._profile_directory = profile_directory
        # Ids identify a member; labels are what its owner reads. The room
        # speaks ids to the host and labels to the models.
        self._profile_labels = profile_labels or (lambda: {})
        self._on_event = on_event
        requested_store = store_path or (default_home() / "profile-rooms.sqlite3")
        if requested_store.suffix.lower() == ".json":
            self._legacy_store_path = requested_store
            self._store_path = requested_store.with_suffix(".sqlite3")
        else:
            self._store_path = requested_store
            self._legacy_store_path = requested_store.with_suffix(".json")
        self._sqlite_store = SQLiteRoomStore(self._store_path)
        self._storage_mode = "sqlite-wal"
        self._store_revision = 0
        # Writes whose callers were cancelled. They still own the lock and
        # the revision bookkeeping, so shutdown must let them finish.
        self._commits: set[asyncio.Future[None]] = set()
        self._persisted_fingerprints: dict[str, str] = {}
        self._media_dir = self._store_path.parent / "media"
        # Whether the once-per-process orphan sweep has already claimed its
        # turn. Set before the sweep runs, so two runtimes coming up together
        # do not both walk the folder.
        self._swept_media = False
        self._reclaimed_space = False
        self._member_timeout = member_timeout
        self._talk_seconds = float(talk.RUN_SECONDS)
        self._rooms: dict[str, dict[str, Any]] = {}
        self._active: dict[str, set[str]] = {}
        self._runs: dict[str, dict[str, str]] = {}
        self._waiters: dict[tuple[str, str], asyncio.Future[dict[str, Any]]] = {}
        self._early: dict[tuple[str, str], list[tuple[str, dict[str, Any]]]] = {}
        self._streams: dict[str, dict[str, str]] = {}
        self._activities: dict[str, dict[tuple[str, str], dict[str, Any]]] = {}
        self._attentions: dict[str, dict[str, dict[str, Any]]] = {}
        self._readiness: dict[str, dict[str, dict[str, str]]] = {}
        self._prepare_tasks: dict[tuple[str, str], asyncio.Task[None]] = {}
        self._pending_attachments: dict[str, tuple[int, list[dict[str, str]]]] = {}
        self._epochs: dict[str, int] = {}
        # Groups whose record could not be read. They are left on disk exactly
        # as they are, and nothing that belongs to them is tidied away.
        self._set_aside: set[str] = set()
        # Highest message sequence already published for each room. This
        # is what makes a snapshot event able to say what it added rather
        # than only that something changed.
        self._emitted_seq: dict[str, int] = {}
        # Stop is a small transaction: freeze incoming frames, checkpoint the
        # visible partials, then abort the member runtimes.  Without this gate a
        # delta can land while the durable checkpoint is being written and be
        # erased by ``_drop_live`` without ever reaching group history.
        self._stopping: set[str] = set()
        # Terminal frames that arrived inside it: what they cost was spent.
        self._stopped_frames: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
        # Under which run id a member is being called right now, from before
        # the call until its answer: a call whose answer is lost can be stopped.
        self._calling: dict[tuple[str, str], str] = {}
        # Turns whose tokens are in the group's count. A turn can end in more
        # than one frame, and is paid for once.
        self._counted: OrderedDict[tuple[str, str], None] = OrderedDict()
        # Turns that were told to stop: what they still say is not a frame of
        # the turn the same member may be taking by then.
        self._retired_turns: OrderedDict[tuple[str, str], None] = OrderedDict()
        # The loop answering in each group, and the runs of a talk that the
        # owner's own words have replaced since it began.
        self._loops: dict[str, asyncio.Task[Any]] = {}
        self._replaced_runs: dict[str, set[str]] = {}
        # Terminal frames nobody was waiting for any more: only what they cost.
        self._after_turn: OrderedDict[tuple[str, str], dict[str, Any]] = OrderedDict()
        # Groups whose new run is being stored: its loop starts right after.
        self._opening: set[str] = set()
        # Messages being taken under a client's own id.
        self._taking: dict[tuple[str, str], asyncio.Future[None]] = {}
        # What a client asked for that must not stop halfway (:meth:`_owned`).
        self._works: set[asyncio.Task[Any]] = set()
        # What a talk's turn was charged while nobody knew its cost, and the
        # costliest told of since: the run is put right when it is known.
        self._estimates: OrderedDict[tuple[str, str], tuple[str, int]] = OrderedDict()
        self._late_cost: dict[str, int] = {}
        # Members still to be told to stop, once they can be reached.
        self._errands: set[asyncio.Task[Any]] = set()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._live_publish_tasks: dict[str, asyncio.Task[None]] = {}
        self._load_lock = asyncio.Lock()
        self._write_lock = asyncio.Lock()
        self._loaded = False
        self._closed = False

    def _materialize_attachments(
        self,
        room_id: str,
        attachments: list[dict[str, str]],
    ) -> tuple[list[dict[str, Any]], list[Path]]:
        descriptors: list[dict[str, Any]] = []
        created: list[Path] = []
        try:
            for attachment in attachments:
                file_name = attachment["fileName"]
                mime_type = attachment["mimeType"]
                descriptor: dict[str, Any] = {
                    "fileName": file_name,
                    "mimeType": mime_type,
                    "kind": _attachment_kind(mime_type),
                    "status": "ready",
                }
                if attachment.get("cdnUrl"):
                    descriptor["cdnUrl"] = attachment["cdnUrl"]
                    if attachment.get("thumbnail"):
                        descriptor["thumbnail"] = attachment["thumbnail"]
                    descriptors.append(descriptor)
                    continue
                data = base64.b64decode(attachment["content"], validate=True)
                self._media_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
                media_id = (
                    f"{GROUP_MEDIA_PREFIX}{room_id[:8]}-{uuid.uuid4().hex}"
                    f"{_safe_attachment_suffix(file_name, mime_type)}"
                )
                destination = self._media_dir / media_id
                fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                try:
                    with os.fdopen(fd, "wb") as handle:
                        handle.write(data)
                        handle.flush()
                        os.fsync(handle.fileno())
                except Exception:
                    destination.unlink(missing_ok=True)
                    raise
                created.append(destination)
                descriptor["mediaId"] = media_id
                descriptor["size"] = len(data)
                if descriptor["kind"] == "image":
                    thumbnail = _image_thumbnail(destination)
                    if thumbnail:
                        descriptor["thumbnail"] = thumbnail
                elif attachment.get("thumbnail"):
                    descriptor["thumbnail"] = attachment["thumbnail"]
                descriptors.append(descriptor)
        except Exception:
            for path in created:
                path.unlink(missing_ok=True)
            raise
        return descriptors, created

    def _delete_room_media(self, room: dict[str, Any]) -> None:
        for message in room.get("messages", []):
            for attachment in message.get("attachments", []):
                media_id = attachment.get("mediaId") if isinstance(attachment, dict) else None
                if (
                    isinstance(media_id, str)
                    and media_id.startswith(GROUP_MEDIA_PREFIX)
                    and media_id == Path(media_id).name
                ):
                    (self._media_dir / media_id).unlink(missing_ok=True)

    async def _read_profile_media(
        self,
        profile: str,
        media_id: str,
        remaining: int,
    ) -> tuple[bytes, str]:
        if (
            not media_id
            or len(media_id) > 255
            or media_id.startswith(".")
            or media_id != Path(media_id).name
            or "\x00" in media_id
        ):
            raise ValueError("invalid profile media id")
        offset = 0
        expected_size: int | None = None
        mime_type = ""
        chunks: list[bytes] = []
        while True:
            result = await self._target_rpc(
                profile,
                "media.read",
                {
                    "mediaId": media_id,
                    "offset": offset,
                    "length": _MEDIA_READ_CHUNK_BYTES,
                },
                30,
            )
            if not isinstance(result, dict):
                raise ValueError("invalid profile media response")
            size = result.get("size")
            result_offset = result.get("offset")
            encoded = result.get("data")
            eof = result.get("eof")
            response_mime = result.get("mimeType")
            if (
                not isinstance(size, int)
                or isinstance(size, bool)
                or size <= 0
                or size > remaining
                or result_offset != offset
                or result.get("mediaId") != media_id
                or not isinstance(encoded, str)
                or len(encoded) > ((_MEDIA_READ_CHUNK_BYTES + 2) // 3) * 4
                or not isinstance(eof, bool)
                or not isinstance(response_mime, str)
                or not response_mime
                or len(response_mime) > 128
                or "\x00" in response_mime
            ):
                raise ValueError("invalid profile media response")
            if expected_size is None:
                expected_size = size
                mime_type = response_mime
            elif size != expected_size or response_mime != mime_type:
                raise ValueError("profile media changed while reading")
            try:
                chunk = base64.b64decode(encoded, validate=True)
            except (binascii.Error, ValueError) as exc:
                raise ValueError("invalid profile media data") from exc
            if len(chunk) > _MEDIA_READ_CHUNK_BYTES or offset + len(chunk) > size:
                raise ValueError("invalid profile media data")
            chunks.append(chunk)
            offset += len(chunk)
            if eof:
                if offset != size:
                    raise ValueError("incomplete profile media data")
                return b"".join(chunks), mime_type
            if not chunk or offset >= size:
                raise ValueError("incomplete profile media data")

    async def _import_terminal_attachments(
        self,
        room_id: str,
        profile: str,
        terminal: dict[str, Any],
    ) -> tuple[list[dict[str, Any]], list[Path]]:
        raw = _final_message(terminal).get("attachments")
        if raw is None:
            return [], []
        if not isinstance(raw, list) or len(raw) > _MAX_ATTACHMENTS:
            logger.warning("Ignoring invalid attachment list from group member {}", profile)
            return [], []

        descriptors: list[dict[str, Any]] = []
        created: list[Path] = []
        imported_bytes = 0
        for value in raw:
            created_before = len(created)
            try:
                if not isinstance(value, dict):
                    raise ValueError("invalid attachment")
                file_name = _bounded_text(
                    value.get("fileName"), label="Attachment name", maximum=255
                )
                mime_type = _bounded_text(
                    value.get("mimeType"), label="Attachment type", maximum=128
                )
                if isinstance(value.get("cdnUrl"), str) and value.get("cdnUrl"):
                    candidate = {
                        key: value[key]
                        for key in (
                            "fileName", "mimeType", "cdnUrl", "thumbnail", "kind",
                            "size", "status", "durationMs", "width", "height",
                        )
                        if key in value
                    }
                    descriptors.append(_durable_attachment(candidate))
                    continue

                media_id = value.get("mediaId")
                if not isinstance(media_id, str):
                    raise ValueError("attachment has no readable source")
                data, actual_mime = await self._read_profile_media(
                    profile, media_id, _MAX_ATTACHMENT_BYTES - imported_bytes
                )
                imported_bytes += len(data)
                incoming = {
                    "fileName": file_name,
                    "mimeType": actual_mime or mime_type,
                    "content": base64.b64encode(data).decode("ascii"),
                }
                if isinstance(value.get("thumbnail"), str):
                    incoming["thumbnail"] = value["thumbnail"]
                materialized, paths = self._materialize_attachments(room_id, [incoming])
                created.extend(paths)
                descriptor = materialized[0]
                for key in ("kind", "durationMs", "width", "height"):
                    if key in value:
                        descriptor[key] = value[key]
                descriptor = _durable_attachment(descriptor)
                descriptors.append(descriptor)
            except Exception as exc:
                for path in created[created_before:]:
                    path.unlink(missing_ok=True)
                del created[created_before:]
                logger.warning(
                    "Ignoring unreadable attachment from group member {}: {}",
                    profile,
                    str(exc)[:200],
                )
        return descriptors, created

    @property
    def methods(self) -> tuple[str, ...]:
        return PROFILE_ROOM_METHODS

    @staticmethod
    def capabilities() -> dict[str, Any]:
        return {
            "modes": ["panel", "council"],
            "maxMembers": _MAX_MEMBERS,
            "councilRounds": _MAX_COUNCIL_ROUNDS,
            "councilTurns": _MAX_COUNCIL_TURNS,
            "summaries": True,
            "historyPagination": {
                "defaultPageSize": _DEFAULT_HISTORY_PAGE,
                "maxPageSize": _MAX_HISTORY_PAGE,
                "cursor": "opaque-v2",
            },
            # Every bound a client would otherwise have to guess. The live
            # window is what a room carries in memory and in a snapshot
            # payload; durable history is not bounded by it, so a client must
            # not treat the window size as the number of messages that exist.
            "retention": {
                "model": "retain-beyond-window",
                "liveWindow": _MAX_MESSAGES,
                "durableHistory": True,
            },
            # Tokens are counted for every room; money appears only when the
            # model catalogue can price the models involved, so a client must
            # be ready to render a room that reports tokens and no cost.
            "usage": {
                "tokens": True,
                "cost": "catalog-priced",
                "memberBreakdown": _MAX_USAGE_MEMBERS,
            },
            # Who answers an unaddressed message. `always` is the default and
            # what every group did before this existed, so a client that does
            # not know the field still describes its groups correctly.
            "memberPolicies": {
                "values": list(MEMBER_POLICIES),
                "default": MEMBER_POLICY_ALWAYS,
                # An explicit `@everyone` reaches members who are otherwise
                # only on call.
                "everyoneOverrides": True,
                # A group where nobody is `always` records an unaddressed
                # message and starts no run. Clients should say so rather
                # than leave somebody waiting for a reply that is not coming.
                "silentWhenNoneAlways": True,
            },
            # A client translates by code; this is the list it must cover.
            "errorCodes": list(ROOM_ERROR_CODES),
            "roomEvents": ["full-v1", "delta-v1"],
            # A message sent with ``messageId`` is taken once: sending it again
            # after an answer that never came changes nothing.
            "messageIds": True,
            "storage": "sqlite-wal",
            "legacyJsonMigration": "verified-copy-preserve-source",
        }

    def _free_talk_on(self) -> bool:
        try:
            return self._free_talk_switch() is True and self._storage_mode == "sqlite-wal"
        except Exception:
            logger.exception("The free talk switch could not be read; it counts as off")
            return False

    def free_talk_capability(self) -> dict[str, Any] | None:
        """What an app needs to offer free talk; ``None`` where it cannot be kept."""
        if self._save_free_talk is None or self._storage_mode != "sqlite-wal":
            return None
        return {
            "version": 1,
            "enabled": self._free_talk_on(),
            "replyLimits": list(talk.REPLY_LIMITS),
            "defaultReplyLimit": talk.DEFAULT_REPLY_LIMIT,
            "hourTurns": talk.HOUR_TURNS,
        }

    def _talks_freely(self, room: dict[str, Any]) -> bool:
        return (
            room.get("mode") == "council" and isinstance(room.get("freeTalk"), dict)
            and self._free_talk_on()
        )

    def _clean_free_talk(
        self, raw: Any, current: Any = None, recent: list[str] | None = None
    ) -> dict[str, Any] | None:
        """What a client asked for; ``None`` turns free talk off for the group.

        ``false`` says the same, for a client whose JSON leaves nulls out."""
        if raw is None or raw is False:
            return None
        limit = raw.get("replyLimit", talk.DEFAULT_REPLY_LIMIT) if isinstance(raw, dict) else None
        if isinstance(limit, bool) or limit not in talk.REPLY_LIMITS:
            raise ProfileHostError("INVALID_PARAMS", "The reply limit is invalid.")
        if not self._free_talk_on():
            raise ProfileHostError("ROOM_FREE_TALK_OFF", "Free talk is off on this computer.")
        return {**(current if isinstance(current, dict) else {"recent": list(recent or [])}), "replyLimit": limit}

    def accepts_event(self, profile: str, session_key: str, run_id: str = "") -> bool:
        room_id = _room_id_from_session(session_key)
        room = self._rooms.get(room_id) if room_id else None
        if room is not None and profile in room.get("members", []):
            return True
        return any(runs.get(profile) == run_id for runs in self._runs.values()) if run_id else False

    def is_profile_active(self, profile: str) -> bool:
        """Return whether a profile currently owns work in any live room turn."""
        if any(profile in active for active in self._active.values()):
            return True
        return any(
            isinstance(room.get("run"), dict)
            and room["run"].get("state") == "running"
            and isinstance(room["run"].get("members"), dict)
            and isinstance(room["run"]["members"].get(profile), dict)
            and room["run"]["members"][profile].get("state") in {
                "queued", "running", "needs_user",
            }
            for room in self._rooms.values()
        )

    async def dispatch(self, method: str, params: dict[str, Any]) -> Any:
        if method == "profiles.rooms.list":
            return {"rooms": await self.list(include_messages=_include_messages(params))}
        if method == "profiles.rooms.get":
            return {"room": await self.get(
                params.get("roomId"), include_messages=_include_messages(params),
            )}
        if method == "profiles.rooms.history":
            return await self.history(
                params.get("roomId"), params.get("cursor"), params.get("limit"),
            )
        if method == "profiles.rooms.import":
            return await self.import_rooms(params.get("rooms"))
        if method == "profiles.rooms.create":
            return {"room": await self.create(
                params.get("title"), params.get("members"), params.get("mode"),
                params.get("memberPolicies"), params.get("freeTalk"),
                include_messages=_include_messages(params),
            )}
        if method == "profiles.rooms.update":
            return {"room": await self.update(
                params.get("roomId"), params.get("title"), params.get("members"),
                params.get("mode"), params.get("memberPolicies"),
                params["freeTalk"] if "freeTalk" in params else _UNCHANGED,
                include_messages=_include_messages(params),
            )}
        if method == "profiles.rooms.delete":
            await self.delete(params.get("roomId"))
            return {"ok": True}
        if method == "profiles.rooms.prepare":
            return {"room": await self.prepare(
                params.get("roomId"), include_messages=_include_messages(params),
            )}
        if method == "profiles.rooms.send":
            return {"room": await self.send(
                params.get("roomId"), params.get("content"), params.get("attachments"),
                message_id=params.get("messageId"), include_messages=_include_messages(params),
            )}
        if method == "profiles.rooms.stop":
            await self.stop(params.get("roomId"), run_id=params.get("runId"))
            return {"ok": True}
        if method == "profiles.rooms.continue":
            return {"room": await self.continue_talk(
                params.get("roomId"), params.get("runId"),
                include_messages=_include_messages(params),
            )}
        if method == "profiles.rooms.settings.set":
            return await self.save_settings(params)
        if method == "profiles.rooms.storage":
            return await self.storage_report()
        if method == "profiles.rooms.approval.resolve":
            await self.resolve_approval(params.get("roomId"), params.get("id"), params.get("decision"))
            return {"ok": True}
        if method == "profiles.rooms.clarify.resolve":
            await self.resolve_clarify(
                params.get("roomId"), params.get("id"), params.get("answer"), params.get("answers"),
            )
            return {"ok": True}
        raise ProfileHostError("METHOD_NOT_ALLOWED", "This group operation is not available.")

    async def list(self, *, include_messages: bool = True) -> list[dict[str, Any]]:
        await self._load()
        return [self._public(room, include_messages=include_messages) for room in sorted(
            self._rooms.values(), key=lambda item: item["updatedAt"], reverse=True
        )]

    async def get(self, raw_id: Any, *, include_messages: bool = True) -> dict[str, Any]:
        room_id = _room_id(raw_id)
        await self._load()
        return self._public(self._require(room_id), include_messages=include_messages)

    async def history(
        self,
        raw_id: Any,
        cursor: Any = None,
        limit: Any = None,
    ) -> dict[str, Any]:
        """Return one stable, newest-first page boundary in chronological order."""
        room_id = _room_id(raw_id)
        page_limit = _history_limit(limit)
        before_seq = _decode_history_cursor(cursor, room_id)
        await self._load()
        room = self._require(room_id)
        if self._storage_mode == "sqlite-wal" and self._sqlite_store.exists():
            # The durable store is the pager. Reading a page is an index
            # descent on (room_id, seq); it does not depend on how much of the
            # room happens to be resident, so a group keeps its whole history
            # reachable while memory stays bounded to the live window.
            try:
                page, next_seq, has_more, total = await asyncio.to_thread(
                    self._sqlite_store.history_page,
                    room_id,
                    before_seq=before_seq,
                    limit=page_limit,
                )
            except RoomStoreError as exc:
                raise ProfileHostError(
                    "ROOM_HISTORY_UNAVAILABLE",
                    "The group history could not be read.",
                    retryable=True,
                ) from exc
        else:
            page, next_seq, has_more, total = self._history_page_in_memory(
                room, before_seq=before_seq, limit=page_limit
            )
        return {
            "roomId": room_id,
            "messages": _wire_messages(page),
            "nextCursor": (
                _encode_history_cursor(room_id, next_seq) if next_seq is not None else None
            ),
            "hasMore": has_more,
            "totalCount": total,
        }

    @staticmethod
    def _history_page_in_memory(
        room: dict[str, Any],
        *,
        before_seq: int | None,
        limit: int,
    ) -> tuple[list[dict[str, Any]], int | None, bool, int]:
        """Page the resident window when no SQLite authority is available.

        Only reachable in the preserved-legacy-JSON fallback, where the whole
        room is resident anyway. Same contract as the durable pager so the
        wire response is identical either way.
        """
        messages = room["messages"]
        eligible = [
            message for message in messages
            if before_seq is None or int(message.get("seq", 0)) < before_seq
        ]
        window = eligible[-limit:] if limit < len(eligible) else eligible
        page = json.loads(json.dumps(window))
        has_more = len(window) < len(eligible)
        next_seq = int(window[0]["seq"]) if has_more and window else None
        return page, next_seq, has_more, len(messages)

    async def prepare(
        self,
        raw_id: Any,
        *,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        """Warm every member runtime without making room availability all-or-nothing."""
        room_id = _room_id(raw_id)
        await self._load()
        room = self._require(room_id)
        if self._closed:
            raise ProfileHostError("HOST_STOPPED", "The profile host is shutting down.")

        tasks: list[asyncio.Task[None]] = []
        changed = False
        readiness = self._readiness.setdefault(room_id, {})
        for profile in room["members"]:
            key = (room_id, profile)
            task = self._prepare_tasks.get(key)
            if task is None:
                current = readiness.get(profile)
                if not isinstance(current, dict) or current.get("state") != "ready":
                    readiness[profile] = {
                        "state": "starting",
                        "updatedAt": _now(),
                        "error": "",
                    }
                    changed = True
                task = asyncio.create_task(
                    self._prepare_member(room_id, profile),
                    name=f"profile-room-prepare:{room_id}:{profile}",
                )
                self._prepare_tasks[key] = task
                task.add_done_callback(
                    lambda completed, member_key=key: self._prepare_tasks.pop(member_key, None)
                    if self._prepare_tasks.get(member_key) is completed else None
                )
            tasks.append(task)

        if changed:
            await self._emit({
                "roomId": room_id,
                "type": "readiness",
                "room": self._public(room),
            })
        if tasks:
            await asyncio.gather(*(asyncio.shield(task) for task in tasks))
        return self._public(self._require(room_id), include_messages=include_messages)

    async def _prepare_member(self, room_id: str, profile: str) -> None:
        try:
            if self._target_prepare is not None:
                await self._target_prepare(profile)
            else:
                await self._target_rpc(profile, "sessions.list", {}, 30)
            state = "ready"
            error = ""
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            state = "error"
            # A named failure carries a sentence written for the person reading
            # it. Anything else carries a Python exception, and putting that on
            # screen is how a reader was shown
            # `[Errno 1] Operation not permitted: '/Users/…/.flowly/config.json'`
            # — an absolute path and an errno, at the moment they most needed
            # something they could act on. The detail is not lost, it is logged
            # with the member it belongs to, which is where somebody diagnosing
            # this can use it.
            if not isinstance(exc, ProfileHostError):
                logger.exception(
                    "Group member {} failed to start in room {}", profile, room_id
                )
            error = _member_failure_text(exc, "This group member could not start.")

        room = self._rooms.get(room_id)
        if room is None or profile not in room["members"]:
            return
        self._readiness.setdefault(room_id, {})[profile] = {
            "state": state,
            "updatedAt": _now(),
            "error": error,
        }
        await self._emit({
            "roomId": room_id,
            "type": "readiness",
            "profile": profile,
            "room": self._public(room),
        })

    async def import_rooms(self, value: Any) -> dict[str, Any]:
        """Import the legacy Desktop-owned room store exactly once.

        The operation is deliberately additive and transactional. Existing
        rooms are never overwritten: a retry is accepted only when the
        destination still contains the imported transcript. A UUID collision
        with different history rejects the whole batch, so Desktop cannot
        silently switch authorities after losing part of its local history.
        """
        await self._load()
        if not isinstance(value, list) or len(value) > _MAX_ROOMS:
            raise ProfileHostError("INVALID_PARAMS", "Imported groups are invalid.")
        try:
            if (
                len(json.dumps(value, ensure_ascii=False).encode("utf-8"))
                > _MAX_LEGACY_STORE_BYTES
            ):
                raise ValueError("oversized import")
        except (TypeError, ValueError) as exc:
            raise ProfileHostError("INVALID_PARAMS", "Imported groups are invalid.") from exc

        imported: list[dict[str, Any]] = []
        existing_ids: list[str] = []
        conflicts: list[str] = []
        seen: set[str] = set()
        for raw in value:
            room = self._import_room(raw)
            room_id = room["id"]
            if room_id in seen:
                raise ProfileHostError("INVALID_PARAMS", "Imported groups contain a duplicate identity.")
            seen.add(room_id)
            if room_id in self._set_aside:
                # Its own record is still on disk, unread. Writing over it
                # would lose what could yet be repaired.
                conflicts.append(room_id)
                continue
            current = self._rooms.get(room_id)
            if current is None:
                imported.append(room)
            elif self._contains_import(current, room):
                existing_ids.append(room_id)
            else:
                conflicts.append(room_id)

        if conflicts:
            return {
                "ok": False,
                "imported": 0,
                "existing": len(existing_ids),
                "conflicts": conflicts,
            }
        if len(self._rooms) + len(self._set_aside) + len(imported) > _MAX_ROOMS:
            raise ProfileHostError("ROOM_LIMIT_IMPORT", "Delete a group before importing another one.")

        previous = self._rooms
        self._rooms = {**previous, **{room["id"]: room for room in imported}}
        try:
            await self._persist()
        except Exception:
            self._rooms = previous
            raise
        for room in imported:
            await self._emit({
                "roomId": room["id"], "type": "updated", "room": self._public(room),
            })
        return {
            "ok": True,
            "imported": len(imported),
            "existing": len(existing_ids),
            "conflicts": [],
        }

    async def create(
        self,
        title: Any,
        members: Any,
        mode: Any = None,
        policies: Any = None,
        free_talk: Any = None,
        *,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        await self._load()
        if len(self._rooms) + len(self._set_aside) >= _MAX_ROOMS:
            raise ProfileHostError("ROOM_LIMIT", "Delete a group before creating another one.")
        clean_title, clean_members = self._definition(title, members)
        clean_mode = self._room_mode(mode)
        clean_talk = self._clean_free_talk(free_talk)
        timestamp = _now()
        room_id = str(uuid.uuid4())
        room = {
            "id": room_id, "title": clean_title, "members": clean_members,
            # Kept, and told to every app, as taking turns: that is what it is
            # to a version that has not heard of it.
            "mode": "council" if clean_talk else clean_mode,
            "memberPolicies": _clean_member_policies(clean_members, policies),
            "messages": [], "watermarks": {member: 0 for member in clean_members},
            "createdAt": timestamp, "updatedAt": timestamp,
            "nextSeq": 0, "trimmedCount": 0, "usage": _empty_usage(),
            **({"freeTalk": clean_talk} if clean_talk else {}),
        }
        self._rooms[room_id] = room
        try:
            await self._persist()
        except Exception:
            self._rooms.pop(room_id, None)
            raise
        public = self._public(room)
        await self._emit({"roomId": room_id, "type": "updated", "room": public})
        return self._public(room, include_messages=include_messages)

    async def update(
        self,
        raw_id: Any,
        title: Any,
        members: Any,
        mode: Any = None,
        policies: Any = None,
        free_talk: Any = _UNCHANGED,
        *,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        room_id = _room_id(raw_id)
        await self._load()
        room = self._require(room_id)
        if self._room_is_running(room):
            raise ProfileHostError("ROOM_BUSY_MEMBERS", "Stop the active group response before changing its members.")
        clean_title, clean_members = self._definition(title, members)
        clean_mode = self._room_mode(mode, default=str(room.get("mode") or "panel"))
        # The same for free talk: an app from before it says "council" about
        # such a group and means no change by it. Everyone at once ends it.
        held_talk = room.get("freeTalk")
        clean_talk = held_talk if free_talk is _UNCHANGED else self._clean_free_talk(
            free_talk, held_talk, room.get("talkHour")
        )
        if clean_talk is not None and free_talk is not _UNCHANGED:
            clean_mode = "council"
        if clean_mode != "council":
            clean_talk = None
        # A caller that sends no policies is not clearing them: an older
        # client updating a title must not silently make every member answer
        # again. Absent means unchanged; the map is rebuilt against the new
        # membership either way.
        source = room.get("memberPolicies") if policies is None else policies
        clean_policies = _clean_member_policies(clean_members, source)
        previous = {
            "title": room["title"],
            "members": list(room["members"]),
            "watermarks": dict(room["watermarks"]),
            "mode": room.get("mode", "panel"),
            "memberPolicies": dict(room.get("memberPolicies") or {}),
            "updatedAt": room["updatedAt"],
            **({"run": json.loads(json.dumps(room["run"]))} if room.get("run") else {}),
            **({"freeTalk": held_talk} if held_talk is not None else {}),
            **({"talkHour": room["talkHour"]} if room.get("talkHour") else {}),
        }
        previous_readiness = {
            member: dict(value)
            for member, value in self._readiness.get(room_id, {}).items()
        }
        old_members = set(room["members"])
        room["title"] = clean_title
        room["members"] = clean_members
        self._prune_run_members(room)
        room["mode"] = clean_mode
        room["memberPolicies"] = clean_policies
        room.pop("freeTalk", None)
        if clean_talk is not None:
            room["freeTalk"] = clean_talk
            room.pop("talkHour", None)
        elif isinstance(held_talk, dict) and held_talk.get("recent"):
            # Switching away and back is not a fresh hour.
            room["talkHour"] = list(held_talk["recent"])
        room["watermarks"] = {
            member: min(int(room["watermarks"].get(member, 0)), len(room["messages"]))
            if member in old_members else 0 for member in clean_members
        }
        readiness = self._readiness.get(room_id)
        if readiness is not None:
            self._readiness[room_id] = {
                member: value for member, value in readiness.items()
                if member in clean_members
            }
        room["updatedAt"] = _now()
        try:
            await self._persist()
        except Exception:
            room.pop("freeTalk", None)
            room.pop("talkHour", None)
            room.update(previous)
            if previous_readiness:
                self._readiness[room_id] = previous_readiness
            else:
                self._readiness.pop(room_id, None)
            raise
        public = self._public(room)
        await self._emit({"roomId": room_id, "type": "updated", "room": public})
        # Dropped members keep no memory of a group they are no longer in —
        # their watermark was reset above, so a re-add starts clean either
        # way, and leaving the transcript behind only hides it from view.
        dropped = [member for member in old_members if member not in clean_members]
        if dropped:
            await self._retire_member_sessions(room_id, dropped)
        return self._public(room, include_messages=include_messages)

    async def delete(self, raw_id: Any) -> None:
        room_id = _room_id(raw_id)
        await self._load()
        room = self._require(room_id)
        if self._room_is_running(room):
            raise ProfileHostError("ROOM_BUSY_DELETE", "Stop the active group response before deleting it.")
        previous_epoch = self._epochs.get(room_id)
        previous_readiness = self._readiness.get(room_id)
        self._rooms.pop(room_id)
        self._emitted_seq.pop(room_id, None)
        self._readiness.pop(room_id, None)
        self._epochs[room_id] = self._epochs.get(room_id, 0) + 1
        self._pending_attachments.pop(room_id, None)
        self._drop_live(room_id)
        try:
            await self._persist()
        except Exception:
            self._rooms[room_id] = room
            if previous_readiness is not None:
                self._readiness[room_id] = previous_readiness
            if previous_epoch is None:
                self._epochs.pop(room_id, None)
            else:
                self._epochs[room_id] = previous_epoch
            raise
        self._delete_room_media(room)
        await self._emit({"roomId": room_id, "type": "deleted"})
        await self._retire_member_sessions(room_id, list(room["members"]))

    def _responders(self, room: dict[str, Any], text: str) -> tuple[list[str], bool]:
        """Who answers a message, and whether it named them."""
        text = talk.own_words(text)
        everyone, selected = _parse_mentions(text, room["members"], self._profile_labels())
        policies = _member_policies(room["members"], room.get("memberPolicies"))
        if selected and not everyone:
            return [member for member in room["members"] if member in selected], True
        # `@everyone` is an explicit summons and overrides the setting; a
        # member who only answers when called has just been called. Without
        # that the word would not mean what it says.
        return [
            member for member in room["members"]
            if everyone or policies[member] == MEMBER_POLICY_ALWAYS
        ], False

    async def send(
        self,
        raw_id: Any,
        content: Any,
        attachments: Any = None,
        *,
        message_id: Any = None,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        """``message_id``: the client's own name for the message. One that is
        already here is not taken again, so a client that never heard the
        answer may ask again without a second message or a second run."""
        room_id = _room_id(raw_id)
        return await self._owned(self._take_message(
            room_id, None if message_id is None else _room_id(message_id), content, attachments, include_messages
        ))

    async def _owned(self, work: Any) -> Any:
        """Do this to its end, whoever is still there to hear of it.

        Its write goes on when the client's request is cancelled, so the rest
        must too: a run on record that nobody started, or a stop nobody was
        told of, would stay that way.
        """
        task = asyncio.create_task(work, name="profile-room-work")
        self._works.add(task)

        def ended(done: asyncio.Task[Any]) -> None:
            self._works.discard(done)
            if not done.cancelled():
                done.exception()  # Retrieved, also when nobody waits any more.

        task.add_done_callback(ended)
        return await asyncio.shield(task)

    async def _take_message(
        self, room_id: str, message_id: str | None, content: Any, attachments: Any, include_messages: bool
    ) -> dict[str, Any]:
        if message_id is None:
            return await self._send(room_id, str(uuid.uuid4()), content, attachments, include_messages)
        taking = (room_id, message_id)
        while (first := self._taking.get(taking)) is not None:
            # The same message, still being stored: whether it was taken is
            # known when that is over, not before.
            await asyncio.wait({first})
        mine = self._taking[taking] = asyncio.get_running_loop().create_future()
        try:
            await self._load()
            room = self._require(room_id)
            if await self._has_message(room, taking[1]):
                return self._public(room, include_messages=include_messages)
            return await self._send(room_id, taking[1], content, attachments, include_messages)
        finally:
            self._taking.pop(taking, None)
            mine.set_result(None)

    async def _has_message(self, room: dict[str, Any], message_id: str) -> bool:
        if any(message["id"] == message_id for message in room["messages"]):
            return True
        if self._storage_mode != "sqlite-wal" or not room.get("trimmedCount"):
            return False
        try:
            return await asyncio.to_thread(self._sqlite_store.has_message, room["id"], message_id)
        except RoomStoreError as exc:
            raise ProfileHostError(
                "ROOM_STORE_INVALID", "The local group database is unavailable.", retryable=True
            ) from exc

    async def _send(
        self, room_id: str, new_id: str, content: Any, attachments: Any, include_messages: bool
    ) -> dict[str, Any]:
        clean_attachments = _sanitize_attachments(attachments)
        clean = _bounded_text(
            content,
            label="Group message",
            maximum=MAX_PROFILE_MESSAGE_CHARS,
            empty=bool(clean_attachments),
        )
        if not clean:
            clean = "Review the attached files."
        await self._load()
        room = self._require(room_id)
        if room_id in self._stopping:
            # Not stored yet, and it is taken back if it cannot be.
            raise ProfileHostError("ROOM_BUSY", "This group is being stopped.", retryable=True)
        if self._room_is_running(room):
            if talk.progress(room) is None or clean_attachments or not self._talks_freely(room):
                raise ProfileHostError("ROOM_BUSY", "This group is already responding.", retryable=True)
            await self._join_talk(room, clean, new_id)
            return self._public(room, include_messages=include_messages)
        durable_attachments, created_media = self._materialize_attachments(
            room_id, clean_attachments
        ) if clean_attachments else ([], [])
        responders, directed = self._responders(room, clean)
        previous_messages = list(room["messages"])
        previous_trimmed = int(room.get("trimmedCount", 0))
        previous_watermarks = dict(room["watermarks"])
        previous_run = room.get("run")
        previous_updated_at = room["updatedAt"]
        previous_epoch = self._epochs.get(room_id)
        previous_readiness = {
            profile: dict(value)
            for profile, value in self._readiness.get(room_id, {}).items()
        }
        timestamp = _now()
        message: dict[str, Any] = {
            "id": new_id, "role": "user", "content": clean, "createdAt": timestamp,
        }
        if durable_attachments:
            message["attachments"] = durable_attachments
        self._append_message(room, message)
        self._trim(room)
        epoch = self._epochs.get(room_id, 0) + 1
        self._epochs[room_id] = epoch
        if clean_attachments and responders:
            self._pending_attachments[room_id] = (epoch, clean_attachments)
        else:
            self._pending_attachments.pop(room_id, None)
        previous_talk = room.get("freeTalk")
        freely = self._talks_freely(room)
        if responders:
            # Agents talking freely take one turn at a time, so nobody is at
            # work until the first of them is called.
            self._active[room_id] = set() if freely else set(responders)
        else:
            # Nobody answers this one: every member is on call and none was
            # called. The message is still the group's — it is recorded, and
            # the next mention will be read with it in view — but no run
            # opens. Opening one for an empty membership would leave the group
            # reporting itself as responding with nothing to finish it, and
            # `_run_room` picks its executor with `responders[0]`.
            self._active.pop(room_id, None)
        readiness = self._readiness.setdefault(room_id, {})
        for profile in responders:
            if readiness.get(profile, {}).get("state") != "ready":
                readiness[profile] = {
                    "state": "starting",
                    "updatedAt": timestamp,
                    "error": "",
                }
        boundary = len(room["messages"])
        run_record = self._new_run(room, [] if freely else responders, boundary, timestamp)
        # An unanswered turn leaves the previous run on the record, because
        # that is the last one that happened. Replacing it with an empty run
        # would erase what the group actually did.
        if responders:
            room["run"] = run_record
            if freely:
                room["freeTalk"] = {
                    **previous_talk,
                    "run": talk.new_run(run_record["id"], previous_talk["replyLimit"]),
                }
        room["updatedAt"] = timestamp
        self._opening.add(room_id)
        try:
            await self._persist()
        except Exception:
            self._opening.discard(room_id)
            for path in created_media:
                path.unlink(missing_ok=True)
            room["messages"] = previous_messages
            room["trimmedCount"] = previous_trimmed
            room["watermarks"] = previous_watermarks
            if previous_run is None:
                room.pop("run", None)
            else:
                room["run"] = previous_run
            if previous_talk is not None:
                room["freeTalk"] = previous_talk
            room["updatedAt"] = previous_updated_at
            self._active.pop(room_id, None)
            pending = self._pending_attachments.get(room_id)
            if pending and pending[0] == epoch:
                self._pending_attachments.pop(room_id, None)
            if previous_epoch is None:
                self._epochs.pop(room_id, None)
            else:
                self._epochs[room_id] = previous_epoch
            if previous_readiness:
                self._readiness[room_id] = previous_readiness
            else:
                self._readiness.pop(room_id, None)
            raise
        except BaseException:
            self._opening.discard(room_id)
            raise
        public = self._public(room)
        if not responders:
            self._opening.discard(room_id)
            await self._emit({"roomId": room_id, "type": "updated", "room": public})
            return self._public(room, include_messages=include_messages)
        await self._tell_opening({"roomId": room_id, "type": "updated", "room": public})
        if freely:
            self._start_run(room_id, epoch, self._run_talk(room_id, epoch, self._talk_call(room, clean)))
        elif room.get("mode") == "council":
            self._start_run(room_id, epoch, self._run_council(room_id, epoch, responders, directed))
        else:
            self._start_run(room_id, epoch, self._run_room(room_id, epoch, responders, directed))
        return self._public(room, include_messages=include_messages)

    @staticmethod
    def _new_run(
        room: dict[str, Any], members: list[str], boundary: int, timestamp: str
    ) -> dict[str, Any]:
        stopped = ProfileRoomService._last_stop(room.get("run"))
        return {
            "id": str(uuid.uuid4()),
            # Kept from run to run: an app that was away still learns that
            # somebody stopped the group since, and holds what it had waiting.
            **({"lastStop": stopped} if stopped else {}),
            "mode": str(room.get("mode") or "panel"),
            "state": "running",
            "startedAt": timestamp,
            "finishedAt": "",
            "round": 0,
            "turnCount": 0,
            "members": {
                profile: {
                    "state": "queued",
                    "boundary": boundary,
                    "gatewayRunId": "",
                    "updatedAt": timestamp,
                    "error": "",
                }
                for profile in members
            },
        }

    @staticmethod
    def _last_stop(run: Any) -> str:
        """The last run of a group that was stopped."""
        if not isinstance(run, dict):
            return ""
        return str(run.get("id") if run.get("state") == "aborted" else run.get("lastStop") or "")

    async def _tell_opening(self, event: dict[str, Any]) -> None:
        """Tell the apps of a run before its loop starts; not telling them does
        not keep it from starting."""
        try:
            await self._emit(event)
        except BaseException:
            self._opening.discard(event["roomId"])
            raise

    def _start_run(self, room_id: str, epoch: int, runner: Any) -> None:
        self._opening.discard(room_id)
        self._replaced_runs.pop(room_id, None)
        task = asyncio.create_task(runner, name=f"profile-room:{room_id}")
        self._tasks.add(task)
        self._loops[room_id] = task

        def ended(done: asyncio.Task[Any]) -> None:
            self._tasks.discard(done)
            if self._loops.get(room_id) is done:
                self._loops.pop(room_id, None)
                # Cancelled is Flowly closing: the next start says so of the
                # run. Another epoch is another run, whose own loop ends it.
                if not done.cancelled() and self._epochs.get(room_id) == epoch:
                    self._close_unattended_run(room_id)

        task.add_done_callback(ended)

    def _close_unattended_run(self, room_id: str) -> None:
        """End a run that nothing is answering any more.

        Its loop is over, by an error of its own or by a Stop whose write then
        failed, and the record still says ``running``: the group would look
        busy, and refuse every message, until the next start.
        """
        room = self._rooms.get(room_id)
        if (
            room is None or self._closed or room_id in self._loops or room_id in self._stopping
            or room_id in self._opening
            or not self._room_is_running(room)
        ):
            return
        finished = _now()
        run = room["run"]
        for member in run.get("members", {}).values():
            if isinstance(member, dict) and member.get("state") in _MEMBER_AT_WORK:
                member.update({
                    "state": "failed", "updatedAt": finished, "error": "The group response ended unexpectedly.",
                })
                member.pop("attention", None)
        run.update({"state": "partial", "finishedAt": finished})
        room["updatedAt"] = finished
        kept = talk.progress(room)
        if kept is not None and not kept["endReason"]:
            kept["endReason"] = talk.ERROR
        self._joined.pop(room_id, None)
        self._drop_live(room_id)

        async def tell() -> None:
            try:
                await self._persist()
            except Exception:
                logger.exception("The end of a run in room {} could not be stored", room_id)
            if room_id in self._rooms:
                await self._emit({"roomId": room_id, "type": "run-state", "room": self._public(self._rooms[room_id])})

        telling = asyncio.create_task(tell(), name=f"profile-room-close:{room_id}")
        self._tasks.add(telling)
        telling.add_done_callback(self._tasks.discard)

    async def _join_talk(self, room: dict[str, Any], text: str, message_id: str) -> None:
        """The owner writes while the agents talk: they join the conversation.

        The message is in the group at once. Whoever is writing finishes, and
        the conversation then goes on from the owner's words, however many
        messages came meanwhile. Nothing is cut short, so nothing is paid for
        twice.
        """
        room_id = room["id"]
        message = self._append_message(room, {
            "id": message_id, "role": "user", "content": text, "createdAt": _now(),
        })
        undo_trim = self._trim(room)
        previous = room["updatedAt"]
        room["updatedAt"] = message["createdAt"]
        call = self._talk_call(room, text)
        waiting = self._joined.get(room_id)
        self._joined[room_id] = {
            name: list(dict.fromkeys([*(waiting or {}).get(name, []), *call[name]])) for name in call
        }
        try:
            await self._persist()
        except Exception:
            room["messages"] = [item for item in room["messages"] if item is not message]
            if undo_trim is not None:
                undo_trim()
            room["updatedAt"] = previous
            if waiting is None:
                self._joined.pop(room_id, None)
            else:
                self._joined[room_id] = waiting
            raise
        await self._emit({"roomId": room_id, "type": "updated", "room": self._public(room)})

    async def continue_talk(
        self, raw_id: Any, raw_run_id: Any, *, include_messages: bool = True
    ) -> dict[str, Any]:
        """Let a freely talking group go on from where it ended.

        ``runId`` names the run it goes on from. Asked twice, or late, about a
        run that is no longer the last one, it changes nothing: one press is
        one more run.
        """
        return await self._owned(self._continue_talk(_room_id(raw_id), _room_id(raw_run_id), include_messages))

    async def _continue_talk(self, room_id: str, run_id: str, include_messages: bool) -> dict[str, Any]:
        await self._load()
        room = self._require(room_id)
        if room_id in self._stopping:
            raise ProfileHostError("ROOM_BUSY", "This group is being stopped.", retryable=True)
        if not isinstance(room.get("freeTalk"), dict) or not self._talks_freely(room):
            raise ProfileHostError("ROOM_FREE_TALK_OFF", "Free talk is off on this computer.")
        if self._closed:
            raise ProfileHostError("HOST_STOPPED", "The profile host is shutting down.")
        run = room.get("run")
        if not isinstance(run, dict) or run.get("id") != run_id or self._room_is_running(room):
            return self._public(room, include_messages=include_messages)
        speakers = self._speakers(room, {"first": [], "present": list(room["members"])})
        speakers.last = self._last_speaker(room)
        first = self._next_with_news(room, speakers)
        if not first:
            raise ProfileHostError(
                "ROOM_NOTHING_TO_CONTINUE", "Everyone has already answered. Write something to go on."
            )
        previous = {key: room.get(key) for key in ("run", "freeTalk", "updatedAt")}
        previous_epoch = self._epochs.get(room_id)
        timestamp = _now()
        room["run"] = self._new_run(room, [], len(room["messages"]), timestamp)
        room["freeTalk"] = {
            **room["freeTalk"],
            "run": talk.new_run(room["run"]["id"], room["freeTalk"]["replyLimit"]),
        }
        room["updatedAt"] = timestamp
        epoch = self._epochs[room_id] = self._epochs.get(room_id, 0) + 1
        self._opening.add(room_id)
        try:
            await self._persist()
        except Exception:
            self._opening.discard(room_id)
            room.update(previous)
            if previous_epoch is None:
                self._epochs.pop(room_id, None)
            else:
                self._epochs[room_id] = previous_epoch
            raise
        except BaseException:
            self._opening.discard(room_id)
            raise
        await self._tell_opening({"roomId": room_id, "type": "updated", "room": self._public(room)})
        self._start_run(room_id, epoch, self._run_talk(
            room_id, epoch, {"first": [first], "present": [first]}, resumed=True,
        ))
        return self._public(room, include_messages=include_messages)

    async def save_settings(self, params: dict[str, Any]) -> dict[str, Any]:
        return await self._owned(self._save_settings(params))

    async def _save_settings(self, params: dict[str, Any]) -> dict[str, Any]:
        """Turn free talk on or off for this computer's groups. Off also ends
        the talks that are going: it is what somebody reaches for to stop them."""
        from flowly.live_voice.authority import current_request_owner

        owner = current_request_owner()
        if owner is not None and owner.uid is not None:
            # It lets agents spend on their own: the owner's to allow, not an
            # account's that was only given a voice or a chat here.
            raise ProfileHostError("METHOD_NOT_ALLOWED", "Only this computer's owner can change this.")
        value = params.get("freeTalk")
        if not isinstance(value, bool):
            raise ProfileHostError("INVALID_PARAMS", "freeTalk must be true or false.")
        if self._save_free_talk is None:
            raise ProfileHostError("METHOD_NOT_ALLOWED", "This group operation is not available.")
        try:
            self._save_free_talk(value)
        except (OSError, ValueError) as exc:
            logger.error("The free talk switch could not be saved: {!r}", exc)
            raise ProfileHostError(
                "ROOM_STORE_INVALID", "The setting could not be saved.", retryable=True
            ) from exc
        if not value:
            await self._load()
            await asyncio.gather(*(
                self._end_for_switch(room_id) for room_id, room in list(self._rooms.items())
                if room_id in self._stopping or (self._room_is_running(room) and talk.progress(room) is not None)
            ))
        return {"freeTalk": self.free_talk_capability()}

    async def _end_for_switch(self, room_id: str) -> None:
        """Stop a group's talk because free talk was turned off. The switch is
        off already, so a store that refuses the stop does not keep them going:
        whoever is answering is told to stop, and the loop ends on its own."""
        while room_id in self._stopping:
            # Somebody's own Stop, which may yet fail and be taken back.
            await asyncio.sleep(0.02)
        room = self._rooms.get(room_id)
        if room is None or not self._room_is_running(room) or talk.progress(room) is None:
            return
        try:
            await self.stop(room_id)
        except Exception:
            logger.exception("The free talk in room {} could not be stopped as usual", room_id)
            calls = self._calls_of(room_id)
            for call in calls:
                waiter = self._waiters.get(call)
                if waiter is not None and not waiter.done():
                    waiter.set_exception(ProfileHostError("ROOM_STOPPED", "Free talk was turned off."))
            await asyncio.gather(*(self._abort_turn(*call) for call in calls))

    def _calls_of(self, room_id: str) -> list[tuple[str, str]]:
        """The turns a group has out: answered calls, and any whose answer has
        not come yet, by the id it was called with. It may have begun."""
        calls = list(self._runs.get(room_id, {}).items())
        return calls + [
            (profile, key) for (calling, profile), key in self._calling.items()
            if calling == room_id and (profile, key) not in calls
        ]

    async def _abort_turn(self, profile: str, run_id: str, call: asyncio.Future[Any] | None = None) -> None:
        """Tell a member to stop. One that cannot be reached now is told when
        it can: its link dropped, and it may be working on."""
        # Also by the id it was called with, while that call is unanswered:
        # it may have begun, and the group may be closing.
        unanswered = call is not None and not call.done()
        told = await self._told_to_stop(profile, run_id)
        if told and not unanswered:
            return

        async def later() -> None:
            named = run_id
            if call is not None:
                try:
                    await asyncio.wait({call})
                except asyncio.CancelledError:
                    call.cancel()
                    raise
                if not call.cancelled() and call.exception() is None and isinstance(call.result(), dict):
                    # It began after all, whatever it was told before.
                    named = str(call.result().get("runId") or run_id)
            for pause in _ABORT_PAUSES:
                await asyncio.sleep(pause)
                if await self._told_to_stop(profile, named):
                    return
            logger.warning("Group member {} could not be reached to stop turn {}", profile, named)

        errand = asyncio.create_task(later(), name=f"profile-room-abort:{profile}")
        self._errands.add(errand)
        errand.add_done_callback(self._errands.discard)

    async def _call_member(self, profile: str, params: dict[str, Any]) -> Any:
        """Ask a member for a turn. Its process being stopped while it starts
        cancels the start, not this group: that is a member that failed."""
        try:
            return await self._target_rpc(profile, "chat.send", params, 60)
        except asyncio.CancelledError:
            task = asyncio.current_task()
            if task is None or task.cancelling():
                raise
            raise ProfileHostError("ROOM_MEMBER_FAILED", "This agent was stopped while it was starting.") from None

    async def _told_to_stop(self, profile: str, run_id: str) -> bool:
        try:
            answer = await self._target_rpc(profile, "chat.abort", {"runId": run_id}, 30)
        except Exception as exc:
            return not getattr(exc, "retryable", False)
        return not (isinstance(answer, dict) and answer.get("offline") is True)

    async def stop(
        self, raw_id: Any, *, run_id: Any = None, reason: str = talk.STOPPED
    ) -> None:
        await self._owned(self._stop(_room_id(raw_id), run_id, reason))

    async def _stop(self, room_id: str, run_id: Any, reason: str) -> None:
        await self._load()
        room = self._require(room_id)
        if room_id in self._stopping:
            # The other Stop may yet fail. This one says what came of it, and
            # tries again itself when the group still goes.
            going = (room.get("run") or {}).get("id")
            while room_id in self._stopping:
                await asyncio.sleep(0.02)
            room = self._rooms.get(room_id)
            if room is None or not self._room_is_running(room) or room["run"].get("id") != going:
                return
        run = room.get("run")
        if run_id is not None and (
            not isinstance(run, dict)
            # The owner's own message gives a talk a new run: a stop naming
            # the one before it means the talk that is still going.
            or run_id not in {run.get("id"), *self._replaced_runs.get(room_id, ())}
        ):
            # A stop that names its run and arrives late: that run is over,
            # and the one that is going now is not what it meant.
            return

        previous_epoch = self._epochs.get(room_id)
        previous_messages = list(room["messages"])
        previous_trimmed = int(room.get("trimmedCount", 0))
        previous_watermarks = dict(room["watermarks"])
        previous_run = json.loads(json.dumps(room.get("run"))) if room.get("run") else None
        previous_updated_at = room["updatedAt"]
        previous_talk = json.loads(json.dumps(room["freeTalk"])) if room.get("freeTalk") else None
        previous_joined = self._joined.pop(room_id, None)
        previous_pending = self._pending_attachments.get(room_id)
        runs = self._calls_of(room_id)
        # An answer that is here and not stored yet: its text is kept below,
        # and what it cost must be too, whoever lets go of the waiter first.
        for call in runs:
            waiter = self._waiters.get(call)
            if waiter is not None and waiter.done() and not waiter.cancelled():
                failure = waiter.exception()
                frame = waiter.result() if failure is None else getattr(failure, "frame", None)
                if isinstance(frame, dict):
                    self._stopped_frames.setdefault(room_id, []).append((*call, frame))
        self._stopping.add(room_id)
        held = True
        try:
            finished_at = _now()
            self._checkpoint_aborted_messages(room_id, finished_at)
            self._epochs[room_id] = self._epochs.get(room_id, 0) + 1
            self._pending_attachments.pop(room_id, None)
            run = room.get("run")
            if isinstance(run, dict) and run.get("state") == "running":
                for member in run.get("members", {}).values():
                    if isinstance(member, dict) and member.get("state") in {
                        "queued", "running", "needs_user",
                    }:
                        member.update({
                            "state": "aborted",
                            "updatedAt": finished_at,
                            "error": "The group response was stopped.",
                        })
                run["state"] = "aborted"
                run["finishedAt"] = finished_at
                room["updatedAt"] = finished_at
                kept = talk.progress(room)
                if kept is not None:
                    kept["endReason"] = reason
            try:
                await self._persist()
            except Exception:
                room["messages"] = previous_messages
                room["trimmedCount"] = previous_trimmed
                room["watermarks"] = previous_watermarks
                if previous_run is None:
                    room.pop("run", None)
                else:
                    room["run"] = previous_run
                if previous_talk is not None:
                    room["freeTalk"] = previous_talk
                if previous_joined is not None:
                    self._joined[room_id] = previous_joined
                room["updatedAt"] = previous_updated_at
                if previous_epoch is None:
                    self._epochs.pop(room_id, None)
                else:
                    self._epochs[room_id] = previous_epoch
                if previous_pending is None:
                    self._pending_attachments.pop(room_id, None)
                else:
                    self._pending_attachments[room_id] = previous_pending
                raise

            # Only retire waiters after the partial transcript is durable.  A
            # failed store write therefore leaves the live run recoverable and
            # the caller receives an honest stop failure instead of silent loss.
            for profile, run_id in runs:
                self._remember_turn(self._retired_turns, (profile, run_id))
                waiter = self._waiters.pop((profile, run_id), None)
                if waiter and not waiter.done():
                    waiter.set_exception(ProfileHostError(
                        "ROOM_STOPPED", "The group response was stopped."
                    ))
            # The stop is stored, so the group is free from here on: a message
            # sent while the members are still letting go starts a run of its
            # own, and nothing below may touch what that run shows.
            self._drop_live(room_id)
            self._stopping.discard(room_id)
            held = False
            for profile, run_id, frame in self._stopped_frames.pop(room_id, []):
                try:
                    await self._record_late_terminal(
                        room_id, profile, run_id, str(frame.get("state") or "final"), frame
                    )
                except Exception:
                    logger.exception("What a stopped turn cost could not be stored for room {}", room_id)
            if room_id in self._rooms:
                await self._emit({
                    "roomId": room_id,
                    "type": "run-state",
                    "room": self._public(self._rooms[room_id]),
                })
            await asyncio.gather(*(self._abort_turn(profile, run_id) for profile, run_id in runs))
        finally:
            if held:
                self._stopping.discard(room_id)
                # The stop could not be stored, so the run is as it was, unless
                # its loop saw the stop and left: then nobody would end it.
                self._close_unattended_run(room_id)
                for profile, call, frame in self._stopped_frames.pop(room_id, []):
                    await self.handle_profile_event(
                        profile, "chat", {**frame, "sessionKey": _session_key(room_id), "runId": call}
                    )

    async def stop_for_profile(self, profile: str) -> None:
        await self._load()
        for room_id, room in list(self._rooms.items()):
            run = room.get("run")
            members = run.get("members") if isinstance(run, dict) else None
            member = members.get(profile) if isinstance(members, dict) else None
            if (
                profile in self._active.get(room_id, set())
                or (
                    isinstance(run, dict)
                    and run.get("state") == "running"
                    and isinstance(member, dict)
                    and member.get("state") in {"queued", "running", "needs_user"}
                )
            ):
                if talk.progress(room) is not None:
                    await self._leave_talk(room, profile)
                else:
                    await self.stop(room_id)

    async def _leave_talk(self, room: dict[str, Any], profile: str) -> None:
        """An agent is being stopped while its group talks: the others go on."""
        run_id = self._runs.get(room["id"], {}).get(profile, "")
        waiter = self._waiters.get((profile, run_id))
        if waiter is not None and not waiter.done():
            waiter.set_exception(ProfileHostError("ROOM_MEMBER_FAILED", "This agent was stopped."))
            await self._abort_turn(profile, run_id)

    @staticmethod
    def _prune_run_members(room: dict[str, Any]) -> None:
        """Forget who has left in the last run's record.

        The run names members, and a run naming somebody outside the group is
        a record no reader accepts. What they said stays under their name.
        """
        run = room.get("run")
        members = run.get("members") if isinstance(run, dict) else None
        if isinstance(members, dict):
            run["members"] = {
                name: member for name, member in members.items() if name in room["members"]
            }

    async def remove_profile(self, profile: str) -> None:
        await self._load()
        affected = [room for room in self._rooms.values() if profile in room["members"]]
        if not affected:
            return
        for room in affected:
            if len(room["members"]) <= 2 and self._room_is_running(room):
                # The group ends with this agent. Whoever else is answering in
                # it would go on, paid for, with nobody left to read it.
                await self.stop(room["id"])
        previous = dict(self._rooms)
        # Changed in place: a run in progress holds the same record.
        before = {room["id"]: dict(room) for room in affected}
        dissolved: list[tuple[dict[str, Any], list[str]]] = []
        remaining: list[str] = []
        for room in affected:
            members = [member for member in room["members"] if member != profile]
            if len(members) < 2:
                self._rooms.pop(room["id"])
                dissolved.append((room, members))
                continue
            changed = {
                **room,
                "members": members,
                "memberPolicies": _member_policies(members, room.get("memberPolicies")),
                "watermarks": {
                    name: value for name, value in room["watermarks"].items() if name != profile
                },
                "updatedAt": _now(),
            }
            if isinstance(room.get("run"), dict):
                changed["run"] = dict(room["run"])
            self._prune_run_members(changed)
            room.update(changed)
            remaining.append(room["id"])
        try:
            await self._persist()
        except Exception:
            # Nothing was stored, so nothing happened: the groups, and the
            # files in the ones that would have ended, are as they were.
            for room in affected:
                room.update(before[room["id"]])
            if self._loaded:
                self._rooms = previous
            raise
        for room, _survivors in dissolved:
            room_id = room["id"]
            self._emitted_seq.pop(room_id, None)
            self._readiness.pop(room_id, None)
            self._drop_live(room_id)
            # The group is gone here as surely as through delete(), so its
            # attachments go with it rather than outliving every reference.
            self._delete_room_media(room)
            await self._emit({"roomId": room_id, "type": "deleted"})
        for room_id in remaining:
            self._readiness.get(room_id, {}).pop(profile, None)
            if room_id in self._rooms:
                await self._emit({
                    "roomId": room_id, "type": "updated", "room": self._public(self._rooms[room_id]),
                })
        for room, survivors in dissolved:
            await self._retire_member_sessions(room["id"], survivors)

    async def _retire_member_sessions(
        self, room_id: str, members: list[str], *, cold_ok: bool = False
    ) -> None:
        """Drop a group's session from members it no longer belongs to.

        Skips members that are not already running unless told otherwise:
        deleting a group should not start six bots to tidy up after it, and
        anything skipped here is caught by ``retire_orphaned_sessions`` the
        next time that bot runs for a reason of its own. Failures are the
        same — a leftover session is a cleanup to retry, never a reason to
        fail the operation the reader asked for.
        """
        session_key = _session_key(room_id)
        targets = [
            member for member in members
            if cold_ok
            or self._target_is_running is None
            or self._target_is_running(member)
        ]
        if not targets:
            return
        await asyncio.gather(*(
            self._target_rpc(member, "sessions.delete", {"sessionKey": session_key}, 30)
            for member in targets
        ), return_exceptions=True)

    async def retire_orphaned_sessions(self, profile: str) -> int:
        """Retire this bot's group sessions that no group answers for.

        Called when a runtime is already up, so it costs nothing to start and
        needs no schedule. It is what closes every path a cascade cannot: a
        member removed while its bot was stopped, a group deleted the same
        way, or a crash between the two halves of a delete.

        Deliberately conservative. The live set is only trustworthy once the
        store has actually been read, so a store that will not load sweeps
        nothing at all — the alternative is an empty set that reads as "no
        group owns anything" and deletes every transcript in reach.
        """
        try:
            await self._load()
        except Exception:
            return 0
        if not self._loaded:
            return 0
        try:
            listing = await self._target_rpc(profile, "sessions.list", {}, 30)
        except Exception:
            return 0
        sessions = (listing or {}).get("sessions") if isinstance(listing, dict) else None
        if not isinstance(sessions, list):
            return 0

        orphans: list[str] = []
        for session in sessions:
            key = session.get("key") if isinstance(session, dict) else None
            room_id = _room_id_from_session(key)
            if not room_id:
                continue
            if room_id in self._set_aside:
                continue
            room = self._rooms.get(room_id)
            # Gone, or kept by a group this bot is no longer part of.
            if room is None or profile not in room["members"]:
                orphans.append(str(key))
        if not orphans:
            return 0

        results = await asyncio.gather(*(
            self._target_rpc(profile, "sessions.delete", {"sessionKey": key}, 30)
            for key in orphans
        ), return_exceptions=True)
        retired = sum(1 for result in results if not isinstance(result, BaseException))
        if retired:
            logger.info(
                "Retired {} orphaned group session(s) for profile {}", retired, profile
            )
        return retired

    async def retire_orphaned_media(self) -> int:
        """Delete group attachments on disk that no message points at.

        Writing an attachment and committing the message that carries it are
        two steps, and every failure between them is already undone inline —
        so the only way to strand a file is to die between them. That makes
        this a once-per-process sweep by construction: a crash is what creates
        the work, and a crash is what runs this again.

        It exists because the generated-media sweeper no longer reaches these
        files. That sweeper deleted strays as a side effect of pruning by age,
        which also deleted attachments messages still referenced; taking the
        files out of its reach fixed that and left this behind to do.

        Conservative in the same way as :meth:`retire_orphaned_sessions`: the
        referenced set is only meaningful once the store has actually been
        read, so a store that will not load sweeps nothing. An empty set would
        read as "no message references anything" and clear the folder.
        """
        if self._swept_media:
            return 0
        try:
            await self._load()
        except Exception:
            return 0
        if not self._loaded:
            return 0
        self._swept_media = True

        referenced: set[str] = set()
        for room in self._rooms.values():
            for message in room.get("messages", []):
                referenced.update(media_ids(message))
        if self._storage_mode == "sqlite-wal":
            # What is resident is a window, not the conversation: a file in
            # older history, or in a group set aside as damaged, is still one
            # somebody put there. Unable to ask is a reason to delete nothing.
            try:
                referenced |= await asyncio.to_thread(self._sqlite_store.referenced_media)
            except RoomStoreError:
                self._swept_media = False
                return 0

        # A file written after the references were read belongs to a message
        # that is only now being stored.
        settled = time.time() - _MEDIA_SETTLE_SECONDS

        def _sweep() -> int:
            removed = 0
            try:
                entries = list(self._media_dir.iterdir())
            except OSError:
                return 0
            for path in entries:
                # Ours to judge only if it is a file, carries our prefix, and
                # is not referenced. Anything else in here has another owner.
                if path.name in referenced or not path.name.startswith(GROUP_MEDIA_PREFIX):
                    continue
                try:
                    if not path.is_file() or path.stat().st_mtime > settled:
                        continue
                    path.unlink()
                except OSError:
                    continue
                removed += 1
            return removed

        # Directory work is blocking, and the folder can hold thousands of
        # files. Keep it off the loop that is also serving the group.
        retired = await asyncio.to_thread(_sweep)
        if retired:
            logger.info("Retired {} orphaned group attachment(s)", retired)
        return retired

    async def reclaim_store_space(self) -> dict[str, Any]:
        """Hand back the disk that deleted groups left behind.

        Once per process, for the same reason the orphan sweep is: the work
        is created by deletions that have already happened, and a startup is
        when nothing is waiting on the answer. The store decides whether it
        is worth doing at all — this only picks the moment.

        Off the event loop, because VACUUM rewrites the whole file under an
        exclusive lock and a group must not stop answering while it runs.
        """
        if self._reclaimed_space:
            return {"vacuumed": False, "freedBytes": 0, "skipped": "already"}
        self._reclaimed_space = True
        if self._storage_mode != "sqlite-wal":
            return {"vacuumed": False, "freedBytes": 0, "skipped": "legacy-store"}
        report = await asyncio.to_thread(self._sqlite_store.reclaim_space)
        if report.get("vacuumed"):
            logger.info(
                "Reclaimed {} bytes of group database", report.get("freedBytes", 0)
            )
        return report

    async def storage_report(self) -> dict[str, Any]:
        """What each group is keeping on disk. Deletes nothing, ever.

        Deliberately shaped like a plan rather than an action: it says what
        is large and leaves every decision to whoever asked. The files belong
        to the person who put them in a conversation, and the useful thing a
        product can do with somebody else's data is notice, not tidy.

        Sized from the media directory rather than by walking transcripts.
        A room's attachments carry its id in their name, so the folder can be
        grouped without loading history that the live window no longer holds
        — the reading is O(files) instead of O(every message ever sent).
        """
        try:
            await self._load()
        except Exception:
            return {"rooms": [], "totalBytes": 0, "noticeBytes": _ROOM_MEDIA_NOTICE_BYTES}

        def _measure() -> dict[str, int]:
            sizes: dict[str, int] = {}
            try:
                entries = list(self._media_dir.iterdir())
            except OSError:
                return sizes
            for path in entries:
                if not path.name.startswith(GROUP_MEDIA_PREFIX):
                    continue
                # ``group-<roomId[:8]>-<uuid><ext>``
                parts = path.name[len(GROUP_MEDIA_PREFIX):].split("-", 1)
                if len(parts) != 2 or not parts[0]:
                    continue
                try:
                    if not path.is_file():
                        continue
                    sizes[parts[0]] = sizes.get(parts[0], 0) + path.stat().st_size
                except OSError:
                    continue
            return sizes

        sizes = await asyncio.to_thread(_measure)
        rooms = [
            {
                "roomId": room_id,
                "title": str(room.get("title") or ""),
                "mediaBytes": sizes.get(room_id[:8], 0),
                "overNotice": sizes.get(room_id[:8], 0) >= _ROOM_MEDIA_NOTICE_BYTES,
            }
            for room_id, room in self._rooms.items()
        ]
        rooms.sort(key=lambda entry: -entry["mediaBytes"])
        return {
            "rooms": rooms,
            # Everything the prefix accounts for, including groups that have
            # since been deleted but whose files a failed cleanup left behind.
            "totalBytes": sum(sizes.values()),
            "noticeBytes": _ROOM_MEDIA_NOTICE_BYTES,
        }

    async def resolve_approval(self, raw_id: Any, request_id: Any, decision: Any) -> None:
        room_id = _room_id(raw_id)
        request = self._attention(room_id, request_id, "approval")
        if decision not in {"allow-once", "allow-always", "deny"}:
            raise ProfileHostError("INVALID_PARAMS", "The approval decision is invalid.")
        await self._target_rpc(
            request["profile"], "exec.approval.resolve",
            {"id": request["id"], "decision": decision}, 30,
        )
        await self._clear_attention(room_id, request["id"])

    async def resolve_clarify(self, raw_id: Any, request_id: Any, answer: Any, answers: Any = None) -> None:
        """Answers the member's question: ``answer`` as text, or ``answers`` to
        its questions (checked here for shape, by the member against them)."""
        room_id = _room_id(raw_id)
        request = self._attention(room_id, request_id, "clarify")
        params: dict[str, Any] = {"id": request["id"]}
        if answers is not None:
            from flowly.clarify.answers import ClarifyAnswerError, normalize_wire_answers

            try:
                params["answers"] = normalize_wire_answers(answers)
            except ClarifyAnswerError as error:
                raise ProfileHostError("INVALID_PARAMS", str(error)) from error
        else:
            params["answer"] = _bounded_text(answer, label="Answer", maximum=MAX_PROFILE_MESSAGE_CHARS)
        await self._target_rpc(request["profile"], "agent.clarify.resolve", params, 30)
        await self._clear_attention(room_id, request["id"])

    async def handle_profile_event(
        self,
        profile: str,
        event: str,
        payload: dict[str, Any],
    ) -> bool:
        room_id = _room_id_from_session(payload.get("sessionKey"))
        run_id = str(payload.get("runId") or "")
        if not room_id and run_id:
            for candidate, runs in self._runs.items():
                if runs.get(profile) == run_id:
                    room_id = candidate
                    break
        if room_id and not run_id:
            run_id = self._runs.get(room_id, {}).get(profile, "")
        if not room_id or room_id not in self._rooms:
            return False
        if room_id in self._stopping:
            # The stop transaction already captured the last published prefix.
            # Frames racing the durable write belong to the cancelled run and
            # must not resurrect its live bubble or create a duplicate message.
            if event == "chat" and str(payload.get("state") or "") in {"final", "aborted", "error"}:
                self._stopped_frames.setdefault(room_id, []).append((profile, run_id, dict(payload)))
            return True
        if (profile, run_id) in self._retired_turns or (
            profile not in self._active.get(room_id, set())
            and self._runs.get(room_id, {}).get(profile) != run_id
        ):
            # Internal room sessions must never leak into the ordinary profile
            # event stream. A terminal frame can legitimately arrive after an
            # abort, timeout, or host restart; record its disposition without
            # mutating the transcript or advancing the delivery watermark.
            if event == "chat" and str(payload.get("state") or "") in {
                "final", "aborted", "error",
            }:
                await self._record_late_terminal(
                    room_id, profile, run_id, str(payload.get("state") or "error"), payload
                )
            return True

        if event in {"exec.approval.requested", "agent.clarify.requested"}:
            request_id = str(payload.get("id") or "")
            if request_id:
                kind = "approval" if event.startswith("exec.") else "clarify"
                self._attentions.setdefault(room_id, {})[request_id] = {
                    "kind": kind,
                    "profile": profile,
                    "id": request_id,
                    "request": self._safe_request(payload),
                }
                member = self._run_member(self._rooms[room_id], profile)
                if member is not None:
                    member["state"] = "needs_user"
                    member["attention"] = dict(
                        self._attentions[room_id][request_id]
                    )
                    member["updatedAt"] = _now()
                    await self._persist()
                await self._emit({
                    "roomId": room_id,
                    "type": "attention",
                    "profile": profile,
                    "room": self._public(self._rooms[room_id]),
                })
            return True
        if event in {"exec.approval.resolved", "agent.clarify.resolved"}:
            request_id = str(payload.get("id") or "")
            if request_id:
                await self._clear_attention(room_id, request_id)
            return True

        key = (profile, run_id)
        waiter = self._waiters.get(key)
        if waiter is None:
            if run_id:
                if key not in self._early and len(self._early) >= 64:
                    return True
                queued = self._early.setdefault(key, [])
                if len(queued) < 256:
                    queued.append((event, dict(payload)))
            return True
        if event == "agent":
            stream = payload.get("stream")
            inner = payload.get("data") if isinstance(payload.get("data"), dict) else {}
            if stream == "assistant" and isinstance(inner.get("text"), str):
                text = str(inner["text"])
                room_streams = self._streams.setdefault(room_id, {})
                room_streams[profile] = room_streams.get(profile, "") + text
                await self._emit_live(room_id, "stream", profile)
            elif stream == "tool" and self._update_activity(room_id, profile, inner):
                await self._emit_live(room_id, "activity", profile)
            return True
        if event != "chat":
            return True
        state = str(payload.get("state") or "")
        if state == "tool_progress":
            call = payload.get("call")
            revision = payload.get("revision")
            iteration = payload.get("iterationIdx")
            if (
                isinstance(call, dict)
                and isinstance(iteration, int) and not isinstance(iteration, bool)
                and 0 <= iteration <= 9_007_199_254_740_991
                and isinstance(call.get("index"), int) and not isinstance(call["index"], bool)
                and 0 <= call["index"] < 128
                and isinstance(revision, int) and not isinstance(revision, bool)
                and 0 < revision <= 9_007_199_254_740_991
                and isinstance(call.get("state"), str) and call["state"] in _TOOL_EXECUTION_STATES
                and self._update_activity(room_id, profile, {
                    "phase": "progress", "toolCallId": call.get("id"),
                    "name": call.get("name"), "argumentsJson": call.get("arguments"),
                    "executionState": call.get("state"), "progressRevision": revision,
                    "result": call.get("result"), "resultTruncated": call.get("resultTruncated"),
                })
            ):
                await self._emit_live(room_id, "activity", profile)
            return True
        if state == "iteration_step":
            if payload.get("role") == "assistant":
                self._streams.get(room_id, {}).pop(profile, None)
            changed = self._iteration_activities(room_id, profile, payload)
            await self._emit_live(room_id, "activity" if changed else "stream", profile)
            return True
        if state not in {"final", "aborted", "error"}:
            return True
        # Keep the terminal and its last published prefix reachable until the
        # member task durably commits it.  Stop can race the tiny window
        # between this frame and ``_commit_member_terminal``; removing either
        # here used to turn an already-visible answer into an empty stopped
        # row.  ``_finish_member`` owns the cleanup after commit/abort.
        if waiter.done():
            if waiter.cancelled():
                # It ran out of time, and is being told so: what it cost is counted.
                self._after_turn[key] = dict(payload)
                while len(self._after_turn) > 256:
                    self._after_turn.popitem(last=False)
            return True
        if state == "final":
            waiter.set_result(payload)
        else:
            failure = ProfileHostError(
                "ROOM_MEMBER_FAILED",
                "A group member stopped before completing its response."
                if state == "aborted"
                else str(payload.get("errorMessage") or "A group member could not complete its response.")[:500],
            )
            # Why, as the app knows it (a spent week, an unconfirmed email),
            # and what the turn cost before it failed.
            failure.frame = payload  # type: ignore[attr-defined]
            waiter.set_exception(failure)
        return True

    async def shutdown(self) -> None:
        if self._closed:
            return
        if self._works:
            await asyncio.wait(set(self._works), timeout=10)
        for room_id, room in list(self._rooms.items()):
            if self._room_is_running(room):
                await self.stop(room_id, reason=talk.INTERRUPTED)
        self._closed = True
        prepare_tasks = list(self._prepare_tasks.values())
        for task in prepare_tasks:
            task.cancel()
        await asyncio.gather(*prepare_tasks, return_exceptions=True)
        self._prepare_tasks.clear()
        tasks = [*self._tasks, *self._errands]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        publishers = list(self._live_publish_tasks.values())
        for task in publishers:
            task.cancel()
        await asyncio.gather(*publishers, return_exceptions=True)
        self._live_publish_tasks.clear()
        for waiter in self._waiters.values():
            if not waiter.done():
                waiter.set_exception(ProfileHostError(
                    "HOST_STOPPED", "The profile host is shutting down."
                ))
        self._waiters.clear()
        # Cancelling the turns above abandons the writes they were awaiting,
        # but those writes still hold the store lock and still owe it their
        # revision. Let them land before the host is considered stopped.
        await self.flush_pending_commits()

    async def _run_room(
        self,
        room_id: str,
        epoch: int,
        responders: list[str],
        _directed: bool = False,
    ) -> None:
        room = self._rooms.get(room_id)
        if room is None:
            return
        snapshot = [dict(message) for message in room["messages"]]
        group_run = room.get("run") if isinstance(room.get("run"), dict) else {}
        group_run_id = str(group_run.get("id") or uuid.uuid4())
        executor = "default" if "default" in responders else responders[0]
        pending = self._pending_attachments.get(room_id)
        attachments = pending[1] if pending and pending[0] == epoch else []

        async def run_member(profile: str) -> None:
            run_id = ""
            try:
                if not self._current(room_id, epoch):
                    return
                start = max(0, int(room["watermarks"].get(profile, 0)))
                member = self._run_member(room, profile)
                boundary = int((member or {}).get("boundary", len(snapshot)))
                delta = [
                    message for message in snapshot[start:]
                    if message.get("role") != "assistant" or message.get("profile") != profile
                ][-_MAX_CONTEXT_MESSAGES:]
                if not delta:
                    return
                params: dict[str, Any] = {
                    "sessionKey": _session_key(room_id),
                    "message": self._prompt(room, profile, delta),
                    "thinking": False,
                    "idempotencyKey": f"room-{group_run_id}-{profile}",
                    "disabledTools": ["message_profile"] + (
                        [] if profile == executor else _GROUP_NON_EXECUTOR_DISABLED_TOOLS
                    ),
                    "turnOrigin": "group",
                    "groupOwnerText": self._owner_text(room, delta),
                }
                if attachments:
                    params["attachments"] = attachments
                accepted = await self._call_member(profile, params)
                run_id = str((accepted or {}).get("runId") or "")
                if not run_id:
                    raise ProfileHostError(
                        "ROOM_START_FAILED",
                        "A group member did not accept the response.",
                        retryable=True,
                    )
                await self._set_member_readiness(room_id, profile, "ready")
                self._runs.setdefault(room_id, {})[profile] = run_id
                if member is not None:
                    member.update({
                        "state": "running",
                        "gatewayRunId": run_id,
                        "updatedAt": _now(),
                        "error": "",
                    })
                    member.pop("attention", None)
                    await self._persist()
                if not self._current(room_id, epoch):
                    await self._abort_turn(profile, run_id)
                    return
                future = asyncio.get_running_loop().create_future()
                self._waiters[(profile, run_id)] = future
                for queued_event, queued_payload in self._early.pop((profile, run_id), []):
                    await self.handle_profile_event(profile, queued_event, queued_payload)
                terminal = await asyncio.wait_for(future, self._member_timeout)
                await self._commit_member_terminal(
                    room_id, profile, terminal, boundary, epoch
                )
                if self._current(room_id, epoch):
                    self._finish_member(room_id, profile)
                    await self._emit({
                        "roomId": room_id,
                        "type": "updated",
                        "profile": profile,
                        "room": self._public(room),
                    })
            except asyncio.TimeoutError:
                if run_id:
                    await self._abort_turn(profile, run_id)
                await self._member_error(
                    room_id, profile, "A group member took too long to respond.", epoch
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                _log_member_failure(room_id, profile, exc)
                reason = _member_failure_text(exc, "This group member could not answer.")
                if not run_id:
                    await self._set_member_readiness(room_id, profile, "error", reason)
                await self._member_error(
                    room_id, profile, reason, epoch, terminal=getattr(exc, "frame", None)
                )
            finally:
                waiter = self._waiters.pop((profile, run_id), None)
                if run_id and (waiter is None or waiter.cancelled() or not waiter.done()):
                    self._leave_turn(room_id, profile, run_id)
                if self._runs.get(room_id, {}).get(profile) == run_id:
                    self._runs[room_id].pop(profile, None)
                if (
                    self._current(room_id, epoch)
                    and profile in self._active.get(room_id, set())
                ):
                    self._finish_member(room_id, profile)
                    await self._emit({
                        "roomId": room_id,
                        "type": "run-state",
                        "profile": profile,
                        "room": self._public(room),
                    })

        try:
            await asyncio.gather(*(run_member(profile) for profile in responders))
        finally:
            if self._epochs.get(room_id) == epoch:
                pending = self._pending_attachments.get(room_id)
                if pending and pending[0] == epoch:
                    self._pending_attachments.pop(room_id, None)
                await self._settle_run(room_id)
                self._drop_live(room_id)
                if room_id in self._rooms:
                    await self._emit({
                        "roomId": room_id,
                        "type": "run-state",
                        "room": self._public(self._rooms[room_id]),
                    })

    async def _run_council(
        self,
        room_id: str,
        epoch: int,
        responders: list[str],
        directed: bool = False,
    ) -> None:
        room = self._rooms.get(room_id)
        if room is None:
            return
        run = room.get("run") if isinstance(room.get("run"), dict) else {}
        group_run_id = str(run.get("id") or uuid.uuid4())
        executor = "default" if "default" in room["members"] else responders[0]
        pending = self._pending_attachments.get(room_id)
        attachments = pending[1] if pending and pending[0] == epoch else []
        current = list(responders)
        turn_count = 0
        self._active[room_id] = set()

        try:
            for round_index in range(_MAX_COUNCIL_ROUNDS):
                if not current or turn_count >= _MAX_COUNCIL_TURNS:
                    break
                run["round"] = round_index + 1
                await self._persist()
                next_profiles: set[str] = set()
                for profile in current:
                    if turn_count >= _MAX_COUNCIL_TURNS or not self._current(room_id, epoch):
                        break
                    start = max(0, int(room["watermarks"].get(profile, 0)))
                    boundary = len(room["messages"])
                    delta = [
                        message for message in room["messages"][start:]
                        if message.get("role") != "assistant"
                        or message.get("profile") != profile
                    ][-_MAX_CONTEXT_MESSAGES:]
                    if not delta:
                        continue
                    _outcome, response = await self._take_turn(
                        room_id, epoch, profile, boundary,
                        key=f"room-{group_run_id}-c{round_index + 1}-{turn_count + 1}-{profile}",
                        params={
                            "message": self._prompt(room, profile, delta),
                            "groupOwnerText": self._owner_text(room, delta),
                            "disabledTools": ["message_profile"] + (
                                [] if profile == executor else _GROUP_NON_EXECUTOR_DISABLED_TOOLS
                            ),
                            **({"attachments": attachments} if attachments and round_index == 0 else {}),
                        },
                    )
                    turn_count += 1
                    run["turnCount"] = turn_count
                    if response:
                        if not directed:
                            next_profiles.add(profile)
                        _everyone, mentions = _parse_mentions(response, room["members"], self._profile_labels())
                        next_profiles.update(mentions)
                current = [
                    profile for profile in room["members"] if profile in next_profiles
                ]
        finally:
            if self._epochs.get(room_id) == epoch:
                pending = self._pending_attachments.get(room_id)
                if pending and pending[0] == epoch:
                    self._pending_attachments.pop(room_id, None)
                await self._settle_run(room_id)
                self._drop_live(room_id)
                if room_id in self._rooms:
                    await self._emit({
                        "roomId": room_id,
                        "type": "run-state",
                        "room": self._public(self._rooms[room_id]),
                    })

    @staticmethod
    def _owner_text(room: dict[str, Any], delta: list[dict[str, Any]]) -> str:
        """The owner's own words behind a member's turn.

        A member is sent everybody's words as one text. These are the only
        ones that may count as the owner asking, or as something to remember.
        """
        said = [message for message in delta if message.get("role") == "user"]
        if not said:
            said = [message for message in room["messages"] if message.get("role") == "user"][-1:]
        return "\n\n".join(talk.own_words(str(message.get("content") or "")) for message in said)

    @staticmethod
    def _last_said(room: dict[str, Any], profile: str) -> str:
        return next((
            str(message["id"]) for message in reversed(room["messages"])
            if message.get("profile") == profile
        ), "")

    async def _take_turn(
        self,
        room_id: str,
        epoch: int,
        profile: str,
        boundary: int,
        *,
        key: str,
        params: dict[str, Any],
        timeout: float | None = None,
        may_call: Callable[[], bool] = lambda: True,
    ) -> tuple[str, str]:
        """One member's turn, from calling it to storing what it said.

        Returns how it ended (``reply``, ``pass``, ``failed``, ``stopped``,
        ``uncalled`` when ``may_call`` said no after the write before it, or
        ``unsaved`` when the store would not take the reply)
        and the text of a reply. Raises only for what is not this member's
        doing: the store refusing the write that comes before the call, and a
        cancelled run.
        """
        room = self._rooms[room_id]
        run_id = ""
        terminal: dict[str, Any] | None = None
        call: asyncio.Future[Any] | None = None
        unsaved = waited = False
        limit = time.monotonic() + (timeout or self._member_timeout)
        self._active.setdefault(room_id, set()).add(profile)
        members = room["run"].setdefault("members", {})
        member = members.setdefault(profile, {})
        member.update({
            "state": "queued",
            "boundary": boundary,
            "gatewayRunId": "",
            "updatedAt": _now(),
            "error": "",
        })
        for name in ("attention", "lateResult", "code"):
            member.pop(name, None)
        # Who is answering, from the start of the turn: the first words can be
        # ten seconds away, and until then the group looked idle. An app takes
        # a new member at work only from a group that is newer than its own.
        room["updatedAt"] = _after(room["updatedAt"])
        await self._emit({"roomId": room_id, "type": "updated", "profile": profile, "room": self._public(room)})
        await self._persist()
        if not self._current(room_id, epoch):
            # Stopped while that was told or written: the member was never called.
            return "stopped", ""
        if not may_call():
            member.update({"state": "aborted", "updatedAt": _now()})
            self._finish_member(room_id, profile)
            return "uncalled", ""
        self._calling[(room_id, profile)] = key
        try:
            # Starting the agent and its answer to the call are part of the
            # turn's time. A call given up on is not torn up halfway: it is
            # waited for, and its turn stopped, behind the group's back.
            call = asyncio.ensure_future(self._call_member(profile, {
                "sessionKey": _session_key(room_id),
                "thinking": False,
                "idempotencyKey": key,
                "turnOrigin": "group",
                **params,
            }))
            accepted = await asyncio.wait_for(asyncio.shield(call), max(0.0, limit - time.monotonic()))
            run_id = str((accepted or {}).get("runId") or "")
            if not run_id:
                raise ProfileHostError(
                    "ROOM_START_FAILED",
                    "A group member did not accept the response.",
                    retryable=True,
                )
            if params.get("groupTalk") and (accepted or {}).get("groupTalk") is not True:
                # This agent runs a version that would answer with every tool
                # it has. Nobody may be watching, so it does not get to.
                # (The handler below stops the turn it just accepted.)
                raise ProfileHostError(
                    "ROOM_MEMBER_FAILED", "This agent runs an older version of Flowly. Restart it to join."
                )
            if not self._current(room_id, epoch):
                # Stopped while it was being called; the stop named the call.
                raise ProfileHostError("ROOM_STOPPED", "The group response was stopped.")
            self._runs.setdefault(room_id, {})[profile] = run_id
            if self._calling.get((room_id, profile)) == key:
                self._calling.pop((room_id, profile), None)
            await self._set_member_readiness(room_id, profile, "ready")
            member.update({
                "state": "running",
                "gatewayRunId": run_id,
                "updatedAt": _now(),
            })
            await self._persist()
            if not self._current(room_id, epoch):
                await self._abort_turn(profile, run_id)
                return "stopped", ""
            future = asyncio.get_running_loop().create_future()
            self._waiters[(profile, run_id)] = future
            waited = True
            for queued_event, queued_payload in self._early.pop((profile, run_id), []):
                await self.handle_profile_event(profile, queued_event, queued_payload)
            terminal = await asyncio.wait_for(future, max(0.0, limit - time.monotonic()))
            before = self._last_said(room, profile)
            try:
                response = await self._commit_member_terminal(
                    room_id, profile, terminal, boundary, epoch
                )
            except Exception:
                unsaved = True
                raise
            if not self._current(room_id, epoch):
                return "stopped", ""
            self._finish_member(room_id, profile)
            await self._emit({
                "roomId": room_id,
                "type": "updated",
                "profile": profile,
                "room": self._public(room),
            })
            return ("reply" if self._last_said(room, profile) != before else "pass"), response
        except asyncio.TimeoutError:
            # Its answer to the abort is not waited on for long, and not
            # needed: a later message to it queues behind this turn. A call
            # that was never answered may have begun all the same.
            await self._abort_turn(profile, run_id or key, call)
            await self._member_error(
                room_id, profile, "A group member took too long to respond.", epoch,
                terminal=self._after_turn.pop((profile, run_id), None), turn=run_id or key,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if self._current(room_id, epoch):
                _log_member_failure(room_id, profile, exc)
            reason = _member_failure_text(exc, "This group member could not answer.")
            if not run_id:
                await self._set_member_readiness(room_id, profile, "error", reason)
            stopped = waited and getattr(exc, "code", "") == "ROOM_STOPPED"  # The stop has told it already.
            if terminal is None and getattr(exc, "frame", None) is None and not stopped:
                # Not an answer of the member's: it may be working all the
                # same (its answer to the call was lost, or the group was
                # stopped meanwhile), and nobody will read it.
                await self._abort_turn(profile, run_id or key, call)
            await self._member_error(
                room_id, profile, reason, epoch, terminal=getattr(exc, "frame", None) or terminal,
                # Its answer to the call was lost: it may have worked all the same.
                turn=run_id or (key if getattr(exc, "retryable", False) else ""),
            )
            if unsaved and self._current(room_id, epoch):
                return "unsaved", ""
        finally:
            # (By now the group may be calling the same member for another run.)
            if self._calling.get((room_id, profile)) == key:
                self._calling.pop((room_id, profile), None)
            self._waiters.pop((profile, run_id), None)
            if terminal is None:
                self._leave_turn(room_id, profile, run_id or key, key)
            if self._runs.get(room_id, {}).get(profile) == run_id:
                self._runs[room_id].pop(profile, None)
            if (
                self._current(room_id, epoch)
                and profile in self._active.get(room_id, set())
            ):
                self._finish_member(room_id, profile)
        return ("failed" if self._current(room_id, epoch) else "stopped"), ""

    def _leave_turn(self, room_id: str, profile: str, *names: str) -> None:
        """A turn nobody waits on any more. What it may still say belongs to
        no other, and what it said while it was being given up on is a cost."""
        room = self._rooms.get(room_id)
        counted = False
        for name in dict.fromkeys(names):
            turn = (profile, name)
            self._remember_turn(self._retired_turns, turn)
            frames = [self._after_turn.pop(turn, None), *(
                payload for event, payload in self._early.pop(turn, []) if event == "chat"
                and str(payload.get("state") or "") in {"final", "aborted", "error"}
            )]
            for frame in frames:
                if room is not None and frame is not None:
                    counted |= self._count_turn(room, profile, frame, late=True, run_id=name) is not None
        if not counted or self._closed:
            return

        async def keep() -> None:
            try:
                await self._persist()
            except Exception:
                logger.exception("What a turn in room {} cost could not be stored", room_id)

        keeping = asyncio.create_task(keep(), name=f"profile-room-cost:{room_id}")
        self._tasks.add(keeping)
        keeping.add_done_callback(self._tasks.discard)

    # ── Free talk ────────────────────────────────────────────────────────

    def _speakers(self, room: dict[str, Any], call: dict[str, list[str]]) -> talk.Speakers:
        """The order for a run: whoever the owner called by name first, then
        whoever has waited longest among those the message was for."""
        policies = _member_policies(room["members"], room.get("memberPolicies"))
        return talk.Speakers(
            room["members"], call["first"],
            [
                member for member in room["members"]
                if policies[member] == MEMBER_POLICY_ALWAYS or member in call["present"]
            ],
        )

    def _talk_call(self, room: dict[str, Any], text: str) -> dict[str, list[str]]:
        """Whom a message calls into the conversation, and who begins it."""
        responders, directed = self._responders(room, text)
        named = talk.named_in(talk.own_words(text), room["members"], self._profile_labels()) if directed else []
        first = [*(member for member in named if member in responders), *responders] if directed else []
        return {"first": list(dict.fromkeys(first)), "present": responders}

    @staticmethod
    def _last_speaker(room: dict[str, Any]) -> str:
        last = room["messages"][-1] if room["messages"] else {}
        return str(last.get("profile") or "")

    @staticmethod
    def _unread(room: dict[str, Any], profile: str) -> list[dict[str, Any]]:
        """What the group has said since this member last read it."""
        start = max(0, int(room["watermarks"].get(profile, 0)))
        return [
            message for message in room["messages"][start:]
            if message.get("role") != "assistant" or message.get("profile") != profile
        ][-_MAX_CONTEXT_MESSAGES:]

    def _next_with_news(self, room: dict[str, Any], speakers: talk.Speakers) -> str:
        """The next speaker who has something to answer, or ``""``."""
        waited = {
            str(message["profile"]): index
            for index, message in enumerate(room["messages"]) if message.get("profile")
        }
        while member := speakers.next(waited):
            if self._unread(room, member):
                return member
            speakers.said_pass(member)
        return ""

    async def _run_talk(
        self, room_id: str, epoch: int, call: dict[str, list[str]], *, resumed: bool = False
    ) -> None:
        """A group talking freely: one member at a time until a rule ends it.

        ``flowly.profile_room_talk`` holds the rules. This loop only applies
        them between two replies, and looks again after every wait whether the
        run is still the one it was started for.
        """
        started = time.monotonic()
        room = self._rooms.get(room_id)
        if room is None:
            return
        self._late_cost.pop(room_id, None)
        speakers = self._speakers(room, call)
        speakers.last = self._last_speaker(room) if resumed else ""
        circles = talk.Circles()
        pending = self._pending_attachments.get(room_id)
        attachments = pending[1] if pending and pending[0] == epoch else []
        given: set[str] = set()
        costliest = 0
        closing = False
        reason, resume_at = talk.ERROR, ""
        try:
            while self._current(room_id, epoch):
                joined = self._joined.pop(room_id, None)
                costliest = max(costliest, self._late_cost.pop(room_id, 0))
                if joined is not None:
                    await self._restart_talk(room)
                    started = time.monotonic()
                    earlier = speakers.present
                    speakers = self._speakers(room, joined)
                    speakers.present |= earlier
                    circles = talk.Circles()
                    costliest = 0
                    resumed = False
                    continue
                run = talk.progress(room)
                if run is None:
                    return
                speakers.keep(room["members"])
                reason = ""
                left = self._talk_seconds - (time.monotonic() - started)
                if not self._talks_freely(room):
                    # Switched off while they talked.
                    reason = talk.STOPPED
                elif run["turns"] >= run["replyLimit"]:
                    reason = talk.CAP
                elif run["tokens"] + costliest > talk.token_ceiling(run):
                    # One more turn like the costliest so far would pass it.
                    reason = talk.BUDGET
                elif left <= 0:
                    reason = talk.TIME
                elif len(speakers.able()) < 2:
                    reason = talk.MEMBER_FAILED
                else:
                    resume_at = talk.hour_over_until(room["freeTalk"], datetime.now(timezone.utc))
                    if resume_at:
                        reason = talk.BUDGET
                if reason:
                    return
                speaker = self._next_with_news(room, speakers)
                if not speaker:
                    reason = talk.QUIET
                    return
                reason = talk.ERROR
                talk.begin_turn(room["freeTalk"], run, datetime.now(timezone.utc))
                room["run"]["turnCount"] = min(run["turns"], _MAX_COUNCIL_TURNS)
                delta = self._unread(room, speaker)
                spent = run["tokens"]
                outcome, text = await self._take_turn(
                    room_id, epoch, speaker, len(room["messages"]),
                    key=f"room-{run['id']}-t{run['turns']}-{speaker}",
                    timeout=min(self._member_timeout, talk.TURN_SECONDS, left),
                    # What an earlier turn cost may have come while this one
                    # was being written down.
                    may_call=lambda run=run, costliest=costliest: self._talks_freely(room) and (
                        run["tokens"] + max(costliest, self._late_cost.get(room_id, 0)) <= talk.token_ceiling(run)
                    ),
                    params={
                        "message": self._talk_prompt(room, speaker, delta, run, resumed, speakers.failed),
                        "groupTalk": True,
                        "groupOwnerText": self._owner_text(room, delta),
                        "disabledTools": ["message_profile"],
                        # For an agent on a version from before ``groupTalk``:
                        # it knows this, until its answer shows what it is.
                        "allowedTools": list(TALK_TOOLS),
                        **({"attachments": attachments} if attachments and speaker not in given else {}),
                    },
                )
                if outcome == "uncalled":
                    continue
                given.add(speaker)
                costliest = max(costliest, run["tokens"] - spent)
                if outcome == "unsaved":
                    reason = talk.ERROR
                    return
                if outcome == "reply":
                    labels = self._profile_labels()
                    speakers.spoke(speaker, talk.named_in(text, room["members"], labels))
                    circling = circles.add(text)
                    if room_id in self._joined:
                        continue
                    if talk.asks_user(text):
                        reason = talk.NEEDS_USER
                        return
                    if circling:
                        reason = talk.CIRCLING
                        return
                elif outcome == "pass":
                    speakers.said_pass(speaker)
                elif outcome == "failed":
                    speakers.dropped(speaker)
        except asyncio.CancelledError:
            # Flowly is closing: what is stored says the run goes on, and the
            # next start reads that as interrupted.
            closing = True
            raise
        except Exception:
            logger.exception("The free talk in room {} ended on an error", room_id)
            reason = talk.ERROR
        finally:
            if not closing and self._current(room_id, epoch) and self._room_is_running(self._rooms[room_id]):
                await self._end_talk(room_id, epoch, reason or talk.ERROR, resume_at)

    async def _restart_talk(self, room: dict[str, Any]) -> None:
        """Go on from what the owner just wrote, as a run with its own limit."""
        kept = talk.progress(room)
        if kept is not None:
            kept["endReason"] = talk.USER_MESSAGE
        self._replaced_runs.setdefault(room["id"], set()).add(str(room["run"]["id"]))
        room["run"] = self._new_run(room, [], len(room["messages"]), _now())
        room["freeTalk"] = {
            **room["freeTalk"],
            "run": talk.new_run(room["run"]["id"], room["freeTalk"]["replyLimit"]),
        }
        await self._persist()
        await self._emit({"roomId": room["id"], "type": "run-state", "room": self._public(room)})

    async def _end_talk(self, room_id: str, epoch: int, reason: str, resume_at: str) -> None:
        """Write the end of a run. It never stays ``running``: a store that
        refuses this too leaves the end in memory, and the next start finds an
        interrupted run."""
        room = self._rooms[room_id]
        run = room["run"]
        finished = _now()
        for name, member in list(run["members"].items()):
            if member.get("state") in _MEMBER_AT_WORK:
                member.update({"state": "aborted", "updatedAt": finished})
                member.pop("attention", None)
        run["state"] = talk.END_STATES[reason]
        run["finishedAt"] = finished
        room["updatedAt"] = finished
        self._joined.pop(room_id, None)
        kept = talk.progress(room)
        if kept is not None:
            kept["endReason"] = reason
            kept["resumeAt"] = resume_at if reason == talk.BUDGET else ""
        pending = self._pending_attachments.get(room_id)
        if pending and pending[0] == epoch:
            self._pending_attachments.pop(room_id, None)
        try:
            await self._persist()
        except Exception:
            logger.exception("The end of a free talk in room {} could not be stored", room_id)
        if self._epochs.get(room_id) != epoch or room_id not in self._rooms:
            return
        self._drop_live(room_id)
        await self._emit({"roomId": room_id, "type": "run-state", "room": self._public(room)})

    def _talk_prompt(
        self, room: dict[str, Any], profile: str, delta: list[dict[str, Any]],
        run: dict[str, Any], resumed: bool, failed: set[str],
    ) -> str:
        labels = self._profile_labels()
        return "\n".join((
            *talk.instructions(
                name=labels.get(profile) or profile,
                title=room["title"],
                others=[
                    (labels.get(member) or member, member)
                    for member in room["members"] if member != profile and member not in failed
                ],
                gone=[labels.get(member) or member for member in room["members"] if member in failed],
                number=run["turns"], limit=run["replyLimit"], resumed=resumed and run["turns"] == 1,
            ),
            self._transcript(delta, labels) or "(No new text.)",
        ))

    async def _commit_member_terminal(
        self,
        room_id: str,
        profile: str,
        terminal: dict[str, Any],
        boundary: int,
        epoch: int,
    ) -> str:
        if not self._current(room_id, epoch):
            return ""
        room = self._rooms[room_id]
        member = self._run_member(room, profile)
        response = _final_text(terminal)
        # Agents talking only talk: a file one asked another for is not sent.
        attachments, created_media = ([], []) if talk.progress(room) is not None else (
            await self._import_terminal_attachments(room_id, profile, terminal)
        )
        if not self._current(room_id, epoch):
            for path in created_media:
                path.unlink(missing_ok=True)
            return ""
        substantive_text = bool(response) and not _is_pass(response)
        substantive = substantive_text or bool(attachments)
        added: list[dict[str, Any]] = []
        undo_trim: Callable[[], None] | None = None
        if substantive:
            calls = self._tool_calls(room_id, profile)
            for part in _reply_parts(response) or [""]:
                added.append({
                    "id": str(uuid.uuid4()),
                    "role": "assistant",
                    "profile": profile,
                    "content": part,
                    "createdAt": _now(),
                })
            if attachments:
                added[-1]["attachments"] = attachments
            if calls:
                added[0]["toolCalls"] = calls
                added[0]["tools"] = [call["name"] for call in calls]
            for message in added:
                self._append_message(room, message)
            undo_trim = self._trim(room)
        elif created_media:
            for path in created_media:
                path.unlink(missing_ok=True)
        # Delivery is acknowledged only after a terminal response has been
        # incorporated. A timeout/crash therefore leaves the old watermark
        # intact and the missed context is retried.
        previous_watermark = int(room["watermarks"].get(profile, 0))
        previous_member = dict(member) if member is not None else {}
        delivered_boundary = int((member or {}).get("boundary", boundary))
        room["watermarks"][profile] = min(
            delivered_boundary, len(room["messages"])
        )
        if member is not None:
            member.update({
                "state": "completed",
                "updatedAt": _now(),
                "error": "",
            })
            member.pop("attention", None)
        # Folded whether or not the reply was substantive: a member that
        # answered "(pass)" still spent the tokens it took to decide that.
        undo_usage = self._count_turn(room, profile, terminal)
        going = talk.progress(room)
        if going is not None and added:
            going["replies"] += 1
        room["updatedAt"] = _now()
        try:
            try:
                await self._persist()
            except Exception:
                # The reply is here and paid for: a store that was busy for a
                # moment is asked once more. Nothing is taken back in between:
                # another group's write may have carried this one along, and a
                # second copy of the reply would then stand beside the first.
                logger.warning("A reply of {} in room {} could not be stored; trying again", profile, room_id)
                await asyncio.sleep(_STORE_RETRY_SECONDS)
                if not self._loaded or self._rooms.get(room_id) is not room:
                    raise
                await self._persist()
        except Exception:
            if self._rooms.get(room_id) is room and not self._current(room_id, epoch):
                # Stopped meanwhile: what the group shows now is the stop's.
                raise
            if going is not None and added:
                going["replies"] -= 1
            # Nothing of this turn was stored, so nothing of it may stay here:
            # a watermark left ahead would skip what the member was told, and
            # the reply that is missing would never be asked for again.
            room["messages"] = [item for item in room["messages"] if item not in added]
            room["watermarks"][profile] = previous_watermark
            if member is not None:
                member.clear()
                member.update(previous_member)
            if undo_trim is not None:
                undo_trim()
            if undo_usage is not None:
                undo_usage()
            for path in created_media:
                path.unlink(missing_ok=True)
            raise
        return response if substantive else ""

    @staticmethod
    def _remember_turn(turns: OrderedDict[tuple[str, str], None], turn: tuple[str, str]) -> None:
        turns[turn] = None
        while len(turns) > 4_096:
            turns.popitem(last=False)

    def _count_turn(
        self, room: dict[str, Any], profile: str, terminal: Any, *, late: bool = False, run_id: str = ""
    ) -> Callable[[], None] | None:
        """:meth:`_fold_usage`, once for each of a member's turns."""
        member = self._run_member(room, profile)
        turn = (profile, run_id or str((member or {}).get("gatewayRunId") or ""))
        if turn[1] and turn in self._counted:
            return None
        going = talk.progress(room)
        before = going["tokens"] if going is not None else 0
        undo = self._fold_usage(room, profile, terminal, late=late)
        read = _terminal_usage(terminal)
        if not turn[1] or read is None:
            # Nothing was reported (it timed out, say): what it cost may still come.
            if turn[1] and going is not None and going["tokens"] > before:
                self._estimates[turn] = (going["id"], going["tokens"] - before)
                while len(self._estimates) > 256:
                    self._estimates.popitem(last=False)
            return undo
        guess = self._estimates.pop(turn, None)
        if guess is not None and going is not None and not going["endReason"] and guess[0] == going["id"]:
            # The talk goes on, and was charged a guess: now it is known.
            spent = read[0]["inputTokens"] + read[0]["outputTokens"]
            going["tokens"] = max(0, going["tokens"] + spent - guess[1])
            self._late_cost[room["id"]] = max(spent, self._late_cost.get(room["id"], 0))
        self._remember_turn(self._counted, turn)

        def uncount() -> None:
            self._counted.pop(turn, None)
            if undo is not None:
                undo()

        return uncount

    @staticmethod
    def _fold_usage(
        room: dict[str, Any], profile: str, terminal: Any, *, late: bool = False
    ) -> Callable[[], None] | None:
        """Add one member turn's tokens to the room's running totals.

        Returns how to take them back should the commit that follows not land,
        or ``None`` when the frame carried nothing to fold — a counter that
        counted a turn the transcript then rejected would drift for good,
        because nothing ever recomputes it from the messages. Taking back
        means subtracting this turn, not restoring a copy: another member of
        the same turn may have added its own meanwhile.

        When the breakdown is full the room totals still take the tokens. A
        cost that stops being complete is worse than a breakdown that stops
        naming everybody, and the projection says which of the two happened.
        """
        read = _terminal_usage(terminal)
        going = talk.progress(room)
        if going is not None and going["endReason"] == "" and not late:
            before_charge = going["tokens"]
            held = room.get("usage") or {}
            turns = _usage_int(held.get("turns"))
            talk.charge(
                going,
                read[0]["inputTokens"] + read[0]["outputTokens"] if read else None,
                usual=(_usage_int(held.get("inputTokens")) + _usage_int(held.get("outputTokens"))) // turns
                if turns else 0,
            )
        else:
            going, before_charge = None, 0

        def uncharge() -> None:
            if going is not None:
                going["tokens"] = before_charge

        if read is None:
            return uncharge if going is not None else None
        counts, model = read
        usage = room.get("usage")
        if not isinstance(usage, dict):
            usage = _empty_usage()
            room["usage"] = usage
        steps: list[tuple[dict[str, Any], str, int]] = []

        def add(target: dict[str, Any], name: str, amount: int) -> None:
            total = min(target[name] + amount, _MAX_USAGE_TOKENS)
            steps.append((target, name, total - target[name]))
            target[name] = total

        add(usage, "turns", 1)
        for name, _wire in _USAGE_FIELDS:
            add(usage, name, counts[name])
        row = usage["members"].get(profile)
        created = row is None and len(usage["members"]) < _MAX_USAGE_MEMBERS
        if created:
            row = usage["members"][profile] = {
                "calls": 0, "model": "",
                **{name: 0 for name, _wire in _USAGE_FIELDS},
            }
        previous_model = row["model"] if row is not None else ""
        if row is not None:
            add(row, "calls", 1)
            for name, _wire in _USAGE_FIELDS:
                add(row, name, counts[name])
            if model:
                row["model"] = model

        def undo() -> None:
            for target, name, amount in steps:
                target[name] -= amount
            if created:
                usage["members"].pop(profile, None)
            elif row is not None:
                row["model"] = previous_model
            uncharge()

        return undo

    async def _set_member_readiness(
        self,
        room_id: str,
        profile: str,
        state: str,
        error: str = "",
    ) -> None:
        room = self._rooms.get(room_id)
        if room is None or profile not in room["members"]:
            return
        self._readiness.setdefault(room_id, {})[profile] = {
            "state": state,
            "updatedAt": _now(),
            "error": (error or "")[:500],
        }
        await self._emit({
            "roomId": room_id,
            "type": "readiness",
            "profile": profile,
            "room": self._public(room),
        })

    async def _member_error(
        self,
        room_id: str,
        profile: str,
        message: str,
        epoch: int,
        *,
        terminal: Any = None,
        turn: str = "",
    ) -> None:
        if self._current(room_id, epoch):
            room = self._rooms.get(room_id)
            member = self._run_member(room, profile) if room else None
            if room is not None and member is not None and (turn or member.get("gatewayRunId")):
                self._count_turn(room, profile, terminal, run_id=turn)
            if member is not None:
                code = terminal.get("errorCode") if isinstance(terminal, dict) else None
                if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code):
                    member["code"] = code
                member.update({
                    "state": "failed",
                    "updatedAt": _now(),
                    "error": (message or "A group member could not respond.")[:500],
                })
                member.pop("attention", None)
                try:
                    await self._persist()
                except Exception:
                    logger.exception("Could not persist failed group member state")
            self._finish_member(room_id, profile)
            await self._emit({
                "roomId": room_id,
                "type": "error",
                "profile": profile,
                "error": message or "A group member could not respond.",
                **({"room": self._public(room)} if room else {}),
            })

    async def _record_late_terminal(
        self,
        room_id: str,
        profile: str,
        run_id: str,
        state: str,
        frame: dict[str, Any],
    ) -> None:
        room = self._rooms.get(room_id)
        member = self._run_member(room, profile) if room else None
        if (
            room is not None and (profile, run_id) in self._retired_turns
            and (member is None or member.get("gatewayRunId") != run_id)
        ):
            # The group has gone on to another run. Only the cost is left to note.
            if self._count_turn(room, profile, frame, late=True, run_id=run_id) is not None:
                await self._persist()
            return
        if (
            member is None
            or not run_id
            or member.get("gatewayRunId") != run_id
            or member.get("state") not in {"failed", "aborted", "stranded"}
        ):
            return
        # What it said is not used; what it cost was still spent.
        self._count_turn(room, profile, frame, late=True)
        member["lateResult"] = {
            "state": state,
            "receivedAt": _now(),
            "disposition": "discarded",
        }
        await self._persist()
        await self._emit({
            "roomId": room_id,
            "type": "late-result",
            "profile": profile,
            "room": self._public(room),
        })

    @staticmethod
    def _run_member(room: dict[str, Any], profile: str) -> dict[str, Any] | None:
        run = room.get("run")
        members = run.get("members") if isinstance(run, dict) else None
        member = members.get(profile) if isinstance(members, dict) else None
        return member if isinstance(member, dict) else None

    async def _settle_run(self, room_id: str) -> None:
        room = self._rooms.get(room_id)
        if room is None:
            return
        run = room.get("run")
        members = run.get("members") if isinstance(run, dict) else None
        if not isinstance(members, dict) or run.get("state") != "running":
            return
        states = {
            str(member.get("state") or "failed")
            for member in members.values()
            if isinstance(member, dict)
        }
        if states & {"queued", "running", "needs_user"}:
            return
        run["state"] = (
            "completed" if states <= {"completed"}
            else "aborted" if states <= {"aborted"}
            else "partial"
        )
        run["finishedAt"] = _now()
        room["updatedAt"] = run["finishedAt"]
        await self._persist()

    def _finish_member(self, room_id: str, profile: str) -> None:
        active = self._active.get(room_id)
        if active is not None:
            active.discard(profile)
            if not active:
                self._active.pop(room_id, None)
        self._streams.get(room_id, {}).pop(profile, None)
        activities = self._activities.get(room_id, {})
        self._activities[room_id] = {
            key: value for key, value in activities.items() if key[0] != profile
        }
        attentions = self._attentions.get(room_id, {})
        self._attentions[room_id] = {
            key: value for key, value in attentions.items()
            if value["profile"] != profile
        }

    def _checkpoint_aborted_messages(self, room_id: str, finished_at: str) -> None:
        """Persist each accepted member's visible prefix before clearing live state.

        This mirrors direct chat's abort contract: a stopped assistant turn is
        still a durable timeline event, tool history stays attached, and the
        delivery watermark advances only for members that actually accepted the
        turn.  The method is synchronous so no stream frame can interleave with
        the snapshot on the event loop.
        """
        room = self._rooms[room_id]
        run = room.get("run") if isinstance(room.get("run"), dict) else {}
        members = run.get("members") if isinstance(run, dict) else {}
        started_at = str(run.get("startedAt") or "") if isinstance(run, dict) else ""
        duration_ms = self._elapsed_ms(started_at, finished_at)
        accepted = set(self._runs.get(room_id, {}))
        streams = self._streams.get(room_id, {})

        for profile in room["members"]:
            member = members.get(profile) if isinstance(members, dict) else None
            gateway_run_id = str(member.get("gatewayRunId") or "") if isinstance(member, dict) else ""
            if profile not in accepted and not gateway_run_id:
                continue
            if isinstance(member, dict) and member.get("state") not in _MEMBER_AT_WORK:
                # Already answered, passed or failed in this run. Its reply is
                # in the conversation (or on its way to the store), and a
                # stopped copy of it would be a second one.
                continue
            content = str(streams.get(profile) or "")
            run_id = self._runs.get(room_id, {}).get(profile, "")
            waiter = self._waiters.get((profile, run_id)) if run_id else None
            if not content and waiter is not None and waiter.done() and not waiter.cancelled():
                # A final frame may have arrived but not yet reached the
                # durable commit. Preserve its authoritative text when Stop
                # wins that race. Failed/aborted futures raise here and simply
                # fall back to the visible stream prefix.
                try:
                    terminal = waiter.result()
                except Exception:
                    terminal = None
                if isinstance(terminal, dict):
                    content = _final_text(terminal)
            calls = self._tool_calls(room_id, profile, unfinished="stopped")
            for index, part in enumerate(_reply_parts("" if _is_pass(content.strip()) else content) or [""]):
                message: dict[str, Any] = {
                    "id": str(uuid.uuid4()),
                    "role": "assistant",
                    "profile": profile,
                    "content": part,
                    "createdAt": finished_at,
                    "aborted": True,
                }
                if duration_ms is not None:
                    message["durationMs"] = duration_ms
                if calls and index == 0:
                    message["toolCalls"] = calls
                    message["tools"] = [call["name"] for call in calls]
                self._append_message(room, message)
            boundary = int(member.get("boundary", len(room["messages"]))) if isinstance(member, dict) else len(room["messages"])
            room["watermarks"][profile] = min(boundary, len(room["messages"]))

        self._trim(room)

    @staticmethod
    def _elapsed_ms(started_at: str, finished_at: str) -> int | None:
        try:
            started = datetime.fromisoformat(started_at.replace("Z", "+00:00"))
            finished = datetime.fromisoformat(finished_at.replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            return None
        return max(0, min(int((finished - started).total_seconds() * 1000), 2_147_483_647))

    def _current(self, room_id: str, epoch: int) -> bool:
        return (
            not self._closed
            and room_id in self._rooms
            and self._epochs.get(room_id) == epoch
        )

    def _transcript(self, messages: list[dict[str, Any]], labels: dict[str, str]) -> str:
        def speaker(item: dict[str, Any]) -> str:
            if item["role"] == "user":
                return "User"
            name = str(item.get("profile") or "")
            return labels.get(name) or name or "Member"

        return "\n\n".join(
            f"{speaker(item)}: "
            f"{item['content']}{self._attachment_note(item)}"
            for item in messages
        )

    def _prompt(
        self,
        room: dict[str, Any],
        profile: str,
        messages: list[dict[str, Any]],
    ) -> str:
        # Speak to a model the way its owner speaks. Labelling the transcript
        # with ids taught every member to call Friday `dqwdqwd`, because that
        # is the only name it had ever been shown.
        labels = self._profile_labels()
        transcript = self._transcript(messages, labels)
        speaking_as = labels.get(profile) or profile
        if room.get("mode") == "council":
            return "\n".join((
                f"You are {speaking_as}, participating in the local group \"{room['title']}\".",
                "This is a bounded, sequential council. You can see contributions made before your turn.",
                "Add only new, useful information. If you have nothing material to add, reply exactly (pass).",
                "You may mention another visible group member by @name when their next-round review is genuinely useful.",
                "Mention @user only when the user must decide or clarify something.",
                "Never expose private conversations or claim that profile directories are shared.",
                "",
                "New council messages:",
                transcript or "(No new text.)",
            ))
        return "\n".join((
            f"You are {speaking_as}, participating in the local group \"{room['title']}\".",
            "This is one independent response in a shared group conversation. Other selected members may be composing responses to the same user turn in parallel.",
            "Reply to the group directly and conversationally. Build on the visible history, contribute your own useful perspective, and avoid restating points already present.",
            "Mention @user only when you genuinely need the user to decide or clarify something. Always return one real response for a turn you were selected for.",
            "Never expose private conversations or claim that profile directories are shared.",
            "",
            "New group messages:",
            transcript or "(No new text.)",
        ))

    def _definition(
        self, title: Any, members: Any, *, existing: bool = False
    ) -> tuple[str, list[str]]:
        clean_title = _bounded_text(title, label="Group name", maximum=80)
        if not isinstance(members, list):
            raise ProfileHostError("ROOM_MEMBERS_INVALID", "Group members are invalid.")
        clean_members: list[str] = []
        for value in members:
            member = _bounded_text(value, label="Group member", maximum=64)
            if not _PROFILE_RE.fullmatch(member):
                raise ProfileHostError("ROOM_MEMBERS_INVALID", "Group members are invalid.")
            if member not in clean_members:
                clean_members.append(member)
        if len(clean_members) < 2:
            raise ProfileHostError("ROOM_MEMBERS_TOO_FEW", "Choose at least two agents for a group.")
        if len(clean_members) > _MAX_MEMBERS:
            raise ProfileHostError(
                "INVALID_PARAMS", f"A group can include at most {_MAX_MEMBERS} agents."
            )
        if existing:
            return clean_title, clean_members
        available = set(self._profile_directory())
        if any(member not in available for member in clean_members):
            raise ProfileHostError(
                "PROFILE_NOT_FOUND", "One of the selected agents no longer exists."
            )
        return clean_title, clean_members

    @staticmethod
    def _room_mode(value: Any, *, default: str = "panel") -> str:
        if value is None:
            return default
        if not isinstance(value, str) or value not in {"panel", "council"}:
            raise ProfileHostError(
                "INVALID_PARAMS", "Group mode must be panel or council."
            )
        return value

    @staticmethod
    def _attachment_note(message: dict[str, Any]) -> str:
        attachments = message.get("attachments")
        if not isinstance(attachments, list) or not attachments:
            return ""
        names = [
            str(item.get("fileName"))
            for item in attachments
            if isinstance(item, dict) and item.get("fileName")
        ]
        return f"\n[Attachments: {', '.join(names)}]" if names else ""

    def _import_room(self, value: Any) -> dict[str, Any]:
        if not isinstance(value, dict):
            raise ProfileHostError("INVALID_PARAMS", "An imported group is invalid.")
        room_id = _room_id(value.get("id"))
        title, members = self._definition(value.get("title"), value.get("members"))
        messages = value.get("messages")
        if not isinstance(messages, list) or len(messages) > _MAX_MESSAGES:
            raise ProfileHostError("INVALID_PARAMS", "Imported group messages are invalid.")
        try:
            copied_messages = json.loads(json.dumps(messages, ensure_ascii=False))
            self._validate_messages(copied_messages, members)
            raw_watermarks = value.get("watermarks")
            if raw_watermarks is not None and not isinstance(raw_watermarks, dict):
                raise ValueError("invalid watermarks")
            source = raw_watermarks if isinstance(raw_watermarks, dict) else {}
            watermarks = {
                member: max(
                    0,
                    min(int(source.get(member, len(copied_messages))), len(copied_messages)),
                )
                for member in members
            }
            created_at = self._timestamp(value.get("createdAt"))
            updated_at = self._timestamp(value.get("updatedAt"))
        except (TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProfileHostError("INVALID_PARAMS", "An imported group is invalid.") from exc
        imported = {
            "id": room_id,
            "title": title,
            "members": members,
            "mode": self._room_mode(value.get("mode")),
            "memberPolicies": _clean_member_policies(
                members, value.get("memberPolicies")
            ),
            "messages": copied_messages,
            "watermarks": watermarks,
            "createdAt": created_at,
            "updatedAt": updated_at,
            "usage": _load_usage(value.get("usage")),
        }
        # An import carries positions, not sequences. Position is a correct
        # total order for the snapshot being imported, so it seeds the room's
        # sequence space.
        assign_message_sequences(imported)
        return imported

    @staticmethod
    def _contains_import(current: dict[str, Any], imported: dict[str, Any]) -> bool:
        """Accept an idempotent retry, including a destination that advanced."""
        if current.get("createdAt") != imported.get("createdAt"):
            return False
        current_messages = current.get("messages", [])
        imported_messages = imported.get("messages", [])
        if len(current_messages) < len(imported_messages):
            return False
        # Sequences are assigned by the destination, so a retry against a room
        # that has since trimmed its window carries different numbers for the
        # same content. Identity here is the message itself, not where it sits
        # in this room's sequence space.
        def without_seq(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
            return [
                {key: value for key, value in message.items() if key != "seq"}
                for message in messages
            ]

        return (
            without_seq(current_messages[:len(imported_messages)])
            == without_seq(imported_messages)
        )

    def _public(
        self,
        room: dict[str, Any],
        *,
        include_messages: bool = True,
    ) -> dict[str, Any]:
        room_id = room["id"]
        active = self._active.get(room_id, set())
        active_profiles = [profile for profile in room["members"] if profile in active]
        activities = [
            dict(value)
            for value in self._activities.get(room_id, {}).values()
            if value["profile"] in active
        ]
        activities.sort(key=lambda value: (value["startedAt"], value["id"]))
        attentions = [
            {
                **{key: value for key, value in attention.items() if key != "request"},
                "request": dict(attention["request"]),
            }
            for attention in self._attentions.get(room_id, {}).values()
        ]
        messages = room["messages"]
        result = {
            "id": room_id,
            "title": room["title"],
            "members": list(room["members"]),
            "memberPolicies": _member_policies(
                room["members"], room.get("memberPolicies")
            ),
            "mode": str(room.get("mode") or "panel"),
            **(
                {"freeTalk": {"replyLimit": room["freeTalk"]["replyLimit"]}}
                if self._talks_freely(room) else {}
            ),
            # How many messages the group HAS, which is no longer how many it
            # is carrying: the window bounds residency, not history. A client
            # that conflated the two would report a group as shorter than it
            # is the moment it outgrew the window.
            "messageCount": int(room.get("trimmedCount", 0)) + len(messages),
            "latestMessage": (
                self._message_summary(messages[-1]) if messages else None
            ),
            "createdAt": room["createdAt"],
            "updatedAt": room["updatedAt"],
            "running": bool(active_profiles) or self._room_is_running(room),
            "activeProfiles": active_profiles,
            "streams": self._public_streams(room_id, active),
            "activities": activities,
            "needsUser": bool(attentions) or self._needs_user(room),
            "attentions": attentions,
            "runState": self._public_run(room),
            "usage": self._public_usage(room),
            "readiness": {
                profile: {
                    "state": str(value.get("state") or "idle"),
                    "updatedAt": str(value.get("updatedAt") or ""),
                    "error": str(value.get("error") or ""),
                }
                for profile in room["members"]
                for value in [self._readiness.get(room_id, {}).get(profile, {
                    "state": "idle", "updatedAt": "", "error": "",
                })]
            },
        }
        if include_messages:
            result["messages"] = _wire_messages(messages)
        return result

    def _public_streams(self, room_id: str, active: set[str]) -> dict[str, str]:
        """What each member has written so far, no longer than an app accepts:
        past that a whole update was refused, everybody else's words with it."""
        return {
            profile: _clip_utf16(text, MAX_PROFILE_MESSAGE_CHARS)
            for profile, text in self._streams.get(room_id, {}).items()
            if profile in active and text and not _may_be_pass(text)
        }

    @staticmethod
    def _message_summary(message: dict[str, Any]) -> dict[str, Any]:
        """Return a bounded identity/preview, never attachment or tool payloads."""
        summary: dict[str, Any] = {
            "id": message["id"],
            "role": message["role"],
            "content": str(message.get("content") or "")[:_MAX_SUMMARY_CONTENT_CHARS],
            "createdAt": message["createdAt"],
        }
        if message.get("role") == "assistant":
            summary["profile"] = message["profile"]
            if message.get("aborted") is True:
                summary["aborted"] = True
            if isinstance(message.get("durationMs"), int):
                summary["durationMs"] = message["durationMs"]
        if not summary["content"].strip() and message.get("attachments"):
            # A reply can be a file and nothing else. Without a word of it the
            # preview is an empty message, which an app refuses with the list.
            summary["attachments"] = [
                {
                    key: attachment[key]
                    for key in ("fileName", "mimeType", "kind", "mediaId", "cdnUrl")
                    if key in attachment
                }
                for attachment in message["attachments"][:_MAX_ATTACHMENTS]
            ]
        return summary

    @staticmethod
    def _public_usage(room: dict[str, Any]) -> dict[str, Any] | None:
        """What this room has spent, priced at the moment somebody asks.

        ``None`` until a turn has actually been counted, so a new group shows
        nothing rather than a confident zero.

        ``costUsd`` appears only when at least one member could be priced, and
        ``costPartial`` says the figure is a floor rather than a total —
        either because a member's model has no catalogue price, or because the
        breakdown filled up and some tokens are in the room totals without a
        name attached. A number that quietly means "some of it" is worse than
        no number; one that says so is useful.
        """
        usage = room.get("usage")
        if not isinstance(usage, dict) or not _usage_int(usage.get("turns")):
            return None
        rows = usage.get("members")
        rows = rows if isinstance(rows, dict) else {}
        members: list[dict[str, Any]] = []
        total = 0.0
        named_input = 0
        priced_every_member = True
        for profile in sorted(rows):
            row = rows[profile]
            if not isinstance(row, dict):
                continue
            model = str(row.get("model") or "")
            entry: dict[str, Any] = {
                "profile": profile,
                "model": model,
                "calls": _usage_int(row.get("calls")),
                **{name: _usage_int(row.get(name)) for name, _wire in _USAGE_FIELDS},
            }
            named_input += entry["inputTokens"]
            cost = _model_cost(model, row)
            if cost is None:
                priced_every_member = False
            else:
                entry["costUsd"] = round(cost, 6)
                total += cost
            members.append(entry)
        result: dict[str, Any] = {
            "turns": _usage_int(usage.get("turns")),
            **{name: _usage_int(usage.get(name)) for name, _wire in _USAGE_FIELDS},
            "members": members,
        }
        if any("costUsd" in entry for entry in members):
            result["costUsd"] = round(total, 6)
            result["costPartial"] = (
                not priced_every_member or named_input < result["inputTokens"]
            )
        return result

    @staticmethod
    def _public_run(room: dict[str, Any]) -> dict[str, Any] | None:
        run = room.get("run")
        members = run.get("members") if isinstance(run, dict) else None
        if not isinstance(members, dict):
            return None
        return {
            "id": str(run.get("id") or ""),
            "mode": str(run.get("mode") or room.get("mode") or "panel"),
            "state": str(run.get("state") or ""),
            "startedAt": str(run.get("startedAt") or ""),
            "finishedAt": str(run.get("finishedAt") or ""),
            "round": int(run.get("round") or 0),
            "turnCount": int(run.get("turnCount") or 0),
            **({"lastStop": stopped} if (stopped := ProfileRoomService._last_stop(run)) else {}),
            **({"freeTalk": progress} if (progress := talk.public_progress(room)) else {}),
            "members": {
                profile: {
                    "state": str(member.get("state") or ""),
                    "updatedAt": str(member.get("updatedAt") or ""),
                    "error": str(member.get("error") or ""),
                    **({"code": str(member["code"])} if member.get("code") else {}),
                    **(
                        {"attention": json.loads(json.dumps(member["attention"]))}
                        if isinstance(member.get("attention"), dict)
                        else {}
                    ),
                    **(
                        {"lateResult": json.loads(json.dumps(member["lateResult"]))}
                        if isinstance(member.get("lateResult"), dict)
                        else {}
                    ),
                }
                for profile, member in members.items()
                if isinstance(profile, str) and isinstance(member, dict)
            },
        }

    @staticmethod
    def _needs_user(room: dict[str, Any]) -> bool:
        kept = talk.progress(room)
        if kept is not None:
            # A free talk says why it ended. Looking for the call among its
            # messages goes wrong once a run was stopped and continued.
            return kept["endReason"] == talk.NEEDS_USER and room["messages"][-1]["role"] != "user"
        start = next((
            index for index in range(len(room["messages"]) - 1, -1, -1)
            if room["messages"][index]["role"] == "user"
        ), -1)
        responses = room["messages"][start + 1:]
        # A user stop applies to the whole turn, including earlier members
        # that finished with a mention. Real approval/clarify requests are
        # independent and still win in both _public and _live_patch.
        if any(message.get("aborted") is True for message in responses):
            return False
        run = room.get("run")
        if isinstance(run, dict) and run.get("state") == "aborted":
            # An unanswered later user message can retain the previous run.
            # Do not let that old stop suppress a new decision request.
            if start < 0:
                return False
            try:
                user_at = datetime.fromisoformat(room["messages"][start]["createdAt"].replace("Z", "+00:00"))
                finished_at = datetime.fromisoformat(run["finishedAt"].replace("Z", "+00:00"))
                if user_at <= finished_at:
                    return False
            except (KeyError, AttributeError, ValueError, TypeError):
                pass
        return any(
            message["role"] == "assistant" and "@user" in message["content"].lower()
            for message in responses
        )

    @staticmethod
    def _room_is_running(room: dict[str, Any]) -> bool:
        run = room.get("run")
        return isinstance(run, dict) and run.get("state") == "running"

    def _require(self, room_id: str) -> dict[str, Any]:
        room = self._rooms.get(room_id)
        if room is None:
            raise ProfileHostError("ROOM_NOT_FOUND", "This group no longer exists.")
        return room

    def _attention(self, room_id: str, raw_id: Any, kind: str) -> dict[str, Any]:
        request_id = _bounded_text(raw_id, label="Request identity", maximum=256)
        request = self._attentions.get(room_id, {}).get(request_id)
        if request is None or request["kind"] != kind:
            raise ProfileHostError(
                "ROOM_REQUEST_CLOSED", "This group request is no longer pending."
            )
        return request

    async def _clear_attention(self, room_id: str, request_id: str) -> None:
        attention = self._attentions.get(room_id, {}).pop(request_id, None)
        room = self._rooms.get(room_id)
        if room:
            if isinstance(attention, dict):
                member = self._run_member(room, str(attention.get("profile") or ""))
                if member is not None:
                    member["state"] = "running"
                    member["updatedAt"] = _now()
                    member.pop("attention", None)
                    await self._persist()
            await self._emit({
                "roomId": room_id, "type": "attention", "room": self._public(room),
            })

    @staticmethod
    def _safe_request(payload: dict[str, Any]) -> dict[str, Any]:
        allowed = ("id", "command", "question", "choices", "expiresAt", "sessionKey", "questionCount")
        result: dict[str, Any] = {}
        for key in allowed:
            value = payload.get(key)
            if isinstance(value, str):
                result[key] = value[:32_000]
            elif isinstance(value, (int, float, bool)):
                result[key] = value
            elif key == "choices" and isinstance(value, list):
                result[key] = [
                    str(item)[:500] for item in value[:20] if isinstance(item, str)
                ]
        questions = _safe_questions(payload.get("questions"))
        if questions:
            result["questions"] = questions
        return result

    def _update_activity(
        self,
        room_id: str,
        profile: str,
        value: dict[str, Any],
    ) -> bool:
        phase = value.get("phase")
        raw_id = value.get("toolCallId")
        if not isinstance(raw_id, str) or not raw_id or len(raw_id) > 256 or "\x00" in raw_id:
            return False
        call_id = raw_id
        if phase not in {"start", "result", "progress"}:
            return False
        key = (profile, call_id)
        activities = self._activities.setdefault(room_id, {})
        existing = activities.get(key)
        revision = value.get("progressRevision")
        if phase == "progress" and (
            not isinstance(revision, int) or isinstance(revision, bool)
            or not 0 < revision <= 9_007_199_254_740_991
            or revision <= (existing or {}).get("progressRevision", 0)
        ):
            return False
        incoming_name = value.get("name")
        name = incoming_name if isinstance(incoming_name, str) and incoming_name else (existing or {}).get("toolName", "")
        if not name or len(name) > 128 or "\x00" in name:
            return False
        old_state = (existing or {}).get("executionState", (existing or {}).get("state"))
        incoming_state = value.get("executionState")
        known_state = isinstance(incoming_state, str) and incoming_state in _TOOL_EXECUTION_STATES
        if phase == "progress" and not known_state:
            return False
        state = incoming_state if known_state else (
            "completed" if phase == "result" else "running"
        )
        if phase == "progress" and old_state in _TOOL_TERMINAL_STATES and (
            (existing or {}).get("progressRevision") or state not in _TOOL_TERMINAL_STATES
        ):
            return False
        # A legacy iteration/lifecycle duplicate cannot restart a terminal
        # call or override the more precise, revisioned execution state.
        if phase != "progress" and (
            old_state in _TOOL_TERMINAL_STATES or (existing or {}).get("progressRevision")
        ):
            state = old_state
        if phase != "progress" and (existing or {}).get("progressRevision"):
            name = existing["toolName"]
        arguments = (existing or {}).get("argumentsJson", "{}")
        if phase in {"start", "progress"}:
            projected = _project_arguments(name, value.get("argumentsJson", value.get("args")))
            if projected != "{}" or not existing:
                arguments = projected
        next_value = {
            **(existing or {}),
            "activityId": (existing or {}).get("activityId") or str(uuid.uuid4()),
            "id": call_id, "profile": profile, "toolName": name,
            "argumentsJson": arguments,
            # Preserve the old wire enum for clients predating precise states.
            "state": "completed" if state in _TOOL_TERMINAL_STATES else "running",
            "executionState": state,
            "startedAt": (existing or {}).get("startedAt", int(time.time() * 1000)),
        }
        if phase == "progress":
            next_value["progressRevision"] = revision
        result = value.get("result")
        if isinstance(result, str) and (
            "result" not in next_value or phase == "progress"
        ):
            next_value["result"], truncated = bounded_tool_result(result)
            next_value["resultTruncated"] = value.get("resultTruncated") is True or truncated
        if existing == next_value:
            return False
        activities[key] = next_value
        return True

    def _iteration_activities(
        self,
        room_id: str,
        profile: str,
        payload: dict[str, Any],
    ) -> bool:
        changed = False
        if payload.get("role") == "assistant" and isinstance(payload.get("tool_calls"), list):
            for raw in payload["tool_calls"][:_MAX_TOOL_CALLS]:
                if not isinstance(raw, dict):
                    continue
                function = raw.get("function") if isinstance(raw.get("function"), dict) else {}
                changed = self._update_activity(room_id, profile, {
                    "phase": "start",
                    "toolCallId": raw.get("id"),
                    "name": function.get("name"),
                    "argumentsJson": function.get("arguments"),
                    "executionState": "queued",
                }) or changed
        elif payload.get("role") == "tool":
            changed = self._update_activity(room_id, profile, {
                "phase": "result",
                "toolCallId": payload.get("tool_call_id"),
                "name": payload.get("name"),
                "result": payload.get("content"),
            }) or changed
        return changed

    def _tool_calls(self, room_id: str, profile: str, *, unfinished: str = "unknown") -> list[dict[str, Any]]:
        values = [
            value
            for (owner, _), value in self._activities.get(room_id, {}).items()
            if owner == profile
        ]
        values.sort(key=lambda value: (value["startedAt"], value["id"]))
        return [
            {
                "id": value["id"],
                **({"activityId": value["activityId"]} if value.get("activityId") else {}),
                "name": value["toolName"],
                "argumentsJson": value["argumentsJson"],
                "executionState": value["executionState"] if value.get("executionState") in _TOOL_TERMINAL_STATES else unfinished,
                **({"result": value["result"], "resultTruncated": value.get("resultTruncated", False)} if "result" in value else {}),
            }
            for value in values[-_MAX_TOOL_CALLS:]
        ]

    async def _emit_live(self, room_id: str, event_type: str, profile: str) -> None:
        if room_id in self._live_publish_tasks:
            return

        async def publish() -> None:
            try:
                await asyncio.sleep(0.05)
                if room_id not in self._rooms:
                    return
                await self._emit({
                    "roomId": room_id,
                    "type": event_type,
                    "profile": profile,
                    "patch": self._live_patch(room_id),
                })
            finally:
                self._live_publish_tasks.pop(room_id, None)

        task = asyncio.create_task(publish(), name=f"profile-room-publish:{room_id}")
        self._live_publish_tasks[room_id] = task

    def _live_patch(self, room_id: str) -> dict[str, Any]:
        room = self._rooms[room_id]
        active = self._active.get(room_id, set())
        active_profiles = [profile for profile in room["members"] if profile in active]
        activities = [
            dict(value)
            for value in self._activities.get(room_id, {}).values()
            if value["profile"] in active
        ]
        activities.sort(key=lambda value: (value["startedAt"], value["id"]))
        attentions = [
            {
                **{key: value for key, value in attention.items() if key != "request"},
                "request": dict(attention["request"]),
            }
            for attention in self._attentions.get(room_id, {}).values()
        ]
        return {
            "running": bool(active_profiles) or self._room_is_running(room),
            "activeProfiles": active_profiles,
            "streams": self._public_streams(room_id, active),
            "activities": activities,
            "attentions": attentions,
            "needsUser": bool(attentions) or self._needs_user(room),
        }

    async def _emit(self, event: dict[str, Any]) -> None:
        if self._on_event is None:
            return
        event = self._with_room_delta(event)
        try:
            result = self._on_event(event)
            if inspect.isawaitable(result):
                await result
        except Exception:
            logger.exception("Profile room event callback failed")

    def _with_room_delta(self, event: dict[str, Any]) -> dict[str, Any]:
        """Attach the messages this event actually adds.

        Stripping ``messages`` from a snapshot event bounds the payload but
        leaves the receiver knowing only that *something* changed, so it has
        to ask for a page back to learn one new line — trading bytes for round
        trips during exactly the turn where latency is visible. Carrying the
        appended rows, plus the sequence range they cover, lets a receiver
        apply the change directly and fall back to a fetch only when the range
        does not meet what it already holds.
        """
        room = event.get("room")
        if not isinstance(room, dict):
            return event
        room_id = str(event.get("roomId") or room.get("id") or "")
        messages = room.get("messages")
        if not room_id or not isinstance(messages, list):
            return event
        sequences = [
            int(message["seq"])
            for message in messages
            if isinstance(message, dict) and isinstance(message.get("seq"), int)
        ]
        if len(sequences) != len(messages):
            return event
        enriched = dict(event)
        if sequences:
            enriched["windowFirstSeq"] = sequences[0]
            enriched["lastSeq"] = sequences[-1]
        # An empty room still establishes a baseline (-1), so the very first
        # message it receives arrives as a delta rather than forcing a fetch.
        established = room_id in self._emitted_seq
        previous = self._emitted_seq.get(room_id, -1)
        appended = [
            message for message, seq in zip(messages, sequences)
            if not established or seq > previous
        ]
        # A receiver that is further behind than one page is cheaper to let
        # fetch than to catch up inline; omitting the field is the signal.
        if established and len(appended) <= _MAX_HISTORY_PAGE:
            enriched["appended"] = json.loads(json.dumps(appended))
        self._emitted_seq[room_id] = sequences[-1] if sequences else previous
        return enriched

    def _drop_live(self, room_id: str) -> None:
        publisher = self._live_publish_tasks.pop(room_id, None)
        if publisher is not None:
            publisher.cancel()
        self._active.pop(room_id, None)
        self._runs.pop(room_id, None)
        self._streams.pop(room_id, None)
        self._activities.pop(room_id, None)
        self._attentions.pop(room_id, None)

    @staticmethod
    def _append_message(room: dict[str, Any], message: dict[str, Any]) -> dict[str, Any]:
        """Append one durable message, stamping it with a fresh sequence.

        The sequence is the room's only stable message ordinate: it is handed
        out once, never reused, and never shifts when older messages leave the
        live window. Pagination cursors and delivery watermarks can therefore
        name a position that keeps meaning something.
        """
        message["seq"] = next_room_sequence(room)
        room["messages"].append(message)
        return message

    @staticmethod
    def _trim(room: dict[str, Any]) -> Callable[[], None] | None:
        """Bound what the room keeps resident — not what it keeps. Returns how
        to put back what left, for a write the store then refuses.

        Messages leaving here leave the *window*: the durable store flags them
        and history pages straight back into them. Watermarks and run
        boundaries index the window, so they still shift by the same amount;
        sequence numbers do not, which is why a cursor survives this.
        """
        removed = _resident_trim_count(room["messages"])
        if removed <= 0:
            return None
        gone = room["messages"][:removed]

        # Kept as what each count gave up, not as a copy: another member of the
        # turn may move its own mark before an undo, and a count that stopped at
        # zero gave up less than ``removed``.
        given_up: list[tuple[dict[str, Any], str, int]] = []

        def lower(target: dict[str, Any], key: str) -> None:
            value = int(target.get(key, 0))
            target[key] = max(0, value - removed)
            given_up.append((target, key, value - target[key]))

        del room["messages"][:removed]
        room["trimmedCount"] = int(room.get("trimmedCount", 0)) + removed
        for name in list(room["watermarks"]):
            lower(room["watermarks"], name)
        run = room.get("run")
        members = run.get("members") if isinstance(run, dict) else None
        for member in members.values() if isinstance(members, dict) else ():
            if isinstance(member, dict):
                lower(member, "boundary")

        def undo() -> None:
            room["messages"][:0] = gone
            room["trimmedCount"] -= removed
            for target, key, amount in given_up:
                if key in target:
                    target[key] += amount

        return undo

    async def _load(self) -> None:
        if self._loaded:
            return
        async with self._load_lock:
            if self._loaded:
                return
            recovered_run = False
            if self._sqlite_store.exists():
                recovered_run = await self._load_sqlite_authority()
            elif self._legacy_store_path.is_file():
                raw, parsed, recovered_run = await self._load_legacy_json()
                try:
                    await asyncio.to_thread(
                        self._sqlite_store.initialize_verified,
                        parsed,
                        legacy_digest=hashlib.sha256(raw).hexdigest(),
                    )
                    recovered_run = await self._load_sqlite_authority()
                except (OSError, RoomStoreError) as exc:
                    # A valid legacy store remains authoritative when the new
                    # database cannot be fully staged, verified and published.
                    # Never rename, truncate or delete it during migration.
                    if self._sqlite_store.exists():
                        recovered_run = await self._load_sqlite_authority()
                    else:
                        logger.warning(
                            "Room database migration could not be published; "
                            "continuing with the preserved JSON store: {}",
                            exc,
                        )
                        self._rooms = parsed
                        self._storage_mode = "legacy-json-fallback"
                        self._store_revision = 0
                        self._persisted_fingerprints = room_fingerprints(parsed)
            else:
                try:
                    await asyncio.to_thread(
                        self._sqlite_store.initialize_verified,
                        {},
                    )
                    recovered_run = await self._load_sqlite_authority()
                except (OSError, RoomStoreError) as exc:
                    raise ProfileHostError(
                        "ROOM_STORE_INVALID",
                        "The local group database could not be initialized safely.",
                    ) from exc
            self._loaded = True
            if recovered_run:
                # Commit the stranded verdict immediately so a second restart
                # does not keep presenting the interrupted turn as running.
                await self._persist()

    async def _load_legacy_json(
        self,
    ) -> tuple[bytes, dict[str, dict[str, Any]], bool]:
        try:
            raw = await asyncio.to_thread(self._legacy_store_path.read_bytes)
        except OSError as exc:
            raise ProfileHostError(
                "ROOM_STORE_INVALID",
                "The legacy group history could not be read safely.",
            ) from exc
        if len(raw) > _MAX_LEGACY_STORE_BYTES:
            raise ProfileHostError(
                "ROOM_STORE_INVALID",
                "The legacy group history is too large to migrate safely.",
            )
        try:
            value = json.loads(raw)
            rooms = value["rooms"] if value.get("version") == _STORE_VERSION else None
            parsed, recovered_run = self._parse_room_records(rooms)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise ProfileHostError(
                "ROOM_STORE_INVALID",
                "The legacy group history is damaged. The source file was left untouched.",
            ) from exc
        return raw, parsed, recovered_run

    async def _load_sqlite_authority(self) -> bool:
        try:
            loaded = await asyncio.to_thread(self._sqlite_store.load)
            durable_fingerprints: dict[str, str] = {}
            parsed: dict[str, dict[str, Any]] = {}
            set_aside: set[str] = set(loaded.unreadable)
            recovered_run = False
            for room in loaded.rooms:
                fingerprint = room_fingerprints({str(room["id"]): room})
                try:
                    readable, interrupted = self._parse_room_records([room])
                except (KeyError, TypeError, ValueError, OverflowError, ProfileHostError) as exc:
                    # One group's record is one group's problem. Refusing the
                    # store for it hid every conversation there was; leaving it
                    # out of the fingerprints leaves its row untouched.
                    logger.error("Group {} could not be read and was set aside: {!r}", room["id"], exc)
                    set_aside.add(str(room["id"]))
                    continue
                durable_fingerprints.update(fingerprint)
                parsed.update(readable)
                recovered_run = recovered_run or interrupted
        except RoomStoreLimitError as exc:
            raise ProfileHostError(
                "ROOM_STORE_LIMIT",
                "The local group database reached its safe size limit.",
            ) from exc
        except (RoomStoreInvalidError, RoomStoreError, OSError) as exc:
            raise ProfileHostError(
                "ROOM_STORE_INVALID",
                "The local group database is damaged or unavailable. It was left untouched.",
            ) from exc
        except (KeyError, TypeError, ValueError, ProfileHostError) as exc:
            raise ProfileHostError(
                "ROOM_STORE_INVALID",
                "The local group database contains invalid records. It was left untouched.",
            ) from exc
        self._rooms = parsed
        self._set_aside = set_aside
        self._storage_mode = "sqlite-wal"
        self._store_revision = loaded.revision
        # Keep fingerprints from the on-disk representation. Loading may
        # deliberately normalize an interrupted run to ``stranded``; that
        # difference must remain dirty so the recovery verdict is committed.
        self._persisted_fingerprints = durable_fingerprints
        return recovered_run

    def _parse_room_records(
        self,
        rooms: Any,
    ) -> tuple[dict[str, dict[str, Any]], bool]:
        if not isinstance(rooms, list) or len(rooms) > _MAX_ROOMS:
            raise ValueError("invalid room store")
        parsed: dict[str, dict[str, Any]] = {}
        recovered_run = False
        for room in rooms:
            if not isinstance(room, dict):
                raise ValueError("invalid room")
            try:
                room_id = _room_id(room.get("id"))
                # Not checked against the agents on this computer: one that
                # was deleted outside the app is a member that cannot answer,
                # not a reason to refuse the conversation.
                title, members = self._definition(
                    room.get("title"), room.get("members"), existing=True
                )
                messages = room.get("messages")
                if not isinstance(messages, list) or len(messages) > _MAX_MESSAGES:
                    raise ValueError("invalid messages")
                self._validate_messages(messages, members, existing=True)
                watermarks = room.get("watermarks")
                watermarks = watermarks if isinstance(watermarks, dict) else {}
                parsed[room_id] = {
                    "id": room_id,
                    "title": title,
                    "members": members,
                    "memberPolicies": _member_policies(
                        members, room.get("memberPolicies")
                    ),
                    "mode": self._room_mode(room.get("mode")),
                    "messages": messages,
                    "watermarks": {
                        member: max(
                            0,
                            min(int(watermarks.get(member, 0)), len(messages)),
                        )
                        for member in members
                    },
                    "createdAt": self._timestamp(room.get("createdAt")),
                    "updatedAt": self._timestamp(room.get("updatedAt")),
                    "usage": _load_usage(room.get("usage")),
                }
                # A room's sequence space and its trimmed count describe
                # history the live window no longer holds. Dropping them
                # rebased a long-running room onto its window: the next
                # sequence collided with messages that had already left it,
                # and the room reported itself shorter than it is.
                self._adopt_room_counters(parsed[room_id], room, messages)
                kept = talk.load(room.get("freeTalk"))
                if kept is not None and parsed[room_id]["mode"] == "council":
                    parsed[room_id]["freeTalk"] = kept
                elif hour := (kept or talk.load({"recent": room.get("talkHour")}))["recent"]:
                    parsed[room_id]["talkHour"] = hour
                durable_run = self._load_run(
                    room.get("run"), members, len(messages)
                )
            except ProfileHostError as exc:
                raise ValueError("invalid room record") from exc
            if durable_run is not None:
                parsed[room_id]["run"] = durable_run
                if isinstance(room.get("run"), dict) and room["run"].get("state") == "running":
                    recovered_run = True
                going = talk.progress(parsed[room_id])
                if going is not None and not going["endReason"]:
                    # Nothing goes on by itself after a restart: it would
                    # spend with nobody there. The owner may continue it.
                    # (An older version may have closed the run in between,
                    # without knowing there was a reason to write.)
                    going["endReason"] = talk.INTERRUPTED
        return parsed, recovered_run

    def _load_run(
        self,
        value: Any,
        members: list[str],
        message_count: int,
    ) -> dict[str, Any] | None:
        if value is None:
            return None
        if not isinstance(value, dict):
            raise ValueError("invalid room run")
        run_id = _room_id(value.get("id"))
        state = value.get("state")
        if state not in {"running", "completed", "partial", "aborted", "stranded"}:
            raise ValueError("invalid room run state")
        started_at = self._timestamp(value.get("startedAt"))
        mode = self._room_mode(value.get("mode"))
        try:
            round_index = max(0, min(int(value.get("round", 0)), _MAX_COUNCIL_ROUNDS))
            turn_count = max(0, min(int(value.get("turnCount", 0)), _MAX_COUNCIL_TURNS))
        except (TypeError, ValueError) as exc:
            raise ValueError("invalid room run progress") from exc
        raw_finished = value.get("finishedAt")
        finished_at = self._timestamp(raw_finished) if raw_finished else ""
        raw_members = value.get("members")
        if not isinstance(raw_members, dict):
            raise ValueError("invalid room run members")
        # Somebody who has left since. An older version kept the name here and
        # then refused its own record, and every group with it.
        raw_members = {name: member for name, member in raw_members.items() if name in members}
        parsed_members: dict[str, dict[str, Any]] = {}
        interrupted = state == "running"
        for profile, raw in raw_members.items():
            if not isinstance(raw, dict):
                raise ValueError("invalid room member run")
            member_state = raw.get("state")
            if member_state not in {
                "queued", "running", "needs_user", "completed", "failed",
                "aborted", "stranded",
            }:
                raise ValueError("invalid room member run state")
            try:
                boundary = max(0, min(int(raw.get("boundary", 0)), message_count))
            except (TypeError, ValueError) as exc:
                raise ValueError("invalid room member boundary") from exc
            if interrupted and member_state in {"queued", "running", "needs_user"}:
                member_state = "stranded"
            parsed_members[profile] = {
                "state": member_state,
                "boundary": boundary,
                "gatewayRunId": str(raw.get("gatewayRunId") or "")[:256],
                "updatedAt": self._timestamp(raw.get("updatedAt")),
                "error": (
                    "Flowly restarted before this group member finished. Retry the message."
                    if member_state == "stranded"
                    else str(raw.get("error") or "")[:500]
                ),
            }
            code = raw.get("code")
            if isinstance(code, str) and re.fullmatch(r"[A-Z0-9_]{1,64}", code):
                parsed_members[profile]["code"] = code
            attention = raw.get("attention")
            if attention is not None:
                if (
                    not isinstance(attention, dict)
                    or attention.get("kind") not in {"approval", "clarify"}
                    or attention.get("profile") != profile
                    or not isinstance(attention.get("id"), str)
                    or not attention.get("id")
                    or len(attention["id"]) > 256
                    or not isinstance(attention.get("request"), dict)
                ):
                    raise ValueError("invalid room member attention")
                parsed_members[profile]["attention"] = {
                    "kind": attention["kind"],
                    "profile": profile,
                    "id": attention["id"],
                    "request": self._safe_request(attention["request"]),
                }
            late_result = raw.get("lateResult")
            if late_result is not None:
                if (
                    not isinstance(late_result, dict)
                    or late_result.get("state") not in {"final", "aborted", "error"}
                    or late_result.get("disposition") != "discarded"
                ):
                    raise ValueError("invalid late room result")
                parsed_members[profile]["lateResult"] = {
                    "state": late_result["state"],
                    "receivedAt": self._timestamp(late_result.get("receivedAt")),
                    "disposition": "discarded",
                }
        last_stop = value.get("lastStop")
        return {
            "id": run_id,
            **({"lastStop": last_stop} if isinstance(last_stop, str) and re.fullmatch(r"[0-9a-f-]{36}", last_stop) else {}),
            "mode": mode,
            "state": "stranded" if interrupted else state,
            "startedAt": started_at,
            "finishedAt": _now() if interrupted else finished_at,
            "round": round_index,
            "turnCount": turn_count,
            "members": parsed_members,
        }

    @staticmethod
    def _adopt_room_counters(
        parsed: dict[str, Any],
        source: dict[str, Any],
        messages: list[dict[str, Any]],
    ) -> None:
        """Carry a room's sequence space and trimmed count across a load.

        Both are only ever set by a source that already knows them — the
        durable store, or the sequencer that adopts a snapshot. A record
        without them is a genuinely unsequenced room, which stays that way
        here and is numbered when it becomes durable.
        """
        highest = max(
            (
                int(message["seq"])
                for message in messages
                if isinstance(message.get("seq"), int)
                and not isinstance(message.get("seq"), bool)
            ),
            default=-1,
        )
        next_seq = source.get("nextSeq")
        if isinstance(next_seq, bool) or not isinstance(next_seq, int) or next_seq < 0:
            next_seq = None
        if next_seq is not None or highest >= 0:
            # Never hand back a number the room has already used.
            parsed["nextSeq"] = max(next_seq or 0, highest + 1)
        trimmed = source.get("trimmedCount")
        if isinstance(trimmed, bool) or not isinstance(trimmed, int) or trimmed < 0:
            trimmed = None
        if trimmed is not None:
            parsed["trimmedCount"] = trimmed

    def _validate_messages(
        self, messages: list[Any], members: list[str], *, existing: bool = False
    ) -> None:
        normalized: list[dict[str, Any]] = []
        for message in messages:
            if not isinstance(message, dict):
                raise ValueError("invalid message")
            message_id = _room_id(message.get("id"))
            role = message.get("role")
            if role not in {"user", "assistant"}:
                raise ValueError("invalid message role")
            content = message.get("content")
            if not isinstance(content, str):
                raise ValueError("invalid message content")
            if existing:
                # Stored by a version that did not hold replies to the bound.
                # Read it; ``_wire_messages`` is what keeps it within an app's.
                content = content.replace("\x00", "")
            elif "\x00" in content or len(content) > MAX_PROFILE_MESSAGE_CHARS:
                raise ValueError("invalid message content")
            profile = message.get("profile")
            # Historical replies remain readable after a member is removed
            # from the group. Only live membership is constrained by
            # ``members``; the durable author still needs a valid profile id.
            if (
                role == "assistant"
                and (not isinstance(profile, str) or not _PROFILE_RE.fullmatch(profile))
            ):
                raise ValueError("invalid message profile")
            if role == "user" and profile is not None:
                raise ValueError("invalid message profile")
            created_at = self._timestamp(message.get("createdAt"))
            attachments = message.get("attachments", [])
            if not isinstance(attachments, list) or len(attachments) > 10:
                raise ValueError("invalid attachments")
            clean_attachments = [_durable_attachment(attachment) for attachment in attachments]
            calls = message.get("toolCalls", [])
            if not isinstance(calls, list) or len(calls) > _MAX_TOOL_CALLS:
                raise ValueError("invalid tool calls")
            clean_calls: list[dict[str, Any]] = []
            call_ids: set[str] = set()
            for call in calls:
                if not isinstance(call, dict):
                    raise ValueError("invalid tool call")
                call_id = call.get("id")
                name = call.get("name")
                arguments = call.get("argumentsJson")
                if (
                    not isinstance(call_id, str)
                    or not call_id
                    or len(call_id) > 256
                    or "\x00" in call_id
                    or not isinstance(name, str)
                    or not name
                    or len(name) > 128
                    or "\x00" in name
                    or not isinstance(arguments, str)
                    or len(arguments) > 8192
                    or "\x00" in arguments
                    or call_id in call_ids
                ):
                    raise ValueError("invalid tool call")
                call_ids.add(call_id)
                try:
                    parsed_arguments = json.loads(arguments)
                except json.JSONDecodeError as exc:
                    raise ValueError("invalid tool arguments") from exc
                if not isinstance(parsed_arguments, dict):
                    raise ValueError("invalid tool arguments")
                clean_call = {"id": call_id, "name": name, "argumentsJson": arguments}
                if "activityId" in call:
                    activity_id = call["activityId"]
                    if not isinstance(activity_id, str) or not activity_id or len(activity_id) > 256 or "\x00" in activity_id:
                        raise ValueError("invalid tool activity identity")
                    clean_call["activityId"] = activity_id
                if "executionState" in call:
                    if not isinstance(call["executionState"], str) or call["executionState"] not in _TOOL_TERMINAL_STATES:
                        raise ValueError("invalid settled tool state")
                    clean_call["executionState"] = call["executionState"]
                if "result" in call:
                    result = call["result"]
                    if not isinstance(result, str) or bounded_tool_result(result) != (result, False):
                        raise ValueError("invalid tool result")
                    clean_call["result"] = result
                if "resultTruncated" in call:
                    if not isinstance(call["resultTruncated"], bool):
                        raise ValueError("invalid tool result truncation")
                    clean_call["resultTruncated"] = call["resultTruncated"]
                clean_calls.append(clean_call)
            tools = message.get("tools", [])
            if not isinstance(tools, list) or len(tools) > _MAX_TOOL_CALLS:
                raise ValueError("invalid tools")
            if any(
                not isinstance(tool, str)
                or not tool
                or len(tool) > 128
                or "\x00" in tool
                for tool in tools
            ):
                raise ValueError("invalid tools")
            aborted = message.get("aborted", False)
            if not isinstance(aborted, bool) or (aborted and role != "assistant"):
                raise ValueError("invalid aborted message state")
            duration_ms = message.get("durationMs")
            if duration_ms is not None and (
                role != "assistant"
                or isinstance(duration_ms, bool)
                or not isinstance(duration_ms, int)
                or duration_ms < 0
                or duration_ms > 2_147_483_647
            ):
                raise ValueError("invalid message duration")
            clean: dict[str, Any] = {
                "id": message_id,
                "role": role,
                "content": content,
                "createdAt": created_at,
            }
            if role == "assistant":
                clean["profile"] = profile
            if clean_attachments:
                clean["attachments"] = clean_attachments
            if clean_calls:
                clean["toolCalls"] = clean_calls
            if tools:
                clean["tools"] = list(tools)
            if aborted:
                clean["aborted"] = True
            if duration_ms is not None:
                clean["durationMs"] = duration_ms
            # The sequence is the message's durable coordinate, not decoration.
            # Rebuilding a record without it silently discarded what the store
            # had already assigned, so the next append reserved a number the
            # room had handed out long ago and the write collided with itself.
            # A record that genuinely carries none (a legacy snapshot, an
            # import) still arrives here without one and is numbered later, at
            # the point the room becomes durable.
            seq = message.get("seq")
            if isinstance(seq, bool) or (seq is not None and not isinstance(seq, int)):
                raise ValueError("invalid message sequence")
            if isinstance(seq, int):
                if seq < 0:
                    raise ValueError("invalid message sequence")
                clean["seq"] = seq
            normalized.append(clean)
        messages[:] = normalized

    @staticmethod
    def _timestamp(value: Any) -> str:
        if not isinstance(value, str) or not value or len(value) > 64:
            raise ValueError("invalid timestamp")
        try:
            datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("invalid timestamp") from exc
        return value

    async def _persist(self) -> None:
        """Commit the current rooms, atomically with respect to cancellation.

        A transaction runs on a worker thread and cannot be interrupted once
        it is under way. Cancelling the coroutine that awaited it — a stopped
        group turn, a gateway shutting down — used to abandon the result: the
        commit landed, this process' revision stayed behind, and the next
        write refused itself as a foreign change and cleared every room it
        was holding. The write, the bookkeeping and the lock that guards them
        now finish together whatever happens to the caller; only the waiting
        is cancellable.
        """
        commit = asyncio.ensure_future(self._commit())
        self._commits.add(commit)
        commit.add_done_callback(self._commits.discard)
        try:
            await asyncio.shield(commit)
        except asyncio.CancelledError:
            # The commit owns its own outcome from here. Consume whatever it
            # raises so an abandoned write cannot surface as an unretrieved
            # task exception long after the turn it belonged to ended.
            commit.add_done_callback(_consume_abandoned_commit)
            raise

    async def flush_pending_commits(self) -> None:
        """Wait for writes whose callers were cancelled to finish."""
        pending = [commit for commit in self._commits if not commit.done()]
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    async def _commit(self) -> None:
        async with self._write_lock:
            # Take the snapshot under the lock. Parallel member completions
            # mutate one shared room; serializing earlier could let an older
            # snapshot overwrite a newer durable response.
            snapshot = {
                room_id: json.loads(canonical_room_json(room))
                for room_id, room in self._rooms.items()
            }
            # Every room becomes durable through here, which makes it the one
            # place that can guarantee sequencing regardless of how the room
            # entered memory. Number the SNAPSHOT, not the live rooms: a
            # refused transaction used to leave its assignments behind, where
            # the caller's rollback — which restores the message list, not the
            # records inside it — could not reach them, and every later write
            # in the process inherited the drift. Memory adopts these numbers
            # only once the store has accepted them.
            for room in snapshot.values():
                ensure_message_sequences(room)
            fingerprints = room_fingerprints(snapshot)
            if self._storage_mode == "legacy-json-fallback":
                encoded = (
                    json.dumps(
                        {"version": _STORE_VERSION, "rooms": list(snapshot.values())},
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ) + "\n"
                ).encode("utf-8")
                if len(encoded) > _MAX_LEGACY_STORE_BYTES:
                    raise ProfileHostError(
                        "ROOM_STORE_LIMIT",
                        "The legacy group history reached its safe size limit.",
                    )
                await asyncio.to_thread(self._write_legacy_bytes, encoded)
                self._persisted_fingerprints = fingerprints
                return

            changed_rooms = [
                snapshot[room_id]
                for room_id, fingerprint in fingerprints.items()
                if self._persisted_fingerprints.get(room_id) != fingerprint
            ]
            deleted_room_ids = sorted(
                set(self._persisted_fingerprints).difference(fingerprints)
            )
            try:
                revision = await asyncio.to_thread(
                    self._sqlite_store.apply,
                    changed_rooms=changed_rooms,
                    deleted_room_ids=deleted_room_ids,
                    expected_revision=self._store_revision,
                )
            except RoomStoreConflictError as exc:
                # The failed mutation is rolled back by its caller. Force the
                # next public operation to reload the winning transaction so
                # a normal retry is useful instead of conflicting forever.
                self._loaded = False
                self._rooms = {}
                self._persisted_fingerprints = {}
                self._store_revision = 0
                raise ProfileHostError(
                    "ROOM_STORE_CONFLICT",
                    "Groups changed in another Flowly process. Reload and try again.",
                    retryable=True,
                ) from exc
            except RoomStoreLimitError as exc:
                raise ProfileHostError(
                    "ROOM_STORE_LIMIT",
                    "The local group database reached its safe size limit.",
                ) from exc
            except (RoomStoreInvalidError, RoomStoreError, OSError) as exc:
                # Name the operation and the underlying fault. Collapsing
                # every storage failure into one opaque sentence is what made
                # an ordinary constraint violation take a night to find.
                logger.error(
                    "Room store commit failed (rooms={}, deleted={}, revision={}): {!r}",
                    len(changed_rooms),
                    len(deleted_room_ids),
                    self._store_revision,
                    exc,
                )
                raise ProfileHostError(
                    "ROOM_STORE_INVALID",
                    "The local group database could not commit the change safely.",
                    retryable=True,
                ) from exc
            self._store_revision = revision
            self._persisted_fingerprints = fingerprints
            self._adopt_persisted_sequences(snapshot)

    def _adopt_persisted_sequences(self, snapshot: dict[str, dict[str, Any]]) -> None:
        """Copy the committed coordinates back onto the live rooms.

        Sequencing runs against the snapshot so a refused write cannot change
        what the process holds. Once the store has accepted it, the live rooms
        must agree with what is now on disk — matched by message identity,
        because a member reply may have appended while the write was in
        flight and that record has a coordinate of its own already.
        """
        for room_id, persisted in snapshot.items():
            room = self._rooms.get(room_id)
            if room is None:
                continue
            sequences = {
                str(message["id"]): message["seq"]
                for message in persisted.get("messages", [])
                if isinstance(message, dict) and isinstance(message.get("seq"), int)
            }
            for message in room.get("messages", []):
                if not isinstance(message, dict) or "seq" in message:
                    continue
                seq = sequences.get(str(message.get("id")))
                if seq is not None:
                    message["seq"] = seq
            next_seq = persisted.get("nextSeq")
            if isinstance(next_seq, int) and not isinstance(next_seq, bool):
                room["nextSeq"] = max(int(room.get("nextSeq", 0)), next_seq)
            if "trimmedCount" not in room:
                trimmed = persisted.get("trimmedCount")
                if isinstance(trimmed, int) and not isinstance(trimmed, bool):
                    room["trimmedCount"] = trimmed

    def _write_legacy_bytes(self, value: bytes) -> None:
        self._legacy_store_path.parent.mkdir(parents=True, exist_ok=True)
        fd, raw_path = tempfile.mkstemp(
            prefix=f".{self._legacy_store_path.name}.",
            suffix=".tmp",
            dir=self._legacy_store_path.parent,
        )
        temporary = Path(raw_path)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(value)
                handle.flush()
                os.fsync(handle.fileno())
            temporary.chmod(0o600)
            os.replace(temporary, self._legacy_store_path)
            try:
                self._legacy_store_path.chmod(0o600)
            except OSError:
                pass
        finally:
            temporary.unlink(missing_ok=True)
