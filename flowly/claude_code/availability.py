"""Can an agent on this computer run on Claude Code, and is Claude Code signed in?

Three answers, each cheap to read:

* ``claude_bin_for``: the ``claude`` program to run, or ``None`` when Claude
  Code cannot be an engine here (a cloud computer, switched off, or not
  installed).
* ``login_kind``: ``"cli"`` where the app can start Claude Code's own sign-in
  on this computer (macOS and Windows desktops); ``None`` elsewhere. On a Linux
  server the owner signs in over their own shell.
* the sign-in state, from ``claude auth status``. Reading it starts a process,
  so it is kept for ``STATUS_MAX_AGE_S`` and refreshed only from async code
  (``refresh_status``); sync readers such as the provider list take the last
  answer (``cached_status``).

A cloud computer never runs Claude Code: Anthropic's terms for running Claude
Code inside a product apply to the person's own computer, and the owner has not
cleared a hosted one (decision 2026-12-09).

Inside Flowly's sandbox (an agent started from a terminal with
``security.sandbox`` on) Claude Code can neither read its sign-in, which sits
in this computer's keychain, nor write its own files. A home whose agent runs
on Claude Code starts without the sandbox (flowly/sandbox/cli_wrap.py); one
that started inside it before Claude Code was picked offers no sign-in, and a
turn says to restart the agent (``sandboxed``).
"""

from __future__ import annotations

import asyncio
import os
import sys
import time

from flowly.claude_code.cli import ClaudeAuthStatus, auth_status, resolve_claude_bin

#: Set on every Flowly cloud computer (Fly machines).
CLOUD_ENV = "FLY_APP_NAME"
#: Why Claude Code cannot run in an agent started inside Flowly's sandbox.
SANDBOXED_TITLE = "Claude Code can't run inside Flowly's sandbox"
SANDBOXED_MESSAGE = ("This agent started inside the sandbox, where Claude Code can't read its sign-in. "
                     "Restart the agent: while an agent runs on Claude Code, it starts without the sandbox.")
#: How long one ``claude auth status`` answer is trusted.
STATUS_MAX_AGE_S = 30.0

_status: dict[str, tuple[float, ClaudeAuthStatus | None]] = {}
# One lock per event loop: an asyncio lock must not be shared across loops.
_locks: dict[int, asyncio.Lock] = {}


def on_cloud_computer() -> bool:
    return bool((os.environ.get(CLOUD_ENV) or "").strip())


def claude_bin_for(cfg) -> str | None:
    """The ``claude`` program an agent would run, or ``None`` when it cannot.

    ``cfg`` is ``providers.claude_code`` (:class:`ClaudeCodeConfig`).
    """
    if on_cloud_computer() or cfg is None or not getattr(cfg, "enabled", True):
        return None
    return resolve_claude_bin(str(getattr(cfg, "claude_bin", "") or "claude"))


def sandboxed() -> bool:
    """This agent runs inside Flowly's sandbox, where Claude Code cannot work."""
    from flowly.sandbox.cli_wrap import wrapped

    return wrapped()


def login_kind() -> str | None:
    """``"cli"`` where the app may start Claude Code's sign-in on this computer."""
    if on_cloud_computer() or sys.platform not in ("darwin", "win32"):
        return None
    return "cli"


def cached_status(claude_bin: str) -> ClaudeAuthStatus | None:
    """The last sign-in state read for ``claude_bin``, however old; ``None``
    when it was never read or could not be read."""
    entry = _status.get(claude_bin)
    return entry[1] if entry is not None else None


async def refresh_status(claude_bin: str, *, max_age_s: float = STATUS_MAX_AGE_S) -> ClaudeAuthStatus | None:
    """The sign-in state, read again when the kept one is older than ``max_age_s``.

    Concurrent callers share one read.
    """
    loop_id = id(asyncio.get_running_loop())
    lock = _locks.get(loop_id)
    if lock is None:
        _locks.clear()  # a previous loop's lock is never used again
        lock = _locks[loop_id] = asyncio.Lock()
    async with lock:
        entry = _status.get(claude_bin)
        if entry is not None and time.monotonic() - entry[0] < max_age_s:
            return entry[1]
        status = await auth_status(claude_bin)
        _status[claude_bin] = (time.monotonic(), status)
        return status


def forget_status() -> None:
    """Drop every kept sign-in state (after a sign-in or sign-out)."""
    _status.clear()


def row_state(cfg) -> dict:
    """The provider list's ``claude_code`` fields: ``installed``, ``hasKey``
    (signed in, as last read) and ``login``. Never starts a process."""
    if on_cloud_computer():
        return {"installed": False, "hasKey": False, "login": None}
    claude_bin = claude_bin_for(cfg)
    if sandboxed():
        # Claude Code cannot read its sign-in here, and a sign-in started here
        # could not save one: the row offers nothing until a restart.
        return {"installed": claude_bin is not None, "hasKey": False, "login": None}
    if claude_bin is None:
        return {"installed": False, "hasKey": False, "login": login_kind()}
    status = cached_status(claude_bin)
    return {
        "installed": True,
        "hasKey": bool(status is not None and status.logged_in),
        "login": login_kind(),
    }
