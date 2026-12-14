#!/usr/bin/env python3
"""Run code sessions end to end on the real Claude Code and Codex.

Phase 0's probes (code_session_claude_probe.py, code_session_codex_probe.py)
recorded what the engines do; this one runs Flowly's own path over them: the
real SubagentManager, registry and thread store, the owner's RPCs
(``code.sessions.start`` / ``send``, ``subagents.cancel``), the real engine
runners and Flowly's ApprovalManager. For each engine, in a temporary Flowly
home with code sessions on and a temporary git folder, it:

1. starts a session whose task writes one file, with the "ask every step"
   setting, and answers every permission prompt as the owner would (allow
   once), checking each prompt names the session it came from;
2. writes a follow-up that only the same session can answer (the file's
   content, without reading it again is not required: either way the reply
   must carry it);
3. starts a third turn that runs a long shell command and stops it through
   ``subagents.cancel`` while the command runs;

4. writes once more with two files attached (a picture and a log): the
   picture must reach the engine as a picture (it names what it shows) and
   the log by its path (it quotes the error code inside);

then checks the file, the thread's answered turns and the stopped one,
that no process a turn started is alive, and that nothing Flowly's own model
was asked. At the end it deletes what the engines kept of these sessions:
``claude purge`` on the temporary folder only, ``thread/delete`` for Codex.

It spends plan requests (four turns per engine, smallest model or low
effort), so run it by hand only:

    python scripts/code_session_probe.py                      # both engines
    python scripts/code_session_probe.py --engine codex --codex-model gpt-6-luna
    python scripts/code_session_probe.py --files-only         # step 4 alone, as the first message

Claude Code runs with the folder's settings only (no hooks, plugins or MCP
servers of the person's own) unless ``--own-setup`` is given: a real code
session loads them, but a probe must not leave notes from the person's own
hooks behind. Run from inside a Claude Code session, the children would
inherit its variables; they are dropped first, as in phase 0.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# A surrounding Claude Code session's variables would make the engine's
# children its own; a gateway never has them.
for _key in [k for k in os.environ if k.startswith(("CLAUDE", "ANTHROPIC")) and k != "CLAUDE_CONFIG_DIR"]:
    del os.environ[_key]

_HOME = Path(tempfile.mkdtemp(prefix="flowly-cs-home-")).resolve()
os.environ["FLOWLY_HOME"] = str(_HOME)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from flowly.agent.subagent import SubagentManager  # noqa: E402
from flowly.agent.subagent_registry import SubagentRegistry  # noqa: E402
from flowly.agent.subagent_threads import thread_session_key  # noqa: E402
from flowly.bus.queue import MessageBus  # noqa: E402
from flowly.channels import feature_rpc  # noqa: E402
from flowly.config.schema import Config  # noqa: E402
from flowly.exec.approval_manager import get_approval_manager  # noqa: E402
from flowly.providers.base import LLMProvider, LLMResponse  # noqa: E402

CHAT = "desktop:code-session-probe"
FILE = "probe.txt"
WORD = "kumquat-17"
SLEEP = 173  # an unusual duration, so the command is found by its arguments
TURN_TIMEOUT_S = 300
STOP_WAIT_S = 90
ENGINE_NAMES = {"claude_code": "Claude Code", "codex": "Codex"}
FILES_ASK = ("Look at the attached picture and open the attached log file. Reply with exactly three words: "
             "the colour that fills the picture, the word written on it, and the error code the log names.")
FILES_EXPECT = ("green", "zebra", "plum-58")


def probe_files() -> list[dict[str, Any]]:
    """A picture only an engine that sees it can describe, and a log only one that opens it can quote."""
    import base64
    import io

    from PIL import Image, ImageDraw, ImageFont

    picture = Image.new("RGB", (640, 360), (0, 150, 60))
    ImageDraw.Draw(picture).text((70, 100), "ZEBRA", fill=(255, 255, 255), font=ImageFont.load_default(size=150))
    buf = io.BytesIO()
    picture.save(buf, format="PNG")
    log = b"step 1 ok\nstep 2 ok\nstep 3 failed: error code PLUM-58\n"
    return [
        {"mimeType": "image/png", "fileName": "screen.png", "content": base64.b64encode(buf.getvalue()).decode(),
         "size": len(buf.getvalue())},
        {"mimeType": "text/plain", "fileName": "build.log", "content": base64.b64encode(log).decode(), "size": len(log)},
    ]


def files_checks(manager: SubagentManager, thread_id: str, record: Any, checks: dict[str, bool]) -> None:
    reply = str(manager.registry.read_result(record.run_id).get("content") or "").lower()
    checks["files_turn_ok"] = record.outcome == "ok"
    checks["picture_seen"] = FILES_EXPECT[0] in reply and FILES_EXPECT[1] in reply
    checks["log_opened_from_its_path"] = FILES_EXPECT[2] in reply
    session = manager.registry.thread_store.sessions.read(thread_session_key(thread_id))
    users = [m for m in session.messages if m.get("role") == "user"]
    media = list((users[-1] if users else {}).get("media") or [])
    checks["files_kept_with_the_message"] = (
        len(media) == 2 and all(Path(p).is_file() and Path(p).resolve().is_relative_to(_HOME) for p in media))


class NoModel(LLMProvider):
    """Flowly's own model: a code session must never call it."""

    def __init__(self) -> None:
        super().__init__(api_key="unused")
        self.calls = 0

    def get_default_model(self) -> str:
        return "none"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(content="(no model in the probe)")


