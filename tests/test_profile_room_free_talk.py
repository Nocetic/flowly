"""A group whose agents go on talking among themselves after one message.

Stand-in members answer at once. What is checked is what may not go wrong with
nobody watching: who is called, how often, what ends it, and what is left when
something fails halfway.
"""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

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
    assert ended(room) == ("budget", "completed") and len(crew.sends) == 3
    assert room["runState"]["freeTalk"]["resumeAt"] == ""


async def test_a_member_that_reports_no_tokens_does_not_talk_for_free(tmp_path: Path) -> None:
    crew = Crew({1: said("one", 300_000), 2: said("two", None), 3: said("three", None)})
    room = await talk(tmp_path, crew)
    assert ended(room)[0] == "budget" and len(crew.sends) == 3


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
    await eventually(lambda: bool(service._waiters))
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
    await eventually(lambda: bool(service._waiters))
    with pytest.raises(ProfileHostError) as refused:
        await service.send(room_id, "look", [{"fileName": "a.txt", "mimeType": "text/plain", "content": "YQ=="}])
    assert refused.value.code == "ROOM_BUSY"
    await service.stop(room_id)


async def test_stop_ends_it_and_keeps_what_was_written(tmp_path: Path) -> None:
    crew = Crew({3: None})
    service = Switch().service(tmp_path, crew)
    room_id = await group(service)
    await service.send(room_id, "Discuss")
    await eventually(lambda: bool(service._waiters))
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
    await eventually(lambda: bool(service._waiters))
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
    await eventually(lambda: bool(service._waiters))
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
    await eventually(lambda: bool(service._waiters))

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
