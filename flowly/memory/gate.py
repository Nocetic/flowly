"""The memory admission gate: one set of rules for everything that writes memory.

Every writer (the dreamer, the agent's ``memory_append``, the importer) hands a
candidate and the evidence it rests on to :func:`admit`. The gate decides in
code, not by a model's say-so:

1. **Evidence.** A candidate must quote the owner. The quote is looked up in the
   owner's own messages (machine-written blocks removed). The agent's words are
   never evidence: advice the agent gave, rules it read aloud, notes it read out
   of a file.
2. **About the agent.** Statements about the agent itself (its tools, its home
   folder, its prompt) are not memory about the owner.
3. **Durability.** Task progress, finished work and one-off requests are not
   stored; season items get an end date.
4. **Rejected before.** Something the owner already turned down does not come
   back, unless the owner states it again after the rejection.

What is left is decided by how it was said: what the owner stated as standing
becomes active (the apps show it with an undo); what was inferred waits for the
owner's review; sensitive items always wait.

The gate is pure: it reads the store, never writes it. The caller records the
decision (creating the item, or logging the drop with its reason).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

# -- decisions --------------------------------------------------------------

ACTIVE = "active"
REVIEW = "needs_review"
DROP = "drop"

# Reasons. Stable strings: they land in the audit trail and the gate log, and
# the apps may show them.
NO_EVIDENCE = "no_owner_evidence"
ABOUT_AGENT = "about_the_agent"
NOT_LASTING = "not_lasting"
REJECTED_BEFORE = "rejected_before"
SENSITIVE = "sensitive_requires_review"
OWNER_STATED = "owner_stated"
INFERRED = "inferred_from_owner"
IMPORTED = "imported_for_review"
EMPTY = "empty"

ORIGIN_CHAT = "chat"        # the dreamer reading conversations
ORIGIN_TOOL = "tool"        # the agent's memory_append during a conversation
ORIGIN_IMPORT = "import"    # a memory export the owner pasted

STATED = "standing"
INFERRED_VALUE = "inferred"

SEASON_DAYS = 60

# A quote shorter than this proves nothing ("ok", "evet").
_MIN_QUOTE_CHARS = 6


@dataclass(frozen=True)
class OwnerMessage:
    id: str
    text: str
    timestamp: float = 0.0


@dataclass
class Proposal:
    """What a writer asks the gate to admit."""
    text: str
    origin: str
    quote: str = ""
    quote_message_id: str = ""
    stated: str = ""              # "standing" | "inferred"
    durability: str = "lasting"   # "lasting" | "season" | "never"
    privacy_level: str = "normal"


@dataclass
class Verdict:
    decision: str                 # ACTIVE | REVIEW | DROP
    reason: str
    evidence_message_id: str = ""
    evidence_timestamp: float = 0.0
    valid_to: Optional[str] = None
    matched_rejection: Optional[str] = None
    quote: str = ""
    notes: list[str] = field(default_factory=list)


# -- text folding -----------------------------------------------------------

_QUOTE_CHARS = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"',
    "–": "-", "—": "-", "…": "...",
})


def fold(text: str) -> str:
    """Comparison form: case, accents of the dotted/dotless i, punctuation and
    spacing ignored. Turkish ``İ/I/ı/i`` all fold to ``i`` so neither a
    Turkish nor an English casing rule can make a real quote miss."""
    text = (text or "").translate(_QUOTE_CHARS)
    text = text.replace("İ", "i").replace("I", "i").replace("ı", "i")
    text = unicodedata.normalize("NFKC", text).casefold()
    # i + combining dot (what "İ".lower() leaves behind) → i
    text = text.replace("i̇", "i")
    text = re.sub(r"[^\w\s]", " ", text)
    return " ".join(text.split())


# Blocks the system writes into the owner's turn: page annotations, scheduled
# task wrappers, reaction notes, flowlet captures, attached-file notes.
_TAGGED_BLOCK = re.compile(r"<([a-zA-Z_][\w-]*)\b[^>]*>.*?</\1\s*>", re.S)
_SYSTEM_LINE = re.compile(
    r"^\s*\[(?:Scheduled Task|The user reacted|Flowlet|Attached file|Attachment|"
    r"File|System|Context|Reminder)[^\]]*\].*$",
    re.I | re.M,
)


def owner_words(text: str) -> str:
    """The part of an owner-role message the owner actually wrote."""
    text = _TAGGED_BLOCK.sub(" ", text or "")
    text = _SYSTEM_LINE.sub(" ", text)
    return text


def find_quote(quote: str, messages: Sequence[OwnerMessage],
               preferred_id: str = "") -> Optional[OwnerMessage]:
    """The owner message that contains ``quote``, or None.

    Fragments joined by an ellipsis must all appear, in order, in the same
    message. The message the writer named is tried first."""
    parts = [fold(p) for p in re.split(r"\.\.\.|…", quote or "")]
    parts = [p for p in parts if p]
    if not parts or sum(len(p) for p in parts) < _MIN_QUOTE_CHARS:
        return None
    ordered = sorted(messages, key=lambda m: m.id != str(preferred_id))
    for msg in ordered:
        body = fold(owner_words(msg.text))
        pos = 0
        for part in parts:
            at = body.find(part, pos)
            if at < 0:
                break
            pos = at + len(part)
        else:
            return msg
    return None


# -- about the agent --------------------------------------------------------

_AGENT_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"~/\.flowly\b", r"\.flowly/", r"\bMEMORY\.md\b", r"\bSOUL\.md\b",
        r"\bUSER\.md\b", r"\bAGENTS\.md\b", r"\bsystem prompt\b", r"\bsistem istem",
        r"\bmemory_append\b", r"\bsend_file\b", r"\bwrite_file\b", r"\bread_file\b",
        r"\bedit_file\b", r"\bknowledge_graph\b",
    )
]


def is_about_agent(text: str, tool_names: Iterable[str] = ()) -> bool:
    """True when a candidate describes the agent itself rather than the owner:
    its own files, prompt or tools. Tool names count only in their exact
    snake_case form, so the owner saying "use Sculta" is not caught by a tool
    called ``sculta_export``."""
    if any(p.search(text or "") for p in _AGENT_PATTERNS):
        return True
    lowered = (text or "").lower()
    for name in tool_names:
        name = (name or "").lower()
        if "_" in name and len(name) >= 5 and re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", lowered):
            return True
    return False


# -- rejected before --------------------------------------------------------

def _trigrams(text: str) -> set[str]:
    t = fold(text)
    return {t[i:i + 3] for i in range(max(len(t) - 2, 1))} if t else set()


def similarity(a: str, b: str) -> float:
    if fold(a) == fold(b):
        return 1.0
    ta, tb = _trigrams(a), _trigrams(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


REJECTION_SIMILARITY = 0.72


def _parse_time(value: str) -> float:
    try:
        return datetime.fromisoformat(value).timestamp()
    except (TypeError, ValueError):
        return 0.0


def match_rejection(text: str, rejected: Iterable[tuple[str, str, str]]):
    """``rejected`` is ``(item_id, text, rejected_at_iso)``. Returns the closest
    match above the threshold as ``(item_id, rejected_at_ts)``, or None."""
    best = None
    best_score = 0.0
    for item_id, rejected_text, at in rejected:
        score = similarity(text, rejected_text)
        if score >= REJECTION_SIMILARITY and score > best_score:
            best, best_score = (item_id, _parse_time(at)), score
    return best


# -- the gate ---------------------------------------------------------------

def admit(
    proposal: Proposal,
    *,
    owner_messages: Sequence[OwnerMessage] = (),
    rejected: Iterable[tuple[str, str, str]] = (),
    tool_names: Iterable[str] = (),
    now: Optional[datetime] = None,
) -> Verdict:
    """Decide what happens to one proposal. Pure: reads nothing but its
    arguments."""
    now = now or datetime.now(timezone.utc)
    text = (proposal.text or "").strip()
    if not text:
        return Verdict(DROP, EMPTY)

    # 1. Evidence: the owner's own words.
    found = find_quote(proposal.quote, owner_messages, proposal.quote_message_id)
    if found is None:
        return Verdict(DROP, NO_EVIDENCE)
    verdict_base = dict(evidence_message_id=found.id, evidence_timestamp=found.timestamp)

    # 2. Not about the agent itself.
    if is_about_agent(text, tool_names):
        return Verdict(DROP, ABOUT_AGENT, **verdict_base)

    # 3. Durability.
    durability = (proposal.durability or "lasting").strip().lower()
    if durability not in ("lasting", "season"):
        return Verdict(DROP, NOT_LASTING, **verdict_base)
    valid_to = None
    if durability == "season":
        valid_to = (now + timedelta(days=SEASON_DAYS)).isoformat(timespec="seconds")

    stated = (proposal.stated or "").strip().lower() == STATED

    # 4. Rejected before: blocked unless the owner states it again afterwards.
    hit = match_rejection(text, rejected)
    if hit is not None:
        item_id, rejected_at = hit
        restated = stated and found.timestamp and rejected_at and found.timestamp > rejected_at
        if not restated:
            return Verdict(DROP, REJECTED_BEFORE, matched_rejection=item_id, **verdict_base)

    # 5. Decide.
    if (proposal.privacy_level or "normal") in ("sensitive", "secret"):
        return Verdict(REVIEW, SENSITIVE, valid_to=valid_to, **verdict_base)
    # An import is the owner's own export, but another assistant wrote it:
    # the owner looks it over before any of it counts.
    if proposal.origin == ORIGIN_IMPORT:
        return Verdict(REVIEW, IMPORTED, valid_to=valid_to, **verdict_base)
    if stated:
        return Verdict(ACTIVE, OWNER_STATED, valid_to=valid_to, **verdict_base)
    return Verdict(REVIEW, INFERRED, valid_to=valid_to, **verdict_base)
