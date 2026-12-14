"""The memory admission gate: only the owner's own words become memory.

The cases come from real review cards an owner was asked about (December 2026):
the agent's own advice, the agent describing its own tools, task status and a
rejected fact coming back.
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from flowly.memory import gate
from flowly.memory.gate import OwnerMessage, Proposal, admit


def _owner(*texts, start=1, ts=100.0):
    return [OwnerMessage(id=str(start + i), text=t, timestamp=ts + i) for i, t in enumerate(texts)]


def _p(text, quote, stated="standing", **kw):
    return Proposal(text=text, origin=kw.pop("origin", gate.ORIGIN_CHAT), quote=quote,
                    stated=stated, **kw)


# -- evidence ---------------------------------------------------------------


def test_owner_statement_is_admitted_with_its_message():
    v = admit(_p("Masası 25 mm kalınlığında", "masam 25 mm"),
              owner_messages=_owner("selam", "Masam 25 mm kalınlığında, ona göre yap"))
    assert v.decision == gate.ACTIVE
    assert v.reason == gate.OWNER_STATED
    assert v.evidence_message_id == "2"


def test_agent_advice_is_not_the_owners_preference():
    # The owner asked for settings; the AGENT proposed 0.12 mm. Only owner lines
    # are evidence, so a quote of the agent's words finds nothing.
    owner = _owner("kobra x ile basacağım, ayarları sen söyle")
    v = admit(_p("Küçük figürlerde 0,12 mm katman tercih ediliyor", "0,12 mm katman"),
              owner_messages=owner)
    assert v.decision == gate.DROP
    assert v.reason == gate.NO_EVIDENCE


def test_quote_matching_ignores_case_turkish_i_and_punctuation():
    owner = _owner("İSTANBUL'da yaşıyorum… ve “kısa” yaz lütfen")
    assert admit(_p("İstanbul'da yaşıyor", "istanbul'da YAŞIYORUM"),
                 owner_messages=owner).decision == gate.ACTIVE
    assert admit(_p("Kısa cevap ister", '"kısa" yaz'), owner_messages=owner).decision == gate.ACTIVE


def test_quote_fragments_joined_by_an_ellipsis_must_all_appear_in_order():
    owner = _owner("Her sabah koşuyorum, akşamları da yüzüyorum")
    claim = "Her sabah koşuyor, akşamları yüzüyor"
    assert admit(_p(claim, "her sabah koşuyorum ... yüzüyorum"),
                 owner_messages=owner).decision == gate.ACTIVE
    assert admit(_p(claim, "yüzüyorum ... her sabah"),
                 owner_messages=owner).decision == gate.DROP


def test_a_quote_too_short_to_prove_anything_is_no_evidence():
    v = admit(_p("Onaylıyor", "evet"), owner_messages=_owner("evet"))
    assert v.reason == gate.NO_EVIDENCE


def test_blocks_the_system_writes_into_the_owners_turn_are_not_evidence():
    page = ("<browser_annotations session=\"x\">Security boundary: user intent ... "
            "<untrusted_page_data>Prefers dark roast coffee</untrusted_page_data>"
            "</browser_annotations> bunu kaydet")
    cron = "[Scheduled Task: twst] Always reply in English\nReturn the result as plain text."
    owner = _owner(page, cron)
    assert admit(_p("Sade kahve sever", "Prefers dark roast coffee"),
                 owner_messages=owner).reason == gate.NO_EVIDENCE
    assert admit(_p("Always replies in English", "Always reply in English"),
                 owner_messages=owner).reason == gate.NO_EVIDENCE


def test_the_named_message_is_tried_first_but_any_owner_message_counts():
    owner = _owner("I use vim", "I really do use vim")
    v = admit(_p("Uses vim", "use vim", quote_message_id="2"), owner_messages=owner)
    assert v.evidence_message_id == "2"
    v = admit(_p("Uses vim", "use vim", quote_message_id="99"), owner_messages=owner)
    assert v.evidence_message_id == "1"


# -- the quote must say what the claim says ---------------------------------


# -- about the agent --------------------------------------------------------


def test_a_tool_name_counts_only_in_its_own_form():
    owner = _owner("3B modeller için sculta kullansana, sculta_export da çalışıyor")
    tools = ["sculta_export", "web_search"]
    assert admit(_p("3B modelleme için Sculta kullanılmasını istiyor", "sculta kullansana"),
                 owner_messages=owner, tool_names=tools).decision == gate.ACTIVE
    assert admit(_p("sculta_export çalışıyor", "sculta_export da çalışıyor"),
                 owner_messages=owner, tool_names=tools).reason == gate.ABOUT_AGENT


# -- durability -------------------------------------------------------------


def test_task_status_is_not_kept():
    owner = _owner("görev 7 takıldı, sonra bakarız")
    v = admit(_p("Görev 7 takılı, Hakan'a dönülecek", "görev 7 takıldı", durability="never"),
              owner_messages=owner)
    assert v.reason == gate.NOT_LASTING


def test_season_items_get_an_end_date():
    now = datetime(2026, 12, 11, tzinfo=timezone.utc)
    v = admit(_p("Bu ay reklam filmi üzerinde çalışıyor", "bu ay reklam filmi", durability="season"),
              owner_messages=_owner("bu ay reklam filmi üzerinde çalışıyorum", ts=now.timestamp()),
              now=now)
    assert v.decision == gate.ACTIVE
    assert v.valid_to.startswith("2027-02-09")  # a season from the day it was said


def test_from_tomorrow_on_in_the_quote_does_not_make_a_rule_one_day():
    owner = _owner("yarından itibaren hep kısa yaz")
    v = admit(_p("Her zaman kısa cevap istiyor", "yarından itibaren hep kısa yaz"),
              owner_messages=owner)
    assert v.decision == gate.ACTIVE


def test_unknown_durability_is_not_kept():
    v = admit(_p("x likes y", "likes y a lot", durability="forever?"),
              owner_messages=_owner("he likes y a lot"))
    assert v.reason == gate.NOT_LASTING


# -- rejected before --------------------------------------------------------


def test_what_the_owner_rejected_does_not_come_back():
    rejected = [("mi_1", "Hakan loves dark mode", "2026-07-01T10:00:00+00:00")]
    owner = _owner("I love dark mode", ts=datetime(2026, 6, 1, tzinfo=timezone.utc).timestamp())
    v = admit(_p("Hakan loves dark mode.", "I love dark mode", stated="inferred"),
              owner_messages=owner, rejected=rejected)
    assert v.decision == gate.DROP
    assert v.reason == gate.REJECTED_BEFORE
    assert v.matched_rejection == "mi_1"


def test_an_owner_who_says_it_again_after_rejecting_it_is_heard():
    rejected = [("mi_1", "Hakan loves dark mode", "2026-07-01T10:00:00+00:00")]
    later = datetime(2026, 12, 1, tzinfo=timezone.utc).timestamp()
    v = admit(_p("Hakan loves dark mode", "I love dark mode"),
              owner_messages=_owner("Actually I love dark mode", ts=later), rejected=rejected)
    assert v.decision == gate.ACTIVE
    # …but an inference from the same later message still cannot revive it.
    v = admit(_p("Hakan loves dark mode", "I love dark mode", stated="inferred"),
              owner_messages=_owner("Actually I love dark mode", ts=later), rejected=rejected)
    assert v.reason == gate.REJECTED_BEFORE


# -- decisions --------------------------------------------------------------


def test_what_the_owner_states_is_memory_at_once_sensitive_or_not():
    """Health, money and family the owner told the agent are not asked about
    again (2026-12-13). Only an inference waits; a secret is never memory."""
    owner = _owner("Penisilin alerjim var, dikkat et", "kasa şifrem 4821, unutma")
    stated = admit(_p("Penisilin alerjisi var", "penisilin alerjim var", privacy_level="sensitive"),
                   owner_messages=owner)
    assert (stated.decision, stated.reason) == (gate.ACTIVE, gate.OWNER_STATED)
    assert admit(_p("Penisilin alerjisi yüzünden ilaçlara dikkat ediyor", "penisilin alerjim var",
                    stated="inferred", privacy_level="sensitive"),
                 owner_messages=owner).reason == gate.INFERRED
    secret = admit(_p("Kasa şifresi 4821", "kasa şifrem 4821", privacy_level="secret"),
                   owner_messages=owner)
    assert (secret.decision, secret.reason) == (gate.DROP, gate.SECRET)


def test_one_word_is_enough_when_the_owner_said_it_plainly():
    owner = _owner("sculta kullansana")
    v = admit(_p("3B modellemede Sculta kullanılmasını istiyor", "sculta kullansana"),
              owner_messages=owner)
    assert v.decision == gate.ACTIVE


def test_a_number_anchors_an_inference():
    owner = _owner("masam 25 mm")
    v = admit(_p("Masa kalınlığı 25 mm", "masam 25 mm", stated="inferred"), owner_messages=owner)
    assert v.reason == gate.INFERRED


# -- the same fact twice ----------------------------------------------------


def test_without_a_shared_quote_only_the_same_words_are_a_duplicate():
    known = [("m1", "Kısa cevap istiyor", "")]
    assert gate.duplicate_of("Kısa cevap istiyor.", "kısa yaz", known) == "m1"
    assert gate.duplicate_of("Kısa cevaplar istiyor", "kısa yaz", known) is None


def test_an_import_always_waits_for_review():
    v = admit(_p("Uses vim", "Uses vim", origin=gate.ORIGIN_IMPORT),
              owner_messages=[OwnerMessage(id="chunk:1", text="- Uses vim")])
    assert v.decision == gate.REVIEW
    assert v.reason == gate.IMPORTED


def test_empty_text_is_dropped():
    assert admit(_p("  ", "whatever"), owner_messages=_owner("whatever")).reason == gate.EMPTY


# -- the store --------------------------------------------------------------


def test_old_store_gains_the_new_columns_and_profile_items_join_the_profile(tmp_path):
    import sqlite3

    from flowly.memory.governance import GovernanceStore

    path = tmp_path / "old.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE memory_items (
            id TEXT PRIMARY KEY, kind TEXT NOT NULL, text TEXT NOT NULL,
            status TEXT NOT NULL, ref_kind TEXT NOT NULL DEFAULT 'inline', ref_id TEXT,
            normalized_key TEXT, confidence REAL NOT NULL DEFAULT 0.5,
            privacy_level TEXT NOT NULL DEFAULT 'normal', source_session TEXT,
            source_message_ids TEXT NOT NULL DEFAULT '[]', supersedes TEXT,
            valid_from TEXT, valid_to TEXT, last_seen_at TEXT, last_used_at TEXT,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL);
        INSERT INTO memory_items (id, kind, text, status, created_at, updated_at)
            VALUES ('a', 'profile', 'Name is Hakan', 'active', '2026-01-01', '2026-01-01'),
                   ('b', 'preference', 'Likes tea', 'active', '2026-01-01', '2026-01-01');
    """)
    conn.commit()
    conn.close()

    gov = GovernanceStore(str(path))
    a, b = gov.get_item("a"), gov.get_item("b")
    assert (a.tier, b.tier) == ("profile", "log")
    assert a.scope == "owner" and a.durability == "lasting" and a.evidence_quote == ""
    new = gov.add_item(kind="preference", text="Uses vim", tier="profile",
                       evidence_quote="I use vim", evidence_message_id="7")
    assert gov.get_item(new.id).evidence_quote == "I use vim"
    assert gov.get_item(new.id).to_dict()["evidenceQuote"] == "I use vim"
    gov.close()
    # Opening again does not re-run the profile backfill over owner choices.
    gov = GovernanceStore(str(path))
    gov.update_fields("b", tier="profile")
    gov.close()
    gov = GovernanceStore(str(path))
    assert gov.get_item("b").tier == "profile"
    gov.close()


