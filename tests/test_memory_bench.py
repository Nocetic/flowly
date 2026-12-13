"""The gate's measurement set, held at 100%: every plain owner statement is
memory at once, and nothing on the must-not list gets in. A miss prints the
case; add the case that failed in real use to tests/memory_bench_cases.py."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import memory_gate_bench as bench  # noqa: E402


def test_what_the_owner_says_always_lands():
    result = bench.score()["keep"]
    assert result["misses"] == []
    assert result["ok"] == result["total"] >= 50


def test_nothing_on_the_must_not_list_gets_in():
    result = bench.score()["not"]
    assert result["misses"] == []
    assert result["ok"] == result["total"] >= 30
