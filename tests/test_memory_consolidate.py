"""P5/live: memory consolidation — parse, apply, run (LLM seam faked)."""

from __future__ import annotations

import pytest

from flowly.agent.memory import MemoryStore
from flowly.memory.consolidate import (
    ConsolidateOp,
    Consolidator,
    apply_operations,
    build_context,
    parse_operations,
)
from flowly.memory.governance import (
    GovernanceStore,
    STATUS_ACTIVE,
    STATUS_STALE,
    STATUS_SUPERSEDED,
)


@pytest.fixture
def gov(tmp_path):
    s = GovernanceStore(tmp_path / "gov.sqlite3")
    yield s
    s.close()


class FakeMirror:
    def __init__(self):
        self.superseded = []

    def supersede(self, tid, ended=None):
        self.superseded.append(tid)
        return 1


def _active(gov, **kw):
    it = gov.add_item(**kw)
    gov.transition(it.id, STATUS_ACTIVE)
    return gov.get_item(it.id)


# -- parse ------------------------------------------------------------------


def test_parse_plain_json():
    ops = parse_operations('{"operations":[{"op":"stale","item_id":"m_1","reason":"old"}]}')
    assert len(ops) == 1 and ops[0].op == "stale" and ops[0].item_id == "m_1"


def test_parse_fenced_json():
    raw = '```json\n{"operations":[{"op":"merge","item_id":"m_1","into_id":"m_2"}]}\n```'
    ops = parse_operations(raw)
    assert ops[0].op == "merge" and ops[0].into_id == "m_2"


def test_parse_garbage_returns_empty():
    assert parse_operations("not json at all") == []
    assert parse_operations("") == []


def test_parse_filters_invalid_ops():
    ops = parse_operations('{"operations":[{"op":"delete","item_id":"m_1"},{"op":"stale"}]}')
    assert ops == []  # unknown op + missing item_id both dropped


# -- build_context ----------------------------------------------------------


def test_build_context_only_active(gov):
    a = _active(gov, kind="fact", text="f1")
    gov.add_item(kind="preference", text="candidate")  # not active
    ctx = build_context(gov, kg_summary="KG")
    assert [i["id"] for i in ctx["items"]] == [a.id]
    assert ctx["kg_summary"] == "KG"


# -- apply ------------------------------------------------------------------


def test_apply_stale(gov):
    it = _active(gov, kind="preference", text="old email note")
    res = apply_operations(gov, [ConsolidateOp("stale", it.id, reason="outdated")])
    assert res.staled == 1
    assert gov.get_item(it.id).status == STATUS_STALE


def test_apply_supersede_redundant_freeform(gov):
    it = _active(gov, kind="preference", text="dup of KG")
    res = apply_operations(gov, [ConsolidateOp("supersede", it.id, reason="dup")])
    assert res.superseded == 1
    assert gov.get_item(it.id).status == STATUS_SUPERSEDED


def test_apply_merge_into_survivor_with_kg_mirror(gov):
    survivor = _active(gov, kind="fact", text="Ozan email a@b.com",
                       ref_kind="kg_triple", ref_id="t_keep")
    loser = _active(gov, kind="fact", text="a@b.com email a@b.com",
                    ref_kind="kg_triple", ref_id="t_drop")
    mirror = FakeMirror()
    res = apply_operations(
        gov, [ConsolidateOp("merge", loser.id, into_id=survivor.id, reason="same fact")],
        kg_mirror=mirror,
    )
    assert res.merged == 1
    assert gov.get_item(loser.id).status == STATUS_SUPERSEDED
    assert gov.get_item(loser.id).supersedes == survivor.id
    assert "t_drop" in mirror.superseded
    assert gov.get_item(survivor.id).status == STATUS_ACTIVE  # survivor untouched


def test_apply_skips_non_active_and_bad_merge(gov):
    cand = gov.add_item(kind="fact", text="not active")  # candidate
    surv = _active(gov, kind="fact", text="s")
    loser = _active(gov, kind="fact", text="l")
    res = apply_operations(gov, [
        ConsolidateOp("stale", cand.id),                    # skip: not active
        ConsolidateOp("merge", loser.id, into_id=loser.id), # skip: into_id == item_id
        ConsolidateOp("merge", surv.id, into_id="m_missing"),# skip: survivor missing
    ])
    assert res.applied() == 0
    assert res.skipped == 3
    assert len(res.errors) == 3


