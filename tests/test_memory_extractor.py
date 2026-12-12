"""Tests for the live memory dreamer extractor (flowly/memory/extractor.py).

Covers the deterministic JSON parsing / coercion, provenance, and the real
sync→async bridge path (extract() in a worker thread, LLM call on the loop).
"""

from __future__ import annotations

import asyncio

import pytest

from flowly.memory.dreamer import MessageRow
from flowly.memory.extractor import (
    SubagentExtractor,
    _extract_json_array,
    _provenance,
    _render_known,
    _render_profile,
    _to_candidate,
)


# ── _extract_json_array ──────────────────────────────────────────────────────

def test_parse_plain_array():
    out = _extract_json_array('[{"text":"a"},{"text":"b"}]')
    assert [o["text"] for o in out] == ["a", "b"]


def test_parse_json_fence():
    raw = '```json\n[{"text":"x"}]\n```'
    assert _extract_json_array(raw) == [{"text": "x"}]


def test_parse_prose_wrapped():
    raw = 'Sure! Here are the memories:\n[{"text":"y"}]\nLet me know.'
    assert _extract_json_array(raw) == [{"text": "y"}]


def test_parse_empty_and_garbage():
    assert _extract_json_array("") == []
    assert _extract_json_array("no json here") == []
    assert _extract_json_array("{not an array}") == []
    assert _extract_json_array("[]") == []
    # non-dict elements are dropped
    assert _extract_json_array('["a", {"text":"ok"}, 3]') == [{"text": "ok"}]


# ── _to_candidate ────────────────────────────────────────────────────────────

def test_to_candidate_valid():
    c = _to_candidate(
        {"kind": "preference", "text": "Likes pytest", "normalized_key": "Pref:Editor",
         "privacy_level": "normal", "is_explicit": True, "confidence": 0.9},
        "chan:1", ["5"],
    )
    assert c is not None
    assert c.kind == "preference"
    assert c.text == "Likes pytest"
    assert c.normalized_key == "pref:editor"   # lowercased
    assert c.ref_kind == "inline"
    assert c.is_explicit is True
    assert c.confidence == 0.9
    assert c.source_session == "chan:1"
    assert c.source_message_ids == ["5"]


def test_to_candidate_drops_empty_text():
    assert _to_candidate({"kind": "profile", "text": "   "}, "s", []) is None
    assert _to_candidate({"kind": "profile"}, "s", []) is None


def test_to_candidate_coerces_bad_fields():
    c = _to_candidate(
        {"kind": "nonsense", "text": "t", "privacy_level": "weird", "confidence": "5"},
        "s", [],
    )
    assert c.kind == "preference"        # invalid kind → fallback
    assert c.privacy_level == "normal"   # invalid privacy → normal
    assert c.confidence == 1.0           # "5" parsed then clamped to [0,1]
    assert c.is_explicit is False        # missing → False


def test_to_candidate_fact_kind_maps_to_inline():
    # 'fact' is the KG-backed kind; the dreamer produces inline candidates.
    c = _to_candidate({"kind": "fact", "text": "t"}, "s", [])
    assert c.kind == "preference"
    assert c.ref_kind == "inline"


# ── _provenance ──────────────────────────────────────────────────────────────

def test_provenance_most_common_session_and_id_cap():
    delta = (
        [MessageRow(id=i, session_key="a", role="user", content="x", timestamp=0.0) for i in range(1, 4)]
        + [MessageRow(id=99, session_key="b", role="user", content="x", timestamp=0.0)]
    )
    session, ids = _provenance(delta)
    assert session == "a"           # 3 vs 1
    assert ids == ["1", "2", "3", "99"]
    # > 20 ids → collapse to [min, max]
    big = [MessageRow(id=i, session_key="a", role="user", content="x", timestamp=0.0) for i in range(50)]
    _, ids2 = _provenance(big)
    assert ids2 == ["0", "49"]


# ── full extract() through the real worker-thread → loop bridge ──────────────

class _Delta:
    def __init__(self, content):
        self.content = content


