"""Type definitions for agent clarify requests."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


# A clarify request offers at most this many predefined choices. Surfaces
# always append their own "type your own answer" affordance on top, so the
# agent never needs to (and must not) include a catch-all option itself.
MAX_CHOICES = 4

# One clarify call asks at most this many questions. Surfaces show them on one
# card, a page per question.
MAX_QUESTIONS = 4

# The longest answer a person may type to one of those questions.
MAX_ANSWER_CHARS = 4000


@dataclass(frozen=True)
class ClarifyQuestion:
    """One question of a request.

    ``id`` is ``q1`` … ``q4`` in the order the agent asked them, and stays the
    same when the questions still unanswered are asked again
    (:mod:`flowly.clarify.questions`). ``multiple`` lets the person pick more
    than one of ``choices``; the agent decides it per question.
    """

    id: str
    question: str
    choices: tuple[str, ...] | None = None
    multiple: bool = False

    @property
    def number(self) -> int:
        """Where the question stands among all the agent asked, from 1."""
        return int(self.id[1:])


@dataclass(frozen=True)
class QuestionAnswer:
    """How one question was answered: choices picked, words typed, or
    neither (the person skipped it)."""

    question_id: str
    selected: tuple[str, ...] = ()
    text: str | None = None

    @property
    def skipped(self) -> bool:
        return not self.selected and not self.text


# What a surface hands back: one free-text answer (to the first question, from
# every surface that knows one question only), or answers to some or all of a
# request's ``questions``.
ClarifyOutcome = str | tuple[QuestionAnswer, ...]


@dataclass
class ClarifyRequest:
    """A pending question the agent is waiting on an answer for.

    ``choices`` is either a short list of predefined options or ``None``
    for a purely open-ended question. The user's reply is always returned
    to the agent as free text — when they pick an option the surface sends
    that option's text back verbatim.

    ``questions``: the questions a clarify call asks, set only by a waiter
    that takes answers to them (:mod:`flowly.clarify.questions`); ``question``
    and ``choices`` are then the first one's, for surfaces that know one
    question only. ``None`` everywhere else (an MCP form field, a screen
    step), and such a request takes one free-text answer only.
    ``question_count`` is how many the agent asked in all: a request that asks
    again only what is left carries fewer ``questions`` than that.
    """

    id: str
    question: str
    choices: list[str] | None = None
    session_key: str | None = None
    created_at: float = 0.0
    expires_at: float = 0.0
    risk_reasons: list[str] = field(default_factory=list)
    run_id: str | None = None
    # "question" (an answer is typed or picked) or "computer" (a step the
    # person does on the agent's screen; ``question`` says what, see
    # agent/tools/computer_handoff.py). Surfaces that do not know a kind
    # still show it as a question to answer.
    kind: str = "question"
    # The agent whose screen a "computer" request is about.
    profile_id: str | None = None
    # How the request ended when not by an answer (set by resolve(reason=)).
    close_reason: str | None = None
    questions: tuple[ClarifyQuestion, ...] | None = None
    question_count: int = 0
    # A code session's question (flowly.code_sessions): which session asks.
    source: dict[str, Any] | None = None
