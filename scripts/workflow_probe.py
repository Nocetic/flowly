#!/usr/bin/env python3
"""Run workflows end to end against a running gateway, as the apps do.

Over the gateway's socket, with the owner's RPCs (``profiles.workflows.*``)
and the ``profile.workflow`` events, it:

1. turns workflows on (``settings.set``), remembering how it found them;
2. creates a flow from ``steps``: an agent step on ``--agent`` with a
   ``yes_no`` answer field whose answer is fixed ("Is 7 greater than 3?"),
   a check by that field, and an ask on the check's ``yes`` way out;
3. runs it as a **trial** and checks the record: the agent step ``done``
   with the field, the check took ``yes``, the ask ``waiting`` with its
   question; answers the ask, checks the run ``done`` and that a second
   answer is refused (``ALREADY_ANSWERED``);
4. reads a cut output through ``runs.file`` when a step cut one, otherwise
   checks that ``runs.file`` refuses a path the step does not name;
5. runs a trial agent step asked to send a message with the ``message``
   tool, and checks in the step's own conversation that the call was
   refused (the tool never ran, so nothing was sent); when the agent does
   not call the tool there is nothing to observe and it says so;
6. runs a **live** flow with a ``send`` to the owner's devices and says
   whether a phone took it (no phone is not a failure).

At the end it deletes the flows it made (unless ``--keep``) and puts the
switch back as it found it. One line a step; the last line is ``PASS`` or
``FAIL: <why>``; the exit status is 0 or 1.

It spends model turns of ``--agent`` (two short ones, three with a repair):
run it by hand only. Step 6 pushes a real notification to the owner's
phones when the gateway is signed in to a Flowly account.

    uv run python scripts/workflow_probe.py                    # the gateway of FLOWLY_HOME
    uv run python scripts/workflow_probe.py --port 54004 --agent default --keep

The port and token are read from ``$FLOWLY_HOME/config.json`` unless given;
the token is sent only to 127.0.0.1 and never printed. Agent steps take no
model of their own: they run on the agent's own model.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import itertools
import json
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import aiohttp

ROOT = Path(__file__).resolve().parents[1]

RUN_TIMEOUT_S = 300.0
POLL_S = 3.0
RPC_TIMEOUT_S = 90.0
ENDED = ("done", "failed", "stopped", "skipped")
SESSION_PREFIX = "desktop:profile-flow:"
TRIAL_REFUSED = "this is a trial run"  # flowly.agent.tools.effects.TRIAL_REFUSAL
QUESTION = "Workflow probe: go on?"
CHOICES = [{"id": "go", "label": "Go"}, {"id": "halt", "label": "Halt"}]
DEVICES_TEXT = "Flowly workflow probe: a live send to your devices. You can ignore this."


class ProbeError(Exception):
    """The first failing check; its text is the ``FAIL:`` line."""


class RpcError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def say(mark: str, text: str) -> None:
    print(f"{mark:<5} {text}", flush=True)


def expect(condition: bool, why: str) -> None:
    if not condition:
        raise ProbeError(why)


def gateway_settings(port: int | None, token: str | None) -> tuple[int, str]:
    sys.path.insert(0, str(ROOT))
    from flowly.profile import get_flowly_home

    path = get_flowly_home() / "config.json"
    config = json.loads(path.read_text()) if path.exists() else {}
    gateway = config.get("gateway") or {}
    return port or int(gateway.get("port") or 18790), token if token is not None else str(gateway.get("token") or "")


class Gateway:
    """One socket: RPC replies by id, ``profile.workflow`` events into a list."""

    def __init__(self, ws: aiohttp.ClientWebSocketResponse) -> None:
        self.ws = ws
        self.ids = itertools.count(1)
        self.pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.events: list[dict[str, Any]] = []
        self.changed = asyncio.Event()
        self.reader = asyncio.create_task(self._read())

    async def _read(self) -> None:
        async for frame in self.ws:
            if frame.type != aiohttp.WSMsgType.TEXT:
                continue
            try:
                message = json.loads(frame.data)
            except ValueError:
                continue
            if message.get("type") == "rpc":
                future = self.pending.pop(str(message.get("id") or ""), None)
                if future is not None and not future.done():
                    future.set_result(message)
            elif message.get("type") == "event" and message.get("event") == "profile.workflow":
                data = message.get("data")
                if isinstance(data, dict):
                    self.events.append(data)
                    self.changed.set()
        for future in self.pending.values():
            if not future.done():
                future.set_exception(ConnectionError("the gateway closed the socket"))

    async def rpc(self, method: str, params: dict[str, Any], timeout: float = RPC_TIMEOUT_S) -> dict[str, Any]:
        rpc_id = f"wf-probe-{next(self.ids)}"
        future: asyncio.Future[dict[str, Any]] = asyncio.get_running_loop().create_future()
        self.pending[rpc_id] = future
        await self.ws.send_json({"type": "rpc", "id": rpc_id, "method": method, "params": params})
        message = await asyncio.wait_for(future, timeout=timeout)
        if "error" in message:
            error = message["error"]
            if isinstance(error, dict):
                raise RpcError(str(error.get("code") or "ERROR"), str(error.get("message") or ""))
            raise RpcError("ERROR", str(error))
        result = message.get("result")
        return result if isinstance(result, dict) else {}

    async def close(self) -> None:
        await self.ws.close()
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)


class Probe:
    def __init__(self, gateway: Gateway, agent: str) -> None:
        self.gw = gateway
        self.agent = agent
        self.flows: list[str] = []
        self.turns = 0  # agent turns started (attempts of agent steps)

    # ── helpers ─────────────────────────────────────────────────────

    async def create(self, name: str, steps: list[dict[str, Any]]) -> dict[str, Any]:
        view = (await self.gw.rpc("profiles.workflows.create", {"name": name, "steps": steps}))["workflow"]
        self.flows.append(view["id"])
        errors = [p for p in view.get("problems", []) if p.get("level") == "error"]
        expect(not errors, f'flow "{name}" has save errors: {[p.get("message") for p in errors]}')
        warnings = [p.get("message") for p in view.get("problems", []) if p.get("level") != "error"]
        say("ok", f'created "{name}" ({len(view["nodes"])} steps, revision {view["revision"]})'
                  + (f"; warnings: {warnings}" if warnings else ""))
        return view

    async def settle(self, run_id: str, done: Callable[[dict[str, Any]], bool],
                     timeout: float = RUN_TIMEOUT_S) -> tuple[dict[str, Any], int]:
        """The run once ``done(run)`` or it ended; ``(run view, events seen for it)``."""
        deadline = time.monotonic() + timeout
        seen = 0
        cursor = 0
        run: dict[str, Any] = {}
        next_poll = 0.0
        while True:
            for event in self.gw.events[cursor:]:
                if event.get("runId") == run_id and isinstance(event.get("run"), dict):
                    seen += 1
                    run = event["run"]
            cursor = len(self.gw.events)
            now = time.monotonic()
            if now >= next_poll:
                # The record is the truth; events only wake the probe sooner.
                run = (await self.gw.rpc("profiles.workflows.runs.get", {"runId": run_id}))["run"]
                next_poll = now + POLL_S
            if run and (done(run) or run.get("status") in ENDED):
                return run, seen
            if now >= deadline:
                raise ProbeError(f"run {run_id} did not settle in {int(timeout)} s (status {run.get('status')})")
            self.gw.changed.clear()
            try:
                await asyncio.wait_for(self.gw.changed.wait(), timeout=max(0.1, min(POLL_S, next_poll - now)))
            except asyncio.TimeoutError:
                pass
            if self.gw.events[cursor:]:
                next_poll = 0.0  # read the record right after an event

    async def full_step(self, run_id: str, node_id: str) -> dict[str, Any]:
        return (await self.gw.rpc("profiles.workflows.runs.step", {"runId": run_id, "nodeId": node_id}))["step"]

    @staticmethod
    def by_ref(view: dict[str, Any]) -> dict[str, str]:
        return {node["ref"]: node["id"] for node in view["nodes"]}

    @staticmethod
    def row(run: dict[str, Any], node_id: str) -> dict[str, Any]:
        for step in run.get("steps", []):
            if step.get("nodeId") == node_id:
                return step
        raise ProbeError(f"run {run.get('id')} has no row for step {node_id}")

    def count_turns(self, run: dict[str, Any], view: dict[str, Any]) -> None:
        agents = {n["id"] for n in view["nodes"] if n["kind"] == "agent"}
        self.turns += sum(int(s.get("attempt") or 0) for s in run.get("steps", []) if s.get("nodeId") in agents)

    # ── the steps ───────────────────────────────────────────────────

    async def yes_no_flow(self) -> None:
        view = await self.create("Workflow probe: yes/no", [
            {"ref": "judge", "kind": "agent", "name": "Judge",
             "config": {"profile": self.agent,
                        "task": "Is 7 greater than 3? Answer the field.",
                        "answer": [{"name": "bigger", "type": "yes_no"}]}},
            {"ref": "gate", "kind": "check", "name": "Bigger?",
             "config": {"ref": "judge", "field": "bigger", "is": True}},
            {"ref": "confirm", "kind": "ask", "name": "Confirm", "after": "gate", "port": "yes",
             "config": {"question": QUESTION, "choices": CHOICES}},
        ])
        ids = self.by_ref(view)
        expect({"judge", "gate", "confirm"} <= set(ids), f"the flow lost a step: {sorted(ids)}")
        expect(any(n["kind"] == "when" for n in view["nodes"]), "no manual start was put before the first step")

        started = (await self.gw.rpc("profiles.workflows.run", {"id": view["id"], "mode": "trial"}))["run"]
        run_id = started["id"]
        expect(started.get("mode") == "trial", f"the run is not a trial: {started.get('mode')}")
        say("ok", f"trial run {run_id} started ({started['status']})")

        run, seen = await self.settle(run_id, lambda r: r.get("status") == "waiting")
        self.count_turns(run, view)
        expect(run["status"] == "waiting",
               f"trial run should wait on the ask, it is {run['status']}: {run.get('error') or ''}".strip())
        expect(seen > 0, "no profile.workflow event arrived for the run")
        say("ok", f"run waits on the owner ({seen} profile.workflow events for it)")

        judge = await self.full_step(run_id, ids["judge"])
        expect(judge["status"] == "done", f"agent step is {judge['status']}: {judge.get('error')}")
        fields = (judge.get("output") or {}).get("fields") or {}
        expect(fields.get("bigger") is True, f"agent step answered bigger={fields.get('bigger')!r}, expected true")
        say("ok", f"agent step done, bigger=true (attempt {judge['attempt']})")

        gate = self.row(run, ids["gate"])
        expect(gate["status"] == "done" and gate.get("port") == "yes",
               f"check is {gate['status']} on port {gate.get('port')!r}, expected done on yes")
        say("ok", f"check took the yes way out ({gate.get('preview')})")

        confirm = self.row(run, ids["confirm"])
        expect(confirm["status"] == "waiting", f"ask step is {confirm['status']}, expected waiting")
        waits = [w for w in run.get("waits", []) if w.get("nodeId") == ids["confirm"]]
        expect(len(waits) == 1 and waits[0].get("kind") == "ask" and waits[0].get("question") == QUESTION,
               f"expected one open ask with the question, got {waits}")
        expect([c.get("id") for c in waits[0].get("choices", [])] == [c["id"] for c in CHOICES],
               f"the ask's choices are {waits[0].get('choices')}")
        say("ok", "ask step waiting with its question and choices")

        answered = (await self.gw.rpc("profiles.workflows.answer",
                                      {"waitId": waits[0]["id"], "choice": "go"}))["run"]
        run, _seen = await self.settle(run_id, lambda r: r.get("status") in ENDED)
        expect(run["status"] == "done", f"after the answer the run is {run['status']}: {run.get('error')}")
        confirm = self.row(run, ids["confirm"])
        expect(confirm["status"] == "done" and confirm.get("port") == "go",
               f"ask step is {confirm['status']} on {confirm.get('port')!r}, expected done on go")
        expect(not run.get("waits"), f"the done run still has open waits: {run.get('waits')}")
        say("ok", f"answered go: run done (answer returned {answered['status']})")

        try:
            await self.gw.rpc("profiles.workflows.answer", {"waitId": waits[0]["id"], "choice": "halt"})
        except RpcError as exc:
            expect(exc.code == "ALREADY_ANSWERED", f"a second answer was refused with {exc.code}, not ALREADY_ANSWERED")
            say("ok", "a second answer is refused: ALREADY_ANSWERED")
        else:
            raise ProbeError("a second answer to the same ask was accepted")

        await self.file_window(run_id, [ids["judge"], ids["gate"], ids["confirm"]])

    async def file_window(self, run_id: str, node_ids: list[str]) -> None:
        """``runs.file`` on a cut output when there is one; else it must refuse an unnamed path."""
        for node_id in node_ids:
            step = await self.full_step(run_id, node_id)
            output = step.get("output") or {}
            named = [p for p in output.get("files") or [] if isinstance(p, str)]
            marker = "[Cut here: the full text ("
            text = str(output.get("text") or "")
            if marker in text:
                named.append(text.rsplit(" is in the file ", 1)[-1].rstrip("]").strip())
            if not named:
                continue
            window = (await self.gw.rpc("profiles.workflows.runs.file", {
                "runId": run_id, "nodeId": node_id, "path": named[0], "offset": 0, "length": 4096,
            }))["file"]
            data = base64.b64decode(window["data"])
            expect(window["size"] > 0 and len(data) == window["length"] > 0,
                   f"runs.file read nothing from {named[0]}: {window}")
            say("ok", f"runs.file read {window['length']} of {window['size']} bytes of {Path(named[0]).name}")
            return
        bogus = "/nonexistent/workflow-probe.txt"
        try:
            await self.gw.rpc("profiles.workflows.runs.file", {"runId": run_id, "nodeId": node_ids[0], "path": bogus})
        except RpcError as exc:
            expect(exc.code == "NOT_FOUND", f"runs.file on an unnamed path answered {exc.code}, not NOT_FOUND")
            say("skip", "no step cut its output; runs.file refuses a path the step does not name (NOT_FOUND)")
            return
        raise ProbeError("runs.file served a path the step does not name")

    async def trial_refusal(self) -> None:
        view = await self.create("Workflow probe: trial send", [
            {"ref": "tell", "kind": "agent", "name": "Tell",
             "config": {"profile": self.agent,
                        "task": ('Call the "message" tool once, with content "Workflow probe message", '
                                 'channel "telegram" and chat_id "424242". Do not call any other tool. '
                                 "Then reply with the exact text the tool returned.")}},
        ])
        node_id = self.by_ref(view)["tell"]
        run_id = (await self.gw.rpc("profiles.workflows.run", {"id": view["id"], "mode": "trial"}))["run"]["id"]
        run, _seen = await self.settle(run_id, lambda r: r.get("status") in ENDED)
        self.count_turns(run, view)
        expect(run["status"] == "done", f"trial send run is {run['status']}: {run.get('error')}")
        history = await self.gw.rpc("chat.history", {"sessionKey": f"{SESSION_PREFIX}{run_id}:{node_id}"})
        messages = [m for m in history.get("messages") or [] if isinstance(m, dict)]
        call_ids: list[str] = []
        for message in messages:
            for call in message.get("tool_calls") or [] if message.get("role") == "assistant" else []:
                function = call.get("function") if isinstance(call, dict) else None
                if isinstance(function, dict) and function.get("name") == "message":
                    call_ids.append(str(call.get("id") or ""))
        if not call_ids:
            step = await self.full_step(run_id, node_id)
            say("skip", "the agent did not call the message tool, so the trial refusal was not observed "
                        f"(reply: {str((step.get('output') or {}).get('text') or '')[:120]!r})")
            return
        results = [m for m in messages if m.get("role") == "tool" and str(m.get("tool_call_id") or "") in call_ids]
        expect(len(results) == len(call_ids), f"{len(call_ids)} message calls but {len(results)} tool results")
        refused = [TRIAL_REFUSED in str(m.get("content") or "").lower() for m in results]
        expect(all(refused), f"a message call in a trial was not refused: {[str(m.get('content'))[:160] for m in results]}")
        say("ok", f"trial: {len(call_ids)} message call(s) refused before the tool ran; nothing was sent")

    async def live_devices(self) -> None:
        view = await self.create("Workflow probe: live send", [
            {"ref": "notify", "kind": "send", "name": "Notify",
             "config": {"target": {"kind": "devices"}, "text": DEVICES_TEXT}},
        ])
        node_id = self.by_ref(view)["notify"]
        started = (await self.gw.rpc("profiles.workflows.run", {"id": view["id"], "mode": "live"}))["run"]
        expect(started.get("mode") == "live", f"the run is not live: {started.get('mode')}")
        run, _seen = await self.settle(started["id"], lambda r: r.get("status") in ENDED, timeout=120.0)
        step = await self.full_step(started["id"], node_id)
        if run["status"] == "done":
            detail = (step.get("output") or {}).get("detail") or {}
            expect(detail.get("sent") is True, f"live send done but not marked sent: {detail}")
            say("ok", f"live send delivered: a phone took it ({detail.get('where')})")
            return
        expect(run["status"] == "failed" and step["status"] == "failed",
               f"live send run is {run['status']} with the step {step['status']}: {run.get('error')}")
        expect(bool(step.get("error")), "the failed send step says no reason")
        say("info", f"live send ran; no phone took it: {step['error']}")

    async def cleanup(self, keep: bool, was_enabled: bool | None) -> list[str]:
        problems: list[str] = []
        if not keep:
            for flow_id in self.flows:
                try:
                    await self.gw.rpc("profiles.workflows.delete", {"id": flow_id})
                except Exception as exc:  # noqa: BLE001 - cleanup reports, it goes on
                    problems.append(f"could not delete flow {flow_id}: {exc}")
            if self.flows and not problems:
                say("ok", f"deleted the {len(self.flows)} flows it made")
        elif self.flows:
            say("info", f"kept flows: {', '.join(self.flows)}")
        if was_enabled is not None:
            try:
                now = (await self.gw.rpc("profiles.workflows.settings.get", {})).get("enabled")
                if now != was_enabled:
                    await self.gw.rpc("profiles.workflows.settings.set", {"enabled": was_enabled})
                say("ok", f"workflows switched back {'on' if was_enabled else 'off'}, as found")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"could not restore the workflows switch: {exc}")
        return problems


async def main() -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--port", type=int, help="the gateway's port (default: from FLOWLY_HOME's config)")
    parser.add_argument("--token", help="the gateway's token (default: from FLOWLY_HOME's config)")
    parser.add_argument("--agent", default="default", help="the agent that runs the agent steps")
    parser.add_argument("--keep", action="store_true", help="keep the flows it made")
    parser.add_argument("--no-live", action="store_true", help="skip the live send to the owner's devices")
    args = parser.parse_args()

    port, token = gateway_settings(args.port, args.token)
    url = f"ws://127.0.0.1:{port}/ws" + (f"?token={quote(token)}" if token else "")
    failure = ""
    was_enabled: bool | None = None
    started = time.monotonic()
    async with aiohttp.ClientSession() as session:
        try:
            ws = await session.ws_connect(url, max_msg_size=40 * 1024 * 1024)
        except aiohttp.ClientError as exc:
            print(f"FAIL: cannot reach the gateway on 127.0.0.1:{port}: {exc}", flush=True)
            return 1
        gateway = Gateway(ws)
        probe = Probe(gateway, args.agent)
        try:
            capabilities = await gateway.rpc("profiles.capabilities", {})
            workflows = capabilities.get("workflows") or {}
            expect("profiles.workflows.runs.file" in (workflows.get("methods") or []),
                   "the gateway's profile host does not serve workflows")
            expect("profile.workflow" in (capabilities.get("events") or []), "profile.workflow is not an event here")
            say("ok", f"gateway on port {port} serves workflows (host {capabilities.get('hostId')})")
            agents = [p.get("name") for p in (await gateway.rpc("profiles.list", {})).get("profiles") or []]
            expect(args.agent in agents or args.agent == "default", f'there is no agent "{args.agent}" ({agents})')

            was_enabled = bool((await gateway.rpc("profiles.workflows.settings.get", {})).get("enabled"))
            turned = (await gateway.rpc("profiles.workflows.settings.set", {"enabled": True})).get("enabled")
            expect(turned is True, "workflows did not turn on")
            say("ok", f"workflows on (found {'on' if was_enabled else 'off'})")

            await probe.yes_no_flow()
            await probe.trial_refusal()
            if args.no_live:
                say("skip", "live send to devices (--no-live)")
            else:
                await probe.live_devices()
        except ProbeError as exc:
            failure = str(exc)
        except RpcError as exc:
            failure = f"an RPC was refused: {exc}"
        except Exception as exc:  # noqa: BLE001 - a probe reports, it does not raise
            failure = f"{type(exc).__name__}: {exc}"
        finally:
            problems = await probe.cleanup(args.keep, was_enabled)
            await gateway.close()
        say("info", f"agent turns: {probe.turns}; {round(time.monotonic() - started)} s")
    if not failure and problems:
        failure = "; ".join(problems)
    print("PASS" if not failure else f"FAIL: {failure}", flush=True)
    return 0 if not failure else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
