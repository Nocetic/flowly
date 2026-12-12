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
UNSUPPORTED = "quote_does_not_support"
WORK_DETAIL = "work_detail"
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
    """Comparison form: case, accents, punctuation and spacing ignored.

    Turkish ``İ/I/ı/i`` all fold to ``i`` so neither a Turkish nor an English
    casing rule can make a real quote miss, and every accent goes (``ü`` →
    ``u``, ``ş`` → ``s``, ``ğ`` → ``g``): the word lists below are written
    plain, and an owner typing without Turkish letters still matches."""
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


# -- does the quote support the claim? --------------------------------------

_NUMBER = re.compile(r"\d+(?:[.,]\d+)?")
_STEM = 3
# Words that say nothing about what a claim is about (folded forms).
_FILLER = frozenset("""
the and for you your can could would will this that with from have has are was
not but all any use please yes okay thanks also just like
ve ile bir bu su icin ama gibi daha cok cok cok bana beni sen sana ben benim
misin musun mi mu var yok evet hayir lutfen tamam olur simdi sonra hemen
""".split())


def _stems(text: str) -> set[str]:
    """Crude stems: the first letters of each content word (Turkish suffixes
    change the end: masam / masası / masamın), plus every number."""
    folded = fold(text)
    words = {w[:_STEM] for w in folded.split()
             if len(w) >= _STEM and not w.isdigit() and w not in _FILLER}
    numbers = set(_NUMBER.findall(folded))
    return words | numbers


def supports(quote: str, text: str, *, inferred: bool = False) -> bool:
    """True when the quote and the claim share a content word or a number.

    Catches a real owner line pinned to a claim it does not say ("evet bakar
    mısın" under "owns a nutcracker STL"). It cannot prove the claim; it
    stops quotes that are evidence of nothing in particular.

    An inference must stand on more: two shared words, or a shared number. A
    whole habit read off one word ("basacağım" → "prints the models they
    design") is the guess the review sheet filled up with."""
    shared = _stems(quote) & _stems(text)
    if not inferred:
        return bool(shared)
    return len(shared) >= 2 or any(word[0].isdigit() for word in shared)


# A number standing on its own: "3B", "v8" and "X1" are names, not numbers.
_BARE_NUMBER = re.compile(r"(?<![^\W\d_])\d+(?:[.,]\d+)?(?![^\W_])")


def _numbers(text: str) -> set[str]:
    return {n.replace(",", ".") for n in _BARE_NUMBER.findall(fold(text))}


def numbers_said(text: str, owner_line: str) -> bool:
    """Every number in the memory is one the owner wrote in that line.

    A number is the easiest thing to take from the agent's side: the company
    number it looked up, a date it worked out, hours it guessed. "0,5" and
    "0.5" are one number. A date the agent computed from "tomorrow" is
    dropped too: the owner did not write it."""
    said = {n.replace(",", ".") for n in _NUMBER.findall(fold(owner_words(owner_line)))}
    return _numbers(text) <= said  # the owner's "25mm" holds the memory's "25 mm"


def duplicate_of(text: str, quote: str, known: Iterable[tuple[str, str, str]]) -> Optional[str]:
    """The id of a memory that already says this, else None.

    ``known`` is ``(id, text, quote)``. The same words are the same memory.
    Two wordings of one owner line are too, when what each takes from that
    line overlaps ("cevapları kısa yaz" → "wants short answers" / "prefers
    brief replies"); two facts from one line ("masam 25 mm, yazıcım kobra x")
    take different words from it and stay two."""
    folded = fold(text)
    quoted = fold(quote or "")
    taken = _stems(quote) & _stems(text) if quoted else set()
    for item_id, other_text, other_quote in known:
        if fold(other_text) == folded:
            return item_id
        if taken and other_quote and fold(other_quote) == quoted:
            # Crude stems collide ("yaz" in yazmak and yazıcı): one shared word
            # is enough only when either side took just one from the line.
            other_taken = _stems(other_quote) & _stems(other_text)
            if len(taken & other_taken) >= min(2, len(taken), len(other_taken) or 1):
                return item_id
    return None


