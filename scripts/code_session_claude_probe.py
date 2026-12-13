#!/usr/bin/env python3
"""Record the Claude Code CLI behaviour that code sessions rely on.

Code sessions (flowly-internal/core/docs/engineering/2026-12-13-code-sessions-plan.md)
assume a few things about ``claude`` beyond what the engine's own probe
(``claude_code_contract_probe.py``) records: naming a session, continuing one
in a copy, what ``claude agents --json`` lists, how a question reaches the
host, and what a child does when its parent dies. This script asks the
person's installed ``claude`` and writes what it answered, scrubbed, to
``tests/fixtures/code_sessions/claude_code/``.

It spends eleven small requests from the signed-in Claude plan (on the
smallest model), so run it by hand only:

    .venv/bin/python scripts/code_session_claude_probe.py --out tests/fixtures/code_sessions/claude_code

Isolation is the engine probe's: temporary folders, project settings only
(none exist there), no MCP servers, so the person's own hooks and plugins
never run. It reads no Claude credential and no file under ``~/.claude``.
The temporary projects' own transcripts are removed with ``claude purge``.

Run from inside a Claude Code session, the children would inherit that
session's own variables and behave as its child sessions, not as Flowly's.
``child_env`` drops them, so the result is the same from a plain terminal.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Awaitable, Callable

from claude_code_contract_probe import _FORBIDDEN, Scrubber, result_of, user_message

TIMEOUT_S = 240
MODEL = "haiku"
NAME_ONE = "flowly probe one"
NAME_TWO = "flowly probe two"
HOST_PROMPTS = ["--permission-mode", "manual", "--permission-prompts", "host", "--permission-prompt-tool", "stdio"]

OnEvent = Callable[[dict, asyncio.subprocess.Process], Awaitable[None]]


def child_env() -> dict[str, str]:
    """This process's environment without a surrounding Claude Code session's variables."""
    return {key: value for key, value in os.environ.items()
            if key == "CLAUDE_CONFIG_DIR" or not key.startswith(("CLAUDE", "ANTHROPIC"))}


def base_argv(claude: str, args: list[str]) -> list[str]:
    return [
        claude, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--setting-sources", "project", "--strict-mcp-config", "--model", MODEL, *args,
    ]


async def run_case(claude: str, cwd: str, args: list[str], prompt: str,
                   on_event: OnEvent | None = None) -> tuple[list[dict], int, list[str]]:
    """One ``claude -p`` run in ``cwd``; returns (events, returncode, stderr tail)."""
    proc = await asyncio.create_subprocess_exec(
        *base_argv(claude, args), cwd=cwd, env=child_env(), stdin=asyncio.subprocess.PIPE,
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
            if on_event is not None:
                await on_event(event, proc)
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
    return events, returncode, stderr


def session_of(events: list[dict]) -> str:
    for event in reversed(events):
        if event.get("type") in ("result", "system") and event.get("session_id"):
            return str(event["session_id"])
    return ""


def reply_of(events: list[dict]) -> str:
    return str(result_of(events).get("result") or "").strip()


async def agents_json(claude: str, *extra: str) -> tuple[list[dict], float]:
    """``claude agents --json``: the sessions open now, and how long it took."""
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        claude, "agents", "--json", *extra, env=child_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await proc.communicate()
    took = time.monotonic() - started
    try:
        rows = json.loads(out)
    except ValueError:
        rows = []
    return (rows if isinstance(rows, list) else []), took


ORPHAN_PARENT = r'''
import json, subprocess, sys, time
argv, cwd, message, log = json.loads(sys.argv[1])
child = subprocess.Popen(argv, cwd=cwd, stdin=subprocess.PIPE, stdout=open(log, "wb"),
                         stderr=subprocess.DEVNULL, start_new_session=True)
child.stdin.write((message + "\n").encode()); child.stdin.flush()
print(child.pid, flush=True)
time.sleep(600)
'''


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def slow_command(seconds: int) -> str:
    # Claude Code refuses a bare `sleep`; a slow command of its own is allowed.
    return f'python3 -c "import time; time.sleep({seconds})"'


def slow_turn(claude: str, seconds: int) -> tuple[list[str], str]:
    command = slow_command(seconds)
    message = json.dumps(user_message(
        f"Run exactly this with the Bash tool, in the foreground, and wait for it: {command}\n"
        "Then reply with the single word: done"))
    return base_argv(claude, ["--allowedTools", f"Bash({command})"]), message


def command_pids(seconds: int) -> list[int]:
    """The processes of the slow command itself (its shell and python), not of ``claude``."""
    listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    marker = f"time.sleep({seconds})"
    pids = []
    for line in listing.splitlines():
        pid, _, command = line.strip().partition(" ")
        if marker in command and "--allowedTools" not in command and pid.isdigit():
            pids.append(int(pid))
    return pids


async def wait_for_command(seconds: int, timeout_s: float = 60) -> list[int]:
    started = time.monotonic()
    while time.monotonic() - started < timeout_s:
        if pids := command_pids(seconds):
            await asyncio.sleep(1)
            return command_pids(seconds) or pids
        await asyncio.sleep(0.25)
    return []


def end_pids(pids: list[int]) -> None:
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


async def orphan_case(claude: str, cwd: str) -> dict[str, Any]:
    """Kill the parent of a ``claude -p`` that is inside a shell command, and watch it.

    The child is started as the engine starts it (its own session, so the
    parent's death sends it no signal); only its stdin closes.
    """
    if sys.platform == "win32":
        return {"skipped": "POSIX only"}
    seconds = 25
    log = os.path.join(cwd, "orphan.log")
    argv, message = slow_turn(claude, seconds)
    parent = subprocess.Popen(
        [sys.executable, "-I", "-c", ORPHAN_PARENT, json.dumps([argv, cwd, message, log])],
        env=child_env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert parent.stdout
    pid = int(parent.stdout.readline().decode().strip() or 0)
    out: dict[str, Any] = {"child_started": bool(pid)}
    if not pid:
        parent.kill()
        return out
    out["at_work_when_parent_died"] = bool(await wait_for_command(seconds)) and alive(pid)
    parent.send_signal(signal.SIGKILL)
    parent.wait()
    killed_at = time.monotonic()
    while alive(pid) and time.monotonic() - killed_at < 90:
        await asyncio.sleep(0.5)
    out["exited_by_itself"] = not alive(pid)
    out["seconds_after_parent_died"] = round(time.monotonic() - killed_at, 1)
    if alive(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    end_pids(command_pids(seconds))
    events = []
    try:
        for line in Path(log).read_text(errors="replace").splitlines():
            try:
                events.append(json.loads(line))
            except ValueError:
                pass
    except OSError:
        pass
    # True: it did not stop when its parent died; it finished the turn, then left.
    out["finished_its_turn_first"] = bool(result_of(events)) and not result_of(events).get("is_error")
    return out


async def stop_case(claude: str, cwd: str, sig: int, seconds: int) -> dict[str, Any]:
    """Signal the process group of a ``claude -p`` that is inside a shell command."""
    if sys.platform == "win32":
        return {"skipped": "POSIX only"}
    argv, message = slow_turn(claude, seconds)
    proc = await asyncio.create_subprocess_exec(
        *argv, cwd=cwd, env=child_env(), stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
    assert proc.stdin
    proc.stdin.write((message + "\n").encode())
    await proc.stdin.drain()
    pids = await wait_for_command(seconds)
    out: dict[str, Any] = {"command_was_running": bool(pids)}
    try:
        out["command_in_claudes_process_group"] = any(os.getpgid(pid) == proc.pid for pid in pids)
    except (ProcessLookupError, PermissionError):
        pass
    sent = time.monotonic()
    try:
        os.killpg(proc.pid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        await asyncio.wait_for(proc.wait(), 10)
        out["claude_exited_seconds"] = round(time.monotonic() - sent, 2)
    except asyncio.TimeoutError:
        out["claude_exited_seconds"] = None
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        await proc.wait()
    await asyncio.sleep(1.5)
    left = command_pids(seconds)
    out["command_still_running"] = bool(left)
    end_pids(left)
    return out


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
        claude, "auth", "status", "--json", env=child_env(),
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    out, _ = await status.communicate()
    try:
        logged_in = json.loads(out).get("loggedIn") is True
    except ValueError:
        logged_in = False
    if not logged_in:
        print("FAIL claude is not signed in; sign in with `claude auth login` first", file=sys.stderr)
        return 2

    work = os.path.realpath(tempfile.mkdtemp(prefix="cs-probe-"))
    empty = os.path.realpath(tempfile.mkdtemp(prefix="cs-probe-empty-"))
    fixtures: dict[str, list[dict]] = {}
    contract: dict[str, Any] = {}
    exits: dict[str, int] = {}

    async def case(name: str, args: list[str], prompt: str, *, cwd: str = work,
                   on_event: OnEvent | None = None) -> list[dict]:
        events, code, stderr = await run_case(claude, cwd, args, prompt, on_event)
        fixtures[name] = [*events, {"type": "_exit", "returncode": code, "stderr": stderr}]
        exits[name] = code
        result = result_of(events)
        print(f"{'PASS' if result and not result.get('is_error') else 'NOTE'} {name}: exit={code} "
              f"subtype={result.get('subtype')!r} is_error={result.get('is_error')!r} reply={reply_of(events)[:60]!r}")
        return events

    # 1. A named session; while it runs, ask the CLI which sessions are open.
    one = str(uuid.uuid4())
    seen: dict[str, Any] = {}

    async def while_running(event: dict, proc: asyncio.subprocess.Process) -> None:
        if event.get("type") == "system" and event.get("subtype") == "init" and "rows" not in seen:
            seen["rows"], seen["took"] = await agents_json(claude)
            seen["pid"] = proc.pid

    events = await case("start_named", ["--session-id", one, "--name", NAME_ONE],
                        "Remember the code word: zebra. Reply with the single word: ready", on_event=while_running)
    contract["name_flag_accepted_with_print"] = exits["start_named"] == 0 and session_of(events) == one
    rows = seen.get("rows") or []
    contract["agents_json_seconds"] = round(float(seen.get("took") or 0), 2)
    contract["agents_json_keys"] = sorted({key for row in rows if isinstance(row, dict) for key in row})
    contract["agents_json_lists_own_print_child"] = any(
        isinstance(row, dict) and (row.get("sessionId") == one or row.get("pid") == seen.get("pid")) for row in rows)
    contract["agents_json_kinds"] = sorted({str(row.get("kind")) for row in rows if isinstance(row, dict)})
    own = next((row for row in rows if isinstance(row, dict)
                and (row.get("sessionId") == one or row.get("pid") == seen.get("pid"))), {})
    contract["agents_json_own_print_child"] = {
        "kind": own.get("kind"), "state": own.get("state"), "status": own.get("status"),
        "named": own.get("name") == NAME_ONE, "session_id_matches": own.get("sessionId") == one,
        "pid_matches": own.get("pid") == seen.get("pid"),
    }
    # Every case here runs without --append-system-prompt-file.
    contract["runs_without_appended_prompt"] = exits["start_named"] == 0

    # 2. Resume keeps the id.
    events = await case("resume", ["--resume", one], "What was the code word? Reply with only that word.")
    contract["resume_keeps_session_id"] = session_of(events) == one and "zebra" in reply_of(events).lower()

    # 3. A copy: a new id that knows the conversation so far.
    events = await case("fork", ["--resume", one, "--fork-session", "--name", NAME_TWO],
                        "Reply with only the code word you were given. Also remember a second code word: lion.")
    two = session_of(events)
    contract["fork_gives_new_session_id"] = bool(two) and two != one
    contract["fork_knows_the_conversation"] = "zebra" in reply_of(events).lower()

    # 4. "The most recent here", in a copy. The newest session is the copy (-p), so
    #    knowing "lion" shows that -p --continue counts -p sessions.
    events = await case("continue_fork", ["--continue", "--fork-session"],
                        "Reply with every code word you were given, separated by a space, and nothing else.")
    three = session_of(events)
    contract["continue_fork_gives_new_session_id"] = bool(three) and three not in (one, two)
    contract["print_continue_picks_newest_print_session"] = "lion" in reply_of(events).lower()

    # 5. The original was not written by the copies.
    events = await case("original_after_fork", ["--resume", one],
                        "Were you given a second code word? Reply with it, or with the single word: none")
    contract["original_untouched_by_fork"] = session_of(events) == one and "lion" not in reply_of(events).lower()

    # 6. A folder with nothing to continue.
    events = await case("continue_nothing", ["--continue", "--fork-session"],
                        "Reply with the single word: ready", cwd=empty)
    result = result_of(events)
    contract["continue_with_no_history"] = (
        "error" if (result.get("is_error") or exits["continue_nothing"] != 0) else "starts_a_new_session")

    # 7. Resume by name.
    events = await case("resume_by_name", ["--resume", NAME_ONE], "Reply with only the first code word you were given.")
    contract["resume_by_name_with_print"] = session_of(events) == one and "zebra" in reply_of(events).lower()

    # 8. A question, with the host answering prompts.
    asked: dict[str, Any] = {}

    async def answer(event: dict, proc: asyncio.subprocess.Process) -> None:
        if event.get("type") == "system" and event.get("subtype") == "init":
            asked["tool_offered"] = "AskUserQuestion" in (event.get("tools") or [])
        if event.get("type") != "control_request":
            return
        request = event.get("request") or {}
        data = request.get("input") if isinstance(request.get("input"), dict) else {}
        if request.get("tool_name") == "AskUserQuestion":
            asked["arrives_as_can_use_tool"] = request.get("subtype") == "can_use_tool"
            questions = data.get("questions") if isinstance(data.get("questions"), list) else []
            asked["input_keys"] = sorted(data)
            answers = {str(q.get("question")): "Blue" for q in questions if isinstance(q, dict)}
            data = {**data, "answers": answers}
        reply = {"type": "control_response", "response": {
            "subtype": "success", "request_id": event.get("request_id"),
            "response": {"behavior": "allow", "updatedInput": data},
        }}
        assert proc.stdin
        proc.stdin.write((json.dumps(reply) + "\n").encode())
        await proc.stdin.drain()

    events = await case(
        "question", [*HOST_PROMPTS, "--session-id", str(uuid.uuid4())],
        "Use the AskUserQuestion tool to ask me whether I prefer Red or Blue. "
        "Then reply with only the option I chose.", on_event=answer)
    contract["question_tool_offered_in_print"] = bool(asked.get("tool_offered"))
    contract["question_arrives_as_can_use_tool"] = bool(asked.get("arrives_as_can_use_tool"))
    contract["question_input_keys"] = asked.get("input_keys") or []
    contract["question_answered_through_updated_input"] = "blue" in reply_of(events).lower()

    # 9. The parent dies.
    contract["orphan"] = await orphan_case(claude, work)
    print(f"NOTE orphan: {contract['orphan']}")

    # 10. Stop: an interrupt, and a kill, sent to the turn's process group.
    contract["stop"] = {
        "interrupt": await stop_case(claude, work, signal.SIGINT, 61),
        "kill": await stop_case(claude, work, signal.SIGKILL, 62),
    }
    print(f"NOTE stop: {contract['stop']}")

    contract["claude_version"] = (
        (await (await asyncio.create_subprocess_exec(
            claude, "--version", env=child_env(), stdout=asyncio.subprocess.PIPE)).communicate())[0].decode().strip())

    scrub = Scrubber()
    opts.out.mkdir(parents=True, exist_ok=True)
    for name, raw in fixtures.items():
        cwd = empty if name == "continue_nothing" else work
        cleaned = []
        for event in raw:
            if event.get("type") == "_exit":
                event = {**event, "stderr": [scrub.text(s, cwd) for s in event.get("stderr") or []]}
                cleaned.append(event)
            else:
                cleaned.append(scrub.event(event, cwd))
        body = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in cleaned)
        for pattern in _FORBIDDEN:
            if pattern.search(body):
                print(f"FAIL {name}: scrubbing left a personal value ({pattern.pattern}); nothing written",
                      file=sys.stderr)
                return 3
        (opts.out / f"{name}.jsonl").write_text(body)
    (opts.out / "contract.json").write_text(json.dumps(contract, indent=2, sort_keys=True) + "\n")

    # Leave nothing behind: the two temporary projects' transcripts, then the folders.
    for folder in (work, empty):
        purge = await asyncio.create_subprocess_exec(
            claude, "purge", "--yes", folder, env=child_env(),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await purge.wait()
        shutil.rmtree(folder, ignore_errors=True)
    for key, value in sorted(contract.items()):
        print(f"{key}: {value}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
