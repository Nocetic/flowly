"""The owner's word always lands: through the chat tool, the graph, a call and
the learner, a plain statement is memory at once and is never lost to its
form. (The rules themselves are held by tests/test_memory_bench.py.)"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flowly.memory import gate
from flowly.memory.cleanup import judge
from flowly.memory.dreamer import Candidate, MemoryDreamerService, MessageRow
from flowly.memory.governance import STATUS_ACTIVE, STATUS_CANDIDATE, STATUS_REJECTED
from tests.test_memory_append_owner_says import _governed, _save
from tests.test_memory_graph_gate import _status, add, agent  # noqa: F401 — fixture


def _texts(facade, status="active"):
    return [i.text for i in facade.gov.list_items(status=status)]


# -- the chat tool ------------------------------------------------------------

@pytest.mark.asyncio
async def test_a_memory_written_in_another_language_is_kept_in_the_owners_words(tmp_path):
    facade, tools = _governed(tmp_path, ["kahveyi sütsüz içerim"])
    out = await _save(tools, content="Drinks coffee without milk", owner_quote="kahveyi sütsüz içerim",
                      stated="standing")
    assert out.startswith('Remembered as: "kahveyi sütsüz içerim"')
    assert _texts(facade) == ["kahveyi sütsüz içerim"]


@pytest.mark.asyncio
async def test_a_number_in_words_and_a_clock_are_the_owners_numbers(tmp_path):
    facade, tools = _governed(tmp_path, ["iki çocuğum var", "akşam 8'den sonra beni rahatsız etme"])
    await _save(tools, content="2 çocuğu var", owner_quote="iki çocuğum var", stated="standing")
    await _save(tools, content="20:00'den sonra rahatsız edilmek istemiyor",
                owner_quote="akşam 8'den sonra beni rahatsız etme", stated="standing")
    assert sorted(_texts(facade)) == ["2 çocuğu var", "20:00'den sonra rahatsız edilmek istemiyor"]


@pytest.mark.asyncio
async def test_a_family_emoji_does_not_refuse_the_memory(tmp_path):
    said = "ailem 👨‍👩‍👧 için hafta sonları çalışmam, her zaman"
    facade, tools = _governed(tmp_path, [said])
    out = await _save(tools, content="Hafta sonları çalışmaz 👨‍👩‍👧", owner_quote=said, stated="standing")
    assert out.startswith("Remembered")
    [text] = _texts(facade)
    assert "‍" not in text and text.startswith("Hafta sonları çalışmaz")


@pytest.mark.asyncio
async def test_a_past_event_keeps_its_date_instead_of_today(tmp_path):
    facade, tools = _governed(tmp_path, ["bugün sigarayı bıraktım"])
    out = await _save(tools, content="Sigarayı bugün bıraktı", owner_quote="bugün sigarayı bıraktım",
                      stated="standing")
    today = datetime.now().astimezone().strftime("%Y-%m-%d")
    assert out.startswith("Remembered as:")
    assert _texts(facade) == [f"Sigarayı {today} günü bıraktı"]


@pytest.mark.asyncio
async def test_the_agent_is_told_how_to_write_a_day(tmp_path):
    _, tools = _governed(tmp_path, ["yarın reklam çekeceğiz"])
    out = await _save(tools, content="Yarın reklam çekimi var", owner_quote="yarın reklam çekeceğiz",
                      stated="standing")
    assert out.startswith("Not saved:") and "date" in out


# -- the graph ------------------------------------------------------------------

async def test_a_fact_the_owner_just_said_is_memory_without_the_agents_quote(agent):  # noqa: F811
    facade, tools, sessions = agent
    sessions["owner_said"].append("eşimin adı Ayşe Yılmaz, öğretmen")
    await add(tools, "Hakan", "married_to", "Ayşe Yılmaz")  # no owner_quote
    assert _status(facade, "Hakan married to Ayşe Yılmaz") == STATUS_ACTIVE
    [item] = [i for i in facade.gov.list_items() if i.text == "Hakan married to Ayşe Yılmaz"]
    assert item.evidence_quote == "eşimin adı Ayşe Yılmaz, öğretmen"


async def test_what_the_agent_looked_up_stays_its_working_note(agent):  # noqa: F811
    facade, tools, sessions = agent
    sessions["owner_said"].append("Acme'yi araştırır mısın")
    await add(tools, "Acme", "founded_in", "2019")           # the owner never gave the year
    await add(tools, "Hakan", "interested_in", "Acme")       # a request is not a statement
    assert _status(facade, "Acme founded in 2019") == STATUS_CANDIDATE
    assert _status(facade, "Hakan interested in Acme") == STATUS_CANDIDATE
    assert facade.review_queue() == []


async def test_a_fact_said_again_after_it_was_turned_down_comes_back(agent):  # noqa: F811
    facade, tools, sessions = agent
    sessions["owner_said"].append("Nocetic Limited'i ben kurdum")
    await add(tools, owner_quote="Nocetic Limited'i ben kurdum")
    [first] = [i for i in facade.gov.list_items() if i.text == "Hakan founded Nocetic Limited"]
    facade.reject(first.id)
    # The owner says it again, later than the rejection.
    later = (datetime.now(timezone.utc) + timedelta(minutes=5)).timestamp()
    governor_messages = [gate.OwnerMessage(id="9", text="Nocetic Limited'i ben kurdum, yanlış sildim",
                                           timestamp=later)]
    sessions["owner_said"].clear()
    from flowly.memory.coordinator import AppendGovernor, mirror_tool_write
    governor = AppendGovernor(facade, lambda key: governor_messages)
    mirror_tool_write(facade, "knowledge_graph",
                      {"action": "add", "subject": "Hakan", "predicate": "founded",
                       "object": "Nocetic Limited", "owner_quote": "Nocetic Limited'i ben kurdum"},
                      "Fact added (id: t_again)", source_session="telegram:owner", governor=governor)
    statuses = sorted(i.status for i in facade.gov.list_items() if i.text == "Hakan founded Nocetic Limited")
    assert statuses == [STATUS_ACTIVE, STATUS_REJECTED]


# -- a call ---------------------------------------------------------------------

def _voice(tmp_path):
    from flowly.memory.coordinator import AppendGovernor, open_memory_governance
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (tmp_path / "ws" / "memory").mkdir(parents=True, exist_ok=True)
    facade = open_memory_governance(state, tmp_path / "ws")
    return facade, AppendGovernor(facade, lambda key: [])


def test_a_season_said_in_a_call_ends_like_one_said_in_a_chat(tmp_path):
    facade, governor = _voice(tmp_path)
    assert governor.voice_note("Bu ay diyette").startswith("Remembered")
    [item] = facade.gov.list_items(status="active")
    assert item.valid_to and item.valid_to > datetime.now(timezone.utc).isoformat()
    assert governor.voice_note("Afiş tasarımı bitti ve müşteriye gönderildi").startswith("Not saved")


def test_a_corrected_number_is_not_what_was_turned_down(tmp_path):
    facade, governor = _voice(tmp_path)
    assert governor.voice_note("Masası 25 mm kalınlığında").startswith("Remembered")
    [wrong] = facade.gov.list_items(status="active")
    facade.reject(wrong.id)
    assert governor.voice_note("Masası 25 mm kalınlığında") == "Not saved: rejected_before."
    assert governor.voice_note("Masası 28 mm kalınlığında").startswith("Remembered")
    assert _texts(facade) == ["Masası 28 mm kalınlığında"]


# -- the learner ----------------------------------------------------------------

class _Delta:
    def __init__(self, rows):
        self.rows = rows

    def read_since(self, watermark, limit):
        return [r for r in self.rows if r.id > watermark][:limit]


class _Extractor:
    def __init__(self, candidates):
        self.candidates = candidates

    def extract(self, delta, *, known, profile):
        return self.candidates


def test_the_learner_keeps_the_words_the_gate_kept(tmp_path):
    facade, _ = _voice(tmp_path)
    rows = [MessageRow(id=1, session_key="web:a", role="user", content="I never eat pork",
                       timestamp=datetime.now(timezone.utc).timestamp())]
    cand = Candidate(kind="preference", text="Domuz eti yemez", normalized_key="pref:pork",
                     owner_quote="I never eat pork", owner_message_id="1", stated="standing")
    res = MemoryDreamerService(facade.gov, _Delta(rows), _Extractor([cand]),
                               injection_check=lambda t: False).run()
    assert (res.activated, res.dropped) == (1, 0)
    assert _texts(facade) == ["I never eat pork"]


# -- the one-time cleanup judges as the gate does ------------------------------------

def test_cleanup_leaves_a_stated_path_and_a_corrected_number():
    now = datetime.now(timezone.utc).isoformat()
    rows = [
        {"id": "a", "text": "Obsidian kasası ~/Documents/Kasa klasöründe", "owner_stated": True},
        {"id": "b", "text": "rapor.pdf ~/Desktop klasörüne kaydedildi", "owner_stated": False},
        {"id": "c", "text": "Masası 28 mm kalınlığında", "owner_stated": True},
        {"id": "d", "text": "Masası 25 mm kalınlığında", "owner_stated": True},
    ]
    found = {f["id"]: f for f in judge(rows, {}, now)}
    assert "work_detail" not in found["a"]["reasons"]
    assert "work_detail" in found["b"]["reasons"]
    assert "duplicate" not in found["d"]["reasons"]


def test_a_pass_started_without_the_agent_still_knows_its_tool_names(tmp_path):
    """"Learn from chats" and the CLI build their own learner: a statement
    naming one of the agent's tools must not pass there."""
    facade, _ = _voice(tmp_path)
    rows = [MessageRow(id=1, session_key="web:a", role="user", content="sculta_export ile dışa aktar, her zaman",
                       timestamp=datetime.now(timezone.utc).timestamp())]
    cand = Candidate(kind="procedure", text="Dışa aktarma sculta_export ile yapılmalı", normalized_key="proc:x",
                     owner_quote="sculta_export ile dışa aktar, her zaman", owner_message_id="1",
                     stated="standing")
    live = MemoryDreamerService(facade.gov, _Delta([]), _Extractor([]), injection_check=lambda t: False,
                                tool_names_fn=lambda: ["sculta_export", "send_file"])
    live._gate_context(())  # the running agent gives its names once
    res = MemoryDreamerService(facade.gov, _Delta(rows), _Extractor([cand]),
                               injection_check=lambda t: False).run()
    assert (res.activated, res.dropped) == (0, 1)


