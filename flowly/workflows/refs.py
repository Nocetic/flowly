"""Reading and filling ``{{ref}}`` and ``{{ref.field}}`` in a step's texts.

``{{read}}`` is the output text of the step called ``read``;
``{{read.urgent}}`` is its field ``urgent``. Spaces inside the braces are
allowed. Anything else between double braces (a template of the owner's own,
for example) is left as it is.

A value that is not there is never filled in as empty text: ``render`` raises
``GraphError("REF_UNKNOWN")`` instead, so a step cannot silently run on a
blank.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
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


def render(text: str, inputs: Mapping[str, StepOutput]) -> str:
    """Fill every reference in ``text`` from ``inputs`` (outputs by step ref).

    ``True`` / ``False`` read as yes / no, a list joins with ``", "``, an
    object reads as JSON. A filled value is not read again for references.
    An unknown step, an unknown field or a field with no value raises
    ``GraphError("REF_UNKNOWN")``.
    """

    def fill(match: re.Match[str]) -> str:
        ref, name = match["ref"], match["field"]
        output = inputs.get(ref)
        if output is None:
            raise GraphError(
                "REF_UNKNOWN",
                f'"{match[0]}" names a step whose output this step does not have: "{ref}".',
            )
        if not name:
            return output.text
        value = output.fields.get(name)
        if value is None:
            raise GraphError(
                "REF_UNKNOWN",
                f'"{match[0]}": step "{ref}" gave no value for "{name}".',
            )
        return _word(value)

    return REFERENCE_PATTERN.sub(fill, text)
