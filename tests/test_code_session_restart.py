"""A code session's turn across a shutdown, a crash and the next start.

A turn is never continued after a restart (its engine's own session keeps
what it did); its processes are ended — at a clean shutdown right away, after
a crash at the next start, and only when the recorded pid is still the same
process.
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from flowly.agent.subagent_registry import SubagentRegistry, SubagentRunRecord
from flowly.agent.subagent_threads import SubagentThreadRecord
from flowly.code_sessions.recovery import end_recorded_turn, process_started_at

from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    CHAT,
    FakeEngine,
    _ended,
    _folder,
    _idle,
    _manager,
    _spawn,
    engines_here,
    home,
)

POSIX = os.name == "posix"
pytestmark = pytest.mark.skipif(not POSIX, reason="stand-in process trees are POSIX here")


def _dead_pid() -> int:
    child = subprocess.Popen([sys.executable, "-c", "pass"])
    child.wait()
    return child.pid


def _stand_in(tmp_path: Path) -> tuple[subprocess.Popen, int]:
    """An 'engine' in its own group that started a 'command'; returns it and the command's pid."""
    marker = tmp_path / "grandchild.pid"
    code = (
        "import subprocess, sys, time, pathlib\n"
        "c = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(marker)!r}).write_text(str(c.pid))\n"
        "time.sleep(60)\n"
    )
    child = subprocess.Popen([sys.executable, "-c", code], start_new_session=True,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(200):
        if marker.exists() and marker.read_text().strip():
            break
        time.sleep(0.02)
    return child, int(marker.read_text())


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _gone(child: subprocess.Popen, grandchild: int, seconds: float = 5.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        child.poll()
        if child.returncode is not None and not _alive(grandchild):
            return True
        time.sleep(0.05)
    return False


def _cleanup(child: subprocess.Popen, grandchild: int) -> None:
    for pid in (grandchild, child.pid):
        try:
            os.kill(pid, 9)
        except OSError:
            pass
    child.wait(timeout=5)


def _left_running(home: Path, folder: Path, *, pid: int, started: float,
                  delivery: str = "pending") -> SubagentRunRecord:
    """A turn a crashed gateway left marked running, with its thread."""
    dead = {"instance": "gone", "pid": _dead_pid(), "identity": None, "boot": None, "host": "h"}
    registry = SubagentRegistry(home / "subagents" / "runs.json")
    run_id = "0f8fad5b-d9cb-469f-a165-70867728950e"
    now = time.time()
    record = SubagentRunRecord(
        run_id=run_id, child_session_key=f"subagent:{run_id}", parent_session_key=CHAT,
        parent_channel="desktop", parent_chat_id="chat-1", task="Fix the bug", label="Fix the bug",
        display_name="Fix the bug", model="", cleanup="keep", created_at=now - 30, started_at=now - 30,
        origin="owner", owner=dead, delivery_state=delivery, thread_id=run_id,
        engine="claude_code", cwd=str(folder), engine_pid=pid, engine_pid_started=started,
    )
    thread = SubagentThreadRecord(
        thread_id=run_id, parent_session_key=CHAT, child_session_key=f"subagent:{run_id}",
        created_at=now - 30, origin="owner", title="Fix the bug", engine="claude_code", cwd=str(folder),
        engine_session_id="S1",
    )
    registry.register(record, thread=thread)
    return record


async def _notices(manager, wait: float = 0.5) -> list[Any]:
    found = []
    try:
        while True:
            found.append(await asyncio.wait_for(manager.bus.consume_inbound(), wait))
    except asyncio.TimeoutError:
        return found


# ── Telling one process from another ─────────────────────────────────────────

def test_a_process_start_time_is_read_and_a_gone_pid_has_none():
    started = process_started_at(os.getpid())
    assert started is not None and abs(started - time.time()) < 24 * 3600
    assert process_started_at(_dead_pid()) is None
    assert process_started_at(0) is None


def test_a_recorded_pid_that_now_names_another_process_is_left_alone(tmp_path):
    child, grandchild = _stand_in(tmp_path)
    try:
        record = SubagentRunRecord(
            run_id="r", child_session_key="s", parent_session_key=CHAT, parent_channel="", parent_chat_id="",
            task="t", label="t", display_name="t", model="", cleanup="keep", created_at=0,
            engine="codex", engine_pid=child.pid, engine_pid_started=time.time() - 3600,
        )
        assert end_recorded_turn(record) is False
        time.sleep(0.2)
        assert child.poll() is None and _alive(grandchild)
    finally:
        _cleanup(child, grandchild)


# ── After a crash ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_next_start_ends_the_process_a_crashed_gateway_left(tmp_path, home):
    folder = _folder(tmp_path)
    child, grandchild = _stand_in(tmp_path)
    try:
        record = _left_running(home, folder, pid=child.pid, started=time.time())
        engine = FakeEngine()
        manager = _manager(home, tmp_path, engine=engine)
        manager.resume_enabled = True
        manager.resume_pending()

        assert _gone(child, grandchild), "the engine and the command it started still run"
        ended = manager.registry.get(record.run_id)
        assert (ended.outcome, ended.error_code) == ("interrupted", "process_restarted")
        assert "Claude Code's process was ended" in ended.error
        assert "give it the task again to continue" in ended.error
        notices = await _notices(manager)
        assert len(notices) == 1
        thread = manager.registry.get_thread(record.run_id)
        assert thread.active_run_id is None and thread.status == "open"

        # The next task continues the engine's own session.
        second = await manager.followup(record.run_id, "Try again", parent_session_key=CHAT, origin="owner")
        assert second["status"] == "started"
        await _ended(manager, second["run_id"])
        assert engine.calls[0]["session_id"] == "S1"
    finally:
        _cleanup(child, grandchild)


@pytest.mark.asyncio
async def test_a_crash_left_pid_now_another_process_is_not_ended(tmp_path, home):
    folder = _folder(tmp_path)
    child, grandchild = _stand_in(tmp_path)
    try:
        record = _left_running(home, folder, pid=child.pid, started=time.time() - 3600)
        manager = _manager(home, tmp_path)
        manager.resume_enabled = True
        manager.resume_pending()
        ended = manager.registry.get(record.run_id)
        assert ended.outcome == "interrupted" and "process was ended" not in ended.error
        time.sleep(0.2)
        assert child.poll() is None and _alive(grandchild)
    finally:
        _cleanup(child, grandchild)


@pytest.mark.asyncio
async def test_an_owner_driven_turn_is_ended_without_a_report(tmp_path, home):
    folder = _folder(tmp_path)
    record = _left_running(home, folder, pid=_dead_pid(), started=time.time(), delivery="not_required")
    manager = _manager(home, tmp_path)
    manager.resume_enabled = True
    manager.resume_pending()
    assert manager.registry.get(record.run_id).outcome == "interrupted"
    assert await _notices(manager) == []


@pytest.mark.asyncio
async def test_a_slow_start_still_records_which_process_is_the_engine(tmp_path, home):
    # Codex gives its pid only after its handshake. Stamped with the time of
    # that call, a slow handshake read as "another process" after a crash and
    # left Codex running. The process's own start time is what is recorded.
    child, grandchild = _stand_in(tmp_path)
    try:
        class SlowStart(FakeEngine):
            async def __call__(self, **kwargs: Any):
                self.calls.append(kwargs)
                await asyncio.sleep(2.5)  # the handshake
                kwargs["on_started"](child.pid)
                await asyncio.Event().wait()

        manager = _manager(home, tmp_path, engine=SlowStart())
        out = await _spawn(manager, _folder(tmp_path))
        expected = process_started_at(child.pid)
        for _ in range(400):
            await asyncio.sleep(0.01)
            record = manager.registry.get(out["run_id"])
            if record.engine_pid and record.engine_pid_started == expected:
                break
        record = manager.registry.get(out["run_id"])
        assert record.engine_pid == child.pid and record.engine_pid_started == expected
        # After a crash the next start ends it.
        assert end_recorded_turn(record) is True
        assert _gone(child, grandchild), "the engine was left running"
        await manager.shutdown(wait_seconds=1.0)
    finally:
        _cleanup(child, grandchild)


# ── A clean shutdown ─────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_clean_shutdown_ends_the_engine_tree_and_reports_the_turn(tmp_path, home):
    child, grandchild = _stand_in(tmp_path)
    try:
        class Working(FakeEngine):
            async def __call__(self, **kwargs: Any):
                self.calls.append(kwargs)
                kwargs["on_started"](child.pid)
                kwargs["on_session"]("S1")
                await asyncio.Event().wait()

        engine = Working()
        manager = _manager(home, tmp_path, engine=engine)
        manager.resume_enabled = True
        out = await _spawn(manager, _folder(tmp_path))
        for _ in range(100):
            await asyncio.sleep(0.01)
            if manager.registry.get(out["run_id"]).engine_pid:
                break

        assert await manager.shutdown(wait_seconds=1.0) == 1
        assert _gone(child, grandchild), "a shutdown left the engine running"
        record = await _ended(manager, out["run_id"])
        assert (record.outcome, record.error_code) == ("interrupted", "shutdown")
        assert record.error.startswith("Flowly shut down while Claude Code worked on this task")
        # The conversation hears of it (now, or at the next start).
        assert record.delivery_state in ("pending", "queued")
    finally:
        _cleanup(child, grandchild)


# ── Stopping the conversation's turn ─────────────────────────────────────────

@pytest.mark.asyncio
async def test_stopping_the_agents_turn_leaves_a_code_session_running(tmp_path, home):
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path))
    flowly_sub = json.loads(await manager.spawn(task="Look", origin="agent", parent_session_key=CHAT))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if engine.calls:
            break

    manager.cancel_children(CHAT)
    await asyncio.sleep(0.1)
    assert manager.registry.get(out["run_id"]).ended_at is None
    assert out["run_id"] in manager._running_tasks
    engine.gate.set()
    record = await _ended(manager, out["run_id"])
    assert record.outcome == "ok"
    assert manager.registry.get(flowly_sub["run_id"]).ended_at is not None
    await _idle(manager)
