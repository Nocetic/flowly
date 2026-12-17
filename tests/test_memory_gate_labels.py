"""The gate holds the writer to its own reading, and checks only what needs no
language: the owner's words, the owner's numbers, secrets, the agent's own tool
names, what the owner turned down, and dates.

Whether a line is about the owner, the agent or the task, whether it is one
day's news, and whether the owner only went along with the agent are the
writer's labels (a model, in the owner's language). The measurement set
(tests/memory_label_cases.py) checks a real model sets them right.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flowly.memory import gate
from flowly.memory.gate import OwnerMessage, Proposal, admit

SENT = datetime(2026, 12, 13, 12, 0, tzinfo=timezone.utc)


def _admit(text, quote, line=None, **labels):
    owner = [OwnerMessage(id="1", text=line or quote, timestamp=SENT.timestamp())]
    labels.setdefault("stated", gate.STATED)
    rejected = labels.pop("rejected", ())
    tools = labels.pop("tools", ())
    now = labels.pop("now", SENT)
    return admit(Proposal(text=text, origin=gate.ORIGIN_CHAT, quote=quote, **labels),
                 owner_messages=owner, rejected=rejected, tool_names=tools, now=now)


def test_a_plain_statement_about_the_owner_is_memory_at_once():
    v = _admit("Kahveyi sütsüz içer.", "kahveyi sütsüz içerim")
    assert (v.decision, v.reason) == (gate.ACTIVE, gate.OWNER_STATED)


def test_what_the_writer_concluded_waits_for_the_owner():
    v = _admit("Kahveyi sütsüz içer.", "kahveyi sütsüz içerim", stated="inferred")
    assert (v.decision, v.reason) == (gate.REVIEW, gate.INFERRED)


@pytest.mark.parametrize("labels,reason", [
    ({"about": "agent"}, gate.ABOUT_AGENT),
    ({"about": "task"}, gate.WORK_DETAIL),
    ({"from_agent": True}, gate.FROM_AGENT),
    ({"durability": "day"}, gate.NOT_LASTING),
    ({"durability": "never"}, gate.NOT_LASTING),
    ({"durability": "someday"}, gate.NOT_LASTING),
])
def test_the_writers_own_reading_keeps_it_out(labels, reason):
    v = _admit("Gmail erişimi bozuk.", "gmail erişimi bozuk", **labels)
    assert (v.decision, v.reason) == (gate.DROP, reason)


def test_missing_labels_read_as_a_lasting_fact_about_the_owner():
    v = admit(Proposal(text="Solak.", origin=gate.ORIGIN_TOOL, quote="ben solağım", stated=gate.STATED),
              owner_messages=[OwnerMessage(id="1", text="ben solağım", timestamp=SENT.timestamp())], now=SENT)
    assert v.decision == gate.ACTIVE and v.valid_to is None


def test_a_note_naming_one_of_the_agents_tools_is_about_the_agent_whatever_its_label():
    v = _admit("Dosyalar send_file ile gönderilmeli.", "send_file ile gönder", tools=["send_file"])
    assert v.reason == gate.ABOUT_AGENT
    # The owner naming a service the tool is named after is theirs.
    ok = _admit("Sculta kullanıyor.", "sculta kullanıyorum", tools=["sculta_export"])
    assert ok.decision == gate.ACTIVE


# -- dates ------------------------------------------------------------------


def test_a_plan_is_kept_until_a_few_days_after_its_day():
    v = _admit("20 Şubat'ta Berlin'e gidiyor.", "20 şubatta berline gidiyorum", valid_until="2027-02-20")
    assert v.decision == gate.ACTIVE
    assert datetime.fromisoformat(v.valid_to).date() == (datetime(2027, 2, 20) + gate.AFTER_PLAN).date()


@pytest.mark.parametrize("until", ["2026-12-13", "2026-12-14"])
def test_a_plan_for_today_or_tomorrow_is_that_days_news(until):
    v = _admit("Reklam çekimi var.", "yarın reklam çekeceğiz", valid_until=until)
    assert (v.decision, v.reason) == (gate.DROP, gate.NOT_LASTING)


def test_a_plan_already_over_is_not_kept():
    v = _admit("Berlin'e gidiyor.", "berline gidiyorum", valid_until="2026-12-20",
               now=SENT + timedelta(days=30))
    assert (v.decision, v.reason) == (gate.DROP, gate.NOT_LASTING)


def test_a_season_without_a_day_ends_after_a_season():
    v = _admit("Lansmana çalışıyor.", "şu sıralar lansmana çalışıyorum", durability="season")
    ends = datetime.fromisoformat(v.valid_to)
    assert v.decision == gate.ACTIVE and ends - SENT == timedelta(days=gate.SEASON_DAYS)


def test_an_end_date_that_does_not_parse_is_no_end_date():
    v = _admit("Solak.", "ben solağım", valid_until="soon")
    assert v.decision == gate.ACTIVE and v.valid_to is None


def test_the_plans_own_date_is_the_owners_number():
    """"20 Şubat" written as "20 February 2027": the year comes with the day
    the writer gave, not from nowhere."""
    v = _admit("20 Şubat 2027'de Berlin'e gidiyor.", "20 şubatta berline gidiyorum", valid_until="2027-02-20")
    assert v.decision == gate.ACTIVE


# -- what needs no language -------------------------------------------------


def test_a_password_is_never_memory_whatever_the_writer_said():
    assert _admit("Wifi: hunter2", "wifi hunter2", privacy_level="secret").reason == gate.SECRET
    key = "sk-" + "a" * 40
    assert _admit(f"API anahtarı {key}", f"anahtarım {key}").reason == gate.SECRET


def test_words_the_owner_never_wrote_are_no_evidence():
    assert _admit("Solak.", "ben solağım", line="merhaba").reason == gate.NO_EVIDENCE


def test_two_facts_from_one_line_stay_two_and_one_quote_is_one_memory():
    line_known = [("m1", "Masası 25 mm kalınlığında.", "masam 25 mm")]
    assert gate.duplicate_of("Yazıcısı Kobra X.", "yazıcım kobra x", line_known) is None
    assert gate.duplicate_of("Masa kalınlığı 25 mm.", "masam 25 mm", line_known) == "m1"


def test_a_different_number_is_not_the_claim_that_was_turned_down():
    rejected = [("r1", "Masası 25 mm kalınlığında.", "2026-12-01T10:00:00+00:00")]
    v = _admit("Masası 28 mm kalınlığında.", "masam 28 mm", stated="inferred", rejected=rejected)
    assert v.decision == gate.REVIEW
    again = _admit("Masası 25 mm kalınlığında.", "masam 25 mm", stated="inferred", rejected=rejected)
    assert again.reason == gate.REJECTED_BEFORE


def test_the_writer_chooses_the_layer():
    assert _admit("Kısa cevap ister.", "kısa yaz", tier="profile").tier == "profile"
    assert _admit("Kısa cevap ister.", "kısa yaz").tier == "log"
    assert gate.tier_for(kind="profile") == "profile"


def test_the_gate_knows_no_language():
    """No word list or language rule is left in the gate: every check above is
    a quote, a number, a date, a tool name or the writer's label."""
    import inspect
    import re

    # ``fold`` maps the dotted and dotless i of every casing to one letter:
    # Unicode casing, so a quote matches however it was typed.
    source = inspect.getsource(gate).replace(inspect.getsource(gate.fold), "")
    code = re.sub(r'(?s)""".*?"""|#[^\n]*', "", source)
    assert not re.search(r"[çğıöşüÇĞİÖŞÜ]", code)
    assert "frozenset(" not in code


def test_two_facts_from_one_line_are_not_one_memory():
    line = "cevapları kısa yaz, yazıcım kobra x"
    known = [("m1", "Cevapların kısa yazılmasını istiyor.", line)]
    assert gate.duplicate_of("Kısa cevap tercih ediyor.", line, known) == "m1"
    assert gate.duplicate_of("Kobra X yazıcısı var.", line, known) is None
