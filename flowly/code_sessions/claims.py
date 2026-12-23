"""Which folders code sessions work in, across every agent on this computer.

Each agent keeps its runs in its own home, so one agent's registry cannot
see another's. A turn therefore also claims its folder in a folder every
agent on this computer shares (under the canonical home), and the two
limits hold for the computer, not for one agent: one session works in a
folder (or a folder inside or around it) at a time, and at most
``maxConcurrent`` run at once.

Claiming is atomic: the check and the write happen under one lock, so two
agents asking for the same folder at the same moment cannot both get it. A
claim names the agent process that holds it (pid and when it started); a
claim whose process is gone, or whose pid the system has given to another
program, is stale and is dropped on the next read, so a crashed gateway
never holds a folder.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from filelock import FileLock, Timeout
from loguru import logger

from flowly.code_sessions.folders import overlaps
from flowly.code_sessions.recovery import START_TOLERANCE_S, process_started_at
from flowly.pid_alive import pid_alive

_LOCK_TIMEOUT_S = 10.0
_own_start: float | None = None


@dataclass(frozen=True)
class Claim:
    run_id: str
    thread_id: str
    folder: str
    title: str
    home: str
    pid: int
    pid_started: float | None
    created_at: float


class ClaimRefused(Exception):
    """No turn can start: ``code`` is ``folder_busy`` or ``too_many``."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def claims_dir() -> Path:
    from flowly.profile import default_home

    return default_home() / "code-sessions" / "claims"


def _this_home() -> str:
    from flowly.profile import get_flowly_home

    return str(get_flowly_home())


def _own_process_start() -> float | None:
    global _own_start
    if _own_start is None:
        _own_start = process_started_at(os.getpid())
    return _own_start


def _lock() -> FileLock:
    folder = claims_dir()
    folder.mkdir(parents=True, exist_ok=True)
    return FileLock(str(folder / "claims.lock"), timeout=_LOCK_TIMEOUT_S)


def _holder_alive(claim: Claim) -> bool:
    if claim.pid == os.getpid():
        return True
    if not pid_alive(claim.pid):
        return False
    if claim.pid_started is None:
        return True
    started = process_started_at(claim.pid)
    return started is None or abs(started - claim.pid_started) <= START_TOLERANCE_S


def _read_all() -> list[Claim]:
    """Every live claim; stale and unreadable ones are removed. Call under the lock."""
    live: list[Claim] = []
    for path in sorted(claims_dir().glob("*.json")):
        try:
            claim = Claim(**json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, TypeError):
            path.unlink(missing_ok=True)
            continue
        if _holder_alive(claim):
            live.append(claim)
        else:
            logger.info("[code-sessions] dropped a stale folder claim for {} (process {} is gone)",
                        claim.folder, claim.pid)
            path.unlink(missing_ok=True)
    return live


def _path(run_id: str) -> Path:
    return claims_dir() / f"{run_id}.json"


def busy_reason(folder: str, *, limit: int, local: list[tuple[str, str, str]]) -> tuple[str, str] | None:
    """Why no turn could start in ``folder`` now, or None (reads, claims nothing).

    ``local`` is this agent's own working turns as (run_id, folder, title),
    leaving out the thread that asks; a turn a restart left recorded as
    running has no claim but still counts.
    """
    try:
        with _lock():
            claims = _read_all()
    except Timeout:
        return None
    return _reason(folder, limit=limit, claims=claims, local=local)


def _reason(folder: str, *, limit: int, claims: list[Claim],
            local: list[tuple[str, str, str]]) -> tuple[str, str] | None:
    # This agent's own registry is the truth for its own turns; claims are
    # how it sees the other agents' turns.
    here = _this_home()
    working: dict[str, tuple[str, str, bool]] = {}
    for run_id, cwd, title in local:
        working[run_id] = (cwd, title, False)
    for claim in claims:
        if claim.home != here:
            working.setdefault(claim.run_id, (claim.folder, claim.title, True))
    for cwd, title, elsewhere in working.values():
        if cwd and overlaps(Path(cwd), Path(folder)):
            who = " (another agent's)" if elsewhere else ""
            return ("folder_busy", f"Another code session{who} is working in {cwd}: '{title}'. "
                    "It can take this task when it finishes.")
    if len(working) >= limit:
        return ("too_many", f"{len(working)} code sessions are working on this computer, which is the limit.")
    return None


def claim(*, run_id: str, thread_id: str, folder: str, title: str, limit: int,
          local: list[tuple[str, str, str]]) -> None:
    """Claim ``folder`` for ``run_id``, or raise ClaimRefused. Check and write are one step."""
    try:
        with _lock():
            claims = [c for c in _read_all() if c.run_id != run_id]
            reason = _reason(folder, limit=limit, claims=claims,
                             local=[w for w in local if w[0] != run_id])
            if reason:
                raise ClaimRefused(*reason)
            record = Claim(run_id=run_id, thread_id=thread_id, folder=folder, title=title,
                           home=_this_home(), pid=os.getpid(), pid_started=_own_process_start(),
                           created_at=time.time())
            path = _path(run_id)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(asdict(record)), encoding="utf-8")
            os.replace(tmp, path)
    except Timeout:
        raise ClaimRefused("too_many", "Code sessions on this computer could not be checked just now. "
                                       "Try again in a moment.") from None


def release(run_id: str) -> None:
    """Give the folder back. Safe to call when nothing is claimed."""
    try:
        _path(run_id).unlink(missing_ok=True)
    except OSError as exc:
        logger.warning("[code-sessions] could not release the folder claim of {}: {}", run_id, exc)
