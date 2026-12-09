#!/usr/bin/env python3
"""Run two agent turns on the person's real Claude Code, end to end.

    .venv/bin/python scripts/claude_code_engine_probe.py

It builds an agent runtime the way the gateway does (config -> active
provider -> AgentLoop) in a temporary FLOWLY_HOME, picks Claude Code as the
provider, and sends two messages through ``process_direct``, the same turn
path every channel takes:

1. "Run `echo engine`, then save its output in out.txt ..." with the exec
   mode set to Ask. Claude Code runs a read-only command like ``echo``
   without asking, but asks before it writes a file: that prompt reaches
   Flowly's approval manager, and the probe approves it once, as the owner
   would on a card.
2. "What command did I ask you to run?", answered from the resumed Claude
   Code conversation.

PASS needs: the first reply says ``engine``, history holds a ``claude_bash``
call with its result, the write was asked about as a card and happened
(out.txt holds ``engine``), the second turn
resumed the first one's conversation and names ``echo``, and no ``claude``
process is left behind.

It spends a few small requests from the signed-in Claude plan, so run it by
hand only. Isolation: never touches ~/.flowly or a running gateway; Claude
Code runs with ``useOwnSetup`` off in an empty working folder, so the
person's own hooks, plugins and MCP servers do not run. It reads no Claude
credential and prints no secret.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SESSION = "cli:claude-code-probe"
TURN_TIMEOUT_S = 300


def _children(pid: int) -> list[str]:
    found = subprocess.run(["pgrep", "-lP", str(pid)], capture_output=True, text=True).stdout
    return [line for line in found.splitlines() if "claude" in line.lower()]


async def main() -> int:
    home = Path(tempfile.mkdtemp(prefix="flowly-cc-probe-"))
    work = home / "work"
    work.mkdir()
    os.environ["FLOWLY_HOME"] = str(home)
    sys.path.insert(0, str(ROOT))

    from flowly.agent.loop import AgentLoop
    from flowly.bus.queue import MessageBus
    from flowly.claude_code.availability import claude_bin_for, refresh_status
    from flowly.config.schema import Config
    from flowly.exec.approval_manager import get_approval_manager
    from flowly.exec.approvals import ExecApprovalStore
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.providers.factory import build_provider

    config = Config()
    config.providers.active = "claude_code"
    config.providers.claude_code.use_own_setup = False
    config.providers.claude_code.cwd = str(work)
    claude_bin = claude_bin_for(config.providers.claude_code)
    status = await refresh_status(claude_bin, max_age_s=0) if claude_bin else None
    if not claude_bin or not (status and status.logged_in):
        print("SKIP: Claude Code is not installed or not signed in on this computer")
        return 2

    store = ExecApprovalStore()
    policy = store.load()
    policy.security, policy.ask = "full", "always"  # Ask: every prompt comes to the owner
    store.save()

    asked: list[str] = []
    manager = get_approval_manager()

    async def owner(pending) -> None:
        asked.append(f"{pending.kind}: {pending.request.command}")
        manager.resolve(pending.id, "allow-once")

    manager.add_notify_callback(owner)
    active = resolve_active_provider(config)
    provider = build_provider(active, default_model="default", config=config)
    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                     main_config=config, max_iterations=10, soft_warn_at_iteration=0)
    checks: list[tuple[str, bool]] = []
    try:
        first = await asyncio.wait_for(loop.process_direct(
            "Run `echo engine` with Bash, then save its output in a file named out.txt in the current "
            "folder, and tell me the output.", session_key=SESSION), TURN_TIMEOUT_S)
        session = loop.sessions.get_or_create(SESSION)
        sid = (session.metadata.get("provider_continuity") or {}).get("continuity_id")
        second = await asyncio.wait_for(loop.process_direct(
            "Which shell command did I ask you to run a moment ago? Reply with the command only.",
            session_key=SESSION), TURN_TIMEOUT_S)
        session = loop.sessions.get_or_create(SESSION)
        calls = [c for m in session.messages if m.get("role") == "assistant"
                 for c in m.get("tool_calls") or [] if c.get("function", {}).get("name") == "claude_bash"]
        results = {m.get("tool_call_id") for m in session.messages if m.get("role") == "tool"}
        later = (session.metadata.get("provider_continuity") or {}).get("continuity_id")
        checks = [
            ("first reply says engine", "engine" in str(first).lower()),
            ("history holds a claude_bash call with its result", bool(calls) and calls[0]["id"] in results),
            # Claude Code may write with its Write tool (an action card) or with
            # Bash (`echo engine > out.txt`, a command card): either is asked.
            ("the write was asked about as a card", any("out.txt" in a for a in asked)),
            ("the approved write happened", (work / "out.txt").is_file()
             and "engine" in (work / "out.txt").read_text()),
            ("second turn resumed the same conversation", bool(sid) and later == sid),
            ("second reply names echo", "echo" in str(second).lower()),
        ]
    finally:
        loop.stop()
        await asyncio.sleep(0.5)
        checks.append(("no claude process left", not _children(os.getpid())))
        shutil.rmtree(home, ignore_errors=True)
    for name, ok in checks:
        print(f"{'PASS' if ok else 'FAIL'}: {name}")
    print(f"approvals asked: {asked}")
    return 0 if checks and all(ok for _, ok in checks) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