class _FakeProvider:
    def __init__(self, chunks):
        self._chunks = chunks

    async def chat_stream(self, messages, **kwargs):
        for c in self._chunks:
            yield _Delta(c)


def test_extract_end_to_end_bridge():
    provider = _FakeProvider(
        ['[{"kind":"preference","text":"Uses ', 'ruff","normalized_key":"pref:lint",',
         '"confidence":0.85,"is_explicit":true}]']
    )

    async def main():
        loop = asyncio.get_running_loop()
        ex = SubagentExtractor(provider=provider, model="m", loop=loop)
        delta = [MessageRow(id=7, session_key="cli:default", role="user",
                            content="I always run ruff", timestamp=0.0)]
        # extract() is sync and bridges back to this loop — exactly as the
        # dreamer calls it from a worker thread.
        return await asyncio.to_thread(ex.extract, delta)

    cands = asyncio.run(main())
    assert len(cands) == 1
    assert cands[0].kind == "preference"
    assert cands[0].text == "Uses ruff"
    assert cands[0].confidence == 0.85
    assert cands[0].source_session == "cli:default"
    assert cands[0].source_message_ids == ["7"]


def test_dreamer_idle_timer_fires(monkeypatch):
    """The idle timer must call _maybe_run_dreamer once the idle threshold is
    exceeded. Regression: the body referenced an undefined `_time`, so the
    fire-and-forget task died silently on first tick (idle trigger never ran)."""
    from flowly.agent.loop import AgentLoop

    calls: list[str] = []

    class _Fake:
        _running = True
        _dreamer_idle_minutes = 30
        _dreamer_last_user_ts = 1.0  # far in the past → idle threshold long exceeded

        async def _maybe_run_dreamer(self, trigger):
            calls.append(trigger)
            self._running = False  # stop the loop after the first fire

    async def _no_sleep(_):
        return None

    async def main():
        monkeypatch.setattr(asyncio, "sleep", _no_sleep)
        await asyncio.wait_for(AgentLoop._dreamer_idle_timer(_Fake()), timeout=2.0)

    asyncio.run(main())
    assert calls == ["idle"]


def test_seconds_until_daily_logic():
    import datetime as dt

    from flowly.agent.loop import AgentLoop
    f = AgentLoop._seconds_until_daily
    now = dt.datetime(2026, 1, 1, 10, 0, 0)
    assert f("03:30", now=now) == (dt.datetime(2026, 1, 2, 3, 30) - now).total_seconds()
    assert f("23:00", now=now) == (dt.datetime(2026, 1, 1, 23, 0) - now).total_seconds()
    assert f("nope", now=now) is None
    assert f("25:00", now=now) is None


def test_dreamer_with_live_extractor_commits(tmp_path):
    """The whole Phase-1 pipeline: a session delta → the live extractor → the
    real dreamer engine → governed items. Explicit high-confidence auto-activates;
    an inferred one lands in the review queue (the UI's review queue finally has
    a source)."""
    from flowly.memory.dreamer import MemoryDreamerService, MessageRow
    from flowly.memory.governance import (
        STATUS_ACTIVE,
        STATUS_NEEDS_REVIEW,
        GovernanceStore,
    )

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))

    class _DS:
        def __init__(self):
            self.calls = 0

        def read_since(self, watermark, limit):
            self.calls += 1
            if self.calls == 1:
                return [
                    MessageRow(id=1, session_key="cli:x", role="user",
                               content="My name is Ozan and I guess I like dark mode", timestamp=0.0),
                    MessageRow(id=2, session_key="cli:x", role="assistant",
                               content="Got it, Ozan.", timestamp=1.0),
                ]
            return []

    provider = _FakeProvider([
        '[{"kind":"profile","text":"Name is Ozan","normalized_key":"profile:name",'
        '"privacy_level":"normal","owner_quote":"My name is Ozan","owner_message":1,'
        '"stated":"standing","durability":"lasting"},'
        '{"kind":"preference","text":"Might prefer dark mode","normalized_key":"pref:theme",'
        '"privacy_level":"normal","owner_quote":"I guess I like dark mode","owner_message":1,'
        '"stated":"inferred","durability":"lasting"},'
        '{"kind":"preference","text":"Likes being greeted by name","normalized_key":"pref:greet",'
        '"privacy_level":"normal","owner_quote":"Got it, Ozan","stated":"standing"}]'
    ])

    async def main():
        loop = asyncio.get_running_loop()
        ex = SubagentExtractor(provider=provider, model="m", loop=loop)
        svc = MemoryDreamerService(gov, _DS(), ex, calibrate=True)  # production uses calibrate=True
        return await asyncio.to_thread(svc.run, max_messages=100)

    res = asyncio.run(main())
    assert res.ran is True
    assert res.candidates == 3
    # The third rests on the agent's line, not the owner's: dropped.
    assert res.dropped == 1

    active = gov.list_items(status=STATUS_ACTIVE)
    review = gov.list_items(status=STATUS_NEEDS_REVIEW)
    # explicit profile fact auto-activated; inferred preference parked for review.
    assert any(i.text == "Name is Ozan" and i.kind == "profile" for i in active)
    assert any(i.kind == "preference" for i in review)
    gov.close()


