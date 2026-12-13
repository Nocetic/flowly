#!/usr/bin/env python3
"""Score the memory gate on the measurement set (tests/memory_bench_cases.py).

No model, no network: every case is a proposal as a model would write it, so
this measures the code's own decisions. Prints the two rates that matter (what
the owner said and was lost or asked about; junk that got in) and every miss.

    python scripts/memory_gate_bench.py [--json]
"""

from __future__ import annotations

import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "tests"))

from flowly.memory import gate  # noqa: E402
from memory_bench_cases import DAY, MUST_KEEP, MUST_NOT  # noqa: E402


def judge(case: dict) -> tuple[bool, str]:
    sent = datetime.fromisoformat(DAY)
    verdict = gate.admit(
        gate.Proposal(text=case["text"], origin=gate.ORIGIN_TOOL, quote=case["quote"],
                      stated=case["stated"], durability=case["durability"],
                      privacy_level=case["privacy"]),
        owner_messages=[gate.OwnerMessage(id="1", text=case["message"], timestamp=sent.timestamp())],
        rejected=[tuple(r) for r in case["rejected"]], tool_names=case["tools"], now=sent,
    )
    got = f"{verdict.decision}/{verdict.reason}"
    kept_text = getattr(verdict, "text", "") or case["text"]
    expect = case["expect"]
    if expect == "active":
        ok = verdict.decision == gate.ACTIVE
        if ok and case["text_is_quote"]:
            ok = gate.fold(kept_text) == gate.fold(case["quote"])
            got += f" text={kept_text!r}"
        if ok and case["durability"] == "season":
            ok = bool(verdict.valid_to)
    elif expect == "drop":
        ok = verdict.decision == gate.DROP
    elif expect == "not_active":
        ok = verdict.decision != gate.ACTIVE
    elif expect == "expires":
        ok = verdict.decision == gate.DROP or bool(verdict.valid_to)
        got += f" valid_to={verdict.valid_to}"
    else:
        raise ValueError(expect)
    return ok, got


def score() -> dict:
    out = {"keep": {"total": len(MUST_KEEP), "ok": 0, "misses": []},
           "not": {"total": len(MUST_NOT), "ok": 0, "misses": []}}
    for name, cases in (("keep", MUST_KEEP), ("not", MUST_NOT)):
        for case in cases:
            ok, got = judge(case)
            if ok:
                out[name]["ok"] += 1
            else:
                out[name]["misses"].append({"message": case["message"], "text": case["text"],
                                            "expect": case["expect"], "got": got, "why": case["why"]})
    return out


def main() -> int:
    result = score()
    if "--json" in sys.argv:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    for name, title in (("keep", "The owner said it: kept at once"), ("not", "Must not become memory")):
        part = result[name]
        print(f"{title}: {part['ok']}/{part['total']}")
        for miss in part["misses"]:
            print(f"  MISS [{miss['why'] or '-'}] {miss['message']!r} -> {miss['text']!r}: "
                  f"expected {miss['expect']}, got {miss['got']}")
    return 0 if all(not result[n]["misses"] for n in result) else 1


if __name__ == "__main__":
    raise SystemExit(main())
