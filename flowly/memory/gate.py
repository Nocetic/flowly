"""The memory admission gate: one set of rules for everything that writes memory.

Every writer (the dreamer, the agent's ``memory_append``, the knowledge graph,
the importer) hands a candidate, the owner's words it rests on and its own
reading of what the candidate is to :func:`admit`.

The reading is the writer's, a model's, in whatever language the owner speaks:
whether it is about the owner, the agent or the task at hand; whether the owner
stated it or the writer concluded it; whether it came from the agent's own
suggestion; how long it holds and until which day. The gate holds the writer to
that reading and adds only what needs no language to check:

1. **Evidence.** The quote must be found in one of the owner's own messages
   (machine-written blocks removed). The agent's words are never evidence.
2. **Numbers.** Every number in the memory is one the owner gave.
3. **Secrets.** A password or key is never memory: the vault keeps those.
4. **Tools.** A memory naming one of the agent's own tools is about the agent.
5. **Rejected before.** Something the owner turned down does not come back,
   unless the owner states it again afterwards.

What is left is decided by how it was said: what the owner stated becomes
active at once and is never asked about; what the writer concluded waits for
the owner's review.

The gate is pure: it reads the store, never writes it. The caller records the
decision (creating the item, or logging the drop with its reason).
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Iterable, Optional, Sequence

# -- decisions --------------------------------------------------------------

ACTIVE = "active"
REVIEW = "needs_review"
DROP = "drop"

# Reasons. Stable strings: they land in the audit trail and the gate log, and
# the apps may show them.
NO_EVIDENCE = "no_owner_evidence"
UNSUPPORTED = "quote_does_not_support"
WORK_DETAIL = "work_detail"
ABOUT_AGENT = "about_the_agent"
NOT_LASTING = "not_lasting"
REJECTED_BEFORE = "rejected_before"
SENSITIVE = "sensitive_requires_review"
SECRET = "secret_not_kept"   # a password or key: the vault keeps those, memory never
FROM_AGENT = "from_agent"    # the owner went along with the agent's suggestion
OWNER_STATED = "owner_stated"
OWNER_ASKED = "owner_asked"  # the owner asked for it to be remembered
INFERRED = "inferred_from_owner"
IMPORTED = "imported_for_review"
EMPTY = "empty"

ORIGIN_CHAT = "chat"        # the dreamer reading conversations
ORIGIN_TOOL = "tool"        # the agent's memory_append during a conversation
ORIGIN_IMPORT = "import"    # a memory export the owner pasted

STATED = "standing"
INFERRED_VALUE = "inferred"

SEASON_DAYS = 60
# What the owner asked to keep that is about the agent's own setup, one job or
# the agent's suggestion: kept this long, then it drops by itself.
ASKED_SHORT = timedelta(days=7)
# A plan is kept until this long after its day.
AFTER_PLAN = timedelta(days=3)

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
    durability: str = "lasting"   # "lasting" | "season" | "day" | "never"
    privacy_level: str = "normal"
    about: str = "owner"          # "owner" | "agent" (its own workings) | "task" (the job at hand)
    from_agent: bool = False      # the owner went along with the agent's suggestion
    valid_until: str = ""         # YYYY-MM-DD: the last day it holds (a plan's day)
    tier: str = "log"             # "profile" (every turn) | "log"
    asked: bool = False           # the owner asked for it to be remembered


@dataclass
class Verdict:
    decision: str                 # ACTIVE | REVIEW | DROP
    reason: str
    evidence_message_id: str = ""
    evidence_timestamp: float = 0.0
    valid_to: Optional[str] = None
    matched_rejection: Optional[str] = None
    quote: str = ""
    # The words to store when they are not the proposal's: the owner's own
    # quote, when the writer wrote a number the owner said another way.
    # Empty: store the proposal's text.
    text: str = ""
    tier: str = "log"
    notes: list[str] = field(default_factory=list)


def _kept_numbers(text: str, said: str, quote: str, sent: datetime, until: Optional[date]) -> Optional[str]:
    """The words to keep for an asked memory: ``""`` for the writer's own,
    the owner's quote where the writer wrote a number the owner said another
    way, or ``None`` where the number is nobody's the owner gave."""
    if numbers_said(text, said, sent, until):
        return ""
    quote = " ".join((quote or "").replace("…", " ").replace("...", " ").split())
    return quote if len(quote) >= _MIN_QUOTE_CHARS else None


