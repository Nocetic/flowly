"""Code-session limits hold for the computer, not for one agent.

Each agent keeps its runs in its own home; folder claims in the canonical
home are how one agent sees another's turns (flowly.code_sessions.claims).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from flowly.code_sessions import claims
from tests.test_code_session_runs import (  # noqa: F401 (fixtures)
    FakeEngine, _config, _ended, _folder, _idle, _manager, _spawn, engines_here, home,
)


def _as_agent(monkeypatch, agent_home: str) -> None:
    monkeypatch.setattr(claims, "_this_home", lambda: agent_home)


def _claim(run_id: str, folder: Path, *, limit: int = 3, title: str = "Other work") -> None:
    claims.claim(run_id=run_id, thread_id=f"thread-{run_id}", folder=str(folder), title=title,
                 limit=limit, local=[])


def test_another_agents_session_holds_its_folder_and_the_folders_around_it(tmp_path, monkeypatch):
    repo = _folder(tmp_path, "repo/app")
    _as_agent(monkeypatch, "/homes/second")
    _claim("r1", repo)

    _as_agent(monkeypatch, "/homes/first")
    for folder in (repo, repo.parent, _folder(tmp_path, "repo/app/src")):
        assert claims.busy_reason(str(folder), limit=3, local=[]) == (
            "folder_busy", f"Another code session (another agent's) is working in {repo}: 'Other work'. "
                           "It can take this task when it finishes.")
        with pytest.raises(claims.ClaimRefused) as refused:
            _claim("r2", folder)
        assert refused.value.code == "folder_busy"
    assert claims.busy_reason(str(_folder(tmp_path, "repo/other")), limit=3, local=[]) is None


def test_the_session_limit_counts_every_agent_on_the_computer(tmp_path, monkeypatch):
    _as_agent(monkeypatch, "/homes/second")
    _claim("r1", _folder(tmp_path, "a"))
    _as_agent(monkeypatch, "/homes/third")
    _claim("r2", _folder(tmp_path, "b"))

    _as_agent(monkeypatch, "/homes/first")
    mine = [("r3", str(_folder(tmp_path, "c")), "Mine")]
    assert claims.busy_reason(str(_folder(tmp_path, "d")), limit=3, local=mine) == (
        "too_many", "3 code sessions are working on this computer, which is the limit.")
    assert claims.busy_reason(str(_folder(tmp_path, "d")), limit=4, local=mine) is None


def test_a_released_claim_frees_the_folder(tmp_path, monkeypatch):
    repo = _folder(tmp_path)
    _as_agent(monkeypatch, "/homes/second")
    _claim("r1", repo)
    claims.release("r1")
    claims.release("r1")  # twice is harmless

    _as_agent(monkeypatch, "/homes/first")
    assert claims.busy_reason(str(repo), limit=3, local=[]) is None


def _write_claim(run_id: str, folder: Path, *, pid: int, pid_started: float | None) -> Path:
    path = claims.claims_dir() / f"{run_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "run_id": run_id, "thread_id": "t", "folder": str(folder), "title": "Old", "home": "/homes/gone",
        "pid": pid, "pid_started": pid_started, "created_at": 1.0}), encoding="utf-8")
    return path


def test_a_claim_whose_agent_process_is_gone_is_dropped(tmp_path):
    repo = _folder(tmp_path)
    done = subprocess.run([sys.executable, "-c", "import os; print(os.getpid())"],
                          capture_output=True, text=True, check=True)
    path = _write_claim("dead", repo, pid=int(done.stdout), pid_started=None)

    assert claims.busy_reason(str(repo), limit=3, local=[]) is None
    assert not path.exists()


def test_a_claim_whose_pid_now_names_another_program_is_dropped(tmp_path):
    repo = _folder(tmp_path)
    # The parent process is alive, but it did not start at the recorded time.
    path = _write_claim("reused", repo, pid=os.getppid(), pid_started=1000.0)

    assert claims.busy_reason(str(repo), limit=3, local=[]) is None
    assert not path.exists()


def test_an_unreadable_claim_is_dropped(tmp_path):
    claims.claims_dir().mkdir(parents=True, exist_ok=True)
    bad = claims.claims_dir() / "bad.json"
    bad.write_text("{not json", encoding="utf-8")

    assert claims.busy_reason(str(_folder(tmp_path)), limit=3, local=[]) is None
    assert not bad.exists()


def test_two_agents_asking_for_one_folder_at_once_get_it_once(tmp_path, monkeypatch):
    repo = _folder(tmp_path)
    monkeypatch.setattr(claims, "_this_home", lambda: f"/homes/{threading.get_ident()}")
    start = threading.Barrier(8)
    won: list[str] = []
    refused: list[str] = []

    def ask(n: int) -> None:
        start.wait()
        try:
            _claim(f"r{n}", repo)
            won.append(f"r{n}")
        except claims.ClaimRefused as exc:
            refused.append(exc.code)

    threads = [threading.Thread(target=ask, args=(n,)) for n in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(won) == 1
    assert refused == ["folder_busy"] * 7


# ── Through the manager ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_session_in_a_folder_another_agent_works_in_is_refused(tmp_path, home, monkeypatch):
    repo = _folder(tmp_path)
    real_home = claims._this_home
    monkeypatch.setattr(claims, "_this_home", lambda: "/homes/second")
    _claim("theirs", repo, title="Their fix")
    monkeypatch.setattr(claims, "_this_home", real_home)

    manager = _manager(home, tmp_path)
    refused = await _spawn(manager, repo)
    assert refused["status"] == "rejected"
    assert refused["code"] == "folder_busy"
    assert "another agent's" in refused["error"]


@pytest.mark.asyncio
async def test_a_turn_holds_its_folder_for_other_agents_until_it_ends(tmp_path, home, monkeypatch):
    repo = _folder(tmp_path)
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    started = await _spawn(manager, repo)
    assert started["status"] == "started"
    for _ in range(200):
        await asyncio.sleep(0.01)
        if engine.calls:
            break

    real_home = claims._this_home
    monkeypatch.setattr(claims, "_this_home", lambda: "/homes/second")
    assert claims.busy_reason(str(repo), limit=3, local=[])[0] == "folder_busy"
    monkeypatch.setattr(claims, "_this_home", real_home)

    engine.gate.set()
    await _ended(manager, started["run_id"])
    await _idle(manager)
    monkeypatch.setattr(claims, "_this_home", lambda: "/homes/second")
    assert claims.busy_reason(str(repo), limit=3, local=[]) is None


@pytest.mark.asyncio
async def test_a_turn_that_loses_the_race_for_its_folder_ends_and_says_why(tmp_path, home, monkeypatch):
    repo = _folder(tmp_path)
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine, config=_config())
    # Another agent claims the folder after this one was let in but before its turn starts.
    real_claim = claims.claim

    def lose(**kwargs):
        here = claims._this_home
        monkeypatch.setattr(claims, "_this_home", lambda: "/homes/second")
        real_claim(run_id="theirs", thread_id="t", folder=kwargs["folder"], title="Their fix", limit=3, local=[])
        monkeypatch.setattr(claims, "_this_home", here)
        return real_claim(**kwargs)

    monkeypatch.setattr(claims, "claim", lose)
    started = await _spawn(manager, repo)
    record = await _ended(manager, started["run_id"])
    assert record.error_code == "folder_busy"
    assert "another agent's" in (record.error or "")
    assert engine.calls == []
