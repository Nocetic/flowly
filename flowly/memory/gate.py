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
becomes active, sensitive or not, and is never asked about; what the agent
inferred waits for the owner's review. Only a secret (a password, a key)
always waits.

**The owner's word always lands.** Once the quote is found in the owner's own
message and the item is not junk, a stated item is never dropped for its
form: a number written another way ("iki" / "2", "9'da" / "09:00") counts, and
where the writer's wording cannot be checked against the quote (another
language, a number the owner did not write) the owner's own words are kept as
the memory instead (``Verdict.text``).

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
SECRET = "secret_not_kept"   # a password or key: the vault keeps those, memory never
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
    # The words to store when they are not the proposal's: the owner's own
    # quote, or the proposal with "today" written as its date. Empty: store
    # the proposal's text.
    text: str = ""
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

# Number words, folded. "bir" and "on" are also ordinary words: counting them
# only widens what the owner is taken to have said, never narrows it.
_NUMBER_WORDS = {
    "sifir": 0, "bir": 1, "iki": 2, "uc": 3, "dort": 4, "bes": 5, "alti": 6, "yedi": 7,
    "sekiz": 8, "dokuz": 9, "on": 10, "yirmi": 20, "otuz": 30, "kirk": 40, "elli": 50,
    "altmis": 60, "yetmis": 70, "seksen": 80, "doksan": 90, "yuz": 100, "bin": 1000,
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7,
    "eight": 8, "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13,
    "fourteen": 14, "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18,
    "nineteen": 19, "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60,
    "seventy": 70, "eighty": 80, "ninety": 90, "hundred": 100, "thousand": 1000,
}
# "9:00", "9.00", "25,00": the zeros say nothing. "1.000" (a thousand) is left.
_TRAILING_ZEROS = re.compile(r"(?<![\d.,:])(\d+)[.,:]0{1,2}(?!\d)")
_CLOCK = re.compile(r"(?<![\d.,:])(\d{1,2})[:.]\d{2}(?!\d)")


def _plain(number: str) -> str:
    """"09" and "9" are one number."""
    return str(int(number)) if number.isdigit() else number


def _numbers(text: str) -> set[str]:
    text = _TRAILING_ZEROS.sub(r"\1", text or "")
    return {_plain(n.replace(",", ".")) for n in _BARE_NUMBER.findall(fold(text))}


def _numbers_in_words(folded: str) -> set[str]:
    """Numbers written out: "yirmi beş" is 25, "bin dokuz yüz doksan iki" 1992."""
    out: set[str] = set()
    total = current = 0
    running = False
    for word in folded.split() + [""]:
        value = _NUMBER_WORDS.get(word)
        if value is None:
            if running:
                out.add(str(total + current))
            total = current = 0
            running = False
            continue
        out.add(str(value))
        running = True
        if value == 100:
            current = (current or 1) * 100
        elif value == 1000:
            total += (current or 1) * 1000
            current = 0
        else:
            current += value
    return out


def _owner_numbers(owner_line: str) -> set[str]:
    line = _TRAILING_ZEROS.sub(r"\1", owner_words(owner_line))
    folded = fold(line)
    return {_plain(n) for n in _NUMBER.findall(folded)} | _numbers_in_words(folded)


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


def numbers_said(text: str, owner_line: str, sent: Optional[datetime] = None) -> bool:
    """Every number in the memory is one the owner gave in that line.

    A number is the easiest thing to take from the agent's side: the company
    number it looked up, a date it worked out, hours it guessed. The owner's
    number may be written another way: in words ("iki" for 2), as a clock
    ("9'da" for 09:00, "akşam 8" for 20:00), as a short year ("92" for 1992),
    with a comma or a point. The date the owner wrote on is theirs too."""
    said = _owner_numbers(owner_line) | _own_dates(sent)
    # "20 Şubat'ta" written as "20 February 2027": the year of the next such
    # day is the owner's too (only that year: "2019" is still the agent's).
    upcoming = _plan_date(fold(owner_line or ""), sent or datetime.now(timezone.utc))
    if upcoming is not None:
        said = said | {str(upcoming.year)}
    clock_hours = {_plain(h) for h in _CLOCK.findall(text or "")}
    for number in _numbers(text):
        if number in said:  # the owner's "25mm" holds the memory's "25 mm"
            continue
        if number.isdigit():
            value = int(number)
            if number in clock_hours and 13 <= value <= 23 and str(value - 12) in said:
                continue  # "akşam 8" → 20:00
            if 1900 <= value <= 2099 and (str(value % 100) in said or f"{value % 100:02d}" in said):
                continue  # "92 doğumluyum" → 1992
        return False
    return True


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
# that rests on this week or month, or on a plan with a date, holds until
# then. Matched on the folded claim (never the quote: "from tomorrow on,
# always…" is lasting). Whole words only, written folded: "dun" is not
# "Duncan", "bu ay" is not "bu ayakkabı". Turkish endings that keep the
# meaning are listed.
_DAY_BOUND = re.compile(
    r"\b(?:bugun(?:ku|un|e|den|luk)?|yarin(?:ki|in|a|dan)?|dun(?:ku|un|den)?|"
    r"bu (?:aksam|gece|sabah)(?:ki)?|"
    r"today|tomorrow|yesterday|tonight|this (?:morning|evening|afternoon))\b"
)
_WEEKDAY = (r"(?:pazartesi|sali|carsamba|persembe|cuma|cumartesi|pazar|"
            r"monday|tuesday|wednesday|thursday|friday|saturday|sunday)")