def _asked(text: str, base: dict, *, sent: datetime, until: Optional[date], now: datetime,
           short: bool, one_day: bool, kept_text: Optional[str]) -> "Verdict":
    """What the owner asked to keep: memory at once, with an end when it does
    not last. One day's news (or a plan with its day) stays until that day is
    over; the agent's own setup, one job or the agent's suggestion for
    :data:`ASKED_SHORT`; anything else has no end. A day already over is past."""
    if kept_text is None:
        return Verdict(DROP, UNSUPPORTED, **base)
    base = {**base, "text": kept_text}
    valid_to = None
    tomorrow = (sent + timedelta(days=1)).date()
    if one_day or (until is not None and until <= tomorrow):
        # One day's news, or a plan for today or tomorrow: until that day is over.
        last = until or tomorrow
        valid_to = datetime.combine(last + timedelta(days=1), datetime.min.time(), tzinfo=sent.tzinfo)
    elif until is not None:
        # A plan days ahead keeps its usual few days after.
        valid_to = datetime.combine(until, datetime.min.time(), tzinfo=sent.tzinfo) + AFTER_PLAN
    if valid_to is not None and valid_to <= now:
        return Verdict(DROP, NOT_LASTING, **base)
    if short:
        week = now + ASKED_SHORT
        valid_to = week if valid_to is None else min(valid_to, week)
    if valid_to is not None:
        base["tier"] = "log"   # what drops soon is never in every conversation
    return Verdict(ACTIVE, OWNER_ASKED, valid_to=valid_to.isoformat(timespec="seconds") if valid_to else None, **base)


# -- text folding -----------------------------------------------------------

_QUOTE_CHARS = str.maketrans({
    "‘": "'", "’": "'", "‚": "'", "‛": "'",
    "“": '"', "”": '"', "„": '"', "«": '"', "»": '"',
    "–": "-", "—": "-", "…": "...",
})


def fold(text: str) -> str:
    """Comparison form: case, accents, punctuation and spacing ignored.

    Turkish ``İ/I/ı/i`` all fold to ``i`` so neither a Turkish nor an English
    casing rule can make a real quote miss, and every accent goes (``ü`` →
    ``u``, ``ş`` → ``s``, ``ğ`` → ``g``): an owner typing without accents
    still matches."""
    text = (text or "").translate(_QUOTE_CHARS)
    text = text.replace("İ", "i").replace("I", "i").replace("ı", "i")
    text = unicodedata.normalize("NFKD", text).casefold()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = unicodedata.normalize("NFKC", text)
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
    bodies = [(msg, fold(owner_words(msg.text))) for msg in ordered]
    for msg, body in bodies:
        pos = 0
        for part in parts:
            at = body.find(part, pos)
            if at < 0:
                break
            pos = at + len(part)
        else:
            return msg
    # A writer rarely copies character for character: "yazıcım Kobra X" out of
    # "benim yazıcım bir kobra x". Every quoted word, in order, with at most
    # two of the owner's other words between neighbours, is still their line.
    for msg, body in bodies:
        words = body.split()
        pos = 0
        for part in parts:
            pos = _find_words(part.split(), words, pos)
            if pos < 0:
                break
        else:
            return msg
    return None


_QUOTE_GAP = 2


def _find_words(quoted: Sequence[str], words: Sequence[str], start: int) -> int:
    """The index after ``quoted`` in ``words`` (in order, small gaps), or -1.
    One word alone must be found exactly: it carries no order to check."""
    if len(quoted) < 2:
        return -1
    for first in range(start, len(words)):
        if words[first] != quoted[0]:
            continue
        at = first
        for want in quoted[1:]:
            nxt = next((i for i in range(at + 1, min(at + 2 + _QUOTE_GAP, len(words)))
                        if words[i] == want), -1)
            if nxt < 0:
                break
            at = nxt
        else:
            return at + 1
    return -1


_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
# A number standing on its own: "3B", "v8" and "X1" are names, not numbers.
_BARE_NUMBER = re.compile(r"(?<![^\W\d_])\d+(?:[.,]\d+)?(?![^\W_])")

# "9:00", "9.00", "25,00": the zeros say nothing. "1.000" (a thousand) is left.
_TRAILING_ZEROS = re.compile(r"(?<![\d.,:])(\d+)[.,:]0{1,2}(?!\d)")
_CLOCK = re.compile(r"(?<![\d.,:])(\d{1,2})[:.]\d{2}(?!\d)")


def _plain(number: str) -> str:
    """"09" and "9" are one number."""
    return str(int(number)) if number.isdigit() else number


def _numbers(text: str) -> set[str]:
    text = _TRAILING_ZEROS.sub(r"\1", text or "")
    return {_plain(n.replace(",", ".")) for n in _BARE_NUMBER.findall(fold(text))}


def _owner_numbers(owner_line: str) -> set[str]:
    line = _TRAILING_ZEROS.sub(r"\1", owner_words(owner_line))
    folded = fold(line)
    return {_plain(n) for n in _NUMBER.findall(folded)}