# A file path or a file name: the stuff of one task, not of the owner.
_WORK_DETAIL = re.compile(
    r"(?:(?:^|\s|[\"'(`])(?:~|/Users|/home|/opt|/tmp|/var|[A-Za-z]:\\)[/\\]\S*)"
    r"|(?:\b[\w+\-]+\.(?:stl|3mf|step|stp|png|jpe?g|gif|webp|pdf|docx?|xlsx?|pptx?|csv|zip|"
    r"mp4|mov|wav|mp3|txt|svg)\b)",
    re.I,
)


def is_work_detail(text: str) -> bool:
    return bool(_WORK_DETAIL.search(text or ""))


# -- time-bound claims ------------------------------------------------------

# A claim that rests on one day ("tomorrow he films an ad") is not memory; one
# that rests on this week or month holds for a season at most. Matched on the
# folded claim (never the quote: "from tomorrow on, always…" is lasting).
# Whole words only, written folded: "dun" is not "Duncan", "bu ay" is not
# "bu ayakkabı". Turkish endings that keep the meaning are listed.
_DAY_BOUND = re.compile(
    r"\b(?:bugun(?:ku|un|e|den|luk)?|yarin(?:ki|in|a|dan)?|dun(?:ku|un|den)?|"
    r"bu (?:aksam|gece|sabah)(?:ki)?|"
    r"today|tomorrow|yesterday|tonight|this (?:morning|evening|afternoon))\b"
)
_SEASON_BOUND = re.compile(
    r"\b(?:bu hafta(?:ki|ya|da|dan|sonu)?|haftaya|gelecek hafta(?:ki|ya)?|"
    r"bu ay(?:ki|da|dan|in)?|gelecek ay(?:ki|da)?|"
    r"this (?:week|month)|next (?:week|month))\b"
)
# A habit that names a day ("today's news every morning") lasts.
_RECURRING = re.compile(
    r"\b(?:every|each|daily|always|whenever|usually|her (?:gun|sabah|aksam|gece|hafta|ay)|"
    r"hergun|her zaman|hep|surekli|genelde|genellikle)\b"
)


# A rule or an obligation that says "bugün"/"today" in passing means "these
# days": "… kaçınılmalı; bugün anlatılabilecek en kötü cümle" is a brand
# rule, not today's plan. Tomorrow, tonight and yesterday stay one day
# ("yarın doktora gitmesi gerekiyor"). Turkish obligation ends in -malı/-meli.
_RULE = re.compile(
    r"\b(?:should|must|avoid|never|do not|dont|"
    r"\w+(?:mali|meli)(?:dir|yiz|sin|yim)?|gerek\w*|lazim|kacin\w*|yasak\w*)\b"
)


_NOWADAYS = re.compile(r"\b(?:bugun(?:ku|un|e|den|luk)?|today)\b")


def time_bound(text: str) -> str:
    """"day", "season" or "" for a claim's own time words."""
    folded = fold(text)
    if _RECURRING.search(folded):
        return ""
    if _RULE.search(folded):
        folded = _NOWADAYS.sub(" ", folded)
    if _DAY_BOUND.search(folded):
        return "day"
    if _SEASON_BOUND.search(folded):
        return "season"
    return ""


# -- one task, not a standing statement --------------------------------------

# A quote that points at one thing ("this hanger", "bu askıyı", "şunu") asks
# for a task; what the agent draws from it is an inference, however sure it
# sounds. Idioms that only look like pointing are not ("bu arada", "bu kadar").
_POINTING = re.compile(
    r"\b(?:this|these|those|bu|su|bunu|sunu|bunlari|sunlari|bunun|sunun|buna|suna|bunda|sunda)\b"
)
_POINTING_IDIOMS = re.compile(
    r"\b(?:bu (?:arada|kadar|yuzden|konuda|sekilde|gibi|da|de|"
    r"ay|hafta|yil|sene|sabah|aksam|gece|gun|donem|sezon)\w*|su (?:an|anda|sira|siralar)\w*|"
    r"this (?:time|way|week|month|year|morning|evening|season)|these days|like this)\b"
)
# Words that make a statement standing whatever it points at.
_STANDING = re.compile(
    r"\b(?:always|never|from now on|every time|whenever|remember|dont forget|do not forget|"
    r"i prefer|i like|i love|i hate|call me|i live|i work|"
    r"her zaman|hep|hicbir zaman|asla|bundan sonra|artik|hatirla\w*|unutma\w*|"
    r"her seferinde|tercih\w*|severim|sevmem|sevmiyorum|nefret\w*|yasiyorum|calisiyorum)\b"
)