_SEASON_BOUND = re.compile(
    r"\b(?:bu hafta(?:ki|ya|da|dan|sonu)?|haftaya|gelecek hafta(?:ki|ya)?|"
    r"bu ay(?:ki|da|dan|in)?|gelecek ay(?:ki|da)?|"
    r"this (?:week|month)|next (?:week|month)|"
    # Temporary by the owner's own word.
    r"simdilik|gecici olarak|for now|for the time being|temporarily)\b"
)
# A plan: a weekday, "next …", "in N days". Shorter than a season.
_PLAN_BOUND = re.compile(
    rf"\b(?:{_WEEKDAY}(?: gunu| gunune| gecesi| aksami| sabahi)?|"
    r"onumuzdeki \w+|gelecek \w+|next \w+|"
    r"\d+ (?:gun|hafta|ay) sonra|in \d+ (?:days?|weeks?|months?))\b"
)
_IN_N = re.compile(r"\b(?:(\d+) (gun|hafta|ay) sonra|in (\d+) (day|week|month)s?)\b")
# A habit that names a day ("today's news every morning", "on Fridays") lasts.
_RECURRING = re.compile(
    r"\b(?:every|each|daily|weekly|always|whenever|usually|"
    r"her (?:gun|sabah|aksam|gece|hafta|ay|yil|sene|pazartesi|sali|carsamba|persembe|cuma|"
    r"cumartesi|pazar)\w*|"
    r"hergun|her zaman|hep|surekli|genelde|genellikle|"
    r"(?:pazartesi|sali|carsamba|persembe|cuma|cumartesi|pazar)(?:leri|lari)|"
    r"(?:pazartesi|sali|carsamba|persembe|cuma|cumartesi|pazar) gunleri|"
    r"(?:mon|tues|wednes|thurs|fri|satur|sun)days)\b"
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

_MONTHS = {
    "ocak": 1, "subat": 2, "mart": 3, "nisan": 4, "mayis": 5, "haziran": 6, "temmuz": 7,
    "agustos": 8, "eylul": 9, "ekim": 10, "kasim": 11, "aralik": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6, "july": 7,
    "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "jun": 6, "jul": 7, "aug": 8, "sep": 9,
    "sept": 9, "oct": 10, "nov": 11, "dec": 12,
}
_MONTH = "(?:" + "|".join(sorted(_MONTHS, key=len, reverse=True)) + ")"
# "15 Aralık'ta" folds to "15 aralik ta"; "March 3rd" to "march 3rd".
_DATE = re.compile(
    rf"\b(?:(\d{{1,2}}) ({_MONTH})\b|({_MONTH}) (\d{{1,2}})(?:st|nd|rd|th)?\b|"
    r"(\d{4}) (\d{1,2}) (\d{1,2})\b)"
)
# What a date belongs to when it is not a plan: a birthday, a start, a past
# event. (A past-tense verb is checked apart.)
_DATE_ANCHOR = re.compile(
    r"\b(?:dogum\w*|dogdu\w*|yildonumu\w*|yas gunu\w*|birthday|born|anniversary|"
    r"itibariyla|itibaren|beri|den beri|dan beri|since|as of|from)\b"
)
# A finished event, however it is dated: "sigarayı bıraktı", "quit", "evlendi".
_PAST = re.compile(
    r"\b(?:\w{2,}(?:d[iu]|t[iu])(?:m|n|k|niz|nuz|ler|lar)?|\w{2,}m[iu]s(?:ti|tu)?|"
    r"\w{3,}ed|quit|got|began|left|became|bought|sold|met|went|gave|took|made|broke|lost|"
    r"won|found|was|were)\b"
)
# Today and yesterday, as the owner or the memory writes them (not folded).
_PAST_DAY_WORD = re.compile(r"(?<!\w)(bugün|dün|today|yesterday)(?!\w)", re.I)
_FUTURE_DAY = re.compile(
    r"\b(?:yarin(?:ki|in|a|dan)?|bu (?:aksam|gece)(?:ki)?|tomorrow|tonight|this evening)\b"
)


def _plan_date(folded: str, sent: datetime) -> Optional[datetime]:
    """The day a dated claim points at, when it lies after ``sent``."""
    for day, month, month2, day2, year, ymonth, yday in _DATE.findall(folded):
        try:
            if year:
                found = sent.replace(year=int(year), month=int(ymonth), day=int(yday))
            else:
                found = sent.replace(month=_MONTHS[month or month2], day=int(day or day2))
                if found.date() < sent.date() - timedelta(days=1):
                    found = found.replace(year=found.year + 1)  # the next one
        except (ValueError, KeyError):
            continue
        if found.date() > sent.date():
            return found
    return None


def _days_ahead(folded: str, sent: datetime) -> Optional[int]:
    """How many days after ``sent`` a date the claim names is, when that is
    yesterday, today or tomorrow."""
    for day, month, month2, day2, year, ymonth, yday in _DATE.findall(folded):
        try:
            if year:
                found = sent.replace(year=int(year), month=int(ymonth), day=int(yday))
            else:
                found = sent.replace(month=_MONTHS[month or month2], day=int(day or day2))
        except (ValueError, KeyError):
            continue
        ahead = (found.date() - sent.date()).days
        if ahead in (-1, 0, 1):
            return ahead
    return None


_WEEKDAYS = {"pazartesi": 0, "cumartesi": 5, "carsamba": 2, "persembe": 3, "sali": 1, "cuma": 4,
             "pazar": 6, "monday": 0, "tuesday": 1, "wednesday": 2, "thursday": 3, "friday": 4,
             "saturday": 5, "sunday": 6}
_WEEKDAY_WORD = re.compile(r"\b(" + "|".join(_WEEKDAYS) + r")\w*")


def _soonest_day(folded: str, sent: datetime) -> Optional[int]:
    """How many days after ``sent`` the nearest day a plan names is: a
    weekday (the next one, today counting) or a date."""
    found = []
    for match in _WEEKDAY_WORD.finditer(folded):
        found.append((_WEEKDAYS[match.group(1)] - sent.weekday()) % 7)
    dated = _plan_date(folded, sent)
    if dated is not None:
        found.append((dated.date() - sent.date()).days)
    ahead = _days_ahead(folded, sent)
    if ahead is not None:
        found.append(ahead)
    return min(found) if found else None


_PLAN_PAST = re.compile(
    r"\b(?:\w{2,}(?:d[iu]|t[iu])(?:m|n|k|niz|nuz|ler|lar)?|\w{3,}ed|went|was|were|met|took|"
    r"attended|flew|visited|had)\b"
)


def plan_ends(quote: str, sent: datetime) -> Optional[str]:
    """When a dated plan the owner named ("20 Şubat'ta erasmus mülakatım var")
    stops being true, or None when the line names no future date."""
    folded = fold(quote or "")
    dated = _plan_date(folded, sent)
    # A past line ("20 Şubat'ta konferansa gittim") is not a plan. The "-miş"
    # reading of the past is left out here: it takes names ("erasmus") for verbs.
    # "mülakatım var" is "I have an interview", not a past "-tım".
    if dated is None or _PLAN_PAST.search(re.sub(r"\w+ (?:var|yok)\b", " ", folded)):
        return None
    return (dated + _AFTER_PLAN).isoformat(timespec="seconds")


def time_bound(text: str, sent: Optional[datetime] = None) -> str:
    """"day", "season" or "" for a claim's own time words. A plan ("on Friday",
    "in 2 days", "15 Aralık'ta … var") is a season: see :func:`expiry`."""
    folded = fold(text)
    if _RECURRING.search(folded):
        return ""
    if _RULE.search(folded):
        folded = _NOWADAYS.sub(" ", folded)
    if _DAY_BOUND.search(folded):
        return "day"
    # "Tomorrow" written as its date is still tomorrow: a writer that turns
    # "yarın reklam çekeceğiz" into "2026-12-12'de reklam çekecek" has not
    # made a plan worth keeping, nor has "… 2026-12-12 için iptal etti".
    # Today's or yesterday's date is a one-day note unless something
    # happened on it ("2026-12-13 günü sigarayı bıraktı" lasts).
    if _DATE.search(folded) and not _DATE_ANCHOR.search(folded):
        ahead = _days_ahead(folded, sent or datetime.now(timezone.utc))
        if ahead == 1 or (ahead is not None and ahead <= 0 and not _PAST.search(folded)):
            return "day"
    if _SEASON_BOUND.search(folded) or _PLAN_BOUND.search(folded):
        return "season"
    if (_DATE.search(folded) and not _DATE_ANCHOR.search(folded) and not _PAST.search(folded)
            and _plan_date(folded, sent or datetime.now(timezone.utc)) is not None):
        return "season"
    return ""


PLAN_DAYS = 14
_AFTER_PLAN = timedelta(days=3)


def expiry(text: str, sent: datetime) -> datetime:
    """When a season claim stops being true: a few days after the plan it
    names, else a season from the day it was said."""
    folded = fold(text)
    if _SEASON_BOUND.search(folded):
        return sent + timedelta(days=SEASON_DAYS)
    within = _IN_N.search(folded)
    if within:
        count = int(within.group(1) or within.group(3))
        unit = (within.group(2) or within.group(4))[0]  # gun/day, hafta/week, ay/month
        days = count * {"g": 1, "d": 1, "h": 7, "w": 7, "a": 30, "m": 30}[unit]
        return sent + timedelta(days=days) + _AFTER_PLAN
    dated = _plan_date(folded, sent)
    if dated is not None and not _DATE_ANCHOR.search(folded):
        return dated + _AFTER_PLAN
    if _PLAN_BOUND.search(folded):
        return sent + timedelta(days=PLAN_DAYS)
    return sent + timedelta(days=SEASON_DAYS)


def is_past_event(text: str) -> bool:
    """"Sigarayı bugün bıraktı": something that happened, on a day that is now
    a date. (Not "bugün evde internet kesik": that is how today is.)"""
    folded = fold(text)
    return bool(_PAST.search(folded)) and not _FUTURE_DAY.search(folded)


def with_dates(text: str, sent: datetime) -> str:
    """"today" and "yesterday" written as the date they were."""
    def swap(match: "re.Match[str]") -> str:
        word = match.group(1).casefold()
        day = sent - timedelta(days=1) if word in ("dün", "yesterday") else sent
        stamp = day.strftime("%Y-%m-%d")
        return f"on {stamp}" if word in ("today", "yesterday") else f"{stamp} günü"
    return _PAST_DAY_WORD.sub(swap, text)


# Work that is done: a status, not something about the owner. Turkish passive
# and "bitti" stand alone; an active or English verb needs the piece of work.
_ARTIFACT = (r"(?:rapor\w*|tasarim\w*|afis\w*|dosya\w*|taslak\w*|video\w*|sunum\w*|model\w*|"
             r"baski\w*|aski\w*|gorev\w*|fatura\w*|e ?posta\w*|mail\w*|"
             r"report|design|poster|file|draft|video|deck|presentation|model|print|task|"
             r"invoice|email|document|pr|pull request|build)")
_DONE = re.compile(
    r"\b(?:bitti|tamamlandi|gonderildi|teslim edildi|yayinlandi|basildi|yuklendi|"
    rf"(?:bitirdi\w*|tamamladi\w*|gonderdi\w*|bastim|basti)\b.{{0,60}}?\b{_ARTIFACT}|"
    rf"{_ARTIFACT}\b.{{0,60}}?\b(?:bitirdi\w*|tamamladi\w*|gonderdi\w*|bastim|basti)|"
    rf"(?:finished|completed|sent|delivered|submitted|shipped|uploaded)\b.{{0,60}}?\b{_ARTIFACT}|"
    rf"{_ARTIFACT}\b.{{0,60}}?\b(?:is|was|has been|are|were) (?:done|finished|completed|sent|"
    r"delivered|submitted|shipped|uploaded))\b"
)


def is_finished_work(text: str) -> bool:
    folded = fold(text)
    return bool(_DONE.search(folded)) and not _RECURRING.search(folded)


# -- one task, not a standing statement --------------------------------------

# A request that points at one thing ("print this hanger at 0.12", "bu askıyı
# bas", "şunu gönderir misin") asks for a task; what the agent draws from it
# is an inference, however sure it sounds. Pointing alone decides nothing:
# "bu evde iki kedim var", "this is my work email" are plain statements.
# Idioms that only look like pointing are not ("bu arada", "bu kadar").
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
# How a request is put. Turkish ends a clause with the bare verb ("… bas",
# "… gönder") or asks with "-r mısın"; English starts with the verb.
_ASKING = re.compile(
    r"\b(?:misin|musun|misiniz|musunuz|lutfen|please|can you|could you|would you|will you|"
    r"lets|let s|help me|i need you to|i want you to)\b"
)
_TR_IMPERATIVES = frozenset("""
bas yap et yaz ciz kur sil ekle cikar gonder at ver al bak bul ara tara oku ac kapat kaydet
kopyala tasi cevir duzelt duzenle guncelle hazirla olustur uret tasarla hesapla ozetle
paylas indir yukle calistir dene olc kucult buyut degistir yazdir bastir goster anlat
soyle kes birlestir ayir sirala listele temizle yolla ilet planla ayarla tamamla bitir
baslat durdur yenile kisalt uzat arastir incele boya parlat yapistir karsilastir
hizlandir yavaslat sadelestir iyilestir gelistir donustur yerlestir hizala ortala dondur
kirp sikistir onar sec isaretle hatirlat grupla doldur bosalt esitle yedekle sifirla
bildir kaldir renklendir
""".split())
_TR_POLITE = re.compile(r"(?:in|un|iniz|unuz|sana|sene|iver)$")
_EN_IMPERATIVES = frozenset("""
make print design create build write send fix convert export resize scale generate draw
render open check review summarize summarise translate update add remove delete change set
put give show tell find search look run save move rename schedule book order email remind
turn shrink enlarge crop cut merge split sort list clean test try compute calculate draft
prepare upload download install plan arrange finish start stop refresh shorten extend
""".split())
_EN_LEAD = frozenset("please and then now also just so ok okay".split())
_CLAUSE = re.compile(r"[,.;:!?\n]+")


def is_request(quote: str) -> bool:
    """True when the owner's line asks for something: a question, or a clause
    put as a command."""
    if "?" in (quote or "") or _ASKING.search(fold(quote)):
        return True
    for clause in _CLAUSE.split(quote or ""):
        words = fold(clause).split()
        if not words:
            continue
        last = words[-1]
        if last in _TR_IMPERATIVES or _TR_POLITE.sub("", last) in _TR_IMPERATIVES:
            return True
        lead = next((w for w in words if w not in _EN_LEAD), "")
        if lead in _EN_IMPERATIVES:
            return True
    return False


# The owner going along with what the agent offered: "ilk dediğin iyi, o
# olsun", "go with the second one", "önerdiğin olsun". What they chose is the
# agent's words, for the job at hand: not a preference of theirs.
_TO_AGENTS_OPTION = re.compile(
    r"\b(?:dedigin\w*|onerdigin\w*|soyledigin\w*|yazdigin\w*|sundugun\w*|"
    r"ilk\w*|ikinci\w*|ucuncu\w*|dorduncu\w*|sonuncu\w*|"
    r"first|second|third|fourth|last one|that one|this one|the one|"
    r"your (?:first|second|idea|suggestion|pick|option)|option \d)\b"
)
_GOING_ALONG = re.compile(
    r"\b(?:olsun|iyi|guzel|tamam|evet|sec\w*|al(?:alim|iyorum)?|go with|pick|take|"
    r"let s do|lets do|sounds good|yes|yeah|yep|ok|okay|sure|works|fine)\b"
)


def is_acceptance(quote: str) -> bool:
    """The owner's line only goes along with one of the agent's options."""
    folded = fold(quote or "")
    if not folded or _STANDING.search(folded) or len(folded.split()) > 10:
        return False
    return bool(_TO_AGENTS_OPTION.search(folded)) and bool(_GOING_ALONG.search(folded))


# A name or title the memory puts in quotes: "Sessiz Kat", 'sen'.
_QUOTED = re.compile(r"[\"“”«»]([^\"“”«»]{2,60})[\"“”«»]|(?<!\w)'([^'\n]{2,60})'(?!\w)")


def quoted_words_said(text: str, owner_messages: Sequence["OwnerMessage"]) -> bool:
    """Every word the memory puts in quotes is one the owner wrote. A name in
    quotes the owner never typed ("Sessiz Kat", from the agent's own list) is
    the agent's."""
    said = {w for m in owner_messages for w in fold(m.text).split()}
    for match in _QUOTED.finditer(text or ""):
        for word in fold(match.group(1) or match.group(2) or "").split():
            if len(word) < 2 or word in said:
                continue
            from flowly.memory.match import same_word

            if not any(same_word(word, w) for w in said):
                return False
    return True


def asks_for_one_task(quote: str) -> bool:
    """True when the owner's line asks for something about one thing at hand
    and says nothing standing."""
    folded = fold(quote)
    if _STANDING.search(folded):
        return False
    return bool(_POINTING.search(_POINTING_IDIOMS.sub(" ", folded))) and is_request(quote)


# The owner speaking of themselves: "içerim", "yaşıyorum", "kedim var", "my".
_FIRST_PERSON = re.compile(
    r"\b(?:ben|benim|bana|beni|biz|bizim|var|yok|i|im|ive|id|my|mine|me|we|our|"
    r"\w+(?:iyorum|uyorum)|\w{2,}(?:arim|erim|irim|urum)|\w{2,}(?:dim|tim|dum|tum)|"
    r"\w+(?:acagim|ecegim)|\w{3,}(?:yim|yum)|"
    # Something of theirs: "eşimin", "kızım", "masamda", "annemle".
    r"\w{2,}[aeiou]m(?:in|un|i|u|e|a|de|da|den|dan|la|le)?)\b"
)


def is_statement(quote: str) -> bool:
    """The owner's line can stand as a memory in its own words: it says
    something (two content words, or one and a number), and either puts it as
    standing ("always answer short") or speaks of the owner and is not a
    request. Chatter ("şirket no bul boşver") is neither."""
    if len(_stems(quote)) < 2:
        return False
    folded = fold(quote)
    if _STANDING.search(folded) or _RECURRING.search(folded):
        return True
    return bool(_FIRST_PERSON.search(folded)) and not is_request(quote)


# -- about the agent --------------------------------------------------------

# What a setup is made of, and how it is broken (one clause holds both).
_SETUP = (r"(?:erişim\w*|access|kurulum\w*|setup|profil\w*|profile|entegrasyon\w*|integration|"
          r"bağlantı\w*|connection|token|oauth|auth\w*|api|sdk)")
_BROKEN = (r"(?:bozuk|çalışmıyor|erişemiyor|ulaşamıyor|geçersiz|is broken|broken|not working|"
           r"cannot (?:reach|access)|can't (?:reach|access))")
# The services an agent works through, and how one of them is failing today.
# The owner's own things are not here: a laptop, the internet at home.
_SERVICE = (r"(?:gmail|e-?posta|e-?mail|takvim|calendar|slack|discord|telegram|whatsapp|imessage|"
            r"notion|drive|github|browser|tarayıcı|terminal|shell|web search|web araması|mcp|"
            r"codex|claude code|plugin|eklenti|tool|skill|beceri|gateway|relay|webhook|cron)")
_FAULT = (r"(?:bozuk|çalışmıyor|hata veriyor|başarısız|erişemiyor|ulaşamıyor|keeps failing|"
          r"is failing|fails|failing|failed|not working|broken|is down|down again|unavailable|"
          r"timing out|times out|crash\w*|çök\w*)")
# Names that say what a tool does, not which service it is.
_GENERIC_TOOL_WORDS = frozenset("""
send read write edit list find make create delete update open close memory file files
image video audio text data task goal note plan user show view play stop start check
search fetch load save exec call message knowledge schedule remind agent flowly
""".split())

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
        # A service it works through that is failing: "Browser tool keeps
        # failing", "Web araması çalışmıyor", "Calendar integration is down".
        rf"\b{_SERVICE}\w*\b[^.!?\n]{{0,80}}?\b{_FAULT}",
        rf"\b{_FAULT}\b[^.!?\n]{{0,40}}?\b{_SERVICE}",
        r"\bworkaround\b", r"\bgeçici çözüm\b",
        # What the agent cannot do: "Ajan dosya gönderemiyor", "you can't open links".
        r"\b(?:ajan|asistan|agent|assistant|bot)\b[^.!?\n]{0,60}?"
        r"(?:\w+(?:emiyor|amıyor|emez|amaz)\b|\bcannot\b|\bcan't\b|\bcan not\b|\bunable to\b)",
        r"\byou (?:can't|cannot|can not|are unable to|aren't able to)\b",
        r"\b\w+(?:emiyorsun|amıyorsun|emezsin|amazsın)\b",
    )
]


