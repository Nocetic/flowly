"""The Claude Code and Codex sessions on this computer, as their own tools list them.

Only the engines' supported interfaces are read: ``claude agents --json``
(Claude Code sessions open now) and Codex's ``thread/list``. Nothing under
``~/.claude`` or ``~/.codex`` is read by Flowly's own code.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.claude_code.cli import end_tree, own_group_kwargs

#: ``claude agents --json`` answers in well under a second (0.13 s measured).
AGENTS_TIMEOUT_S = 5.0


async def claude_agents(claude_bin: str, *, timeout_s: float = AGENTS_TIMEOUT_S,
                        include_done: bool = False) -> list[dict[str, Any]] | None:
    """The rows of ``claude agents --json``; None when it could not be read.

    ``include_done`` adds ``--all``: background sessions that have finished.
    """
    try:
        process = await asyncio.create_subprocess_exec(
            claude_bin, "agents", "--json", *(("--all",) if include_done else ()),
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


# ── The list of this computer's sessions ────────────────────────────────────
#
# Row shape for both engines: {"engine", "sessionId", "title", "folder",
# "updatedAt" (epoch seconds), "state": "open" | "idle", "source": "flowly" |
# "terminal" | "app" | "other"}. Flowly's own code sessions are left out:
# they are listed from the thread store.

#: How long one engine's whole list may take, the Codex app-server's start included.
LIST_TIMEOUT_S = 10.0
#: Codex ``originator`` (the client that started a thread) → the row's source.
_CODEX_SOURCES = {
    "flowly": "flowly",
    "Codex Desktop": "app",
    "codex-tui": "terminal",
    "codex_cli_rs": "terminal",
    "codex_exec": "terminal",
}


class ListFailed(Exception):
    """One engine's list could not be read; ``code`` says why."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _epoch(value: Any) -> float | None:
    """Seconds since the epoch from seconds, milliseconds or an ISO-8601 time."""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return float(value) / 1000.0 if value > 1e12 else float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _alive(pid: int) -> bool:
    if pid <= 0 or os.name == "nt":
        # On Windows os.kill(pid, 0) would end the process (code sessions are
        # off there until task 15 gives it its own check).
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except (PermissionError, OSError):
        return True
    return True


def _title(text: Any, limit: int = 80) -> str:
    line = " ".join(str(text or "").split())
    return line if len(line) <= limit else line[: limit - 1].rstrip() + "…"


async def claude_open_sessions(claude_bin: str, *, own_pids: set[int], own_session_ids: set[str],
                               timeout_s: float = AGENTS_TIMEOUT_S) -> list[dict[str, Any]]:
    """Claude Code sessions open now (and finished background ones), newest first.

    Closed interactive sessions are not listed: Claude Code's supported
    interface does not list them, and Flowly reads nothing under ``~/.claude``.
    Raises :class:`ListFailed` when ``claude agents`` cannot be read.
    """
    rows = await claude_agents(claude_bin, timeout_s=timeout_s, include_done=True)
    if rows is None:
        raise ListFailed("unreadable")
    found: dict[str, dict[str, Any]] = {}
    for row in rows:
        session_id = str(row.get("sessionId") or "")
        if not session_id or session_id in own_session_ids:
            continue
        try:
            pid = int(row.get("pid") or 0)
        except (TypeError, ValueError):
            pid = 0
        if pid and pid in own_pids:
            continue
        folder = str(row.get("cwd") or "")
        entry = {
            "engine": "claude_code", "sessionId": session_id,
            "title": _title(row.get("name")), "folder": folder,
            "updatedAt": _epoch(row.get("startedAt")),
            "state": "open" if _alive(pid) else "idle",
            "source": "terminal" if row.get("kind") == "interactive" else "other",
        }
        # One session can show twice (a window and its background half): keep the open one.
        if session_id not in found or entry["state"] == "open":
            found[session_id] = entry
    return sorted(found.values(), key=lambda r: r["updatedAt"] or 0.0, reverse=True)


async def codex_sessions(codex_bin: str, *, own_session_ids: set[str], limit: int = 50, cursor: str = "",
                         timeout_s: float = LIST_TIMEOUT_S) -> tuple[list[dict[str, Any]], str]:
    """One page of Codex's threads (the ones its own apps list), newest first, and the next cursor.

    Read through a short-lived ``codex app-server`` (``thread/list``, no
    model call). Raises :class:`ListFailed` when it cannot be read in time.
    """
    from flowly.codex.app_server import CodexAppServerClient

    async def read() -> dict[str, Any]:
        client = await CodexAppServerClient.spawn(codex_bin=codex_bin, cwd=str(Path.home()),
                                                  client_name="flowly-list")
        try:
            params: dict[str, Any] = {"limit": max(1, min(int(limit), 100))}
            if cursor:
                params["cursor"] = cursor
            return await client.request("thread/list", params, timeout=timeout_s)
        finally:
            # Shielded: a deadline cancels this read, and the process must end anyway.
            await asyncio.shield(client.close(grace=1.0))

    started = time.monotonic()
    try:
        page = await asyncio.wait_for(read(), timeout_s)
    except asyncio.TimeoutError as exc:
        logger.info("[code-sessions] codex thread/list did not answer in {}s", timeout_s)
        raise ListFailed("timeout") from exc
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.info("[code-sessions] codex thread/list failed: {}", type(exc).__name__)
        raise ListFailed("unreadable") from exc
    logger.debug("[code-sessions] codex thread/list in {:.2f}s", time.monotonic() - started)
    if not isinstance(page, dict):
        raise ListFailed("unreadable")
    out: list[dict[str, Any]] = []
    for row in page.get("data") or []:
        if not isinstance(row, dict) or row.get("ephemeral"):
            continue
        thread_id = str(row.get("id") or "")
        if not thread_id or thread_id in own_session_ids:
            continue
        status = (row.get("status") or {}).get("type") if isinstance(row.get("status"), dict) else ""
        out.append({
            "engine": "codex", "sessionId": thread_id,
            "title": _title(row.get("name") or row.get("preview")),
            "folder": str(row.get("cwd") or ""),
            "updatedAt": _epoch(row.get("updatedAt") or row.get("recencyAt") or row.get("createdAt")),
            # A list read through its own process sees no other process's
            # hold on a thread (``notLoaded``): "open" only when Codex says so.
            "state": "open" if status == "active" else "idle",
            "source": _CODEX_SOURCES.get(str(row.get("originator") or ""), "other"),
        })
    next_cursor = page.get("nextCursor")
    return out, next_cursor if isinstance(next_cursor, str) else ""
