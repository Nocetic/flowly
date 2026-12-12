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
Applying any of it is the owner's call, from the apps' memory screen (or
``flowly memory`` commands) — this script never does. The agent itself sends
the "remove" ones to the owner's cleanup list once, on its first start after
the update (flowly/memory/cleanup.py).
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flowly.memory.cleanup import CHECK, KEEP, REASONS, REMOVE, judge  # noqa: E402,F401
from flowly.memory.gate import owner_words  # noqa: E402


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
