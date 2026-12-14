"""Old memories the gate would not let in today leave the prompt once, before
the first learning pass after the update (the learning pass's model reads
them, in any language), and wait for the owner in the review list under
their own heading. Nothing is deleted: "keep" brings one back, "clear" makes
it stale (never a "no" that would block the owner saying it later), and one
left unanswered stays out of the prompt."""

from __future__ import annotations

import json
import re

import pytest

import flowly.channels.feature_rpc as rpc
import flowly.profile as profiles
from flowly.memory.cleanup import (
    CLEANUP_FLAG,
    CLEANUP_RULES,
    CLEANUP_RULES_FLAG,
    cleanup_reasons,
    clear_cleanup,
    queue_cleanup_once,
)
from flowly.memory.coordinator import open_memory_governance

JUNK = {
    "path": "Has a bot project at `/Users/someone/discord-bot`.",
    "agent": "Web search integration is not working; the SDK is not installed.",
    "day": "Tomorrow they film an ad for the shop.",
}
GOOD = {
    "short": "Prefers short answers.",
    "printer": "Prints on an FDM printer at home.",
}

# What the learning pass's model reads each memory as (anything else: a
# lasting fact about the owner).
READING = {
    JUNK["path"]: {"about": "task"},
    JUNK["agent"]: {"about": "agent"},
    JUNK["day"]: {"durability": "day"},
    "Keeps drafts at `/Users/someone/drafts`.": {"about": "task"},
    "Gmail erişimi kurulum tarafında bozuk; default profil de Gmail'e erişemiyor.": {"about": "agent"},
    "Slack bağlantısı çalışmıyor, token geçersiz.": {"about": "agent"},
}


def read(items):
    return {item_id: READING.get(text, {"about": "owner"}) for item_id, text in items}


@pytest.fixture
def mg(tmp_path):
    (tmp_path / "workspace" / "memory").mkdir(parents=True)
    return open_memory_governance(tmp_path, tmp_path / "workspace")


def _seed(mg, texts: dict[str, str], **kw) -> dict[str, str]:
    return {key: mg.gov.add_item(kind="preference", text=text, status="active", **kw).id
            for key, text in texts.items()}


def _memory_md(mg) -> str:
    return mg.memory_store.read_long_term()


def test_clear_junk_leaves_the_prompt_and_waits_for_the_owner(mg):
    junk, good = _seed(mg, JUNK), _seed(mg, GOOD)
    secret = mg.gov.add_item(kind="preference", text="Has a project at `/Users/someone/vault`.",
                             status="active", privacy_level="secret").id

    assert queue_cleanup_once(mg, read=read) == 3

    for item_id in junk.values():
        assert mg.gov.get_item(item_id).status == "needs_review"
    for item_id in good.values():
        assert mg.gov.get_item(item_id).status == "active"
    assert mg.gov.get_item(secret).status == "active"  # never judged, never shown
    reasons = cleanup_reasons(mg.gov)
    assert set(reasons) == set(junk.values())
    assert reasons[junk["agent"]] == ["about_the_agent"]
    text = _memory_md(mg)
    assert "discord-bot" not in text and "SDK is not installed" not in text
    assert "Prefers short answers" in text


def test_it_runs_once_per_store(mg):
    _seed(mg, JUNK)
    assert queue_cleanup_once(mg, read=read) == 3
    later = _seed(mg, {"path": "Keeps drafts at `/Users/someone/drafts`."})["path"]
    assert queue_cleanup_once(mg, read=read) == 0
    assert mg.gov.get_item(later).status == "active"
    assert mg.gov.get_meta(CLEANUP_FLAG) == "3"


def test_clearing_makes_them_stale_not_rejected_and_keep_brings_one_back(mg):
    junk = _seed(mg, JUNK)
    suggestion = mg.gov.add_item(kind="preference", text="Likes trail running.",
                                 status="needs_review", evidence_quote="koşuya bayılırım").id
    queue_cleanup_once(mg, read=read)

    cleared = clear_cleanup(mg, [junk["path"], junk["day"], suggestion, "missing"])

    assert cleared == [junk["path"], junk["day"]]
    assert mg.gov.get_item(junk["path"]).status == "stale"
    assert mg.gov.get_item(suggestion).status == "needs_review"  # not the cleanup's to clear
    assert mg.gov.owner_rejected_items() == []
    mg.accept(junk["agent"])
    assert mg.gov.get_item(junk["agent"]).status == "active"
    assert cleanup_reasons(mg.gov) == {}


