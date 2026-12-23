"""``workflow_answer``: a workflow step's turn gives the fields its step asks for.

An ``agent`` step may declare answer fields (``config["answer"]``), and a
``check`` judged by an agent always has ``answer`` (yes / no) and ``reason``.
The host sends them with the step's turn (``workflowStep``); the agent binds
them in ``WORKFLOW_STEP``, and this tool's schema is built from them: one
property a field, ``yes_no`` as a boolean, ``number`` as a number, ``list``
as a list of texts, ``choice`` as one of its options.

The tool checks the values with the step runner's own ``validate_answer``
and says what to fix. It keeps nothing: the host reads the arguments of the
turn's last call back from the conversation (``TurnRunner.tool_calls``).

The loop offers it only in a step's turn that has fields (it is on the
turn's disabled list everywhere else) and refreshes its schema for every
turn, since the registry keeps one schema a route for a few seconds and two
steps ask for different fields.
"""

from __future__ import annotations

import json
from typing import Any

from flowly.agent.tools.base import Tool
from flowly.workflows.models import AnswerField
from flowly.workflows.step_binding import current_step

NAME = "workflow_answer"

NOT_A_STEP = "This turn is not a workflow step that asks for fields, so there is nothing to answer."

_TYPE_WORDS = {
    "text": "Text.",
    "number": "A number.",
    "yes_no": "true for yes, false for no.",
    "list": "A list of short texts.",
    "choice": "One of the options.",
}


def field_schema(item: AnswerField) -> dict[str, Any]:
    """The JSON schema of one field's value."""
    description = _TYPE_WORDS.get(item.type, "Text.")
    if item.optional:
        description += " Optional: leave it out when there is nothing to give."
    if item.type == "number":
        return {"type": "number", "description": description}
    if item.type == "yes_no":
        return {"type": "boolean", "description": description}
    if item.type == "list":
        return {"type": "array", "items": {"type": "string"}, "description": description}
    if item.type == "choice":
        return {"type": "string", "enum": list(item.options), "description": description}
    return {"type": "string", "description": description}


class WorkflowAnswerTool(Tool):
    """The fields of the running workflow step, checked and acknowledged."""

    # It only hands the step's answer back to the host: a trial runs it.
    effect = "read"

    @property
    def name(self) -> str:
        return NAME

    @property
    def toolset(self) -> str | None:
        # Asked for by name in the step's prompt: never deferred behind tool_search.
        return "interactive"

    @property
    def description(self) -> str:
        said = (
            "Give the answer of the workflow step this turn runs: one value for each field the step "
            "asks for. Call it once, when the work is done, with every required field. If it answers "
            "with problems, fix them and call it again. "
        )
        step = current_step()
        if step is not None and step.ends_on_answer:
            return said + "A good answer ends your turn, so do everything else first and call it alone."
        return said + "Then end your turn with a short reply."

    @property
    def parameters(self) -> dict[str, Any]:
        step = current_step()
        fields = step.answer if step is not None else ()
        schema: dict[str, Any] = {
            "type": "object",
            "properties": {item.name: field_schema(item) for item in fields},
            "additionalProperties": False,
        }
        required = [item.name for item in fields if not item.optional]
        if required:
            schema["required"] = required
        return schema

    async def execute(self, **kwargs: Any) -> str:
        from flowly.workflows.runners.agent import validate_answer

        step = current_step()
        if step is None or not step.answer:
            return json.dumps({"status": "refused", "error": NOT_A_STEP})
        _clean, problems = validate_answer(step.answer, dict(kwargs))
        if problems:
            return json.dumps({"status": "fix", "problems": problems}, ensure_ascii=False)
        return json.dumps({"status": "ok"})