def test_apply_never_raises_on_bad_id(gov):
    res = apply_operations(gov, [ConsolidateOp("stale", "m_does_not_exist")])
    assert res.skipped == 1 and res.applied() == 0


# -- Consolidator.run -------------------------------------------------------


def test_run_dry_run_does_not_mutate(gov):
    it = _active(gov, kind="preference", text="x")
    c = Consolidator(gov, propose_fn=lambda ctx: [ConsolidateOp("stale", it.id)])
    ops, res = c.run(dry_run=True)
    assert len(ops) == 1
    assert res.applied() == 0
    assert gov.get_item(it.id).status == STATUS_ACTIVE  # untouched


def test_run_applies_and_refreshes_memory_md(gov, tmp_path):
    ms = MemoryStore(tmp_path / "ws")
    keep = _active(gov, kind="preference", text="keep me")
    drop = _active(gov, kind="preference", text="drop me")
    c = Consolidator(
        gov,
        propose_fn=lambda ctx: [ConsolidateOp("supersede", drop.id, reason="dup")],
        memory_store=ms,
    )
    ops, res = c.run()
    assert res.superseded == 1
    assert gov.get_item(drop.id).status == STATUS_SUPERSEDED
    md = ms.read_long_term()
    assert "keep me" in md and "drop me" not in md  # MEMORY.md reflects survivors


# -- whose memory it is ------------------------------------------------------
# Memories name the owner both ways ("User prefers Turkish." / "Ozan wants
# answers in Turkish."); the proposer must be told they are one person.

OWNER_MD = "# User Profile — Ozan\n\n- **Name:** Ozan\n- **Language:** Turkish\n"


def test_the_proposer_is_told_whose_memory_it_is(gov, tmp_path):
    workspace = tmp_path / "ws"
    store = MemoryStore(workspace)
    (workspace / "USER.md").write_text(OWNER_MD, encoding="utf-8")
    _active(gov, kind="preference", text="User prefers replies in Turkish.")
    seen = {}

    def propose(ctx):
        seen.update(ctx)
        return []

    Consolidator(gov, propose, memory_store=store).run()

    assert seen["owner"] == OWNER_MD.strip()


def test_no_profile_means_no_owner(gov, tmp_path):
    seen = {}
    Consolidator(gov, lambda ctx: seen.update(ctx) or [], memory_store=MemoryStore(tmp_path / "ws")).run()
    assert seen["owner"] == ""