def test_the_review_rpc_marks_the_cleanup_items_and_clears_them(mg, monkeypatch):
    junk = _seed(mg, JUNK)
    suggestion = mg.gov.add_item(kind="preference", text="Likes trail running.",
                                 status="needs_review", evidence_quote="koşuya bayılırım").id
    queue_cleanup_once(mg, read=read)
    monkeypatch.setattr(rpc, "_open_memory_gov", lambda: mg)

    items = {i["id"]: i for i in rpc.memory_gov("review", {"cleanup": True})["items"]}

    assert items[junk["path"]]["cleanup"] is True
    assert items[junk["path"]]["cleanupReasons"] == ["work_detail"]
    assert "cleanup" not in items[suggestion]
    assert rpc.memory_gov("cleanupClear", {"ids": list(junk.values())})["cleared"] == list(junk.values())
    with pytest.raises(rpc.FeatureRpcError):
        rpc.memory_gov("cleanupClear", {"ids": []})


def test_without_the_model_nothing_is_judged_and_nothing_is_marked_done(mg):
    """At start-up there is no model call: the store is read before the first
    learning pass instead, so a start never marks the pass done unread."""
    junk = _seed(mg, JUNK)
    assert queue_cleanup_once(mg) == 0
    assert all(mg.gov.get_item(i).status == "active" for i in junk.values())
    assert mg.gov.get_meta(CLEANUP_RULES_FLAG) is None
    assert queue_cleanup_once(mg, read=read) == 3


def test_the_model_reads_in_batches_and_a_memory_it_leaves_out_stays(mg, monkeypatch):
    import flowly.memory.cleanup as cleanup

    monkeypatch.setattr(cleanup, "READ_BATCH", 2)
    junk = _seed(mg, JUNK)
    calls = []

    def partial(items):
        calls.append(len(items))
        return {i: READING[t] for i, t in items if t != JUNK["day"]}

    assert queue_cleanup_once(mg, read=partial) == 2
    assert calls == [2, 1]
    assert mg.gov.get_item(junk["day"]).status == "active"


@pytest.mark.asyncio
async def test_the_agent_reads_old_memories_before_its_first_learning_pass(tmp_path, monkeypatch):
    from flowly.agent.loop import AgentLoop
    from flowly.bus.queue import MessageBus
    from flowly.config.schema import Config
    from flowly.memory.governance import GovernanceStore
    from flowly.providers.base import LLMProvider, LLMResponse

    class _Reader(LLMProvider):
        def get_default_model(self) -> str:
            return "test/model"

        async def chat(self, messages, *args, **kwargs) -> LLMResponse:
            prompt = str(messages[-1].get("content") if messages else "")
            if "before it had rules for what to keep" in prompt:
                ids = re.findall(r"\[(m_[^\]]+)\] Has a bot project", prompt)
                return LLMResponse(content=json.dumps([{"id": i, "about": "task"} for i in ids]))
            return LLMResponse(content="[]")

    default = tmp_path / "flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    home = profiles.create_profile("helper", description="test")
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    config = Config()
    config.agents.defaults.memory_dreaming.enabled = True
    config.agents.defaults.memory_dreaming.idle_minutes = 0
    config.agents.defaults.memory_dreaming.daily_time = ""
    probe = AgentLoop(bus=MessageBus(), provider=_Reader(api_key="t"), workspace=home / "workspace",
                      main_config=config, max_iterations=2, soft_warn_at_iteration=0)
    db = probe._memory_gov.gov.db_path
    probe.stop()
    # An older store: written before the cleanup existed.
    store = GovernanceStore(db)
    junk = store.add_item(kind="preference", text=JUNK["path"], status="active").id
    store._conn.execute("DELETE FROM memory_meta WHERE key IN (?, ?)", (CLEANUP_FLAG, CLEANUP_RULES_FLAG))
    store._conn.commit()
    store.close()

    loop = AgentLoop(bus=MessageBus(), provider=_Reader(api_key="t"), workspace=home / "workspace",
                     main_config=config, max_iterations=2, soft_warn_at_iteration=0)
    try:
        assert loop._memory_gov.gov.get_item(junk).status == "active"  # a start reads nothing
        loop._start_dreamer_timers()
        await loop._maybe_run_dreamer("test")
        assert loop._memory_gov.gov.get_item(junk).status == "needs_review"
    finally:
        loop.stop()


