from __future__ import annotations

import pytest

from flowly.memory.dreamer import Candidate
from flowly.memory.governance import (
    STATUS_ACTIVE,
    STATUS_NEEDS_REVIEW,
    GovernanceStore,
)
from flowly.memory.importer import (
    IMPORT_META_PREFIX,
    MemoryDumpExtractor,
    chunk_dump,
    memory_export_prompt,
    parse_dump,
    run_import,
)


@pytest.fixture()
def gov(tmp_path):
    store = GovernanceStore(tmp_path / "gov.sqlite3")
    yield store
    store.close()


class FakeExtractor:
    def __init__(self, batches):
        self.batches = batches
        self.calls = 0
        self.kwargs = []

    def extract(self, dump, **kwargs):
        self.kwargs.append(kwargs)
        batch = self.batches[self.calls] if self.calls < len(self.batches) else []
        self.calls += 1
        return batch


def test_parse_and_chunk_dump():
    parsed = parse_dump("# Identity\n- Name is Ozan\n- Uses Flowly\n")
    assert parsed.rough_item_count == 2
    assert parsed.line_count == 3

    chunks = chunk_dump("first paragraph\n\n" + ("x" * 50), max_chars=20)
    assert len(chunks) > 1
    assert all(len(c) <= 20 for c in chunks)


def test_import_puts_candidates_in_review_with_metadata(gov):
    calls = []
    cand = Candidate(
        kind="preference",
        text="Prefers pytest",
        normalized_key="pref:test",
        confidence=0.9,
        is_explicit=True,
        owner_quote="Prefers pytest",
    )
    res = run_import(
        gov,
        provider=object(),
        model="m",
        text="- Prefers pytest",
        source="chatgpt",
        extractor=FakeExtractor([[cand]]),
        on_committed=lambda: calls.append(1),
    )

    assert res.ran is True
    assert res.activated == 0
    assert res.needs_review == 1
    assert calls == [1]

    items = gov.list_items(status=STATUS_NEEDS_REVIEW)
    assert len(items) == 1
    item = items[0]
    assert item.text == "Prefers pytest"
    assert item.source_session.startswith("import:chatgpt:")
    assert item.metadata["source"] == "chatgpt"
    assert item.metadata["source_label"] == "ChatGPT"
    assert item.metadata["dump_sha256"] == res.dump_hash
    assert gov.get_meta(f"{IMPORT_META_PREFIX}chatgpt:{res.dump_hash}")

    again = run_import(
        gov,
        provider=object(),
        model="m",
        text="- Prefers pytest",
        source="chatgpt",
        extractor=FakeExtractor([[cand]]),
    )
    assert again.ran is False
    assert again.reason == "already_imported"
    assert len(gov.list_items()) == 1


def test_import_conflict_never_supersedes_active_fact(gov):
    old = gov.add_item(
        kind="profile",
        text="Lives in Istanbul",
        normalized_key="profile:location",
        confidence=0.9,
    )
    gov.transition(old.id, STATUS_ACTIVE, reason="seed")

    new = Candidate(
        kind="profile",
        text="Lives in Ankara",
        normalized_key="profile:location",
        confidence=1.0,
        is_explicit=True,
        owner_quote="Lives in Ankara",
    )
    res = run_import(
        gov,
        provider=object(),
        model="m",
        text="- Lives in Ankara",
        source="gemini",
        extractor=FakeExtractor([[new]]),
        force=True,
    )

    assert res.conflicts == 1
    assert res.needs_review == 1
    active = gov.list_items(status=STATUS_ACTIVE)
    assert [i.text for i in active] == ["Lives in Istanbul"]
    review = gov.list_items(status=STATUS_NEEDS_REVIEW)
    assert [i.text for i in review] == ["Lives in Ankara"]


