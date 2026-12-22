"""Reading and filling ``{{ref}}`` and ``{{ref.field}}`` in a step's texts.

``{{read}}`` is the output text of the step called ``read``;
``{{read.urgent}}`` is its field ``urgent``. Spaces inside the braces are
allowed. Anything else between double braces (a template of the owner's own,
for example) is left as it is.

A value that is not there is never filled in as empty text: ``render`` (and
``substitute``, which it is built on) raises ``GraphError("REF_UNKNOWN")``
instead, so a step cannot silently run on a blank.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from typing import Any

from flowly.workflows.models import GraphError, StepOutput

REFERENCE_PATTERN = re.compile(
    r"\{\{\s*(?P<ref>[a-z][a-z0-9_]{0,39})(?:\.(?P<field>[A-Za-z][A-Za-z0-9_]{0,39}))?\s*\}\}"
)


def refs_in(text: str) -> list[tuple[str, str]]:
    """Every reference in ``text``, in order: ``(ref, field)``, field ``""`` for the text."""
    if not isinstance(text, str):
        return []
    return [(match["ref"], match["field"] or "") for match in REFERENCE_PATTERN.finditer(text)]


def _word(value: Any) -> str:
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (int, float, str)):
        return str(value)
    if isinstance(value, (list, tuple)):
        return ", ".join(_word(item) for item in value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def substitute(
    text: str,
    inputs: Mapping[str, StepOutput],
    fill: Callable[[str, str, StepOutput, Any], str],
) -> str:
    """Replace every reference in ``text`` with ``fill(ref, field, output, value)``.

    ``field`` is ``""`` and ``value`` the output's text for ``{{ref}}``; for
    ``{{ref.field}}`` ``value`` is the field's value. What ``fill`` returns is
    not read again for references. An unknown step, an unknown field or a
    field with no value raises ``GraphError("REF_UNKNOWN")``.
    """

    def one(match: re.Match[str]) -> str:
        ref, name = match["ref"], match["field"] or ""
        output = inputs.get(ref)
        if output is None:
            raise GraphError(
                "REF_UNKNOWN",
                f'"{match[0]}" names a step whose output this step does not have: "{ref}".',
            )
        if not name:
            return fill(ref, "", output, output.text)
        value = output.fields.get(name)
        if value is None:
            raise GraphError(
                "REF_UNKNOWN",
                f'"{match[0]}": step "{ref}" gave no value for "{name}".',
            )
        return fill(ref, name, output, value)

    return REFERENCE_PATTERN.sub(one, text)


_DIRECTION = re.compile("[" + "".join(map(chr, (0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)))) + "]")


def render_quoted(text: str, inputs: Mapping[str, StepOutput]) -> str:
    """As ``render``, for a question the owner decides on: what a step gave cannot pass for the question.

    A value of several lines stands on lines of its own, each marked ``> ``;
    one line stays where it is. Marks that turn the reading direction are
    dropped: with them a text can show in another order than it is.
    """

    def fill(_ref: str, _field: str, _output: StepOutput, value: Any) -> str:
        said = _DIRECTION.sub("", _word(value)).strip()
        lines = said.splitlines()
        if len(lines) < 2:
            return said
        return "\n" + "\n".join(f"> {line}".rstrip() for line in lines) + "\n"

    return re.sub(r"\n{3,}", "\n\n", substitute(text, inputs, fill))


def render(text: str, inputs: Mapping[str, StepOutput]) -> str:
    """Fill every reference in ``text`` from ``inputs`` (outputs by step ref).

    ``True`` / ``False`` read as yes / no, a list joins with ``", "``, an
    object reads as JSON. A filled value is not read again for references.
    An unknown step, an unknown field or a field with no value raises
    ``GraphError("REF_UNKNOWN")``.

    This pastes the values as they are: use it for a message sent (an ask's
    question takes ``render_quoted``), never for a prompt a model reads, where
    ``flowly.workflows.prompts.step_prompt`` keeps every output fenced.
    """
    return substitute(text, inputs, lambda _ref, _field, _output, value: _word(value))
