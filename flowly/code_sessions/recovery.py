"""Ending a code-session turn's processes that Flowly no longer holds.

A turn's engine process (and the commands it started) outlives a gateway
that crashed or was killed: Claude Code finishes the turn it is on, and a
command it started can run on. The run records the engine's pid and when
it started (``engine_pid`` / ``engine_pid_started``); the next start ends
that process tree, but only when the pid still names the same process: a
pid the system has since given to another program is never touched.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from typing import Any

from loguru import logger

#: How far the process's start time may be from the one recorded (``ps``
#: reports whole seconds; the record is taken right after the start).
START_TOLERANCE_S = 2.0
_PS_TIMEOUT_S = 5.0


def process_started_at(pid: int) -> float | None:
    """When process ``pid`` started (epoch seconds); None when it is gone or unknown."""
    if pid <= 0:
        return None
    try:
        if sys.platform == "win32":
            out = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 f"[DateTimeOffset]::new((Get-Process -Id {int(pid)} -ErrorAction Stop).StartTime)"
                 ".ToUnixTimeMilliseconds()"],
                capture_output=True, text=True, timeout=_PS_TIMEOUT_S, check=False,
            )
            text = out.stdout.strip()
            return int(text) / 1000.0 if out.returncode == 0 and text.isdigit() else None
        out = subprocess.run(
            ["ps", "-o", "lstart=", "-p", str(int(pid))], capture_output=True, text=True,
            timeout=_PS_TIMEOUT_S, check=False, env={**os.environ, "LC_ALL": "C", "LANG": "C"},
        )
    except (OSError, subprocess.SubprocessError):
        return None
    text = " ".join(out.stdout.split())
    if out.returncode != 0 or not text:
        return None
    try:
        return time.mktime(time.strptime(text, "%a %b %d %H:%M:%S %Y"))
    except ValueError:
        logger.warning("[code-sessions] unreadable process start time: {!r}", text)
        return None


def end_recorded_turn(record: Any) -> bool:
    """End the process tree a run recorded, if that pid is still the same process.

    Returns whether a process was ended.
    """
    from flowly.claude_code.cli import end_pid_tree

    pid = int(getattr(record, "engine_pid", 0) or 0)
    recorded = float(getattr(record, "engine_pid_started", 0.0) or 0.0)
    if pid <= 0 or recorded <= 0:
        return False
    started = process_started_at(pid)
    if started is None:
        return False
    if abs(started - recorded) > START_TOLERANCE_S:
        logger.info("[code-sessions] [{}] pid {} now belongs to another process; left alone",
                    str(getattr(record, "run_id", ""))[:8], pid)
        return False
    try:
        end_pid_tree(pid)
    except Exception:  # noqa: BLE001 — recovery never stops the start
        logger.opt(exception=True).warning("[code-sessions] could not end a left-over engine process")
        return False
    logger.info("[code-sessions] [{}] ended the engine process a stopped turn left (pid {})",
                str(getattr(record, "run_id", ""))[:8], pid)
    return True
