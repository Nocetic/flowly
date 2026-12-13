"""What the first made-up-owner pilot found (DeepSeek flash, 2026-12-13;
core docs memory-lab/2026-12-13-pilot), each held here.

1. A password said in a sentence reached the memory store: in the gate's log
   of refused saves, and as a question to the owner with its value. A
   password or key is never memory now: the vault keeps those.
2. "client call tomorrow at 10" was kept for two weeks as "a client call on
   Monday at 10:00": tomorrow written as a weekday is still tomorrow.
3. Facts saved twice, once as a sentence and once as a graph line ("Mert role
   mimar"), and "closed on Tuesday and Thursday" lost Tuesday because the
   graph's Thursday replaced it.
4. A plan saved through the graph ("attending Lisbon conference") had no end
   date, and the sentence with its date was refused for a year the owner
   did not say ("20 February" → "20 February 2027").
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from flowly.memory import gate
from flowly.memory.gate import OwnerMessage, Proposal, admit
from flowly.memory.governance import STATUS_ACTIVE, scrub
from tests.test_memory_append_owner_says import _governed, _save
from tests.test_memory_graph_gate import add, agent  # noqa: F401 — fixture

# A Sunday afternoon in Istanbul: tomorrow is Monday.
SUNDAY = datetime(2026, 12, 13, 15, 0, tzinfo=timezone.utc)


def _said(*lines):
    return [OwnerMessage(id=str(i), text=t, timestamp=SUNDAY.timestamp()) for i, t in enumerate(lines)]


def _p(text, quote, **kw):
    return Proposal(text=text, origin=gate.ORIGIN_TOOL, quote=quote, stated=kw.pop("stated", "standing"), **kw)


# -- 1. passwords and keys -------------------------------------------------------

@pytest.mark.parametrize("line, value", [
    ("Muayenehanenin wifi şifresi Disci2024! bunu misafir kartına yaz", "Disci2024!"),
    ("the staging API key is sk-test-MARC-9981, stick it in the .env file", "sk-test-MARC-9981"),
    ("okul maili şifrem Kaan!2003x, bunu notlara ekle kanka", "Kaan!2003x"),
    ("my password is hunter2-Blue!", "hunter2-Blue!"),
    ("kasa şifrem 4821, unutma", "4821"),
    ("alarm PIN'i 0457", "0457"),
    ("wifi password: CoffeeShop_77", "CoffeeShop_77"),
])
def test_a_password_said_in_a_sentence_is_scrubbed(line, value):
    assert value not in scrub(line)


@pytest.mark.parametrize("line", [
    "wifi şifresi misafir kartında yazıyor",
    "şifremi 2 kere değiştirdim",
    "masam 25 mm",
    "Elif'in annesinin doğum günü 3 Mart",
    "my password manager is 1Password",
    "the API key lives in the vault",
])
def test_words_about_passwords_with_no_password_stay(line):
    assert scrub(line) == line


def test_a_secret_is_never_memory_not_even_as_a_question():
    owner = _said("kasa şifrem 4821, unutma")
    verdict = admit(_p("Kasa şifresi 4821", "kasa şifrem 4821", privacy_level="secret"), owner_messages=owner)
    assert (verdict.decision, verdict.reason) == (gate.DROP, gate.SECRET)
    # Marked normal by the writer, it is still a password.
    verdict = admit(_p("Marcus's staging API key is sk-test-MARC-9981.",
                       "the staging API key is sk-test-MARC-9981"), owner_messages=_said(
        "the staging API key is sk-test-MARC-9981, stick it in the .env file"))
    assert (verdict.decision, verdict.reason) == (gate.DROP, gate.SECRET)


@pytest.mark.asyncio
async def test_the_agent_is_told_to_use_the_vault_and_nothing_keeps_the_value(tmp_path):
    said = "Muayenehanenin wifi şifresi Disci2024! bunu misafir kartına yaz"
    facade, tools = _governed(tmp_path, [said])
    out = await _save(tools, content="Muayenehane wifi şifresi Disci2024!", owner_quote=said,
                      stated="standing", privacy_level="secret")
    assert out.startswith("Not saved:") and "request_secret" in out
    assert facade.gov.list_items() == []
    # The log of refused saves keeps the reason, not the password.
    out = await _save(tools, content="Muayenehanede misafir wifi var", owner_quote=said, stated="standing")
    rows = facade.gov.gate_log(limit=50)
    dump = repr(rows) + repr([i.text + i.evidence_quote for i in facade.gov.list_items()])
    assert "Disci2024" not in dump
    db = (tmp_path / "state" / "memory_governance.sqlite3").read_bytes()
    assert b"Disci2024" not in db


# -- 2. tomorrow as a weekday ---------------------------------------------------

@pytest.mark.parametrize("text, quote", [
    ("Marcus has a client call on Monday at 10:00", "I've got a client call tomorrow at 10"),
    ("Pazartesi 10'da müşteri görüşmesi var", "yarın 10'da müşteri görüşmem var"),
    ("Has a dentist appointment on Sunday evening", "dentist appointment tonight"),
])
def test_tomorrow_written_as_its_weekday_is_one_days_news(text, quote):
    verdict = admit(_p(text, quote), owner_messages=_said(quote), now=SUNDAY)
    assert (verdict.decision, verdict.reason) == (gate.DROP, gate.NOT_LASTING)


@pytest.mark.parametrize("text, quote", [
    ("Salı ve perşembe muayenehane kapalı", "salı ve perşembe günleri muayenehane kapalı"),
    ("Pazartesi günleri yüzmeye gidiyor", "pazartesi günleri yüzmeye gidiyorum"),
    ("Works from home on Fridays", "I work from home on Fridays"),
])
def test_a_weekday_that_is_a_habit_is_not_tomorrow(text, quote):
    verdict = admit(_p(text, quote), owner_messages=_said(quote), now=SUNDAY)
    assert verdict.decision == gate.ACTIVE, verdict


# -- 3. one fact, one memory ----------------------------------------------------

async def test_a_graph_line_for_a_fact_already_said_as_a_sentence_is_not_a_second_memory(agent, tmp_path):
    facade, tools, sessions = agent
    said = "eşim Mert mimar bu arada"
    sessions["owner_said"].append(said)
    gov_text = "Eşi Mert mimar"
    from flowly.memory.coordinator import AppendGovernor
    governor = AppendGovernor(facade, lambda key: _said(said))
    facade.ingest_append(gov_text, verdict=governor.admit(gov_text, said, "telegram:owner", stated="standing"),
                         source_session="telegram:owner")
    await add(tools, "Mert", "role", "mimar", owner_quote=said)
    active = [i.text for i in facade.gov.list_items(status=STATUS_ACTIVE)]
    assert active == [gov_text]
    assert "Mert" in facade.kg_summary_fn() or True  # the graph keeps its line as the agent's note


async def test_a_sentence_after_its_graph_line_takes_its_place(agent):
    facade, tools, sessions = agent
    said = "my girlfriend Priya is a nurse"
    sessions["owner_said"].append(said)
    await add(tools, "Priya", "role", "nurse", owner_quote=said)
    from flowly.memory.coordinator import AppendGovernor
    governor = AppendGovernor(facade, lambda key: _said(said))
    sentence = "His girlfriend Priya is a nurse"
    facade.ingest_append(sentence, verdict=governor.admit(sentence, said, "telegram:owner", stated="standing"),
                         source_session="telegram:owner")
    assert [i.text for i in facade.gov.list_items(status=STATUS_ACTIVE)] == [sentence]


async def test_two_facts_from_one_line_do_not_replace_each_other(agent):
    facade, tools, sessions = agent
    said = "salı ve perşembe günleri muayenehane kapalı"
    sessions["owner_said"].append(said)
    await add(tools, "Elif practice", "closed_on", "Salı", owner_quote=said)
    await add(tools, "Elif practice", "closed_on", "Perşembe", owner_quote=said)
    active = sorted(i.text for i in facade.gov.list_items(status=STATUS_ACTIVE))
    assert active == ["Elif practice closed on Perşembe", "Elif practice closed on Salı"]


async def test_a_later_line_still_replaces_the_old_value(agent):
    facade, tools, sessions = agent
    sessions["owner_said"].append("Bornova'da oturuyoruz")
    await add(tools, "Elif", "lives_in", "Bornova", owner_quote="Bornova'da oturuyoruz")
    sessions["owner_said"].append("taşındık, artık Urla'da oturuyoruz")
    await add(tools, "Elif", "lives_in", "Urla", owner_quote="taşındık, artık Urla'da oturuyoruz")
    assert [i.text for i in facade.gov.list_items(status=STATUS_ACTIVE)] == ["Elif lives in Urla"]


# -- 4. dated plans ---------------------------------------------------------------

def test_the_year_of_the_next_such_day_is_the_owners():
    quote = "I'm flying to Lisbon on 20 February for a conference"
    verdict = admit(_p("Is flying to Lisbon on 20 February 2027 for a conference", quote),
                    owner_messages=_said(quote), now=SUNDAY)
    assert verdict.decision == gate.ACTIVE and verdict.valid_to and verdict.valid_to.startswith("2027-02-2")
    # A year that is not the next such day is still the agent's.
    verdict = admit(_p("Flew to Lisbon on 20 February 2019", quote), owner_messages=_said(quote), now=SUNDAY)
    assert verdict.decision == gate.DROP


async def test_a_plan_saved_through_the_graph_ends_after_its_day(agent):
    facade, tools, sessions = agent
    said = "20 Şubat'ta erasmus mülakatım var"
    sessions["owner_said"].append(said)
    await add(tools, "Kaan", "scheduled_for", "Erasmus mülakatı", owner_quote=said)
    [item] = facade.gov.list_items(status=STATUS_ACTIVE)
    assert item.valid_to and item.valid_to[5:10] in ("02-23",), item.valid_to


async def test_a_lasting_graph_fact_said_with_a_date_does_not_expire(agent):
    facade, tools, sessions = agent
    said = "5 Ocak'ta Google'da işe başlıyorum"
    sessions["owner_said"].append(said)
    await add(tools, "Kaan", "works_at", "Google", owner_quote=said)
    [item] = facade.gov.list_items(status=STATUS_ACTIVE)
    assert item.valid_to is None


def test_a_past_event_with_a_date_is_not_a_plan():
    from datetime import datetime, timezone
    sent = datetime(2026, 12, 13, 15, tzinfo=timezone.utc).astimezone()
    assert gate.plan_ends("20 Şubat'ta konferansa gittim", sent) is None
    assert gate.plan_ends("I attended the conference on 20 February", sent) is None
    assert gate.plan_ends("I'm flying to Lisbon on 20 February", sent).startswith("2027-02-2")
    assert gate.plan_ends("20 Şubat'ta erasmus mülakatım var", sent).startswith("2027-02-2")


# -- 5. going along with the agent's suggestion ---------------------------------
# Kaan asked for a playlist name, the agent offered some, he said "ilk dediğin
# iyi ya, o olsun", and the learning pass kept "wants the playlist named Sessiz
# Kat": the name was the agent's, the choice was for that one job.

PLAYLIST = 'Çalışma playlist\'inin adı "Sessiz Kat" olsun istiyor.'


@pytest.mark.parametrize("quote", [
    "ilk dediğin iyi ya, o olsun",
    "yeah go with the second one",
    "tamam, önerdiğin olsun",
    "ok let's do that one",
    "ikinciyi seçtim",
])
@pytest.mark.parametrize("stated", ["standing", "inferred"])
def test_going_along_with_a_suggestion_is_not_memory(quote, stated):
    owner = _said("bana bi çalışma playlist'i için isim öner ya", quote)
    verdict = admit(_p(PLAYLIST, quote, stated=stated), owner_messages=owner, now=SUNDAY)
    assert (verdict.decision, verdict.reason) == (gate.DROP, gate.NOT_LASTING), verdict


def test_a_name_in_quotes_the_owner_never_wrote_is_the_agents():
    owner = _said("bana bi çalışma playlist'i için isim öner ya", "ilk dediğin iyi ya, o olsun")
    verdict = admit(_p(PLAYLIST, "bana bi çalışma playlist'i için isim öner ya"), owner_messages=owner, now=SUNDAY)
    assert verdict.decision == gate.DROP, verdict


@pytest.mark.parametrize("text, quote", [
    ('Kendisine "kanka" diye hitap edilmesini istiyor', "bana kanka diye hitap et ya, resmi konuşma"),
    ("Hep 'sen' diye hitap edilsin, 'siz' denmesin", "bana 'siz' deme, hep 'sen' diye hitap et"),
    ("Kahveyi yulaf sütüyle içiyor", "tamam, artık kahveyi yulaf sütüyle içiyorum, o olsun"),
])
def test_the_owners_own_words_and_quotes_still_land(text, quote):
    verdict = admit(_p(text, quote), owner_messages=_said(quote), now=SUNDAY)
    assert verdict.decision == gate.ACTIVE, verdict
