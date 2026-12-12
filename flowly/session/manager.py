"""Session management for conversation history."""

import hashlib
import json
import os
import secrets
import threading
from collections import OrderedDict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.compaction.types import (
    CONTEXT_BOUNDARY_CONTENT,
    is_context_boundary,
    is_summary_message,
)
from flowly.media.assets import assets_to_meta as _assets_to_meta
from flowly.profile import get_flowly_home
from flowly.providers.base import PROVIDER_REPLAY_KEY
from flowly.session.archive import (
    ARCHIVE_COMMIT_TYPE,
    ARCHIVE_STATE_KEY,
    ARCHIVE_SUMMARY_KEY,
    ARCHIVE_TRANSITION_TYPE,
    EVENT_ID_KEY,
    EVENT_SEQ_KEY,
    SUMMARY_COVERS_KEY,
    ArchiveSnapshot,
    ArchiveState,
    ContextCoverageManifest,
    build_coverage_manifest,
    commit_record,
    coverage_descriptor,
    ensure_event_identity,
    legacy_event_id,
    match_kept_events,
    message_fingerprint,
    snapshot_from_rows,
    transaction_is_committed,
    transition_record,
)
from flowly.session.ownership import (
    SessionAccessError,
    is_owned_session,
    owner_metadata,
    require_session_access,
    require_session_file,
    session_visible,
)
from flowly.utils.file_lock import lock_exclusive, replace_file, unlock
from flowly.utils.helpers import ensure_dir, safe_filename

#: Re-exported so callers that write the row can reach it from here; the
#: definition lives with the other compaction constants.
COMPACTION_BOUNDARY_CONTENT = CONTEXT_BOUNDARY_CONTENT

# Suffix of the append-only DISPLAY transcript that rides alongside each
# canonical ``<key>.jsonl``. It shares the ``*.jsonl`` glob, so EVERY consumer
# that lists session files must skip it — otherwise each session surfaces a
# phantom ``<key>.full`` twin (seen as a clone of a streaming chat).
FULL_TRANSCRIPT_SUFFIX = ".full.jsonl"
_PENDING_CONTEXT_BOUNDARY_KEY = "_pending_context_boundary"


class ConcurrentSessionWriteError(RuntimeError):
    """A stale process tried to overwrite a newer canonical session."""


class SessionBusyError(RuntimeError):
    """A destructive lifecycle operation raced with an active session turn."""


_held_session_locks = threading.local()


@contextmanager
def session_file_lock(canonical_path: Path) -> Iterator[None]:
    """Keep authority checks and file reads/swaps together, including nested readers."""
    lock_path = canonical_path.parent / '.locks' / (canonical_path.stem + '.lock')
    identity = str(lock_path.resolve())
    held = getattr(_held_session_locks, 'paths', None)
    if held is None:
        held = _held_session_locks.paths = set()
    if identity in held:
        yield
        return
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open('a+b') as handle:
        # Every process, on every platform (on Windows it once locked nothing:
        # flowly/utils/file_lock.py).
        lock_exclusive(handle)
        held.add(identity)
        try:
            yield
        finally:
            held.remove(identity)
            unlock(handle)


@dataclass(frozen=True)
class _CompactionCommitGuard:
    """Save capability valid while SessionManager holds the write lock."""

    manager: "SessionManager"

    def save(
        self,
        session: "Session",
        extra_messages: list[dict[str, Any]] | None = None,
    ) -> None:
        self.manager._save_unlocked(session, extra_messages=extra_messages)


def iter_session_files(sessions_dir: Path) -> Iterator[Path]:
    """Yield the CANONICAL ``<key>.jsonl`` session files in ``sessions_dir``,
    skipping the ``<key>.full.jsonl`` display mirrors.

    The single place this rule lives — every session-file consumer (listing,
    RPC payloads, search indexing, …) should iterate through here instead of
    globbing ``*.jsonl`` directly, so a new consumer can't reintroduce the
    phantom-twin bug.
    """
    for path in sorted(sessions_dir.glob("*.jsonl")):
        if path.name.endswith(FULL_TRANSCRIPT_SUFFIX):
            continue
        yield path

# Maximum number of sessions to keep in memory cache (LRU eviction)
_MAX_CACHED_SESSIONS = 200


# Fields preserved by ``_project_for_llm`` when returning a message
# from the session store back to the agent loop. Anything not in this
# set is internal bookkeeping (timestamps, audit flags, etc.) and is
# stripped before the message goes to the LLM. The list mirrors the
# OpenAI / Anthropic chat-completions message shape so providers don't
# reject the payload for unrecognised fields.
_LLM_BASE_FIELDS: tuple[str, ...] = ("role", "content")
_LLM_ROLE_FIELDS: dict[str, tuple[str, ...]] = {
    "assistant": ("tool_calls", PROVIDER_REPLAY_KEY),
    "tool": ("tool_call_id", "name"),
}

# Numeric usage fields we persist on assistant messages. Limited to
# JSON-safe ints so the JSONL line stays cheap to parse and downstream
# consumers (gateway chat.history RPC, list_sessions metadata, future
# cost dashboard) don't have to defensively coerce arbitrary types.
_USAGE_FIELDS: tuple[str, ...] = (
    "prompt_tokens", "completion_tokens", "total_tokens",
    "cache_read_tokens", "cache_write_tokens",
    "reasoning_tokens",
    "input_tokens", "output_tokens",
)


def _filter_usage(usage: dict[str, Any] | None) -> dict[str, int]:
    """Coerce raw usage dict to the persisted numeric subset.

    The agent loop builds ``total_usage`` from provider responses and
    those dicts can ride along with stringy values (cost estimates,
    debug fields) we don't want on disk. Persisting a filtered copy
    keeps the JSONL line tight and means readers can trust every value
    is an int. Empty / non-numeric entries are dropped silently — they
    add nothing the hydrator can use anyway.
    """
    if not isinstance(usage, dict):
        return {}
    out: dict[str, int] = {}
    for k in _USAGE_FIELDS:
        v = usage.get(k)
        if isinstance(v, bool):
            continue
        if isinstance(v, (int, float)) and v:
            out[k] = int(v)
    return out


def _project_for_llm(msg: dict[str, Any]) -> dict[str, Any]:
    """Return a copy of ``msg`` containing only LLM-protocol fields.

    Why a separate projection step
    ~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

    Session messages are stored verbatim on disk (timestamps, audit
    flags, future per-message metadata can all ride along without
    disrupting consumers). The LLM only wants the protocol-shaped
    subset, so this function does the narrowing in one place. The
    role-specific allowlist (``_LLM_ROLE_FIELDS``) is conservative
    on purpose — adding a new field to it should be a deliberate
    decision, not an accidental leak of internal state into provider
    requests.

    ``content`` is kept as-is whether it's a ``str`` or a
    ``list[dict]`` (the latter is how multimodal tool results — text +
    image — reach the model; OpenAI and Anthropic both accept that
    shape).
    """
    out: dict[str, Any] = {}
    for k in _LLM_BASE_FIELDS:
        if k in msg:
            out[k] = msg[k]
    extras = _LLM_ROLE_FIELDS.get(msg.get("role", ""), ())
    for k in extras:
        if k in msg:
            out[k] = msg[k]
    return out