def test_import_drops_what_the_export_does_not_say(gov):
    """A model normalizing an export can add things the export never said.
    Only what quotes the pasted text gets in."""
    said = Candidate(kind="preference", text="Prefers pytest", normalized_key="pref:test",
                     owner_quote="prefers PYTEST")
    invented = Candidate(kind="profile", text="Is a senior engineer",
                         normalized_key="profile:role", owner_quote="senior engineer")
    res = run_import(
        gov, provider=object(), model="m", text="- Prefers pytest\n- Uses vim",
        source="chatgpt", extractor=FakeExtractor([[said, invented]]),
    )
    assert res.needs_review == 1
    assert res.dropped == 1
    assert [i.text for i in gov.list_items()] == ["Prefers pytest"]
    assert gov.gate_log()[0]["reason"] == "no_owner_evidence"


def test_import_does_not_bring_back_what_the_owner_rejected(gov):
    old = gov.add_item(kind="preference", text="Prefers pytest", normalized_key="pref:test",
                       status="needs_review")
    gov.transition(old.id, "rejected", actor="user", reason="owner_rejected")
    cand = Candidate(kind="preference", text="Prefers pytest", normalized_key="pref:test2",
                     owner_quote="Prefers pytest")
    res = run_import(
        gov, provider=object(), model="m", text="- Prefers pytest",
        source="chatgpt", extractor=FakeExtractor([[cand]]),
    )
    assert res.dropped == 1
    assert gov.list_items(status=STATUS_NEEDS_REVIEW) == []


class _Delta:
    def __init__(self, content):
        self.content = content


class _Provider:
    async def chat_stream(self, messages, **kwargs):
        yield _Delta(
            '[{"kind":"project","text":"Building Flowly","normalized_key":"project:flowly",'
            '"privacy_level":"normal","confidence":0.8}]'
        )


def test_memory_dump_extractor_parses_and_stamps_candidates():
    ex = MemoryDumpExtractor(provider=_Provider(), model="m")
    cands = ex.extract(
        "- Building Flowly",
        source="gemini",
        run_id="abc123",
        dump_hash="h" * 64,
        chunk_index=0,
        total_chunks=1,
    )

    assert len(cands) == 1
    assert cands[0].kind == "project"
    assert cands[0].source_session == "import:gemini:abc123"
    assert cands[0].source_message_ids == ["chunk:1"]
    assert cands[0].is_explicit is False
    assert cands[0].metadata["source"] == "gemini"


def test_export_prompt_sources():
    assert "ChatGPT" in memory_export_prompt("chatgpt")
    assert "Google Gemini" in memory_export_prompt("gemini")


def test_export_prompt_speaks_the_apps_language():
    """The request pasted into ChatGPT is in the owner's language, so the
    answer (and the memories made from it) come back in that language."""
    tr = memory_export_prompt("chatgpt", locale="tr-TR")
    assert "ChatGPT" in tr
    assert "Türkçe" in tr
    assert "Kimlik" in tr
    es = memory_export_prompt("gemini", locale="es")
    assert "Google Gemini" in es
    assert "español" in es
    assert "Identidad" in es


def test_export_prompt_falls_back_to_english():
    english = memory_export_prompt("chatgpt")
    assert memory_export_prompt("chatgpt", locale="en-US") == english
    assert memory_export_prompt("chatgpt", locale="de") == english
    assert memory_export_prompt("chatgpt", locale=None) == english
    assert memory_export_prompt("chatgpt", locale=42) == english
    assert "Identity" in english


def test_import_prompt_rpc_passes_the_locale():
    from flowly.channels.feature_rpc import FeatureRpcError, memory_import_prompt

    result = memory_import_prompt({"source": "chatgpt", "locale": "tr"})
    assert result["source"] == "chatgpt"
    assert result["locale"] == "tr"
    assert "Türkçe" in result["prompt"]
    assert memory_import_prompt({})["locale"] == "en"
    with pytest.raises(FeatureRpcError):
        memory_import_prompt({"locale": "x" * 64})
    with pytest.raises(FeatureRpcError):
        memory_import_prompt({"locale": ["tr"]})
