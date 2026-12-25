#!/usr/bin/env python3
"""Run real free talks on the running local gateway and print what each one did.

    python scripts/free_talk_probe.py --members default,friday,jarvis --yes

It spends real tokens on the members' own models: four conversations of at
most 6 replies each, the last one of 20. It says the ceiling and stops unless
--yes is given.

1. cap       goes on to its end by itself (the limit, or everyone passes)
2. stopped   Stop after two replies; nothing may be said after it
3. failed    one member is stopped in the middle of its answer; it stays
             stopped, and the others go on
4. restarted the gateway is restarted by hand while they talk; it must come
             back "interrupted" and stay quiet for a minute

It makes its own group, deletes it at the end (and one an earlier run could
not delete), and puts the free talk switch back as it was. The members are
started if they were stopped. Prints counts, never what was said (--show prints that too).
The gateway token is read from the local config and only sent to 127.0.0.1.
Exit status 1 when any of the four did not hold.
"""
from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import sys
import time
from pathlib import Path
from urllib.parse import quote

import aiohttp

ROOT = Path(__file__).resolve().parents[1]
TITLE = "Free talk check"
LIMIT = 6
# Six quick answers are over before anybody has restarted a gateway.
LONG_LIMIT = 20
MESSAGE = (
    "A small team sells one app at 5 dollars a month. Half of you argue for a price of 9, half for staying at 5. "
    "Answer each other, two or three sentences at a time, and settle on one price."
)


def gateway_settings(port: int | None) -> tuple[int, str]:
    sys.path.insert(0, str(ROOT))
    from flowly.profile import get_flowly_home

    gateway = json.loads((get_flowly_home() / "config.json").read_text()).get("gateway") or {}
    return port or int(gateway.get("port") or 18790), str(gateway.get("token") or "")


class Gateway:
    def __init__(self, session: aiohttp.ClientSession, port: int, token: str):
        self.session, self.port = session, port
        self.url = f"ws://127.0.0.1:{port}/ws" + (f"?token={quote(token)}" if token else "")
        self.ws: aiohttp.ClientWebSocketResponse | None = None
        self.ids = itertools.count(1)

    async def rpc(self, method: str, params: dict, timeout: float = 60) -> dict:
        if self.ws is None or self.ws.closed:
            self.ws = await self.session.ws_connect(self.url, max_msg_size=40 * 1024 * 1024)
        rpc_id = f"free-talk-{next(self.ids)}"
        frame = {"type": "rpc", "id": rpc_id, "method": method, "params": params}
        try:
            await self.ws.send_json(frame)
        except ConnectionResetError:
            # Closed while nothing was asked. Nothing went out: once more, on a new one.
            self.ws = await self.session.ws_connect(self.url, max_msg_size=40 * 1024 * 1024)
            await self.ws.send_json(frame)
        deadline = time.monotonic() + timeout
        while True:
            message = await asyncio.wait_for(self.ws.receive(), timeout=max(0.1, deadline - time.monotonic()))
            if message.type is not aiohttp.WSMsgType.TEXT:
                raise ConnectionError("the gateway closed the connection")
            data = json.loads(message.data)
            if data.get("type") == "rpc" and data.get("id") == rpc_id:
                if "error" in data:
                    error = data["error"]
                    raise RuntimeError(error.get("code", "ERROR") if isinstance(error, dict) else str(error))
                return data.get("result") or {}