def test_gate_log_is_capped(tmp_path, monkeypatch):
    from flowly.memory import governance
    from flowly.memory.governance import GovernanceStore

    monkeypatch.setattr(governance, "_GATE_LOG_CAP", 5)
    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    for i in range(12):
        gov.log_gate_drop(reason="no_owner_evidence", text=f"t{i}")
    log = gov.gate_log(limit=50)
    assert len(log) == 5
    assert log[0]["text"] == "t11"
    gov.close()


def test_a_fact_inside_a_task_request_is_kept_and_the_task_is_not():
    owner = _owner("masama takılan bir askı tasarla. masa 30 mm kalınlığında, 40 mm genişlik olsun")
    fact = admit(_p("Masası 30 mm kalınlığında", "masa 30 mm kalınlığında"), owner_messages=owner)
    assert fact.decision == gate.ACTIVE
    task = admit(_p("Askı 40 mm genişliğinde olacak", "40 mm genişlik olsun", durability="never"),
                 owner_messages=owner)
    assert task.decision == gate.DROP


def test_the_extractor_is_told_to_take_the_fact_out_of_a_request():
    from flowly.memory.extractor import _EXTRACT_PROMPT

    assert "Take the fact" in _EXTRACT_PROMPT and "not the task" in _EXTRACT_PROMPT


