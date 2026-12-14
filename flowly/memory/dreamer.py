"""MemoryDreamerService — cross-session memory consolidation.

This is the "dreaming" engine: a background pass that reads conversation deltas
across sessions, extracts candidate memories, reconciles them against what is
already known, and commits the survivors through the governance status machine.

Distinct from per-turn self-review (``loop._maybe_spawn_review``), which is a
fast single-session capture. The dreamer is single-writer, watermarked, and
consolidates *across* sessions on idle/daily/manual triggers.

Design for testability: the engine is deterministic and dependency-injected.
The two seams that touch the live system are *protocols*:

* ``DeltaSource`` — yields new messages since a watermark (live adapter reads
  the session-index sqlite; tests use an in-memory fake).
* ``Extractor`` — turns a message delta into ``Candidate``s. The live adapter
  spawns a **tool-less** structured-output subagent (it returns data, it does
  not write memory itself — the engine owns all writes, so the extractor needs
  no message/exec/skill_manage/write_file/cron/memory tools at all). Tests use a
  ``FakeExtractor``.

Safety invariants enforced here (not delegated):
* exactly one dreamer runs at a time (advisory lock in ``memory_meta``);
* a partial run is resumable — the watermark only advances after commit;
* injection-flagged candidates are rejected, never activated;
* every candidate passes the admission gate (``flowly/memory/gate.py``): it
  must quote the owner, must not be about the agent itself, must be lasting,
  and must not be something the owner already rejected. Only what the owner
  stated as standing activates; inferred and sensitive items wait for review.
"""

from __future__ import annotations

import json
import sqlite3
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Callable, Optional, Protocol, Sequence

from loguru import logger

from flowly.memory.gate import tier_for as _tier_for
from flowly.memory.governance import (
    ACTOR_DREAMER,
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_NEEDS_REVIEW,
    STATUS_REJECTED,
    STATUS_SUPERSEDED,
    GovernanceStore,
    MemoryItem,
)

_WATERMARK_KEY = "dreamer_watermark"
#: memory_meta key: the running agent's tool names, as it last gave them. A
#: pass started from the app or the CLI has no agent to ask.
_TOOL_NAMES_KEY = "agent_tool_names"
#: memory_meta: the part extraction keeps failing on, as JSON
#: ``{"first_id", "last_id", "count", "since"}``.
_STUCK_KEY = "dreamer_stuck_part"
#: memory_meta key: message ranges a pass could not read and moved past, as
#: JSON ``[{"first", "last", "count", "tries", "next"}]``. They are read again
#: on a later day; none is ever dropped from the list unread.
_SKIPPED_KEY = "dreamer_unread_parts"
SKIPPED_RETRY_SECONDS = 24 * 3600
SKIPPED_MAX_TRIES = 6
#: A part is passed only after this many failed passes AND this long: a
#: provider that is down for an afternoon must not cost any messages.
STUCK_TRIES = 3
STUCK_SECONDS = 6 * 3600
_LOCK_KEY = "dreamer_lock"


class ExtractionError(Exception):
    """Extractor infrastructure failure (LLM bridge error / empty after retries),
    as opposed to a successful extraction that genuinely found nothing. The
    engine leaves the watermark unadvanced on this so the delta is retried."""

# Default commit thresholds (overridable from config in the live wiring).
DEFAULT_AUTO_FLOOR = 0.80
DEFAULT_REVIEW_FLOOR = 0.55

# An advisory lock older than this (seconds) is considered stale (crashed run)
# and may be taken over.
_LOCK_STALE_SECONDS = 1800.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def read_user_profile(workspace) -> str:
    """Read USER.md (the user's curated profile) from a workspace dir. Returns
    '' if it's missing or unreadable. Used to give the dreamer's extractor the
    profile as dedup context so it doesn't re-propose facts already on file."""
    try:
        from pathlib import Path

        path = Path(workspace) / "USER.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""
    except Exception:
        return ""


# --------------------------------------------------------------------------
# Data contracts
# --------------------------------------------------------------------------