def test_a_run_that_stopped_halfway_does_not_ask_again_about_what_the_owner_kept(mg):
    junk = _seed(mg, JUNK)
    queue_cleanup_once(mg, read=read)
    mg.accept(junk["path"])                              # the owner keeps one
    mg.gov._conn.execute("DELETE FROM memory_meta WHERE key=?", (CLEANUP_FLAG,))  # as if the run never finished
    mg.gov._conn.commit()

    queue_cleanup_once(mg, read=read)

    assert mg.gov.get_item(junk["path"]).status == "active"


def test_new_rules_get_one_more_pass_on_a_store_that_already_ran(mg):
    """The rules grew after a store's first pass (a broken setup kept for a
    month in a named agent, 2026-12-13): every agent's store gets one more
    pass with them. What the owner answered in the first pass is not asked
    again; nothing else moves."""
    kept = _seed(mg, {"path": "Has a bot project at `/Users/someone/discord-bot`."})["path"]
    queue_cleanup_once(mg, read=read)
    mg.accept(kept)                                       # the owner kept it
    mg.gov._conn.execute("DELETE FROM memory_meta WHERE key=?", (CLEANUP_RULES_FLAG,))  # a store from before
    mg.gov._conn.commit()
    broken = _seed(mg, {"gmail": "Gmail erişimi kurulum tarafında bozuk; default profil de Gmail'e erişemiyor."})["gmail"]
    good = _seed(mg, GOOD)

    assert queue_cleanup_once(mg, read=read) == 1

    assert mg.gov.get_item(broken).status == "needs_review"
    assert cleanup_reasons(mg.gov)[broken] == ["about_the_agent"]
    assert mg.gov.get_item(kept).status == "active"
    assert all(mg.gov.get_item(i).status == "active" for i in good.values())
    assert mg.gov.get_meta(CLEANUP_RULES_FLAG) == str(CLEANUP_RULES)
    assert queue_cleanup_once(mg, read=read) == 0                    # once per rules version


def test_a_new_store_runs_once_with_todays_rules(mg):
    _seed(mg, JUNK)
    assert queue_cleanup_once(mg, read=read) == 3
    assert mg.gov.get_meta(CLEANUP_RULES_FLAG) == str(CLEANUP_RULES)
    _seed(mg, {"gmail": "Slack bağlantısı çalışmıyor, token geçersiz."})
    assert queue_cleanup_once(mg, read=read) == 0


def test_a_copy_of_the_store_is_kept_before_memories_move(mg, tmp_path):
    _seed(mg, JUNK)
    queue_cleanup_once(mg, read=read)
    assert list(tmp_path.glob("memory_governance.sqlite3.before-update-*"))


def test_nothing_to_move_keeps_no_copy(mg, tmp_path):
    _seed(mg, GOOD)
    queue_cleanup_once(mg, read=read)
    assert not list(tmp_path.glob("memory_governance.sqlite3.before-update-*"))


def test_an_older_app_is_never_shown_the_cleanup_list(mg, monkeypatch):
    """An app from before the cleanup list asks for review without the flag:
    it would show old memories as plain questions with "Reject", and a "no"
    would block the owner from ever saying them again (Fable, 2026-12-12)."""
    junk = _seed(mg, JUNK)
    suggestion = mg.gov.add_item(kind="preference", text="Likes trail running.",
                                 status="needs_review", evidence_quote="koşuya bayılırım").id
    queue_cleanup_once(mg, read=read)
    monkeypatch.setattr(rpc, "_open_memory_gov", lambda: mg)

    assert [i["id"] for i in rpc.memory_gov("review", {})["items"]] == [suggestion]
    stats = rpc.memory_gov("stats", {})["stats"]
    assert stats["needs_review"] == 1 and stats["cleanup"] == len(junk)


def test_rejecting_a_cleanup_item_clears_it_instead(mg, monkeypatch):
    junk = _seed(mg, JUNK)
    queue_cleanup_once(mg, read=read)
    monkeypatch.setattr(rpc, "_open_memory_gov", lambda: mg)

    item = rpc.memory_gov("reject", {"id": junk["path"]})["item"]

    assert item["status"] == "stale"
    assert mg.gov.owner_rejected_items() == []