class Owner:
    """Answers permission prompts the way the owner would: allow once."""

    def __init__(self) -> None:
        self.prompts: list[dict[str, Any]] = []
        self.thread_id = ""

    async def notified(self, pending: Any) -> None:
        source = dict(getattr(pending, "source", None) or {})
        self.prompts.append({"command": str(pending.request.command)[:200], "source": source,
                             "at": time.time()})
        # Never allow what does not name this session.
        decision = "allow-once" if source.get("threadId") == self.thread_id else "deny"
        asyncio.get_running_loop().call_later(
            0.2, lambda: get_approval_manager().resolve(pending.id, decision))


def alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def sleep_pids() -> list[int]:
    found = subprocess.run(["pgrep", "-f", f"sleep {SLEEP}"], capture_output=True, text=True)
    return [int(p) for p in found.stdout.split() if p.strip().isdigit() and int(p) != os.getpid()]


async def call(method: str, params: dict) -> dict:
    result, restart = await feature_rpc.dispatch(method, params)
    if restart:
        raise AssertionError(f"{method} asked for a restart")
    return result


async def ended(manager: SubagentManager, run_id: str, timeout_s: float) -> Any:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        record = manager.registry.get(run_id)
        if record is not None and record.ended_at is not None and run_id not in manager._running_tasks:
            return record
        await asyncio.sleep(0.25)
    return manager.registry.get(run_id)


def tokens(record: Any) -> dict[str, int]:
    usage = dict(getattr(record, "usage", None) or {})
    return {k: int(v) for k, v in usage.items() if isinstance(v, (int, float))}


def folder_for(engine: str) -> Path:
    folder = Path(tempfile.mkdtemp(prefix=f"flowly-cs-{engine}-")).resolve()
    subprocess.run(["git", "init", "-q"], cwd=folder, check=True)
    (folder / "README.md").write_text("A scratch repository for the Flowly code-session probe.\n")
    subprocess.run(["git", "add", "README.md"], cwd=folder, check=True)
    subprocess.run(["git", "-c", "user.name=probe", "-c", "user.email=probe@localhost", "commit", "-q",
                    "-m", "init"], cwd=folder, check=True)
    return folder


