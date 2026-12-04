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

import secrets
import time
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
    """Questions the tool cannot ask; the message is for the agent."""


def _clean_choices(raw: Any, label: str, *, clamp: bool) -> tuple[str, ...] | None:
    if raw is None:
        return None
    if not isinstance(raw, list):
        raise QuestionsError(f"{label}: choices must be a list of strings.")
    cleaned: list[str] = []
    for item in raw:
        text = str(item).strip()
        if text and text not in cleaned:
            cleaned.append(text)
    if len(cleaned) > MAX_CHOICES:
        if not clamp:
            raise QuestionsError(f"{label}: offer at most {MAX_CHOICES} choices.")
        cleaned = cleaned[:MAX_CHOICES]
    return tuple(cleaned) or None


def single_question(question: Any, choices: Any) -> ClarifyQuestion:
    """The one question of a ``question``/``choices`` call. Choices beyond
    the limit are dropped, as they always were for this form."""
    text = str(question or "").strip()
    if not text:
        raise QuestionsError("question is required.")
    return ClarifyQuestion("q1", text, _clean_choices(choices, "question", clamp=True))


def questions_from_arguments(raw: Any) -> tuple[ClarifyQuestion, ...]:
    """The questions of a ``questions`` call, checked."""
    if not isinstance(raw, list) or not raw:
        raise QuestionsError("questions must list at least one question.")
    if len(raw) > MAX_QUESTIONS:
        raise QuestionsError(f"Ask at most {MAX_QUESTIONS} questions in one call.")
    questions: list[ClarifyQuestion] = []
    for index, item in enumerate(raw, start=1):
        label = f"Question {index}"
        if not isinstance(item, dict):
            raise QuestionsError(f"{label} must be an object with a question.")
        text = str(item.get("question") or "").strip()
        if not text:
            raise QuestionsError(f"{label} has no question.")
        choices = _clean_choices(item.get("choices"), label, clamp=False)
        multiple = item.get("multiple") is True
        if multiple and (choices is None or len(choices) < 2):
            raise QuestionsError(f"{label}: multiple needs at least two choices to pick from.")
        questions.append(ClarifyQuestion(f"q{index}", text, choices, multiple))
    return tuple(questions)


def answer_seconds(count: int) -> int:
    return FIRST_QUESTION_SECONDS + EXTRA_QUESTION_SECONDS * max(0, count - 1)


async def ask_questions(
    manager: Any,
    questions: tuple[ClarifyQuestion, ...],
    *,
    session_key: str,
    clock: Callable[[], float] = time.time,
) -> dict[str, QuestionAnswer]:
    """Ask ``questions`` until each is answered or skipped, or time is up.

    Returns the answers by question id; a question missing from it got no
    answer (the time ran out, the run is a scheduled one, or nobody could be
    asked).
    """
    deadline = clock() + answer_seconds(len(questions))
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