def _repair_tool_sequence(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Trim orphan tool_calls / tool results from the tail.

    Provider chat-completions APIs require strict alternation:
    every assistant message with ``tool_calls`` must be followed by
    a ``tool`` message for each ``tool_call_id`` it issued, before
    the next user/assistant message. If a turn crashed mid-tool
    execution (process killed, OOM, network reset between Codex
    spawning the call and the subprocess returning), the on-disk
    session may end with either:

      * An assistant_with_tool_calls but NO tool results after it.
      * One or more tool messages whose assistant_with_tool_calls
        partner is missing earlier ids (e.g. half of a 2-call batch
        landed before the crash).

    Either case makes the next ``LLM.chat()`` call return a 400
    (OpenAI: ``messages with tool_calls must be followed by tool
    messages``). Repairing here keeps a crashed session resumable:
    we lose a partial turn from the LLM's perspective but the user
    can simply re-ask, which is far better than the conversation
    becoming irrecoverable.

    Repair walks ONLY the tail — earlier orphans (if any made it
    past compaction) are preserved so an audit log keeps the full
    history. Walking from the end is also cheaper than a full pass
    on long conversations.

    Returns a new list; the input is not mutated.
    """
    result = list(messages)
    while result:
        last = result[-1]
        role = last.get("role")

        # Pattern 1: trailing assistant with tool_calls but no following
        # tool messages → drop the orphan assistant.
        if role == "assistant" and last.get("tool_calls"):
            # If we're at the end and there are no tool messages after,
            # this assistant is begging for tool results that never came.
            result.pop()
            continue

        # Pattern 2: trailing tool messages whose triggering
        # assistant_with_tool_calls has unmet ids. We collect all
        # contiguous trailing tool messages, find the assistant before
        # them, and verify each declared tool_call_id has a matching
        # tool reply. If any id is missing, drop the entire half-
        # finished batch (tool tail + the assistant).
        if role == "tool":
            tail_tools: list[dict[str, Any]] = []
            idx = len(result) - 1
            while idx >= 0 and result[idx].get("role") == "tool":
                tail_tools.append(result[idx])
                idx -= 1
            if idx < 0 or result[idx].get("role") != "assistant":
                # Tool messages with no preceding assistant —
                # truly orphan, drop them.
                result = result[: idx + 1]
                continue
            issuing = result[idx]
            # Same id resolution as the whole-list pass below. Two repairs
            # reading different id fields is worse than one: they would
            # disagree about which pairs are complete, and each would "fix"
            # what the other considers valid.
            declared_ids = {
                _tool_call_id(tc)
                for tc in (issuing.get("tool_calls") or [])
                if isinstance(tc, dict)
            }
            satisfied_ids = {t.get("tool_call_id") for t in tail_tools}
            if declared_ids and not (declared_ids - satisfied_ids):
                # Complete: every declared id has a matching tool reply.
                # Sequence is valid, stop trimming.
                break
            # Incomplete: at least one declared id never got a result.
            # Drop the tail tools + the issuing assistant so the
            # remaining history ends on a clean (user / assistant text)
            # boundary the provider will accept.
            result = result[:idx]
            continue

        # Anything else (user, system, plain assistant) is a clean tail.
        break

    return _drop_orphan_tool_pairs(result)


def _tool_call_id(call: Any) -> str:
    """The id a tool result will reference.

    Some provider formats carry both an ``id`` and a ``call_id`` and they are
    not always the same value. Read both, preferring the one results are keyed
    by, so this never matches on the wrong field — a sanitizer keyed to the
    wrong id is worse than no sanitizer, because it silently removes valid
    turns while leaving the broken ones in place.
    """
    if isinstance(call, dict):
        return str(call.get("call_id") or call.get("id") or "")
    return str(getattr(call, "call_id", "") or getattr(call, "id", "") or "")


def _drop_orphan_tool_pairs(
    messages: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Remove tool calls and tool results that lost their partner.

    ``_repair_tool_sequence`` walks only the tail, which is where a crash
    leaves damage. This pass covers the whole list, so the invariant "what we
    send is well-formed" is checked rather than inferred from the fact that
    every producer happens to behave.

    Both directions are handled: a result whose issuing call is gone, and a
    call whose results are gone. Providers reject either with a 400.
    """
    issued: set[str] = set()
    answered: set[str] = set()
    for msg in messages:
        role = msg.get("role")
        if role == "assistant":
            for call in msg.get("tool_calls") or []:
                cid = _tool_call_id(call)
                if cid:
                    issued.add(cid)
        elif role == "tool":
            tcid = str(msg.get("tool_call_id") or "")
            if tcid:
                answered.add(tcid)

    if answered <= issued and issued <= answered:
        return messages  # already well-formed; keep the exact list

    cleaned: list[dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role")
        if role == "tool":
            if str(msg.get("tool_call_id") or "") in issued:
                cleaned.append(msg)
            continue
        if role == "assistant" and msg.get("tool_calls"):
            kept_calls = [
                c for c in msg["tool_calls"] if _tool_call_id(c) in answered
            ]
            if len(kept_calls) == len(msg["tool_calls"]):
                cleaned.append(msg)
            elif kept_calls:
                cleaned.append({**msg, "tool_calls": kept_calls})
            elif str(msg.get("content") or "").strip():
                # Keep the assistant's words, drop the unanswered calls.
                cleaned.append({k: v for k, v in msg.items() if k != "tool_calls"})
            continue
        cleaned.append(msg)
    return cleaned


@dataclass
class Session:
    """
    A conversation session.

    Stores messages in JSONL format for easy reading and persistence.
    """

    key: str  # channel:chat_id
    messages: list[dict[str, Any]] = field(default_factory=list)
    created_at: datetime = field(default_factory=datetime.now)
    updated_at: datetime = field(default_factory=datetime.now)
    metadata: dict[str, Any] = field(default_factory=dict)

    def _next_event_sequence(self) -> int:
        """Allocate a monotonically increasing archive sequence."""
        try:
            next_sequence = int(self.metadata.get("_next_event_seq", 0))
        except (TypeError, ValueError):
            next_sequence = 0
        if next_sequence <= 0:
            next_sequence = 1 + max(
                (
                    int(message.get(EVENT_SEQ_KEY) or 0)
                    for message in self.messages
                    if isinstance(message, dict)
                ),
                default=0,
            )
        self.metadata["_next_event_seq"] = next_sequence + 1
        return next_sequence

    def ensure_event_identities(self) -> None:
        """Backfill identities on in-memory rows without changing content."""
        for message in self.messages:
            if message.get(EVENT_ID_KEY) and message.get(EVENT_SEQ_KEY):
                continue
            ensure_event_identity(message, sequence=self._next_event_sequence())
        max_sequence = max(
            (int(message.get(EVENT_SEQ_KEY) or 0) for message in self.messages),
            default=0,
        )
        self.metadata["_next_event_seq"] = max(
            int(self.metadata.get("_next_event_seq", 1) or 1),
            max_sequence + 1,
        )

    def add_message(self, role: str, content: str, **kwargs: Any) -> None:
        """Add a message to the session."""
        msg = {
            "role": role,
            "content": content,
            "timestamp": datetime.now().isoformat(),
            **kwargs
        }
        requested_sequence = msg.get(EVENT_SEQ_KEY)
        try:
            sequence = int(requested_sequence) if requested_sequence else 0
        except (TypeError, ValueError):
            sequence = 0
        if sequence <= 0:
            sequence = self._next_event_sequence()
        else:
            self.metadata["_next_event_seq"] = max(
                int(self.metadata.get("_next_event_seq", 1) or 1),
                sequence + 1,
            )
        ensure_event_identity(msg, sequence=sequence)
        self.messages.append(msg)
        self.updated_at = datetime.now()

    def get_history(self, max_messages: int | None = None) -> list[dict[str, Any]]:
        """
        Get message history for LLM context.

        Preserves OpenAI/Anthropic tool-protocol fields so cross-turn
        tool reasoning works:

          * ``assistant`` messages keep ``tool_calls`` (if any).
          * ``tool`` messages keep ``tool_call_id`` and ``name`` —
            both are required by the providers' chat-completions API
            for matching a tool result to its triggering call.

        Other persisted fields (timestamps, internal flags, extra
        kwargs) are stripped — only the LLM needs the bare protocol
        shape. Without this preservation the LLM would see prior
        assistant turns as pure-text monologues, losing every tool
        call + result from prior conversation steps.

        The returned list also runs through
        :func:`_repair_tool_sequence` so any orphaned tool_calls
        (assistant_with_tool_calls without matching tool result, or
        tool messages without their triggering assistant) get trimmed
        off the tail. Provider APIs reject malformed sequences with
        a 400 — repairing defensively here means a crashed-mid-turn
        session can resume cleanly without users hitting opaque
        provider errors.

        Args:
            max_messages: Optional compatibility window. ``None`` (the
                default) returns the complete working history. Agent request
                budgeting must operate on that complete history; applying a
                record-count ceiling before token estimation silently drops
                context and can prevent compaction from ever triggering.

        Returns:
            List of messages in LLM-protocol shape.
        """
        if max_messages is None or max_messages <= 0:
            recent = self.messages
        else:
            recent = (
                self.messages[-max_messages:]
                if len(self.messages) > max_messages
                else self.messages
            )
        # The static introduction and the working-style card row are
        # app-authored display rows, not model turns (the model has its own
        # tool call for the card). In particular, providers requiring an
        # initial user turn must not receive an unsolicited assistant message.
        projected = [
            _project_for_llm(m) for m in recent
            if m.get("kind") not in ("agent_introduction", "agent_setup_card")
        ]
        return _repair_tool_sequence(projected)

    def get_history_with_checkpoint(
        self,
        *,
        covered_event_id: str,
        marker: dict[str, Any],
    ) -> list[dict[str, Any]] | None:
        """Project complete history with a prompt-only row after one event.

        The raw transcript stays authoritative and untouched. Responses
        providers use the inserted row to place an encrypted server checkpoint
        at its original sequence position; other providers never call this
        method. ``None`` means the covered event no longer exists in the
        working session (for example, local compaction replaced it).
        """
        if not covered_event_id or not isinstance(marker, dict):
            return None
        projected: list[dict[str, Any]] = []
        found = False
        for message in self.messages:
            projected.append(_project_for_llm(message))
            if str(message.get(EVENT_ID_KEY) or "") == covered_event_id:
                projected.append(dict(marker))
                found = True
        if not found:
            return None
        repaired = _repair_tool_sequence(projected)
        marker_keys = set(marker)
        if not any(marker_keys <= set(item) for item in repaired):
            return None
        return repaired

    def extend_with_turn_messages(
        self,
        *,
        user_content: str,
        new_messages: list[dict[str, Any]],
        final_content: str | None,
        usage: dict[str, Any] | None = None,
        accounting_usage: dict[str, Any] | None = None,
        media: list[str] | None = None,
        reply_media: list[str] | None = None,
        reply_media_assets: list | None = None,
        user_display_hidden: bool = False,
        aborted: bool = False,
        duration_ms: int | None = None,
        run_id: str | None = None,
        goal_cards: list[dict[str, Any]] | None = None,
        user_extras: dict[str, Any] | None = None,
        carry_keys: tuple[str, ...] = (),
    ) -> None:
        """Append a completed turn — user message + all assistant/tool
        messages the loop produced — to the session.

        Why this lives on Session
        ~~~~~~~~~~~~~~~~~~~~~~~~~

        Every code path that drives a turn through ``AgentLoop._run_llm_tool_loop``
        (main user message, system / subagent announce, cron jobs, …)
        ends with the same persistence pattern: collect the loop's append-only
        turn journal, save the user prompt, then save each journal entry
        preserving its tool-protocol fields. Centralising that
        here means the four-step recipe only has to be right once;
        future call sites get the correct ChatGPT-style full-structure
        persistence for free.

        Parameters
        ----------
        user_content:
            The user's prompt for this turn. Saved as the first new
            message. Caller is responsible for any prefixing (e.g.
            ``[System: announcer]`` markers in the system-message
            path).
        new_messages:
            The append-only journal of durable messages produced during this
            turn. It must be independent of the provider-facing working list,
            which recovery or compaction may replace, reorder, or shrink.
            Each entry's ``tool_calls``, ``tool_call_id``, and
            ``name`` fields are carried through so cross-turn tool
            reasoning works.
        final_content:
            The post-processed closing assistant text (after voice
            sanitisation, error-fallback synthesis, etc.). May differ
            from the last ``new_messages`` entry's ``content`` — in
            that case the closing assistant message is overridden so
            the saved transcript matches what the user actually
            received. ``None`` is treated as empty.
        usage:
            Aggregate token usage for this turn (prompt/completion/
            cache_read/cache_write/total). Attached to the closing
            assistant message so the resume hydrator can rebuild the
            context-window indicator without re-running the LLM. Also
            accumulated into ``session.metadata['token_totals']`` for
            cheap session-wide queries. ``None`` skips persistence.
        accounting_usage:
            Billable usage from an unsuccessful/aborted attempt. Accumulated
            into session totals but never attached to the closing assistant
            message, so resume hydration cannot mistake a partial iteration's
            prompt count for current context occupancy.
        aborted:
            Marks the closing assistant record as user-stopped. An aborted
            turn gets a closing record even when no text was produced so
            display history can render an explicit stop marker.
        duration_ms:
            End-to-end turn duration persisted on the closing assistant
            record. Internal bookkeeping only; projected away before the
            transcript is sent back to an LLM.
        run_id:
            Stable identity of this assistant turn. Persisted on the closing
            assistant record and, for non-aborted turns, copied to session
            metadata so lightweight ``sessions.list`` callers can reconcile
            unread state without scanning chat history.
        goal_cards:
            Goals this turn started tracking or finished
            (:mod:`flowly.objectives.cards`), kept on the closing assistant
            record so a reopened conversation shows the same card as the live
            reply. Display-only; projected away for the LLM.
        user_extras:
            Extra fields stored on the turn's first (user) row, e.g. a
            subagent's ``kind: "subagent_task"``. Projected away for the LLM.
        carry_keys:
            Extra fields of ``new_messages`` rows to keep beyond the fixed
            tool-protocol and steering set (a subagent turn's ``kind``,
            ``author``, tool ``status``, ``_display_hidden``). Empty for the
            main agent's turns, whose rows are saved exactly as before.
        """
        # Persist the media file paths alongside the user message so chat
        # history can reconstruct attachment previews (the direct gateway has
        # no Firestore tool_turns/ — the session jsonl is the source of truth).
        # Projected away for the LLM by ``_project_for_llm`` (extra field).
        # ``user_display_hidden`` marks an internal trigger (e.g. a subagent
        # completion announce) so it stays in the LLM context — the agent needs
        # it to produce its summary — but never reaches the user-facing display
        # transcript as a "user" message. The ``_``-prefixed key is stripped
        # before the provider (get_history / _strip_internal_keys), so the LLM
        # sees exactly what it saw before; only flush_full skips it.
        first_extras: dict[str, Any] = dict(user_extras or {})
        if media:
            first_extras["media"] = list(media)
        if user_display_hidden:
            first_extras["_display_hidden"] = True
        self.add_message("user", user_content, **first_extras)

        # Find the index of the closing plain-text assistant message,
        # if any. Only this message's content is overridden by
        # ``final_content`` — tool-call assistant messages have their
        # own preamble text that lives alongside the tool calls and
        # shouldn't be clobbered.
        closing_idx: int | None = None
        for i in range(len(new_messages) - 1, -1, -1):
            m = new_messages[i]
            if m.get("role") == "assistant" and not m.get("tool_calls") and not m.get("steering_source_run_id"):
                closing_idx = i
                break

        clean_usage = _filter_usage(usage)
        clean_accounting_usage = _filter_usage(accounting_usage)

        clean_run_id = run_id.strip() if isinstance(run_id, str) else ""
        persisted_closing: dict[str, Any] | None = None

        for i, new_msg in enumerate(new_messages):
            extras = {
                k: new_msg[k]
                for k in (
                    "tool_calls",
                    "tool_call_id",
                    "name", "id", "steering_run_id", "media", "timestamp",
                    "run_id", "aborted", "steering_source_run_id", "steering_message_id", "steering_iteration_idx",
                    "steering_previous_iteration_idx", "steering_tool_call_ids", "steering_sequence",
                    "turn_steer",
                    PROVIDER_REPLAY_KEY,
                    *carry_keys,
                )
                if k in new_msg
            }
            # Attach the turn-level usage to the closing plain-text
            # assistant message only. Mid-turn tool-call assistants
            # don't carry usage in any provider's response shape;
            # giving them an aggregate would mislead the hydrator.
            if i == closing_idx and clean_usage:
                extras["usage"] = clean_usage
            # Media the agent PRODUCED this turn (image_generate / screenshot)
            # rides the closing assistant message — so chat.history reconstructs
            # the image preview on the assistant bubble, same as the live reply.
            if i == closing_idx and reply_media:
                extras["media"] = list(reply_media)
            # Descriptors for that media. Without them a reloaded history would
            # have to re-probe every file to learn a clip's duration — and on a
            # host with no ffmpeg it simply couldn't, so the video would come
            # back from history poorer than it was live.
            if i == closing_idx and reply_media_assets:
                extras["media_assets"] = _assets_to_meta(reply_media_assets)
            if i == closing_idx and aborted:
                extras["aborted"] = True
            if i == closing_idx and duration_ms is not None:
                extras["duration_ms"] = max(0, int(duration_ms))
            if i == closing_idx and clean_run_id:
                extras["run_id"] = clean_run_id
            if i == closing_idx and goal_cards:
                extras["goal_cards"] = list(goal_cards)
            content = new_msg.get("content") or ""
            if i == closing_idx and final_content:
                content = final_content
            self.add_message(
                new_msg.get("role", "assistant"),
                content,
                **extras,
            )
            if i == closing_idx:
                persisted_closing = self.messages[-1]

        # Loop ended without a plain-text closing assistant but the
        # caller still produced a final_content (synthesised fallback
        # like "Action executed.", error string, etc.). Append it as
        # a capstone so the saved transcript ends on a clean assistant
        # text boundary the next turn can extend cleanly.
        if closing_idx is None and (final_content or reply_media or aborted):
            extras = {"usage": clean_usage} if clean_usage else {}
            if reply_media:
                extras["media"] = list(reply_media)
            if reply_media_assets:
                extras["media_assets"] = _assets_to_meta(reply_media_assets)
            if aborted:
                extras["aborted"] = True
            if duration_ms is not None:
                extras["duration_ms"] = max(0, int(duration_ms))
            if clean_run_id:
                extras["run_id"] = clean_run_id
            if goal_cards:
                extras["goal_cards"] = list(goal_cards)
            self.add_message("assistant", final_content or "", **extras)
            persisted_closing = self.messages[-1]

        # Only a completed, user-visible assistant terminal advances unread
        # identity. A stopped turn remains in history but must not light up a
        # conversation after the user intentionally aborted it.
        if clean_run_id and persisted_closing is not None and not aborted:
            self.metadata["last_assistant_run_id"] = clean_run_id
            # Completion metadata uses an unambiguous UTC timestamp without
            # rewriting the message's existing display/history timestamp.
            self.metadata["last_assistant_at"] = datetime.now(timezone.utc).isoformat()

        # Roll the turn's usage into session-wide totals so list_sessions
        # / future cost dashboards can read aggregates without scanning
        # every message line. Stored under metadata so it survives
        # save/load via the existing metadata serialisation — no schema
        # bump, no compatibility break for older readers.
        usage_for_totals = clean_usage or clean_accounting_usage
        if usage_for_totals:
            totals = self.metadata.setdefault("token_totals", {})
            for k in (
                "prompt_tokens", "completion_tokens",
                "cache_read_tokens", "cache_write_tokens",
                "reasoning_tokens", "total_tokens",
            ):
                v = usage_for_totals.get(k)
                if isinstance(v, (int, float)) and v:
                    totals[k] = totals.get(k, 0) + int(v)
            totals["turn_count"] = totals.get("turn_count", 0) + 1
            if clean_usage:
                self.metadata["last_turn_usage"] = clean_usage
            else:
                self.metadata["last_attempt_usage"] = clean_accounting_usage

    def clear(self) -> None:
        """Clear all messages in the session.

        Messages ONLY. Metadata that carries conversational context survives —
        see :meth:`reset_conversation_context`, which is what ``/clear`` and
        ``/new`` must call.
        """
        self.messages = []
        self.updated_at = datetime.now()

    #: Metadata that survives a ``/clear``. An ALLOWLIST, deliberately: these
    #: describe the conversation's identity and settings, not its content.
    #: Anything else is treated as content-derived and dropped, so a metadata
    #: key added later cannot silently leak the old conversation into the new
    #: one — the failure mode this list exists to prevent.
    CONTEXT_FREE_METADATA_KEYS = frozenset({
        "persona",            # the agent's configured voice, not conversation
        "title",              # the chat's name in every client's list
        "title_provisional",  # whether that name is still a placeholder
        "cwd",                # the working directory pinned to this chat
        "model_override",     # the model the user picked for this chat
        "visibility",
        "_session_revision",  # cross-process compare-and-swap generation
        "_compaction_fence",  # rejects a stale destructive lease holder
    })

    def reset_conversation_context(self) -> None:
        """Start a fresh conversation under the same session key.

        Clearing the message list alone is not a fresh start. The compaction
        summary lives in ``metadata['last_compaction_summary']`` and is
        re-injected at the head of every subsequent turn by the summary
        anchor — so after ``/clear`` the model kept being told everything the
        previous conversation had established, while the user (and the
        transcript) saw an empty chat.

        Group-chat buffers, compaction bookkeeping and any other
        content-derived state are dropped for the same reason.
        """
        self.clear()
        self.metadata = {
            k: v for k, v in self.metadata.items()
            if k in self.CONTEXT_FREE_METADATA_KEYS
        }

    def drop_last_assistant_chain(self) -> str | None:
        """Remove trailing assistant + tool messages; return last user text.

        Used by ``/retry``: the user wants to re-ask their most recent
        message and get a fresh assistant reply. We strip everything
        from the tail back to (but not including) the last user
        message, then return that user's content so the caller can
        re-submit it via ``chat.send``.

        Returns ``None`` when there's nothing sensible to retry — empty
        session, or session ending on a user message (no assistant reply
        yet to drop). The caller should surface that as a no-op.
        """
        if not self.messages:
            return None
        # Walk back over assistant + tool tail.
        idx = len(self.messages) - 1
        while idx >= 0 and self.messages[idx].get("role") in ("assistant", "tool"):
            idx -= 1
        # idx now points at the last non-(assistant/tool) message.
        if idx < 0 or self.messages[idx].get("role") != "user":
            # Either nothing left, or the trailing run wasn't preceded
            # by a user message — no clear "last prompt" to retry.
            return None
        # If the tail had no assistant/tool messages there's nothing
        # to drop (session already ends on a user turn). Nothing was
        # mutated, and the user can just resubmit by hand — we still
        # return their text so the slash handler can decide.
        if idx == len(self.messages) - 1:
            return self._extract_text(self.messages[idx])
        # Drop the trailing chain.
        self.messages = self.messages[: idx + 1]
        self.updated_at = datetime.now()
        return self._extract_text(self.messages[idx])

    def drop_last_turn(self) -> str | None:
        """Remove the last user message and everything after it.

        Used by ``/undo``: the user regrets their most recent prompt
        (and whatever the assistant produced from it). The complete
        ``user → assistant [→ tool ...]`` slice gets popped. Returns
        the removed user text so the caller can optionally pre-fill
        the composer for an "edit and resubmit" flow.

        Returns ``None`` when there's no user turn to undo — empty
        session or system-only history.
        """
        if not self.messages:
            return None
        # Find the index of the LAST user message.
        last_user_idx: int | None = None
        for i in range(len(self.messages) - 1, -1, -1):
            if self.messages[i].get("role") == "user":
                last_user_idx = i
                break
        if last_user_idx is None:
            return None
        removed_text = self._extract_text(self.messages[last_user_idx])
        self.messages = self.messages[:last_user_idx]
        self.updated_at = datetime.now()
        return removed_text

    @staticmethod
    def _extract_text(msg: dict[str, Any]) -> str:
        """Best-effort plain-text extraction from a message record.

        Content can be a ``str`` (most messages) or a ``list[dict]``
        (multimodal — text + image). Both /retry and /undo only need
        the textual part to round-trip through the composer.
        """
        content = msg.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts: list[str] = []
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text":
                    text = block.get("text") or ""
                    if text:
                        parts.append(text)
            return "\n".join(parts)
        return str(content) if content is not None else ""


class SessionManager:
    """
    Manages conversation sessions.

    Sessions are stored as JSONL files in the sessions directory.
    Uses LRU cache to limit memory usage.
    """

    def __init__(self, workspace: Path, sessions_dir: Path | None = None):
        self.workspace = workspace
        # The owner's conversations live in ``<home>/sessions``. A subagent's
        # thread uses the same machinery from its own directory
        # (flowly.agent.subagent_threads), so no reader of the owner's
        # conversations — listing, search, MCP — ever sees it.
        self.sessions_dir = ensure_dir(sessions_dir if sessions_dir is not None
                                       else get_flowly_home() / "sessions")
        self._cache: OrderedDict[str, Session] = OrderedDict()
        self._indexer: Any | None = None  # lazy-set by AgentLoop

    @staticmethod
    def read_run_result(home: Path, key: str, run_id: str, *, max_bytes: int = 32 * 1024 * 1024) -> dict | None:
        canonical = home / 'sessions' / (safe_filename(key.replace(':', '_')) + '.jsonl')
        if not canonical.exists() and not canonical.with_name(canonical.stem + '.full.jsonl').exists():
            return None
        with session_file_lock(canonical):
            return SessionManager._read_run_result_unlocked(home, key, run_id, max_bytes=max_bytes)

    @staticmethod
    def _read_run_result_unlocked(home: Path, key: str, run_id: str, *, max_bytes: int) -> dict | None:
        """Read one archived handoff without creating sessions or repairing state.

        Recovery uses the same archive visibility rules as chat history. A
        corrupt or oversized transcript supplies no proof of completion.
        """
        safe_key = safe_filename(key.replace(':', '_'))
        require_session_file(home / 'sessions' / f'{safe_key}.jsonl', key)
        path = home / 'sessions' / f'{safe_key}.full.jsonl'
        if not path.exists():
            path = home / 'sessions' / f'{safe_key}.jsonl'
        try:
            with path.open('rb') as handle:
                raw = handle.read(max_bytes + 1)
        except FileNotFoundError:
            return None
        if len(raw) > max_bytes:
            raise ValueError('Task transcript exceeds the recovery read limit')
        rows = [json.loads(line) for line in raw.decode('utf-8').splitlines() if line.strip()]
        if any(not isinstance(row, dict) for row in rows):
            raise ValueError('Task transcript contains an invalid record')
        states = snapshot_from_rows(rows).by_id
        occurrences: dict[str, int] = {}
        result = None
        for row in rows:
            if row.get('_type') in {'metadata', ARCHIVE_TRANSITION_TYPE, ARCHIVE_COMMIT_TYPE}:
                continue
            fingerprint = message_fingerprint(row)
            occurrence = occurrences.get(fingerprint, 0)
            occurrences[fingerprint] = occurrence + 1
            event = states.get(str(row.get(EVENT_ID_KEY) or legacy_event_id(row, occurrence)))
            state = event.state if event else row.get(ARCHIVE_STATE_KEY)
            if (row.get('role') == 'assistant' and row.get('run_id') == run_id
                    and not row.get('tool_calls') and not row.get('_display_hidden')
                    and not row.get(ARCHIVE_SUMMARY_KEY) and state not in {'withdrawn', 'internal_hidden'}):
                result = row
        return result

    def _get_session_path(self, key: str) -> Path:
        """Get the file path for a session."""
        safe_key = safe_filename(key.replace(":", "_"))
        return self.sessions_dir / f"{safe_key}.jsonl"

    def _get_full_path(self, key: str) -> Path:
        """Append-only DISPLAY transcript path (``<key>.full.jsonl``).

        The canonical ``<key>.jsonl`` is the LLM *working context* — compaction
        rewrites it as ``[summary] + recent`` to fit the window, which destroys
        the early turns. This second file is an append-only log of every real
        message ever shown, so the chat UI (``chat.history``) can render the full
        conversation regardless of compaction. (The append-only log stays
        separate from the compressed per-turn working context.)
        """
        safe_key = safe_filename(key.replace(":", "_"))
        return self.sessions_dir / f"{safe_key}.full.jsonl"

    def _get_write_lock_path(self, key: str) -> Path:
        safe_key = safe_filename(key.replace(":", "_"))
        return self.sessions_dir / ".locks" / f"{safe_key}.lock"

    def exists(self, key: str) -> bool:
        """Return whether the canonical session still exists on disk."""

        return self._get_session_path(key).is_file()

    @contextmanager
    def _session_write_lock(self, key: str) -> Iterator[None]:
        """Serialise canonical swaps from every local process.

        Atomic rename prevents torn files; it does not prevent a stale process
        from atomically replacing a newer file.  This lock makes the revision
        check and the following rename one indivisible operation.  The kernel
        drops the lock on process death.
        """
        with session_file_lock(self._get_session_path(key)):
            yield

    @staticmethod
    def _revision(metadata: dict[str, Any] | None) -> int:
        try:
            return max(0, int((metadata or {}).get("_session_revision", 0)))
        except (TypeError, ValueError):
            return 0

    def _disk_revision_unlocked(self, key: str) -> int:
        path = self._get_session_path(key)
        try:
            with open(path, encoding="utf-8") as handle:
                for line in handle:
                    line = line.strip()
                    if not line:
                        continue
                    row = json.loads(line)
                    if isinstance(row, dict) and row.get("_type") == "metadata":
                        return self._revision(row.get("metadata"))
                    return 0
        except (FileNotFoundError, OSError, json.JSONDecodeError):
            return 0
        return 0

    @staticmethod
    def source_fingerprint(
        messages: list[dict[str, Any]],
        source_message_count: int | None = None,
    ) -> str:
        """Digest the exact canonical prefix a summary was derived from."""
        count = len(messages) if source_message_count is None else source_message_count
        digest = hashlib.sha256()
        for message in messages[: max(0, count)]:
            digest.update(message_fingerprint(message).encode("ascii"))
            digest.update(b"\n")
        return digest.hexdigest()

    def refresh(self, session: "Session") -> bool:
        """Refresh a stale cached object from a newer canonical revision.

        Returns ``True`` when another process had advanced the file.  Equal
        revisions are left alone because the caller may hold intentional,
        not-yet-saved local changes.
        """
        with self._session_write_lock(session.key):
            fresh = self._load(session.key)
            if fresh is None:
                return False
            if self._revision(fresh.metadata) <= self._revision(session.metadata):
                return False
            session.messages = fresh.messages
            session.metadata = fresh.metadata
            session.created_at = fresh.created_at
            session.updated_at = fresh.updated_at
            self._cache[session.key] = session
            return True

    @contextmanager
    def compaction_commit_guard(
        self,
        session: "Session",
        *,
        source_message_count: int,
        source_fingerprint: str,
        fence: int,
    ) -> Iterator[_CompactionCommitGuard]:
        """Validate and fence a destructive rewrite under the write lock.

        A summary may take minutes.  While it is generated, ordinary turns can
        append in another process.  The canonical source prefix must still be
        byte-for-byte the one summarized; any appended tail is merged into the
        live object and carried across the rewrite.  A reset, edit, earlier
        compaction, or stale lease changes the prefix/fence and aborts safely.
        """
        with self._session_write_lock(session.key):
            local_metadata = dict(session.metadata)
            local_revision = self._revision(local_metadata)
            fresh = self._load(session.key)
            if fresh is None:
                if source_message_count:
                    raise ConcurrentSessionWriteError(
                        "canonical session disappeared while summarising"
                    )
                fresh = Session(key=session.key)
            else:
                # Direct disk loads intentionally skip archive hydration.
                # A commit candidate needs it: in particular, the display-log
                # watermark is advanced after the canonical rename and may not
                # yet be in that file.  Without reconciliation the source rows
                # are appended to the immutable archive a second time.
                self._reconcile_archive_identities(fresh)

            if len(fresh.messages) < source_message_count:
                raise ConcurrentSessionWriteError(
                    "canonical history became shorter while summarising"
                )
            actual = self.source_fingerprint(
                fresh.messages, source_message_count
            )
            if actual != source_fingerprint:
                raise ConcurrentSessionWriteError(
                    "canonical history changed while summarising; stale summary discarded"
                )
            if fence > 0:
                try:
                    previous_fence = int(
                        fresh.metadata.get("_compaction_fence", 0) or 0
                    )
                except (TypeError, ValueError):
                    previous_fence = 0
                if previous_fence >= fence:
                    raise ConcurrentSessionWriteError(
                        "compaction fence is stale; summary discarded"
                    )

            local_tail = list(session.messages[source_message_count:])
            merged = list(fresh.messages)
            known_ids = {
                str(message.get(EVENT_ID_KEY))
                for message in merged
                if message.get(EVENT_ID_KEY)
            }
            known_legacy = {
                message_fingerprint(message)
                for message in merged
                if not message.get(EVENT_ID_KEY)
            }
            for message in local_tail:
                event_id = str(message.get(EVENT_ID_KEY) or "")
                fingerprint = message_fingerprint(message)
                if event_id and event_id in known_ids:
                    continue
                if not event_id and fingerprint in known_legacy:
                    continue
                merged.append(message)
                if event_id:
                    known_ids.add(event_id)
                else:
                    known_legacy.add(fingerprint)

            session.messages = merged
            fresh_revision = self._revision(fresh.metadata)
            # No process advanced the canonical file: preserve metadata that
            # legitimately accompanied an unsaved local tail.  If the disk is
            # newer it is authoritative; only the event-sequence high-water
            # mark can be merged without double-counting usage totals.
            session.metadata = (
                local_metadata
                if fresh_revision == local_revision
                else dict(fresh.metadata)
            )
            try:
                session.metadata["_next_event_seq"] = max(
                    int(session.metadata.get("_next_event_seq", 1) or 1),
                    int(fresh.metadata.get("_next_event_seq", 1) or 1),
                )
            except (TypeError, ValueError):
                session.metadata["_next_event_seq"] = 1
            session.created_at = fresh.created_at
            session.updated_at = fresh.updated_at
            if fence > 0:
                session.metadata["_compaction_fence"] = fence
            self._cache[session.key] = session
            yield _CompactionCommitGuard(self)

    def _read_full_rows(self, key: str) -> list[dict[str, Any]]:
        with self._session_write_lock(key):
            return self._read_full_rows_unlocked(key)

    def _read_full_rows_unlocked(self, key: str) -> list[dict[str, Any]]:
        """Read valid append-only archive rows, skipping corrupt lines."""
        require_session_file(self._get_session_path(key), key)
        path = self._get_full_path(key)
        if not path.exists():
            return []
        rows: list[dict[str, Any]] = []
        try:
            with open(path, encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(row, dict):
                        rows.append(row)
        except Exception as e:  # pragma: no cover - disk best-effort
            logger.debug("Archive read failed for {}: {}", key, e)
        return rows

    def get_archive_snapshot(self, key: str) -> ArchiveSnapshot:
        return snapshot_from_rows(self._read_full_rows(key))

    def _append_archive_row(self, key: str, row: dict[str, Any]) -> None:
        with self._session_write_lock(key):
            self._append_archive_row_unlocked(key, row)

    def _append_archive_row_unlocked(self, key: str, row: dict[str, Any]) -> None:
        require_session_file(self._get_session_path(key), key)
        path = self._get_full_path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(row) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def _reconcile_archive_identities(self, session: "Session") -> None:
        """Hydrate old canonical rows from deterministic archive identities."""
        pending_boundary = str(
            session.metadata.get(_PENDING_CONTEXT_BOUNDARY_KEY) or ""
        )
        if pending_boundary:
            # Canonical summary swap won, then the process died before its
            # display seam landed.  The marker makes that tiny second phase
            # restart-safe; append_context_boundary is idempotent by id.
            if self.append_context_boundary(session, pending_boundary):
                session.metadata.pop(_PENDING_CONTEXT_BOUNDARY_KEY, None)
        pending_transaction = str(
            session.metadata.get("_pending_archive_transaction") or ""
        )
        if pending_transaction:
            rows = self._read_full_rows(session.key)
            if not transaction_is_committed(rows, pending_transaction):
                # The canonical swap carrying the new summary completed, but
                # the process died before the tiny archive commit marker was
                # appended. Finish the prepared transaction idempotently.
                self._append_archive_row(
                    session.key,
                    commit_record(
                        pending_transaction,
                        timestamp=datetime.now().isoformat(),
                    ),
                )
            session.metadata.pop("_pending_archive_transaction", None)
        snapshot = self.get_archive_snapshot(session.key)
        by_fingerprint: dict[str, list[Any]] = {}
        for event in snapshot.events:
            by_fingerprint.setdefault(
                message_fingerprint(event.message), []
            ).append(event)

        consumed: set[str] = set()
        next_sequence = snapshot.max_sequence + 1
        for message in session.messages:
            if message.get(EVENT_ID_KEY) and message.get(EVENT_SEQ_KEY):
                consumed.add(str(message[EVENT_ID_KEY]))
                continue
            candidates = by_fingerprint.get(message_fingerprint(message), [])
            matched = next(
                (event for event in candidates if event.event_id not in consumed),
                None,
            )
            if matched is not None:
                ensure_event_identity(
                    message,
                    sequence=matched.sequence,
                    event_id=matched.event_id,
                )
                message[ARCHIVE_STATE_KEY] = matched.state
                consumed.add(matched.event_id)
            else:
                ensure_event_identity(message, sequence=next_sequence)
                consumed.add(str(message[EVENT_ID_KEY]))
                next_sequence += 1

        session.metadata["_next_event_seq"] = max(
            int(session.metadata.get("_next_event_seq", 1) or 1),
            snapshot.max_sequence + 1,
            1 + max(
                (int(message.get(EVENT_SEQ_KEY) or 0) for message in session.messages),
                default=0,
            ),
        )
        if snapshot.events:
            # Pre-identity archives already contain the current working rows.
            # Without this migration watermark the next save would append a
            # duplicate copy merely because old metadata lacked the counter.
            session.metadata.setdefault("_full_log_count", len(session.messages))

        # One-time append-only migration for sessions compacted by an older
        # build: rows absent from the working context are represented by the
        # stored summary. Never rewrite the original archive.
        summary = session.metadata.get("last_compaction_summary")
        if not summary or not snapshot.events:
            return
        working_ids = {
            str(message.get(EVENT_ID_KEY))
            for message in session.messages
            if message.get(EVENT_ID_KEY)
        }
        missing_active = [
            event.event_id
            for event in snapshot.events
            if event.state in ("active", "internal_hidden")
            and event.event_id not in working_ids
        ]
        if missing_active:
            try:
                self._append_archive_row(
                    session.key,
                    transition_record(
                        missing_active,
                        "compacted",
                        timestamp=datetime.now().isoformat(),
                        reason="legacy_compaction_migration",
                    ),
                )
                snapshot = self.get_archive_snapshot(session.key)
            except Exception as e:  # pragma: no cover - disk best-effort
                logger.debug("Archive migration failed for {}: {}", session.key, e)

        compacted = [event for event in snapshot.events if event.state == "compacted"]
        descriptor = coverage_descriptor(compacted)
        session.metadata["last_compaction_coverage"] = descriptor
        for message in session.messages:
            if is_summary_message(message):
                message[ARCHIVE_SUMMARY_KEY] = True
                message["_display_hidden"] = True
                message[SUMMARY_COVERS_KEY] = descriptor
                break

    # -- Display transcript (append-only) -----------------------------------

    _FULL_WATERMARK_KEY = "_full_log_count"

    def flush_full(self, session: "Session", *, required: bool = False) -> None:
        with self._session_write_lock(session.key):
            self._flush_full_unlocked(session, required=required)

    def _flush_full_unlocked(
        self, session: "Session", *, required: bool = False, access_checked: bool = False,
    ) -> None:
        """Mirror any not-yet-persisted tail of ``session.messages`` into the
        append-only display log. Idempotent via a per-session watermark stored in
        metadata (which survives ``Session.clear()``). Best-effort: a failure
        here never blocks the canonical save.

        ``access_checked`` is for ``_save_unlocked``, which has already applied
        the (stricter) ownership checks for this write."""
        if not access_checked:
            require_session_file(self._get_session_path(session.key), session.key)
            require_session_access(session.key, session.metadata)
        session.ensure_event_identities()
        try:
            mark = int(session.metadata.get(self._FULL_WATERMARK_KEY, 0))
        except (TypeError, ValueError):
            mark = 0
        total = len(session.messages)
        if mark >= total:
            session.metadata[self._FULL_WATERMARK_KEY] = total
            return
        new = session.messages[mark:]
        try:
            path = self._get_full_path(session.key)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                for msg in new:
                    # Internal rows are archived too; display readers filter
                    # them. Omitting them here made the supposedly complete
                    # lineage unable to prove what the model actually saw.
                    f.write(json.dumps(msg) + "\n")
                f.flush()
                os.fsync(f.fileno())
            session.metadata[self._FULL_WATERMARK_KEY] = total
        except Exception as e:  # pragma: no cover - disk best-effort
            if required:
                raise
            logger.debug("Display-log flush failed for {}: {}", session.key, e)

    def append_context_boundary(
        self,
        session: "Session",
        compaction_id: str = "",
        *,
        required: bool = False,
    ) -> bool:
        """Record a compaction boundary in the display transcript.

        The relay writes this row into Firestore for its own clients; this is
        the same row for the transports that read history from disk instead —
        the direct gateway (desktop over a local/remote WS, iOS over the same).
        Without it those surfaces got a live notice that vanished on reload,
        so a reopened chat gave no hint that anything had been summarised.

        Carries the typed fields AND the legacy text, so a client that renders
        the divider by matching content is unchanged while new ones can read
        ``kind``. Best-effort: never blocks a commit.
        """
        row: dict[str, Any] = {
            "role": "assistant",
            "content": COMPACTION_BOUNDARY_CONTENT,
            "kind": "context_boundary",
            "boundaryKind": "compaction",
            "timestamp": datetime.now().isoformat(),
        }
        if compaction_id:
            row["compactionId"] = compaction_id
            if any(
                existing.get("kind") == "context_boundary"
                and existing.get("compactionId") == compaction_id
                for existing in self._read_full_rows(session.key)
            ):
                return True
        try:
            path = self._get_full_path(session.key)
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as f:
                f.write(json.dumps(row) + "\n")
                f.flush()
                os.fsync(f.fileno())
            return True
        except Exception as e:  # pragma: no cover - disk best-effort
            if required:
                raise
            logger.debug("Context boundary append failed for {}: {}", session.key, e)
            return False

    def prepare_context_boundary(
        self,
        session: "Session",
        compaction_id: str,
    ) -> None:
        """Make a post-swap display seam restart-recoverable."""
        if compaction_id:
            session.metadata[_PENDING_CONTEXT_BOUNDARY_KEY] = compaction_id

    def finalize_context_boundary(
        self,
        session: "Session",
        compaction_id: str,
    ) -> bool:
        """Append the seam idempotently and clear its recovery marker."""
        if not compaction_id:
            return True
        if not self.append_context_boundary(session, compaction_id):
            return False
        if session.metadata.get(_PENDING_CONTEXT_BOUNDARY_KEY) == compaction_id:
            session.metadata.pop(_PENDING_CONTEXT_BOUNDARY_KEY, None)
        return True

    def mark_full_synced(self, session: "Session") -> None:
        """Declare the current ``session.messages`` as already represented in the
        display log WITHOUT appending — used right after compaction rebuilds the
        context as ``[summary] + kept`` (the kept turns are already in the log and
        the summary must never appear in it). The next real message then appends
        correctly."""
        session.metadata[self._FULL_WATERMARK_KEY] = len(session.messages)

    def transition_archive_events(
        self,
        session: "Session",
        event_ids: list[str],
        state: ArchiveState,
        *,
        reason: str = "",
        compaction_id: str = "",
        transaction_id: str = "",
    ) -> None:
        """Append one durable state transition and update in-memory matches."""
        clean_ids = [event_id for event_id in dict.fromkeys(event_ids) if event_id]
        if not clean_ids:
            return
        self._append_archive_row(
            session.key,
            transition_record(
                clean_ids,
                state,
                timestamp=datetime.now().isoformat(),
                reason=reason,
                compaction_id=compaction_id,
                transaction_id=transaction_id,
            ),
        )
        wanted = set(clean_ids)
        for message in session.messages:
            if message.get(EVENT_ID_KEY) in wanted:
                message[ARCHIVE_STATE_KEY] = state

    def prepare_compaction_archive(
        self,
        session: "Session",
        kept_messages: list[dict[str, Any]],
        *,
        source_message_count: int,
        compaction_id: str,
    ) -> tuple[list[dict[str, Any] | None], dict[str, Any], str]:
        """Atomically describe which immutable events a new summary replaces."""
        session.ensure_event_identities()
        self.flush_full(session, required=True)
        source = session.messages[:source_message_count]
        kept_identities = match_kept_events(source, kept_messages)
        kept_ids = {
            str(identity.get(EVENT_ID_KEY))
            for identity in kept_identities
            if identity and identity.get(EVENT_ID_KEY)
        }
        compacted_ids = [
            str(message.get(EVENT_ID_KEY))
            for message in source
            if message.get(EVENT_ID_KEY)
            and str(message.get(EVENT_ID_KEY)) not in kept_ids
        ]
        transaction_id = f"ctx_{secrets.token_hex(12)}"
        self.transition_archive_events(
            session,
            compacted_ids,
            "compacted",
            reason="context_compaction",
            compaction_id=compaction_id,
            transaction_id=transaction_id,
        )
        # Prepared transitions are intentionally invisible until the
        # canonical working file carrying the summary has been swapped in.
        snapshot = self.get_archive_snapshot(session.key)
        newly_compacted = set(compacted_ids)
        compacted = [
            event
            for event in snapshot.events
            if event.state == "compacted" or event.event_id in newly_compacted
        ]
        descriptor = coverage_descriptor(compacted)
        session.metadata["last_compaction_coverage"] = descriptor
        return kept_identities, descriptor, transaction_id

    def append_compaction_summary(
        self,
        session: "Session",
        summary_message: dict[str, Any],
    ) -> None:
        """Archive the derived summary without exposing it in chat history."""
        self._append_archive_row(session.key, summary_message)

    def finalize_compaction_archive(
        self,
        session: "Session",
        transaction_id: str,
    ) -> None:
        """Commit a prepared archive transition after canonical swap succeeds."""
        rows = self._read_full_rows(session.key)
        if not transaction_is_committed(rows, transaction_id):
            self._append_archive_row(
                session.key,
                commit_record(
                    transaction_id,
                    timestamp=datetime.now().isoformat(),
                ),
            )
        session.metadata.pop("_pending_archive_transaction", None)

    def context_coverage(self, session: "Session") -> ContextCoverageManifest:
        return build_coverage_manifest(
            self.get_archive_snapshot(session.key),
            session.messages,
            session.metadata.get("last_compaction_coverage"),
        )

    def _withdraw_removed_active_events(self, session: "Session") -> None:
        """Record undo/reset removals without deleting immutable archive rows."""
        snapshot = self.get_archive_snapshot(session.key)
        if not snapshot.events:
            return
        working_ids = {
            str(message.get(EVENT_ID_KEY))
            for message in session.messages
            if message.get(EVENT_ID_KEY)
        }
        removed = [
            event.event_id
            for event in snapshot.events
            if event.state in ("active", "internal_hidden")
            and event.event_id not in working_ids
        ]
        if removed:
            self.transition_archive_events(
                session,
                removed,
                "withdrawn",
                reason="removed_from_working_context",
            )

    def get_full_messages(self, key: str) -> list[dict[str, Any]]:
        with self._session_write_lock(key):
            return self._get_full_messages_unlocked(key)

    def _get_full_messages_unlocked(self, key: str) -> list[dict[str, Any]]:
        """The full display transcript for a session — every real message, in
        order, unaffected by compaction. Falls back to the live (possibly
        compacted) ``session.messages`` for sessions that predate the display log
        (their early history is already gone and unrecoverable)."""
        require_session_file(self._get_session_path(key), key)
        # Voice transcripts never undergo agent compaction. Their canonical
        # rows reconcile provider corrections in place; the append-only agent
        # archive must not resurrect the earlier spelling or playback state.
        canonical = self._load(key) if key.startswith("desktop:voice:") else None
        if canonical is not None and canonical.metadata.get("kind") == "voice":
            return [m for m in canonical.messages if not m.get("_display_hidden")]
        path = self._get_full_path(key)
        if path.exists():
            out: list[dict[str, Any]] = []
            try:
                rows = self._read_full_rows(key)
                state_by_id = self.get_archive_snapshot(key).by_id
                occurrences: dict[str, int] = {}
                for d in rows:
                    if d.get("_type") in (
                        "metadata", ARCHIVE_TRANSITION_TYPE, ARCHIVE_COMMIT_TYPE,
                    ):
                        continue
                    if is_context_boundary(d):
                        out.append(d)
                        continue
                    fingerprint = message_fingerprint(d)
                    occurrence = occurrences.get(fingerprint, 0)
                    occurrences[fingerprint] = occurrence + 1
                    event_id = str(
                        d.get(EVENT_ID_KEY) or legacy_event_id(d, occurrence)
                    )
                    event = state_by_id.get(event_id)
                    state = event.state if event else d.get(ARCHIVE_STATE_KEY)
                    if (
                        d.get("_display_hidden")
                        or d.get(ARCHIVE_SUMMARY_KEY)
                        or state in ("withdrawn", "internal_hidden")
                    ):
                        continue
                    out.append(d)
                if rows:
                    return out
            except Exception as e:  # pragma: no cover
                logger.debug("Display-log read failed for {}: {}", key, e)
        # Fallback for sessions predating the display log: the canonical file's
        # own rows, internal triggers filtered the same way flush_full does.
        # Each keeps the id it was saved with, else one from its content: a
        # row loaded with none gets a new random one each time, so a page's
        # cursor or a reaction on it would not find it after a restart.
        path = self._get_session_path(key)
        try:
            rows = []
            occurrences: dict[str, int] = {}
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    if not line.strip():
                        continue
                    d = json.loads(line)
                    if not isinstance(d, dict) or d.get("_type") in (
                        "metadata", ARCHIVE_TRANSITION_TYPE, ARCHIVE_COMMIT_TYPE,
                    ):
                        continue
                    fingerprint = message_fingerprint(d)
                    occurrence = occurrences.get(fingerprint, 0)
                    occurrences[fingerprint] = occurrence + 1
                    if not d.get(EVENT_ID_KEY):
                        d[EVENT_ID_KEY] = legacy_event_id(d, occurrence)
                    if not d.get("_display_hidden"):
                        rows.append(d)
            return rows
        except (OSError, ValueError):
            return [
                m for m in self.get_or_create(key).messages
                if not m.get("_display_hidden")
            ]

    def reserve_voice_work(self, key: str) -> None:
        """Establish a task owner through the authenticated dispatcher only.

        This is deliberately absent from the public session API. Both the
        canonical owner check and first write share the normal session lock.
        Repeated reservations do not rewrite history or adopt existing data.
        """
        import re

        from flowly.live_voice.authority import (
            HOST_OWNER,
            current_request_owner,
            request_owner_scope,
        )

        if not isinstance(key, str) or not re.fullmatch(r'desktop:voice-work:[A-Za-z0-9_.:-]{1,128}', key):
            raise SessionAccessError()
        owner = current_request_owner() or HOST_OWNER
        with self._session_write_lock(key), request_owner_scope(owner):
            canonical = require_session_file(self._get_session_path(key), key, allow_missing_work=True)
            if canonical is not None:
                return
            session = Session(key=key, metadata={'voiceOwner': owner_metadata(owner)})
            self._save_unlocked(session, _reserve_work=True)
            self._cache.pop(key, None)

    def peek(self, key: str) -> Session | None:
        """The session if it exists, without creating it: for readers that
        must not leave an empty session behind (memory evidence lookups)."""
        cached = self._cache.get(key)
        if cached is not None:
            require_session_access(key, cached.metadata)
            return cached
        return self._load(key)

    def get_or_create(self, key: str) -> Session:
        with self._session_write_lock(key):
            return self._get_or_create_unlocked(key)

    def _get_or_create_unlocked(self, key: str) -> Session:
        """
        Get an existing session or create a new one.

        Args:
            key: Session key (usually channel:chat_id).

        Returns:
            The session.
        """
        require_session_file(self._get_session_path(key), key)
        # Check cache (and move to end for LRU)
        if key in self._cache:
            require_session_access(key, self._cache[key].metadata)
            self._cache.move_to_end(key)
            return self._cache[key]

        # Try to load from disk
        session = self._load(key)
        if session is None:
            session = Session(key=key)
            from flowly.live_voice.authority import current_request_owner

            owner = current_request_owner()
            if owner is not None and is_owned_session(key, session.metadata):
                session.metadata['voiceOwner'] = owner_metadata(owner)
        self._reconcile_archive_identities(session)

        # Add to cache with LRU eviction
        self._cache[key] = session
        if len(self._cache) > _MAX_CACHED_SESSIONS:
            self._cache.popitem(last=False)  # Remove oldest

        return session

    def _load(self, key: str) -> Session | None:
        with self._session_write_lock(key):
            return self._load_unlocked(key)

    def _load_unlocked(self, key: str) -> Session | None:
        """Load a session from disk with robust error handling."""
        path = self._get_session_path(key)
        require_session_file(path, key)

        if not path.exists():
            return None

        try:
            messages = []
            metadata = {}
            created_at = None
            corrupt_lines = 0

            with open(path, encoding="utf-8") as f:
                for line_num, line in enumerate(f, 1):
                    line = line.strip()
                    if not line:
                        continue

                    try:
                        data = json.loads(line)
                    except json.JSONDecodeError:
                        corrupt_lines += 1
                        if corrupt_lines <= 3:
                            logger.warning(f"Skipped corrupt line {line_num} in session {key}")
                        if corrupt_lines > 50:
                            logger.error(f"Too many corrupt lines in session {key}, aborting load")
                            return None
                        continue

                    if data.get("_type") == "metadata":
                        metadata = data.get("metadata", {})
                        created_at_str = data.get("created_at")
                        if created_at_str:
                            try:
                                created_at = datetime.fromisoformat(created_at_str)
                            except (ValueError, TypeError):
                                pass
                    else:
                        messages.append(data)

            if corrupt_lines:
                logger.warning(f"Session {key}: loaded with {corrupt_lines} corrupt line(s) skipped")

            return Session(
                key=key,
                messages=messages,
                created_at=created_at or datetime.now(),
                metadata=metadata
            )
        except Exception as e:
            logger.warning(f"Failed to load session {key}: {e}")
            return None

    def evict(self, key: str) -> None:
        """Drop a session from the in-memory cache (the disk is untouched)."""
        self._cache.pop(key, None)

    def read(self, key: str) -> Session | None:
        """Read one canonical snapshot without creating or caching a session."""
        with self._session_write_lock(key):
            return self._load(key)

    def mutate(self, key: str, operation: Callable[[Session], Any]) -> Any:
        """Apply a synchronous metadata/transcript mutation under the file lock.

        Load a fresh object so a failed operation or save cannot contaminate
        the agent's cached session. The callback must not run an agent turn.
        """
        with self._session_write_lock(key):
            session = self._load(key) or Session(key=key)
            result = operation(session)
            self._save_unlocked(session)
            self._cache[key] = session
            return result

    def save(self, session: Session, extra_messages: list[dict[str, Any]] | None = None) -> None:
        """Compare-and-swap the canonical session under its process lock."""
        with self._session_write_lock(session.key):
            self._save_unlocked(session, extra_messages=extra_messages)

    def _save_unlocked(
        self,
        session: Session,
        extra_messages: list[dict[str, Any]] | None = None,
        *,
        _reserve_work: bool = False,
    ) -> None:
        """Save a session to disk atomically.

        ``extra_messages`` are written to the jsonl AFTER ``session.messages``
        but are NOT part of the in-memory session. This lets a turn persist a
        *pending* user message at turn start — so poll-based clients (the
        direct-gateway inbox) and mid-turn re-entries see it before the
        canonical full-turn save — without polluting the history the agent
        builds its prompt from (the user prompt is added separately by the
        loop). The final ``save(session)`` at turn end omits the extra and
        rewrites the file canonically.
        """
        from flowly.live_voice.authority import current_request_owner

        canonical = require_session_file(self._get_session_path(session.key), session.key,
                                         allow_missing_work=_reserve_work)
        owner = current_request_owner()
        if owner is not None:
            if canonical is not None and (is_owned_session(session.key, canonical) or is_owned_session(session.key, session.metadata)):
                if canonical.get('voiceOwner', {'kind': 'host'}) != session.metadata.get('voiceOwner', {'kind': 'host'}):
                    raise SessionAccessError()
            if canonical is None and is_owned_session(session.key, session.metadata) and 'voiceOwner' not in session.metadata:
                session.metadata['voiceOwner'] = owner_metadata(owner)
            require_session_access(session.key, session.metadata)
        expected_revision = self._revision(session.metadata)
        current_revision = self._disk_revision_unlocked(session.key)
        if current_revision != expected_revision:
            raise ConcurrentSessionWriteError(
                f"stale session revision for {session.key}: expected "
                f"{expected_revision}, canonical is {current_revision}"
            )

        session.ensure_event_identities()
        # Its last words, for its row in a list (sessions.list reads the header alone).
        from flowly.session.preview import last_message_preview

        preview = last_message_preview([*session.messages, *(extra_messages or [])])
        if preview:
            session.metadata["last_message"] = preview
        else:
            session.metadata.pop("last_message", None)
        if not session.metadata.get("_pending_archive_transaction") and not (_reserve_work and canonical is None):
            self._withdraw_removed_active_events(session)
        path = self._get_session_path(session.key)
        path.parent.mkdir(parents=True, exist_ok=True)

        # Mirror the new tail into the append-only display transcript BEFORE the
        # canonical write, so the advanced watermark is persisted with it.
        # Flushing afterwards advanced it only in memory: any fresh load (a
        # restart, ``mutate``, another manager) saw the stale count and appended
        # the previous save's rows to the display log a second time.
        self._flush_full_unlocked(session, access_checked=True)

        # Write to temp file first, then atomic rename
        tmp_path = path.with_suffix(f".tmp.{secrets.token_hex(4)}")
        had_revision = "_session_revision" in session.metadata
        previous_revision = session.metadata.get("_session_revision")
        session.metadata["_session_revision"] = current_revision + 1
        try:
            with open(tmp_path, "w", encoding="utf-8", newline="\n") as f:
                # Write metadata first
                metadata_line = {
                    "_type": "metadata",
                    "session_key": session.key,
                    "created_at": session.created_at.isoformat(),
                    "updated_at": session.updated_at.isoformat(),
                    "metadata": session.metadata
                }
                f.write(json.dumps(metadata_line) + "\n")

                # Write messages
                for msg in session.messages:
                    f.write(json.dumps(msg) + "\n")

                # Pending (not-yet-in-history) messages — disk only.
                for msg in (extra_messages or []):
                    f.write(json.dumps(msg) + "\n")

                # The rename is only a durable transaction boundary when the
                # file contents reach storage before the directory entry is
                # swapped.  Without this, power loss can leave a zero-length
                # canonical file despite a successful return from save().
                f.flush()
                os.fsync(f.fileno())

            # Atomic rename (POSIX guarantees this is atomic on same filesystem).
            # On Windows a program outside Flowly holding the file open for a
            # moment (an antivirus scan) is waited for, not a failed turn.
            replace_file(str(tmp_path), str(path))
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                # Some filesystems do not support directory fsync.  The file
                # itself is still flushed and the rename remains atomic.
                pass
        except Exception:
            if had_revision:
                session.metadata["_session_revision"] = previous_revision
            else:
                session.metadata.pop("_session_revision", None)
            # Clean up temp file on failure
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise

        # Update cache
        self._cache[session.key] = session
        if session.key in self._cache:
            self._cache.move_to_end(session.key)

        # Update search index (best-effort, never blocks save)
        if self._indexer is not None:
            try:
                index_archive = getattr(self._indexer, "index_archive", None)
                if callable(index_archive):
                    index_archive(session.key, self._read_full_rows(session.key))
                else:
                    self._indexer.index_session(session.key, session.messages)
            except Exception as e:
                logger.debug("Session index update failed: {}", e)

    def delete(self, key: str) -> bool:
        """Delete a session, its display transcript, and derived index rows.

        Args:
            key: Session key.

        Returns:
            True if deleted, False if not found.

        The same inter-process lock used by saves makes deletion a transaction
        boundary: an already-running stale writer cannot pass its revision
        check and recreate the conversation after this method returns.
        """

        from flowly.agent_home import AgentHomeError, is_agent_home
        if is_agent_home(key):
            raise AgentHomeError("PERSISTENT_CONVERSATION", "Keep this agent's conversation. Compact its context instead of deleting it.")
        with self._session_write_lock(key):
            require_session_file(self._get_session_path(key), key)
            # Creation takes this same lease before persisting an external key.
            # Withdraw authority first: a failed durable write must abort deletion,
            # and recreating this session key must never revive its old credentials.
            access_path = self.sessions_dir.parent / "mcp-access.json"
            if access_path.exists():
                from flowly.mcp.external_access import ExternalAccessStore

                ExternalAccessStore(access_path).revoke_session(key)
            self._cache.pop(key, None)
            from flowly.session.cards import forget_cards
            from flowly.session.reactions import forget_reactions

            forget_reactions(self, key)
            forget_cards(self, key)
            canonical = self._get_session_path(key)
            display = self._get_full_path(key)
            existed = canonical.exists() or display.exists()
            canonical.unlink(missing_ok=True)
            display.unlink(missing_ok=True)

            if self._indexer is not None:
                try:
                    self._indexer.delete_session(key)
                except Exception as exc:
                    # The index is rebuildable derived state.  A cleanup error
                    # must not resurrect or fail deletion of canonical data.
                    logger.debug("Session index cleanup failed for {}: {}", key, exc)
            return existed

    def delete_archive(self, key: str) -> bool:
        """Delete only the append-only display transcript for a live session.

        The canonical session remains available for metadata-only ownership
        links such as work chats. Callers must scrub its messages first.
        """
        with self._session_write_lock(key):
            canonical = require_session_file(self._get_session_path(key), key)
            require_session_access(key, canonical)
            display = self._get_full_path(key)
            existed = display.exists()
            display.unlink(missing_ok=True)
            if self._indexer is not None:
                try:
                    self._indexer.delete_session(key)
                except Exception as exc:
                    logger.debug("Session index cleanup failed for {}: {}", key, exc)
            return existed

    def list_sessions(self) -> list[dict[str, Any]]:
        """
        List all sessions.

        Returns:
            List of session info dicts.
        """
        from flowly.session.keys import session_key_from_header

        sessions = []

        for path in iter_session_files(self.sessions_dir):
            try:
                # Read just the metadata line
                with open(path, encoding="utf-8") as f:
                    first_line = f.readline().strip()
                    if first_line:
                        data = json.loads(first_line)
                        if data.get("_type") == "metadata":
                            key = session_key_from_header(path, data)
                            if not session_visible(key, data.get('metadata')):
                                continue
                            sessions.append({
                                "key": key,
                                "created_at": data.get("created_at"),
                                "updated_at": data.get("updated_at"),
                                # Auto-generated descriptive title (see
                                # flowly/session/title.py); None until the first
                                # exchange is titled. Clients fall back to the
                                # key suffix when absent.
                                "title": (data.get("metadata") or {}).get("title"),
                                **({
                                    "kind": "voice",
                                    "voiceConversationId": (data.get("metadata") or {}).get("voiceConversationId"),
                                    "voiceProfile": ((data.get("metadata") or {}).get("voice") or {}).get("profile"),
                                    "voiceBotId": ((data.get("metadata") or {}).get("voice") or {}).get("botId"),
                                    "voiceOwner": (data.get("metadata") or {}).get("voiceOwner", {"kind": "host"}),
                                    "voiceChatSessionKey": ((data.get("metadata") or {}).get("voice") or {}).get("chatSessionKey"),
                                } if (data.get("metadata") or {}).get("kind") == "voice" else {}),
                                "last_assistant_run_id": (
                                    data.get("metadata") or {}
                                ).get("last_assistant_run_id"),
                                "last_assistant_at": (
                                    data.get("metadata") or {}
                                ).get("last_assistant_at"),
                                "path": str(path)
                            })
            except Exception:
                continue

        return sorted(sessions, key=lambda x: x.get("updated_at", ""), reverse=True)