@dataclass
class MessageRow:
    id: int
    session_key: str
    role: str
    content: str
    timestamp: float
    #: "voice": a user row the voice assistant wrote in a call. Never the
    #: owner's words, so never evidence for a memory.
    origin: str = ""

    @property
    def is_owner(self) -> bool:
        """The owner's own words (flowly.session.origin): not a voice note,
        a runtime report or trigger, or a group member's line."""
        from flowly.session.origin import is_owner_row

        return is_owner_row({"role": (self.role or "").strip().lower(), "content": self.content,
                             "origin": self.origin})


@dataclass
class Candidate:
    """A proposed memory, as produced by an Extractor. ``confidence`` is the raw
    extractor signal; when the service runs with ``calibrate=True`` it is
    recomputed from signals (see flowly/memory/calibration.py)."""
    kind: str
    text: str
    normalized_key: str = ""
    ref_kind: str = "inline"
    ref_id: Optional[str] = None
    privacy_level: str = "normal"
    confidence: float = 0.0
    source_session: str = ""
    source_message_ids: list[str] = field(default_factory=list)
    # Calibration signal: did the user state this explicitly (vs agent inferred)?
    is_explicit: bool = False
    # Adapter-specific provenance for review UIs (e.g. imported from ChatGPT).
    metadata: dict[str, Any] = field(default_factory=dict)
    # Admission-gate inputs (flowly/memory/gate.py).
    owner_quote: str = ""
    owner_message_id: str = ""
    stated: str = ""            # "standing" | "inferred"
    durability: str = "lasting"  # "lasting" | "season" | "day" | "never"
    scope: str = "owner"        # "owner" | "agent"
    tier: str = "log"           # "profile" | "log"
    about: str = "owner"        # "owner" | "agent" | "task"
    from_agent: bool = False    # the owner only went along with the agent's suggestion
    asked: bool = False         # the owner asked for it to be remembered
    valid_until: str = ""       # YYYY-MM-DD: the last day it holds


@dataclass
class DreamResult:
    ran: bool
    processed_messages: int = 0
    candidates: int = 0
    activated: int = 0
    needs_review: int = 0
    rejected: int = 0
    duplicates: int = 0
    conflicts: int = 0
    superseded: int = 0
    dropped: int = 0
    watermark: int = 0
    reason: str = ""


class DeltaSource(Protocol):
    def read_since(self, watermark_id: int, limit: int) -> Sequence[MessageRow]: ...


class Extractor(Protocol):
    def extract(
        self, delta: Sequence[MessageRow], known: Sequence[MemoryItem] = ()
    ) -> Sequence[Candidate]: ...


# --------------------------------------------------------------------------
# Live adapter: read message deltas from the session index sqlite (read-only)
# --------------------------------------------------------------------------


# Session-key prefixes the dreamer must NOT learn from: the agent's own
# autonomous/background runs. Their transcripts are machine-generated (heartbeat
# ticks, cron jobs, subagent tasks, system announces, the agent's daily review
# of its goals) — mining them as "user
# memory" is exactly how the dreamer ends up "proposing memories with no
# conversation" and treating its own tool output as user facts. Only genuine
# user-channel conversation should feed memory extraction.
_AUTOMATION_PREFIXES = (
    "heartbeat:", "cron:", "subagent:", "system:", "agenda:",
    # A flowlet's own model calls (photo captures, generated screens) are the
    # app talking to the agent, not the owner.
    "flowlet:", "flowlet_vision:",
)

# The SQL clause form (one NOT LIKE per prefix) plus a guard against the stale
# ``<key>.full`` display-mirror twins that older indexes still hold.
_DELTA_EXCLUDE_SQL = (
    " AND " + " AND ".join(f"session_key NOT LIKE '{p}%'" for p in _AUTOMATION_PREFIXES)
    + " AND session_key NOT LIKE '%.full'"
)


def is_automation_session(session_key: str) -> bool:
    """True for background/agent-generated sessions the dreamer must skip."""
    key = session_key or ""
    return key.endswith(".full") or any(key.startswith(p) for p in _AUTOMATION_PREFIXES)


