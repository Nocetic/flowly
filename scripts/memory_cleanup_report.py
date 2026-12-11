#!/usr/bin/env python3
"""Read an agent's memory and report what the admission gate would not let in
today, changing nothing.

Every active memory is checked with the gate's own rules: does it describe the
agent rather than the owner, is it a file path or a file from one task, does
it rest on one day, is it a near copy of another memory, and do the owner's
own words in the conversation it came from say it at all. The store and the
session index are opened read-only; nothing is written anywhere unless
``--out`` names a file for the report.

    python scripts/memory_cleanup_report.py
    python scripts/memory_cleanup_report.py --home ~/.flowly/profiles/tsuki --json

The report quotes the owner's memories: keep it out of the repository.
Applying any of it is the owner's call, one memory at a time, from the apps'
memory screen (or ``flowly memory`` commands) — this script never does.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flowly.memory.gate import (  # noqa: E402
    REJECTION_SIMILARITY,
    is_about_agent,
    is_work_detail,
    owner_words,
    similarity,
    supports,
    time_bound,
)

REMOVE = "remove"
CHECK = "check"
KEEP = "keep"

REASONS = {
    "about_the_agent": (REMOVE, "describes the agent, not the owner"),
    "work_detail": (REMOVE, "a file path or a file from one task"),
    "one_day": (REMOVE, "rests on one day"),
    "duplicate": (REMOVE, "a near copy of a newer memory"),
    "no_owner_words": (CHECK, "no line of the owner in its conversation says it"),
    "season": (CHECK, "rests on this week or month"),
    "expired": (CHECK, "its time has passed"),
    "dated_note": (CHECK, "a dated note of one day's work, not something lasting"),
}

# "2026-12-08: Hakan did X" — a diary line the agent wrote down, not a fact.
_DATED_NOTE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\b")


def _ro(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)


def load_active(store: Path) -> list[dict]:
    conn = _ro(store)
    try:
        conn.row_factory = sqlite3.Row
        rows = conn.execute(
            "SELECT id, kind, text, privacy_level, source_session, valid_to, created_at, "
            "updated_at FROM memory_items WHERE status = 'active' ORDER BY updated_at DESC"
        ).fetchall()
        actors = dict(conn.execute(
            "SELECT item_id, actor FROM memory_audit WHERE to_status = 'active' "
            "GROUP BY item_id HAVING id = MAX(id)"
        ).fetchall())
    finally:
        conn.close()
    items = [dict(r) for r in rows]
    for item in items:
        item["added_by"] = actors.get(item["id"], "")
    return items


def owner_lines(index: Path, sessions: set[str]) -> dict[str, list[str]]:
    """The owner's own lines of each session, by session key."""
    out: dict[str, list[str]] = defaultdict(list)
    if not index.exists() or not sessions:
        return out
    conn = _ro(index)
    try:
        for key in sessions:
            for (content,) in conn.execute(
                "SELECT content FROM messages WHERE session_key = ? AND role = 'user'", (key,)
            ):
                words = owner_words(content or "")
                if words:
                    out[key].append(words)
    finally:
        conn.close()
    return out


def judge(items: list[dict], lines: dict[str, list[str]], now_iso: str) -> list[dict]:
    """One finding list per memory, newest memories first (a copy defers to
    the newer one)."""
    report = []
    kept: list[dict] = []
    for item in items:
        text = item["text"]
        found: list[str] = []
        if is_about_agent(text):
            found.append("about_the_agent")
        if is_work_detail(text):
            found.append("work_detail")
        bound = time_bound(text)
        if bound == "day":
            found.append("one_day")
        elif bound == "season":
            found.append("season")
        if _DATED_NOTE.match(text):
            found.append("dated_note")
        if item["valid_to"] and item["valid_to"] < now_iso:
            found.append("expired")
        twin = next((k for k in kept if similarity(text, k["text"]) >= REJECTION_SIMILARITY), None)
        if twin is not None:
            found.append("duplicate")
        session = item["source_session"]
        if session and session in lines and not any(supports(line, text) for line in lines[session]):
            found.append("no_owner_words")
        verdict = KEEP
        if any(REASONS[f][0] == REMOVE for f in found):
            verdict = REMOVE
        elif found:
            verdict = CHECK
        if twin is None:
            kept.append(item)
        report.append({
            "id": item["id"],
            "kind": item["kind"],
            # A secret memory is never printed: only that it exists.
            "text": "(secret)" if item["privacy_level"] == "secret" else text,
            "verdict": verdict,
            "reasons": found,
            "duplicate_of": twin["id"] if twin else None,
            "added_by": item["added_by"],
            "source": session or "(unknown)",
        })
    return report


def render(report: list[dict], store: Path) -> str:
    counts = defaultdict(int)
    for r in report:
        counts[r["verdict"]] += 1
    chars = sum(len(r["text"]) for r in report)
    kept_chars = sum(len(r["text"]) for r in report if r["verdict"] != REMOVE)
    out = [
        f"# Memory cleanup report: {store}",
        "",
        f"{len(report)} active memories, {chars} characters. "
        f"Would remove {counts[REMOVE]}, check {counts[CHECK]}, keep {counts[KEEP]} "
        f"({kept_chars} characters left if every removal is approved).",
        "",
        "Nothing was changed. Each line is a suggestion for the owner.",
    ]
    for verdict, title in ((REMOVE, "Would remove"), (CHECK, "Worth a look"), (KEEP, "Keep")):
        rows = [r for r in report if r["verdict"] == verdict]
        if not rows:
            continue
        out += ["", f"## {title} ({len(rows)})", ""]
        for r in rows:
            why = "; ".join(REASONS[f][1] for f in r["reasons"])
            if r["duplicate_of"]:
                why += f" ({r['duplicate_of']})"
            line = f"- `{r['id']}` [{r['kind']}] {r['text']}"
            if why:
                line += f"  \n  _{why}_"
            out.append(line)
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", default=str(Path.home() / ".flowly"),
                    help="the agent's home (a named agent's is under profiles/)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--out", default=None, help="write the report here instead of stdout")
    args = ap.parse_args()

    home = Path(args.home).expanduser()
    store = home / "memory_governance.sqlite3"
    if not store.exists():
        print(f"no memory store at {store}", file=sys.stderr)
        return 2
    items = load_active(store)
    lines = owner_lines(home / "session_index.sqlite", {i["source_session"] for i in items if i["source_session"]})
    from datetime import datetime, timezone
    report = judge(items, lines, datetime.now(timezone.utc).isoformat())
    text = json.dumps(report, ensure_ascii=False, indent=2) if args.json else render(report, store)
    if args.out:
        Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
