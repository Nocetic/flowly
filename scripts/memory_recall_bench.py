#!/usr/bin/env python3
"""Score the model-free recall search on the committed measurement set.

For each message: is the memory it needs among the ``k`` the search carries
into the turn? No model, no network, no real home is read. Prints the rate
per gap type and the misses; exit status 1 under ``--target``.

    python scripts/memory_recall_bench.py
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def score(k: int = 8) -> tuple[dict[str, list[int]], list[tuple[str, str, str]]]:
    import inspect

    from flowly.memory.gate import fold
    from flowly.memory.recall import RecallItem, search
    from tests.memory_recall_cases import MEMORIES, QUESTIONS

    items = [RecallItem(id=f"m{n}", text=text, kind="fact", tier="log", durability="lasting",
                        updated_at=f"2026-01-{(n % 28) + 1:02d}") for n, text in enumerate(MEMORIES)]
    takes_recent = "recent" in inspect.signature(search).parameters
    by_type: dict[str, list[int]] = {}
    misses = []
    for kind, message, need, before in QUESTIONS:
        if takes_recent:
            found = search(items, message, k=k, recent=[before] if before else ())
        else:
            found = search(items, message, k=k)
        hit = any(fold(need) in fold(i.text) for i in found)
        cell = by_type.setdefault(kind, [0, 0])
        cell[0] += int(hit)
        cell[1] += 1
        if not hit:
            misses.append((kind, message, need))
    return by_type, misses


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--k", type=int, default=8)
    ap.add_argument("--target", type=float, default=0.95)
    args = ap.parse_args()
    by_type, misses = score(args.k)
    got = sum(c[0] for c in by_type.values())
    total = sum(c[1] for c in by_type.values())
    for kind, (hit, n) in by_type.items():
        print(f"{kind:13} {hit:3}/{n}")
    print(f"{'all':13} {got:3}/{total}  {got / total:.0%}  (target {args.target:.0%})")
    for kind, message, need in misses:
        print(f"  missed [{kind}] {message!r} needs {need!r}")
    return 0 if got / total >= args.target else 1


if __name__ == "__main__":
    raise SystemExit(main())
