#!/usr/bin/env python3
"""Measure layered recall on a real home's memory, changing nothing.

For each labelled message, does the memory it needs reach the turn (in the
profile or among the recalled items)? Run with the search floor alone, and
with ``--model`` to add the memory model's pick. Selective recall
(memoryRecall.mode = "auto") is turned on only when the floor alone clears
``--target``.

    python scripts/memory_recall_probe.py --labels labels.json
    python scripts/memory_recall_probe.py --labels labels.json --model

``labels.json`` is local and never committed (it quotes the owner):
``[{"message": "...", "needs": ["phrase from the memory", ...]}, ...]``.
A need is met when a carried memory contains the phrase (case and Turkish i
folded). Exit status 1 when the floor misses the target.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--home", default=str(Path.home() / ".flowly"))
    ap.add_argument("--labels", required=True)
    ap.add_argument("--model", action="store_true", help="also measure the memory model's pick")
    ap.add_argument("--target", type=float, default=0.9)
    args = ap.parse_args()

    from flowly.config.schema import MemoryRecallConfig
    from flowly.memory.gate import fold
    from flowly.memory.recall import Recall, load_active_items, pick_with_model, recall_for_turn

    cfg = MemoryRecallConfig()
    items = load_active_items(Path(args.home).expanduser() / "memory_governance.sqlite3")
    if not items:
        print("no readable memory", file=sys.stderr)
        return 2
    labels = json.loads(Path(args.labels).read_text(encoding="utf-8"))
    size = sum(len(i.text) + 3 for i in items)
    print(f"{len(items)} active memories, {size} chars "
          f"({'over' if size > cfg.all_under_chars else 'under'} the {cfg.all_under_chars}-char all-of-it line)")

    provider = helper = None
    if args.model:
        from flowly.config.loader import load_config
        from flowly.integrations.active_provider import resolve_active_provider
        from flowly.providers.factory import build_provider
        from flowly.providers.helper_model import helper_model

        config = load_config()
        model = config.agents.defaults.model
        provider = build_provider(resolve_active_provider(config), default_model=model, config=config)
        helper = helper_model(model, config.agents.defaults.memory_recall.model)
        print(f"memory model: {helper}")

    def met(recall: Recall, needs: list[str]) -> list[bool]:
        carried = [fold(i.text) for i in recall.profile + recall.recalled]
        return [any(fold(n) in text for text in carried) for n in needs]

    totals = {"search": [0, 0], "model": [0, 0]}
    for case in labels:
        floor = recall_for_turn(items, case["message"], profile_chars=cfg.profile_chars,
                                k=cfg.recall_items)
        hits = met(floor, case["needs"])
        totals["search"][0] += sum(hits)
        totals["search"][1] += len(hits)
        line = f"search {sum(hits)}/{len(hits)}"
        if args.model:
            taken = {i.id for i in floor.profile}
            pool = [i for i in items if i.id not in taken]
            picked = asyncio.run(pick_with_model(
                provider, helper, pool, case["message"], k=cfg.recall_items,
                timeout_s=cfg.model_timeout_seconds))
            merged = list(picked or [])
            for item in floor.recalled:
                if len(merged) < cfg.recall_items and item not in merged:
                    merged.append(item)
            mhits = met(Recall(floor.profile, merged, "model"), case["needs"])
            totals["model"][0] += sum(mhits)
            totals["model"][1] += len(mhits)
            line += f"  model {sum(mhits)}/{len(mhits)}{'' if picked is not None else ' (fell back)'}"
        missed = [n for n, ok in zip(case["needs"], hits) if not ok]
        print(f"{line}  | {case['message'][:60]}" + (f"  missed: {missed}" if missed else ""))

    floor_rate = totals["search"][0] / max(totals["search"][1], 1)
    print(f"\nsearch floor recall: {floor_rate:.0%}  (target {args.target:.0%})")
    if args.model:
        print(f"with the memory model: {totals['model'][0] / max(totals['model'][1], 1):.0%}")
    return 0 if floor_rate >= args.target else 1


if __name__ == "__main__":
    raise SystemExit(main())
