"""The model a side job (memory recall) runs on, from the agent's own model.

One place decides it so every side job agrees. "Automatic" means the fast
model of the provider the agent already uses, written the way that provider
writes ids; where no fast model is known it is the agent's own model. Nothing
here proves the id exists: a side job must survive the call failing.
"""

from __future__ import annotations

import re

_CLAUDE = re.compile(r"(?P<prefix>(?:[\w.-]+/)?)claude-(?:opus|sonnet|fable|mythos|haiku)-\d+(?P<sep>[.-])\d+")
_GEMINI = re.compile(r"(?P<prefix>(?:[\w.-]+/)?)gemini-(?P<ver>\d+(?:\.\d+)?)-(?:pro|flash)(?:-lite)?\b")


def helper_model(agent_model: str, setting: str = "") -> str | None:
    """The side-job model, or None when side jobs must not call a model.

    ``setting`` is the owner's choice: "" automatic, "off" none, anything else
    used as given."""
    choice = (setting or "").strip()
    if choice.lower() == "off":
        return None
    if choice:
        return choice
    model = (agent_model or "").strip()
    if not model:
        return None
    m = _CLAUDE.search(model)
    if m:
        prefix, sep = m.group("prefix"), m.group("sep")
        # Anthropic's API writes the version with a dash, routers with a dot.
        return f"{prefix}claude-haiku-5{sep}5"
    m = _GEMINI.search(model)
    if m:
        return f"{m.group('prefix')}gemini-{m.group('ver')}-flash"
    return model