async def run_engine(engine: str, model: str, effort: str, files_only: bool = False) -> dict[str, Any]:
    name = ENGINE_NAMES[engine]
    folder = folder_for(engine)
    provider = NoModel()
    workspace = _HOME / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    manager = SubagentManager(provider=provider, workspace=workspace, bus=MessageBus(),
                              registry=SubagentRegistry(_HOME / "subagents" / "runs.json"),
                              state_dir=workspace, max_iterations=5)
    config = Config()
    config.tools.code_sessions.enabled = True
    manager.app_config = config
    feature_rpc.set_subagent_manager_provider(lambda: manager)
    feature_rpc.set_registry_provider(lambda: manager.registry)
    owner = Owner()
    get_approval_manager().add_notify_callback(owner.notified)

    out: dict[str, Any] = {"engine": engine, "model": model, "effort": effort, "checks": {}, "turns": []}
    checks = out["checks"]
    engine_session = ""
    try:
        engines = await call("code.sessions.engines", {"refresh": True})
        status = next(e for e in engines["engines"] if e["id"] == engine)
        if not status["available"]:
            out["skipped"] = f"{name} can't run here: {status['reason']}"
            return out

        if files_only:
            # Step 4 alone: the files come with the first message (code.sessions.start).
            started = await call("code.sessions.start", {
                "sessionKey": CHAT, "engine": engine, "folder": str(folder), "title": "flowly files probe",
                "permission": "ask", "model": model, "effort": effort, "text": FILES_ASK,
                "attachments": probe_files(),
            })
            owner.thread_id = started["threadId"]
            record = await ended(manager, started["runId"], TURN_TIMEOUT_S)
            engine_session = getattr(manager.registry.get_thread(owner.thread_id), "engine_session_id", "") or ""
            out["turns"].append({"turn": "files", "outcome": record.outcome, "error": record.error,
                                 "tokens": tokens(record), "prompts": len(owner.prompts),
                                 "reply": str(manager.registry.read_result(record.run_id).get("content") or "")[:200]})
            files_checks(manager, owner.thread_id, record, checks)
            checks["flowly_model_never_called"] = provider.calls == 0
            out["pass"] = bool(checks) and all(checks.values())  # the cleanup below still runs
            return out

        # 1. Start: a task that writes one file, every step asked.
        started = await call("code.sessions.start", {
            "sessionKey": CHAT, "engine": engine, "folder": str(folder), "title": "flowly e2e probe",
            "permission": "ask", "model": model, "effort": effort,
            "text": (f"Create a file named {FILE} in this folder containing exactly the text {WORD} "
                     "and nothing else. Then reply with the single word DONE."),
        })
        owner.thread_id = started["threadId"]
        first = await ended(manager, started["runId"], TURN_TIMEOUT_S)
        thread = manager.registry.get_thread(owner.thread_id)
        engine_session = getattr(thread, "engine_session_id", "") or ""
        out["turns"].append({"turn": "write", "outcome": first.outcome, "error": first.error,
                             "tokens": tokens(first), "prompts": len(owner.prompts)})
        written = folder / FILE
        checks["file_written"] = written.exists() and written.read_text().strip() == WORD
        checks["first_turn_ok"] = first.outcome == "ok"
        checks["engine_session_kept"] = bool(engine_session)

        # 2. A follow-up only the same session can answer from memory.
        prompts_before = len(owner.prompts)
        sent = await call("code.sessions.send", {
            "threadId": owner.thread_id,
            "text": "What exact text did you put in the file you just created? Reply with only that text.",
        })
        second = await ended(manager, sent["runId"], TURN_TIMEOUT_S)
        out["turns"].append({"turn": "follow-up", "outcome": second.outcome, "error": second.error,
                             "tokens": tokens(second), "prompts": len(owner.prompts) - prompts_before})
        reply = str(manager.registry.read_result(second.run_id).get("content") or "")
        checks["follow_up_ok"] = second.outcome == "ok" and WORD in reply
        thread = manager.registry.get_thread(owner.thread_id)
        checks["same_engine_session"] = (getattr(thread, "engine_session_id", "") or "") == engine_session

        # 3. A long command, stopped by the owner while it runs.
        prompts_before = len(owner.prompts)
        sent = await call("code.sessions.send", {
            "threadId": owner.thread_id,
            "text": f"Run the shell command `sleep {SLEEP}` in this folder, then reply DONE.",
        })
        third_id = sent["runId"]
        deadline = time.monotonic() + TURN_TIMEOUT_S
        command: list[int] = []
        while time.monotonic() < deadline and not command:
            record = manager.registry.get(third_id)
            if record is not None and record.ended_at is not None:
                break
            command = sleep_pids()
            await asyncio.sleep(0.5)
        checks["command_ran"] = bool(command)
        engine_pid = int(getattr(manager.registry.get(third_id), "engine_pid", 0) or 0)
        asked_at = time.monotonic()
        stop = await call("subagents.cancel", {"runId": third_id})
        third = await ended(manager, third_id, STOP_WAIT_S)
        stop_s = round(time.monotonic() - asked_at, 2)
        out["turns"].append({"turn": "stopped", "outcome": third.outcome, "error": third.error,
                             "tokens": tokens(third), "prompts": len(owner.prompts) - prompts_before,
                             "stop_status": stop.get("status"), "seconds_to_stop": stop_s})
        checks["stopped"] = third.ended_at is not None and third.outcome in ("cancelled", "interrupted")
        await asyncio.sleep(1.0)
        checks["command_gone"] = not [p for p in command if alive(p)] and not sleep_pids()
        checks["engine_process_gone"] = not engine_pid or not alive(engine_pid)

        # 4. Files with a message (code.sessions.send): a picture and a log.
        prompts_before = len(owner.prompts)
        sent = await call("code.sessions.send", {"threadId": owner.thread_id, "text": FILES_ASK,
                                                 "attachments": probe_files()})
        fourth = await ended(manager, sent["runId"], TURN_TIMEOUT_S)
        out["turns"].append({"turn": "files", "outcome": fourth.outcome, "error": fourth.error,
                             "tokens": tokens(fourth), "prompts": len(owner.prompts) - prompts_before,
                             "reply": str(manager.registry.read_result(fourth.run_id).get("content") or "")[:200]})
        files_checks(manager, owner.thread_id, fourth, checks)

        # The thread: the answered turns and the stopped one, saved.
        thread = manager.registry.get_thread(owner.thread_id)
        runs = [manager.registry.get(r) for r in (thread.runs if thread else [])]
        checks["four_turns_on_one_thread"] = [r.outcome for r in runs if r] == ["ok", "ok", third.outcome, "ok"]
        session = manager.registry.thread_store.sessions.read(thread_session_key(owner.thread_id))
        users = [m for m in session.messages if m.get("role") == "user"]
        answers = [m for m in session.messages if m.get("role") == "assistant"]
        checks["history_has_every_turn"] = len(users) >= 4 and len(answers) >= 3
        own_pids = [int(getattr(r, "engine_pid", 0) or 0) for r in runs if r]
        checks["no_turn_process_alive"] = not [p for p in own_pids if p and alive(p)]
        checks["every_prompt_named_the_session"] = all(
            p["source"].get("threadId") == owner.thread_id and p["source"].get("engine") == engine
            for p in owner.prompts)
        checks["owner_was_asked"] = bool(owner.prompts)
        checks["flowly_model_never_called"] = provider.calls == 0
        # What the owner sees spent: every answered turn counts its tokens.
        checks["tokens_counted"] = all(tokens(r).get("total", 0) > 0 for r in (first, second))
        if engine == "claude_code":
            # The call that started the command had ended: a stopped turn keeps it.
            # (Codex reports a call only after its commands finish, so not there.)
            checks["stopped_turn_counted"] = tokens(third).get("total", 0) > 0
        out["prompts"] = [p["command"] for p in owner.prompts]
    except Exception as exc:  # noqa: BLE001 — a probe reports, it does not raise
        out["error"] = f"{type(exc).__name__}: {exc}"[:500]
    finally:
        manager.stop_all("probe done")
        await asyncio.sleep(0.5)
        out["cleanup"] = await cleanup(engine, folder, engine_session)
        get_approval_manager()._notify_callbacks.remove(owner.notified)
    out["pass"] = "error" not in out and "skipped" not in out and bool(checks) and all(checks.values())
    return out


