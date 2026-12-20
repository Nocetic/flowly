#!/usr/bin/env python3
"""Record the Codex app-server behaviour that code sessions rely on.

Code sessions (flowly-internal/core/docs/engineering/2026-12-13-code-sessions-plan.md)
assume a few things about ``codex app-server``: that a thread can be given its
own approval settings without touching ``~/.codex/config.toml``, that it can be
named, listed by folder, continued in a copy, resumed by a later process and
stopped mid-turn, and what a second process sees of a thread another one
holds. This script asks the person's installed ``codex`` and writes the
answers to ``tests/fixtures/code_sessions/codex/contract.json``.

It spends five small requests from the signed-in ChatGPT plan (at low
effort), so run it by hand only:

    .venv/bin/python scripts/code_session_codex_probe.py --out tests/fixtures/code_sessions/codex

Every thread it starts lives in a temporary folder and is deleted at the end
(archived when deleting is refused). It reads no credential and writes
nothing under ``~/.codex`` itself.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

REQUEST_TIMEOUT_S = 120
TURN_TIMEOUT_S = 240
CLIENT_NAME = "flowly_probe"
_FORBIDDEN = (
    re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}"),
    re.compile(re.escape(str(Path.home()))),
)


class CodexError(Exception):
    pass


def child_env() -> dict[str, str]:
    """This process's environment without a surrounding Claude Code session's variables."""
    return {key: value for key, value in os.environ.items() if not key.startswith(("CLAUDE", "ANTHROPIC"))}


class Client:
    """One ``codex app-server`` over stdio."""

    def __init__(self, codex: str) -> None:
        self._codex = codex
        self._next = 0
        self._waiting: dict[int, asyncio.Future] = {}
        self.notes: asyncio.Queue[dict] = asyncio.Queue()
        self.server_requests: list[str] = []
        self.proc: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task | None = None

    async def start(self) -> dict:
        self.proc = await asyncio.create_subprocess_exec(
            self._codex, "app-server", env=child_env(), stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL, limit=64 * 1024 * 1024)
        self._reader = asyncio.create_task(self._read())
        result = await self.request("initialize", {
            "clientInfo": {"name": CLIENT_NAME, "title": "Flowly probe", "version": "0"}})
        await self._send({"jsonrpc": "2.0", "method": "initialized"})
        return result

    async def _send(self, message: dict) -> None:
        assert self.proc and self.proc.stdin
        self.proc.stdin.write((json.dumps(message) + "\n").encode())
        await self.proc.stdin.drain()

    async def _read(self) -> None:
        assert self.proc and self.proc.stdout
        while line := await self.proc.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            if "method" in message and "id" in message:
                # A request to the client (an approval, a question). The probe's
                # prompts need none; refuse and record that it happened.
                self.server_requests.append(str(message["method"]))
                await self._send({"jsonrpc": "2.0", "id": message["id"],
                                  "error": {"code": -32601, "message": "not handled by the probe"}})
            elif "id" in message:
                future = self._waiting.pop(message["id"], None)
                if future and not future.done():
                    future.set_result(message)
            elif "method" in message:
                self.notes.put_nowait(message)
        for future in self._waiting.values():
            if not future.done():
                future.set_exception(CodexError("app-server closed"))

    async def request(self, method: str, params: dict | None = None, timeout: float = REQUEST_TIMEOUT_S) -> dict:
        self._next += 1
        future: asyncio.Future = asyncio.get_running_loop().create_future()
        self._waiting[self._next] = future
        await self._send({"jsonrpc": "2.0", "id": self._next, "method": method, "params": params or {}})
        message = await asyncio.wait_for(future, timeout)
        if "error" in message:
            raise CodexError(str((message["error"] or {}).get("message") or message["error"])[:300])
        return message.get("result") or {}

    async def turn(self, thread_id: str, text: str, *, interrupt_after_first_text: bool = False) -> dict:
        """Run one turn; returns its reply, final status and how long a stop took."""
        while not self.notes.empty():
            self.notes.get_nowait()
        started = await self.request("turn/start", {
            "threadId": thread_id, "effort": "low", "input": [{"type": "text", "text": text}]})
        turn_id = str((started.get("turn") or {}).get("id") or "")
        reply: list[str] = []
        out: dict[str, Any] = {"turn_id_returned": bool(turn_id)}
        interrupted_at = None
        deadline = time.monotonic() + TURN_TIMEOUT_S
        while time.monotonic() < deadline:
            try:
                note = await asyncio.wait_for(self.notes.get(), 5)
            except asyncio.TimeoutError:
                continue
            method, params = note.get("method", ""), note.get("params") or {}
            if params.get("threadId") not in (None, thread_id):
                continue
            if interrupt_after_first_text and interrupted_at is None and method.endswith("/delta"):
                interrupted_at = time.monotonic()
                try:
                    await self.request("turn/interrupt", {"threadId": thread_id, "turnId": turn_id})
                    out["interrupt_accepted"] = True
                except CodexError as exc:
                    out["interrupt_accepted"] = False
                    out["interrupt_error"] = str(exc)
            if method == "item/completed":
                item = params.get("item") or {}
                if item.get("type") in ("agentMessage", "agent_message") and isinstance(item.get("text"), str):
                    reply.append(item["text"])
            if method == "turn/completed":
                out["status"] = (params.get("turn") or {}).get("status")
                if interrupted_at is not None:
                    out["seconds_to_stop"] = round(time.monotonic() - interrupted_at, 2)
                break
        else:
            out["status"] = "_probe_timeout"
        out["reply"] = " ".join(reply).strip()
        return out

    async def close(self) -> None:
        if not self.proc:
            return
        if self.proc.stdin and not self.proc.stdin.is_closing():
            self.proc.stdin.close()
        try:
            await asyncio.wait_for(self.proc.wait(), 10)
        except asyncio.TimeoutError:
            self.proc.kill()
            await self.proc.wait()
        if self._reader:
            self._reader.cancel()


async def attempt(client: Client, method: str, params: dict) -> tuple[dict | None, str]:
    try:
        return await client.request(method, params), ""
    except (CodexError, asyncio.TimeoutError) as exc:
        return None, str(exc) or type(exc).__name__


def thread_id_of(result: dict | None) -> str:
    return str(((result or {}).get("thread") or {}).get("id") or "")


ORPHAN_PARENT = r'''
import json, os, subprocess, sys
codex, cwd, seconds = sys.argv[1], sys.argv[2], sys.argv[3]
child = subprocess.Popen([codex, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.DEVNULL, start_new_session=True)
def send(message):
    child.stdin.write((json.dumps(message) + "\n").encode()); child.stdin.flush()
def answer(wanted):
    while line := child.stdout.readline():
        message = json.loads(line)
        if message.get("id") == wanted and "method" not in message:
            return message
    return {}
send({"jsonrpc": "2.0", "id": 1, "method": "initialize",
      "params": {"clientInfo": {"name": "flowly_probe", "title": "Flowly probe", "version": "0"}}})
answer(1)
send({"jsonrpc": "2.0", "method": "initialized"})
send({"jsonrpc": "2.0", "id": 2, "method": "thread/start", "params": {
    "cwd": cwd, "ephemeral": True, "approvalPolicy": "on-request", "sandbox": "workspace-write",
    "approvalsReviewer": "auto_review"}})
thread = ((answer(2).get("result") or {}).get("thread") or {}).get("id")
command = 'python3 -c "import time; time.sleep(%s)"' % seconds
send({"jsonrpc": "2.0", "id": 3, "method": "turn/start", "params": {"threadId": thread, "effort": "low", "input": [
    {"type": "text", "text": "Run exactly this shell command and wait for it: " + command
                             + " Then reply with the single word: done"}]}})
print(child.pid, flush=True)
while child.stdout.readline():
    pass
'''


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def command_pids(seconds: int) -> list[int]:
    listing = subprocess.run(["ps", "-axo", "pid=,command="], capture_output=True, text=True).stdout
    marker = f"time.sleep({seconds})"
    return [int(line.split()[0]) for line in listing.splitlines()
            if marker in line and line.split() and line.split()[0].isdigit()]


async def orphan_case(codex: str, cwd: str) -> dict[str, Any]:
    """Kill the parent of an app-server whose turn is inside a shell command, and watch both.

    The app-server is started in its own session, so the parent's death sends
    it no signal; only its pipes close.
    """
    if sys.platform == "win32":
        return {"skipped": "POSIX only"}
    seconds = 63
    parent = subprocess.Popen([sys.executable, "-I", "-c", ORPHAN_PARENT, codex, cwd, str(seconds)],
                              env=child_env(), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    assert parent.stdout
    pid = int(parent.stdout.readline().decode().strip() or 0)
    out: dict[str, Any] = {"child_started": bool(pid)}
    if not pid:
        parent.kill()
        return out
    waited = time.monotonic()
    while time.monotonic() - waited < 90 and not command_pids(seconds):
        await asyncio.sleep(0.25)
    await asyncio.sleep(1)
    out["at_work_when_parent_died"] = bool(command_pids(seconds)) and alive(pid)
    parent.send_signal(signal.SIGKILL)
    parent.wait()
    killed_at = time.monotonic()
    while alive(pid) and time.monotonic() - killed_at < 30:
        await asyncio.sleep(0.25)
    out["exited_by_itself"] = not alive(pid)
    out["seconds_after_parent_died"] = round(time.monotonic() - killed_at, 1)
    if alive(pid):
        try:
            os.killpg(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    await asyncio.sleep(1.5)
    left = command_pids(seconds)
    out["command_still_running"] = bool(left)
    for leftover in left:
        try:
            os.kill(leftover, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    return out


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--codex", default="codex")
    opts = parser.parse_args()
    codex = shutil.which(opts.codex) or opts.codex
    if not shutil.which(codex):
        print("FAIL codex binary not found", file=sys.stderr)
        return 2

    work = os.path.realpath(tempfile.mkdtemp(prefix="cs-probe-codex-"))
    contract: dict[str, Any] = {}
    made: list[str] = []
    first = Client(codex)
    second = Client(codex)
    third = Client(codex)
    fourth = Client(codex)
    try:
        await first.start()

        # 1. A thread with its own approval settings, sent with thread/start.
        settings = {"approvalPolicy": "on-request", "sandbox": "workspace-write", "approvalsReviewer": "auto_review"}
        started, error = await attempt(first, "thread/start", {"cwd": work, **settings})
        contract["thread_start_takes_approval_settings"] = started is not None
        if started is None:
            contract["thread_start_approval_settings_error"] = error
            started, error = await attempt(first, "thread/start", {"cwd": work})
        one = thread_id_of(started)
        if not one:
            print(f"FAIL thread/start: {error}", file=sys.stderr)
            return 3
        made.append(one)
        contract["thread_start_echoes"] = {
            key: (started or {}).get(key) for key in ("approvalPolicy", "approvalsReviewer")}
        contract["thread_start_echoes"]["sandbox_type"] = (
            ((started or {}).get("sandbox") or {}).get("type") if isinstance((started or {}).get("sandbox"), dict)
            else (started or {}).get("sandbox"))
        contract["thread_start_reports_model"] = bool((started or {}).get("model"))

        # The "always ask" setting, on a thread that is never saved.
        asked, error = await attempt(first, "thread/start", {
            "cwd": work, "ephemeral": True, "approvalPolicy": "untrusted",
            "sandbox": "workspace-write", "approvalsReviewer": "user"})
        contract["thread_start_takes_always_ask"] = asked is not None
        if asked is None:
            contract["thread_start_always_ask_error"] = error

        # 2. A name.
        named, error = await attempt(first, "thread/name/set", {"threadId": one, "name": "flowly probe one"})
        contract["thread_name_set_accepted"] = named is not None
        if named is None:
            contract["thread_name_set_error"] = error

        # 3. A turn.
        turn = await first.turn(one, "Remember the code word: zebra. Reply with the single word: ready")
        contract["turn_completes"] = turn.get("status") == "completed" and "ready" in turn["reply"].lower()
        contract["turn_status_values_seen"] = sorted({str(turn.get("status"))})
        print(f"turn: {turn}")

        # 4. The folder's list, with the default (interactive) filter.
        listed, error = await attempt(first, "thread/list", {"cwd": work, "limit": 20})
        rows = (listed or {}).get("data") or []
        row = next((r for r in rows if r.get("id") == one), None)
        contract["thread_list_by_folder_finds_it"] = row is not None
        contract["thread_list_error"] = error
        contract["thread_list_row"] = {
            "source": (row or {}).get("source"), "originator": (row or {}).get("originator"),
            "name_is_ours": (row or {}).get("name") == "flowly probe one",
            "has_preview": bool((row or {}).get("preview")), "status": ((row or {}).get("status") or {}).get("type"),
        } if row else None
        contract["thread_list_row_keys"] = sorted(row) if row else []

        # 5. A copy.
        forked, error = await attempt(first, "thread/fork", {"threadId": one})
        two = thread_id_of(forked)
        contract["fork_gives_new_thread_id"] = bool(two) and two != one
        contract["fork_error"] = error
        if two:
            made.append(two)
            contract["fork_records_where_it_came_from"] = ((forked or {}).get("thread") or {}).get("forkedFromId") == one
            turn = await first.turn(
                two, "Reply with only the code word you were given. Also remember a second code word: lion.")
            contract["fork_knows_the_conversation"] = "zebra" in turn["reply"].lower()
            print(f"fork turn: {turn}")
        contract["requests_sent_to_client"] = sorted(set(first.server_requests))

        # 6. What a second process sees of a thread the first one holds.
        await second.start()
        seen, error = await attempt(second, "thread/list", {"cwd": work, "limit": 20})
        held = next((r for r in (seen or {}).get("data") or [] if r.get("id") == one), None)
        contract["other_process_sees_status"] = ((held or {}).get("status") or {}).get("type")
        resumed, error = await attempt(second, "thread/resume", {"threadId": one})
        contract["resume_while_another_process_holds_it"] = "accepted" if resumed is not None else "refused"
        contract["resume_refusal_names_a_writer"] = "active writer" in error
        # A copy is how an open session is adopted: it must work while the original is held.
        copied, error = await attempt(second, "thread/fork", {"threadId": one})
        contract["fork_while_another_process_holds_it"] = "accepted" if copied is not None else f"refused: {error}"
        if thread_id_of(copied):
            made.append(thread_id_of(copied))
        await second.close()
        await first.close()

        # 7. A later process resumes the original; the copy did not write to it.
        await third.start()
        resumed, error = await attempt(third, "thread/resume", {"threadId": one, **settings})
        contract["resume_in_a_later_process"] = resumed is not None
        contract["resume_error"] = error
        contract["resume_takes_approval_settings"] = resumed is not None
        if resumed is None:
            resumed, error = await attempt(third, "thread/resume", {"threadId": one})
            contract["resume_in_a_later_process"] = resumed is not None
        if resumed is not None:
            turn = await third.turn(one, "Were you given a second code word? Reply with it, or with the single word: none")
            contract["original_untouched_by_fork"] = "lion" not in turn["reply"].lower() and bool(turn["reply"])
            print(f"resume turn: {turn}")
            # 8. Stop mid-turn.
            turn = await third.turn(one, "Count from 1 to 300, one number per line, without stopping.",
                                    interrupt_after_first_text=True)
            contract["interrupt"] = {key: turn.get(key) for key in
                                     ("interrupt_accepted", "interrupt_error", "status", "seconds_to_stop")}
            print(f"interrupt turn: { {k: v for k, v in turn.items() if k != 'reply'} }")

        # Leave nothing behind. A process cannot delete a thread it has just
        # run a turn on, so a fresh one does it.
        await third.close()
        await fourth.start()
        cleanup = []
        for thread_id in made:
            deleted, error = await attempt(fourth, "thread/delete", {"threadId": thread_id})
            if deleted is None:
                # Seen on 0.156.0: one thread refuses a direct delete and
                # accepts it once archived.
                await attempt(fourth, "thread/archive", {"threadId": thread_id})
                deleted, error2 = await attempt(fourth, "thread/delete", {"threadId": thread_id})
                cleanup.append("deleted after archiving" if deleted is not None else f"left: {error} / {error2}")
            else:
                cleanup.append("deleted")
        contract["cleanup"] = sorted(set(cleanup))
        left, _ = await attempt(fourth, "thread/list", {"cwd": work, "limit": 20})
        contract["threads_left_in_the_list"] = len((left or {}).get("data") or [])
    finally:
        for client in (first, second, third, fourth):
            try:
                await client.close()
            except Exception:
                pass

    contract["orphan"] = await orphan_case(codex, work)
    shutil.rmtree(work, ignore_errors=True)
    contract["codex_version"] = (
        (await (await asyncio.create_subprocess_exec(
            codex, "--version", env=child_env(), stdout=asyncio.subprocess.PIPE)).communicate())[0].decode().strip())

    body = json.dumps(contract, indent=2, sort_keys=True) + "\n"
    body = body.replace(work, "/work")
    body = re.sub(r"\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b", "<id>", body)
    for pattern in _FORBIDDEN:
        if pattern.search(body):
            print(f"FAIL scrubbing left a personal value ({pattern.pattern}); nothing written", file=sys.stderr)
            return 3
    opts.out.mkdir(parents=True, exist_ok=True)
    (opts.out / "contract.json").write_text(body)
    print(body)
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