def _own_dates(sent: Optional[datetime]) -> set[str]:
    """The day the owner wrote, the one before and the one after: a memory may
    name them ("as of 2026-12-13", "tomorrow" written as "14 Aralık")."""
    if sent is None:
        return set()
    out: set[str] = set()
    for delta in (-1, 0, 1):
        day = sent + timedelta(days=delta)
        out |= {str(day.year), str(day.month), str(day.day)}
    return out


def numbers_said(text: str, owner_line: str, sent: Optional[datetime] = None,
                 until: Optional[date] = None) -> bool:
    """Every number in the memory is one the owner gave in that line.

    A number is the easiest thing to take from the agent's side: the company
    number it looked up, a date it worked out, hours it guessed. Written
    another way it is still the owner's: as a clock ("9" for 09:00, "8" for
    20:00), as a short year ("92" for 1992), with a comma or a point. The day
    the owner wrote on is theirs too, and the end date the writer gave (its
    year is the plan's)."""
    said = _owner_numbers(owner_line) | _own_dates(sent)
    if until is not None:
        said = said | {str(until.year), str(until.month), str(until.day)}
    clock_hours = {_plain(h) for h in _CLOCK.findall(text or "")}
    for number in _numbers(text):
        if number in said:  # the owner's "25mm" holds the memory's "25 mm"
            continue
        if number.isdigit():
            value = int(number)
            if number in clock_hours and 13 <= value <= 23 and str(value - 12) in said:
                continue  # "8 pm" → 20:00
            if 1900 <= value <= 2099 and (str(value % 100) in said or f"{value % 100:02d}" in said):
                continue  # "born in 92" → 1992
        return False
    return True


def duplicate_of(text: str, quote: str, known: Iterable[tuple[str, str, str]]) -> Optional[str]:
    """The id of a memory that already says this, else None.

    ``known`` is ``(id, text, quote)``. The same words are the same memory,
    and so are two writings resting on the very same words of the owner that
    share a word: one line can hold two facts ("cevapları kısa yaz, yazıcım
    Kobra X"), and a writer may quote the whole line for each."""
    from flowly.memory.match import same_word, terms

    folded = fold(text)
    quoted = fold(quote or "")
    words = terms(text)
    for item_id, other_text, other_quote in known:
        if fold(other_text) == folded:
            return item_id
        if (len(quoted) >= _MIN_QUOTE_CHARS and other_quote and fold(other_quote) == quoted
                and any(same_word(a, b) for a in words for b in terms(other_text))):
            return item_id
    return None


# -- about the agent --------------------------------------------------------

def names_a_tool(text: str, tool_names: Iterable[str] = ()) -> bool:
    """The text names one of the agent's own tools by its exact snake_case
    name: a note about the agent's workings, whatever the writer called it.
    The owner saying "use Sculta" is not caught by a tool ``sculta_export``."""
    lowered = (text or "").lower()
    for name in tool_names:
        name = (name or "").lower()
        if "_" in name and len(name) >= 5 and re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", lowered):
            return True
    return False


def tier_for(*, tier: str = "", kind: str = "") -> str:
    """``profile`` (in every turn, beside the rest) or ``log``. The writer says
    which; a ``profile`` kind is profile whatever it said."""
    if (tier or "").strip().lower() == "profile" or kind == "profile":
        return "profile"
    return "log"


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


def same_claim(a: str, b: str) -> bool:
    """False when two close wordings cannot be one claim: a different number
    ("25 mm" / "28 mm"). A corrected value is a new statement, not the one
    that was turned down."""
    return _numbers(a) == _numbers(b)


def match_rejection(text: str, rejected: Iterable[tuple[str, str, str]]):
    """``rejected`` is ``(item_id, text, rejected_at_iso)``. Returns the closest
    match above the threshold as ``(item_id, rejected_at_ts)``, or None."""
    best = None
    best_score = 0.0
    for item_id, rejected_text, at in rejected:
        if not same_claim(text, rejected_text):
            continue
        score = similarity(text, rejected_text)
        if score >= REJECTION_SIMILARITY and score > best_score:
            best, best_score = (item_id, _parse_time(at)), score
    return best


# -- the gate ---------------------------------------------------------------

def holds_credential(text: str) -> bool:
    """A password, PIN or key is in these words: a token of a known shape, or
    one said after the word for it (the store's own safety net)."""
    from flowly.memory.governance import scrub

    return scrub(text or "") != (text or "")


