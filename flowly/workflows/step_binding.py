"""What a step's turn knows about itself.

The host sends a step's facts with ``chat.send`` (``workflowStep``); the
agent reads them back with ``facts_from_wire`` and binds them in
``WORKFLOW_STEP`` at the execution boundary, the way ``PROFILE_RUN_BINDING``
is bound. Tools read them with ``current_step()``: ``workflow_answer`` offers
the step's fields, and a trial turn refuses outward calls.

The facts are never taken from anything but the host's own connection;
``facts_from_wire`` returns ``None`` for anything malformed, so a bad value
binds no step at all rather than a partial one.
"""

from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any

from flowly.workflows.models import (
    ID_PATTERN,
    MAX_ANSWER_FIELDS,
    MAX_TASK_BYTES,
    AnswerField,
    answer_field_json,
    parse_answer_field,
)


@dataclass(frozen=True)
class StepFacts:
    run_id: str
    node_id: str
    trial: bool = False
    answer: tuple[AnswerField, ...] = ()
    task: str = ""
    """What the owner wrote for the step, without the host's lines and the data; "" from an older host."""
    ends_on_answer: bool = False
    """The turn is over once ``workflow_answer`` took the values (``step_tools.ends_on_answer``)."""
    sends_later: bool = False
    """A later step of the flow sends something: the agent need not (``step_tools.sends_later``)."""


ANSWER_TAKEN = "The step's answer was taken."
"""The reply of a turn that ended on its answer; the step's text is then its values."""


WORKFLOW_STEP: ContextVar[StepFacts | None] = ContextVar(
    "flowly_workflow_step", default=None,
)


def current_step() -> StepFacts | None:
    """The step the running turn belongs to, or ``None`` outside a step."""
    return WORKFLOW_STEP.get()


def facts_to_wire(facts: StepFacts) -> dict[str, Any]:
    return {
        "runId": facts.run_id,
        "nodeId": facts.node_id,
        "trial": facts.trial,
        "answer": [answer_field_json(item) for item in facts.answer],
        "task": facts.task,
        "endsOnAnswer": facts.ends_on_answer,
        "sendsLater": facts.sends_later,
    }


def facts_from_wire(raw: Any) -> StepFacts | None:
    """Step facts from ``chat.send``'s ``workflowStep``; ``None`` for anything malformed."""
    if not isinstance(raw, dict):
        return None
    run_id = raw.get("runId")
    node_id = raw.get("nodeId")
    if not isinstance(run_id, str) or not ID_PATTERN.match(run_id):
        return None
    if not isinstance(node_id, str) or not ID_PATTERN.match(node_id):
        return None
    trial = raw.get("trial", False)
    if not isinstance(trial, bool):
        return None
    task = raw.get("task", "")
    if not isinstance(task, str) or len(task.encode("utf-8", "replace")) > MAX_TASK_BYTES:
        return None
    ends = raw.get("endsOnAnswer", False)
    if not isinstance(ends, bool):
        return None
    sends = raw.get("sendsLater", False)
    if not isinstance(sends, bool):
        return None
    raw_answer = raw.get("answer", [])
    if not isinstance(raw_answer, list) or len(raw_answer) > MAX_ANSWER_FIELDS:
        return None
    answer: list[AnswerField] = []
    names: set[str] = set()
    for entry in raw_answer:
        parsed = parse_answer_field(entry)
        if parsed is None or parsed.name in names:
            return None
        names.add(parsed.name)
        answer.append(parsed)
    return StepFacts(run_id=run_id, node_id=node_id, trial=trial, answer=tuple(answer), task=task, ends_on_answer=ends,
                     sends_later=sends)