def asks_for_one_task(quote: str) -> bool:
    """True when the owner's line asks for something about one thing at hand
    and says nothing standing."""
    folded = fold(quote)
    if _STANDING.search(folded):
        return False
    return bool(_POINTING.search(_POINTING_IDIOMS.sub(" ", folded)))


# -- about the agent --------------------------------------------------------

# What a setup is made of, and how it is broken (one clause holds both).
_SETUP = (r"(?:erişim\w*|access|kurulum\w*|setup|profil\w*|profile|entegrasyon\w*|integration|"
          r"bağlantı\w*|connection|token|oauth|auth\w*|api|sdk)")
_BROKEN = (r"(?:bozuk|çalışmıyor|erişemiyor|ulaşamıyor|geçersiz|is broken|broken|not working|"
           r"cannot (?:reach|access)|can't (?:reach|access))")

_AGENT_PATTERNS = [
    re.compile(p, re.I) for p in (
        r"~/\.flowly\b", r"\.flowly/", r"\bMEMORY\.md\b", r"\bSOUL\.md\b",
        r"\bUSER\.md\b", r"\bAGENTS\.md\b", r"\bsystem prompt\b", r"\bsistem istem",
        r"\bmemory_append\b", r"\bsend_file\b", r"\bwrite_file\b", r"\bread_file\b",
        r"\bedit_file\b", r"\bknowledge_graph\b",
        # The state of its own tools: true today, wrong after one install.
        r"\bno module named\b",
        r"\b(?:sdk|module|modül|package|paket)\w*\s+(?:is\s+)?(?:not installed|kurulu değil|yüklü değil)",
        r"\b(?:integration|entegrasyon)\w*\s+(?:(?:is|şu anda|currently|right now)\s+)*"
        r"(?:not working|broken|çalışmıyor)",
        # Rules for its own conduct with its tools.
        r"\btool/action\b", r"\baraç/eylem\b", r"\binternal tool\b", r"\btool (?:telemetry|usage)\b",
        # A setup that is broken today, and what to do until it is fixed: a
        # named agent kept "Gmail access is broken on the setup side" for a
        # month after one failed try (2026-11-10).
        rf"\b{_SETUP}\b[^.!?\n]{{0,80}}?\b{_BROKEN}",
        rf"\b{_BROKEN}\b[^.!?\n]{{0,40}}?\b{_SETUP}\b",
        r"\bdüzel(?:tilene|ene)\s+kadar\b",
        r"\buntil\s+(?:the\s+)?[\w\- ]{0,40}?\s+(?:is|are|gets?)\s+(?:fixed|repaired|working(?:\s+again)?|back)\b",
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
    stated = (proposal.stated or "").strip().lower() == STATED
    # The quote, not the whole message: "masam 25 mm, bu askıyı ona göre
    # tasarla" states the desk in the part the memory rests on.
    if stated and asks_for_one_task(proposal.quote):
        stated = False  # "print this at 0.12 mm" is not "prefers 0.12 mm"
    if not supports(proposal.quote, text, inferred=not stated):
        return Verdict(DROP, UNSUPPORTED, **verdict_base)
    if not numbers_said(text, found.text):
        return Verdict(DROP, UNSUPPORTED, **verdict_base)

    # 2. Not about the agent itself.
    if is_about_agent(text, tool_names):
        return Verdict(DROP, ABOUT_AGENT, **verdict_base)

    # 3. Durability.
    durability = (proposal.durability or "lasting").strip().lower()
    if durability not in ("lasting", "season"):
        return Verdict(DROP, NOT_LASTING, **verdict_base)
    bound = time_bound(text)
    if bound == "day":
        return Verdict(DROP, NOT_LASTING, **verdict_base)
    if bound == "season":
        durability = "season"
    valid_to = None
    if durability == "season":
        valid_to = (now + timedelta(days=SEASON_DAYS)).isoformat(timespec="seconds")

    # Files and paths belong to the task they came up in. Only the owner
    # stating one as standing ("my vault is at …") makes it memory.
    if not stated and is_work_detail(text):
        return Verdict(DROP, WORK_DETAIL, **verdict_base)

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
