#!/usr/bin/env python3
"""Replay real conversations through memory extraction, changing nothing.

Copies the home's governance store to a scratch file, runs one dreamer pass
over a window of the session index with the agent's own provider, and prints
what would have been remembered, asked, or dropped (with the gate's reason).
The live store, the session index and MEMORY.md are only read.

    python scripts/memory_replay.py --since 2026-12-09 --until 2026-12-12
    python scripts/memory_replay.py --since 2026-12-09 --expect labels.json

``--expect`` takes a local JSON file (never commit one: it quotes the owner)
with ``{"must_not": [...], "must_keep": [...]}`` phrases; a phrase matches a
remembered or asked item that contains it (case and Turkish i folded).
Exit status 1 when an expectation fails.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sqlite3
import sys
import tempfile
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def _ts(day: str) -> float:
    return datetime.fromisoformat(day).timestamp()


class _WindowSource:
    """Session-index rows in [since, until), automation excluded like the
    live source, read once."""

    def __init__(self, path: Path, since: float, until: float, sessions: list[str]):
        from flowly.memory.dreamer import MessageRow, is_automation_session

        conn = sqlite3.connect(f"{path.as_uri()}?mode=ro", uri=True)
        query = ("SELECT id, session_key, role, content, timestamp, {origin} FROM messages "
                 "WHERE timestamp >= ? AND timestamp < ? ORDER BY id")
        try:
            try:
                rows = conn.execute(query.format(origin="origin"), (since, until)).fetchall()
            except sqlite3.OperationalError:  # an index from before the column
                rows = conn.execute(query.format(origin="NULL"), (since, until)).fetchall()
        finally:
            conn.close()
        try:
            MessageRow(id=0, session_key="", role="", content="", timestamp=0.0, origin="")
            marked = True
        except TypeError:  # code from before voice notes were marked
            marked = False
        self.rows = [
            MessageRow(id=r[0], session_key=r[1], role=r[2], content=r[3], timestamp=r[4],
                       **({"origin": r[5] or ""} if marked else {}))
            for r in rows
            if not is_automation_session(r[1]) and (not sessions or r[1] in sessions)
        ]
        self.served = False

    def read_since(self, watermark: int, limit: int):
        if self.served:
            return []
        self.served = True
        return self.rows[:limit]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", default=str(Path.home() / ".flowly"))
    ap.add_argument("--since", required=True, help="ISO date or datetime")
    ap.add_argument("--until", default=None)
    ap.add_argument("--session", action="append", default=[], help="limit to a session key")
    ap.add_argument("--max-messages", type=int, default=400)
    ap.add_argument("--expect", default=None)
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--fresh", action="store_true",
                    help="start from an empty memory: what would this window teach a new agent")
    args = ap.parse_args()

    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.memory.dreamer import MemoryDreamerService, read_user_profile
    from flowly.memory.extractor import SubagentExtractor
    try:
        from flowly.memory.gate import fold
    except ImportError:  # code from before the gate
        def fold(text: str) -> str:
            return " ".join((text or "").casefold().split())
    from flowly.memory.governance import GovernanceStore
    from flowly.providers.factory import build_provider

    home = Path(args.home).expanduser()
    live = home / "memory_governance.sqlite3"
    index = home / "session_index.sqlite"
    if not index.exists():
        print(f"no session index at {index}", file=sys.stderr)
        return 2

    scratch = Path(tempfile.mkdtemp(prefix="memory-replay-"))
    copy = scratch / "memory_governance.sqlite3"
    if live.exists() and not args.fresh:
        # The backup API copies a consistent snapshot even while the agent writes.
        src = sqlite3.connect(f"{live.as_uri()}?mode=ro", uri=True)
        dst = sqlite3.connect(copy)
        src.backup(dst)
        src.close()
        dst.close()
    gov = GovernanceStore(str(copy))
    before = {i.id for i in gov.list_items()}
    # The copy carries the live drop log: only this pass's drops are reported.
    logged_before = len(gov.gate_log(limit=100_000)) if hasattr(gov, "gate_log") else 0

    config = load_config()
    active = resolve_active_provider(config)
    if active is None:
        print("no provider configured", file=sys.stderr)
        return 2
    model = config.agents.defaults.model
    provider = build_provider(active, default_model=model, config=config)
    until = _ts(args.until) if args.until else datetime.now().timestamp()
    source = _WindowSource(index, _ts(args.since), until, args.session)

    workspace = home / "workspace"
    dreamer = MemoryDreamerService(
        gov, source, SubagentExtractor(provider=provider, model=model, loop=None),
        calibrate=True, profile_fn=lambda: read_user_profile(workspace),
        injection_check=lambda text: False,
    )
    result = dreamer.run(max_messages=args.max_messages)

    new = [i for i in gov.list_items() if i.id not in before]
    remembered = [i for i in new if i.status == "active"]
    asked = [i for i in new if i.status == "needs_review"]
    # Before the admission gate there was no drop log (and no quotes).
    log = gov.gate_log(limit=100_000) if hasattr(gov, "gate_log") else []  # newest first
    dropped = log[: len(log) - logged_before]
    report = {
        "messages": len(source.rows[: args.max_messages]),
        "owner_messages": sum(1 for r in source.rows[: args.max_messages]
                              if r.role == "user" and getattr(r, "origin", "") != "voice"),
        "candidates": result.candidates,
        "remembered": [{"text": i.text, "quote": getattr(i, "evidence_quote", "")} for i in remembered],
        "asked": [{"text": i.text, "quote": getattr(i, "evidence_quote", "")} for i in asked],
        "dropped": [{"text": d["text"], "reason": d["reason"]} for d in dropped],
        "duplicates": result.duplicates,
    }

    failures: list[str] = []
    if args.expect:
        labels = json.loads(Path(args.expect).read_text(encoding="utf-8"))
        kept = [fold(i.text) for i in remembered + asked]
        for phrase in labels.get("must_not", []):
            if any(fold(phrase) in text for text in kept):
                failures.append(f"must_not came through: {phrase}")
        # Kept means in memory after the pass: new, or already known before it
        # (the extractor rightly does not propose what memory already says).
        known = [fold(i.text) for i in gov.list_items(status="active")]
        for phrase in labels.get("must_keep", []):
            if not any(fold(phrase) in text for text in kept + known):
                failures.append(f"must_keep missing: {phrase}")
        report["failures"] = failures

    gov.close()
    shutil.rmtree(scratch, ignore_errors=True)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"messages {report['messages']} (owner {report['owner_messages']}), "
              f"candidates {report['candidates']}, duplicates {report['duplicates']}")
        for title, rows in (("REMEMBERED", report["remembered"]), ("ASKED", report["asked"])):
            print(f"\n{title} ({len(rows)})")
            for row in rows:
                print(f"  - {row['text']}\n      quote: {row['quote']}")
        print(f"\nDROPPED ({len(report['dropped'])})")
        for row in report["dropped"]:
            print(f"  - [{row['reason']}] {row['text']}")
        for line in failures:
            print(f"FAIL {line}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
