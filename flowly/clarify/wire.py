"""Wire serialization for agent clarify questions.

Sibling of :mod:`flowly.exec.wire`: ``agent.clarify.requested`` (gateway WS and
relay) and ``agent.clarify.list`` (gateway RPC) describe the same object, so
they share one serializer.

``choices`` is ``None`` for an open-ended question and at most
:data:`~flowly.clarify.types.MAX_CHOICES` entries otherwise. Surfaces always
add their own free-text affordance on top — the agent never supplies a
catch-all option — so a surface that can only render buttons is not a complete
clarify surface.

``questions`` (with ``questionCount``) is present when the request takes
answers to its questions (:mod:`flowly.clarify.answers`): every question it
asks, ``question``/``choices`` repeating the first for surfaces that know one
question only. Each carries ``number``, where it stands among the
``questionCount`` the agent asked, so a request that asks again only what is
left still reads "3 of 4".
"""

from __future__ import annotations

from typing import Any

from flowly.clarify.types import ClarifyQuestion, ClarifyRequest


def question_to_wire(question: ClarifyQuestion) -> dict[str, Any]:
    return {
        "id": question.id,
        "number": question.number,
        "question": question.question,
        "choices": list(question.choices) if question.choices else None,
        "multiple": question.multiple,
    }


def clarify_to_wire(pending: ClarifyRequest) -> dict[str, Any]:
    """Serialize a pending clarify question for any surface."""
    return {
        "id": pending.id,
        "question": pending.question,
        "choices": pending.choices,
        "sessionKey": pending.session_key,
        "createdAt": pending.created_at,
        "expiresAt": pending.expires_at,
        "riskReasons": list(pending.risk_reasons or []),
        # A question's wire stays as it always was; other kinds say so.
        **({"kind": pending.kind} if pending.kind != "question" else {}),
        **({"profileId": pending.profile_id} if pending.profile_id else {}),
        **({
            "questions": [question_to_wire(question) for question in pending.questions],
            "questionCount": max(pending.question_count, len(pending.questions)),
        } if pending.questions else {}),
        **({"source": dict(pending.source)} if getattr(pending, "source", None) else {}),
    }


def clarify_closed_to_wire(
    clarify_id: str, reason: str, session_key: str | None,
) -> dict[str, Any]:
    """Serialize "this question stopped waiting" (``answered`` / ``timeout``)."""
    return {
        "id": clarify_id,
        "reason": reason,
        "sessionKey": session_key or "",
    }
