"""The owner asked to be remembered: an explicit request always wins, as in
every assistant people know (ChatGPT, Gemini, Claude never refuse "remember
this"). What it is decides only how long it stays: one day's news until that
day is over, the agent's own setup or one job for a week, then it drops by
itself (an end date, as Mem0's expiration and Zep's validity do, never a
refusal). Unasked, the same notes stay out: no junk. Hakan, 2026-12-14."""
import time
from datetime import datetime, timedelta, timezone

import pytest

from flowly.memory import gate

TZ = timezone(timedelta(hours=3))
NOW = datetime(2026, 12, 14, 10, 0, tzinfo=TZ)
SAID = NOW.timestamp()


@pytest.fixture(autouse=True)
def the_owners_day(monkeypatch):
    """A day ends at midnight on the owner's computer, wherever the tests run."""
    if not hasattr(time, "tzset"):
        pytest.skip("the computer's time zone cannot be set here")
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Etc/GMT-3")
        time.tzset()
        yield
    time.tzset()


def admit(text, quote=None, *, asked=True, **labels):
    message = gate.OwnerMessage(id="m1", text=quote or text, timestamp=SAID)
    return gate.admit(gate.Proposal(text=text, origin=gate.ORIGIN_TOOL, quote=quote or text,
                                    stated=gate.STATED, asked=asked, **labels),
                      owner_messages=[message], now=NOW)


def ends(verdict):
    return datetime.fromisoformat(verdict.valid_to)


def test_one_days_news_asked_for_stays_until_that_day_is_over():
    v = admit("Yarın reklam çekiyoruz, bunu hatırla.", durability="day", valid_until="2026-12-15")
    assert (v.decision, v.reason) == (gate.ACTIVE, gate.OWNER_ASKED)
    assert ends(v) == datetime(2026, 12, 16, 0, 0, tzinfo=TZ)


def test_one_days_news_without_a_day_stays_until_tomorrow_is_over():
    v = admit("Reklam çekimi var, bunu hatırla.", durability="day")
    assert v.decision == gate.ACTIVE and ends(v) == datetime(2026, 12, 16, 0, 0, tzinfo=TZ)


def test_the_same_news_unasked_stays_out():
    assert admit("Yarın reklam çekiyoruz.", asked=False, durability="day").reason == gate.NOT_LASTING
    assert admit("Gmail bağlantın bozuk.", asked=False, about="agent").reason == gate.ABOUT_AGENT
    assert admit("Bu askıyı 0,12 mm bas.", asked=False, about="task").reason == gate.WORK_DETAIL
    assert admit("İlki iyi, o olsun.", asked=False, from_agent=True).reason == gate.FROM_AGENT


@pytest.mark.parametrize("labels", [{"about": "agent"}, {"about": "task"}, {"from_agent": True}])
def test_the_agents_setup_one_job_or_its_suggestion_asked_for_stays_a_week(labels):
    v = admit("Gmail bağlantın bozuk, bunu hatırla.", **labels)
    assert (v.decision, v.reason) == (gate.ACTIVE, gate.OWNER_ASKED)
    assert ends(v) == NOW + gate.ASKED_SHORT


def test_a_dated_plan_for_tomorrow_asked_for_is_kept_until_it_is_over():
    v = admit("15 Aralık'ta Ankara'ya gidiyorum, hatırla.", valid_until="2026-12-15")
    assert v.decision == gate.ACTIVE and ends(v) == datetime(2026, 12, 16, 0, 0, tzinfo=TZ)


def test_a_day_already_over_is_not_kept_even_when_asked():
    assert admit("Dün toplantı vardı, hatırla.", durability="day", valid_until="2026-12-13").reason == gate.NOT_LASTING


def test_an_asked_lasting_fact_has_no_end():
    v = admit("Vejetaryenim, bunu hatırla.")
    assert (v.decision, v.reason, v.valid_to) == (gate.ACTIVE, gate.OWNER_ASKED, None)


def test_a_short_lived_memory_is_never_in_every_conversation():
    assert admit("Yarın çekim var, hatırla.", durability="day", tier="profile").tier == "log"


