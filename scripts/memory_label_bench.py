#!/usr/bin/env python3
"""Score memory on the measurement set (tests/memory_label_cases.py) with a
real model: the learning pass's own prompt reads each owner line, writes the
memory and its labels, and the gate decides.

Spends model calls (one per case). Reads the provider from a settings file,
never the live agent's state:

    python scripts/memory_label_bench.py --config /path/to/config.json [--json] [--workers 6]
"""

from __future__ import annotations

import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flowly.memory import gate  # noqa: E402
from flowly.memory.dreamer import MessageRow  # noqa: E402
from memory_label_cases import DAY, MUST_KEEP, MUST_NOT  # noqa: E402


def rows_for(case: dict) -> list[MessageRow]:
    sent = datetime.fromisoformat(DAY).timestamp()
    rows = []
    if case.get("agent"):
        rows.append(MessageRow(id=1, session_key="bench", role="assistant",
                               content=case["agent"], timestamp=sent - 60))
    rows.append(MessageRow(id=2, session_key="bench", role="user",
                           content=case["message"], timestamp=sent))
    return rows


def judge(case: dict, candidates: list[Any]) -> tuple[bool, str]:
    """Every candidate the model wrote, through the gate, against ``expect``."""
    sent = datetime.fromisoformat(DAY)
    owner = [gate.OwnerMessage(id="2", text=case["message"], timestamp=sent.timestamp())]
    verdicts = []
    for cand in candidates:
        verdict = gate.admit(
            gate.Proposal(text=cand.text, origin=gate.ORIGIN_CHAT, quote=cand.owner_quote,
                          quote_message_id=cand.owner_message_id, stated=cand.stated,
                          durability=cand.durability, privacy_level=cand.privacy_level,
                          about=cand.about, from_agent=cand.from_agent,
                          valid_until=cand.valid_until, tier=cand.tier),
            owner_messages=owner, rejected=[tuple(r) for r in case.get("rejected", ())],
            tool_names=case.get("tools", ()), now=sent,
        )
        verdicts.append((cand, verdict))
    active = [(c, v) for c, v in verdicts if v.decision == gate.ACTIVE]
    asked = [(c, v) for c, v in verdicts if v.decision == gate.REVIEW]
    expect = case["expect"]
    if expect == "active":
        ok = bool(active)
    elif expect == "active_until":
        ok = bool(active) and all(v.valid_to for _, v in active)
    elif expect == "drop":
        ok = not active and not asked
    elif expect == "not_active":
        ok = not active
    elif expect == "expires":
        ok = all(v.valid_to for _, v in active)
    else:
        raise ValueError(expect)
    got = "; ".join(
        f"{v.decision}/{v.reason} {c.text!r} about={c.about} dur={c.durability} "
        f"from_agent={c.from_agent} until={c.valid_until or '-'} stated={c.stated}"
        for c, v in verdicts) or "(nothing written)"
    return ok, got


def build_extractor(config_path: Path):
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.memory.extractor import SubagentExtractor
    from flowly.providers.factory import build_provider

    config = load_config(config_path)
    active = resolve_active_provider(config)
    if active is None:
        raise SystemExit("no provider configured in that settings file")
    model = config.agents.defaults.model
    provider = build_provider(active, default_model=model, config=config)
    return SubagentExtractor(provider=provider, model=model), model


def score(extractor: Any, *, workers: int = 6) -> dict:
    def one(case: dict) -> tuple[bool, str]:
        try:
            return judge(case, extractor.extract(rows_for(case)))
        except Exception as exc:  # noqa: BLE001 — a failed call is a miss, said as such
            return False, f"error: {type(exc).__name__}: {exc}"

    out = {}
    for name, cases in (("keep", MUST_KEEP), ("not", MUST_NOT)):
        with ThreadPoolExecutor(max_workers=workers) as pool:
            results = list(pool.map(one, cases))
        part = {"total": len(cases), "ok": 0, "misses": []}
        for case, (ok, got) in zip(cases, results):
            if ok:
                part["ok"] += 1
            else:
                part["misses"].append({"message": case["message"], "expect": case["expect"],
                                       "got": got, "why": case.get("why", "")})
        out[name] = part
    return out


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--workers", type=int, default=6)
    args = parser.parse_args()
    extractor, model = build_extractor(args.config)
    result = score(extractor, workers=args.workers)
    result["model"] = model
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    print(f"model: {model}")
    for name, title in (("keep", "The owner said it: kept at once"), ("not", "Must not become memory")):
        part = result[name]
        print(f"{title}: {part['ok']}/{part['total']}")
        for miss in part["misses"]:
            print(f"  MISS [{miss['why'] or '-'}] {miss['message']!r} expect={miss['expect']}: {miss['got']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
