"""What one group's bad moment may not do: hide every group, lose or repeat a
reply, spend after Stop, or drop a file somebody put in the conversation."""

from __future__ import annotations

import asyncio
import sqlite3
from pathlib import Path
from typing import Any

import pytest

import flowly.profile_rooms as rooms_module
from flowly.profile_host_contract import ProfileHostError
from flowly.profile_rooms import ProfileRoomService

MEMBERS = ["default", "writer", "ops"]


class Members:
    """Stand-in members: ``replies`` answers each call, or holds it when None."""

    def __init__(self, replies: Any = "fine") -> None:
        self.replies = replies
        self.service: ProfileRoomService | None = None
        self.sends: list[tuple[str, dict[str, Any]]] = []
        self.aborts: list[tuple[str, str]] = []
        self.calls: list[tuple[str, str]] = []

    def reply(self, profile: str, number: int) -> Any:
        return self.replies(profile, number) if callable(self.replies) else self.replies

    async def rpc(self, profile: str, method: str, params: dict[str, Any], _timeout: float) -> Any:
        self.calls.append((profile, method))
        if method == "chat.abort":
            self.aborts.append((profile, params["runId"]))
            return {"ok": True}
        if method != "chat.send":
            return {"ok": True}
        self.sends.append((profile, params))
        run_id = f"run-{len(self.sends)}-{profile}"
        value = self.reply(profile, len(self.sends))
        if value is not None:
            asyncio.get_running_loop().create_task(self.finish(profile, params["sessionKey"], run_id, value))
        return {"runId": run_id}

    async def finish(self, profile: str, session_key: str, run_id: str, value: Any) -> None:
        await asyncio.sleep(0)
        frame = value if isinstance(value, dict) else {"state": "final", "message": {"content": value}}
        assert self.service is not None
        await self.service.handle_profile_event(
            profile, "chat", {"sessionKey": session_key, "runId": run_id, **frame})


def make(tmp_path: Path, members: Members, directory: list[str] | None = None, **options: Any) -> ProfileRoomService:
    service = ProfileRoomService(
        target_rpc=members.rpc, profile_directory=lambda: list(directory if directory is not None else MEMBERS),
        on_event=options.pop("on_event", None), store_path=tmp_path / "rooms.sqlite3", **options,
    )
    members.service = service
    return service


async def eventually(predicate: Any) -> None:
    for _ in range(300):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition did not settle")


async def settled(service: ProfileRoomService, room_id: str) -> None:
    await eventually(lambda: not service._tasks
                     and service._rooms[room_id].get("run", {}).get("state") != "running")


# ── One group cannot hide the others ────────────────────────────────────────


async def test_removing_a_member_that_answered_leaves_every_group_readable(tmp_path: Path) -> None:
    service = make(tmp_path, Members())
    room = await service.create("Crew", MEMBERS)
    await service.send(room["id"], "hello")
    await settled(service, room["id"])
    await service.update(room["id"], "Crew", ["default", "writer"])

    reloaded = make(tmp_path, Members())
    listed = (await reloaded.list())[0]
    assert listed["members"] == ["default", "writer"]
    # What the removed member said is still in the conversation, under its name.
    assert {message.get("profile") for message in listed["messages"]} == {None, *MEMBERS}


async def test_a_store_already_naming_a_removed_member_opens_again(tmp_path: Path) -> None:
    service = make(tmp_path, Members())
    room = await service.create("Crew", MEMBERS)
    await service.send(room["id"], "hello")
    await settled(service, room["id"])
    await service.shutdown()
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        connection.execute("UPDATE rooms SET members_json = '[\"default\",\"writer\"]', watermarks_json = '{}'")

    assert (await make(tmp_path, Members()).list())[0]["members"] == ["default", "writer"]


async def test_deleting_an_agent_leaves_every_group_readable(tmp_path: Path) -> None:
    service = make(tmp_path, Members())
    room = await service.create("Crew", MEMBERS)
    await service.send(room["id"], "hello")
    await settled(service, room["id"])
    await service.remove_profile("ops")
    assert (await make(tmp_path, Members(), ["default", "writer"]).list())[0]["members"] == ["default", "writer"]