def test_render_known_formats_and_caps():
    class _I:
        def __init__(self, k, t):
            self.normalized_key = k
            self.text = t

    assert _render_known([]) == "(nothing remembered yet)"
    out = _render_known([_I("pref:editor", "Uses  vim"), _I("", "no key here")])
    assert "- [pref:editor] Uses vim" in out      # whitespace collapsed
    assert "- [no-key] no key here" in out         # missing key → placeholder
    # char cap: a large store is truncated, not dumped whole
    capped = _render_known([_I(f"k{i}", "x" * 400) for i in range(50)], max_chars=1000)
    assert 0 < len(capped) <= 1100


def test_known_memory_injected_into_prompt():
    # _build_prompt surfaces the known items so the model can dedup/correct.
    ex = SubagentExtractor(provider=object(), model="m")

    class _I:
        normalized_key = "pref:canak-koyu-location"
        text = "Çanak Koyu is in Eski Foça"

    prompt = ex._build_prompt(
        [MessageRow(id=1, session_key="web:x", role="user", content="hi", timestamp=0.0)],
        known=[_I()],
    )
    assert "pref:canak-koyu-location" in prompt
    assert "Eski Foça" in prompt
    assert "ALREADY REMEMBERED" in prompt


def test_dreamer_dedups_and_supersedes_via_known_memory(tmp_path):
    """The dreamer injects existing memory into the extractor, so a corrected
    fact reuses the old key and SUPERSEDES it instead of stacking a contradicting
    duplicate. Regression for the Çanak Koyu case: the correction landed as a
    second/third active item because the extractor never saw the store."""
    from flowly.memory.dreamer import MemoryDreamerService, MessageRow
    from flowly.memory.governance import (
        STATUS_ACTIVE,
        STATUS_SUPERSEDED,
        GovernanceStore,
    )

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    old = gov.add_item(
        kind="preference", text="Çanak Koyu is in Eski Foça",
        status=STATUS_ACTIVE, normalized_key="pref:canak-koyu-location",
        confidence=0.85, actor="user", reason="seed",
    )

    class _KnownAwareProvider:
        """Emits the correction only when it actually SEES the existing memory in
        the prompt (reusing its key) — so the test fails if injection regresses."""

        def __init__(self):
            self.seen_prompt = ""

        async def chat_stream(self, messages, **kwargs):
            self.seen_prompt = messages[0]["content"]
            if (
                "pref:canak-koyu-location" in self.seen_prompt
                and "Eski Foça" in self.seen_prompt
            ):
                yield _Delta(
                    '[{"kind":"preference","text":"Çanak Koyu is in Yeni Foça",'
                    '"normalized_key":"pref:canak-koyu-location",'
                    '"owner_quote":"Çanak Koyu aslında Yeni Foça\'da","owner_message":10,'
                    '"stated":"standing"}]'
                )
            else:
                yield _Delta("[]")

    provider = _KnownAwareProvider()

    class _DS:
        def __init__(self):
            self.n = 0

        def read_since(self, watermark, limit):
            self.n += 1
            if self.n == 1:
                return [MessageRow(id=10, session_key="web:x", role="user",
                                   content="Düzeltme: Çanak Koyu aslında Yeni Foça'da",
                                   timestamp=0.0)]
            return []

    async def main():
        loop = asyncio.get_running_loop()
        ex = SubagentExtractor(provider=provider, model="m", loop=loop)
        svc = MemoryDreamerService(gov, _DS(), ex, calibrate=True)
        return await asyncio.to_thread(svc.run, max_messages=50)

    res = asyncio.run(main())

    # the existing memory was actually injected into the prompt
    assert "pref:canak-koyu-location" in provider.seen_prompt
    assert "Eski Foça" in provider.seen_prompt
    # …so the old fact was superseded, not duplicated: exactly one active remains
    active = [
        i for i in gov.list_items(status=STATUS_ACTIVE)
        if i.normalized_key == "pref:canak-koyu-location"
    ]
    assert len(active) == 1
    assert "Yeni Foça" in active[0].text
    assert any(i.id == old.id for i in gov.list_items(status=STATUS_SUPERSEDED))
    assert res.superseded == 1
    gov.close()