def test_what_asking_never_opens():
    # A password stays the vault's, the owner's words stay the evidence, and
    # a note naming the agent's own tool is the agent's, never the owner's.
    assert admit("Wifi şifresi kaplan123, hatırla.", privacy_level="secret").reason == gate.SECRET
    v = gate.admit(gate.Proposal(text="Vejetaryen.", origin=gate.ORIGIN_TOOL, quote="vejetaryenim",
                                 stated=gate.STATED, asked=True), owner_messages=[], now=NOW)
    assert v.reason == gate.NO_EVIDENCE
    named = gate.admit(gate.Proposal(text="Use memory_append first.", origin=gate.ORIGIN_TOOL,
                                     quote="Use memory_append first.", stated=gate.STATED, asked=True),
                       owner_messages=[gate.OwnerMessage("m1", "Use memory_append first.", SAID)],
                       tool_names=["memory_append"], now=NOW)
    assert named.reason == gate.ABOUT_AGENT


def test_asking_again_after_a_removal_brings_it_back():
    before = (NOW - timedelta(days=2)).isoformat()
    v = gate.admit(gate.Proposal(text="Kahveyi sütlü içiyorum.", origin=gate.ORIGIN_TOOL,
                                 quote="Kahveyi sütlü içiyorum.", stated=gate.STATED, asked=True),
                   owner_messages=[gate.OwnerMessage("m1", "Kahveyi sütlü içiyorum.", SAID)],
                   rejected=[("m_old", "Kahveyi sütlü içiyor.", before)], now=NOW)
    assert v.decision == gate.ACTIVE


def test_asked_means_stated():
    v = gate.admit(gate.Proposal(text="Vejetaryen.", origin=gate.ORIGIN_TOOL, quote="vejetaryenim, hatırla",
                                 stated=gate.INFERRED_VALUE, asked=True),
                   owner_messages=[gate.OwnerMessage("m1", "vejetaryenim, hatırla", SAID)], now=NOW)
    assert v.decision == gate.ACTIVE


# -- the writers carry it ------------------------------------------------------

def test_the_memory_tool_takes_asked_and_says_how_long():
    import asyncio

    from flowly.agent.tools.filesystem import MemoryAppendTool

    class Governor:
        def admit(self, content, quote, key, **labels):
            self.labels = labels
            return gate.Verdict(gate.ACTIVE, gate.OWNER_ASKED, valid_to="2026-12-16T00:00:00+03:00")

        def already_known(self, *a):
            return False

        def record(self, kept, verdict, **kw):
            from types import SimpleNamespace
            return SimpleNamespace(id="m_1", status="active")

        def related(self, *a, **kw):
            return []

    governor = Governor()
    tool = MemoryAppendTool(workspace=None, governor_fn=lambda: governor)
    assert "asked" in tool.parameters["properties"]
    said = asyncio.run(tool.execute("Yarın çekim var.", owner_quote="yarın çekim var, hatırla",
                                    stated="standing", durability="day", asked=True))
    assert governor.labels["asked"] is True
    assert "2026-12-16" in said or "2026-12-15" in said


def test_the_learning_model_gives_asked():
    from flowly.memory.extractor import _EXTRACT_PROMPT, _to_candidate

    assert "\"asked\"" in _EXTRACT_PROMPT
    cand = _to_candidate({"text": "x", "kind": "temporal", "owner_quote": "y", "asked": True}, "s", [])
    assert cand.asked is True


def test_a_removal_holds_against_the_old_request():
    """The owner asked, then removed it: a learning pass reading that old
    "remember this" must not bring it back."""
    after = (NOW + timedelta(minutes=5)).isoformat()
    v = gate.admit(gate.Proposal(text="Kahveyi sütlü içiyorum.", origin=gate.ORIGIN_CHAT,
                                 quote="Kahveyi sütlü içiyorum.", stated=gate.STATED, asked=True),
                   owner_messages=[gate.OwnerMessage("m1", "Kahveyi sütlü içiyorum.", SAID)],
                   rejected=[("m_old", "Kahveyi sütlü içiyor.", after)], now=NOW + timedelta(hours=1))
    assert v.reason == gate.REJECTED_BEFORE