# -- which layer a memory lives in ------------------------------------------------

_REPLY_STYLE = re.compile(
    r"\b(?:cevap\w*|yanit\w*|answer\w*|repl(?:y|ies)\w*|respon[ds]\w*|"
    r"konus\w*|hitap\w*|speak\w*|talk\w*|"
    r"(?:call|address) (?:me|him|her|them)\b|"
    r"(?:bana|ona|onunla|kendisine|kendisiyle) \w+ (?:de|soyle|yaz|konus|hitap et)\w*)"
)
_IDENTITY = re.compile(
    r"^(?:(?:owner s|user s|kullanicinin|sahibinin|his|her|their) )?"
    r"(?:adi|ismi|tam adi|name)\b|"
    r"\b(?:saat dilimi|time ?zone|ana dili|native language|mother tongue|"
    r"lives in|based in|is from|dogum tarihi|date of birth|born on|birthday is|"
    r"(?:call|address) (?:me|him|her|them)|\w+ diye (?:hitap|seslen)\w*)\b|"
    r"\w+ (?:da|de|ta|te) (?:yasiyor|oturuyor|ikamet ediyor)\b"
)
_MAIN_PROJECT = re.compile(
    r"\b(?:ana proje\w*|asil proje\w*|main project|primary project|current project|"
    r"su an(?:da|ki)? \w* ?(?:uzerinde calisiyor|gelistiriyor)|currently (?:building|working on))\b"
)
_REPLY_MANNER = re.compile(
    r"\b(?:kisa\w*|uzun\w*|net|oz|madde\w*|bullet\w*|liste\w*|dil\w*|language|turkce|ingilizce|"
    r"english|turkish|ton\w*|tone|uslup|resmi|samimi|formal|casual|informal|emoji\w*|short\w*|"
    r"concise|brief\w*|detay\w*|detail\w*|sen|siz|sizli|senli)\b"
)
_DATED_NOTE = re.compile(r"^\d{4} \d{2} \d{2}\b")
_PROFILE_MAX_CHARS = 200
_RULE_WORD = re.compile(
    r"\b(?:always|never|from now on|every time|her zaman|hicbir zaman|asla|bundan sonra|"
    r"her seferinde)\b"
)


