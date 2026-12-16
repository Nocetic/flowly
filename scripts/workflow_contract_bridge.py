#!/usr/bin/env python3
"""The real workflow service on stdin and stdout, for a client's contract test.

    .venv/bin/python scripts/workflow_contract_bridge.py [--in FOLDER]

A client keeps its own reading of the flow (it draws an edit before the host
answers), so the two can drift apart without either one's tests noticing. This
puts the real ``WorkflowService`` (store, engine, scheduler, save checks) behind
a pipe a test can drive. Only what would leave this process is played: an
agent's turn, a delivery, a push. No model, no network, no gateway.

It makes a temporary FLOWLY_HOME (inside ``--in`` when given), which goes when
stdin closes. It never reads or writes ``~/.flowly``.

One JSON object a line. In: ``{"id", "method", "params"}``. Out:

- ``{"id", "result"}`` or ``{"id", "error": {"code", "message", "retryable"}}``,
  an error with exactly what the gateway puts on the wire;
- ``{"event": {...}}``, a ``profile.workflow`` payload. The ones a call caused
  come before its answer, as on the socket;
- ``{"outside": {"kind", ...}}``, what the service asked of the world:
  ``rpc`` (a call to an agent), ``deliver`` or ``notify``.

``profiles.capabilities`` and ``profiles.workflows.*`` are answered as the host
answers the owner. The rest play the other side:

- ``bridge.agent`` ``{method, params}``: the same call made by the agent;
- ``bridge.reply`` ``{sessionKey, text?, answer?, error?}``: ends the turn that
  runs in this conversation;
- ``bridge.event`` ``{sessionKey, event, payload}``: one event of that turn;
- ``bridge.note`` ``{sessionKey, messageId?}``: what the main agent is told with a message;
- ``bridge.world`` ``{agents?, channels?, code?, delivery?}``: the agents there
  are, the main agent's channels, whether code sessions are on, and an error a
  delivery fails with ("" for none).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
HOST_ID = "22222222-2222-4222-8222-222222222222"
MAX_LINE = 8 * 1024 * 1024


class World:
    """What the host would give the service, and what it would carry out for it."""

    def __init__(self, home: Path) -> None:
        self.home = home
        self.enabled = False
        self.agents = ["default", "scout"]
        self.channels: list[str] = ["telegram"]
        self.code = True
        self.delivery = ""
        self.turns: dict[str, tuple[str, str]] = {}  # conversation -> (agent, run id)
        self.history: dict[str, list[dict[str, Any]]] = {}
        self.count = 0
        self.service: Any = None
        self.out = sys.stdout

    def write(self, message: dict[str, Any]) -> None:
        self.out.write(json.dumps(message, ensure_ascii=False) + "\n")
        self.out.flush()

    # ── what the service is given ───────────────────────────────────

    async def on_event(self, payload: dict[str, Any]) -> None:
        self.write({"event": {"hostId": HOST_ID, **payload}})

    async def deliver(self, target: dict[str, Any], text: str, files: list[str]) -> dict[str, Any]:
        self.write({"outside": {"kind": "deliver", "target": target, "text": text, "files": files}})
        if self.delivery:
            return {"delivered": False, "error": self.delivery}
        return {"delivered": True, "where": "here"}

    async def notify(self, kind: str, run: Any, wait: Any, flow_name: str) -> None:
        self.write({"outside": {
            "kind": "notify", "about": kind, "runId": run.id, "waitId": wait.id if wait is not None else "",
            "flowName": flow_name,
        }})

    async def target_rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        from flowly.profile_host_contract import ProfileHostError

        self.write({"outside": {"kind": "rpc", "profile": profile, "method": method, "params": params}})
        key = str(params.get("sessionKey") or "")
        if method == "chat.send":
            self.count += 1
            run_id = f"turn-{self.count}"
            self.turns[key] = (profile, run_id)
            self.history[key] = [*self.history.get(key, []), {"role": "user", "content": params["message"]}]
            return {"runId": run_id, "status": "accepted"}
        if method == "chat.abort":
            if key not in self.turns:
                return {"cancelled": False}
            asyncio.get_running_loop().create_task(self.end(key, {"state": "aborted"}))
            return {"cancelled": True}
        if method == "chat.history":
            return {"messages": self.history.get(key, [])}
        if method in ("exec.approval.resolve", "agent.clarify.resolve", "sessions.delete"):
            return {"ok": True}
        raise ProfileHostError("UNAVAILABLE", f"{method} is not played here.")

    def set_enabled(self, value: bool) -> None:
        self.enabled = value

    def env(self) -> Any:
        from flowly.profile_host import _folder_refusal, _prompt_threat
        from flowly.workflows.validate import CheckEnv

        return CheckEnv(
            profiles=frozenset(self.agents),
            code_ready=lambda profile: "" if self.code else "turn them on in the agent's Access page.",
            folder_allowed=_folder_refusal,
            channel_connected=lambda profile, channel: profile == "default" and channel in self.channels,
            scan=_prompt_threat,
        )

    # ── an agent's turn ─────────────────────────────────────────────

    async def tell(self, key: str, event: str, payload: dict[str, Any]) -> None:
        profile, run_id = self.turns[key]
        await self.service.handle_profile_event(profile, event, {"sessionKey": key, "runId": run_id, **payload})

    async def end(self, key: str, terminal: dict[str, Any]) -> None:
        await self.tell(key, "chat", terminal)
        self.turns.pop(key, None)

    async def reply(self, key: str, text: str, answer: dict[str, Any] | None, error: str) -> None:
        if error:
            await self.end(key, {"state": "error", "errorMessage": error})
            return
        if answer is not None:
            call = {"id": "call-1", "type": "function",
                    "function": {"name": "workflow_answer", "arguments": json.dumps(answer)}}
            self.history[key].append({"role": "assistant", "content": "", "tool_calls": [call]})
        message = {"role": "assistant", "content": text}
        self.history[key].append(message)
        await self.end(key, {"state": "final", "message": message})


async def answer(world: World, method: str, params: dict[str, Any]) -> dict[str, Any]:
    service = world.service
    if method == "profiles.capabilities":
        from flowly.workflows.service import WORKFLOW_EVENT, WORKFLOW_METHODS

        return {
            "version": 2, "hostId": HOST_ID, "methods": ["profiles.capabilities", *WORKFLOW_METHODS],
            "events": ["profile.event", "profile.room", WORKFLOW_EVENT],
            "workflows": {**service.capabilities(), "enabled": world.enabled},
        }
    if method == "bridge.agent":
        return await service.dispatch(params["method"], params["params"], by="agent")
    if method == "bridge.reply":
        await world.reply(params["sessionKey"], params.get("text") or "", params.get("answer"), params.get("error") or "")
        return {}
    if method == "bridge.event":
        await world.tell(params["sessionKey"], params["event"], params["payload"])
        await service.drain()
        return {}
    if method == "bridge.note":
        return {"note": service.chat_note(params["sessionKey"], params.get("messageId") or "")}
    if method == "bridge.world":
        for name in ("agents", "channels", "code", "delivery"):
            if name in params:
                setattr(world, name, params[name])
        return {}
    return {"hostId": HOST_ID, **await service.dispatch(method, params)}


async def serve(world: World) -> None:
    from flowly.cron.service import CronService
    from flowly.profile_host_contract import ProfileHostError
    from flowly.workflows.service import WorkflowService

    async def on_job(job: Any) -> str:
        await world.service.fire(job.payload.workflow_id, job.payload.node_id)
        return ""

    cron = CronService(world.home / "cron" / "jobs.json", on_job=on_job)
    world.service = WorkflowService(
        target_rpc=world.target_rpc,
        profile_directory=lambda: list(world.agents),
        on_event=world.on_event,
        store_path=world.home / "workflows" / "workflows.sqlite3",
        cron=cron,
        deliver=world.deliver,
        notify=world.notify,
        is_enabled=lambda: world.enabled,
        set_enabled=world.set_enabled,
        check_env=world.env,
    )
    await cron.start()
    await world.service.start()

    async def take(request: dict[str, Any]) -> None:
        reply: dict[str, Any] = {"id": request["id"]}
        try:
            reply["result"] = await answer(world, request["method"], request.get("params") or {})
        except ProfileHostError as exc:
            reply["error"] = {"code": exc.code, "message": exc.message, "retryable": exc.retryable}
        except Exception as exc:  # noqa: BLE001 - the test reads it
            reply["error"] = {"code": "INTERNAL", "message": f"{type(exc).__name__}: {exc}", "retryable": False}
        world.write(reply)

    reader = asyncio.StreamReader(limit=MAX_LINE)
    await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(reader), sys.stdin)
    tasks: set[asyncio.Task[None]] = set()
    try:
        while line := await reader.readline():
            task = asyncio.create_task(take(json.loads(line)))
            tasks.add(task)
            task.add_done_callback(tasks.discard)
    finally:
        cron.stop()
        await world.service.shutdown()


def main() -> None:
    parser = argparse.ArgumentParser(description="The real workflow service on stdin and stdout.")
    parser.add_argument("--in", dest="folder", default=None, help="where the temporary home is made")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix="flowly-workflow-contract-", dir=args.folder) as folder:
        home = Path(folder).resolve()
        # Set before anything of Flowly is imported: some of it reads its home then.
        os.environ["FLOWLY_HOME"] = str(home)
        sys.path.insert(0, str(ROOT))
        asyncio.run(serve(World(home)))


if __name__ == "__main__":
    main()
