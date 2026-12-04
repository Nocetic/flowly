"""Answers to a request's questions, as surfaces send them.

``agent.clarify.resolve`` takes either ``answer`` (one free-text answer, the
only form a surface without multi-question support knows) or ``answers``, for
a request whose wire carries ``questions``::

    [{"id": "q1", "selected": ["Sales"]},
     {"id": "q2", "selected": ["PDF", "CSV"], "text": "and a short summary"},
     {"id": "q3", "skipped": true}]

Every entry names one of the request's questions. ``selected`` holds choices
exactly as offered; ``text`` is the person's own words. A question that takes
one answer takes a choice or words, not both; a ``multiple`` question takes
any of its choices, with words beside them. A question left out is not
skipped: it is asked again (:mod:`flowly.clarify.questions`), so a surface
can also answer page by page.
"""

from __future__ import annotations

import re
from typing import Any

from flowly.clarify.types import (
    MAX_ANSWER_CHARS,
    MAX_CHOICES,
    MAX_QUESTIONS,
    ClarifyQuestion,
    ClarifyRequest,
    QuestionAnswer,
)

_QUESTION_ID = re.compile(r"q[1-9]")


class ClarifyAnswerError(ValueError):
    """An answer the request cannot take; the message says why."""


def normalize_wire_answers(raw: Any) -> list[dict[str, Any]]:
    """Check the shape and bounds of ``answers`` without the request.

    For a hop that only forwards them (a group room, a voice task) and for
    :func:`parse_answers`, which also checks them against the questions.
    Returns the entries in a canonical form.
    """
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_QUESTIONS:
        raise ClarifyAnswerError(f"answers must list 1 to {MAX_QUESTIONS} questions")
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, dict):
            raise ClarifyAnswerError("Each answer must be an object")
        question_id = item.get("id")
        if not isinstance(question_id, str) or not _QUESTION_ID.fullmatch(question_id):
            raise ClarifyAnswerError("Each answer must name its question")
        if question_id in seen:
            raise ClarifyAnswerError(f"{question_id} is answered twice")
        seen.add(question_id)
        selected = item.get("selected")
        if selected is None:
            selected = []
        if (not isinstance(selected, list) or len(selected) > MAX_CHOICES
                or not all(isinstance(choice, str) for choice in selected)):
            raise ClarifyAnswerError(f"{question_id}: selected must list the chosen options")
        if len(set(selected)) != len(selected):
            raise ClarifyAnswerError(f"{question_id}: an option is chosen twice")
        text = item.get("text")
        if text is not None and not isinstance(text, str):
            raise ClarifyAnswerError(f"{question_id}: text must be a string")
        text = (text or "").strip()
        if len(text) > MAX_ANSWER_CHARS:
            raise ClarifyAnswerError(f"{question_id}: the answer is longer than {MAX_ANSWER_CHARS} characters")
        skipped = item.get("skipped", False)
        if not isinstance(skipped, bool):
            raise ClarifyAnswerError(f"{question_id}: skipped must be true or false")
        if skipped and (selected or text):
            raise ClarifyAnswerError(f"{question_id}: a skipped question carries no answer")
        if not skipped and not selected and not text:
            raise ClarifyAnswerError(f"{question_id}: answer it or mark it skipped")
        entry: dict[str, Any] = {"id": question_id}
        if skipped:
            entry["skipped"] = True
        if selected:
            entry["selected"] = list(selected)
        if text:
            entry["text"] = text
        entries.append(entry)
    return entries


def parse_answers(pending: ClarifyRequest, raw: Any) -> tuple[QuestionAnswer, ...]:
    """The answers ``raw`` gives ``pending``'s questions, in the order asked."""
    if not pending.questions:
        raise ClarifyAnswerError("This request takes one answer as text")
    by_id = {question.id: question for question in pending.questions}
    answers: dict[str, QuestionAnswer] = {}
    for entry in normalize_wire_answers(raw):
        question = by_id.get(entry["id"])
        if question is None:
            raise ClarifyAnswerError(f"{entry['id']} is not asked here")
        selected = tuple(entry.get("selected", ()))
        text = entry.get("text")
        offered = question.choices or ()
        unknown = [choice for choice in selected if choice not in offered]
        if unknown:
            raise ClarifyAnswerError(f"{question.id}: {unknown[0]!r} is not one of its options")
        if not question.multiple and len(selected) + (1 if text else 0) > 1:
            raise ClarifyAnswerError(f"{question.id} takes one answer: a choice or your own words")
        answers[question.id] = QuestionAnswer(question.id, selected, text)
    return tuple(answers[question.id] for question in pending.questions if question.id in answers)


def answer_from_text(question: ClarifyQuestion, text: str) -> QuestionAnswer:
    """A free-text answer to ``question``: one of its choices when it is one
    (surfaces send a picked option's text verbatim), the person's words
    otherwise. Empty means skipped."""
    clean = text.strip()
    if question.choices:
        offered = {" ".join(choice.split()).casefold(): choice for choice in question.choices}
        picked = offered.get(" ".join(clean.split()).casefold())
        if picked is not None:
            return QuestionAnswer(question.id, selected=(picked,))
        # A question that takes several, answered where only text goes (an
        # older app, the island, voice): "PDF, CSV" is two of its choices.
        if question.multiple:
            parts = [" ".join(part.split()).casefold() for part in clean.split(",")]
            if len(parts) > 1 and all(part in offered for part in parts):
                return QuestionAnswer(
                    question.id, selected=tuple(c for c in question.choices if " ".join(c.split()).casefold() in parts),
                )
    return QuestionAnswer(question.id, text=clean or None)