class Probe:
    def __init__(self, gateway: Gateway, show: bool):
        self.gateway, self.show, self.room_id = gateway, show, ""
        self.failures: list[str] = []
        self.total = 0

    async def room(self) -> dict:
        return (await self.gateway.rpc("profiles.rooms.get", {"roomId": self.room_id}))["room"]

    @staticmethod
    def talk(room: dict) -> dict:
        return (room.get("runState") or {}).get("freeTalk") or {}

    def check(self, held: bool, what: str) -> None:
        print(f"   {'ok  ' if held else 'FAIL'} {what}")
        if not held:
            self.failures.append(what)

    async def start(self, name: str) -> float:
        print(f"\n{name}")
        await self.gateway.rpc(
            "profiles.rooms.send",
            {"roomId": self.room_id, "content": MESSAGE},
        )
        return time.monotonic()

    async def rest(self, seconds: int) -> dict:
        """Nothing is done meanwhile, but the connection is kept in use."""
        room = await self.room()
        for _ in range(seconds // 10):
            await asyncio.sleep(10)
            room = await self.room()
        return room

    async def wait(self, until, limit: float, every: float = 1) -> dict:
        deadline = time.monotonic() + limit
        while time.monotonic() < deadline:
            room = await self.room()
            if until(room):
                return room
            await asyncio.sleep(every)
        raise TimeoutError("it did not get there in time")

    def report(self, room: dict, began: float) -> None:
        talk = self.talk(room)
        self.total += int(talk.get("tokens") or 0)
        print(
            f"   end={talk.get('endReason') or '-'} replies={talk.get('replies')} turns={talk.get('turns')} "
            f"tokens={int(talk.get('tokens') or 0):,} seconds={time.monotonic() - began:.0f}"
        )
        if self.show:
            messages = room.get("messages") or []
            last = max((i for i, m in enumerate(messages) if m.get("role") == "user"), default=0)
            for message in messages[last:]:
                print(f"     {message.get('profile') or 'you'}: {message.get('content')}")

    async def to_the_end(self) -> None:
        began = await self.start("1. on to its end")
        room = await self.wait(lambda r: not r.get("running"), 1_000)
        self.report(room, began)
        talk = self.talk(room)
        self.check(talk.get("turns", 99) <= LIMIT, f"never more than {LIMIT} turns")
        self.check(talk.get("endReason") in {"cap", "quiet", "circling", "needs_user"}, "ended by itself, with a reason")
        self.check(int(talk.get("tokens") or 0) > 0, "its tokens were counted")

    async def stopped(self) -> None:
        began = await self.start("2. stopped by hand after two replies")
        room = await self.wait(lambda r: self.talk(r).get("replies", 0) >= 2 or not r.get("running"), 700)
        await self.gateway.rpc("profiles.rooms.stop", {"roomId": self.room_id, "runId": room["runState"]["id"]}, 90)
        room = await self.wait(lambda r: not r.get("running"), 60)
        self.report(room, began)
        self.check(self.talk(room).get("endReason") == "stopped", "says it was stopped")
        later = await self.rest(30)
        self.check(later["messageCount"] == room["messageCount"] and not later.get("running"), "nothing said in the 30 seconds after")
        self.check(self.talk(later).get("tokens") == self.talk(room).get("tokens"), "nothing spent after")

    async def member_fails(self, victim: str) -> None:
        began = await self.start(f"3. {victim} is stopped in the middle of its answer")

        def state(room: dict) -> str:
            return str(((room["runState"].get("members") or {}).get(victim) or {}).get("state"))

        await self.wait(lambda r: state(r) == "running" or not r.get("running"), 700, every=0.1)
        await asyncio.sleep(0.5)
        room = await self.room()
        try:
            if state(room) != "running":
                return self.check(False, f"{victim} was answering when it was stopped (nothing was tried: run --only 3)")
            await self.gateway.rpc("profiles.stop", {"name": victim}, 60)
            room = await self.wait(lambda r: not r.get("running"), 1_000)
            self.report(room, began)
            print(f"   {victim} ended as {state(room)}")
            self.check(state(room) == "failed", f"{victim} was not called again")
            self.check(self.talk(room).get("endReason") in {"cap", "quiet", "circling", "needs_user"}, "the others went on to an end")
            self.check(self.talk(room).get("turns", 99) <= LIMIT, f"never more than {LIMIT} turns")
        finally:
            await self.gateway.rpc("profiles.connect", {"name": victim}, 90)

    async def restarted(self) -> None:
        room = await self.room()
        await self.gateway.rpc("profiles.rooms.update", {
            "roomId": self.room_id, "title": TITLE, "members": room["members"],
            "mode": "council", "freeTalk": {"replyLimit": LONG_LIMIT},
        })
        if sys.stdin.isatty():
            print("\nNext the gateway is restarted while they talk. Have its window at hand.")
            await asyncio.to_thread(input, "Press Enter to start the talk, then restart the gateway when told: ")
        began = await self.start("4. the gateway is restarted while they talk")
        room = await self.wait(lambda r: self.talk(r).get("replies", 0) >= 1 or not r.get("running"), 700)
        said = room["messageCount"]
        print("\a   >>> NOW: Ctrl+C in the gateway's window, then start it the same way. Waiting…")
        gone = False
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            try:
                room = await self.room()
                if gone:
                    break
                if not room.get("running"):
                    self.report(room, began)
                    return self.check(False, "they were still talking when it was restarted (nothing was tried: run --only 4)")
                said = room["messageCount"]
            except Exception:  # noqa: BLE001 - down is what is waited for, then up
                gone = True
                self.gateway.ws = None
            await asyncio.sleep(1)
        else:
            return self.check(False, "the gateway came back")
        self.report(room, began)
        self.check(self.talk(room).get("endReason") == "interrupted" and not room.get("running"), "came back as interrupted")
        self.check(room["messageCount"] >= said, "every reply that was stored is still there")
        later = await self.rest(60)
        self.check(later["messageCount"] == room["messageCount"] and not later.get("running"), "stayed quiet for a minute")


async def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--members", required=True, help="two to six agents, by id, separated by commas")
    parser.add_argument("--port", type=int)
    parser.add_argument("--only", default="1234", help="which of the four to run, e.g. 12")
    parser.add_argument("--show", action="store_true", help="print what was said")
    parser.add_argument("--yes", action="store_true", help="spend the tokens")
    args = parser.parse_args()
    members = [name.strip() for name in args.members.split(",") if name.strip()]
    limits = [LONG_LIMIT if number == "4" else LIMIT for number in args.only]
    print(f"At most {sum(limits)} replies; Core stops a talk at {125_000:,} tokens for each of its replies.")
    if not args.yes:
        print("Nothing was run. Add --yes to run it.")
        return 2
    port, token = gateway_settings(args.port)
    async with aiohttp.ClientSession() as session:
        gateway = Gateway(session, port, token)
        offer = (await gateway.rpc("profiles.capabilities", {})).get("roomFreeTalk")
        if not offer:
            print("This gateway does not have free talk: it runs an older Core.")
            return 1
        if not offer["enabled"]:
            await gateway.rpc("profiles.rooms.settings.set", {"freeTalk": True})
        probe = Probe(gateway, args.show)
        steps = {"1": probe.to_the_end, "2": probe.stopped, "3": lambda: probe.member_fails(named[-1]), "4": probe.restarted}
        named = [name for name in members if name != "default"]
        try:
            for left in (await gateway.rpc("profiles.rooms.list", {"includeMessages": False}))["rooms"]:
                if left["title"] == TITLE and not left.get("running"):
                    await gateway.rpc("profiles.rooms.delete", {"roomId": left["id"]})
            for name in named:
                await gateway.rpc("profiles.connect", {"name": name}, 90)
            probe.room_id = (await gateway.rpc("profiles.rooms.create", {
                "title": TITLE, "members": members, "mode": "council", "freeTalk": {"replyLimit": LIMIT},
            }))["room"]["id"]
            for number in args.only:
                if number not in steps or (number == "3" and not named):
                    continue
                try:
                    await steps[number]()
                except Exception as error:  # noqa: BLE001 - said, and the next one still runs
                    probe.check(False, f"{type(error).__name__}: {error}")
                    await gateway.rpc("profiles.rooms.stop", {"roomId": probe.room_id}, 90)
        except Exception as error:  # noqa: BLE001 - say it, then clean up
            probe.failures.append(f"{type(error).__name__}: {error}")
            print(f"   FAIL {probe.failures[-1]}")
        finally:
            for method, params in [
                ("profiles.rooms.stop", {"roomId": probe.room_id}),
                ("profiles.rooms.delete", {"roomId": probe.room_id}),
                *([] if offer["enabled"] else [("profiles.rooms.settings.set", {"freeTalk": False})]),
            ]:
                if probe.room_id or method.endswith("settings.set"):
                    try:
                        await gateway.rpc(method, params, 90)
                    except Exception as error:  # noqa: BLE001
                        print(f"   {method}: {error}")
    print(f"\nTokens counted in all: {probe.total:,}. " + ("All held." if not probe.failures else f"{len(probe.failures)} did not hold."))
    return 1 if probe.failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
