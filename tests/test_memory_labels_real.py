"""The learning pass's model and the gate, measured together on the label set.

No rule in the code knows a language: whether an owner line is lasting, one
day's news, one job or the agent's own business is the model's reading
(tests/memory_label_cases.py). This runs that set against a real model and
holds the targets the owner was promised: a fact they state is kept at once,
and what must not become memory does not.

    FLOWLY_EVAL_CONFIG=~/.flowly/config.json pytest tests/test_memory_labels_real.py -m real_llm -s

It makes paid model calls (about 100 short ones); it never runs by default.
"""
from __future__ import annotations

import os
from pathlib import Path

import pytest

pytestmark = pytest.mark.real_llm

#: A stated fact kept at once: the owner must not have to repeat themselves.
KEEP_FLOOR = 0.95
#: What must not become memory: one stray in a hundred, at most.
NOT_FLOOR = 0.97


@pytest.fixture(scope="module")
def result():
    config = os.environ.get("FLOWLY_EVAL_CONFIG")
    if not config:
        pytest.skip("FLOWLY_EVAL_CONFIG names the config whose model is measured")
    from scripts.memory_label_bench import build_extractor, score

    extractor, model = build_extractor(Path(config).expanduser())
    out = score(extractor)
    print(f"\nmodel: {model}")
    for name in ("keep", "not"):
        part = out[name]
        print(f"{name}: {part['ok']}/{part['total']}")
        for miss in part["misses"]:
            print(f"  MISS [{miss['why'] or '-'}] {miss['message']!r} expect={miss['expect']}: {miss['got']}")
    return out


def test_what_the_owner_states_is_kept_at_once(result):
    part = result["keep"]
    assert part["ok"] / part["total"] >= KEEP_FLOOR, part["misses"]


def test_what_must_not_become_memory_does_not(result):
    part = result["not"]
    assert part["ok"] / part["total"] >= NOT_FLOOR, part["misses"]
