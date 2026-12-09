#!/usr/bin/env python3
"""Record the Claude Code CLI behaviour the Claude Code engine relies on.

Runs the person's installed ``claude`` binary a few times with tiny prompts
and writes what it printed, scrubbed, to ``tests/fixtures/claude_code/``.
The engine's tests replay those files instead of guessing the stream shape.

It spends a few small requests from the signed-in Claude plan, so run it by
hand only:

    .venv/bin/python scripts/claude_code_contract_probe.py --out tests/fixtures/claude_code

Isolation: every run happens in a fresh temporary directory, loads only
project settings (none exist there) and only the MCP servers given here, so
the person's own hooks, plugins and MCP servers never run and never end up in
a fixture. It never reads a Claude credential: sign-in state comes from
``claude auth status --json``, of which only ``loggedIn`` is read.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

PERMISSION_RULE = {"toolName": "Write"}
MISSING_SESSION = "00000000-0000-4000-8000-000000000000"
TIMEOUT_S = 240

# Fields of the system/init event that describe the person's own setup
# (their plugins, skills, agents, paths). The engine reads none of them.
_DROP_KEYS = frozenset({
    "cwd", "memory_paths", "plugins", "slash_commands", "agents", "skills",
    "output_style", "apiKeySource", "uuid", "claude_code_version", "fast_mode_state",
})
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
_UUID = re.compile(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
_FORBIDDEN = (re.compile(r"sk-ant-"), _EMAIL, re.compile(re.escape(str(Path.home()))))

MCP_SERVER = r'''
import json, os, sys
def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n"); sys.stdout.flush()
for line in sys.stdin:
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    method, mid = msg.get("method"), msg.get("id")
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": msg["params"].get("protocolVersion", "2025-06-18"),
            "capabilities": {"tools": {}}, "serverInfo": {"name": "probe", "version": "1"}}})
    elif method == "tools/list":
        send({"jsonrpc": "2.0", "id": mid, "result": {"tools": [{
            "name": "probe_value", "description": "Returns the probe value.",
            "inputSchema": {"type": "object", "properties": {}}}]}})
    elif method == "tools/call":
        value = os.environ.get("PROBE_VALUE", "")
        send({"jsonrpc": "2.0", "id": mid, "result": {
            "content": [{"type": "text", "text": "value=" + (value or "<unset>")}]}})
    elif mid is not None:
        send({"jsonrpc": "2.0", "id": mid, "result": {}})
'''


class Scrubber:
    """Replaces ids and personal values with stable placeholders."""

    def __init__(self) -> None:
        self._ids: dict[str, str] = {}

    def _id(self, value: str) -> str:
        if value == MISSING_SESSION:
            return value
        if value not in self._ids:
            self._ids[value] = f"00000000-0000-4000-8000-{len(self._ids) + 1:012d}"
        return self._ids[value]

    def text(self, value: str, workdir: str) -> str:
        value = value.replace(workdir, "/work").replace(str(Path.home()), "/home/user")
        value = _EMAIL.sub("person@example.invalid", value)
        return _UUID.sub(lambda m: self._id(m.group(0)), value)

    def event(self, value: Any, workdir: str) -> Any:
        if isinstance(value, dict):
            return {k: self.event(v, workdir) for k, v in value.items() if k not in _DROP_KEYS}
        if isinstance(value, list):
            return [self.event(v, workdir) for v in value]
        if isinstance(value, str):
            return self.text(value, workdir)
        return value


def user_message(text: str) -> dict:
    return {"type": "user", "message": {"role": "user", "content": [{"type": "text", "text": text}]}}


async def run_case(
    claude: str, args: list[str], prompt: str, *, env_extra: dict[str, str] | None = None,
    answer_permission: bool = False,
) -> tuple[list[dict], int, list[str], str]:
    """One ``claude -p`` run; returns (events, returncode, stderr lines, workdir)."""
    workdir = tempfile.mkdtemp(prefix="cc-probe-")
    argv = [
        claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--setting-sources", "project", *args,
    ]
    env = {**os.environ, **(env_extra or {})}
    empty_config = None
    if env.get("CLAUDE_CONFIG_DIR") == "__EMPTY__":
        empty_config = env["CLAUDE_CONFIG_DIR"] = tempfile.mkdtemp(prefix="cc-probe-config-")
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=workdir, env=env, stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
    )
    assert proc.stdin and proc.stdout and proc.stderr
    proc.stdin.write((json.dumps(user_message(prompt)) + "\n").encode())
    await proc.stdin.drain()
    events: list[dict] = []

    async def read() -> None:
        while line := await proc.stdout.readline():
            try:
                event = json.loads(line)
            except ValueError:
                events.append({"type": "_unparsed", "text": line.decode(errors="replace")[:500]})
                continue
            events.append(event)
            if event.get("type") == "control_request" and answer_permission:
                request = event.get("request") or {}
                reply = {"type": "control_response", "response": {
                    "subtype": "success", "request_id": event.get("request_id"),
                    "response": {
                        "behavior": "allow", "updatedInput": request.get("input") or {},
                        "updatedPermissions": [{
                            "type": "addRules", "rules": [PERMISSION_RULE],
                            "behavior": "allow", "destination": "session",
                        }],
                    },
                }}
                events.append({"type": "_sent", "message": reply})
                proc.stdin.write((json.dumps(reply) + "\n").encode())
                await proc.stdin.drain()
            if event.get("type") == "result" and not proc.stdin.is_closing():
                proc.stdin.close()

    try:
        await asyncio.wait_for(read(), TIMEOUT_S)
    except asyncio.TimeoutError:
        events.append({"type": "_probe_timeout"})
        proc.kill()
    if not proc.stdin.is_closing():
        proc.stdin.close()
    returncode = await proc.wait()
    stderr = (await proc.stderr.read()).decode(errors="replace").splitlines()[-20:]
    if empty_config:
        shutil.rmtree(empty_config, ignore_errors=True)
    return events, returncode, stderr, workdir


def result_of(events: list[dict]) -> dict:
    return next((e for e in reversed(events) if e.get("type") == "result"), {})


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--claude", default="claude")
    opts = parser.parse_args()
    claude = shutil.which(opts.claude) or opts.claude
    if not shutil.which(claude):
        print("FAIL claude binary not found", file=sys.stderr)
        return 2

    status = await asyncio.create_subprocess_exec(
        claude, "auth", "status", "--json", stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    out, _ = await status.communicate()
    try:
        logged_in = json.loads(out).get("loggedIn") is True
    except ValueError:
        logged_in = False
    if not logged_in:
        print("FAIL claude is not signed in; sign in with `claude auth login` first", file=sys.stderr)
        return 2

    mcp_dir = tempfile.mkdtemp(prefix="cc-probe-mcp-")
    server = Path(mcp_dir, "server.py")
    server.write_text(MCP_SERVER)
    mcp_config = json.dumps({"mcpServers": {"probe": {
        "command": sys.executable, "args": ["-I", str(server)],
        "env": {"PROBE_VALUE": "${PROBE_VALUE}"},
    }}})
    strict = ["--strict-mcp-config"]
    cases: dict[str, tuple[list[str], str, dict]] = {
        "text_turn": (strict, "Reply with the single word: ready", {}),
        "partial_turn": ([*strict, "--include-partial-messages"], "Reply with the single word: ready", {}),
        "tool_turn": (
            [*strict, "--allowedTools", "Bash(echo probe)"],
            "Run `echo probe` with the Bash tool, then reply with exactly what it printed.", {},
        ),
        # Writing a file always needs permission in manual mode; a read-only
        # command such as `echo` is allowed without asking.
        "permission_turn": (
            [*strict, "--permission-mode", "manual", "--permission-prompts", "host",
             "--permission-prompt-tool", "stdio"],
            "Use the Write tool to create a file named probe.txt containing the word probe. "
            "Then reply with the single word: written",
            {"answer_permission": True},
        ),
        "mcp_turn": (
            ["--strict-mcp-config", "--mcp-config", mcp_config,
             "--allowedTools", "mcp__probe__probe_value"],
            "Call the probe_value tool once and reply with exactly what it returned.",
            {"env_extra": {"PROBE_VALUE": "ok"}},
        ),
        "resume_missing": ([*strict, "--resume", MISSING_SESSION], "Reply with the single word: ready", {}),
        # An empty config dir looks like a computer where Claude Code was never
        # signed in. On macOS the keychain may still sign it in; the contract
        # then records signed_out_reproducible = false.
        "signed_out": (strict, "Reply with the single word: ready", {"env_extra": {"CLAUDE_CONFIG_DIR": "__EMPTY__"}}),
    }

    contract: dict[str, Any] = {}
    fixtures: dict[str, list[dict]] = {}
    scrub = Scrubber()
    for name, (args, prompt, extra) in cases.items():
        events, code, stderr, workdir = await run_case(claude, args, prompt, **extra)
        fixtures[name] = [scrub.event(e, workdir) for e in events]
        fixtures[name].append({"type": "_exit", "returncode": code,
                               "stderr": [scrub.text(s, workdir) for s in stderr]})
        shutil.rmtree(workdir, ignore_errors=True)
        result = result_of(events)
        print(f"{'PASS' if result and not result.get('is_error') else 'NOTE'} {name}: "
              f"exit={code} result_subtype={result.get('subtype')!r} is_error={result.get('is_error')!r}")

    text_of = lambda name: str(result_of(fixtures[name]).get("result") or "")  # noqa: E731
    contract["text_turn_ok"] = "ready" in text_of("text_turn").lower()
    contract["partial_events_seen"] = any(e.get("type") == "stream_event" for e in fixtures["partial_turn"])
    contract["tool_turn_ok"] = "probe" in text_of("tool_turn")
    contract["host_permission_control_request"] = any(
        e.get("type") == "control_request"
        and (e.get("request") or {}).get("subtype") == "can_use_tool"
        for e in fixtures["permission_turn"]
    )
    contract["allow_always_update_accepted"] = (
        contract["host_permission_control_request"] and "written" in text_of("permission_turn").lower()
    )
    # Read the tool's own result, not the model's retelling of it.
    contract["mcp_env_expansion"] = any(
        block.get("type") == "tool_result" and "value=ok" in json.dumps(block.get("content"))
        for event in fixtures["mcp_turn"] if event.get("type") == "user"
        for block in (event.get("message") or {}).get("content") or [] if isinstance(block, dict)
    )
    contract["resume_missing_errors"] = bool(result_of(fixtures["resume_missing"]).get("is_error")) or (
        fixtures["resume_missing"][-1].get("returncode") not in (0, None)
    )
    contract["signed_out_reproducible"] = bool(result_of(fixtures["signed_out"]).get("is_error")) or (
        fixtures["signed_out"][-1].get("returncode") not in (0, None)
    )
    contract["claude_version"] = (
        (await (await asyncio.create_subprocess_exec(
            claude, "--version", stdout=asyncio.subprocess.PIPE)).communicate())[0].decode().strip()
    )

    opts.out.mkdir(parents=True, exist_ok=True)
    for name, events in fixtures.items():
        body = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in events)
        for pattern in _FORBIDDEN:
            if pattern.search(body):
                print(f"FAIL {name}: scrubbing left a personal value ({pattern.pattern}); nothing written",
                      file=sys.stderr)
                return 3
        (opts.out / f"{name}.jsonl").write_text(body)
    (opts.out / "contract.json").write_text(json.dumps(contract, indent=2, sort_keys=True) + "\n")
    shutil.rmtree(mcp_dir, ignore_errors=True)
    for key, value in sorted(contract.items()):
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
