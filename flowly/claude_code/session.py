"""Run one agent turn on the person's Claude Code.

One ``claude -p`` process per turn, in stream-json mode both ways. Claude
Code's own conversation carries the turn's history: the first turn starts it
with ``--session-id``, later turns ``--resume`` it. When the saved
conversation is gone (deleted, another computer), the turn starts a new one,
seeded with Flowly's own history of the chat.

What Flowly gives Claude Code, and how:

* its system prompt, appended to Claude Code's own from a private file
  (``--append-system-prompt-file``; snapshot off, so each turn's context
  applies);
* its tools, through Flowly's MCP server. The config, which holds the tool
  grant, is a private file: never argv (visible to every process) and never
  the child's env (Claude Code's shell commands inherit that);
* permission prompts, answered by Flowly (``--permission-prompts host
  --permission-prompt-tool stdio``): Claude Code asks with a
  ``control_request`` on stdout, Flowly answers on stdin.

Never passed: ``--bare``, ``--dangerously-skip-permissions`` and
``bypassPermissions`` (Anthropic's rules; flowly/claude_code/__init__.py).
Flowly adds nothing to the child's env: no credential of any kind.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import tempfile
import time
import uuid
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from loguru import logger

from flowly.claude_code.cli import end_tree, own_group_kwargs
from flowly.claude_code.projector import FLOWLY_MCP_SERVER, ClaudeCodeProjector, ClaudeTurnResult

#: How long a stopped turn gets to end on an interrupt before it is killed.
STOP_GRACE_SECONDS = 5.0
#: Longest stdout line read (one event); tool lists and results can be large.
_LINE_LIMIT = 16 * 1024 * 1024
_STDERR_TAIL = 20
_FORBIDDEN_ARGS = frozenset({
    "--bare", "--dangerously-skip-permissions", "--allow-dangerously-skip-permissions",
    "bypassPermissions",
})
_DENY_UNANSWERED = {"behavior": "deny", "message": "Flowly could not ask the owner."}

PermissionHandler = Callable[[dict], Awaitable[dict]]


@dataclass
class TurnRequest:
    system_prompt: str
    #: The turn's user message as Anthropic content blocks.
    user_content: list[dict]
    #: Claude Code's conversation to resume; None starts a new one.
    resume_session_id: str | None
    #: Flowly's history of the chat, sent only when a new conversation starts.
    seed_text: str = ""
    permission_mode: str = "manual"  # "manual" | "auto"
    permission_prompts: str = "host"  # "host" | "none"
    model: str = ""
    effort: str = ""
    cwd: str = ""
    #: Flowly's tools (flowly.mcp.server.managed_tools.ManagedToolLaunch).
    launch: Any = None
    #: Load the person's own Claude Code setup (CLAUDE.md, hooks, plugins,
    #: MCP servers); False runs with the working folder's settings only.
    own_setup: bool = True
    #: False: no hook of the owner's or the folder's runs in this turn. A hook is
    #: a command, and nobody may be watching.
    hooks: bool = True
    #: False when the turn may use no tools at all: Claude Code then runs with
    #: none of its own tools and no MCP server, Flowly's included.
    tools_allowed: bool = True
    #: Only these of its own tools, and no MCP server; None is all of them.
    only_tools: tuple[str, ...] | None = None
    #: Code sessions (flowly.code_sessions). ``session_name`` names a new
    #: session (``--name``), so ``claude --resume "<name>"`` finds it.
    #: ``fork_session`` continues ``resume_session_id`` (or, with
    #: ``continue_latest``, the folder's latest session) in a copy: the
    #: original is never written to. ``continue_latest`` starts a new
    #: session when the folder has none (Claude Code's own behaviour).
    session_name: str = ""
    fork_session: bool = False
    continue_latest: bool = False
    #: False: a saved conversation that is gone is an error
    #: (``resume_missing``), not a new seeded conversation.
    restart_if_missing: bool = True


def seeded_content(req: TurnRequest) -> list[dict]:
    """The user content of a turn that starts a new Claude Code conversation."""
    if not req.seed_text.strip():
        return list(req.user_content)
    seed = {"type": "text", "text": f"<earlier_conversation>\n{req.seed_text}\n</earlier_conversation>"}
    return [seed, *req.user_content]


def build_argv(claude_bin: str, req: TurnRequest, *, prompt_file: str, mcp_file: str | None,
               session: tuple[str, str]) -> list[str]:
    argv = [
        claude_bin, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
        "--verbose", "--include-partial-messages",
    ]
    if req.system_prompt:
        argv += ["--append-system-prompt-file", prompt_file, "--system-prompt-snapshot", "off"]
    argv += ["--permission-mode", req.permission_mode, "--permission-prompts", req.permission_prompts]
    if req.permission_prompts == "host":
        argv += ["--permission-prompt-tool", "stdio"]
    if not req.tools_allowed:
        argv += ["--tools", ""]
    elif req.only_tools is not None:
        argv += ["--tools", ",".join(req.only_tools)]
    elif mcp_file is not None:
        argv += ["--mcp-config", mcp_file]
    if not req.own_setup:
        argv += ["--setting-sources", "project,local"]
    if not req.hooks:
        # And it asks for every look-up, whatever the folder's settings let
        # through: the answer is where they are counted and checked.
        argv += ["--settings", '{"disableAllHooks":true,"permissions":{"ask":["WebFetch","WebSearch"]}}']
    if not req.own_setup or not req.tools_allowed or req.only_tools is not None:
        argv += ["--strict-mcp-config"]
    if req.model and req.model != "default":
        argv += ["--model", req.model]
    if req.effort:
        argv += ["--effort", req.effort]
    if req.session_name:
        argv += ["--name", req.session_name]
    argv += list(session)
    if req.fork_session:
        argv += ["--fork-session"]
    forbidden = _FORBIDDEN_ARGS.intersection(argv)
    if forbidden:  # a programming error; never run it
        raise ValueError(f"refusing Claude Code arguments: {sorted(forbidden)}")
    return argv


def _private_file(directory: str, name: str, text: str) -> str:
    path = os.path.join(directory, name)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
    return path


def _mcp_config(launch: Any) -> str:
    return json.dumps({"mcpServers": {FLOWLY_MCP_SERVER: {
        "type": "stdio", "command": launch.command, "args": list(launch.args), "env": dict(launch.env),
    }}})


async def run_turn(
    cfg: Any,
    claude_bin: str,
    req: TurnRequest,
    *,
    on_text: Callable[[str], Awaitable[None]],
    on_message: Callable[[dict], Awaitable[None]],
    on_permission: PermissionHandler,
    should_cancel: Callable[[], bool],
    on_started: Callable[[int], None] | None = None,
    on_session: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, int]], Awaitable[None]] | None = None,
    on_calls: Callable[[list[dict]], Awaitable[None]] | None = None,
    on_compaction: Callable[..., Awaitable[None]] | None = None,
) -> ClaudeTurnResult:
    """Run the turn; resumes Claude Code's conversation, or starts a seeded one
    when it is gone (unless ``req.restart_if_missing`` is False). ``cfg``
    is ``providers.claude_code`` (only ``turn_timeout_s`` is read).
    ``on_started`` gets the child's pid once it runs. ``on_usage`` is told the
    tokens spent as each model call reports them, each once; the result's
    ``usage`` is the whole turn's either way, a stopped turn's included.
    ``on_calls`` is told the tool calls being made before they have a result."""
    kw = dict(on_text=on_text, on_message=on_message, on_permission=on_permission,
              should_cancel=should_cancel, on_started=on_started, on_session=on_session,
              on_usage=on_usage, on_calls=on_calls, on_compaction=on_compaction)
    if req.continue_latest:
        return await _attempt(cfg, claude_bin, req, ("--continue",), list(req.user_content), **kw)
    if req.resume_session_id:
        result = await _attempt(cfg, claude_bin, req, ("--resume", req.resume_session_id),
                                list(req.user_content), **kw)
        if result.error_kind != "resume_missing" or not req.restart_if_missing or req.fork_session:
            return result
        logger.info("[ClaudeCode] saved conversation gone; starting a new one from Flowly's history")
    return await _attempt(cfg, claude_bin, req, ("--session-id", str(uuid.uuid4())), seeded_content(req),
                          **{**kw})


async def _attempt(cfg, claude_bin, req, session, content, *, on_text, on_message, on_permission,
                   should_cancel, on_started=None, on_session=None, on_usage=None,
                   on_calls=None, on_compaction=None) -> ClaudeTurnResult:
    projector = ClaudeCodeProjector(on_text, on_message, on_session, on_usage=on_usage, on_calls=on_calls,
                                    on_compaction=on_compaction)
    workdir = tempfile.mkdtemp(prefix="flowly-claude-")  # 0700
    process: asyncio.subprocess.Process | None = None
    try:
        prompt_file = _private_file(workdir, "system.md", req.system_prompt)
        mcp_file = (_private_file(workdir, "mcp.json", _mcp_config(req.launch))
                    if req.launch and req.tools_allowed else None)
        argv = build_argv(claude_bin, req, prompt_file=prompt_file, mcp_file=mcp_file, session=session)
        try:
            process = await asyncio.create_subprocess_exec(
                *argv, cwd=req.cwd or None, stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
                limit=_LINE_LIMIT, **own_group_kwargs(),
            )
        except OSError as exc:
            return ClaudeTurnResult(final_text="", session_id=None, error_kind="other",
                                    error_text=f"Claude Code could not start ({type(exc).__name__})")
        if on_started is not None:
            try:
                on_started(process.pid)
            except Exception:  # noqa: BLE001 — bookkeeping never fails the turn
                logger.opt(exception=True).warning("[ClaudeCode] could not record the turn's process")
        return await _drive(process, cfg, content, projector, on_permission, should_cancel)
    finally:
        if process is not None and process.returncode is None:
            await end_tree(process)
        shutil.rmtree(workdir, ignore_errors=True)


async def _drive(process, cfg, content, projector, on_permission, should_cancel) -> ClaudeTurnResult:
    write_lock = asyncio.Lock()
    stderr_tail: deque[str] = deque(maxlen=_STDERR_TAIL)
    answering: set[asyncio.Task] = set()
    by_request: dict[str, asyncio.Task] = {}

    async def write(payload: dict) -> None:
        async with write_lock:
            if process.stdin is None or process.stdin.is_closing():
                return
            process.stdin.write((json.dumps(payload, ensure_ascii=False) + "\n").encode())
            try:
                await process.stdin.drain()
            except (BrokenPipeError, ConnectionResetError):
                pass

    async def close_stdin() -> None:
        async with write_lock:
            if process.stdin is not None and not process.stdin.is_closing():
                process.stdin.close()

    async def answer(event: dict) -> None:
        request = event.get("request") or {}
        request_id = event.get("request_id")
        if request.get("subtype") == "can_use_tool":
            try:
                decision = await on_permission(request)
            except Exception:  # noqa: BLE001 — never leave Claude Code waiting
                logger.exception("[ClaudeCode] permission prompt failed; denying")
                decision = dict(_DENY_UNANSWERED)
            body = {"subtype": "success", "request_id": request_id, "response": decision}
        else:
            body = {"subtype": "error", "request_id": request_id,
                    "error": f"unsupported request: {request.get('subtype')}"}
        await write({"type": "control_response", "response": body})

    async def read_stdout() -> None:
        assert process.stdout is not None
        while True:
            try:
                line = await process.stdout.readline()
            except ValueError:  # one line over the limit: skip what is left of it
                logger.warning("[ClaudeCode] dropped an event over {} bytes", _LINE_LIMIT)
                continue
            if not line:
                return
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if event.get("type") == "control_request":
                task = asyncio.create_task(answer(event))
                answering.add(task)
                task.add_done_callback(answering.discard)
                request_id = str(event.get("request_id") or "")
                if request_id:
                    by_request[request_id] = task
                    task.add_done_callback(lambda _t, key=request_id: by_request.pop(key, None))
                continue
            if event.get("type") == "control_cancel_request":
                # Claude Code no longer waits for this answer: close the card.
                withdrawn = by_request.pop(str(event.get("request_id") or ""), None)
                if withdrawn is not None:
                    withdrawn.cancel()
                continue
            await projector.feed(event)
            if event.get("type") == "result":
                await close_stdin()

    async def read_stderr() -> None:
        assert process.stderr is not None
        while True:
            line = await process.stderr.readline()
            if not line:
                return
            stderr_tail.append(line.decode("utf-8", "replace").rstrip())

    await write({"type": "user", "message": {"role": "user", "content": content}})
    readers = asyncio.gather(read_stdout(), read_stderr())
    deadline = time.monotonic() + float(getattr(cfg, "turn_timeout_s", 1800))
    cancelled = timed_out = False
    try:
        while not readers.done():
            if should_cancel():
                cancelled = True
                break
            if time.monotonic() > deadline:
                timed_out = True
                break
            await asyncio.wait({readers}, timeout=0.1)
        if cancelled or timed_out:
            await end_tree(process, grace_s=STOP_GRACE_SECONDS)
            try:
                await asyncio.wait_for(readers, timeout=2)
            except (asyncio.TimeoutError, Exception):  # noqa: BLE001 — pipes of a killed tree
                readers.cancel()
        else:
            await readers
        await process.wait()
    except asyncio.CancelledError:
        await end_tree(process, grace_s=STOP_GRACE_SECONDS)
        readers.cancel()
        raise
    finally:
        for task in list(answering):
            task.cancel()

    await projector.close_open_calls()
    result = projector.finish(process.returncode, list(stderr_tail))
    if cancelled:
        result.cancelled = True
        result.error_kind, result.error_text = None, ""
    elif timed_out:
        result.error_kind = "other"
        result.error_text = f"Claude Code took longer than {int(getattr(cfg, 'turn_timeout_s', 1800))} s"
    return result