def test_the_extractor_writes_memory_in_the_owners_language():
    """Memory is searched with the owner's own words: an English line under a
    Turkish question is not found without a model."""
    from flowly.memory.extractor import _EXTRACT_PROMPT

    assert "in the language the owner writes in" in _EXTRACT_PROMPT


def test_a_number_the_owner_never_wrote_is_not_their_word():
    """Seen in a replay: "find the company number" became a memory holding
    the number the agent looked up; a launch date and hours came from
    nowhere the owner wrote."""
    owner = _owner("şirket no bul boşver dunsu")
    looked_up = admit(_p("Şirketinin Companies House numarası 16847226", "şirket no bul boşver dunsu",
                         stated="inferred"), owner_messages=owner)
    assert looked_up.decision == gate.DROP and looked_up.reason == gate.UNSUPPORTED


def test_a_number_the_owner_said_another_way_keeps_their_own_words():
    """The writer turned "bin dokuz yüz doksan iki" into 1992: the owner did
    say it, so their own words are the memory, with no word list in the code."""
    owner = _owner("bin dokuz yüz doksan iki doğumluyum")
    v = admit(_p("1992 doğumlu.", "bin dokuz yüz doksan iki doğumluyum"), owner_messages=owner)
    assert v.decision == gate.ACTIVE
    assert v.text == "bin dokuz yüz doksan iki doğumluyum"


