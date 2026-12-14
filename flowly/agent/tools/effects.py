"""What a tool call does to the world, so a trial run can keep it inside.

Every tool has a mark:

- ``read``: it only looks (a file, a page, a search, the agent's memory).
- ``local``: it changes this computer only (files, memory, artifacts, plans,
  a shell command).
- ``outward``: it reaches a person or a service, or schedules something
  (mail, messages, calls, calendars and other services, scheduled jobs).

A tool that does not say is ``outward``. A tool with actions answers per call
(``Tool.effect_of``), and an action it does not know is ``outward``. An MCP
tool is ``read`` only when its server declares ``readOnlyHint``.

In a trial run of a workflow, ``ToolRegistry.execute`` refuses every outward
call and returns ``TRIAL_REFUSAL`` instead of running it. A shell command is
``local``: it can still reach the network in a trial; the trial leaves it
under the home's own exec security, and the run's record says a command ran.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

EFFECTS = ("read", "local", "outward")

TRIAL_REFUSAL = (
    "Not done: this is a trial run, and this call would reach outside this computer. "
    "Say what you would have done instead."
)


def mcp_effect(annotations: Any) -> str:
    """``read`` when an MCP tool's annotations say ``readOnlyHint: true``, else ``outward``.

    Annotations arrive as the wire dict or as the SDK's model object; only a
    real ``True`` counts, so a missing, null or string hint stays outward.
    """
    if isinstance(annotations, Mapping):
        hint = annotations.get("readOnlyHint")
    elif annotations is None or isinstance(annotations, (str, bytes)):
        hint = None
    else:
        hint = getattr(annotations, "readOnlyHint", None)
    return "read" if hint is True else "outward"


def action_effect(
    arguments: Any,
    *,
    read: frozenset[str] = frozenset(),
    local: frozenset[str] = frozenset(),
    default: str = "",
    key: str = "action",
) -> str:
    """The mark of one call of a tool with actions.

    ``read`` and ``local`` name the actions with those marks; every other
    action is ``outward``. ``default`` is the action ``execute`` runs when the
    call names none. Matching ignores case and surrounding spaces only.
    """
    raw: Any = arguments.get(key) if isinstance(arguments, Mapping) else None
    if raw is None:
        raw = default
    if not isinstance(raw, str):
        return "outward"
    action = raw.strip().lower()
    if action in read:
        return "read"
    if action in local:
        return "local"
    return "outward"


def safe_effect(tool: Any, arguments: Mapping[str, Any]) -> str:
    """A tool's mark for this call; ``outward`` when it cannot say or says something odd."""
    try:
        effect = tool.effect_of(dict(arguments))
    except Exception:  # noqa: BLE001 - a tool that cannot tell is treated as reaching out
        return "outward"
    return effect if effect in EFFECTS else "outward"