def test_render_profile():
    assert _render_profile("") == "(no profile on file)"
    assert _render_profile("   ") == "(no profile on file)"
    assert _render_profile("# Profile\n- Name: Ozan") == "# Profile\n- Name: Ozan"
    assert len(_render_profile("x" * 9000, max_chars=100)) == 100


def test_profile_injected_into_prompt():
    ex = SubagentExtractor(provider=object(), model="m")
    prompt = ex._build_prompt(
        [MessageRow(id=1, session_key="web:x", role="user", content="hi", timestamp=0.0)],
        profile="# User Profile\n- **Name:** Ozan",
    )
    assert "USER PROFILE" in prompt
    assert "**Name:** Ozan" in prompt


def test_read_user_profile(tmp_path):
    from flowly.memory.dreamer import read_user_profile

    assert read_user_profile(tmp_path) == ""        # no USER.md → empty
    (tmp_path / "USER.md").write_text("- Name: Ozan", encoding="utf-8")
    assert "Ozan" in read_user_profile(tmp_path)


def test_dreamer_skips_facts_already_in_profile(tmp_path):
    """The user's USER.md profile is injected so the dreamer doesn't re-propose
    facts already on file. Regression for: the name "Ozan" landed back in the
    review queue even though it was already in USER.md."""
    from flowly.memory.dreamer import (
        MemoryDreamerService,
        MessageRow,
        read_user_profile,
    )
    from flowly.memory.governance import GovernanceStore

    ws = tmp_path / "workspace"
    ws.mkdir()
    (ws / "USER.md").write_text("# User Profile — Ozan\n- **Name:** Ozan\n", encoding="utf-8")

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))

    class _ProfileAwareProvider:
        def __init__(self):
            self.seen_prompt = ""

        async def chat_stream(self, messages, **kwargs):
            self.seen_prompt = messages[0]["content"]
            if "**Name:** Ozan" in self.seen_prompt:
                yield _Delta("[]")  # name already on file → nothing new
            else:  # regression path: without injection the model "learns" it again
                yield _Delta(
                    '[{"kind":"profile","text":"Name is Ozan",'
                    '"normalized_key":"profile:name","is_explicit":false,"confidence":0.6}]'
                )

    provider = _ProfileAwareProvider()

    class _DS:
        def __init__(self):
            self.n = 0

        def read_since(self, watermark, limit):
            self.n += 1
            if self.n == 1:
                return [MessageRow(id=1, session_key="web:x", role="user",
                                   content="selam ben ozan", timestamp=0.0)]
            return []

    async def main():
        loop = asyncio.get_running_loop()
        ex = SubagentExtractor(provider=provider, model="m", loop=loop)
        svc = MemoryDreamerService(
            gov, _DS(), ex, calibrate=True,
            profile_fn=lambda: read_user_profile(ws),
        )
        return await asyncio.to_thread(svc.run, max_messages=50)

    res = asyncio.run(main())
    assert "**Name:** Ozan" in provider.seen_prompt   # profile reached the prompt
    assert res.candidates == 0                          # nothing re-proposed
    gov.close()


