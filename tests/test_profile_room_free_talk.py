"""A group whose agents go on talking among themselves after one message.

Stand-in members answer at once. What is checked is what may not go wrong with
nobody watching: who is called, how often, what ends it, and what is left when
something fails halfway.
"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest
from loguru import logger

import flowly.profile_room_talk as rules
from flowly.profile_host_contract import ProfileHostError
from flowly.profile_rooms import ProfileRoomService
from tests.test_profile_room_safety import Members, eventually

CREW = ["ada", "bo", "cem"]


def said(text: str, tokens: int | None = 1_000, **extra: Any) -> dict[str, Any]:
    frame: dict[str, Any] = {"state": "final", "message": {"content": text}, **extra}
    if tokens is not None:
        frame["spentUsage"] = {"prompt_tokens": tokens, "completion_tokens": 0}
    return frame


class Crew(Members):
    """Members that say something new each time, unless told what to say."""

    ack = {"groupTalk": True}

    def __init__(self, script: dict[int, Any] | None = None, default: Any = None) -> None:
        super().__init__()
        self.script = script or {}
        self.default = default

    def reply(self, profile: str, number: int) -> Any:
        if number in self.script:
            return self.script[number]
        if self.default is not None:
            return self.default
        return said(f"{profile} thought {number}: " + " ".join(f"w{number}x{i}" for i in range(14)))

    async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        answer = await super().rpc(profile, method, params, timeout)
        if isinstance(answer, BaseException):
            raise answer
        return {**answer, **self.ack} if method == "chat.send" else answer

    @property
    def order(self) -> list[str]:
        return [profile for profile, _params in self.sends]


class Switch:
    def __init__(self, on: bool = True) -> None:
        self.on = on

    def service(self, tmp_path: Path, crew: Members, members: list[str] | None = None, **options: Any) -> ProfileRoomService:
        service = ProfileRoomService(
            target_rpc=crew.rpc, profile_directory=lambda: list(members or CREW), on_event=options.pop("on_event", None),
            store_path=tmp_path / options.pop("file", "rooms.sqlite3"), free_talk_on=lambda: self.on,
            save_free_talk=lambda value: setattr(self, "on", value), **options)
        crew.service = service
        return service


async def group(service: ProfileRoomService, limit: int = 6, members: list[str] | None = None, **extra: Any) -> str:
    made = await service.create("Crew", members or CREW, "council", extra.pop("policies", None), {"replyLimit": limit})
    return str(made["id"])


async def waiting(service: ProfileRoomService, run_id: str) -> None:
    """Until that very turn is being waited on: the ones before it are, for a moment, too."""
    await eventually(lambda: any(waited == run_id for _profile, waited in service._waiters))


async def over(service: ProfileRoomService, room_id: str) -> dict[str, Any]:
    await eventually(lambda: not service._tasks)
    return await service.get(room_id)


async def talk(tmp_path: Path, crew: Crew, text: str = "Discuss", limit: int = 6, **extra: Any) -> dict[str, Any]:
    service = Switch().service(tmp_path, crew)
    room_id = await group(service, limit, **extra)
    await service.send(room_id, text)
    return await over(service, room_id)


def ended(room: dict[str, Any]) -> tuple[str, str]:
    return room["runState"]["freeTalk"]["endReason"], room["runState"]["state"]


# ── How it goes, and what ends it ───────────────────────────────────────────


@pytest.mark.parametrize("limit", [6, 12, 20])
async def test_they_go_on_until_the_limit_the_owner_chose(tmp_path: Path, limit: int) -> None:
    crew = Crew()
    room = await talk(tmp_path, crew, limit=limit)
    assert ended(room) == ("cap", "completed")
    assert crew.order == (CREW * 7)[:limit]
    progress = room["runState"]["freeTalk"]
    assert (progress["replyLimit"], progress["turns"], progress["replies"], progress["tokens"]) == (
        limit, limit, limit, limit * 1_000)
    assert room["running"] is False and room["activeProfiles"] == []
    assert "last reply" in crew.sends[-1][1]["message"] and "last reply" not in crew.sends[-2][1]["message"]


async def test_a_member_is_called_with_look_ups_only_and_told_whose_words_are_whose(tmp_path: Path) -> None:
    crew = Crew()
    await talk(tmp_path, crew, "Which plan first?")
    _profile, second = crew.sends[1]
    assert second["groupTalk"] is True and second["turnOrigin"] == "group"
    assert second["groupOwnerText"] == "Which plan first?"
    assert "User: Which plan first?" in second["message"] and "ada: ada thought 1" in second["message"]
    assert "council" not in second["message"]
    # Each is told only what it has not read: the fourth turn is ada's second.
    assert "Which plan first?" not in crew.sends[3][1]["message"]
    assert crew.sends[3][1]["groupOwnerText"] == "Which plan first?"


async def test_the_apps_are_told_who_is_answering_before_a_word_is_written(tmp_path: Path) -> None:
    """Without it the group looked idle until the first words came: ten seconds and more."""
    events: list[dict[str, Any]] = []
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew, on_event=events.append)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-2-bo")
    # "readiness" comes only once the agent has taken the call, and not every app reads it.
    told = [event["room"] for event in events if event["type"] == "updated"]
    assert [(room["activeProfiles"], room["runState"]["freeTalk"]["turns"]) for room in told if room["activeProfiles"]] == [
        (["ada"], 1), (["bo"], 2)]
    # An app takes a member that was not at work before only from a newer group.
    for before, room in zip(told, told[1:]):
        assert not room["activeProfiles"] or room["updatedAt"] > before["updatedAt"]
    await service.stop(room_id)
    assert events[-1]["room"]["activeProfiles"] == []


async def test_who_is_called_by_name_speaks_next(tmp_path: Path) -> None:
    crew = Crew({1: said("I would ask @cem first."), 2: said("Then @ada again.")})
    await talk(tmp_path, crew)
    assert crew.order[:4] == ["ada", "cem", "ada", "bo"]


async def test_the_owner_names_who_begins(tmp_path: Path) -> None:
    crew = Crew()
    await talk(tmp_path, crew, "@cem you start")
    assert crew.order[:3] == ["cem", "ada", "bo"]


async def test_it_ends_quietly_when_they_have_said_what_they_had(tmp_path: Path) -> None:
    crew = Crew({2: said("(pass)"), 3: said("(pass)")})
    room = await talk(tmp_path, crew)
    assert ended(room) == ("quiet", "completed") and crew.order == CREW
    assert [m["content"] for m in room["messages"]][0] == "Discuss" and len(room["messages"]) == 2
    # A pass is not shown, and it was still paid for and counted.
    assert room["runState"]["freeTalk"]["turns"] == 3 and room["runState"]["freeTalk"]["replies"] == 1
    assert room["usage"]["inputTokens"] == 3_000


async def test_it_waits_when_they_need_the_owner(tmp_path: Path) -> None:
    crew = Crew({2: said("@user which of the two?")})
    room = await talk(tmp_path, crew)
    assert ended(room) == ("needs_user", "completed") and len(crew.sends) == 2
    assert room["needsUser"] is True


async def test_it_ends_when_they_repeat_themselves(tmp_path: Path) -> None:
    crew = Crew(default=said("We should ship the yearly plan first because the sale is short and people ask for it."))
    room = await talk(tmp_path, crew, limit=20)
    assert ended(room) == ("circling", "completed") and len(crew.sends) == 3


async def test_it_ends_at_the_token_ceiling(tmp_path: Path) -> None:
    crew = Crew({n: said(f"reply {n}", 300_000) for n in range(1, 7)})
    room = await talk(tmp_path, crew)
    # A third turn like these would pass 750,000, so it is not taken.
    assert ended(room) == ("budget", "completed") and len(crew.sends) == 2
    assert room["runState"]["freeTalk"]["tokens"] == 600_000
    assert room["runState"]["freeTalk"]["resumeAt"] == ""


async def test_a_member_that_reports_no_tokens_does_not_talk_for_free(tmp_path: Path) -> None:
    crew = Crew({1: said("one", 300_000), 2: said("two", None), 3: said("three", None)})
    room = await talk(tmp_path, crew)
    assert ended(room)[0] == "budget" and len(crew.sends) == 2

    # Nor in a group where nobody has ever reported any.
    crew = Crew(default=None)
    crew.reply = lambda profile, number: said(f"{profile} {number} " + " ".join(f"v{number}y{i}" for i in range(14)), None)
    room = await talk(tmp_path / "second", crew, limit=6)
    assert room["runState"]["freeTalk"]["tokens"] == 6 * rules.UNCOUNTED_TOKENS


async def test_it_ends_after_its_time(tmp_path: Path) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    service._talk_seconds = 0.0
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    assert ended(await over(service, room_id)) == ("time", "completed") and crew.sends == []


async def test_no_way_of_starting_it_passes_the_hour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "HOUR_TURNS", 10)
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    # Messages an app kept while it was offline, sent one after another.
    for number in range(6):
        await service.send(room_id, f"message {number}")
        room = await over(service, room_id)
    assert len(crew.sends) == 10
    assert ended(room)[0] == "budget" and room["runState"]["freeTalk"]["resumeAt"]
    # The count is the store's, not this process's.
    again = Switch().service(tmp_path, crew)
    await again.send(room_id, "once more")
    await over(again, room_id)
    assert len(crew.sends) == 10


async def test_the_turn_is_counted_before_the_member_is_called(tmp_path: Path) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    counted: list[int] = []
    direct = crew.rpc

    async def rpc(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "chat.send":
            with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
                counted.append(connection.execute(
                    "SELECT json_extract(free_talk_json, '$.run.turns') FROM rooms").fetchone()[0])
        return await direct(profile, method, params, timeout)

    service._target_rpc = rpc
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    assert counted == [1, 2, 3, 4, 5, 6]


async def test_a_limit_outside_the_choices_is_refused(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    for limit in (50, 0, True, "12"):
        with pytest.raises(ProfileHostError):
            await service.create("Crew", CREW, "council", None, {"replyLimit": limit})


# ── The owner, while it goes ────────────────────────────────────────────────


async def test_the_owner_joins_and_nothing_is_cut_short(tmp_path: Path) -> None:
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    first_run = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await eventually(lambda: ("bo", "run-2-bo") in service._waiters)
    for text in ("Wait", "@cem what about price?", "And be short"):
        await service.send(room_id, text)
    assert [m["content"] for m in (await service.get(room_id))["messages"]][-3:] == [
        "Wait", "@cem what about price?", "And be short"]
    assert crew.aborts == []
    await crew.finish("bo", f"desktop:profile-room:{room_id}", "run-2-bo", said("My point, finished."))
    room = await over(service, room_id)
    assert room["runState"]["id"] != first_run
    # One new run with one limit, however many messages came; the named one begins.
    assert len(crew.sends) == 2 + 6 and crew.order[2] == "cem"
    third = crew.sends[2][1]
    assert all(text in third["message"] for text in ("Wait", "what about price?", "And be short", "My point, finished."))
    assert third["groupOwnerText"] == "Discuss\n\nWait\n\n@cem what about price?\n\nAnd be short"


async def test_whoever_was_writing_reads_what_the_owner_added(tmp_path: Path) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")
    await service.send(room_id, "One more thing")
    await crew.finish("ada", f"desktop:profile-room:{room_id}", "run-1-ada", said("Ada's answer."))
    await over(service, room_id)
    second_of_ada = [params for profile, params in crew.sends if profile == "ada"][1]
    assert "One more thing" in second_of_ada["message"]


async def test_a_file_waits_for_the_end(tmp_path: Path) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")
    with pytest.raises(ProfileHostError) as refused:
        await service.send(room_id, "look", [{"fileName": "a.txt", "mimeType": "text/plain", "content": "YQ=="}])
    assert refused.value.code == "ROOM_BUSY"
    await service.stop(room_id)


async def test_stop_ends_it_and_keeps_what_was_written(tmp_path: Path) -> None:
    crew = Crew({3: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-3-cem")
    await service.handle_profile_event("cem", "agent", {
        "sessionKey": f"desktop:profile-room:{room_id}", "runId": "run-3-cem",
        "stream": "assistant", "data": {"text": "Half a"}})
    await service.stop(room_id)
    room = await over(service, room_id)
    assert ended(room) == ("stopped", "aborted") and crew.aborts == [("cem", "run-3-cem")]
    assert [(m["content"], m.get("aborted", False)) for m in room["messages"]][-1] == ("Half a", True)
    assert len(room["messages"]) == 4 and len(crew.sends) == 3
    # What it cost before it stopped is still counted when the member says so.
    before = room["usage"]["inputTokens"]
    await crew.finish("cem", f"desktop:profile-room:{room_id}", "run-3-cem", said("Half a sentence", 700))
    assert (await service.get(room_id))["usage"]["inputTokens"] == before + 700
    assert len((await service.get(room_id))["messages"]) == 4


async def test_a_late_stop_does_not_end_the_next_run(tmp_path: Path) -> None:
    crew = Crew({7: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    old = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await over(service, room_id)
    await service.send(room_id, "Again")
    await waiting(service, "run-7-ada")
    await service.dispatch("profiles.rooms.stop", {"roomId": room_id, "runId": old})
    assert (await service.get(room_id))["running"] is True
    await service.dispatch("profiles.rooms.stop", {"roomId": room_id})
    assert (await service.get(room_id))["running"] is False


async def test_continue_goes_on_once_from_where_it_ended(tmp_path: Path) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    run_id = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await over(service, room_id)
    for _press in range(3):
        await service.dispatch("profiles.rooms.continue", {"roomId": room_id, "runId": run_id})
    room = await over(service, room_id)
    assert len(crew.sends) == 12 and crew.order[5] == "cem" and crew.order[6] == "ada"
    assert "go on from here" in crew.sends[6][1]["message"] and "go on from here" not in crew.sends[7][1]["message"]
    assert room["runState"]["id"] != run_id and ended(room)[0] == "cap"
    assert sum(1 for m in room["messages"] if m["role"] == "user") == 1


async def test_continue_says_so_when_nobody_has_anything_to_answer(tmp_path: Path) -> None:
    crew = Crew({2: said("(pass)"), 3: said("(pass)")})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    run_id = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await over(service, room_id)
    with pytest.raises(ProfileHostError) as refused:
        await service.continue_talk(room_id, run_id)
    assert refused.value.code == "ROOM_NOTHING_TO_CONTINUE"
    assert (await service.get(room_id))["running"] is False


async def test_a_call_for_the_owner_shows_after_a_stop_and_a_continue(tmp_path: Path) -> None:
    crew = Crew({2: None, 3: said("@user which one?")})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    run_id = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await eventually(lambda: ("bo", "run-2-bo") in service._waiters)
    await service.stop(room_id)
    assert (await over(service, room_id))["needsUser"] is False
    await service.continue_talk(room_id, run_id)
    assert (await over(service, room_id))["needsUser"] is True


# ── When something fails ────────────────────────────────────────────────────


async def test_the_others_go_on_when_one_fails_and_the_reason_is_kept(tmp_path: Path) -> None:
    crew = Crew({2: {"state": "error", "errorCode": "WEEKLY_LIMIT_REACHED", "errorMessage": "Weekly usage limit reached"}})
    room = await talk(tmp_path, crew)
    assert crew.order == ["ada", "bo", "cem", "ada", "cem", "ada"] and ended(room)[0] == "cap"
    member = room["runState"]["members"]["bo"]
    assert (member["state"], member["code"], member["error"]) == (
        "failed", "WEEKLY_LIMIT_REACHED", "Weekly usage limit reached")
    # The others know it is out, and do not go on asking it.
    told = [params["message"] for _who, params in crew.sends]
    assert all("unable to answer: bo." in message and "(@bo)" not in message for message in told[2:])
    assert not any("unable to answer" in message for message in told[:2])


async def test_it_ends_when_fewer_than_two_can_go_on(tmp_path: Path) -> None:
    crew = Crew({1: {"state": "error", "errorMessage": "no"}, 2: {"state": "error", "errorMessage": "no"}})
    room = await talk(tmp_path, crew)
    assert ended(room) == ("member_failed", "partial") and len(crew.sends) == 2


async def test_a_member_that_never_answers_is_let_go(tmp_path: Path) -> None:
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew, member_timeout=0.05)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert crew.aborts == [("bo", "run-2-bo")] and crew.order.count("bo") == 1
    assert ended(room)[0] == "cap" and room["runState"]["members"]["bo"]["state"] == "failed"


async def test_an_agent_that_does_not_know_a_talking_turn_is_not_used(tmp_path: Path) -> None:
    crew = Crew()
    crew.ack = {}
    room = await talk(tmp_path, crew)
    assert ended(room)[0] == "member_failed" and len(crew.aborts) == len(crew.sends) == 2
    assert "older version" in room["runState"]["members"]["ada"]["error"]


async def test_an_agent_stopped_or_deleted_meanwhile_leaves_the_others_talking(tmp_path: Path) -> None:
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service, 12, [*CREW[:2], "cem"])
    await service.send(room_id, "Discuss")
    await eventually(lambda: ("bo", "run-2-bo") in service._waiters)
    await service.stop_for_profile("bo")
    await service.remove_profile("bo")
    room = await over(service, room_id)
    assert room["members"] == ["ada", "cem"] and "bo" not in crew.order[2:]
    assert ended(room)[0] == "cap" and len(crew.sends) == 12
    assert (await Switch().service(tmp_path, Crew()).list())[0]["runState"]["state"] == "completed"


@pytest.mark.parametrize("mode", ["council", "free"])
@pytest.mark.parametrize("named", [True, False])
async def test_an_agent_the_owner_stops_is_one_line_in_the_log(tmp_path: Path, mode: str, named: bool) -> None:
    """A page of stack frames for an everyday stop read as a crash; a real one keeps them."""
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew)
    talking = {"replyLimit": 6} if mode == "free" else None
    room_id = str((await service.create("Crew", CREW, "council", None, talking))["id"])
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="WARNING", format="{message}")
    try:
        await service.send(room_id, "Discuss")
        await eventually(lambda: len(crew.sends) >= 2 and any(
            run_id.startswith("run-2-") and not waiter.done() for (_p, run_id), waiter in service._waiters.items()))
        profile, run_id = next(key for key in service._waiters if key[1].startswith("run-2-"))
        if named and mode == "free":
            await service.stop_for_profile(profile)
        else:
            fault = ProfileHostError("ROOM_MEMBER_FAILED", "This agent was stopped.") if named else RuntimeError("a fault")
            service._waiters[(profile, run_id)].set_exception(fault)
        await over(service, room_id)
    finally:
        logger.remove(sink)
    about = [line for line in lines if f"Group member {profile} " in line]
    assert len(about) == 1
    assert ("This agent was stopped." in about[0]) is named
    assert ("Traceback" in about[0]) is not named


async def test_a_store_that_refuses_a_write_ends_it(tmp_path: Path) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    persist = service._persist

    async def refuse() -> None:
        if len(crew.sends) >= 2:
            raise ProfileHostError("ROOM_STORE_INVALID", "no")
        await persist()

    service._persist = refuse  # type: ignore[method-assign]
    await service.send(room_id, "Discuss")
    await eventually(lambda: not service._tasks)
    assert len(crew.sends) == 2 and crew.aborts == [("bo", "run-2-bo")]
    room = service._rooms[room_id]
    assert room["run"]["state"] == "partial" and rules.progress(room)["endReason"] == "error"
    assert all(member["state"] not in {"queued", "running"} for member in room["run"]["members"].values())


async def test_an_error_in_the_loop_never_leaves_it_running(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    monkeypatch.setattr(rules, "named_in", lambda *_a: 1 / 0)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert ended(room) == ("error", "partial") and room["running"] is False


async def test_nothing_goes_on_by_itself_after_a_restart(tmp_path: Path) -> None:
    crew = Crew({3: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    run_id = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await waiting(service, "run-3-cem")
    for task in service._tasks:  # the process is gone: no shutdown, no stop
        task.cancel()

    after = Crew()
    fresh = Switch().service(tmp_path, after, file="copy.sqlite3")
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as source, sqlite3.connect(tmp_path / "copy.sqlite3") as copy:
        source.backup(copy)
    room = await fresh.get(room_id)
    assert room["running"] is False and len(room["messages"]) == 3
    await asyncio.sleep(0.05)
    assert after.sends == []
    if room["runState"]["state"] == "stranded":
        assert room["runState"]["freeTalk"]["endReason"] == "interrupted"
    await fresh.continue_talk(room_id, run_id)
    assert ended(await over(fresh, room_id))[0] == "cap" and len(after.sends) == 6


async def test_closing_flowly_says_interrupted_and_not_stopped(tmp_path: Path) -> None:
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await eventually(lambda: ("bo", "run-2-bo") in service._waiters)
    await service.shutdown()
    assert ended(await Switch().service(tmp_path, Crew()).get(room_id)) == ("interrupted", "aborted")


# ── What an app sees ────────────────────────────────────────────────────────


async def test_a_pass_is_never_shown_while_it_is_written(tmp_path: Path) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")

    async def write(text: str) -> dict[str, str]:
        await service.handle_profile_event("ada", "agent", {
            "sessionKey": f"desktop:profile-room:{room_id}", "runId": "run-1-ada",
            "stream": "assistant", "data": {"text": text}})
        return (await service.get(room_id))["streams"]

    assert await write("(pa") == {} and await write("ss") == {}
    assert await write("ive voice is weak)") == {"ada": "(passive voice is weak)"}
    await service.stop(room_id)


async def test_an_older_app_sees_a_group_that_takes_turns(tmp_path: Path) -> None:
    events: list[dict[str, Any]] = []
    crew = Crew()
    service = Switch().service(tmp_path, crew, on_event=events.append)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert room["mode"] == "council" and room["freeTalk"] == {"replyLimit": 6}
    assert room["runState"]["mode"] == "council" and room["runState"]["round"] == 0
    assert {event["type"] for event in events} <= {"updated", "run-state", "readiness", "stream", "activity"}
    for event in events:
        assert set(event.get("patch") or {}) <= {
            "running", "activeProfiles", "streams", "activities", "attentions", "needsUser"}
    # Renaming it from such an app changes the name and nothing else.
    renamed = await service.update(room_id, "New name", CREW, "council")
    assert renamed["freeTalk"] == {"replyLimit": 6}
    together = await service.update(room_id, "New name", CREW, "panel")
    assert "freeTalk" not in together and "freeTalk" not in service._rooms[room_id]


async def test_a_group_of_another_kind_is_told_exactly_as_before(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    for mode in ("panel", "council"):
        room = await service.create(mode, CREW, mode)
        assert "freeTalk" not in room and room["mode"] == mode
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        assert "free_talk_json" not in {row[1] for row in connection.execute("PRAGMA table_info(rooms)")}
        assert connection.execute("PRAGMA user_version").fetchone()[0] == 4


async def test_switched_off_it_takes_turns_and_keeps_its_setting(tmp_path: Path) -> None:
    switch, crew = Switch(), Crew(default=said("(pass)"))
    service = switch.service(tmp_path, crew)
    room_id = await group(service, 20)
    switch.on = False
    assert service.free_talk_capability()["enabled"] is False
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert "freeTalk" not in room and all("groupTalk" not in params for _name, params in crew.sends)
    assert "sequential council" in crew.sends[0][1]["message"]
    for call in (service.create("New", CREW, "council", None, {"replyLimit": 6}),
                 service.continue_talk(room_id, room["runState"]["id"])):
        with pytest.raises(ProfileHostError) as refused:
            await call
        assert refused.value.code == "ROOM_FREE_TALK_OFF"
    answer = await service.dispatch("profiles.rooms.settings.set", {"freeTalk": True})
    assert answer["freeTalk"]["enabled"] is True
    assert (await service.get(room_id))["freeTalk"] == {"replyLimit": 20}


async def test_the_setting_and_the_counts_survive_a_restart(tmp_path: Path) -> None:
    room = await talk(tmp_path, Crew(), limit=12)
    kept = await Switch().service(tmp_path, Crew()).get(room["id"])
    assert kept["freeTalk"] == {"replyLimit": 12}
    assert kept["runState"]["freeTalk"] == room["runState"]["freeTalk"]


async def test_a_store_without_a_database_never_offers_it(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    service._storage_mode = "legacy-json-fallback"
    assert service.free_talk_capability() is None
    with pytest.raises(ProfileHostError):
        service._clean_free_talk({"replyLimit": 6})


# ── What the reviews found (2026-12-25) ─────────────────────────────────────


def key_of(room_id: str) -> str:
    return f"desktop:profile-room:{room_id}"


async def test_switching_it_off_ends_the_talk_that_is_going(tmp_path: Path) -> None:
    crew, switch = Crew({3: None}), Switch()
    service = switch.service(tmp_path, crew)
    room_id = await group(service, 20)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-3-cem")
    await service.dispatch("profiles.rooms.settings.set", {"freeTalk": False})
    await over(service, room_id)
    assert service._rooms[room_id]["freeTalk"]["run"]["endReason"] == "stopped"
    assert crew.aborts == [("cem", "run-3-cem")] and len(crew.sends) == 3


async def test_switched_off_in_the_file_it_takes_no_further_turn(tmp_path: Path) -> None:
    crew, switch = Crew({3: None}), Switch()
    service = switch.service(tmp_path, crew)
    room_id = await group(service, 20)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-3-cem")
    switch.on = False
    with pytest.raises(ProfileHostError, match="already responding"):
        await service.send(room_id, "one more thing")
    await crew.finish("cem", key_of(room_id), "run-3-cem", said("and that is that"))
    await over(service, room_id)
    assert len(crew.sends) == 3 and service._rooms[room_id]["run"]["state"] == "aborted"


async def test_a_stop_that_names_the_run_the_owner_replaced_still_stops(tmp_path: Path) -> None:
    crew = Crew({1: None, 2: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    shown = (await service.send(room_id, "Discuss"))["runState"]["id"]
    await waiting(service, "run-1-ada")
    await service.send(room_id, "And the yearly plan?")
    await crew.finish("ada", key_of(room_id), "run-1-ada", said("first thoughts on it"))
    await eventually(lambda: len(crew.sends) == 2 and any(run.startswith("run-2-") for _who, run in service._waiters))
    # The app has not heard of the new run yet.
    await service.stop(room_id, run_id=shown)
    assert ended(await over(service, room_id)) == ("stopped", "aborted") and len(crew.sends) == 2


async def test_a_call_whose_answer_is_lost_is_told_to_stop(tmp_path: Path) -> None:
    class Lossy(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            answer = await super().rpc(profile, method, params, timeout)
            if method == "chat.send" and len(self.sends) == 1:
                raise TimeoutError("no answer")
            return answer

    crew = Lossy({1: None})
    room = await talk(tmp_path, crew)
    # It may have begun: under the id it was called with, which is its run's.
    assert crew.aborts == [("ada", crew.sends[0][1]["idempotencyKey"])]
    assert ended(room)[0] == "cap"


async def test_stop_reaches_a_member_that_is_still_being_called(tmp_path: Path) -> None:
    held = asyncio.Event()

    class Slow(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "chat.send":
                self.calls.append((profile, "calling"))
                await held.wait()
            return await super().rpc(profile, method, params, timeout)

    crew = Slow({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await eventually(lambda: ("ada", "calling") in crew.calls)
    await service.stop(room_id)
    assert [profile for profile, _run in crew.aborts] == ["ada"]
    held.set()
    await over(service, room_id)
    # Accepted after all: told again, by the id it answered with.
    assert crew.aborts[-1] == ("ada", "run-1-ada") and len(crew.sends) == 1


async def test_switching_modes_is_not_a_fresh_hour(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(rules, "HOUR_TURNS", 6)
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    await service.update(room_id, "Crew", CREW, "panel")
    await service.update(room_id, "Crew", CREW, "council", None, {"replyLimit": 6})
    await service.send(room_id, "Again")
    room = await over(service, room_id)
    assert ended(room)[0] == "budget" and room["runState"]["freeTalk"]["resumeAt"] and len(crew.sends) == 6


async def test_a_turn_does_not_outlast_the_talks_own_time(tmp_path: Path) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    service._talk_seconds = 0.2
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert ended(room)[0] == "time" and len(crew.sends) == 1 and crew.aborts == [("ada", "run-1-ada")]


async def test_deleting_an_agent_stops_whoever_was_answering_in_a_group_that_ends(tmp_path: Path) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew, ["ada", "bo"])
    room_id = await group(service, members=["ada", "bo"])
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")
    await service.remove_profile("bo")
    assert crew.aborts == [("ada", "run-1-ada")] and room_id not in service._rooms


async def test_a_store_busy_for_a_moment_loses_no_reply(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import flowly.profile_rooms as rooms

    monkeypatch.setattr(rooms, "_STORE_RETRY_SECONDS", 0.01)
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    persist, failures = service._persist, [0]

    async def flaky() -> None:
        # The write that would keep the second reply.
        if failures[0] and any(waited.startswith("run-2-") for _who, waited in service._waiters) and \
                service._rooms[room_id]["run"]["members"].get("bo", {}).get("state") == "completed":
            failures[0] -= 1
            raise ProfileHostError("ROOM_STORE_INVALID", "busy")
        await persist()

    monkeypatch.setattr(service, "_persist", flaky)
    failures[0] = 1
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert ended(room)[0] == "cap" and room["runState"]["freeTalk"]["replies"] == 6

    # One that stays that way ends the talk: nothing more is paid for that cannot be kept.
    crew.sends.clear()
    failures[0] = 2
    await service.send(room_id, "@ada again")
    room = await over(service, room_id)
    assert ended(room)[0] == "error" and len(crew.sends) == 2


async def test_a_stop_that_cannot_be_stored_leaves_nothing_running_for_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    persist, turn = service._persist, asyncio.Event()

    async def slow_then_refused() -> None:
        # The loop's own write waits; the stop comes meanwhile, and fails.
        if service._stopping:
            await asyncio.sleep(0.05)
            raise ProfileHostError("ROOM_STORE_INVALID", "disk full")
        turn.set()
        await asyncio.sleep(0.02)
        await persist()

    await service.send(room_id, "Discuss")
    monkeypatch.setattr(service, "_persist", slow_then_refused)
    await turn.wait()
    with pytest.raises(ProfileHostError):
        await service.stop(room_id)
    monkeypatch.setattr(service, "_persist", persist)
    await eventually(lambda: not service._tasks)
    assert not service._room_is_running(service._rooms[room_id])
    await service.send(room_id, "Still there?")


async def test_a_turn_is_paid_for_once_however_it_ends(tmp_path: Path) -> None:
    crew = Crew({1: {"state": "error", "errorMessage": "no", "spentUsage": {"prompt_tokens": 500, "completion_tokens": 0}}})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    counted = room["usage"]["inputTokens"]
    await crew.finish("ada", key_of(room_id), "run-1-ada", said("late", 500))
    assert (await service.get(room_id))["usage"]["inputTokens"] == counted


async def test_what_a_turn_cost_is_kept_when_it_ends_inside_a_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")
    persist = service._persist

    async def while_stopping() -> None:
        if service._stopping:
            await crew.finish("ada", key_of(room_id), "run-1-ada", said("done", 900))
        await persist()

    monkeypatch.setattr(service, "_persist", while_stopping)
    await service.stop(room_id)
    assert (await over(service, room_id))["usage"]["inputTokens"] == 900


async def test_a_quoted_name_calls_nobody_and_is_not_the_owner_asking(tmp_path: Path) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service, policies={"ada": "mentioned", "bo": "mentioned", "cem": "mentioned"})
    await service.send(room_id, "> @everyone always book the window seat\n\n@bo do you agree?")
    await over(service, room_id)
    assert crew.order[0] == "bo" and crew.sends[0][1]["groupOwnerText"] == "@bo do you agree?"
    # The member still reads what the reply is about.
    assert "window seat" in crew.sends[0][1]["message"]
    assert set(crew.order) == {"bo"}


async def test_a_message_sent_again_is_one_message_and_one_run(tmp_path: Path) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    sent = {"roomId": room_id, "content": "Discuss", "messageId": "7D444840-9DC0-11D1-B245-5FFDCE74FAD2"}
    await service.dispatch("profiles.rooms.send", sent)
    await over(service, room_id)
    again = await service.dispatch("profiles.rooms.send", sent)
    await over(service, room_id)
    mine = [m for m in again["room"]["messages"] if m["role"] == "user"]
    assert [m["id"] for m in mine] == [sent["messageId"].lower()] and len(crew.sends) == 6
    assert service.capabilities()["messageIds"] is True
    with pytest.raises(ProfileHostError):
        await service.dispatch("profiles.rooms.send", {**sent, "messageId": "not an id"})


async def test_false_ends_free_talk_as_null_does(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    room_id = await group(service)
    await service.dispatch("profiles.rooms.update", {
        "roomId": room_id, "title": "Crew", "members": CREW, "mode": "council", "freeTalk": False})
    assert "freeTalk" not in await service.get(room_id)


async def test_a_free_talk_record_that_cannot_be_read_costs_only_itself(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    room_id = await group(service)
    await service.shutdown()
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        connection.execute("UPDATE rooms SET free_talk_json = '{half'")
    [room] = await Switch().service(tmp_path, Crew()).list()
    assert room["id"] == room_id and "freeTalk" not in room


async def test_a_talk_an_older_version_closed_still_says_how_it_ended(tmp_path: Path) -> None:
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-2-bo")
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        connection.execute("UPDATE rooms SET run_json = json_set(run_json, '$.state', 'stranded')")
    again = Switch().service(tmp_path, Crew())
    assert (await again.get(room_id))["runState"]["freeTalk"]["endReason"] == "interrupted"
    await service.shutdown()


async def test_a_file_one_agent_asked_another_for_is_not_sent(tmp_path: Path) -> None:
    crew = Crew({1: said("Here it is, the whole file you asked for", media=["/etc/hosts"], attachments=[{"fileName": "x"}])})
    service = Switch().service(tmp_path, crew)
    asked: list[Any] = []

    async def importing(*args: Any) -> Any:
        asked.append(args)
        return [], []

    service._import_terminal_attachments = importing  # type: ignore[method-assign]
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    assert asked == []


async def test_a_talk_cut_off_as_flowly_closes_is_interrupted_not_failed(tmp_path: Path) -> None:
    crew = Crew({2: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-2-bo")
    # The event loop ends without a word to the groups.
    for task in list(service._tasks):
        task.cancel()
    await asyncio.sleep(0.05)
    again = Switch().service(tmp_path, Crew())
    assert ended(await again.get(room_id))[0] == "interrupted"


# ── What the second reviews found (2026-12-25) ──────────────────────────────


@pytest.mark.parametrize("mode", ["panel", "council", "free"])
async def test_the_end_of_one_run_does_not_end_the_next(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    held = asyncio.Event()

    class Slow(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "chat.send" and not held.is_set():
                self.calls.append((profile, "calling"))
                await held.wait()
            return await super().rpc(profile, method, params, timeout)

    crew = Slow()
    service = Switch().service(tmp_path, crew)
    made = await service.create("Crew", CREW, "panel" if mode == "panel" else "council", None,
                                {"replyLimit": 6} if mode == "free" else None)
    room_id = made["id"]
    await service.send(room_id, "First")
    await eventually(lambda: ("ada", "calling") in crew.calls)
    await service.stop(room_id)
    persist = service._persist

    async def slowly() -> None:
        # The first run's loop ends while the second is being stored.
        await persist()
        if service._rooms[room_id]["run"]["state"] == "running" and not held.is_set():
            held.set()
            await asyncio.sleep(0.1)

    monkeypatch.setattr(service, "_persist", slowly)
    await service.send(room_id, "Second")
    second = service._rooms[room_id]["run"]["id"]
    assert service._rooms[room_id]["run"]["state"] == "running"
    room = await over(service, room_id)
    assert room["runState"]["id"] == second and room["runState"]["state"] == "completed"
    if mode == "free":
        assert ended(room)[0] == "cap" and room["runState"]["freeTalk"]["tokens"] == 6_000


@pytest.mark.parametrize("mode", ["panel", "council"])
async def test_what_a_member_that_ran_out_of_time_cost_is_counted_when_it_says(tmp_path: Path, mode: str) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew, ["ada", "bo"], member_timeout=0.05)
    room_id = (await service.create("Crew", ["ada", "bo"], mode))["id"]
    await service.send(room_id, "@ada go on")
    room = await over(service, room_id)
    assert room["runState"]["members"]["ada"]["state"] == "failed"
    before = (room.get("usage") or {}).get("inputTokens", 0)
    for _ in range(2):  # It may say so twice.
        await crew.finish("ada", key_of(room_id), "run-1-ada", {
            "state": "aborted", "spentUsage": {"prompt_tokens": 5_000, "completion_tokens": 0}})
    assert (await service.get(room_id))["usage"]["inputTokens"] == before + 5_000


async def test_a_cost_told_as_the_time_runs_out_is_not_missed(tmp_path: Path) -> None:
    class Telling(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "chat.abort" and profile == "ada":
                # Its last frame comes while it is being told to stop.
                await self.finish("ada", key_of(room_id), params["runId"], {
                    "state": "aborted", "spentUsage": {"prompt_tokens": 7_000, "completion_tokens": 0}})
            return await super().rpc(profile, method, params, timeout)

    crew = Telling({1: None})
    service = Switch().service(tmp_path, crew, member_timeout=0.05)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert room["usage"]["inputTokens"] == 7_000 + 5 * 1_000
    assert room["runState"]["freeTalk"]["tokens"] == 7_000 + 5 * 1_000


async def test_switching_it_off_reaches_every_group_even_one_that_cannot_be_stored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew, switch = Crew({1: None, 2: None}), Switch()
    service = switch.service(tmp_path, crew)
    first, second = await group(service), await group(service)
    await service.send(first, "Discuss")
    await waiting(service, "run-1-ada")
    await service.send(second, "Discuss")
    await waiting(service, "run-2-ada")
    persist = service._persist

    async def refused_for_the_first() -> None:
        if first in service._stopping:
            raise ProfileHostError("ROOM_STORE_INVALID", "disk full")
        await persist()

    monkeypatch.setattr(service, "_persist", refused_for_the_first)
    answer = await service.dispatch("profiles.rooms.settings.set", {"freeTalk": False})
    assert answer["freeTalk"]["enabled"] is False
    await eventually(lambda: not service._tasks)
    assert sorted(crew.aborts) == [("ada", "run-1-ada"), ("ada", "run-2-ada")] and len(crew.sends) == 2
    assert not any(service._room_is_running(service._rooms[room_id]) for room_id in (first, second))


async def test_a_member_whose_link_dropped_is_told_to_stop_when_it_is_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("flowly.profile_rooms._ABORT_PAUSES", (0,) * 5)
    away = [3]

    class Dropped(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "chat.abort" and away[0]:
                away[0] -= 1
                return {"aborted": False, "offline": True}
            answer = await super().rpc(profile, method, params, timeout)
            if method == "chat.send" and len(self.sends) == 1:
                raise ProfileHostError("PROFILE_OFFLINE", "The profile runtime disconnected.", retryable=True)
            return answer

    crew = Dropped({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    await eventually(lambda: not service._errands)
    assert crew.aborts == [("ada", crew.sends[0][1]["idempotencyKey"])]


async def test_calling_a_member_is_part_of_its_time(tmp_path: Path) -> None:
    held = asyncio.Event()

    class Cold(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "chat.send" and profile == "ada":
                await held.wait()
            return await super().rpc(profile, method, params, timeout)

    crew = Cold()
    service = Switch().service(tmp_path, crew)
    service._talk_seconds = 0.15
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert ended(room)[0] == "time" and crew.sends == []
    # It answers the call after all: nobody waits for it, so it is stopped.
    held.set()
    await eventually(lambda: not service._errands)
    # Told at once by the id it was called with, and again when it had begun.
    assert crew.aborts == [("ada", crew.sends[0][1]["idempotencyKey"]), ("ada", "run-1-ada")]


async def test_a_reply_stored_with_another_groups_write_stands_there_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import flowly.profile_rooms as rooms

    monkeypatch.setattr(rooms, "_STORE_RETRY_SECONDS", 0.05)
    crew = Crew()
    service = Switch().service(tmp_path, crew, ["ada", "bo"])
    room_id = (await service.create("Crew", ["ada", "bo"], "panel"))["id"]
    other = (await service.create("Other", ["ada", "bo"], "panel"))["id"]
    persist, failed = service._persist, []

    async def once_refused() -> None:
        if not failed and service._rooms[room_id]["run"]["members"]["ada"]["state"] == "completed":
            failed.append(True)
            asyncio.get_running_loop().call_later(0.01, lambda: asyncio.ensure_future(
                service.update(other, "Renamed", ["ada", "bo"])))
            raise ProfileHostError("ROOM_STORE_INVALID", "busy")
        await persist()

    monkeypatch.setattr(service, "_persist", once_refused)
    await service.send(room_id, "@ada go on")
    await over(service, room_id)
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        rows = connection.execute("SELECT COUNT(*) FROM room_messages WHERE room_id = ?", (room_id,)).fetchone()
    assert failed and rows == (2,)


async def test_the_hour_outlives_a_change_of_mode_and_a_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(rules, "HOUR_TURNS", 6)
    service = Switch().service(tmp_path, Crew())
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    await service.update(room_id, "Crew", CREW, "panel")
    await service.shutdown()
    crew = Crew()
    again = Switch().service(tmp_path, crew)
    assert "freeTalk" not in await again.get(room_id)
    await again.update(room_id, "Crew", CREW, "council", None, {"replyLimit": 6})
    await again.send(room_id, "Again")
    assert ended(await over(again, room_id))[0] == "budget" and crew.sends == []


async def test_a_message_sent_twice_at_once_is_told_what_became_of_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    persist, first = service._persist, [True]

    async def fails_first() -> None:
        if first:
            first.clear()
            await asyncio.sleep(0.05)
            raise ProfileHostError("ROOM_STORE_INVALID", "disk full")
        await persist()

    monkeypatch.setattr(service, "_persist", fails_first)
    message_id = "7d444840-9dc0-11d1-b245-5ffdce74fad2"
    outcomes = await asyncio.gather(*(
        service.send(room_id, "Discuss", message_id=message_id) for _ in range(2)
    ), return_exceptions=True)
    # The first was not stored, and nobody was told it was; the second was taken.
    assert isinstance(outcomes[0], ProfileHostError) and isinstance(outcomes[1], dict)
    room = await over(service, room_id)
    assert [m["id"] for m in room["messages"] if m["role"] == "user"] == [message_id]


async def test_a_message_sent_again_long_after_is_still_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import flowly.profile_rooms as rooms

    monkeypatch.setattr(rooms, "_resident_trim_count", lambda messages: max(0, len(messages) - 4))
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    message_id = "7d444840-9dc0-11d1-b245-5ffdce74fad2"
    await service.send(room_id, "Discuss", message_id=message_id)
    room = await over(service, room_id)
    assert message_id not in [m["id"] for m in room["messages"]]
    await service.send(room_id, "Discuss", message_id=message_id)
    await over(service, room_id)
    assert len(crew.sends) == 6


@pytest.mark.parametrize("damage", [
    "UPDATE rooms SET run_json = '{half' WHERE id = ?",
    "UPDATE rooms SET members_json = '[' WHERE id = ?",
    "UPDATE room_messages SET payload_json = 'x' WHERE room_id = ?",
    "UPDATE rooms SET run_json = '\"' || hex(zeroblob(200000)) || '\"' WHERE id = ?",
    "UPDATE rooms SET watermarks_json = '{\"ada\": 1e999}' WHERE id = ?",
])
async def test_one_groups_damaged_record_hides_no_other(tmp_path: Path, damage: str) -> None:
    service = Switch().service(tmp_path, Crew())
    broken, sound = await group(service), await group(service)
    for room_id in (broken, sound):
        await service.send(room_id, "Discuss")
        await over(service, room_id)
    await service.shutdown()
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        connection.execute(damage, (broken,))
    again = Switch().service(tmp_path, Crew())
    assert [room["id"] for room in await again.list()] == [sound]
    await again.update(sound, "Renamed", CREW)
    # Nothing of it was thrown away.
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        assert connection.execute("SELECT COUNT(*) FROM rooms").fetchone() == (2,)


# ── What the last reviews found (2026-12-25) ────────────────────────────────

MODES = pytest.mark.parametrize("mode", ["panel", "council", "free"])


async def made(service: ProfileRoomService, mode: str) -> str:
    room = await service.create("Crew", CREW, "panel" if mode == "panel" else "council", None,
                                {"replyLimit": 6} if mode == "free" else None)
    return room["id"]


@MODES
async def test_a_stop_that_is_taken_back_takes_no_message_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    crew = Crew({1: None, 2: None, 3: None})
    service = Switch().service(tmp_path, crew)
    room_id = await made(service, mode)
    await service.send(room_id, "First")
    await waiting(service, "run-1-ada")
    persist, held = service._persist, asyncio.Event()

    async def refused() -> None:
        if room_id in service._stopping:
            await held.wait()
            raise ProfileHostError("ROOM_STORE_INVALID", "disk full")
        await persist()

    monkeypatch.setattr(service, "_persist", refused)
    stopping = asyncio.create_task(service.stop(room_id))
    await eventually(lambda: room_id in service._stopping)
    refusal = (await asyncio.gather(service.send(room_id, "Second"), return_exceptions=True))[0]
    # Turned off meanwhile: that waits for the stop, and does what it could not.
    off = asyncio.create_task(service.save_settings({"freeTalk": False}))
    await asyncio.sleep(0.05)
    held.set()
    with pytest.raises(ProfileHostError):
        await stopping
    await off
    assert isinstance(refusal, ProfileHostError) and refusal.code == "ROOM_BUSY"
    if mode == "free":
        await eventually(lambda: not service._tasks)
        assert crew.aborts and len(crew.sends) == 1


@MODES
async def test_a_request_that_is_cancelled_leaves_no_run_without_a_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    crew = Crew()
    service = Switch().service(tmp_path, crew)
    room_id = await made(service, mode)
    persist, held = service._persist, asyncio.Event()

    async def slowly() -> None:
        await held.wait()
        await persist()

    monkeypatch.setattr(service, "_persist", slowly)
    message_id = "7d444840-9dc0-11d1-b245-5ffdce74fad2"
    asking = asyncio.create_task(service.send(room_id, "Discuss", message_id=message_id))
    await eventually(lambda: room_id in service._opening)
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)
    again = asyncio.create_task(service.send(room_id, "Discuss", message_id=message_id))
    await asyncio.sleep(0.02)
    assert not again.done()
    held.set()
    await again
    room = await over(service, room_id)
    assert room["runState"]["state"] == "completed" and crew.sends
    assert [m["id"] for m in room["messages"] if m["role"] == "user"] == [message_id]


@MODES
async def test_an_agent_stopped_while_it_starts_does_not_hold_the_group(tmp_path: Path, mode: str) -> None:
    class Starting(Crew):
        async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
            if method == "chat.send" and profile == "ada":
                start = asyncio.get_running_loop().create_future()
                asyncio.get_running_loop().call_soon(start.cancel)
                await start
            return await super().rpc(profile, method, params, timeout)

    crew = Starting()
    service = Switch().service(tmp_path, crew)
    room_id = await made(service, mode)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert room["runState"]["members"]["ada"]["state"] == "failed" and {who for who, _ in crew.sends} == {"bo", "cem"}


async def test_a_cost_that_comes_late_is_the_talks_too(tmp_path: Path) -> None:
    crew = Crew({1: None, 3: None})
    service = Switch().service(tmp_path, crew, member_timeout=0.05)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await eventually(lambda: any(who == "ada" for who, _ in crew.aborts))
    service._member_timeout = 5
    await waiting(service, "run-3-cem")
    guessed = service._rooms[room_id]["freeTalk"]["run"]["tokens"]
    await crew.finish("ada", key_of(room_id), "run-1-ada", {
        "state": "aborted", "spentUsage": {"prompt_tokens": 740_000, "completion_tokens": 0}})
    run = service._rooms[room_id]["freeTalk"]["run"]
    assert run["tokens"] == guessed - rules.UNCOUNTED_TOKENS + 740_000
    await crew.finish("cem", key_of(room_id), "run-3-cem", {"state": "final", "message": {"content": "Yes."}})
    room = await over(service, room_id)
    assert ended(room)[0] == "budget" and len(crew.sends) == 3


@MODES
async def test_a_cost_told_while_a_turn_is_given_up_on_is_counted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew, member_timeout=0.05)
    room_id = await made(service, mode)
    fail = service._member_error

    async def told_in_between(room: str, profile: str, *args: Any, **more: Any) -> None:
        await fail(room, profile, *args, **more)
        if profile == "ada":
            await crew.finish("ada", key_of(room_id), "run-1-ada", {
                "state": "aborted", "spentUsage": {"prompt_tokens": 7_000, "completion_tokens": 0}})

    monkeypatch.setattr(service, "_member_error", told_in_between)
    await service.send(room_id, "@ada go on")
    room = await over(service, room_id)
    assert room["usage"]["members"][0]["inputTokens"] >= 1_000
    assert next(m for m in room["usage"]["members"] if m["profile"] == "ada")["inputTokens"] % 10_000 >= 7_000


async def test_an_app_that_was_away_learns_of_a_stop_since(tmp_path: Path) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")
    stopped = service._rooms[room_id]["run"]["id"]
    await service.stop(room_id)
    assert (await service.get(room_id))["runState"]["lastStop"] == stopped
    for _ in range(2):
        await service.send(room_id, "Again")
        room = await over(service, room_id)
        assert room["runState"]["id"] != stopped and room["runState"]["lastStop"] == stopped
    await service.shutdown()
    assert (await Switch().service(tmp_path, Crew()).get(room_id))["runState"]["lastStop"] == stopped


async def test_the_used_hour_is_nobodys_free_talk(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    await service.update(room_id, "Crew", CREW, "council", None, None)
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        (kept,) = connection.execute("SELECT free_talk_json FROM rooms WHERE id = ?", (room_id,)).fetchone()
    assert isinstance(json.loads(kept), list) and rules.load(json.loads(kept)) is None


async def test_a_cost_told_while_the_next_turn_is_written_down_keeps_it_from_being_called(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew, member_timeout=0.05)
    room_id = await group(service)
    persist, told = service._persist, []

    async def late() -> None:
        run = service._rooms[room_id]["run"]
        if not told and run["members"].get("bo", {}).get("state") == "queued":
            told.append(True)
            await crew.finish("ada", key_of(room_id), "run-1-ada", {
                "state": "aborted", "spentUsage": {"prompt_tokens": 750_000, "completion_tokens": 0}})
        await persist()

    monkeypatch.setattr(service, "_persist", late)
    await service.send(room_id, "Discuss")
    room = await over(service, room_id)
    assert told and ended(room)[0] == "budget" and len(crew.sends) == 1


@MODES
async def test_a_second_stop_says_what_became_of_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    crew = Crew({1: None, 2: None, 3: None})
    service = Switch().service(tmp_path, crew)
    room_id = await made(service, mode)
    await service.send(room_id, "First")
    await waiting(service, "run-1-ada")
    persist, held, failures = service._persist, asyncio.Event(), [1]

    async def refused_once() -> None:
        if room_id in service._stopping and failures[0]:
            failures[0] -= 1
            await held.wait()
            raise ProfileHostError("ROOM_STORE_INVALID", "disk full")
        await persist()

    monkeypatch.setattr(service, "_persist", refused_once)
    first = asyncio.create_task(service.stop(room_id))
    await eventually(lambda: room_id in service._stopping)
    second = asyncio.create_task(service.stop(room_id))
    await asyncio.sleep(0.05)
    early = second.done()
    held.set()
    await asyncio.gather(first, second, return_exceptions=True)
    assert not early and second.exception() is None
    assert not service._room_is_running(service._rooms[room_id]) and crew.aborts


async def test_turning_it_off_goes_on_when_the_request_is_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crew = Crew({1: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await waiting(service, "run-1-ada")
    persist, held, failures = service._persist, asyncio.Event(), [1]

    async def refused_once() -> None:
        if room_id in service._stopping and failures[0]:
            failures[0] -= 1
            await held.wait()
            raise ProfileHostError("ROOM_STORE_INVALID", "disk full")
        await persist()

    monkeypatch.setattr(service, "_persist", refused_once)
    # Somebody's own Stop is being stored, and will fail; the switch waits for it.
    stopping = asyncio.create_task(service.stop(room_id))
    await eventually(lambda: room_id in service._stopping)
    asking = asyncio.create_task(service.save_settings({"freeTalk": False}))
    await asyncio.sleep(0.05)
    asking.cancel()
    held.set()
    await asyncio.gather(asking, stopping, return_exceptions=True)
    room = await over(service, room_id)
    await eventually(lambda: bool(crew.aborts))
    assert ended(room)[0] == "stopped" and len(crew.sends) == 1


async def test_an_hour_kept_the_first_way_is_still_only_an_hour(tmp_path: Path) -> None:
    service = Switch().service(tmp_path, Crew())
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await over(service, room_id)
    await service.update(room_id, "Crew", CREW, "council", None, None)
    await service.shutdown()
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        connection.execute("UPDATE rooms SET free_talk_json = '{\"recent\": ' || free_talk_json || '}'")
    again = Switch().service(tmp_path, Crew())
    assert "freeTalk" not in await again.get(room_id) and len(again._rooms[room_id]["talkHour"]) == 6
