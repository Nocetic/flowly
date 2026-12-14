"""Layered recall: the profile in every turn, the rest found per message.

The floor (profile + model-free search) must hold on its own; the memory
model may only improve it, and nothing it does wrong reaches the turn.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from flowly.agent.context import ContextBuilder
from flowly.config.schema import MemoryRecallConfig
from flowly.memory.governance import STATUS_ACTIVE, TIER_PROFILE, GovernanceStore
from flowly.memory.recall import (
    RecallItem,
    load_active_items,
    pick_with_model,
    profile_items,
    recall_for_turn,
    search,
)
from flowly.memory.summary import regenerate_memory_md
from flowly.providers.helper_model import helper_model


def _item(i, text, tier="log", updated="2026-12-01"):
    return RecallItem(id=f"m{i}", text=text, kind="preference", tier=tier,
                      durability="lasting", updated_at=updated)


MEMORY = [
    _item(1, "Yazıcısı Anycubic Kobra X; PETG ile basıyor"),
    _item(2, "Masası 25 mm kalınlığında"),
    _item(3, "Her gün Americano içiyor"),
    _item(4, "Tweet önerilerini kısa ve İngilizce istiyor"),
    _item(5, "3B modelleme için Sculta kullanılmasını istiyor"),
    _item(6, "Kısa ve net cevap istiyor", tier="profile"),
    _item(7, "Adı Hakan, İstanbul'da yaşıyor", tier="profile"),
]


# -- the floor ---------------------------------------------------------------


def test_search_finds_a_memory_through_turkish_suffixes():
    found = search(MEMORY, "yazıcım için hangi filamenti alayım?", k=3)
    assert found[0].id == "m1"
    found = search(MEMORY, "masama bir askı tasarla, kalınlık ne?", k=3)
    assert found[0].id == "m2"


def test_words_that_only_start_alike_are_different_words():
    from flowly.memory.recall import same_word

    assert same_word("yazicim", "yazicisi") and same_word("masama", "masasi")
    assert not same_word("istasyonu", "istanbul")
    assert not same_word("25", "250")


def test_search_skips_what_is_already_in_the_profile():
    found = search(MEMORY, "kısa cevap ver", k=5, exclude={"m6"})
    assert "m6" not in {i.id for i in found}


def test_a_message_about_nothing_remembered_recalls_nothing():
    assert search(MEMORY, "uzay istasyonu kaç kilometrede", k=5) == []


def test_profile_holds_the_profile_tier_within_its_budget():
    chosen = profile_items(MEMORY, budget_chars=200)
    assert {i.id for i in chosen} == {"m6", "m7"}
    assert profile_items(MEMORY, budget_chars=10) == []


def test_recall_for_turn_never_repeats_a_profile_memory():
    recall = recall_for_turn(MEMORY, "kısa cevap ver ve adımı söyle", profile_chars=500, k=8)
    assert {i.id for i in recall.profile} == {"m6", "m7"}
    assert not ({i.id for i in recall.recalled} & {"m6", "m7"})
    assert recall.layer == "search"


# -- the store ---------------------------------------------------------------


def test_only_active_unexpired_non_secret_memory_is_recalled(tmp_path):
    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    past = (datetime.now(timezone.utc) - timedelta(days=1)).isoformat()
    gov.add_item(kind="preference", text="kept", status=STATUS_ACTIVE)
    gov.add_item(kind="preference", text="expired", status=STATUS_ACTIVE, valid_to=past)
    gov.add_item(kind="preference", text="secret", status=STATUS_ACTIVE, privacy_level="secret")
    gov.add_item(kind="preference", text="waiting", status="needs_review")
    gov.add_item(kind="profile", text="who", status=STATUS_ACTIVE, tier=TIER_PROFILE)
    gov.close()
    items = load_active_items(tmp_path / "gov.sqlite3")
    assert sorted(i.text for i in items) == ["kept", "who"]
    assert next(i for i in items if i.text == "who").tier == "profile"


def test_an_unreadable_store_means_state_everything(tmp_path):
    bad = tmp_path / "gov.sqlite3"
    bad.write_bytes(b"not a database at all")
    assert load_active_items(bad) is None
    assert load_active_items(tmp_path / "missing.sqlite3") == []


# -- the memory model only improves the floor --------------------------------


class _Provider:
    def __init__(self, answer=None, delay=0.0, error=None):
        self.answer, self.delay, self.error = answer, delay, error

    async def chat_stream(self, messages, **kwargs):
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        yield SimpleNamespace(content=self.answer, finish_reason="stop", usage={})


def _pick(provider, timeout=1.0):
    return asyncio.run(pick_with_model(provider, "fast", MEMORY, "yazıcım", k=3, timeout_s=timeout))


def test_the_model_pick_is_used_when_it_answers_from_the_index():
    assert [i.id for i in _pick(_Provider('["m1", "m5"]'))] == ["m1", "m5"]
    assert _pick(_Provider("[]")) == []


@pytest.mark.parametrize("provider", [
    _Provider('["m1"]', delay=0.5),            # too slow
    _Provider(error=RuntimeError("down")),     # failed
    _Provider("the printer one"),              # not JSON
    _Provider('["m1", "m999"]'),               # an id it made up
    _Provider('[1, 2]'),                       # not ids
])
def test_a_slow_failing_or_inventive_model_is_ignored(provider):
    assert _pick(provider, timeout=0.2) is None


def test_the_turn_keeps_the_search_result_when_the_model_fails(monkeypatch):
    from flowly.agent.loop import AgentLoop

    floor = recall_for_turn(MEMORY, "yazıcım için filament", profile_chars=500, k=8)
    context = SimpleNamespace(
        _memory_recall=MemoryRecallConfig(mode="auto", model_timeout_seconds=0.2),
        recall_for_turn=lambda q, recent=(): floor,
        _recall_items=lambda: MEMORY,
    )
    stub = SimpleNamespace(context=context, provider=_Provider(error=RuntimeError("down")))
    got = asyncio.run(AgentLoop._memory_recall_for_turn(stub, "yazıcım için filament", [], "m", False))
    assert got is floor

    stub.provider = _Provider('[{"id": "m3"}]')
    got = asyncio.run(AgentLoop._memory_recall_for_turn(stub, "yazıcım için filament", [], "m", False))
    assert got.layer == "model"
    floor_ids = [i.id for i in floor.recalled if i.id != "m3"]
    assert [i.id for i in got.recalled][:2] == ["m3", floor_ids[0]]   # the pick, then the floor

    # A call cannot wait, and a one-word reply has no topic: search only.
    for query, voice in (("yazıcım için filament", True), ("tamam", False)):
        got = asyncio.run(AgentLoop._memory_recall_for_turn(stub, query, [], "m", False, voice))
        assert got is floor


def test_helper_model_is_the_providers_fast_model_or_the_agents_own():
    assert helper_model("anthropic/claude-opus-5.5") == "anthropic/claude-haiku-5.5"
    assert helper_model("claude-sonnet-5-5") == "claude-haiku-5-5"
    assert helper_model("google/gemini-3.5-pro") == "google/gemini-3.5-flash"
    assert helper_model("deepseek/deepseek-v4.1-flash") == "deepseek/deepseek-v4.1-flash"
    assert helper_model("ollama/qwen3") == "ollama/qwen3"
    assert helper_model("x", "off") is None
    assert helper_model("x", "openai/gpt-mini") == "openai/gpt-mini"


# -- the prompt --------------------------------------------------------------


@pytest.fixture
def home(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    workspace = tmp_path / "workspace"
    (workspace / "memory").mkdir(parents=True)
    monkeypatch.setattr("flowly.config.loader.get_data_dir", lambda: state)
    gov = GovernanceStore(str(state / "memory_governance.sqlite3"))
    gov.add_item(kind="profile", text="Kısa ve net cevap istiyor", status=STATUS_ACTIVE,
                 tier=TIER_PROFILE)
    gov.add_item(kind="environment", text="Yazıcısı Anycubic Kobra X; PETG ile basıyor",
                 status=STATUS_ACTIVE)
    for n in range(60):
        gov.add_item(kind="fact", text=f"Geçmiş proje {n}: bir şeyler üzerinde çalıştı, ayrıntılar uzun",
                     status=STATUS_ACTIVE)
    builder = ContextBuilder(workspace)
    regenerate_memory_md(gov, builder.memory)
    gov.close()
    return builder


def _turn(builder, text, tools=frozenset({"memory_search"})):
    return builder.build_messages(history=[], current_message=text,
                                  available_tools=tools, reachable_tools=tools)


def test_all_of_memory_is_stated_while_recall_is_off(home):
    messages = _turn(home, "yazıcım için filament?")
    assert "Geçmiş proje 59" in messages[0]["content"]


def test_auto_states_everything_while_memory_is_small(home):
    home.set_memory_recall(MemoryRecallConfig(mode="auto", all_under_chars=100_000))
    assert "Geçmiş proje 59" in _turn(home, "merhaba")[0]["content"]


def test_auto_states_the_profile_and_recalls_what_bears_on_the_message(home):
    home.set_memory_recall(MemoryRecallConfig(mode="auto", all_under_chars=500))
    messages = _turn(home, "yazıcım için hangi filament?")
    system, tail = messages[0]["content"], messages[1]["content"]
    assert "Kısa ve net cevap istiyor" in system
    assert "Geçmiş proje 59" not in system
    assert "# Recalled memory" in tail and "Kobra X" in tail
    assert "Kobra X" not in system


def test_a_caller_without_the_turn_tail_keeps_all_of_memory(home):
    home.set_memory_recall(MemoryRecallConfig(mode="auto", all_under_chars=500))
    messages = home.build_messages(history=[], current_message="yazıcım?")
    assert "Geçmiş proje 59" in messages[0]["content"]


def test_a_broken_store_falls_back_to_all_of_memory(home, monkeypatch):
    home.set_memory_recall(MemoryRecallConfig(mode="auto", all_under_chars=500))
    monkeypatch.setattr("flowly.memory.recall.load_active_items", lambda path: None)
    messages = _turn(home, "yazıcım için hangi filament?")
    assert "Geçmiş proje 59" in messages[0]["content"]
    assert all("# Recalled memory" not in m["content"] for m in messages[1:])


# -- the apps: whose memory, what was saved without asking, undo -------------


@pytest.fixture
def panel(tmp_path, monkeypatch):
    from flowly.channels import feature_rpc
    from flowly.memory.coordinator import open_memory_governance

    home, workspace = tmp_path / "home", tmp_path / "home" / "workspace"
    (workspace / "memory").mkdir(parents=True)
    monkeypatch.setattr(feature_rpc, "get_flowly_home", lambda: home)
    monkeypatch.setattr(feature_rpc, "workspace_dir", lambda: workspace)
    monkeypatch.setattr(feature_rpc, "state_db", lambda name: home / name)
    monkeypatch.setattr(feature_rpc, "_memory_agent", lambda: {"id": "tsuki", "name": "Tsuki"})
    facade = open_memory_governance(home, workspace)
    yield feature_rpc, facade
    facade.gov.close()


def test_review_says_whose_memory_it_is(panel):
    rpc, facade = panel
    facade.gov.add_item(kind="preference", text="Asks", status="needs_review",
                        evidence_quote="bunu hatırla")
    answer = rpc.memory_gov("review", {})
    assert answer["agent"] == {"id": "tsuki", "name": "Tsuki"}
    assert answer["items"][0]["evidenceQuote"] == "bunu hatırla"


def test_recent_lists_only_what_the_gate_saved_because_the_owner_said_it(panel):
    """Memories activated before the gate (the old fixed-confidence auto save,
    an unchecked memory_append) were never "said plainly": the card that says
    so must not list them."""
    rpc, facade = panel
    for text, actor, reason in (
        ("Old auto save", "dreamer", "high_confidence_auto"),
        ("Old tool note", "system", "memory_append"),
        ("Said plainly", "dreamer", "owner_stated"),
    ):
        item = facade.gov.add_item(kind="preference", text=text, status="candidate")
        facade.gov.transition(item.id, "active", actor=actor, reason=reason)

    recent = rpc.memory_gov("recent", {"days": 7})["items"]
    assert [i["text"] for i in recent] == ["Said plainly"]


def test_recent_lists_what_was_saved_without_a_tap_and_undo_keeps_it_out(panel):
    from flowly.memory.gate import OwnerMessage, Proposal, admit

    rpc, facade = panel
    saved = facade.gov.add_item(kind="preference", text="Masası 25 mm", status="active",
                                reason="owner_stated", evidence_quote="masam 25 mm")
    facade.gov.add_item(kind="preference", text="Tapped", status="needs_review")
    tapped = facade.gov.list_items(status="needs_review")[0]
    facade.accept(tapped.id)

    recent = rpc.memory_gov("recent", {"days": 7})["items"]
    assert [i["text"] for i in recent] == ["Masası 25 mm"]
    assert recent[0]["addedReason"] == "owner_stated"

    rpc.memory_gov("undo", {"id": saved.id})
    assert rpc.memory_gov("recent", {})["items"] == []
    rejected = facade.gov.owner_rejected_items()
    assert [i.text for i, _ in rejected] == ["Masası 25 mm"]
    # Undone is the owner's "no": the same memory is not admitted again.
    verdict = admit(Proposal(text="Masası 25 mm", origin="chat", quote="masam 25 mm", stated="stated"),
                    owner_messages=[OwnerMessage("1", "masam 25 mm", 0.0)],
                    rejected=[(i.id, i.text, at) for i, at in rejected])
    assert verdict.reason == "rejected_before"
