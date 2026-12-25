"""Who speaks next when a group talks freely, and what ends it. Rules only."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from flowly import profile_room_talk as talk

CREW = ["ada", "bo", "cem", "dee"]


def order(speakers: talk.Speakers, replies: list[str | list[str] | None], places: dict[str, int] | None = None) -> list[str]:
    """Who speaks, given each reply: the names it calls, ``None`` for a pass."""
    places = dict(places or {})
    spoken: list[str] = []
    for index, reply in enumerate(replies):
        member = speakers.next(places)
        spoken.append(member)
        if not member:
            break
        if reply is None:
            speakers.said_pass(member)
        else:
            places[member] = 100 + index
            speakers.spoke(member, reply if isinstance(reply, list) else [])
    return spoken


def crew(openers: list[str] | None = None, always: list[str] | None = None) -> talk.Speakers:
    return talk.Speakers(CREW, CREW if openers is None else openers, CREW if always is None else always)


def test_everyone_opens_in_group_order_then_whoever_waited_longest():
    assert order(crew(), [""] * 9) == ["ada", "bo", "cem", "dee", "ada", "bo", "cem", "dee", "ada"]


def test_who_is_called_speaks_next_in_the_order_they_were_called():
    assert order(crew(), [["dee", "cem"], "", "", "", ""]) == ["ada", "dee", "cem", "bo", "ada"]


def test_calling_yourself_changes_nothing_and_nobody_speaks_twice_in_a_row():
    spoken = order(crew(), [["ada"], ["bo"], ["cem"], "", ""])
    assert spoken[:4] == ["ada", "bo", "cem", "dee"]
    assert all(one != two for one, two in zip(spoken, spoken[1:]))


def test_a_message_to_one_agent_lets_it_begin_and_the_others_follow():
    assert order(crew(["cem"]), ["", "", "", ""]) == ["cem", "ada", "bo", "dee"]


def test_an_agent_that_waits_to_be_called_joins_when_called():
    speakers = crew(["ada", "bo"], ["ada", "bo"])
    assert order(speakers, ["", "", ["dee"], "", ""]) == ["ada", "bo", "ada", "dee", "bo"]


def test_a_pass_stays_out_until_called_by_name():
    assert order(crew(), ["", None, "", "", "", ["bo"], ""]) == ["ada", "bo", "cem", "dee", "ada", "cem", "bo"]


def test_it_is_quiet_when_the_others_have_passed():
    assert order(crew(), ["", None, None, None, ""]) == ["ada", "bo", "cem", "dee", ""]


def test_a_failed_agent_is_not_called_again_even_by_name():
    speakers = crew()
    speakers.dropped("bo")
    assert "bo" not in order(speakers, [["bo"], ["bo"], ["bo"], ""])


def test_an_agent_deleted_meanwhile_is_not_called():
    speakers = crew()
    speakers.keep(["ada", "cem"])
    assert order(speakers, ["", "", "", ""]) == ["ada", "cem", "ada", "cem"]


LABELS = {"ada": "Ada", "rocket": "Rocket Scientist", "flower": "Çiçek", "x1": "Friday", "x2": "Friday"}


@pytest.mark.parametrize("text, named", [
    ("@Rocket Scientist, katılıyor musun? @ada sen?", ["rocket", "ada"]),
    ("Bence @Çiçek'e soralım", ["flower"]),
    ("@rocketscientist and @rocket-scientist", ["rocket"]),
    ("@Friday what do you think", []),
    ("@x2 what do you think", ["x2"]),
    ("mail me at someone@ada.com or `@ada`", []),
    ("@adalet is not Ada", []),
    ("@everyone hello", []),
])
def test_a_reply_calls_members_by_the_name_it_was_shown(text, named):
    assert talk.named_in(text, list(LABELS), LABELS) == named


@pytest.mark.parametrize("text, asks", [
    ("@user hangisini seçelim?", True), ("Bunu sana bırakıyorum, @User.", True),
    ("the `@user` tag", False), ("@username is a field", False), ("mail@user", False),
])
def test_only_a_real_call_to_the_owner_waits_for_them(text, asks):
    assert talk.asks_user(text) is asks


TR = ("Bence yıllık planı yeni tasarımdan önce çıkarmalıyız çünkü indirim dönemi kısa ve "
      "kullanıcılar fiyatı şimdi görmek istiyor, tasarım sonra da gelebilir.")
TR_AGAIN = ("Evet, bence yıllık planı yeni tasarımdan önce çıkarmalıyız çünkü indirim dönemi kısa ve "
            "kullanıcılar fiyatı şimdi görmek istiyor, tasarım sonra da gelebilir!")
TR_OTHER = ("Yıllık planı öne almak riskli: yeni tasarım fiyat sayfasını baştan kuruyor, "
            "iki kez duyuru yaparsak aynı kullanıcıyı iki kez yormuş oluruz.")
EN = "I would keep the free tier because it is how most people first hear about us, and it costs very little to run."


def ends(replies: list[str]) -> bool:
    circles = talk.Circles()
    return [circles.add(reply) for reply in replies][-1]


@pytest.mark.parametrize("replies, circling", [
    ([TR, TR_AGAIN, TR_OTHER, TR], True),
    ([EN, "**" + EN + "**", EN.upper()], True),
    ([TR, TR_AGAIN], False),                       # one echo is a yes, not a circle
    ([TR, TR_OTHER, EN, "Peki ya bütçe?"], False),  # one topic, new things said
    (["Katılıyorum.", "Katılıyorum.", "Katılıyorum."], True),
    (["Evet.", "Hayır.", "Belki."], False),
    ([TR, TR_AGAIN, "Bir.", "İki.", "Üç.", "Dört.", TR_AGAIN], False),  # long ago does not count
])
def test_the_same_sentences_again_end_it(replies, circling):
    assert ends(replies) is circling


NOW = datetime(2026, 12, 25, 12, 0, tzinfo=timezone.utc)


def test_an_hours_turns_are_counted_whatever_starts_them():
    group = {"replyLimit": 20}
    for minute in range(59):
        talk.begin_turn(group, talk.new_run("r", 20), NOW - timedelta(minutes=58 - minute))
    assert talk.hour_over_until(group, NOW) == ""
    talk.begin_turn(group, talk.new_run("r", 20), NOW)
    assert talk.hour_over_until(group, NOW) == "2026-12-25T12:02:00.000Z"
    assert talk.hour_over_until(group, NOW + timedelta(minutes=3)) == ""


def test_a_turn_that_reported_no_tokens_is_charged_the_usual():
    run = talk.new_run("r", 12)
    run["turns"] = 1
    talk.charge(run, 40_000)
    run["turns"] = 2
    talk.charge(run, None)
    assert run["tokens"] == 80_000
    fresh = {**talk.new_run("r", 12), "turns": 1}
    talk.charge(fresh, None, usual=45_000)
    assert fresh["tokens"] == 45_000


@pytest.mark.parametrize("stored", [
    {"replyLimit": 500}, {"replyLimit": True}, {"replyLimit": "12", "recent": "x", "run": 4},
    {"replyLimit": 12, "recent": [None, "yesterday"], "run": {"id": 3}},
])
def test_damaged_progress_starts_again_and_never_raises(stored):
    assert talk.load(stored) == {"replyLimit": 12, "recent": []}
    assert talk.load("free") is None


def test_progress_of_another_run_says_nothing():
    kept = talk.new_run("mine", 6)
    room = {"freeTalk": {"replyLimit": 6, "run": kept}, "run": {"id": "mine"}}
    assert talk.public_progress(room)["replyLimit"] == 6
    assert talk.public_progress({**room, "run": {"id": "an older version's"}}) is None


def test_the_last_reply_is_asked_to_close():
    def lines(number: int, resumed: bool = False) -> str:
        return "\n".join(talk.instructions(name="Ada", title="Crew", others=[("Bo", "bo"), ("Rocket Man", "r1")],
                                           number=number, limit=6, resumed=resumed))
    assert "This is reply 5 of at most 6." in lines(5) and "last reply" not in lines(5)
    assert "This is the last reply" in lines(6)
    assert "Rocket Man (@r1)" in lines(1)
    assert "go on from here" in lines(1, True) and "go on from here" not in lines(1)
    assert "Never expose private conversations or claim that profile directories are shared." in lines(1)
