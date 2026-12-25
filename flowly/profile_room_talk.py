"""The rules of a group that talks freely: who speaks next, and when it ends.

One message from the owner, and the agents go on among themselves. Nobody may
be watching, so every rule that stops them is decided here, from what was
said and counted, and never by asking a model. Nothing here waits, stores or
sends: ``flowly.profile_rooms`` runs the conversation and asks these questions
between two replies.

What a group keeps for it (``room["freeTalk"]``, its own column in the store)::

    {"replyLimit": 12,            the owner's choice
     "recent": ["2026-…Z", …],    when each turn of the last hour began
     "run": {…}}                  the run that is going, or the last one

A run belongs to the group's run record by ``id``. An older version keeps only
the record, so progress whose id does not match says nothing.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import Any

REPLY_LIMITS = (6, 12, 20)
DEFAULT_REPLY_LIMIT = 12
#: Input and output together, for each reply of the limit. A net under a turn
#: that reads long pages; the reply limit is what ends an ordinary run.
TOKENS_PER_REPLY = 125_000
#: Turns one group may take in any hour, whatever starts them. Messages an app
#: kept while it was offline each start a run when it is back, with nobody there.
HOUR_TURNS = 60
RUN_SECONDS = 30 * 60
TURN_SECONDS = 5 * 60

STOPPED = "stopped"
USER_MESSAGE = "user_message"
NEEDS_USER = "needs_user"
CAP = "cap"
BUDGET = "budget"
TIME = "time"
CIRCLING = "circling"
MEMBER_FAILED = "member_failed"
QUIET = "quiet"
INTERRUPTED = "interrupted"
ERROR = "error"

#: Why a run ended → the run state every version already knows.
END_STATES: dict[str, str] = {
    STOPPED: "aborted", INTERRUPTED: "aborted",
    USER_MESSAGE: "completed", NEEDS_USER: "completed", CAP: "completed", BUDGET: "completed",
    TIME: "completed", CIRCLING: "completed", QUIET: "completed",
    MEMBER_FAILED: "partial", ERROR: "partial",
}

_ASKS_USER_RE = re.compile(r"(?<![\w@])@user\b", re.IGNORECASE)
_CODE_RE = re.compile(r"```[\s\S]*?```|`[^`\n]*`")
_WORD_RE = re.compile(r"\w+")


# ── What is kept ────────────────────────────────────────────────────────────


def _count(value: Any, maximum: int = 2**53 - 1) -> int:
    return min(value, maximum) if isinstance(value, int) and not isinstance(value, bool) and value > 0 else 0


def load(value: Any) -> dict[str, Any] | None:
    """A group's stored settings and progress; ``None`` for a group without them.

    Never raises: a counter that cannot be read starts again, it does not cost
    anybody their conversation.
    """
    if not isinstance(value, dict):
        return None
    limit = value.get("replyLimit")
    talk: dict[str, Any] = {
        "replyLimit": limit if limit in REPLY_LIMITS and not isinstance(limit, bool) else DEFAULT_REPLY_LIMIT,
        "recent": [
            stamp for stamp in (value.get("recent") if isinstance(value.get("recent"), list) else [])
            if _instant(stamp) is not None
        ][-HOUR_TURNS:],
    }
    run = value.get("run")
    if isinstance(run, dict) and isinstance(run.get("id"), str):
        reason = run.get("endReason")
        talk["run"] = {
            "id": run["id"],
            "replyLimit": _count(run.get("replyLimit"), max(REPLY_LIMITS)) or talk["replyLimit"],
            "turns": _count(run.get("turns")),
            "replies": _count(run.get("replies")),
            "tokens": _count(run.get("tokens")),
            "endReason": reason if reason in END_STATES else "",
            "resumeAt": run["resumeAt"] if _instant(run.get("resumeAt")) is not None else "",
        }
    return talk


def new_run(run_id: str, reply_limit: int) -> dict[str, Any]:
    return {
        "id": run_id, "replyLimit": min(reply_limit, max(REPLY_LIMITS)),
        "turns": 0, "replies": 0, "tokens": 0, "endReason": "", "resumeAt": "",
    }


def progress(room: Mapping[str, Any]) -> dict[str, Any] | None:
    """The free-talk side of the group's run record, when they are one run."""
    talk, run = room.get("freeTalk"), room.get("run")
    kept = talk.get("run") if isinstance(talk, dict) else None
    if not isinstance(kept, dict) or not isinstance(run, dict) or kept.get("id") != run.get("id"):
        return None
    return kept