class SessionIndexDeltaSource:
    """Reads new user-conversation messages from ``session_index.sqlite``
    without mutating it. Automation/background sessions are filtered in SQL so
    the ``limit`` applies to real user messages, not to noise the filter would
    otherwise discard after the fact."""

    def __init__(self, db_path: str):
        self.db_path = db_path

    def read_since(self, watermark_id: int, limit: int) -> list[MessageRow]:
        query = ("SELECT id, session_key, role, content, timestamp, {origin} FROM messages "
                 "WHERE id > ?" + _DELTA_EXCLUDE_SQL + " ORDER BY id ASC LIMIT ?")
        try:
            conn = sqlite3.connect(str(self.db_path), timeout=5)
            try:
                try:
                    rows = conn.execute(query.format(origin="origin"),
                                        (watermark_id, limit)).fetchall()
                except sqlite3.OperationalError as exc:
                    # An index the gateway has not opened since the column was
                    # added: no row there is marked, read them as before.
                    if "origin" not in str(exc):
                        raise
                    rows = conn.execute(query.format(origin="NULL"),
                                        (watermark_id, limit)).fetchall()
            finally:
                conn.close()
        except sqlite3.Error as exc:
            logger.warning(f"[dreamer] delta read failed: {exc}")
            return []
        return [
            MessageRow(id=r[0], session_key=r[1], role=r[2], content=r[3], timestamp=r[4],
                       origin=r[5] or "")
            for r in rows
        ]


# --------------------------------------------------------------------------
# Engine
# --------------------------------------------------------------------------


def remember_tool_names(gov: Any, names: Sequence[str]) -> list[str]:
    """Keep the agent's tool names in the store (written only when they
    change) and return them."""
    names = sorted({str(n) for n in names or () if n})
    try:
        packed = json.dumps(names)
        if names and gov.get_meta(_TOOL_NAMES_KEY) != packed:
            gov.set_meta(_TOOL_NAMES_KEY, packed)
    except Exception:  # noqa: BLE001 — the names still serve this pass
        pass
    return names


def known_tool_names(gov: Any) -> list[str]:
    """The tool names the agent last gave, for a pass that runs without it."""
    try:
        names = json.loads(gov.get_meta(_TOOL_NAMES_KEY) or "[]")
    except (TypeError, ValueError):
        return []
    return [str(n) for n in names] if isinstance(names, list) else []


def _default_injection_check(text: str) -> bool:
    """True if the text looks like a prompt-injection attempt.

    Does NOT swallow errors: if the scanner is unavailable the exception
    propagates so the caller can fail closed (route to review) rather than
    treating unscanned content as clean."""
    from flowly.agent.tools.content_guard import strip_invisible
    from flowly.cron.guard import scan_context_file
    # A joiner inside a family emoji is not an attack (the stored text loses it).
    return scan_context_file(strip_invisible(text), "memory-candidate") is not None


def _normalize_text(text: str) -> str:
    return " ".join(text.split()).lower()


