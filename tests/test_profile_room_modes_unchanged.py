"""Together and In sequence, word for word and turn for turn.

Written against the code before free talk existed and passing on both: the new
kind of group must not move anything in the two that were there.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from flowly.profile_rooms import ProfileRoomService

CREW = ["default", "writer"]
PANEL = """You are Ada, participating in the local group "Crew".
This is one independent response in a shared group conversation. Other selected members may be composing responses to the same user turn in parallel.
Reply to the group directly and conversationally. Build on the visible history, contribute your own useful perspective, and avoid restating points already present.
Mention @user only when you genuinely need the user to decide or clarify something. Always return one real response for a turn you were selected for.
Never expose private conversations or claim that profile directories are shared.

New group messages:
User: Review this"""
COUNCIL = """You are Bo, participating in the local group "Crew".
This is a bounded, sequential council. You can see contributions made before your turn.
Add only new, useful information. If you have nothing material to add, reply exactly (pass).
You may mention another visible group member by @name when their next-round review is genuinely useful.
Mention @user only when the user must decide or clarify something.
Never expose private conversations or claim that profile directories are shared.

New council messages:
User: Review this

Ada: One"""


async def run(tmp_path: Path, mode: str, replies: list[str]) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, Any]]:
    sends: list[tuple[str, dict[str, Any]]] = []

    async def rpc(profile: str, method: str, params: dict[str, Any], _timeout: float) -> Any:
        if method != "chat.send":
            return {"ok": True}
        sends.append((profile, params))
        run_id, text = f"run-{len(sends)}", replies[len(sends) - 1]

        async def finish() -> None:
            await asyncio.sleep(0)
            await service.handle_profile_event(profile, "chat", {
                "sessionKey": params["sessionKey"], "runId": run_id, "state": "final", "message": {"content": text}})

        asyncio.get_running_loop().create_task(finish())
        return {"runId": run_id}

    service = ProfileRoomService(
        target_rpc=rpc, profile_directory=lambda: CREW, profile_labels=lambda: {"default": "Ada", "writer": "Bo"},
        on_event=None, store_path=tmp_path / "rooms.sqlite3")
    room = await service.create("Crew", CREW, mode)
    await service.send(room["id"], "Review this")
    for _ in range(300):
        if not service._tasks:
            break
        await asyncio.sleep(0.01)
    return sends, await service.get(room["id"])


async def test_together(tmp_path: Path) -> None:
    sends, room = await run(tmp_path, "panel", ["One", "Two"])
    assert [profile for profile, _ in sends] == CREW and sends[0][1]["message"] == PANEL
    assert [params["disabledTools"] for _, params in sends] == [
        ["message_profile"], ["message_profile", "board_add", "board_update", "board_run"]]
    assert all("allowedTools" not in params and "groupTalk" not in params for _, params in sends)
    assert (room["runState"]["state"], room["runState"]["round"], room["runState"]["turnCount"]) == ("completed", 0, 0)


async def test_in_sequence(tmp_path: Path) -> None:
    sends, room = await run(tmp_path, "council", ["One", "Two", "Three", "(pass)"])
    assert sends[1][1]["message"] == COUNCIL
    assert [profile for profile, _ in sends] == ["default", "writer", "default", "writer"]
    assert [message["content"] for message in room["messages"]] == ["Review this", "One", "Two", "Three"]
    assert sends[2][1]["idempotencyKey"].endswith("-c2-3-default")
    assert all("allowedTools" not in params and "groupTalk" not in params for _, params in sends)
    assert (room["runState"]["round"], room["runState"]["turnCount"]) == (3, 4)