def until_date(value: str) -> Optional[date]:
    """The writer's ``valid_until`` (``YYYY-MM-DD``, or a full ISO time), or
    None when it gave none or none that parses."""
    value = (value or "").strip()
    if not value:
        return None
    try:
        return date.fromisoformat(value[:10])
    except ValueError:
        return None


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
    # A password or key is never memory, not even as a question to the owner:
    # the secrets vault keeps those (request_secret).
    if (proposal.privacy_level or "normal") == "secret" or holds_credential(text):
        return Verdict(DROP, SECRET)

    # 1. Evidence: the owner's own words, found in the owner's own message.
    found = find_quote(proposal.quote, owner_messages, proposal.quote_message_id)
    if found is None:
        return Verdict(DROP, NO_EVIDENCE)
    base = dict(evidence_message_id=found.id, evidence_timestamp=found.timestamp,
                tier=tier_for(tier=proposal.tier))
    sent = (datetime.fromtimestamp(found.timestamp, timezone.utc).astimezone()
            if found.timestamp else now)
    until = until_date(proposal.valid_until)
    asked = proposal.asked is True
    # Asking is stating: the owner's own "remember this".
    stated = asked or (proposal.stated or "").strip().lower() == STATED

    # 2. The writer's reading of what it is. Each label is the writer's (a
    #    model, in the owner's language); the gate only holds it to its word.
    #    A note naming the agent's own tool is the agent's, asked or not.
    if names_a_tool(text, tool_names):
        return Verdict(DROP, ABOUT_AGENT, **base)
    about = (proposal.about or "owner").strip().lower()
    durability = (proposal.durability or "lasting").strip().lower()
    if asked:
        # The owner asked: an explicit request always wins (2026-12-14). What
        # it is decides only how long it stays, then it drops by itself.
        short = proposal.from_agent or about in ("agent", "task")
        one_day = durability not in ("lasting", "season")
        # A removal still holds against words said before it: a learning
        # pass reading the old "remember this" never brings it back.
        hit = match_rejection(text, rejected)
        if hit is not None and not (found.timestamp and hit[1] and found.timestamp > hit[1]):
            return Verdict(DROP, REJECTED_BEFORE, matched_rejection=hit[0], **base)
        return _asked(text, base, sent=sent, until=until, now=now, short=short, one_day=one_day,
                      kept_text=_kept_numbers(text, found.text, proposal.quote, sent, until))
    if proposal.from_agent:
        # The owner went along with the agent's suggestion: a choice for the
        # job at hand, in the agent's words.
        return Verdict(DROP, FROM_AGENT, **base)
    if about == "agent":
        return Verdict(DROP, ABOUT_AGENT, **base)
    if about == "task":
        return Verdict(DROP, WORK_DETAIL, **base)
    if durability not in ("lasting", "season"):
        return Verdict(DROP, NOT_LASTING, **base)

    # 3. Numbers. A number the owner never gave is the agent's: the company
    #    number it looked up, a date it worked out. Where the owner stated
    #    something about themselves, the writer only wrote their number
    #    another way (words as digits): the owner's own words are kept then.
    kept = ""
    if not numbers_said(text, found.text, sent, until):
        quote = " ".join((proposal.quote or "").replace("…", " ").replace("...", " ").split())
        if not stated or len(quote) < _MIN_QUOTE_CHARS:
            return Verdict(DROP, UNSUPPORTED, **base)
        text = kept = quote
    base["text"] = kept

    # 4. How long it holds. A plan is kept until a few days after its day; one
    #    for today or tomorrow is that day's news, and one already over is past.
    valid_to = None
    if until is not None:
        ends = datetime.combine(until, datetime.min.time(), tzinfo=sent.tzinfo) + AFTER_PLAN
        if until <= (sent + timedelta(days=1)).date() or ends <= now:
            return Verdict(DROP, NOT_LASTING, **base)
        valid_to = ends.isoformat(timespec="seconds")
    elif durability == "season":
        valid_to = (now + timedelta(days=SEASON_DAYS)).isoformat(timespec="seconds")

    # 5. Rejected before: blocked unless the owner states it again afterwards.
    hit = match_rejection(text, rejected)
    if hit is not None:
        item_id, rejected_at = hit
        restated = stated and found.timestamp and rejected_at and found.timestamp > rejected_at
        if not restated:
            return Verdict(DROP, REJECTED_BEFORE, matched_rejection=item_id, **base)

    # 6. Decide. Anything the owner stated is memory at once, health and money
    #    included: they said it, and asking again is the question nobody wants.
    #    An import is the owner's own export, but another assistant wrote it:
    #    the owner looks it over first.
    if proposal.origin == ORIGIN_IMPORT:
        return Verdict(REVIEW, IMPORTED, valid_to=valid_to, **base)
    if stated:
        return Verdict(ACTIVE, OWNER_STATED, valid_to=valid_to, **base)
    return Verdict(REVIEW, INFERRED, valid_to=valid_to, **base)