def public_progress(room: Mapping[str, Any]) -> dict[str, Any] | None:
    kept = progress(room)
    return None if kept is None else {
        name: kept[name] for name in ("replyLimit", "turns", "replies", "tokens", "endReason", "resumeAt")
    }


# ── Limits ──────────────────────────────────────────────────────────────────


def _instant(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _stamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def last_hour(recent: Iterable[str], now: datetime) -> list[str]:
    since = now - timedelta(hours=1)
    return [stamp for stamp in recent if (at := _instant(stamp)) is not None and since < at <= now + timedelta(minutes=5)]


def hour_over_until(talk: Mapping[str, Any], now: datetime) -> str:
    """When the group may go on, if it has used up its hour; ``""`` if it has not."""
    recent = last_hour(talk.get("recent") or [], now)
    if len(recent) < HOUR_TURNS:
        return ""
    opens = _instant(recent[-HOUR_TURNS])
    return _stamp((opens or now) + timedelta(hours=1))


def begin_turn(talk: dict[str, Any], run: dict[str, Any], now: datetime) -> None:
    """Count a turn. Stored before the member is called, so a crash or a write
    that fails can never give one back."""
    run["turns"] += 1
    talk["recent"] = [*last_hour(talk.get("recent") or [], now), _stamp(now)][-HOUR_TURNS:]


#: What a turn whose cost nobody reported counts as, at least: a provider that
#: reports none must still reach the ceiling.
UNCOUNTED_TOKENS = TOKENS_PER_REPLY // 5


def own_words(text: str) -> str:
    """What the owner wrote in a message, without what it quotes at its top.

    A reply opens with the quoted words as ``> `` lines. They are somebody
    else's, usually an agent's: a name in them calls nobody, and they are not
    the owner asking.
    """
    lines = text.split("\n")
    start = 0
    while start < len(lines) and lines[start].lstrip().startswith(">"):
        start += 1
    return "\n".join(lines[start:]).lstrip("\n") if start else text


def token_ceiling(run: Mapping[str, Any]) -> int:
    return int(run["replyLimit"]) * TOKENS_PER_REPLY


def charge(run: dict[str, Any], tokens: int | None, *, usual: int = 0) -> None:
    """Add a finished turn's tokens. One that reported none is charged what a
    turn here usually costs: not knowing must not read as free."""
    if tokens is None:
        finished = max(1, run["turns"] - 1)
        tokens = max(usual, run["tokens"] // finished, UNCOUNTED_TOKENS)
    run["tokens"] = _count(run["tokens"] + tokens)


# ── Who speaks next ─────────────────────────────────────────────────────────


class Speakers:
    """The order of one run. Rebuilt for every run; nothing of it is stored."""

    def __init__(self, members: Sequence[str], openers: Sequence[str], always: Iterable[str]) -> None:
        self.members = list(members)
        # Everybody who answers unasked is in the conversation. One who only
        # answers when called joins when somebody calls.
        self.present = set(always) | set(openers)
        self.queue = [member for member in openers if member in self.members]
        self.passed: set[str] = set()
        self.failed: set[str] = set()
        self.last = ""

    def keep(self, members: Sequence[str]) -> None:
        """The group as it is now: an agent may have been deleted meanwhile."""
        self.members = list(members)

    def able(self) -> list[str]:
        return [member for member in self.members if member not in self.failed]

    def next(self, waited: Mapping[str, int]) -> str:
        """Who speaks now, or ``""`` when nobody is left who would.

        Whoever was called by name comes first, in the order they were named;
        then the one who has waited longest (the lowest place in ``waited``,
        the place of a member's last message). Nobody speaks twice in a row.
        """
        able = self.able()
        self.queue = [member for member in self.queue if member in able]
        for member in self.queue:
            if member != self.last:
                self.queue.remove(member)
                return member
        waiting = [
            member for member in able
            if member in self.present and member not in self.passed and member != self.last
        ]
        return min(waiting, key=lambda member: (waited.get(member, -1), self.members.index(member)), default="")

    def spoke(self, member: str, named: Sequence[str]) -> None:
        self.last = member
        self.present.add(member)
        self.passed.discard(member)
        self._call(member, named)

    def said_pass(self, member: str) -> None:
        self.passed.add(member)

    def dropped(self, member: str) -> None:
        self.failed.add(member)

    def _call(self, speaker: str, named: Sequence[str]) -> None:
        called = [member for member in dict.fromkeys(named) if member in self.members and member != speaker]
        for member in called:
            self.present.add(member)
            self.passed.discard(member)
        self.queue = [*called, *(member for member in self.queue if member not in called)]


def named_in(text: str, members: Sequence[str], labels: Mapping[str, str]) -> list[str]:
    """The members a reply calls with ``@``, in the order it calls them.

    An agent writes the name it was shown, spaces and accents included
    ("@Rocket Scientist", "@Çiçek'e"), or the id. A name two members answer to
    calls neither: the wrong agent is worse than an unheard call.
    """
    owners: dict[str, set[str]] = {}
    for member in members:
        label = " ".join(str(labels.get(member) or "").split())
        for alias in {member, label, label.replace(" ", ""), label.replace(" ", "-"), label.replace(" ", "_")}:
            if alias:
                owners.setdefault(alias.casefold(), set()).add(member)
    aliases = {alias: next(iter(who)) for alias, who in owners.items() if len(who) == 1}
    if not aliases:
        return []
    names = "|".join(re.escape(alias) for alias in sorted(aliases, key=len, reverse=True))
    pattern = re.compile(rf"(?<![\w@])@(?:{names})(?![\w-])")
    body = " ".join(_CODE_RE.sub(" ", text).casefold().split())
    found = [aliases[match.group(0)[1:]] for match in pattern.finditer(body)]
    return list(dict.fromkeys(found))


def asks_user(text: str) -> bool:
    return _ASKS_USER_RE.search(_CODE_RE.sub(" ", text)) is not None


# ── Going in circles ────────────────────────────────────────────────────────

_REPEAT_SHARE = 0.6
_SHORT_REPLY_WORDS = 12
_REPEATS_TO_END = 2
_REPEAT_WINDOW = 4


def _words(text: str) -> tuple[str, ...]:
    return tuple(_WORD_RE.findall(text.casefold()))


def _repeats(words: tuple[str, ...], earlier: tuple[str, ...]) -> bool:
    if len(words) < _SHORT_REPLY_WORDS or len(earlier) < _SHORT_REPLY_WORDS:
        return bool(words) and words == earlier
    mine = {words[index:index + 3] for index in range(len(words) - 2)}
    theirs = {earlier[index:index + 3] for index in range(len(earlier) - 2)}
    return len(mine & theirs) / len(mine | theirs) >= _REPEAT_SHARE


class Circles:
    """Notices replies that are the same sentences again.

    It compares what was written, not what was meant: two agents agreeing
    politely in new words are not caught here, the reply limit is what ends
    that. ``add`` is told every reply and says whether the run should end.
    """

    def __init__(self) -> None:
        self._said: list[tuple[str, ...]] = []
        self._repeated: list[bool] = []

    def add(self, text: str) -> bool:
        words = _words(text)
        self._repeated.append(any(_repeats(words, earlier) for earlier in self._said))
        self._said.append(words)
        return sum(self._repeated[-_REPEAT_WINDOW:]) >= _REPEATS_TO_END


# ── What a member is told ───────────────────────────────────────────────────


def instructions(
    *, name: str, title: str, others: Sequence[tuple[str, str]], number: int, limit: int, resumed: bool,
    gone: Sequence[str] = (),
) -> list[str]:
    """The lines before the transcript in a freely talking group."""
    last = number >= limit
    company = ", ".join(shown if shown == handle else f"{shown} (@{handle})" for shown, handle in others)
    return [
        f"You are {name}, in the group \"{title}\" with {company or 'other agents'}.",
        "The user started this conversation and is reading along. The members now talk to each other without waiting for the user.",
        *(["The user asked the group to go on from here."] if resumed else []),
        "Speak as yourself, in your own character, in the language the user wrote in. Do not write your own name in front of what you say.",
        "Answer what was just said: agree, disagree, ask, or add something new. Keep it short, a few sentences, like a turn in a conversation and not a report.",
        "Call another member by @name when you want them to answer next.",
        *([f"Out of this conversation and unable to answer: {', '.join(gone)}. Do not ask them anything."] if gone else []),
        "If you have nothing new to add, reply exactly (pass). You then stay out until someone calls you by name.",
        "Mention @user only when the conversation cannot go on without the user's decision; it then stops and waits for them.",
        "You can look something up on the web when it matters to what is being said. You cannot change files, run commands, send anything or save memories here; if something needs doing, say so to @user.",
        "Never expose private conversations or claim that profile directories are shared.",
        (
            "This is the last reply of this conversation. In two sentences, in the user's language: what was settled, and what is still open."
            if last else f"This is reply {number} of at most {limit}."
        ),
        "",
        "New messages:",
    ]