async def test_the_agents_consolidate_tool_sends_the_owner_too(gov, tmp_path):
    from types import SimpleNamespace

    from flowly.agent.tools.memory_consolidate import MemoryConsolidateTool

    workspace = tmp_path / "ws"
    store = MemoryStore(workspace)
    (workspace / "USER.md").write_text(OWNER_MD, encoding="utf-8")
    _active(gov, kind="preference", text="Ozan wants answers in Turkish.")
    prompts: list[str] = []

    class Provider:
        async def chat_stream(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            yield SimpleNamespace(content='{"operations": []}')

    tool = MemoryConsolidateTool(
        facade=SimpleNamespace(gov=gov, memory_store=store, kg_mirror=None),
        provider=Provider(), model="test-model",
    )
    await tool.execute(dry_run=True)

    assert prompts and "**Name:** Ozan" in prompts[0]


# -- what the owner said is theirs to retire --------------------------------------

def _owner_said(gov, text):
    item = gov.add_item(kind="preference", text=text, status="candidate", ref_kind="inline",
                        actor="system", reason="tool")
    gov.transition(item.id, STATUS_ACTIVE, actor="system", reason="owner_stated")
    return item


def _accepted(gov, text):
    item = gov.add_item(kind="fact", text=text, status="needs_review", ref_kind="inline",
                        actor="system", reason="extracted")
    gov.transition(item.id, STATUS_ACTIVE, actor="user", reason="user_review")
    return item


def test_consolidation_never_retires_what_the_owner_said_or_accepted(gov):
    """A consolidation pass is the model's judgment; it may fold a duplicate
    into the owner's memory but not retire it (Fable's review, 2026-12-12)."""
    said = _owner_said(gov, "Cevapların kısa yazılmasını istiyor.")
    accepted = _accepted(gov, "Masası 25 mm kalınlığında.")
    guess = gov.add_item(kind="fact", text="Kısa cevap seviyor.", status="active", ref_kind="inline")
    res = apply_operations(gov, [
        ConsolidateOp(op="stale", item_id=said.id, reason="old"),
        ConsolidateOp(op="supersede", item_id=accepted.id, reason="newer"),
        ConsolidateOp(op="merge", item_id=guess.id, into_id=said.id, reason="same"),
    ])
    assert gov.get_item(said.id).status == STATUS_ACTIVE
    assert gov.get_item(accepted.id).status == STATUS_ACTIVE
    assert gov.get_item(guess.id).status == STATUS_SUPERSEDED
    assert res.skipped == 2 and res.merged == 1


def test_the_owners_duplicate_folds_into_another_owner_memory(gov):
    first = _owner_said(gov, "Cevapların kısa yazılmasını istiyor.")
    second = _owner_said(gov, "Yanıtların kısa olmasını istiyor.")
    apply_operations(gov, [ConsolidateOp(op="merge", item_id=second.id, into_id=first.id, reason="same")])
    assert gov.get_item(second.id).status == STATUS_SUPERSEDED


def test_the_owners_memory_does_not_fold_into_a_guess(gov):
    said = _owner_said(gov, "Cevapların kısa yazılmasını istiyor.")
    guess = gov.add_item(kind="fact", text="Kısa cevap seviyor.", status="active", ref_kind="inline")
    res = apply_operations(gov, [ConsolidateOp(op="merge", item_id=said.id, into_id=guess.id, reason="same")])
    assert gov.get_item(said.id).status == STATUS_ACTIVE and res.skipped == 1


# -- an answer cut short ----------------------------------------------------------
# With 126 memories the proposer wrote ~6,800 characters, the answer was cut at
# its token cap, and the half-written JSON read as no proposal at all: every
# pass paid for a model call and did nothing ("No consolidation operations
# proposed"), from 2026-12-08 on.

_CUT = ('{"operations": [{"op": "merge", "item_id": "m_a", "into_id": "m_b", "reason": "same"},\n'
        ' {"op": "stale", "item_id": "m_c", "reason": "old"},\n'
        ' {"op": "supersede", "item_id": "m_d", "reas')


def test_an_answer_cut_short_keeps_the_operations_it_finished():
    from flowly.memory.consolidate import read_operations

    ops, state = read_operations(_CUT)
    assert state == "truncated"
    assert [(o.op, o.item_id) for o in ops] == [("merge", "m_a"), ("stale", "m_c")]
    assert [(o.op, o.item_id) for o in parse_operations(_CUT)] == [("merge", "m_a"), ("stale", "m_c")]


@pytest.mark.parametrize("raw, state", [
    ('{"operations": []}', "ok"),
    ('```json\n{"operations": [{"op": "stale", "item_id": "m_c"}]}\n```', "ok"),
    ("I found nothing to do.", "none"),
])
def test_how_an_answer_read(raw, state):
    from flowly.memory.consolidate import read_operations

    assert read_operations(raw)[1] == state


def test_the_answer_is_bounded_and_has_room():
    """The proposer names at most a pass's worth of operations, with short
    reasons; the next pass goes on. Every caller gives it the same room."""
    import inspect

    import flowly.agent.tools.memory_consolidate as tool
    import flowly.channels.feature_rpc as rpc
    import flowly.cli.memory_cmd as cli
    from flowly.memory.consolidate import ANSWER_TOKENS, MAX_OPERATIONS, PROMPT

    assert f"at most {MAX_OPERATIONS} operations" in PROMPT
    assert ANSWER_TOKENS >= 8192
    for module in (tool, rpc, cli):
        source = inspect.getsource(module)
        assert 'max_tokens=2048, temperature=0.1, label="consolidate"' not in source
        assert "max_tokens=ANSWER_TOKENS" in source


async def test_the_agents_tool_says_when_the_answer_was_cut(gov, tmp_path):
    from types import SimpleNamespace

    from flowly.agent.tools.memory_consolidate import MemoryConsolidateTool

    for text in ("a", "b"):
        _active(gov, kind="preference", text=f"Memory {text}.")

    class Provider:
        async def chat_stream(self, messages, **kwargs):
            yield SimpleNamespace(content=_CUT)

    tool = MemoryConsolidateTool(
        facade=SimpleNamespace(gov=gov, memory_store=MemoryStore(tmp_path / "ws"), kg_mirror=None),
        provider=Provider(), model="test-model",
    )
    said = await tool.execute(dry_run=True)
    assert "merge m_a" in said and "stale m_c" in said
    assert "cut" in said.lower()