def tier_for(text: str, *, kind: str = "", quote: str = "") -> str:
    """``profile`` (in every turn) or ``log`` (found when a message needs it).

    The profile is small and must hold what no message will ask for by
    name: how the owner wants to be answered and addressed, a rule they gave
    the agent ("from now on …", said as an order), who they are (name,
    language, time zone, where they live, birth date), and their main
    project. Everything else is found by search. Decided in code, the same
    for chat, calls and learning, so a standing rule never depends on a
    message happening to share a word with it."""
    folded, said = fold(text), fold(quote)
    if kind == "profile":
        return "profile"
    # A rule is one short sentence. A long or dated note that happens to say
    # "reply" (a test log, a posting plan) is a record, not a rule.
    if len(folded) > _PROFILE_MAX_CHARS or _DATED_NOTE.match(folded):
        return "log"
    if _IDENTITY.search(folded) or _MAIN_PROJECT.search(folded):
        return "profile"
    if _REPLY_STYLE.search(folded) and (_REPLY_MANNER.search(folded) or _RULE_WORD.search(folded)):
        return "profile"
    # "From now on …", said to the agent: an order, or at least not a
    # sentence about themselves ("her zaman erken kalkarım" is a habit).
    if said and _RULE_WORD.search(said) and (is_request(said) or not _FIRST_PERSON.search(said)):
        return "profile"
    return "log"