async def test_an_agent_gone_from_the_computer_does_not_hide_the_groups(tmp_path: Path) -> None:
    service = make(tmp_path, Members())
    await service.create("Crew", MEMBERS)
    await service.create("Pair", ["default", "writer"])
    # Deleted outside the app, or a crash between the two halves of a delete.
    rooms = await make(tmp_path, Members(), ["default", "writer"]).list()
    assert sorted(room["title"] for room in rooms) == ["Crew", "Pair"]


@pytest.mark.parametrize("reply", ["x" * 40_000, "word " * 14_000, "\U0001f600" * 20_000, "a\x00b"])
async def test_any_reply_can_be_read_back_whole(tmp_path: Path, reply: str) -> None:
    service = make(tmp_path, Members(reply))
    room = await service.create("Crew", ["default", "writer"])
    await service.send(room["id"], "@writer go on")
    await settled(service, room["id"])

    messages = (await make(tmp_path, Members()).list())[0]["messages"]
    said = [message["content"] for message in messages if message["role"] == "assistant"]
    # The apps measure in UTF-16 and refuse a longer message with its whole list.
    assert all(len(text.encode("utf-16-le")) // 2 <= 32_000 for text in said)
    assert "".join("".join(said).split()) == "".join(reply.replace("\x00", "").split())


async def test_a_damaged_group_is_set_aside_and_the_others_open(tmp_path: Path) -> None:
    service = make(tmp_path, Members())
    broken = await service.create("Broken", ["default", "writer"])
    await service.create("Fine", ["default", "writer"])
    await service.shutdown()
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        connection.execute("UPDATE rooms SET mode = 'someday' WHERE title = 'Broken'")

    members = Members()

    async def rpc(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "sessions.list":
            return {"sessions": [{"key": f"desktop:profile-room:{broken['id']}"}]}
        return await members.rpc(profile, method, params, timeout)

    reopened = ProfileRoomService(target_rpc=rpc, profile_directory=lambda: MEMBERS, on_event=None,
                                  store_path=tmp_path / "rooms.sqlite3")
    assert [room["title"] for room in await reopened.list()] == ["Fine"]
    # Set aside, not gone: nothing of it is tidied away, and a write keeps its row.
    assert await reopened.retire_orphaned_sessions("writer") == 0
    await reopened.create("New", ["default", "writer"])
    with sqlite3.connect(tmp_path / "rooms.sqlite3") as connection:
        titles = {row[0] for row in connection.execute("SELECT title FROM rooms")}
    assert titles == {"Broken", "Fine", "New"}


def test_tool_arguments_are_always_whole_json() -> None:
    import json

    raw = {"command": "\x01" * 600, "cmd": "\x01" * 600, "cwd": "\x01" * 600}
    projected = rooms_module._project_arguments("exec", raw)
    assert len(projected) <= 8192
    assert isinstance(json.loads(projected), dict)


async def test_a_file_in_older_history_survives_the_sweep(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import base64

    service = make(tmp_path, Members("ok"))
    room = await service.create("Crew", ["default", "writer"])
    await service.send(room["id"], "@writer look", [{
        "fileName": "plan.txt", "mimeType": "text/plain", "content": base64.b64encode(b"plan").decode()}])
    await settled(service, room["id"])
    media_id = service._rooms[room["id"]]["messages"][0]["attachments"][0]["mediaId"]
    monkeypatch.setattr(rooms_module, "_MAX_MESSAGES", 2)
    monkeypatch.setattr(rooms_module, "_MIN_RESIDENT_MESSAGES", 1)
    await service.send(room["id"], "@writer and now")
    await settled(service, room["id"])
    assert all("attachments" not in message for message in service._rooms[room["id"]]["messages"])

    reopened = make(tmp_path, Members())
    await reopened.retire_orphaned_media()
    assert (tmp_path / "media" / media_id).is_file()


# ── Stop, and writes that fail ──────────────────────────────────────────────


async def test_stop_while_a_reply_is_being_stored_keeps_one_copy(tmp_path: Path) -> None:
    members = Members(lambda profile, _n: "The whole reply" if profile == "writer" else None)
    service = make(tmp_path, members)
    room = await service.create("Crew", ["default", "writer"])
    writing, release = asyncio.Event(), asyncio.Event()
    persist = service._persist

    async def slow() -> None:
        if any(m.get("content") == "The whole reply" for m in service._rooms[room["id"]]["messages"]) \
                and not release.is_set():
            writing.set()
            await release.wait()
        await persist()

    service._persist = slow  # type: ignore[method-assign]
    await service.send(room["id"], "@writer answer")
    await asyncio.wait_for(writing.wait(), 2)
    stopping = asyncio.create_task(service.stop(room["id"]))
    await asyncio.sleep(0.02)
    release.set()
    await stopping
    await settled(service, room["id"])
    replies = [m for m in service._rooms[room["id"]]["messages"] if m["role"] == "assistant"]
    assert [reply["content"] for reply in replies] == ["The whole reply"]


async def test_stop_writes_nothing_for_members_who_had_finished(tmp_path: Path) -> None:
    members = Members(lambda profile, _n: "Done" if profile == "default" else None)
    service = make(tmp_path, members)
    room = await service.create("Crew", ["default", "writer"], "council")
    await service.send(room["id"], "go")
    await eventually(lambda: ("writer", "run-2-writer") in service._waiters)
    await service.stop(room["id"])
    replies = [(m["profile"], m["content"], m.get("aborted", False))
               for m in service._rooms[room["id"]]["messages"] if m["role"] == "assistant"]
    assert replies == [("default", "Done", False), ("writer", "", True)]


async def test_nothing_is_sent_to_a_member_after_stop(tmp_path: Path) -> None:
    members = Members("Done")
    service = make(tmp_path, members)
    room = await service.create("Crew", ["default", "writer"], "council")
    persist, holding, release = service._persist, asyncio.Event(), asyncio.Event()

    async def slow() -> None:
        # The write between "it is this member's turn" and calling the member.
        run = service._rooms.get(room["id"], {}).get("run") or {}
        if (run.get("round") and run.get("state") == "running" and not release.is_set()
                and service._active.get(room["id"]) == {"default"}):
            holding.set()
            await release.wait()
        await persist()

    service._persist = slow  # type: ignore[method-assign]
    await service.send(room["id"], "go")
    await asyncio.wait_for(holding.wait(), 2)
    await service.stop(room["id"])
    release.set()
    await eventually(lambda: not service._tasks)
    assert members.sends == []


async def test_a_message_sent_while_stop_waits_for_the_members_is_answered(tmp_path: Path) -> None:
    members = Members(lambda _p, n: None if n == 1 else "Second answer")
    hold = asyncio.Event()
    service = make(tmp_path, members)
    direct = members.rpc

    async def rpc(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "chat.abort":
            await hold.wait()
        return await direct(profile, method, params, timeout)

    service._target_rpc = rpc
    room = await service.create("Crew", ["default", "writer"])
    await service.send(room["id"], "@writer first")
    await eventually(lambda: bool(service._waiters))
    stopping = asyncio.create_task(service.stop(room["id"]))
    await eventually(lambda: service._rooms[room["id"]]["run"]["state"] == "aborted")
    await asyncio.sleep(0.05)
    await service.send(room["id"], "@writer second")
    await eventually(lambda: service._rooms[room["id"]]["messages"][-1]["content"] == "Second answer")
    hold.set()
    await stopping
    await settled(service, room["id"])
    assert service._rooms[room["id"]]["run"]["state"] == "completed"


async def test_a_reply_the_store_refused_is_asked_for_again(tmp_path: Path) -> None:
    members = Members("An answer")
    service = make(tmp_path, members)
    room = await service.create("Crew", ["default", "writer"])
    persist = service._persist

    async def refuse_the_reply() -> None:
        if any(m["role"] == "assistant" for m in service._rooms[room["id"]]["messages"]):
            raise ProfileHostError("ROOM_STORE_INVALID", "no")
        await persist()

    service._persist = refuse_the_reply  # type: ignore[method-assign]
    await service.send(room["id"], "@writer answer")
    await settled(service, room["id"])
    held = service._rooms[room["id"]]
    assert [m["role"] for m in held["messages"]] == ["user"]
    assert held["watermarks"]["writer"] == 0
    assert held["run"]["members"]["writer"]["state"] == "failed"


async def test_a_refused_write_puts_the_live_window_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    members = Members("An answer")
    service = make(tmp_path, members)
    room = await service.create("Crew", ["default", "writer"])
    await service.send(room["id"], "@writer one")
    await settled(service, room["id"])
    monkeypatch.setattr(rooms_module, "_MAX_MESSAGES", 3)
    monkeypatch.setattr(rooms_module, "_MIN_RESIDENT_MESSAGES", 1)
    await service.send(room["id"], "@default hold")
    await settled(service, room["id"])
    before = [m["content"] for m in service._rooms[room["id"]]["messages"]]
    marks = dict(service._rooms[room["id"]]["watermarks"])
    trimmed = service._rooms[room["id"]]["trimmedCount"]
    persist = service._persist

    async def refuse_the_reply() -> None:
        if service._rooms[room["id"]]["messages"][-1]["role"] == "assistant":
            raise ProfileHostError("ROOM_STORE_INVALID", "no")
        await persist()

    member = {"boundary": 1, "state": "running"}
    service._rooms[room["id"]]["run"]["members"]["writer"] = member
    service._persist = refuse_the_reply  # type: ignore[method-assign]
    with pytest.raises(ProfileHostError):
        await service._commit_member_terminal(
            room["id"], "writer", {"message": {"content": "late"}}, 1, service._epochs[room["id"]])
    assert [m["content"] for m in service._rooms[room["id"]]["messages"]] == before
    assert service._rooms[room["id"]]["watermarks"] == marks
    assert service._rooms[room["id"]]["trimmedCount"] == trimmed


async def test_a_group_that_dissolves_keeps_its_files_until_that_is_stored(tmp_path: Path) -> None:
    import base64

    service = make(tmp_path, Members("ok"))
    room = await service.create("Pair", ["default", "writer"])
    await service.send(room["id"], "@writer look", [{
        "fileName": "plan.txt", "mimeType": "text/plain", "content": base64.b64encode(b"plan").decode()}])
    await settled(service, room["id"])
    media_id = service._rooms[room["id"]]["messages"][0]["attachments"][0]["mediaId"]

    async def refuse() -> None:
        raise ProfileHostError("ROOM_STORE_INVALID", "no")

    service._persist = refuse  # type: ignore[method-assign]
    with pytest.raises(ProfileHostError):
        await service.remove_profile("writer")
    assert (tmp_path / "media" / media_id).is_file()
    assert room["id"] in service._rooms


# ── What an app is shown ────────────────────────────────────────────────────


async def test_the_preview_says_when_a_reply_is_only_a_file(tmp_path: Path) -> None:
    import base64

    service = make(tmp_path, Members())
    room = await service.create("Pair", ["default", "writer"])
    held = service._rooms[room["id"]]
    descriptors, _paths = service._materialize_attachments(room["id"], [{
        "fileName": "plan.txt", "mimeType": "text/plain", "content": base64.b64encode(b"plan").decode()}])
    service._append_message(held, {
        "id": "98654f75-2933-492a-82ee-f639337b4fc3", "role": "assistant", "profile": "writer", "content": "",
        "createdAt": "2026-12-25T00:00:00.000Z", "attachments": descriptors})
    summary = service._public(held, include_messages=False)["latestMessage"]
    # An app refuses an empty reply that carries nothing, and the whole list with it.
    assert [item["fileName"] for item in summary["attachments"]] == ["plan.txt"]


async def test_a_long_reply_still_being_written_never_outgrows_an_app(tmp_path: Path) -> None:
    members = Members(lambda _p, _n: None)
    service = make(tmp_path, members)
    room = await service.create("Pair", ["default", "writer"])
    await service.send(room["id"], "@writer go")
    await eventually(lambda: bool(service._waiters))
    await service.handle_profile_event("writer", "agent", {
        "sessionKey": f"desktop:profile-room:{room['id']}", "runId": "run-1-writer",
        "stream": "assistant", "data": {"text": "\U0001f600" * 20_000}})
    for shape in (service._public(service._rooms[room["id"]]), service._live_patch(room["id"])):
        assert 0 < len(shape["streams"]["writer"].encode("utf-16-le")) // 2 <= 32_000
    await service.stop(room["id"])