# -- tomorrow, written as its date ------------------------------------------------

@pytest.mark.parametrize("said, text, kept", [
    # The learning model is told to write days as dates: the note is the same.
    ("yarın reklam çekeceğiz!", "Hakan 2026-12-14'te reklam çekecek.", False),
    ("yarın reklam çekeceğiz!", "14 Aralık'ta reklam çekimi var.", False),
    ("bugün reklam çekiyoruz", "2026-12-13 günü reklam çekimi var.", False),
    ("yarınki. ya, daha başlamak istemiyorum", "Protokolü 2026-12-14 için iptal etti.", False),
    # A writer that mixes up the day: a plan dated yesterday is no plan.
    ("yarın reklam çekeceğiz", "Hakan 12 Aralık 2026'da reklam çekecek.", False),
    # Dates that are facts, not days around now.
    ("evlilik tarihimiz 20 Haziran 2015", "Evlilik tarihi 20 Haziran 2015", True),
    # Not plans: a birthday tomorrow, and something that happened today.
    ("yarın kızımın doğum günü, 14 Aralık", "Kızının doğum günü 14 Aralık", True),
    ("bugün sigarayı bıraktım", "Sigarayı bugün bıraktı", True),
    # A plan further off is kept until it has passed.
    ("20 Aralık'ta Ankara'ya gidiyorum", "20 Aralık'ta Ankara'ya gidiyor.", True),
])
def test_tomorrow_written_as_its_date_is_still_a_one_day_note(said, text, kept):
    from datetime import datetime

    from flowly.memory import gate

    sent = datetime.fromisoformat("2026-12-13T12:00:00+00:00")
    verdict = gate.admit(gate.Proposal(text=text, origin=gate.ORIGIN_CHAT, quote=said, stated=gate.STATED),
                         owner_messages=[gate.OwnerMessage(id="1", text=said, timestamp=sent.timestamp())],
                         now=sent)
    assert (verdict.decision == gate.ACTIVE) is kept, (verdict.decision, verdict.reason)