def is_about_agent(text: str, tool_names: Iterable[str] = ()) -> bool:
    """True when a candidate describes the agent itself rather than the owner:
    its own files, prompt or tools. Tool names count only in their exact
    snake_case form, so the owner saying "use Sculta" is not caught by a tool
    called ``sculta_export``."""
    if any(p.search(text or "") for p in _AGENT_PATTERNS):
        return True
    lowered = (text or "").lower()
    failing = re.search(_FAULT, lowered) is not None
    for name in tool_names:
        name = (name or "").lower()
        if "_" in name and len(name) >= 5 and re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", lowered):
            return True
        # A tool's own service, failing: "Sculta bozuk" with a tool called
        # ``sculta_export``. The name alone is the owner's to use.
        service = name.split("_", 1)[0]
        if (failing and len(service) >= 4 and service not in _GENERIC_TOOL_WORDS
                and re.search(rf"(?<![\w]){re.escape(service)}", lowered)):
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


# Words that turn a statement around. Turkish also negates inside the verb
# ("içiyor" / "içmiyor").
_NEGATION = re.compile(
    r"\b(?:degil|yok|asla|hic|haric|not|no|never|without|dont|doesnt|isnt|wont|cant|"
    r"\w{2,}(?:miyor|muyor|mez|maz|mem|mam|medi|madi))\b"
)