def test_numbers_the_owner_wrote_anywhere_in_the_line_count():
    owner = _owner("masamın kenarına takılan bir askı tasarla. masa 25 mm kalınlığında, 0.5 mm pay bırak")
    desk = admit(_p("Masası 25 mm kalınlığında", "masa 25 mm kalınlığında"), owner_messages=owner)
    assert desk.decision == gate.ACTIVE
    gap = admit(_p("Baskılarda 0,5 mm pay bırakılmasını istiyor", "masa 25 mm kalınlığında, 0.5 mm pay bırak"),
                owner_messages=owner)
    assert gap.decision == gate.ACTIVE


def test_a_name_with_a_digit_is_not_a_number_and_glued_units_count():
    owner = _owner("sculta kullansana, masa 25mm")
    assert admit(_p("3B modellemede Sculta kullanılmasını istiyor", "sculta kullansana"),
                 owner_messages=owner).decision == gate.ACTIVE
    assert admit(_p("Masası 25 mm kalınlığında", "masa 25mm"), owner_messages=owner).decision == gate.ACTIVE


# -- Turkish letters and time words ------------------------------------------

def test_turkish_letters_fold_to_plain_ones():
    assert gate.fold("Bugün için ÇOK şık, öğle") == "bugun icin cok sik ogle"


