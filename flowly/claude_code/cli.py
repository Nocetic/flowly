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


def process_tree(pid: int) -> list[int]:
    """The pid's descendants, deepest first, then the pid itself.

    Empty when the pid is gone. Read before anything is killed: once a
    parent dies its children are re-parented and can no longer be found.
    Claude Code puts each shell command in a process group of its own, so
    the group alone does not reach them. Windows returns ``[pid]``;
    ``taskkill /T`` walks the tree there.
    """
    if pid <= 0:
        return []
    if sys.platform == "win32":
        return [pid] if _pid_exists(pid) else []
    import subprocess

    try:
        table = subprocess.run(
            ["ps", "-axo", "pid=,ppid="], capture_output=True, text=True, timeout=5, check=False,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return [pid] if _pid_exists(pid) else []
    children: dict[int, list[int]] = {}
    seen: set[int] = set()
    for line in table.splitlines():
        parts = line.split()
        if len(parts) != 2:
            continue
        try:
            child, parent = int(parts[0]), int(parts[1])
        except ValueError:
            continue
        seen.add(child)
        children.setdefault(parent, []).append(child)
    if pid not in seen:
        return []
    ordered: list[int] = []

    def walk(node: int, depth: int) -> None:
        if depth > 64:
            return
        for child in children.get(node, ()):
            walk(child, depth + 1)
            ordered.append(child)

    walk(pid, 0)
    ordered.append(pid)
    return ordered


def _pid_exists(pid: int) -> bool:
    from flowly.pid_alive import pid_alive

    return pid_alive(pid)
    return True


def _kill_pids(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass


def _taskkill(pid: int) -> None:
    import subprocess

    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pass


def end_pid_tree(pid: int) -> None:
    """Kill a process and everything it started, by pid.

    For a process this interpreter does not hold a handle to (one left
    behind by a gateway that died). The caller has already checked that the
    pid still names the process it means.
    """
    if pid <= 0:
        return
    if sys.platform == "win32":
        _taskkill(pid)
        return
    tree = process_tree(pid)
    if not tree:
        return
    try:
        os.killpg(pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    _kill_pids(tree)


async def end_tree(process: asyncio.subprocess.Process, *, grace_s: float = 0) -> None:
    """Interrupt the child's tree, kill it after ``grace_s``, and reap it.

    The tree is read before any signal and killed by pid as well as by
    group: a command Claude Code started lives in a group of its own and
    would otherwise outlive a stop.
    """
    tree = process_tree(process.pid) if process.returncode is None else []
    if grace_s > 0 and process.returncode is None:
        signal_tree(process, signal.SIGINT)
        try:
            await asyncio.wait_for(process.wait(), grace_s)
        except asyncio.TimeoutError:
            pass
        else:
            _end_leftovers(tree)
            return
        tree = _merge(process_tree(process.pid), tree)
    if sys.platform == "win32":
        if process.returncode is None:
            _taskkill(process.pid)
        signal_tree(process, signal.SIGTERM)
    else:
        signal_tree(process, signal.SIGKILL)
        _kill_pids([pid for pid in tree if pid != process.pid])
    await process.wait()


def _merge(first: list[int], second: list[int]) -> list[int]:
    seen = set(first)
    return first + [pid for pid in second if pid not in seen]


def end_leftovers_of(top_pid: int, tree: list[int]) -> None:
    """After ``top_pid`` exited, kill what it started that still runs.

    ``tree`` was read while it ran (``process_tree``); its group is killed
    too, for a child that was re-parented before the tree was read. The
    top pid itself is never signalled again: it may name another program now.
    """
    if sys.platform == "win32" or top_pid <= 0:
        return
    try:
        os.killpg(top_pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    _kill_pids([pid for pid in tree if pid != top_pid and _pid_exists(pid)])


def end_tree_now(pid: int) -> None:
    """Windows: end a process and everything it started (``taskkill /T /F``)."""
    _taskkill(pid)


def _end_leftovers(tree: list[int]) -> None:
    """Kill what is still running of a tree whose top exited on the interrupt."""
    if sys.platform == "win32":
        return
    _kill_pids([pid for pid in tree if _pid_exists(pid)])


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