def same_claim(a: str, b: str) -> bool:
    """False when two close wordings cannot be one claim: a different number
    ("25 mm" / "28 mm") or one of them negated. A corrected value is a new
    statement, not the one that was turned down."""
    if _numbers(a) != _numbers(b):
        return False
    return bool(_NEGATION.search(fold(a))) == bool(_NEGATION.search(fold(b)))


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
    """A password, PIN or key is in these words: one said in a sentence, or a
    token of a known shape."""
    from flowly.memory.governance import scrub

    return scrub(text or "") != (text or "")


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
    # the secrets vault keeps those (request_secret). Marked secret by the
    # writer, or holding one in its words whatever the writer said.
    if (proposal.privacy_level or "normal") == "secret" or holds_credential(text):
        return Verdict(DROP, SECRET)

    # 1. Evidence: the owner's own words.
    found = find_quote(proposal.quote, owner_messages, proposal.quote_message_id)
    if found is None:
        return Verdict(DROP, NO_EVIDENCE)
    verdict_base = dict(evidence_message_id=found.id, evidence_timestamp=found.timestamp)
    sent = (datetime.fromtimestamp(found.timestamp, timezone.utc).astimezone()
            if found.timestamp else now)
    stated = (proposal.stated or "").strip().lower() == STATED
    # The quote, not the whole message: "masam 25 mm, bu askıyı ona göre
    # tasarla" states the desk in the part the memory rests on.
    if stated and asks_for_one_task(proposal.quote):
        stated = False  # "print this at 0.12 mm" is not "prefers 0.12 mm"
    kept = ""  # the words to store when they are not the proposal's
    # A number the owner never gave is the agent's: the company number it
    # looked up, a date it worked out.
    if not numbers_said(text, found.text, sent):
        return Verdict(DROP, UNSUPPORTED, **verdict_base)
    # Going along with the agent's suggestion is a choice for the job at hand,
    # in the agent's words: neither memory nor a question.
    if is_acceptance(proposal.quote):
        return Verdict(DROP, NOT_LASTING, **verdict_base)
    if not quoted_words_said(text, owner_messages):
        return Verdict(DROP, UNSUPPORTED, **verdict_base)
    if not supports(proposal.quote, text, inferred=not stated):
        # The owner did say something standing, and the writer's wording
        # cannot be checked against it (another language): their own words
        # are the memory.
        if not (stated and is_statement(proposal.quote)):
            return Verdict(DROP, UNSUPPORTED, **verdict_base)
        text = kept = " ".join(proposal.quote.replace("…", " ").replace("...", " ").split())
    verdict_base["text"] = kept

    # A conclusion drawn from a line that only asks for one job, or only
    # tells of one day ("yarın reklam çekeceğiz" → "works in marketing"), is
    # a guess from the task at hand: not memory, and not worth a question.
    if not stated and (asks_for_one_task(proposal.quote)
                       or (is_request(proposal.quote) and not is_statement(proposal.quote))
                       or time_bound(proposal.quote, sent) == "day"):
        return Verdict(DROP, NOT_LASTING, **verdict_base)

    # 2. Not about the agent itself.
    if is_about_agent(text, tool_names):
        return Verdict(DROP, ABOUT_AGENT, **verdict_base)

    # 3. Durability.
    durability = (proposal.durability or "lasting").strip().lower()
    if durability not in ("lasting", "season"):
        return Verdict(DROP, NOT_LASTING, **verdict_base)
    if is_finished_work(text):
        return Verdict(DROP, NOT_LASTING, **verdict_base)
    bound = time_bound(text, sent)
    # "client call tomorrow at 10" written as "a client call on Monday at
    # 10:00" is still tomorrow's: a plan the owner gave as today's or
    # tomorrow's news, whose day is no further off than that.
    if bound == "season" and time_bound(proposal.quote, sent) == "day":
        soonest = _soonest_day(fold(text), sent)
        if soonest is not None and soonest <= 1:
            return Verdict(DROP, NOT_LASTING, **verdict_base)
    if bound == "day":
        # "Sigarayı bugün bıraktı" happened, and lasts: the day becomes its
        # date. "Bugün evde internet kesik" and tomorrow's plan do not.
        dated = with_dates(text, sent) if stated and is_past_event(text) else text
        if time_bound(dated, sent) == "day":
            return Verdict(DROP, NOT_LASTING, **verdict_base)
        text = verdict_base["text"] = dated
        bound = ""
    valid_to = None
    if bound == "season":
        valid_to = expiry(text, sent).isoformat(timespec="seconds")
    elif durability == "season":
        valid_to = (now + timedelta(days=SEASON_DAYS)).isoformat(timespec="seconds")

    # Files and paths belong to the task they came up in. Only the owner
    # stating one as standing ("my vault is at …") makes it memory.
    # A path named while asking for one job ("save the output to /Users/…")
    # is the job's too, whatever the writer calls it.
    if is_work_detail(text) and not (stated and is_statement(proposal.quote)):
        return Verdict(DROP, WORK_DETAIL, **verdict_base)

    # 4. Rejected before: blocked unless the owner states it again afterwards.
    hit = match_rejection(text, rejected)
    if hit is not None:
        item_id, rejected_at = hit
        restated = stated and found.timestamp and rejected_at and found.timestamp > rejected_at
        if not restated:
            return Verdict(DROP, REJECTED_BEFORE, matched_rejection=item_id, **verdict_base)

    # 5. Decide. Anything the owner stated is memory at once, health and money
    # included: they said it, and asking them again is the question nobody
    # wants. (A secret never got this far.)
    # An import is the owner's own export, but another assistant wrote it:
    # the owner looks it over before any of it counts.
    if proposal.origin == ORIGIN_IMPORT:
        return Verdict(REVIEW, IMPORTED, valid_to=valid_to, **verdict_base)
    if stated:
        return Verdict(ACTIVE, OWNER_STATED, valid_to=valid_to, **verdict_base)
    return Verdict(REVIEW, INFERRED, valid_to=valid_to, **verdict_base)
