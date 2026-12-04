"""Clarify tool — let the agent ask the user focused questions.

The agent calls this when a request is ambiguous and proceeding would
require guessing. It asks one question (``question``/``choices``) or up to
four related ones at once (``questions``), each with a short list of choices
or open-ended, and for each it decides whether more than one choice may be
picked. The person may skip any of them; the answers come back together and
the agent resumes (:mod:`flowly.clarify.questions`).

Surfaces always add their own "type your own answer" affordance, so the
choices list should contain only the genuine options — never a catch-all
like "Other" or "Something else".
"""

from __future__ import annotations

import json
from typing import Any

from loguru import logger

from flowly.agent.tools.base import Tool
from flowly.clarify.manager import get_clarify_manager
from flowly.clarify.questions import (
    FIRST_QUESTION_SECONDS,
    QuestionsError,
    ask_questions,
    questions_from_arguments,
    single_question,
)
from flowly.clarify.types import MAX_CHOICES, MAX_QUESTIONS, ClarifyQuestion, QuestionAnswer


# How long the agent waits for the answer to one question.
DEFAULT_TIMEOUT_SECONDS = FIRST_QUESTION_SECONDS

_LEFT_TO_JUDGEMENT = (
    "Proceed on your best judgement for the questions without an answer, "
    "and say what you assumed."
)


class ClarifyTool(Tool):
    @property
    def name(self) -> str:
        return "clarify"

    @property
    def description(self) -> str:
        return (
            "Ask the user when their request is ambiguous and proceeding would "
            "mean guessing. Ask one question with `question` (optionally "
            f"offering up to {MAX_CHOICES} concrete `choices`), or, when several "
            f"things are unclear, up to {MAX_QUESTIONS} related questions at once "
            "with `questions`, in one call instead of one call after another: "
            "the user sees them together and answers them in one go. In "
            "`questions`, set `multiple` on a question whose choices do not "
            "exclude each other, so the user can pick several. The user can "
            "skip any question. Do NOT add a catch-all option like 'Other' — the "
            "user can always type a free-form answer. Use this sparingly: only "
            "when the ambiguity genuinely blocks you, not for confirmation of "
            "work you can reasonably infer."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": (
                        "One question to ask the user. Be specific and concise. "
                        "Use this or `questions`, not both."
                    ),
                },
                "choices": {
                    "type": "array",
                    "items": {"type": "string"},
                    "maxItems": MAX_CHOICES,
                    "description": (
                        "Optional list of concrete options for `question` "
                        f"(at most {MAX_CHOICES}). Omit for an open-ended question."
                    ),
                },
                "questions": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_QUESTIONS,
                    "description": (
                        f"Up to {MAX_QUESTIONS} related questions asked together, "
                        "in the order the user should answer them. Use instead "
                        "of `question` when more than one thing is unclear, or "
                        "when the user may pick several choices."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "question": {
                                "type": "string",
                                "description": "The question. Be specific and concise.",
                            },
                            "choices": {
                                "type": "array",
                                "items": {"type": "string"},
                                "maxItems": MAX_CHOICES,
                                "description": (
                                    f"Optional concrete options (at most {MAX_CHOICES}). "
                                    "Omit for an open-ended question."
                                ),
                            },
                            "multiple": {
                                "type": "boolean",
                                "description": (
                                    "True when the choices do not exclude each "
                                    "other and the user may pick several. Needs "
                                    "at least two choices."
                                ),
                            },
                        },
                        "required": ["question"],
                    },
                },
            },
        }

    async def execute(self, **kwargs: Any) -> str:
        raw_questions = kwargs.get("questions")
        has_question = bool(str(kwargs.get("question") or "").strip())
        if raw_questions is not None and has_question:
            return "Error: use question or questions, not both."
        try:
            if raw_questions is not None:
                questions = questions_from_arguments(raw_questions)
            else:
                questions = (single_question(kwargs.get("question"), kwargs.get("choices")),)
        except QuestionsError as error:
            return f"Error: {error}"

        try:
            answers = await ask_questions(
                get_clarify_manager(), questions, session_key=kwargs.get("session_key") or "",
            )
        except Exception as e:
            logger.error(f"[Clarify] request failed: {e}")
            return json.dumps({"error": f"clarify failed: {e}"})

        if raw_questions is None:
            return json.dumps(_single_result(questions[0], answers.get(questions[0].id)))
        return json.dumps(_questions_result(questions, answers))


def _single_result(question: ClarifyQuestion, answer: QuestionAnswer | None) -> dict[str, Any]:
    """A ``question`` call's result, as it has always been read back (the
    surfaces' answered-question rows read ``question``, ``choices_offered``
    and ``user_response``)."""
    result: dict[str, Any] = {
        "question": question.question,
        "choices_offered": list(question.choices) if question.choices else None,
        "user_response": None,
    }
    if answer is None:
        result["note"] = "No answer (timed out or unavailable). Proceed on your best judgement."
    elif answer.skipped:
        result["skipped"] = True
        result["note"] = "The user skipped this question. Proceed on your best judgement."
    else:
        result["user_response"] = answer.selected[0] if answer.selected else answer.text
    return result


def _questions_result(
    questions: tuple[ClarifyQuestion, ...], answers: dict[str, QuestionAnswer],
) -> dict[str, Any]:
    """A ``questions`` call's result: each question in order with how it went
    (``answered``, ``skipped`` by the user, or ``no_answer`` when time ran
    out), what was picked and what was typed."""
    entries: list[dict[str, Any]] = []
    for question in questions:
        entry: dict[str, Any] = {
            "question": question.question,
            "choices_offered": list(question.choices) if question.choices else None,
        }
        if question.multiple:
            entry["multiple"] = True
        answer = answers.get(question.id)
        if answer is None:
            entry["status"] = "no_answer"
        elif answer.skipped:
            entry["status"] = "skipped"
        else:
            entry["status"] = "answered"
            if answer.selected:
                entry["selected"] = list(answer.selected)
            if answer.text:
                entry["typed"] = answer.text
        entries.append(entry)
    result: dict[str, Any] = {"answers": entries}
    if any(entry["status"] != "answered" for entry in entries):
        result["note"] = _LEFT_TO_JUDGEMENT
    return result