class MemoryDreamerService:
    def __init__(
        self,
        gov: GovernanceStore,
        delta_source: DeltaSource,
        extractor: Extractor,
        *,
        auto_floor: float = DEFAULT_AUTO_FLOOR,
        review_floor: float = DEFAULT_REVIEW_FLOOR,
        injection_check: Callable[[str], bool] = _default_injection_check,
        on_committed: Optional[Callable[[], None]] = None,
        lock_owner: str = "dreamer",
        calibrate: bool = False,
        calibration_weights=None,
        kg_mirror=None,
        profile_fn: Optional[Callable[[], str]] = None,
        tool_names_fn: Optional[Callable[[], Sequence[str]]] = None,
    ):
        self.gov = gov
        self.delta_source = delta_source
        self.extractor = extractor
        self.auto_floor = auto_floor
        self.review_floor = review_floor
        self.injection_check = injection_check
        # Returns the user's curated profile text (USER.md). Injected into the
        # extractor as dedup context so the dreamer doesn't re-propose facts the
        # profile already records (e.g. the user's name). None → no profile.
        self.profile_fn = profile_fn
        # Called after a successful commit pass (e.g. regenerate MEMORY.md).
        self.on_committed = on_committed
        self.lock_owner = lock_owner
        # Calibration is opt-in: when on, candidate confidence is recomputed from
        # signals (explicit/repeat/recency/conflict) rather than trusting the
        # extractor's raw number.
        self.calibrate = calibrate
        self.calibration_weights = calibration_weights
        # Optional KG mirror: when a kg_triple-backed item is superseded, the
        # underlying triple is temporally closed. None → no mirroring.
        self.kg_mirror = kg_mirror
        # The agent's tool names, so the gate can tell a statement about the
        # agent's own tools from one about the owner.
        self.tool_names_fn = tool_names_fn

    # -- locking ------------------------------------------------------------

    def _try_acquire_lock(self) -> bool:
        take = getattr(self.gov, "acquire_lock", None)
        if callable(take):  # one transaction: two processes cannot both take it
            return bool(take(_LOCK_KEY, self.lock_owner, _LOCK_STALE_SECONDS))
        existing = self.gov.get_meta(_LOCK_KEY)
        if existing:
            try:
                _owner, ts = existing.rsplit("@", 1)
                age = (_now() - datetime.fromisoformat(ts)).total_seconds()
            except (ValueError, TypeError):
                age = _LOCK_STALE_SECONDS + 1  # malformed → treat as stale
            if age < _LOCK_STALE_SECONDS:
                return False  # someone else holds a fresh lock
            logger.warning(f"[dreamer] taking over stale lock (age={age:.0f}s)")
        self.gov.set_meta(_LOCK_KEY, f"{self.lock_owner}@{_now().isoformat()}")
        return True

    def _release_lock(self) -> None:
        self.gov.set_meta(_LOCK_KEY, "")

    # -- watermark ----------------------------------------------------------

    def _watermark(self) -> int:
        raw = self.gov.get_meta(_WATERMARK_KEY, "0")
        try:
            return int(raw or "0")
        except (ValueError, TypeError):
            return 0

    # -- known memory (reconciliation context) ------------------------------

    def _known_memory(self, *, limit: int = 80) -> list[MemoryItem]:
        """The existing active + queued memory the extractor reconciles against,
        so it dedups against what's already known and reuses an existing key when
        the conversation corrects a stored fact (which lets _resolve_conflict
        supersede the old item instead of leaving a contradicting duplicate).

        Most-recently-updated first, capped — a forensic/grounding aid, not
        load-bearing; on any error we degrade to "no context" (the prior behavior)
        rather than failing the run."""
        try:
            items = self.gov.list_items(status=STATUS_ACTIVE) + self.gov.list_items(
                status=STATUS_NEEDS_REVIEW
            )
            rejected = [item for item, _at in self.gov.owner_rejected_items()]
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dreamer] known-memory snapshot failed: {exc}")
            return []
        items.sort(key=lambda i: i.updated_at or "", reverse=True)
        rejected.sort(key=lambda i: i.updated_at or "", reverse=True)
        # Rejections ride along (marked by status) so the extractor does not
        # propose them again; the gate also blocks them in code.
        keep_rejected = min(len(rejected), max(10, limit // 4))
        return items[: limit - keep_rejected] + rejected[:keep_rejected]

    def _read_profile(self) -> str:
        """The user's curated profile (USER.md) as extra dedup context. Degrades
        to empty on any error rather than failing the run."""
        if self.profile_fn is None:
            return ""
        try:
            return self.profile_fn() or ""
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[dreamer] profile read failed: {exc}")
            return ""

    # -- main pass ----------------------------------------------------------

    def run(self, *, max_messages: int = 500) -> DreamResult:
        """Run one consolidation pass. Idempotent and crash-resumable: the
        watermark only advances after a successful commit pass."""
        if not self._try_acquire_lock():
            return DreamResult(ran=False, reason="locked")
        try:
            return self._run_inner(max_messages=max_messages)
        finally:
            self._release_lock()

    def commit_candidates(
        self,
        candidates: Sequence[Candidate],
        *,
        processed_messages: int = 0,
        reason: str = "",
        owner_messages: Sequence[Any] = (),
        origin: str = "import",
    ) -> DreamResult:
        """Commit already-extracted candidates through the same governance
        machine as a normal dreamer pass, without reading or advancing the
        session watermark.

        External importers use this to reuse injection scanning, duplicate
        handling, conflict arbitration, audit writes, and summary refresh while
        keeping the live session-index watermark untouched.
        """
        if not self._try_acquire_lock():
            return DreamResult(ran=False, reason="locked")
        try:
            res = DreamResult(
                ran=True,
                processed_messages=processed_messages,
                candidates=len(candidates),
                watermark=self._watermark(),
                reason=reason,
            )
            ctx = self._gate_context(owner_messages)
            for cand in candidates:
                self._commit_candidate(cand, res, ctx=ctx, origin=origin)

            if self.on_committed is not None:
                try:
                    self.on_committed()
                except Exception as exc:  # never let summary regen break a run
                    logger.warning(f"[dreamer] on_committed hook failed: {exc}")
            return res
        finally:
            self._release_lock()

    _clock = staticmethod(time.time)

    def _stuck_on(self, part: Sequence[MessageRow]) -> bool:
        """Count a failure of this part; True once it has failed often and
        long enough to be passed."""
        first, last, now = part[0].id, max(m.id for m in part), self._clock()
        try:
            state = json.loads(self.gov.get_meta(_STUCK_KEY) or "{}")
        except (TypeError, ValueError):
            state = {}
        if state.get("first_id") != first:
            state = {"first_id": first, "last_id": last, "count": 0, "since": now}
        state["count"] = int(state.get("count", 0)) + 1
        state["last_id"] = last
        if state["count"] >= STUCK_TRIES and now - float(state.get("since", now)) >= STUCK_SECONDS:
            return True
        self.gov.set_meta(_STUCK_KEY, json.dumps(state))
        return False

    def _clear_stuck(self, part: Sequence[MessageRow]) -> None:
        if self.gov.get_meta(_STUCK_KEY):
            self.gov.set_meta(_STUCK_KEY, "")

    def _retire_expired(self) -> bool:
        """Memories whose season ended leave on every pass, new messages or
        not. True when any did."""
        retired = self.gov.retire_expired()
        if self.kg_mirror is not None:
            for item in retired:
                if item.ref_kind == "kg_triple" and item.ref_id:
                    self.kg_mirror.supersede(item.ref_id)
        return bool(retired)

    # -- parts that could not be read -----------------------------------------

    def _unread(self) -> list[dict]:
        try:
            parts = json.loads(self.gov.get_meta(_SKIPPED_KEY) or "[]")
        except (TypeError, ValueError):
            return []
        return [p for p in parts if isinstance(p, dict) and "first" in p and "last" in p]

    def _keep_unread(self, part: Sequence[MessageRow]) -> None:
        parts = self._unread()
        parts.append({"first": part[0].id, "last": max(m.id for m in part), "count": len(part),
                      "tries": 0, "next": self._clock() + SKIPPED_RETRY_SECONDS})
        self.gov.set_meta(_SKIPPED_KEY, json.dumps(parts))

    def unread_messages(self) -> int:
        """How many messages a pass moved past without reading."""
        return sum(int(p.get("count", 0)) for p in self._unread())

    def _retry_unread(self, res: DreamResult) -> None:
        """Read one kept part again, when its day has come. What is read
        leaves the list; what fails again waits another day."""
        parts = self._unread()
        now = self._clock()
        due = next((p for p in parts if p.get("next", 0) <= now
                    and int(p.get("tries", 0)) < SKIPPED_MAX_TRIES), None)
        if due is None:
            return
        first, last = int(due["first"]), int(due["last"])
        rows = [m for m in self.delta_source.read_since(first - 1, max(int(due.get("count", 0)), 1) + 50)
                if first <= m.id <= last]
        from flowly.memory.gate import OwnerMessage
        fit = getattr(self.extractor, "fit", None)
        failed_from = None
        rest = rows
        while rest:
            size = max(1, fit(rest)) if callable(fit) else len(rest)
            part, rest = rest[:size], rest[size:]
            try:
                candidates = list(self.extractor.extract(
                    part, known=self._known_memory(), profile=self._read_profile()))
            except ExtractionError as exc:
                logger.warning(f"[dreamer] messages {part[0].id}..{last} still unreadable: {exc}")
                failed_from = part
                break
            owner = [OwnerMessage(id=str(m.id), text=m.content or "", timestamp=float(m.timestamp or 0.0))
                     for m in part if m.is_owner]
            ctx = self._gate_context(owner)
            ctx["sessions"] = {str(m.id): m.session_key for m in part}
            for cand in candidates:
                self._commit_candidate(cand, res, ctx=ctx, origin="chat")
            res.processed_messages += len(part)
            res.candidates += len(candidates)
        parts = [p for p in parts if p is not due]
        if failed_from is not None:
            left = [m for m in rows if m.id >= failed_from[0].id]
            parts.append({"first": failed_from[0].id, "last": last, "count": len(left),
                          "tries": int(due.get("tries", 0)) + 1, "next": now + SKIPPED_RETRY_SECONDS})
        self.gov.set_meta(_SKIPPED_KEY, json.dumps(parts))

    def _run_inner(self, *, max_messages: int) -> DreamResult:
        ended = self._retire_expired()
        watermark = self._watermark()
        delta = list(self.delta_source.read_since(watermark, max_messages))
        if not delta:
            # Nothing new: still the time to read again what a pass moved past.
            quiet = DreamResult(ran=True, reason="no_delta", watermark=watermark)
            try:
                self._retry_unread(quiet)
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[dreamer] retry of unread messages failed: {exc}")
            if (ended or quiet.candidates) and self.on_committed is not None:
                try:
                    self.on_committed()
                except Exception as exc:  # never let summary regen break a run
                    logger.warning(f"[dreamer] on_committed hook failed: {exc}")
            return quiet

        res = DreamResult(ran=True, watermark=watermark)
        from flowly.memory.gate import OwnerMessage

        try:
            self._retry_unread(res)
        except Exception as exc:  # noqa: BLE001 — the new messages are still read
            logger.warning(f"[dreamer] retry of unread messages failed: {exc}")

        # A prompt holds only so much: read the backlog in parts, oldest first,
        # and move the watermark after each part, so nothing is skipped and a
        # failed part is retried from where it stopped.
        fit = getattr(self.extractor, "fit", None)
        rest = delta
        while rest:
            size = max(1, fit(rest)) if callable(fit) else len(rest)
            part, rest = rest[:size], rest[size:]
            try:
                candidates = list(
                    self.extractor.extract(
                        part, known=self._known_memory(), profile=self._read_profile()
                    )
                )
            except ExtractionError as exc:
                # Infra failure (LLM bridge / empty after retries) — NOT "nothing
                # to learn". Leave the watermark after the last committed part so
                # this one is retried next pass instead of being skipped forever.
                # A part that fails pass after pass, for hours, is passed so the
                # messages behind it are read (logged with its message ids).
                if self._stuck_on(part):
                    last = max(m.id for m in part)
                    logger.warning(
                        f"[dreamer] passed messages {part[0].id}..{last} after "
                        f"{STUCK_TRIES} failed passes (kept to read again later): {exc}"
                    )
                    self._keep_unread(part)
                    self.gov.set_meta(_STUCK_KEY, "")
                    self.gov.set_meta(_WATERMARK_KEY, str(last))
                    res.watermark = last
                    continue
                logger.warning(f"[dreamer] extraction failed; watermark held for retry: {exc}")
                if not res.processed_messages:
                    return DreamResult(ran=True, reason="extract_failed", watermark=watermark)
                res.reason = "extract_failed"
                break
            self._clear_stuck(part)
            res.processed_messages += len(part)
            res.candidates += len(candidates)

            owner = [
                OwnerMessage(id=str(m.id), text=m.content or "", timestamp=float(m.timestamp or 0.0))
                for m in part if m.is_owner
            ]
            ctx = self._gate_context(owner)
            ctx["sessions"] = {str(m.id): m.session_key for m in part}
            for cand in candidates:
                self._commit_candidate(cand, res, ctx=ctx, origin="chat")

            # Advance watermark to the max message id this part covered.
            new_watermark = max(m.id for m in part)
            self.gov.set_meta(_WATERMARK_KEY, str(new_watermark))
            res.watermark = new_watermark

        if self.on_committed is not None:
            try:
                self.on_committed()
            except Exception as exc:  # never let summary regen break a run
                logger.warning(f"[dreamer] on_committed hook failed: {exc}")

        # Detailed engine breakdown at DEBUG; the live loop emits a clean,
        # human-readable INFO summary per trigger. CLI/RPC paths surface their own
        # result (console line / return payload), so nothing is lost at INFO.
        logger.debug(
            f"[dreamer] processed={res.processed_messages} cand={res.candidates} "
            f"active={res.activated} review={res.needs_review} rej={res.rejected} "
            f"dup={res.duplicates} conflict={res.conflicts} super={res.superseded} "
            f"dropped={res.dropped} "
            f"wm={res.watermark}"
        )
        return res

    def _gate_context(self, owner_messages: Sequence[Any]) -> dict[str, Any]:
        """What the gate reads for one pass: the owner's messages, what the
        owner rejected, and the agent's tool names. Read once per pass."""
        try:
            rejected = [
                (item.id, item.text, at) for item, at in self.gov.owner_rejected_items()
            ]
        except Exception as exc:  # noqa: BLE001 — a lookup failure must not open the gate
            logger.warning(f"[dreamer] rejection lookup failed: {exc}")
            rejected = None
        tools: Sequence[str] = ()
        if self.tool_names_fn is not None:
            try:
                tools = remember_tool_names(self.gov, self.tool_names_fn() or ())
            except Exception:  # noqa: BLE001
                tools = ()
        else:  # started from the app or the CLI: what the agent last gave
            tools = known_tool_names(self.gov)
        return {"owner": list(owner_messages), "rejected": rejected, "tools": tools, "sessions": {}}

    def _commit_candidate(
        self, cand: Candidate, res: DreamResult, *, ctx: Optional[dict[str, Any]] = None,
        origin: str = "chat",
    ) -> None:
        from flowly.memory import gate

        ctx = ctx if ctx is not None else self._gate_context(())

        # 1. Injection scan. A genuine flag → reject outright. A scanner ERROR
        #    fails closed: the candidate can't be verified, so it parks in review
        #    (never silently activated, never silently dropped).
        try:
            flagged = self.injection_check(cand.text)
        except Exception as exc:  # noqa: BLE001 — scanner unavailable
            logger.warning(f"[dreamer] injection scan errored; routing to review: {exc}")
            item = self._create_item(cand)
            self.gov.transition(
                item.id, STATUS_NEEDS_REVIEW, actor=ACTOR_DREAMER,
                reason="injection_scan_unavailable",
            )
            res.needs_review += 1
            return
        if flagged:
            item = self._create_item(cand)
            self.gov.transition(
                item.id, STATUS_REJECTED, actor=ACTOR_DREAMER,
                reason="prompt_injection_flagged",
            )
            res.rejected += 1
            return

        # 2. The admission gate. If the rejection lookup failed, nothing may
        #    activate on its own this pass: route survivors to review.
        rejection_lookup_failed = ctx.get("rejected") is None
        verdict = gate.admit(
            gate.Proposal(
                text=cand.text, origin=origin, quote=cand.owner_quote,
                quote_message_id=cand.owner_message_id, stated=cand.stated,
                durability=cand.durability, privacy_level=cand.privacy_level,
                about=cand.about, from_agent=cand.from_agent,
                valid_until=cand.valid_until, tier=cand.tier, asked=cand.asked,
            ),
            owner_messages=ctx.get("owner") or (),
            rejected=ctx.get("rejected") or (),
            tool_names=ctx.get("tools") or (),
        )
        if verdict.decision == gate.DROP:
            res.dropped += 1
            try:
                self.gov.log_gate_drop(
                    reason=verdict.reason, text=cand.text, origin=origin,
                    quote=cand.owner_quote, privacy_level=cand.privacy_level,
                    source_session=ctx.get("sessions", {}).get(verdict.evidence_message_id, "")
                    or cand.source_session,
                )
            except Exception as exc:  # noqa: BLE001 — the log is observability only
                logger.debug(f"[dreamer] gate log write failed: {exc}")
            return
        if rejection_lookup_failed and verdict.decision == gate.ACTIVE:
            verdict = gate.Verdict(
                gate.REVIEW, "rejection_lookup_unavailable",
                evidence_message_id=verdict.evidence_message_id,
                evidence_timestamp=verdict.evidence_timestamp, valid_to=verdict.valid_to,
            )

        if verdict.text:  # the owner's own line, or the day written as its date
            cand.text = verdict.text
        # The item belongs to the conversation its evidence came from.
        evidence_session = ctx.get("sessions", {}).get(verdict.evidence_message_id)
        if evidence_session:
            cand.source_session = evidence_session
        if verdict.evidence_message_id:
            cand.source_message_ids = [verdict.evidence_message_id]
        cand.owner_message_id = verdict.evidence_message_id
        cand.is_explicit = verdict.decision == gate.ACTIVE
        cand.confidence = 0.9 if cand.is_explicit else 0.6
        valid_to = verdict.valid_to

        # 3. Reconcile against what is already known.
        same_key = self.gov.find_by_key(
            cand.normalized_key,
            statuses={STATUS_ACTIVE, STATUS_NEEDS_REVIEW, STATUS_CANDIDATE},
        ) if cand.normalized_key else []
        cand_norm = _normalize_text(cand.text)
        duplicate = next(
            (i for i in same_key if _normalize_text(i.text) == cand_norm), None
        )
        if duplicate is None:
            # The same words, or another wording of the same owner line (the
            # agent may have saved it in the turn, in its own words).
            active = {i.id: i for i in self.gov.list_items(status=STATUS_ACTIVE)}
            same = gate.duplicate_of(
                cand.text, cand.owner_quote or "",
                [(i.id, i.text, i.evidence_quote) for i in active.values()],
            )
            duplicate = active.get(same) if same is not None else None
        if duplicate is not None:
            # Same fact seen again: refresh it (a season item's end moves on).
            self.gov.touch_seen(duplicate.id)
            if valid_to and duplicate.valid_to:
                self.gov.update_fields(duplicate.id, valid_to=valid_to)
            res.duplicates += 1
            return

        active_conflict = next(
            (i for i in same_key if i.status == STATUS_ACTIVE), None
        )
        if active_conflict is not None:
            res.conflicts += 1
            self._resolve_conflict(cand, active_conflict, res, valid_to=valid_to,
                                   wins=verdict.decision == gate.ACTIVE)
            return

        item = self._create_item(cand, valid_to=valid_to)
        target = STATUS_ACTIVE if verdict.decision == gate.ACTIVE else STATUS_NEEDS_REVIEW
        self.gov.transition(item.id, target, actor=ACTOR_DREAMER, reason=verdict.reason)
        if target == STATUS_ACTIVE:
            res.activated += 1
        else:
            res.needs_review += 1

    def _create_item(self, cand: Candidate, *, valid_to: Optional[str] = None) -> MemoryItem:
        from flowly.memory.governance import (
            VALID_DURABILITY, VALID_SCOPES, VALID_TIERS,
        )
        return self.gov.add_item(
            kind=cand.kind, text=cand.text, status=STATUS_CANDIDATE,
            ref_kind=cand.ref_kind, ref_id=cand.ref_id,
            normalized_key=cand.normalized_key, confidence=cand.confidence,
            privacy_level=cand.privacy_level, source_session=cand.source_session,
            source_message_ids=cand.source_message_ids,
            metadata=cand.metadata,
            valid_to=valid_to,
            tier=_tier_for(tier=cand.tier, kind=cand.kind),
            scope=cand.scope if cand.scope in VALID_SCOPES else "owner",
            durability=cand.durability if cand.durability in VALID_DURABILITY else "lasting",
            evidence_quote=cand.owner_quote,
            evidence_message_id=cand.owner_message_id,
            actor=ACTOR_DREAMER, reason="extracted",
        )

    def _resolve_conflict(
        self, cand: Candidate, loser: MemoryItem, res: DreamResult, *,
        valid_to: Optional[str] = None, wins: bool = False,
    ) -> None:
        """Arbitrate a contradiction against a live active fact.

        The newcomer wins (auto-supersede) only when the owner stated it as
        standing — an inferred contradiction never silently overwrites a known
        fact; it parks in review next to the fact it contradicts.
        """
        item = self._create_item(cand, valid_to=valid_to)
        if not wins:
            self.gov.transition(
                item.id, STATUS_NEEDS_REVIEW, actor=ACTOR_DREAMER,
                reason="contradicts_active_fact",
            )
            res.needs_review += 1
            return
        # Newcomer wins: activate it, record the supersede link, close the loser.
        self.gov.transition(
            item.id, STATUS_ACTIVE, actor=ACTOR_DREAMER,
            reason="supersedes_older_fact", supersedes=loser.id,
        )
        self.gov.transition(
            loser.id, STATUS_SUPERSEDED, actor=ACTOR_DREAMER,
            reason="superseded_by_newer",
        )
        # Mirror into the KG if the loser was a structured fact.
        if self.kg_mirror is not None and loser.ref_kind == "kg_triple" and loser.ref_id:
            self.kg_mirror.supersede(loser.ref_id)
        res.activated += 1
        res.superseded += 1
