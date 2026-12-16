#!/usr/bin/env python3
"""Change a workflow from its own conversation on the person's real Claude Code.

    .venv/bin/python scripts/claude_code_workflow_probe.py

The tests of this path (``tests/test_claude_code_workflows.py``) use a fake
``claude``. This one asks the real one what a fake cannot answer: whether
Claude Code finds and calls the ``workflow`` tool it is lent, and in what form
it hands the answer back, which is what the card in the chat is drawn from.

It makes an agent runtime and a workflow service in a temporary FLOWLY_HOME,
one flow called "Morning mail", and sends three turns:

1. in the flow's conversation: "Rename this workflow to Evening mail." The
   agent knows which flow only from the note that goes with the message;
2. there again, after the owner renamed it to "Noon mail" themselves: "What is
   this workflow called now?", answered from the resumed conversation;
3. a step's turn with one yes/no field, as the flow's engine would send it.

PASS needs: the flow renamed by the agent, the call saved under the name
``workflow`` with an answer the card can read, the call shown as running before
it was done, the second turn resumed and naming "Noon mail", the step's field
read from its reply, and no ``claude`` process left behind.

It spends a few small requests from the signed-in Claude plan, so run it by
hand only. It never touches ~/.flowly or a running gateway, runs no flow, and
answers Claude Code's prompts for Flowly's own tools with "allow once";
anything else it asks for is declined.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
TURN_TIMEOUT_S = 300


def _children(pid: int) -> list[str]:
    found = subprocess.run(["pgrep", "-lP", str(pid)], capture_output=True, text=True).stdout
    return [line for line in found.splitlines() if "claude" in line.lower()]


def _service(home: Path) -> Any:
    from flowly.workflows.service import WorkflowService
    from flowly.workflows.validate import CheckEnv

    async def nothing(*_args: Any, **_kwargs: Any) -> Any:
        return {}

    return WorkflowService(
        target_rpc=nothing, profile_directory=lambda: ["default"], on_event=nothing,
        store_path=home / "workflows" / "workflows.sqlite3", cron=None, deliver=nothing, notify=None,
        is_enabled=lambda: True, set_enabled=lambda _on: None,
        check_env=lambda: CheckEnv(
            profiles=frozenset({"default"}), code_ready=lambda _p: "", folder_allowed=lambda _p, _f: "",
            channel_connected=lambda _p, _c: True, scan=lambda _t: ""),
    )


async def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="flowly-cc-flow-probe-"))
    work = home / "work"
    work.mkdir()
    (home / "config.json").write_text(json.dumps({"workflows": {"enabled": True}}), encoding="utf-8")
    os.environ["FLOWLY_HOME"] = str(home)
    sys.path.insert(0, str(ROOT))

    from flowly.agent.loop import AgentLoop
    from flowly.bus.queue import MessageBus
    from flowly.claude_code.availability import claude_bin_for, refresh_status
    from flowly.config.schema import Config
    from flowly.exec.approval_manager import get_approval_manager
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.providers.factory import build_provider
    from flowly.workflows.edit import graph_from_steps
    from flowly.workflows.models import answer_fields
    from flowly.workflows.prompts import step_prompt
    from flowly.workflows.runners.agent import _json_answer, validate_answer
    from flowly.workflows.step_binding import StepFacts, facts_to_wire

    config = Config()
    config.workflows.enabled = True
    config.providers.active = "claude_code"
    config.providers.claude_code.use_own_setup = False
    config.providers.claude_code.cwd = str(work)
    claude_bin = claude_bin_for(config.providers.claude_code)
    status = await refresh_status(claude_bin, max_age_s=0) if claude_bin else None
    if not claude_bin or not (status and status.logged_in):
        print("SKIP: Claude Code is not installed or not signed in on this computer")
        shutil.rmtree(home, ignore_errors=True)
        return 2

    manager = get_approval_manager()
    asked: list[str] = []

    async def owner(pending: Any) -> None:
        asked.append(pending.request.command)
        ours = pending.request.command.startswith(("Use workflow", "Use ToolSearch"))
        manager.resolve(pending.id, "allow-once" if ours else "deny")

    manager.add_notify_callback(owner)
    service = _service(home)
    provider = build_provider(resolve_active_provider(config), default_model="default", config=config)
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                     main_config=config, max_iterations=10, soft_warn_at_iteration=0)
    loop.set_profile_collaboration_host(SimpleNamespace(
        workflows=service, collaboration_binding=lambda *a, **k: None, directory=lambda *a, **k: []))

    shown: list[tuple[str, str, float]] = []

    async def progress(event: dict[str, Any]) -> None:
        shown.append((event["call"]["name"], event["call"]["state"], time.monotonic()))

    async def turn(text: str, key: str, **kw: Any) -> str:
        return str(await asyncio.wait_for(
            loop.process_direct(text, session_key=key, on_tool_progress=progress, **kw), TURN_TIMEOUT_S))

    steps = [{"ref": "read", "kind": "agent", "name": "Judge", "config": {
        "profile": "default", "task": "Is 7 greater than 3?", "answer": [{"name": "bigger", "type": "yes_no"}]}}]
    checks: list[tuple[str, bool]] = []
    try:
        view = (await service.dispatch("profiles.workflows.create", {"name": "Morning mail", "steps": steps}))["workflow"]
        key = (await service.dispatch("profiles.workflows.chat", {"id": view["id"]}))["sessionKey"]
        await turn("Rename this workflow to Evening mail.", key, run_id="probe-1")
        flow = (await service.dispatch("profiles.workflows.get", {"id": view["id"]}))["workflow"]
        session = loop.sessions.get_or_create(key)
        first = (session.metadata.get("provider_continuity") or {}).get("continuity_id")
        results = [str(m.get("content") or "") for m in session.messages
                   if m.get("role") == "tool" and m.get("name") == "workflow"]
        # What the app's card reads: the answer whole, or its head when it was cut.
        read = [text for text in results if text.startswith('{"status":') and view["id"] in text[:200]]
        mine = [(state, at) for name, state, at in shown if name == "workflow"]
        ran = [at for state, at in mine if state == "running"]
        done = [at for state, at in mine if state == "completed"]
        checks += [
            ("the agent renamed the flow", flow["name"] == "Evening mail"),
            ("its calls are saved as `workflow` with an answer the card reads", bool(read)),
            ("a call was shown as running before it was done", bool(ran and done) and ran[0] < done[0]),
        ]
        print(f"first answer as saved: {results[0][:160] if results else None}")

        await service.dispatch("profiles.workflows.edit", {
            "id": view["id"], "baseRevision": flow["revision"], "name": "Noon mail"})
        reply = await turn("What is this workflow called now? Reply with its name only.", key, run_id="probe-2")
        later = (loop.sessions.get_or_create(key).metadata.get("provider_continuity") or {}).get("continuity_id")
        checks += [
            ("the second turn resumed the same conversation", bool(first) and later == first),
            ("it named the flow as it is now", "noon mail" in reply.lower()),
        ]

        node = next(n for n in graph_from_steps(steps).nodes if n.ref == "read")
        fields = answer_fields(node)
        reply = await turn(step_prompt(node, {}, trial=False, flow_name="Morning mail"), "desktop:profile-flow:probe:read", run_id="probe-3",
                           extra_metadata={"turn_origin": "workflow", "workflow_step": facts_to_wire(
                               StepFacts(run_id="probe", node_id="read", trial=False, answer=fields))})
        values, _problems = validate_answer(fields, _json_answer(reply) or {})
        checks.append(("a step's field is read from its reply", values == {"bigger": True}))
    finally:
        loop.stop()
        await service.shutdown()
        await asyncio.sleep(0.5)
        checks.append(("no claude process left", not _children(os.getpid())))
        shutil.rmtree(home, ignore_errors=True)
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    print(f"approvals asked: {asked}")
    return 0 if len(checks) == 7 and all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