async def cleanup(engine: str, folder: Path, session_id: str) -> str:
    """Delete what the engine kept of the probe's session; then the folder."""
    from flowly.code_sessions.availability import claude_bin, codex_bin

    note = ""
    config = Config()
    if engine == "claude_code":
        binary = claude_bin(config)
        if binary:
            # Only the temporary folder: never a real one.
            purge = await asyncio.create_subprocess_exec(
                binary, "purge", "--yes", str(folder), stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL)
            note = "purged" if await purge.wait() == 0 else "purge failed"
    elif session_id:
        from code_session_codex_probe import Client, attempt

        binary = codex_bin(config)
        client = Client(binary or "codex")
        try:
            await client.start()
            deleted, error = await attempt(client, "thread/delete", {"threadId": session_id})
            if deleted is None:
                await attempt(client, "thread/archive", {"threadId": session_id})
                deleted, error = await attempt(client, "thread/delete", {"threadId": session_id})
            note = "deleted" if deleted is not None else f"left: {error}"
        finally:
            await client.close()
    shutil.rmtree(folder, ignore_errors=True)
    return note or "nothing to delete"


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--engine", choices=["claude_code", "codex", "both"], default="both")
    parser.add_argument("--claude-model", default="haiku")
    parser.add_argument("--codex-model", default="gpt-6-luna")
    parser.add_argument("--claude-effort", default="", help="empty: Claude Code's own default")
    parser.add_argument("--codex-effort", default="low")
    parser.add_argument("--trace", action="store_true",
                        help="print each Codex notification's method and turn as it arrives")
    parser.add_argument("--files-only", action="store_true",
                        help="only step 4: one session whose first message carries a picture and a log")
    parser.add_argument("--own-setup", action="store_true",
                        help="load the person's own Claude Code hooks, plugins and MCP servers")
    args = parser.parse_args()

    if not args.own_setup:
        import flowly.code_sessions.claude_runner as claude_runner

        original = claude_runner.TurnRequest

        def isolated(**fields: Any) -> Any:
            return original(**{**fields, "own_setup": False})

        claude_runner.TurnRequest = isolated  # type: ignore[assignment]

    if args.trace:
        from flowly.codex.session import CodexSession

        told = CodexSession._tell_hook

        async def traced(self: Any, note: dict[str, Any]) -> None:
            params = note.get("params") or {}
            usage = (params.get("tokenUsage") or {}).get("total") or {}
            print(f"  [{time.strftime('%H:%M:%S')}] {note.get('method')} turn={params.get('turnId', '')[:8]}"
                  f" current={(self.current_turn_id or '')[:8]}"
                  + (f" total={usage.get('totalTokens')}" if usage else ""), flush=True)
            await told(self, note)

        CodexSession._tell_hook = traced  # type: ignore[method-assign]

    wanted = ["claude_code", "codex"] if args.engine == "both" else [args.engine]
    results = []
    for engine in wanted:
        model = args.claude_model if engine == "claude_code" else args.codex_model
        effort = args.claude_effort if engine == "claude_code" else args.codex_effort
        print(f"── {ENGINE_NAMES[engine]} ({model}, effort {effort or 'default'})", flush=True)
        result = await run_engine(engine, model, effort, files_only=args.files_only)
        results.append(result)
        print(json.dumps(result, indent=2, default=str), flush=True)
        print(f"{ENGINE_NAMES[engine]}: {'PASS' if result['pass'] else 'FAIL'}", flush=True)
    shutil.rmtree(_HOME, ignore_errors=True)
    spent = {r["engine"]: [t.get("tokens") for t in r.get("turns", [])] for r in results}
    print("spent (tokens per turn):", json.dumps(spent), flush=True)
    return 0 if all(r["pass"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
