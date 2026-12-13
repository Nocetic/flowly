"""The Claude Code and Codex sessions on this computer, as their own tools list them.

Only the engines' supported interfaces are read: ``claude agents --json``
(Claude Code sessions open now) and Codex's ``thread/list``. Nothing under
``~/.claude`` or ``~/.codex`` is read by Flowly's own code.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

from loguru import logger

from flowly.claude_code.cli import end_tree, own_group_kwargs

#: ``claude agents --json`` answers in well under a second (0.13 s measured).
AGENTS_TIMEOUT_S = 5.0


async def claude_agents(claude_bin: str, *, timeout_s: float = AGENTS_TIMEOUT_S) -> list[dict[str, Any]] | None:
    """The rows of ``claude agents --json``; None when it could not be read."""
    try:
        process = await asyncio.create_subprocess_exec(
            claude_bin, "agents", "--json",
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, **own_group_kwargs(),
        )
    except OSError as exc:
        logger.debug("[code-sessions] claude agents unavailable: {}", type(exc).__name__)
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout_s)
    except asyncio.TimeoutError:
        await end_tree(process)
        logger.info("[code-sessions] claude agents did not answer in {}s", timeout_s)
        return None
    except asyncio.CancelledError:
        await end_tree(process)
        raise
    try:
        rows = json.loads(stdout or b"null")
    except ValueError:
        return None
    if isinstance(rows, dict):
        rows = rows.get("agents") or rows.get("sessions")
    if not isinstance(rows, list):
        return None
    return [row for row in rows if isinstance(row, dict)]


async def claude_open_elsewhere(claude_bin: str, session_id: str, *, own_pids: set[int]) -> bool:
    """Whether the Claude Code session is open in another window right now.

    Flowly's own turns are left out by their process ids. When the list
    cannot be read the answer is False: the turn goes ahead (``--resume``
    of a session open elsewhere is Claude Code's own risk, and the person
    asked for this turn).
    """
    if not session_id:
        return False
    rows = await claude_agents(claude_bin)
    if not rows:
        return False
    for row in rows:
        if str(row.get("sessionId") or "") != session_id:
            continue
        try:
            pid = int(row.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid and pid in own_pids:
            continue
        return True
    return False
