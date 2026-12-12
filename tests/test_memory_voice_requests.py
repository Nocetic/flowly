"""A voice call's notes to the agent are not the owner's words.

In a call the voice assistant writes a brief into the chat ("Hakan'ın
anlattığı reklam sahnesi için en iyi bağlantıyı öner…"). It lands as a user
row with ``origin: "voice"``. The memory read it as the owner speaking and
kept the brief's details as facts about them (replay of 2026-12-08)."""
from __future__ import annotations

import sqlite3
from pathlib import Path

from flowly.memory.coordinator import session_owner_messages
from flowly.memory.dreamer import MessageRow, SessionIndexDeltaSource
from flowly.memory.extractor import _render_line
from flowly.session.indexer import SessionIndexer

BRIEF = "Hakan'ın anlattığı reklam sahnesi için en iyi bağlantıyı öner: GTA tarzı geçiş"


def _rows():
    return [
        {"role": "user", "content": "masa 25 mm kalınlığında", "timestamp": "2026-12-08T10:00:00",
         "_event_id": "e1", "_event_seq": 1, "_archive_state": "active"},
        {"role": "user", "content": BRIEF, "origin": "voice", "voiceCallId": "c1",
         "timestamp": "2026-12-08T10:01:00", "_event_id": "e2", "_event_seq": 2, "_archive_state": "active"},
        {"role": "assistant", "content": "Üç alternatif:", "timestamp": "2026-12-08T10:01:05",
         "_event_id": "e3", "_event_seq": 3, "_archive_state": "active"},
    ]


def _origins(db: Path) -> dict[str, str | None]:
    conn = sqlite3.connect(db)
    try:
        return {c: o for c, o in conn.execute("SELECT content, origin FROM messages")}
    finally:
        conn.close()


def test_the_index_marks_a_voice_request(tmp_path):
    db = tmp_path / "index.sqlite"
    SessionIndexer(db_path=db).index_archive("web:a", _rows())
    origins = _origins(db)
    assert origins[BRIEF] == "voice"
    assert origins["masa 25 mm kalınlığında"] is None


def test_an_old_index_is_marked_on_the_next_start_without_new_ids(tmp_path):
    db = tmp_path / "index.sqlite"
    SessionIndexer(db_path=db).index_archive("web:a", _rows())
    conn = sqlite3.connect(db)
    conn.execute("UPDATE messages SET origin = NULL")  # as written before the column existed
    conn.commit()
    before = [r[0] for r in conn.execute("SELECT id FROM messages ORDER BY id")]
    conn.close()

    SessionIndexer(db_path=db).index_archive("web:a", _rows())

    conn = sqlite3.connect(db)
    after = [r[0] for r in conn.execute("SELECT id FROM messages ORDER BY id")]
    conn.close()
    assert after == before  # the dreamer's watermark stays valid
    assert _origins(db)[BRIEF] == "voice"


def test_an_index_from_before_the_column_gains_it(tmp_path):
    db = tmp_path / "index.sqlite"
    conn = sqlite3.connect(db)
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_key TEXT NOT NULL,"
                 " role TEXT NOT NULL, content TEXT NOT NULL, timestamp REAL NOT NULL)")
    conn.commit()
    conn.close()
    SessionIndexer(db_path=db).index_archive("web:a", _rows())
    assert _origins(db)[BRIEF] == "voice"


def test_the_dreamer_reads_a_voice_request_as_the_voice_assistants(tmp_path):
    db = tmp_path / "index.sqlite"
    SessionIndexer(db_path=db).index_archive("web:a", _rows())
    rows = SessionIndexDeltaSource(str(db)).read_since(0, 50)
    brief = next(r for r in rows if r.content == BRIEF)
    assert brief.origin == "voice"
    line = _render_line(brief)
    assert not line.startswith("OWNER") and line.startswith("VOICE ASSISTANT")
    owner = next(r for r in rows if r.content.startswith("masa"))
    assert _render_line(owner).startswith("OWNER")


def test_a_pass_never_takes_a_voice_request_as_evidence(tmp_path):
    import asyncio

    from flowly.memory.dreamer import MemoryDreamerService
    from flowly.memory.extractor import SubagentExtractor
    from flowly.memory.governance import GovernanceStore
    from tests.test_memory_owner_evidence import _Chunk, _Provider

    db = tmp_path / "index.sqlite"
    SessionIndexer(db_path=db).index_archive("web:a", _rows())
    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    proposal = ('[{"text": "Reklamda GTA tarzı bir geçiş istiyor", "kind": "project", '
                '"normalized_key": "project:ad", "owner_quote": "reklam sahnesi için en iyi bağlantıyı öner", '
                '"stated": "standing", "durability": "lasting", "tier": "log", "scope": "owner", '
                '"privacy_level": "normal"}]')

    class _Says(_Provider):
        async def chat_stream(self, messages, **kwargs):
            yield _Chunk(proposal)

    async def main():
        ex = SubagentExtractor(provider=_Says(proposal), model="m", loop=asyncio.get_running_loop())
        svc = MemoryDreamerService(gov, SessionIndexDeltaSource(str(db)), ex, calibrate=True,
                                   injection_check=lambda t: False)
        return await asyncio.to_thread(svc.run, max_messages=50)

    result = asyncio.run(main())
    assert result.activated == 0 and result.needs_review == 0
    gov.close()


def test_the_agents_own_save_never_stands_on_a_voice_request():
    class _S:
        messages = [{"role": "user", "content": BRIEF, "origin": "voice"},
                    {"role": "user", "content": "cevapları kısa yaz"}]

    pending = {"role": "user", "content": "başka bir sesli not", "origin": "voice"}
    texts = [m.text for m in session_owner_messages(_S(), pending)]
    assert texts == ["cevapları kısa yaz"]
