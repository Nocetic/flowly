"""Find the person's ``claude`` program and read whether it is signed in.

``claude auth status --json`` also prints the account's email and
organisation. Those are the person's, not Flowly's: only ``loggedIn``,
``authMethod`` and ``subscriptionType`` are read, and the output is never
logged.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import signal
import sys
from dataclasses import dataclass

from loguru import logger

# Where the official installers put ``claude`` when the gateway runs with a
# minimal PATH (launchd, a Windows service).
_FALLBACK_DIRS: tuple[str, ...] = tuple(
    path for path in (
        os.path.expanduser("~/.local/bin"),
        os.path.expanduser("~/.claude/local"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        os.path.expanduser("~/.npm-global/bin"),
        os.path.join(os.environ.get("APPDATA", ""), "npm") if os.environ.get("APPDATA") else "",
    ) if path
)


@dataclass(frozen=True)
class ClaudeAuthStatus:
    logged_in: bool
    auth_method: str
    subscription_type: str


def own_group_kwargs() -> dict:
    """Spawn arguments that give the child its own process group.

    Claude Code starts its own children (MCP servers, shell commands). Ending
    only the direct child would leave them running, holding its pipes open.
    """
    if sys.platform == "win32":
        import subprocess

        return {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
    return {"start_new_session": True}


def signal_tree(process: asyncio.subprocess.Process, sig: int) -> None:
    """Send ``sig`` to the child's whole process group (POSIX), or end it (Windows)."""
    if process.returncode is not None:
        return
    try:
        if sys.platform == "win32":
            if sig == signal.SIGINT:
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                process.kill()
        else:
            os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        pass


async def end_tree(process: asyncio.subprocess.Process, *, grace_s: float = 0) -> None:
    """Interrupt the child's tree, kill it after ``grace_s``, and reap it."""
    if grace_s > 0:
        signal_tree(process, signal.SIGINT)
        try:
            await asyncio.wait_for(process.wait(), grace_s)
            return
        except asyncio.TimeoutError:
            pass
    signal_tree(process, signal.SIGKILL if sys.platform != "win32" else signal.SIGTERM)
    await process.wait()


def resolve_claude_bin(name: str) -> str | None:
    """Absolute path of the claude program, or None when it is not installed.

    An explicit path is returned only if it is an executable file. A bare
    name is looked up on PATH plus the installers' usual directories.
    """
    name = (name or "").strip()
    if not name:
        return None
    if os.sep in name or (os.altsep and os.altsep in name):
        return name if os.path.isfile(name) and os.access(name, os.X_OK) else None
    search = os.pathsep.join([os.environ.get("PATH", ""), *_FALLBACK_DIRS])
    return shutil.which(name, path=search)


async def auth_status(claude_bin: str, *, timeout_s: float = 10) -> ClaudeAuthStatus | None:
    """Whether Claude Code is signed in, or None when that can't be told."""
    try:
        process = await asyncio.create_subprocess_exec(
            claude_bin, "auth", "status", "--json",
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            **own_group_kwargs(),
        )
    except OSError as exc:
        logger.debug("[claude-code] auth status unavailable: {}", type(exc).__name__)
        return None
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout_s)
    except asyncio.TimeoutError:
        await end_tree(process)
        logger.debug("[claude-code] auth status timed out")
        return None
    try:
        payload = json.loads(stdout)
    except ValueError:
        return None
    if not isinstance(payload, dict) or not isinstance(payload.get("loggedIn"), bool):
        return None
    return ClaudeAuthStatus(
        logged_in=payload["loggedIn"],
        auth_method=str(payload.get("authMethod") or ""),
        subscription_type=str(payload.get("subscriptionType") or ""),
    )
