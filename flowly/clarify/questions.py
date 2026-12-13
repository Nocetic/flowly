"""Asking the person one to four questions in one go.

The questions go out as one request: a surface with multi-question support
shows them on one card, a page per question, and answers them together
(skipped ones marked). A surface without it shows the first question and
answers it as text, and a surface may also answer only some of them (the TUI
and voice answer one at a time). Whatever is left unanswered is then asked
again, as a new request carrying only those questions, until every question
is answered or skipped or the time for all of them runs out. So one call asks
the same questions on every surface, old or new.
"""

from __future__ import annotations

import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from flowly.clarify.answers import answer_from_text
from flowly.clarify.types import (
    MAX_CHOICES,
    MAX_QUESTIONS,
    ClarifyQuestion,
    ClarifyRequest,
    QuestionAnswer,
)

# How long the agent waits for an answer before giving up and proceeding on
# its own judgement. Kept generous: the person may be away from the surface
# when the question arrives. Each further question adds some time to read and
# answer it; the whole set shares one deadline, so asking again what is left
# never extends it.
FIRST_QUESTION_SECONDS = 300
EXTRA_QUESTION_SECONDS = 150


class QuestionsError(ValueError):
    """Nothing the tool could ask; the message is for the agent."""


# What one question and one choice may hold. A question longer than a card
# can show, or a choice longer than a row, is cut (a surface would anyway, and
# a group room's request has a size bound of its own).
MAX_QUESTION_CHARS = 2000
MAX_CHOICE_CHARS = 200

_CHOICE_KEYS = ("label", "text", "title", "value", "name")
_TRUE_WORDS = frozenset({"true", "yes", "1"})


@dataclass(frozen=True)
class AskedQuestions:
    """The questions a call asks, read from its arguments, and what of those
    arguments the person did not see.

    A model sends what it sends: five choices, a stringified array, a blank
    question beside two good ones. Refusing the whole call made it ask again
    and tell the person why (2026-12-04, "seçenekleri dörtle sınırlıyor;
    yeniden soruyorum"). So the call is asked as far as it can be, and the
    result tells the agent, not the person, what was left out.
    """

    questions: tuple[ClarifyQuestion, ...]
    # The call used ``question``/``choices``: its result keeps that shape.
    single: bool = False
    # By question id: the choices beyond the limit.
    choices_not_shown: dict[str, tuple[str, ...]] = field(default_factory=dict)
    # Questions beyond the limit (or a ``question`` sent beside ``questions``).
    not_asked: tuple[str, ...] = ()


def _parsed(raw: Any) -> Any:
    """A list or object a model sent as JSON text, read; anything else as it came."""
    if isinstance(raw, str):
        text = raw.strip()
        if text[:1] in ("[", "{"):
            try:
                return json.loads(text)
            except ValueError:
                return raw
    return raw


