"""Code sessions: Claude Code or Codex working in a folder, on the owner's word.

A code session is a subagent thread whose turns run on an engine instead of
Flowly's own child loop (``SubagentManager._run_subagent`` picks the
runner). The thread keeps the engine's own session id, so every turn
continues the same Claude Code session or Codex thread. Design:
flowly-internal ``core/docs/engineering/2026-12-13-code-sessions-plan.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

ENGINES: tuple[str, ...] = ("claude_code", "codex")
ENGINE_NAMES: dict[str, str] = {"claude_code": "Claude Code", "codex": "Codex"}
#: Effort levels each engine takes (its own names).
EFFORTS: dict[str, tuple[str, ...]] = {
    "claude_code": ("low", "medium", "high", "xhigh", "max"),
    "codex": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
}
PERMISSIONS: tuple[str, ...] = ("auto", "ask")
#: ``adopt`` value that continues the folder's latest Claude Code session.
#: The Codex item that stands for a summary of the conversation.
COMPACTION_ITEM = "contextCompaction"
ADOPT_LATEST = "latest"
# What reaches an engine's command line: never a value that reads as a flag.
_MODEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/\[\]-]{0,99}")
_SESSION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{7,127}")


def settings_error(engine: str, *, model: str = "", effort: str = "", permission: str = "",
                   adopt: str = "") -> str:
    """Why these session settings are refused, or "" when they are fine."""
    name = ENGINE_NAMES.get(engine, engine)
    if engine not in ENGINES:
        return "engine is claude_code or codex."
    if model and not _MODEL.fullmatch(model):
        return "That model name is not one an engine takes."
    if effort and effort not in EFFORTS[engine]:
        return f"{name} takes effort {', '.join(EFFORTS[engine])}."
    if permission and permission not in PERMISSIONS:
        return "permission is auto or ask."
    if adopt == ADOPT_LATEST:
        if engine != "claude_code":
            return "Only Claude Code continues a folder's latest session."
    elif adopt and not _SESSION_ID.fullmatch(adopt):
        return "That session id is not one an engine takes."
    return ""


def enabled(config: Any) -> bool:
    """Whether code sessions are switched on for this home."""
    try:
        return bool(config.tools.code_sessions.enabled)
    except AttributeError:
        return False


@dataclass
class EngineTurn:
    """What one engine turn came to."""

    final_text: str = ""
    status: str = "ok"            # "ok" | "error" | "cancelled"
    error: str | None = None
    error_code: str | None = None
    session_id: str = ""
    usage: dict[str, int] = field(default_factory=dict)
    model: str = ""
    # The engine's context after its last model call, and its size; 0: not said.
    context_used: int = 0
    context_window: int = 0
