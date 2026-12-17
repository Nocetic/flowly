"""The cleanup report reads an agent's memory and only suggests: it opens the
store and the session index read-only, never prints a secret memory, and
flags what the admission gate would not let in today."""

from __future__ import annotations

import importlib.util
import sqlite3
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "memory_cleanup_report.py"
_spec = importlib.util.spec_from_file_location("memory_cleanup_report", _SCRIPT)
report = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(report)

NOW = "2026-12-11T12:00:00+00:00"


def _store(path: Path, items: list[dict]) -> Path:
    from flowly.memory.governance import GovernanceStore

    GovernanceStore(str(path))  # creates the schema
    conn = sqlite3.connect(path)
    for n, it in enumerate(items):
        conn.execute(
            "INSERT INTO memory_items (id, kind, text, status, privacy_level, source_session, "
            "valid_to, created_at, updated_at) VALUES (?, ?, ?, 'active', ?, ?, ?, ?, ?)",
            (it["id"], it.get("kind", "preference"), it["text"], it.get("privacy", "normal"),
             it.get("session", ""), it.get("valid_to"), "2026-12-01", f"2026-12-{10 - n:02d}"),
        )
        conn.execute(
            "INSERT INTO memory_audit (item_id, from_status, to_status, actor, at) "
            "VALUES (?, NULL, 'active', 'dreamer', '2026-12-01')", (it["id"],))
    conn.commit()
    conn.close()
    return path


def _index(path: Path, rows: list[tuple[str, str, str]]) -> Path:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, session_key TEXT, role TEXT, "
                 "content TEXT, timestamp REAL)")
    conn.executemany("INSERT INTO messages (session_key, role, content, timestamp) VALUES (?, ?, ?, 0)", rows)
    conn.commit()
    conn.close()
    return path


def _verdicts(tmp_path: Path, items, rows=()):
    store = _store(tmp_path / "memory_governance.sqlite3", items)
    index = _index(tmp_path / "session_index.sqlite", list(rows))
    loaded = report.load_active(store)
    lines = report.owner_lines(index, {i["source_session"] for i in loaded if i["source_session"]})
    return {r["id"]: r for r in report.judge(loaded, lines, NOW)}


def _read(tmp_path, items, reading):
    """The report's verdicts with the model's reading of each memory."""
    store = _store(tmp_path / "memory_governance.sqlite3", items)
    loaded = report.load_active(store)
    for item in loaded:
        item["labels"] = report.reasons_from_labels(reading.get(item["id"], {}), NOW[:10])
    return {r["id"]: r for r in report.judge(loaded, {}, NOW)}


def test_flags_what_the_gate_would_not_let_in(tmp_path):
    got = _read(tmp_path, [
        {"id": "agent", "text": "The agent's notes live in ~/.flowly/workspace/MEMORY.md"},
        {"id": "path", "text": "Saved the plan to ~/Downloads/plan.md"},
        {"id": "day", "text": "Tomorrow he films an ad"},
        {"id": "diary", "text": "2026-12-08: went through the launch sheet together"},
        {"id": "keep", "text": "Prefers short answers"},
    ], {"agent": {"about": "agent"}, "path": {"about": "task"}, "day": {"durability": "day"}})
    assert got["agent"]["verdict"] == report.REMOVE and "about_the_agent" in got["agent"]["reasons"]
    assert got["path"]["verdict"] == report.REMOVE and "work_detail" in got["path"]["reasons"]
    assert got["day"]["verdict"] == report.REMOVE and "one_day" in got["day"]["reasons"]
    assert got["diary"]["verdict"] == report.CHECK and got["diary"]["reasons"] == ["dated_note"]
    assert got["keep"]["verdict"] == report.KEEP and got["keep"]["reasons"] == []


def test_a_copy_defers_to_the_newer_memory(tmp_path):
    got = _verdicts(tmp_path, [
        {"id": "newer", "text": "Uses a Kobra X printer for 3D printing"},
        {"id": "older", "text": "Uses a Kobra X printer for 3D printing."},
    ])
    assert got["newer"]["verdict"] == report.KEEP
    assert got["older"]["verdict"] == report.REMOVE
    assert got["older"]["duplicate_of"] == "newer"


def test_owner_words_in_its_conversation(tmp_path):
    got = _verdicts(tmp_path, [
        {"id": "said", "text": "Desk is 25 mm thick", "session": "web:a"},
        {"id": "unsaid", "text": "Manages the company's social accounts", "session": "web:a"},
        {"id": "unknown", "text": "Likes dark themes", "session": "web:gone"},
    ], rows=[
        ("web:a", "user", "masam 25 mm kalınlığında"),
        ("web:a", "assistant", "Manages the company's social accounts, noted."),
    ])
    assert got["said"]["verdict"] == report.KEEP
    # Only the owner's lines count: the agent saying it is not evidence.
    assert got["unsaid"]["reasons"] == ["no_owner_words"]
    # A conversation the index no longer has proves nothing either way.
    assert got["unknown"]["verdict"] == report.KEEP


def test_secret_memories_are_never_printed(tmp_path):
    got = _verdicts(tmp_path, [{"id": "s", "text": "door code 4471", "privacy": "secret"}])
    assert got["s"]["text"] == "(secret)"
    assert "4471" not in report.render(list(got.values()), tmp_path / "x")


def test_it_changes_nothing(tmp_path):
    store = _store(tmp_path / "memory_governance.sqlite3", [{"id": "a", "text": "Tomorrow he films an ad"}])
    before = store.read_bytes()
    loaded = report.load_active(store)
    report.render(report.judge(loaded, {}, NOW), store)
    assert store.read_bytes() == before
    # The store is opened read-only: a write through the same door fails.
    conn = report._ro(store)
    with pytest.raises(sqlite3.OperationalError):
        conn.execute("DELETE FROM memory_items")
    conn.close()
