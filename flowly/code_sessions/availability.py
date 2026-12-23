"""Whether each engine can run a code session on this computer, and why not.

``engine_status`` answers for both engines in one list, the shape every
client gets (``code.sessions.engines``)::

    {"id", "name", "installed", "signedIn", "available", "reason"}

``reason`` (empty when available) is the first that applies:

* ``off``: code sessions are switched off (``tools.codeSessions.enabled``),
  or Claude Code is switched off as an engine (``providers.claudeCode``).
* ``cloud``: a Flowly cloud computer never runs them.
* ``sandbox``: this agent started inside Flowly's sandbox, where neither
  engine can read its sign-in.
* ``windows``: not yet available on Windows (stopping a turn there is not
  proven yet).
* ``missing``: the program is not installed.
* ``signed_out``: the program is installed but not signed in.

Sign-in is read only through the programs' own commands (``claude auth
status``, ``codex login status``); Flowly never reads their credentials.
Each answer is kept for ``STATUS_MAX_AGE_S``.
"""

from __future__ import annotations

import asyncio
import sys
import time
from typing import Any

from flowly.code_sessions import ENGINE_NAMES, ENGINES, enabled

STATUS_MAX_AGE_S = 30.0
_CODEX_STATUS_TIMEOUT_S = 10.0

_codex_status: dict[str, tuple[float, bool | None]] = {}


def claude_bin(config: Any) -> str | None:
    from flowly.claude_code.availability import claude_bin_for

    return claude_bin_for(getattr(getattr(config, "providers", None), "claude_code", None))


def codex_bin(config: Any) -> str | None:
    import os
    import shutil

    from flowly.code_sessions.codex_program import newest_codex
    from flowly.codex.app_server import _resolve_codex_bin

    cfg = getattr(getattr(config, "tools", None), "code_sessions", None)
    wanted = str(getattr(cfg, "codex_bin", "") or "codex")
    resolved = _resolve_codex_bin(wanted)
    if wanted == "codex":
        # No program named by the owner: the newest Codex on this computer.
        return newest_codex(resolved if os.path.isabs(resolved) else shutil.which(resolved))
    if os.sep in resolved or (os.altsep and os.altsep in resolved):
        return resolved if os.path.exists(resolved) else None
    return shutil.which(resolved)


async def codex_signed_in(binary: str, *, max_age_s: float = STATUS_MAX_AGE_S) -> bool | None:
    """``codex login status``: True signed in, False not, None unknown."""
    from flowly.claude_code.cli import end_tree, own_group_kwargs

    entry = _codex_status.get(binary)
    if entry is not None and time.monotonic() - entry[0] < max_age_s:
        return entry[1]
    answer: bool | None = None
    try:
        process = await asyncio.create_subprocess_exec(
            binary, "login", "status", stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, **own_group_kwargs(),
        )
    except OSError:
        process = None
    if process is not None:
        try:
            code = await asyncio.wait_for(process.wait(), _CODEX_STATUS_TIMEOUT_S)
            answer = code == 0
        except asyncio.TimeoutError:
            await end_tree(process)
        except asyncio.CancelledError:
            await end_tree(process)
            raise
    _codex_status[binary] = (time.monotonic(), answer)
    return answer


def forget_status() -> None:
    from flowly.claude_code.availability import forget_status as forget_claude

    _codex_status.clear()
    forget_claude()


def platform_reason() -> str:
    """What keeps code sessions from running here whatever the setting says.

    ``cloud`` (a cloud computer), ``sandbox`` (this home runs in Flowly's
    sandbox, where the engines cannot read their sign-in: it starts without
    it once code sessions are on), ``windows`` (not yet), or "".
    """
    from flowly.claude_code.availability import on_cloud_computer, sandboxed

    if on_cloud_computer():
        return "cloud"
    if sandboxed():
        return "sandbox"
    if sys.platform == "win32":
        return "windows"
    return ""


def _general_reason(config: Any) -> str:
    if not enabled(config):
        return "off"
    return platform_reason()


async def engine_status(config: Any, *, as_if_on: bool = False) -> list[dict[str, Any]]:
    """Both engines' rows, in ``ENGINES`` order.

    ``as_if_on`` reads them as they would be with code sessions on (the
    setting's own page shows whether each is installed and signed in before
    the owner turns them on).
    """
    from flowly.claude_code.availability import refresh_status

    general = platform_reason() if as_if_on else _general_reason(config)
    rows: list[dict[str, Any]] = []
    for engine in ENGINES:
        if engine == "claude_code":
            cfg = getattr(getattr(config, "providers", None), "claude_code", None)
            switched_off = cfg is not None and not getattr(cfg, "enabled", True)
            binary = None if switched_off else claude_bin(config)
        else:
            switched_off = False
            binary = codex_bin(config)
        installed = binary is not None
        signed_in: bool | None = None
        if installed and not general:
            if engine == "claude_code":
                status = await refresh_status(binary)
                signed_in = None if status is None else bool(status.logged_in)
            else:
                signed_in = await codex_signed_in(binary)
        reason = general or ("off" if switched_off else "") or (
            "missing" if not installed else "signed_out" if signed_in is False else "")
        rows.append({
            "id": engine, "name": ENGINE_NAMES[engine], "installed": installed,
            "signedIn": bool(signed_in), "available": not reason, "reason": reason,
        })
    return rows


async def engine_reason(config: Any, engine: str) -> str:
    """Why ``engine`` cannot run a session now ("" when it can)."""
    for row in await engine_status(config):
        if row["id"] == engine:
            return row["reason"]
    return "missing"
