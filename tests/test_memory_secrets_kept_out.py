"""A secret never rests in memory through the side doors.

The extractor is told to keep a password's value out of a memory's text, but
the owner's own line was stored as the memory's quote and shown on a review
card ("You said: my wifi password is …"), and turned-away candidates were
logged word for word. Keys and tokens of a known shape are hidden in every
memory text, quote and log line; a secret memory keeps no quote at all."""
from __future__ import annotations

from flowly.memory.governance import GovernanceStore

KEY = "sk-" + "a1B2c3D4e5F6g7H8i9J0kLmN"


def test_a_secret_memory_keeps_no_quote(tmp_path):
    gov = GovernanceStore(tmp_path / "gov.sqlite3")
    item = gov.add_item(kind="fact", text="Has a wifi password (value not kept).", status="needs_review",
                        privacy_level="secret", evidence_quote="wifi şifrem kedi1234")
    assert gov.get_item(item.id).evidence_quote == ""
    assert "kedi1234" not in str(gov.get_item(item.id).to_dict())


def test_a_memory_turned_secret_later_drops_its_quote(tmp_path):
    gov = GovernanceStore(tmp_path / "gov.sqlite3")
    item = gov.add_item(kind="fact", text="Has a wifi password.", status="needs_review",
                        evidence_quote="wifi şifrem kedi1234")
    gov.update_fields(item.id, privacy_level="secret")
    assert gov.get_item(item.id).evidence_quote == ""


def test_keys_are_hidden_in_text_and_quote(tmp_path):
    gov = GovernanceStore(tmp_path / "gov.sqlite3")
    item = gov.add_item(kind="fact", text=f"Uses the key {KEY} for the shop.", status="active",
                        evidence_quote=f"anahtarım {KEY}")
    stored = gov.get_item(item.id)
    assert KEY not in stored.text and KEY not in stored.evidence_quote
    assert "[redacted]" in stored.text


def test_a_turned_away_secret_is_logged_without_its_words(tmp_path):
    gov = GovernanceStore(tmp_path / "gov.sqlite3")
    gov.log_gate_drop(reason="no_owner_evidence", text="Wifi password is kedi1234",
                      quote="wifi şifrem kedi1234", privacy_level="secret")
    gov.log_gate_drop(reason="no_owner_evidence", text=f"Key {KEY}", quote=KEY)
    logged = str(gov.gate_log())
    assert "kedi1234" not in logged and KEY not in logged


def test_an_older_store_loses_the_quotes_of_its_secret_memories(tmp_path):
    path = tmp_path / "gov.sqlite3"
    gov = GovernanceStore(path)
    item = gov.add_item(kind="fact", text="Has a wifi password.", status="needs_review", privacy_level="secret")
    gov._conn.execute("UPDATE memory_items SET evidence_quote='wifi şifrem kedi1234' WHERE id=?", (item.id,))
    gov._conn.commit()
    gov.close()

    gov = GovernanceStore(path)
    assert gov.get_item(item.id).evidence_quote == ""