def _bounded(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "…"


def _plain(raw: Any) -> str:
    if isinstance(raw, bool):
        return "Yes" if raw else "No"
    if isinstance(raw, (str, int, float)):
        return " ".join(str(raw).split())
    if isinstance(raw, dict):
        for key in _CHOICE_KEYS:
            value = raw.get(key)
            if isinstance(value, (str, int, float)) and not isinstance(value, bool):
                return " ".join(str(value).split())
    return ""


def _same(text: str) -> str:
    return text.casefold()


def _choices(raw: Any) -> tuple[tuple[str, ...] | None, tuple[str, ...]]:
    """A question's choices as shown, and those beyond the limit."""
    raw = _parsed(raw)
    if raw is None:
        return None, ()
    if isinstance(raw, str):
        # One line of choices: a model's "x, y" means two of them.
        raw = raw.splitlines() if "\n" in raw else raw.split(",")
    elif isinstance(raw, dict):
        raw = [raw]
    elif not isinstance(raw, (list, tuple)):
        return None, ()
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        text = _bounded(_plain(item), MAX_CHOICE_CHARS)
        if text and _same(text) not in seen:
            seen.add(_same(text))
            cleaned.append(text)
    return (tuple(cleaned[:MAX_CHOICES]) or None), tuple(cleaned[MAX_CHOICES:])


def _multiple(raw: Any) -> bool:
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        return raw == 1
    return isinstance(raw, str) and raw.strip().lower() in _TRUE_WORDS


def _question_text(raw: Any) -> str:
    text = _plain(raw.get("question") if isinstance(raw, dict) else raw)
    if not text and isinstance(raw, dict):
        text = _plain(raw.get("text") or raw.get("prompt"))
    return _bounded(text, MAX_QUESTION_CHARS)


def _question_items(raw: Any) -> list[Any]:
    raw = _parsed(raw)
    if raw is None:
        return []
    if isinstance(raw, (str, dict)):
        return [raw]
    return list(raw) if isinstance(raw, (list, tuple)) else []


def asked_from_arguments(question: Any = None, choices: Any = None, questions: Any = None) -> AskedQuestions:
    """The questions of a ``clarify`` call, as far as they can be asked.

    ``questions`` wins when it holds a question; ``question``/``choices``
    otherwise. Blank questions and repeated ones are dropped, the first four
    are asked, each with its first four choices; ``multiple`` takes two
    choices at least. Only a call with no question at all is refused.
    """
    drafts: list[tuple[str, tuple[str, ...] | None, tuple[str, ...], bool]] = []
    seen: set[str] = set()
    for item in _question_items(questions):
        text = _question_text(item)
        if not text or _same(text) in seen:
            continue
        seen.add(_same(text))
        shown, extra = _choices(item.get("choices") if isinstance(item, dict) else None)
        multiple = isinstance(item, dict) and _multiple(item.get("multiple")) and shown is not None and len(shown) > 1
        drafts.append((text, shown, extra, multiple))

    single_text = _question_text(question)
    single = not drafts
    if single:
        if not single_text:
            raise QuestionsError("Nothing was asked: give the question's text.")
        shown, extra = _choices(choices)
        drafts.append((single_text, shown, extra, False))

    not_asked = [text for text, *_ in drafts[MAX_QUESTIONS:]]
    if not single and single_text and _same(single_text) not in seen:
        not_asked.insert(0, single_text)
    asked: list[ClarifyQuestion] = []
    not_shown: dict[str, tuple[str, ...]] = {}
    for index, (text, shown, extra, multiple) in enumerate(drafts[:MAX_QUESTIONS], start=1):
        asked.append(ClarifyQuestion(f"q{index}", text, shown, multiple))
        if extra:
            not_shown[f"q{index}"] = extra
    return AskedQuestions(tuple(asked), single, not_shown, tuple(not_asked))


def answer_seconds(count: int) -> int:
    return FIRST_QUESTION_SECONDS + EXTRA_QUESTION_SECONDS * max(0, count - 1)


async def ask_questions(
    manager: Any,
    questions: tuple[ClarifyQuestion, ...],
    *,
    session_key: str,
    clock: Callable[[], float] = time.time,
    seconds: int | None = None,
    source: dict[str, Any] | None = None,
) -> dict[str, QuestionAnswer]:
    """Ask ``questions`` until each is answered or skipped, or time is up.

    Returns the answers by question id; a question missing from it got no
    answer (the time ran out, the run is a scheduled one, or nobody could be
    asked).
    """
    deadline = clock() + (seconds if seconds else answer_seconds(len(questions)))
    answers: dict[str, QuestionAnswer] = {}
    remaining = list(questions)
    while remaining:
        first = remaining[0]
        now = clock()
        pending = ClarifyRequest(
            id=secrets.token_hex(8),
            question=first.question,
            choices=list(first.choices) if first.choices else None,
            session_key=session_key,
            created_at=now,
            expires_at=deadline,
            questions=tuple(remaining),
            question_count=len(questions),
            source=source,
        )
        outcome = await manager.request_and_wait(pending)
        if outcome is None:
            break
        if isinstance(outcome, str):
            answers[first.id] = answer_from_text(first, outcome)
        else:
            for answer in outcome:
                answers[answer.question_id] = answer
        left = [question for question in remaining if question.id not in answers]
        if len(left) == len(remaining):
            # Nothing new was answered; asking the same again would loop.
            break
        remaining = left
    return answers