def test_extract_empty_delta_skips_llm():
    # No delta → no LLM call, empty result (provider would raise if called).
    class _Boom:
        async def chat_stream(self, *a, **k):
            raise AssertionError("should not be called")
            yield  # pragma: no cover

    ex = SubagentExtractor(provider=_Boom(), model="m", loop=asyncio.new_event_loop())
    assert ex.extract([]) == []


def test_extract_standalone_no_loop():
    """loop=None path (the standalone "Learn from chats" RPC): extract() drives
    its own asyncio.run, callable from a plain sync context with no live loop."""
    provider = _FakeProvider(
        ['[{"kind":"preference","text":"Uses ruff","normalized_key":"pref:lint",'
         '"is_explicit":true,"confidence":0.9}]']
    )
    ex = SubagentExtractor(provider=provider, model="m")  # loop defaults to None
    delta = [MessageRow(id=1, session_key="cli:x", role="user",
                        content="I use ruff", timestamp=0.0)]
    cands = ex.extract(delta)
    assert len(cands) == 1
    assert cands[0].text == "Uses ruff"
    assert cands[0].confidence == 0.9


def test_memory_dream_rpc_end_to_end(tmp_path, monkeypatch):
    """The full memory.dream RPC: a session-index delta → standalone dreamer →
    governed items, with provider/config/state-paths faked. Proves the desktop/
    iOS "Learn from chats" button wires straight through to active memory."""
    import sqlite3
    from types import SimpleNamespace

    from flowly.channels import feature_rpc
    from flowly.memory.governance import STATUS_ACTIVE, GovernanceStore

    # A session index with a couple of real messages to learn from.
    si = tmp_path / "session_index.sqlite"
    conn = sqlite3.connect(si)
    conn.execute(
        "CREATE TABLE messages (id INTEGER PRIMARY KEY, session_key TEXT, "
        "role TEXT, content TEXT, timestamp REAL)"
    )
    conn.execute("INSERT INTO messages VALUES (1,'cli:x','user','My name is Ozan',0.0)")
    conn.execute("INSERT INTO messages VALUES (2,'cli:x','assistant','Hi Ozan',1.0)")
    conn.commit()
    conn.close()

    monkeypatch.setattr(feature_rpc, "state_db", lambda name: tmp_path / name)
    monkeypatch.setattr(feature_rpc, "workspace_dir", lambda: tmp_path)

    fake_cfg = SimpleNamespace(agents=SimpleNamespace(defaults=SimpleNamespace(
        model="m",
        memory_dreaming=SimpleNamespace(auto_floor=0.80, review_floor=0.55),
    )))
    monkeypatch.setattr("flowly.config.loader.load_config", lambda: fake_cfg)
    monkeypatch.setattr(
        "flowly.integrations.active_provider.resolve_active_provider",
        lambda cfg: object(),
    )
    provider = _FakeProvider([
        '[{"kind":"profile","text":"Name is Ozan","normalized_key":"profile:name",'
        '"privacy_level":"normal","owner_quote":"My name is Ozan","owner_message":1,'
        '"stated":"standing"}]'
    ])
    monkeypatch.setattr(
        "flowly.providers.factory.build_provider", lambda *a, **k: provider
    )

    out = feature_rpc._dream_run(500)
    assert out["ok"] is True
    assert out["ran"] is True
    assert out["activated"] == 1
    assert out["processed"] == 2
    assert "Learned from 2 messages" in out["output"]

    gov = GovernanceStore(str(tmp_path / "memory_governance.sqlite3"))
    active = gov.list_items(status=STATUS_ACTIVE)
    assert any(i.text == "Name is Ozan" for i in active)
    gov.close()

    # A second pass has nothing new past the watermark → cheap no-op.
    out2 = feature_rpc._dream_run(500)
    assert out2["reason"] == "no_delta"
