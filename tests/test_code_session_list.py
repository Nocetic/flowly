"""This computer's code sessions: Flowly's own and the ones Claude Code and Codex list.

Fake ``claude`` and ``codex`` executables answer the way the recorded
contracts say the real ones do (tests/fixtures/code_sessions/*/contract.json):
``claude agents --json --all`` rows, and a ``codex app-server`` that answers
``initialize`` and ``thread/list``. Each fake appends its argv to a log, so a
test can count how often it ran.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from flowly.channels import feature_rpc
from flowly.channels.feature_rpc import dispatch
from flowly.code_sessions import availability, outside
from flowly.code_sessions.outside import ListFailed, claude_open_sessions, codex_sessions

from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    CHAT,
    FakeEngine,
    _ended,
    _folder,
    _manager,
    engines_here,
    home,
)

DEAD_PID = 999_999


def _fake(path: Path, body: str) -> str:
    path.write_text(f"#!{sys.executable}\n{body}")
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    return str(path)


def _claude(tmp_path: Path, rows: list[dict] | None, *, hang: float = 0.0) -> str:
    log = tmp_path / "claude.log"
    return _fake(tmp_path / "claude", f"""
import json, sys, time
open({str(log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
time.sleep({hang})
rows = json.loads({json.dumps(json.dumps(rows))})
print("not json" if rows is None else json.dumps(rows))
""")


CODEX_PAGES = {
    "": {"data": [
        {"id": "T-app", "name": "Theme fix", "preview": "fix the theme", "cwd": "/work/a", "updatedAt": 1_797_131_375,
         "originator": "Codex Desktop", "source": "vscode", "status": {"type": "notLoaded"}, "ephemeral": False},
        {"id": "T-tui", "name": None, "preview": "  explain\n the   relay 502  ", "cwd": "/work/b",
         "updatedAt": 1_797_131_000, "originator": "codex-tui", "source": "cli", "status": {"type": "notLoaded"}},
        {"id": "T-ours", "name": "Video preview", "cwd": "/work/a", "updatedAt": 1_797_131_400,
         "originator": "flowly", "source": "vscode", "status": {"type": "notLoaded"}},
        {"id": "T-gone", "name": "scratch", "cwd": "/work/a", "updatedAt": 1, "originator": "flowly",
         "ephemeral": True},
    ], "nextCursor": "page-2"},
    "page-2": {"data": [
        {"id": "T-old", "name": "Old flowly task", "cwd": "/work/c", "createdAt": 1_780_000_000,
         "originator": "flowly", "source": "vscode", "status": {"type": "notLoaded"}},
        {"id": "T-x", "name": "Someone else", "cwd": "/work/d", "updatedAt": 1_780_000_100,
         "originator": "some_ide", "source": "vscode", "status": {"type": "active"}},
    ], "nextCursor": None},
}


def _codex(tmp_path: Path, *, hang_in: str = "", hang: float = 0.0) -> str:
    log = tmp_path / "codex.log"
    return _fake(tmp_path / "codex", f"""
import json, sys, time
open({str(log)!r}, "a").write(" ".join(sys.argv[1:]) + "\\n")
pages = json.loads({json.dumps(json.dumps(CODEX_PAGES))})
for line in sys.stdin:
    msg = json.loads(line)
    method = msg.get("method")
    if method == {hang_in!r}:
        time.sleep({hang})
    if "id" not in msg:
        continue
    if method == "initialize":
        result = {{"userAgent": "fake"}}
    elif method == "thread/list":
        open({str(log)!r}, "a").write("list " + json.dumps(msg["params"]) + "\\n")
        result = pages[msg["params"].get("cursor") or ""]
    else:
        print(json.dumps({{"id": msg["id"], "error": {{"code": -32601, "message": "no"}}}}), flush=True)
        continue
    print(json.dumps({{"id": msg["id"], "result": result}}), flush=True)
""")


def _runs(tmp_path: Path, name: str) -> int:
    log = tmp_path / f"{name}.log"
    if not log.exists():
        return 0
    return sum(1 for line in log.read_text().splitlines() if not line.startswith("list "))


def _claude_rows() -> list[dict]:
    me = os.getpid()
    return [
        # Open in a terminal now (a live pid).
        {"id": "a1", "sessionId": "S-terminal", "name": "relay 502", "cwd": "/work/server", "kind": "interactive",
         "pid": me, "startedAt": "2026-12-13T09:00:00Z", "status": "idle", "state": None},
        # Flowly's own turn, known by its process.
        {"id": "a2", "sessionId": "S-ownpid", "name": "Video preview", "cwd": "/work/a", "kind": "interactive",
         "pid": 4242, "startedAt": 1_797_131_000_000, "status": "busy", "state": None},
        # Flowly's own session, known by its id (its process has ended).
        {"id": "a3", "sessionId": "S-ownid", "name": "Theme", "cwd": "/work/a", "kind": "interactive",
         "pid": DEAD_PID, "startedAt": 1_797_131_100, "status": "idle", "state": None},
        # Another tool's `claude -p` child: it stays.
        {"id": "a4", "sessionId": "S-other-p", "name": None, "cwd": "/work/b", "kind": "interactive",
         "pid": DEAD_PID, "startedAt": 1_797_000_000_000, "status": "idle", "state": None},
        # A finished background session (from --all), listed twice.
        {"id": "a5", "sessionId": "S-bg", "name": "nightly cleanup", "cwd": "/work/c", "kind": "background",
         "pid": DEAD_PID, "startedAt": 1_796_000_000_000, "status": "completed", "state": None},
        {"id": "a6", "sessionId": "S-bg", "name": "nightly cleanup", "cwd": "/work/c", "kind": "background",
         "pid": None, "startedAt": 1_796_000_000_000, "status": "completed", "state": None},
        {"id": "a7", "cwd": "/work/x"},  # no session: skipped
    ]


# ── Claude Code ──────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_claude_rows_leave_flowlys_own_out_and_keep_others(tmp_path):
    binary = _claude(tmp_path, _claude_rows())
    rows = await claude_open_sessions(binary, own_pids={4242}, own_session_ids={"S-ownid"})
    assert [r["sessionId"] for r in rows] == ["S-terminal", "S-other-p", "S-bg"]
    term, other, background = rows
    nine = datetime(2026, 12, 13, 9, tzinfo=timezone.utc).timestamp()
    assert term == {"engine": "claude_code", "sessionId": "S-terminal", "title": "relay 502", "folder": "/work/server",
                    "updatedAt": nine, "state": "open", "source": "terminal"}
    assert other["state"] == "idle" and other["title"] == "" and other["updatedAt"] == 1_797_000_000.0
    assert background["source"] == "other" and background["state"] == "idle"
    assert (tmp_path / "claude.log").read_text().split() == ["agents", "--json", "--all"]


@pytest.mark.asyncio
async def test_claude_list_that_cannot_be_read_fails_with_why(tmp_path):
    with pytest.raises(ListFailed) as failed:
        await claude_open_sessions(_claude(tmp_path, None), own_pids=set(), own_session_ids=set())
    assert failed.value.code == "unreadable"


@pytest.mark.asyncio
async def test_claude_list_that_hangs_returns_within_its_limit(tmp_path):
    binary = _claude(tmp_path, [], hang=30)
    started = time.monotonic()
    with pytest.raises(ListFailed):
        await claude_open_sessions(binary, own_pids=set(), own_session_ids=set(), timeout_s=0.5)
    assert time.monotonic() - started < 5


# ── Codex ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_codex_pages_with_sources_and_flowlys_own_left_out(tmp_path):
    binary = _codex(tmp_path)
    first, cursor = await codex_sessions(binary, own_session_ids={"T-ours"})
    assert [r["sessionId"] for r in first] == ["T-app", "T-tui"] and cursor == "page-2"
    app, tui = first
    assert app == {"engine": "codex", "sessionId": "T-app", "title": "Theme fix", "folder": "/work/a",
                   "updatedAt": 1_797_131_375.0, "state": "idle", "source": "app"}
    assert tui["title"] == "explain the relay 502" and tui["source"] == "terminal"

    second, cursor = await codex_sessions(binary, own_session_ids=set(), cursor="page-2")
    assert [(r["sessionId"], r["source"], r["state"]) for r in second] == [
        ("T-old", "flowly", "idle"), ("T-x", "other", "open")]
    assert second[0]["updatedAt"] == 1_780_000_000.0 and cursor == ""
    lists = [line for line in (tmp_path / "codex.log").read_text().splitlines() if line.startswith("list ")]
    assert [json.loads(line[5:]) for line in lists] == [{"limit": 50}, {"limit": 50, "cursor": "page-2"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("hang_in", ["initialize", "thread/list"])
async def test_codex_list_that_hangs_ends_its_process_within_the_limit(tmp_path, hang_in):
    binary = _codex(tmp_path, hang_in=hang_in, hang=30)
    started = time.monotonic()
    with pytest.raises(ListFailed) as failed:
        await codex_sessions(binary, own_session_ids=set(), timeout_s=1.0)
    assert failed.value.code == "timeout" and time.monotonic() - started < 6
    await asyncio.sleep(0.3)
    probe = await asyncio.create_subprocess_exec("pgrep", "-f", str(tmp_path / "codex"),
                                                 stdout=asyncio.subprocess.PIPE)
    out, _ = await probe.communicate()
    assert out.strip() == b""  # no fake codex left running


# ── code.sessions.list ──────────────────────────────────────────────────────

@pytest.fixture
def listed(tmp_path, home, monkeypatch):
    """A manager behind feature_rpc, fake engines on disk, a cold cache."""
    feature_rpc._code_list_cache.clear()
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    monkeypatch.setattr(feature_rpc, "_subagent_manager_provider", lambda: manager)
    monkeypatch.setattr(feature_rpc, "_registry_provider", lambda: manager.registry)
    bins = {"claude": _claude(tmp_path, _claude_rows()), "codex": _codex(tmp_path)}
    monkeypatch.setattr(availability, "claude_bin", lambda config: bins["claude"])
    monkeypatch.setattr(availability, "codex_bin", lambda config: bins["codex"])
    yield manager, engine, bins
    feature_rpc._code_list_cache.clear()


async def _list(**params) -> dict:
    result, _ = await dispatch("code.sessions.list", params)
    return result


@pytest.mark.asyncio
async def test_the_list_has_flowlys_sessions_and_both_engines(tmp_path, listed):
    manager, engine, _ = listed
    folder = _folder(tmp_path)
    started = json.loads(await manager.spawn(
        task="Fix the media preview bug", origin="owner", parent_session_key=CHAT,
        engine="claude_code", cwd=str(folder)))
    await _ended(manager, started["run_id"])
    # The engine said its session is S-ownid: the outside row of it is left out.
    manager.registry.update_thread(started["agent_id"], engine_session_id="S-ownid")

    out = await _list()
    assert out["errors"] == {} and out["nextCursor"] == "page-2"
    assert [t["threadId"] for t in out["flowly"]] == [started["agent_id"]]
    mine = out["flowly"][0]
    assert mine["engine"] == "claude_code" and mine["cwd"] == str(folder)
    assert mine["runs"][0]["status"] == "ok" and len(mine["runs"]) == 1
    ids = [r["sessionId"] for r in out["outside"]]
    assert "S-ownid" not in ids and {"S-terminal", "S-other-p", "S-bg", "T-app", "T-tui", "T-ours"} <= set(ids)
    stamps = [r["updatedAt"] or 0 for r in out["outside"]]
    assert stamps == sorted(stamps, reverse=True)


@pytest.mark.asyncio
async def test_one_engine_failing_never_fails_the_other(tmp_path, listed, monkeypatch):
    _, _, bins = listed
    bins["claude"] = _claude(tmp_path, None)
    out = await _list()
    assert out["errors"] == {"claude_code": "unreadable"}
    assert {r["engine"] for r in out["outside"]} == {"codex"}

    feature_rpc._code_list_cache.clear()
    monkeypatch.setattr(availability, "codex_bin", lambda config: None)
    out = await _list(refresh=True)
    assert out["errors"] == {"claude_code": "unreadable", "codex": "missing"} and out["outside"] == []


@pytest.mark.asyncio
async def test_the_list_is_reused_for_ten_seconds_unless_refreshed(tmp_path, listed):
    await _list()
    await _list()
    assert (_runs(tmp_path, "claude"), _runs(tmp_path, "codex")) == (1, 1)
    await _list(refresh=True)
    assert (_runs(tmp_path, "claude"), _runs(tmp_path, "codex")) == (2, 2)
    # Eleven seconds later (the cache's own clock moved back, not the event loop's).
    for key, (stamp, value) in list(feature_rpc._code_list_cache.items()):
        feature_rpc._code_list_cache[key] = (stamp - 11, value)
    await _list()
    assert (_runs(tmp_path, "claude"), _runs(tmp_path, "codex")) == (3, 3)


@pytest.mark.asyncio
async def test_codex_paging_and_one_engine_only(tmp_path, listed):
    out = await _list(engine="codex", cursor="page-2")
    assert out["flowly"] == [] and [r["sessionId"] for r in out["outside"]] == ["T-x", "T-old"]
    assert out["nextCursor"] is None and _runs(tmp_path, "claude") == 0
    out = await _list(engine="claude_code")
    assert {r["engine"] for r in out["outside"]} == {"claude_code"} and out["nextCursor"] is None
    with pytest.raises(feature_rpc.FeatureRpcError):
        await _list(engine="claude_code", cursor="page-2")
    with pytest.raises(feature_rpc.FeatureRpcError):
        await _list(engine="opencode")


@pytest.mark.asyncio
async def test_adopting_a_listed_row_continues_a_copy(tmp_path, listed):
    manager, engine, _ = listed
    folder = _folder(tmp_path, "server")
    row = next(r for r in (await _list())["outside"] if r["sessionId"] == "S-terminal")
    result, _ = await dispatch("code.sessions.start", {
        "sessionKey": CHAT, "engine": row["engine"], "folder": str(folder), "text": "Continue from here.",
        "title": row["title"], "adopt": {"engine": row["engine"], "sessionId": row["sessionId"]}})
    record = await _ended(manager, result["runId"])
    assert record.outcome == "ok"
    assert engine.calls[0]["adopt"] == "S-terminal" and engine.calls[0]["session_id"] == ""
    thread = manager.registry.get_thread(result["threadId"])
    assert thread.adopted_from == "S-terminal" and thread.engine_session_id == "S1"  # a copy, its own id
    feature_rpc._code_list_cache.clear()
    after = await _list()
    assert result["threadId"] in [t["threadId"] for t in after["flowly"]]
