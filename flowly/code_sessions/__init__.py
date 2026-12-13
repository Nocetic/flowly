"""Code sessions: Claude Code or Codex working in a folder, on the owner's word.

A code session is a subagent thread whose turns run on an engine instead of
Flowly's own child loop (``SubagentManager._run_subagent`` picks the
runner). The thread keeps the engine's own session id, so every turn
continues the same Claude Code session or Codex thread. Design:
flowly-internal ``core/docs/engineering/2026-12-13-code-sessions-plan.md``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

ENGINES: tuple[str, ...] = ("claude_code", "codex")
ENGINE_NAMES: dict[str, str] = {"claude_code": "Claude Code", "codex": "Codex"}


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
