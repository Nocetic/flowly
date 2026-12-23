"""One turn of a code session, run on its engine inside a subagent run.

A code session is a subagent thread whose turns Claude Code or Codex works
on (``record.engine``). ``SubagentManager._run_subagent`` calls
``run_engine_turn`` instead of Flowly's own child loop; everything around
the turn stays the subagent's: the registry record, the thread's saved
conversation (``_save_turn``), the live stream, stop, the report to the
conversation and the clients' views.

What the turn keeps in the thread's conversation is what the engine did:
its replies, the calls it made and their results, in the same rows Flowly's
own subagents write, so every client shows them as it already shows a
subagent. The engine's own session (Claude Code's session, Codex's thread)
holds the conversation the engine continues from; Flowly never replays
history to it.
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime
from typing import Any

from loguru import logger

from flowly.code_sessions import ENGINE_NAMES, EngineTurn

#: What a turn says when the engine cannot run, by ``availability`` reason.
UNAVAILABLE = {
    "off": "Code sessions are switched off on this computer.",
    "cloud": "Code sessions run on your own computer, not on a Flowly cloud computer.",
    "sandbox": ("This agent started inside Flowly's sandbox, where {engine} can't read its sign-in. "
                "Restart the agent to continue."),
    "windows": "Code sessions are not available on Windows yet.",
    "missing": "{engine} is not installed on this computer.",
    "signed_out": "{engine} is not signed in on this computer. Sign in to {engine}, then try again.",
}
OPEN_ELSEWHERE = "This session is open in another window. Close it there, or continue here in a copy."
NOTES_LABEL = "Notes from the agent that started this session, written while it waited:"


# Reads of an engine's start time still running (kept so they are not collected).
_START_READS: set[asyncio.Future] = set()


async def _codex_choice(binary: str, model: str, effort: str) -> tuple[str, str]:
    """The model and effort this Codex turn sends: never a configured model the
    account lacks, nor an effort the running model refuses (see
    :func:`flowly.code_sessions.models.runnable_choice`). Without the list,
    the session's own choice goes as it is."""
    from flowly.code_sessions.models import ModelsUnavailable, engine_models, runnable_choice

    try:
        rows = await engine_models("codex", binary)
    except ModelsUnavailable:
        return model, effort
    chosen = runnable_choice(rows, model or "", effort or "")
    if chosen != (model or "", effort or ""):
        logger.info("[code-sessions] Codex runs {} at {} effort (session: {} / {})",
                    chosen[0] or "its configured model", chosen[1] or "its configured",
                    model or "none", effort or "none")
    return chosen


async def _record_start_time(manager: Any, run_id: str, pid: int) -> None:
    """Record when engine process ``pid`` really started, if it is still this run's."""
    from flowly.code_sessions.recovery import process_started_at

    try:
        at = await asyncio.to_thread(process_started_at, pid)
    except Exception:  # noqa: BLE001 — the first stamp stays
        return
    record = manager.registry.get(run_id)
    if at is None or record is None or record.engine_pid != pid or record.ended_at is not None:
        return
    manager.registry.update(run_id, engine_pid_started=at)


def first_message(task: str, notes: list[str] | None) -> str:
    """What the engine gets for this turn: the task, after any notes that waited for it."""
    if not notes:
        return task
    listed = "\n".join(f"- {note}" for note in notes)
    return f"{NOTES_LABEL}\n{listed}\n\n{task}"


class _Live:
    """The turn's live view: streamed text, rows as the engine makes them.

    A reply without calls is held back until the next row comes: the turn's
    closing reply is not a row of its own (the turn's result is), and Codex
    also sends it as an ordinary message.
    """

    def __init__(self, manager: Any, run_id: str, state: Any, stream: Any) -> None:
        self.manager = manager
        self.run_id = run_id
        self.state = state
        self.stream = stream
        self.replying = False
        self.held: dict[str, Any] | None = None

    async def text(self, delta: str) -> None:
        if not delta or self.stream is None:
            return
        if self.held is not None:
            await self._flush_held()
        if not self.replying:
            self.stream.begin_reply()
            self.replying = True
        self.stream.stream_text(delta)

    def _end_reply(self) -> None:
        if self.replying and self.stream is not None:
            self.stream.end_reply()
        self.replying = False

    async def _append(self, message: dict[str, Any]) -> None:
        from flowly.agent.subagent_checkpoint import append_message

        append_message(self.state, message)
        await self.manager._stream_sync(self.run_id, self.state)

    async def _flush_held(self) -> None:
        held, self.held = self.held, None
        if held is not None:
            await self._append(held)

    async def message(self, message: dict[str, Any]) -> None:
        if not isinstance(message, dict):
            return
        self._end_reply()
        role = message.get("role")
        if role == "assistant" and not message.get("tool_calls"):
            await self._flush_held()
            self.held = dict(message)
            return
        await self._flush_held()
        row = dict(message)
        if role == "tool" and isinstance(row.get("content"), str):
            row["content"] = self.manager._cap_tool_result(
                self.run_id, str(row.get("name") or "tool"), row["content"])
        if role == "user":
            # An engine's echo of its own input: the task row already says it.
            return
        await self._append(row)
        if role == "assistant":
            calls = [c for c in row.get("tool_calls") or [] if isinstance(c, dict)]
            for call in calls:
                function = call.get("function") if isinstance(call.get("function"), dict) else {}
                name = str(function.get("name") or "tool")
                if self.stream is not None:
                    await self.stream.tool_started(str(call.get("id") or ""), name, {})
            if calls:
                first = calls[0].get("function") if isinstance(calls[0].get("function"), dict) else {}
                await self.manager._progress(self.run_id, {"phase": "tool",
                                                           "tool": str(first.get("name") or "tool")})
        elif role == "tool":
            await self.manager._progress(self.run_id, {"phase": "thinking"})

    async def compaction(self, phase: str, *, before: int = 0, after: int = 0) -> None:
        """The engine sums its conversation up: said as it happens, then a line in its place."""
        from flowly.session.manager import COMPACTION_BOUNDARY_CONTENT

        if phase == "started":
            if self.stream is not None:
                self.stream.compaction("started", tokens_before=before)
            await self.manager._progress(self.run_id, {"phase": "compacting"})
            return
        if phase != "completed":
            if self.stream is not None:
                self.stream.compaction(phase, tokens_before=before)
            await self.manager._progress(self.run_id, {"phase": "thinking"})
            return
        self._end_reply()
        await self._flush_held()
        compaction_id = ""
        if self.stream is not None:
            # A summary made ahead of time comes without its start.
            self.stream.compaction("started", tokens_before=before)
            compaction_id = self.stream.compaction("completed", tokens_before=before, tokens_after=after)
        self.state.journal.append({
            "role": "assistant", "content": COMPACTION_BOUNDARY_CONTENT, "kind": "context_boundary",
            "boundaryKind": "compaction", "timestamp": datetime.now().isoformat(),
            # The live line's own name, so a reread never draws it twice.
            **({"compactionId": compaction_id, "id": f"boundary:{compaction_id}"} if compaction_id else {}),
        })
        await self.manager._stream_sync(self.run_id, self.state)
        await self.manager._progress(self.run_id, {"phase": "thinking"})

    async def finish(self, final_text: str) -> None:
        self._end_reply()
        held, self.held = self.held, None
        if held is not None and str(held.get("content") or "").strip() != final_text.strip():
            await self._append(held)
        if self.stream is not None and final_text:
            self.stream.answer(final_text)


def _runner(manager: Any, engine: str) -> Any:
    """The engine's turn function: the manager's own (tests) or the real one."""
    custom = (getattr(manager, "engine_runners", None) or {}).get(engine)
    if custom is not None:
        return custom
    if engine == "claude_code":
        from flowly.code_sessions.claude_runner import run_claude_turn

        return run_claude_turn
    from flowly.code_sessions.codex_runner import run_codex_turn

    return run_codex_turn


def _error(text: str, code: str) -> tuple[str, str, str | None, str | None]:
    return text, "error", text, code


async def run_engine_turn(*, manager: Any, record: Any, thread: Any, task: str,
                          turn: dict[str, Any]) -> tuple[str, str, str | None, str | None]:
    """Run the turn on the thread's engine; returns (result, status, error, error_code)."""
    from flowly.agent.subagent_checkpoint import ChildState
    from flowly.code_sessions import prompts
    from flowly.code_sessions.availability import claude_bin, codex_bin, engine_reason
    from flowly.code_sessions.files import turn_files
    from flowly.code_sessions.folders import FolderRefused, resolve_folder
    from flowly.code_sessions.permissions import current_security, effective_setting

    run_id = record.run_id
    engine = record.engine
    name = ENGINE_NAMES.get(engine, engine)
    config = manager.code_config()
    settings = config.tools.code_sessions

    text = first_message(task, list(record.notes or []))
    state = ChildState(messages=[{"role": "user", "content": text}], max_iterations=0,
                       system_prompt="", first_message=text)
    turn["state"] = state
    manager._transcribe(run_id, {"kind": "brief", "content": task[:8_000], "withConversation": False})
    try:
        stream = await manager._open_stream(run_id, state, resumed=False)
    except Exception:  # noqa: BLE001 — the stream never fails the run
        logger.debug(f"[code-sessions] [{run_id[:8]}] live stream unavailable", exc_info=True)
        stream = None
    live = _Live(manager, run_id, state, stream)

    try:
        folder = str(resolve_folder(record.cwd))
    except FolderRefused as exc:
        return _error(exc.reason, f"folder_{exc.code}")
    reason = await engine_reason(config, engine)
    if reason:
        return _error(UNAVAILABLE.get(reason, "{engine} can't run here.").format(engine=name), reason)

    fresh = manager.registry.get_thread(thread.thread_id) or thread
    session_id = fresh.engine_session_id
    adopt = fresh.adopted_from if not session_id else ""
    setting = effective_setting(fresh.permission, config)
    security = current_security()
    timeout_s = float(settings.turn_timeout_seconds)
    title = fresh.title or record.display_name

    def started(pid: int) -> None:
        # Recovery tells the engine from a later process with this pid by
        # its start time. The time of this call is only a first stamp: Codex
        # gives its pid after its handshake, which can take seconds, so the
        # process's own start time replaces it (read off the event loop).
        manager.registry.update(run_id, engine_pid=int(pid), engine_pid_started=time.time())
        task = asyncio.ensure_future(_record_start_time(manager, run_id, int(pid)))
        _START_READS.add(task)
        task.add_done_callback(_START_READS.discard)

    def session(found: str) -> None:
        current = manager.registry.get_thread(thread.thread_id)
        if found and current is not None and current.engine_session_id != found:
            manager.registry.update_thread(thread.thread_id, engine_session_id=found)

    await manager._progress(run_id, {"phase": "thinking"})
    # The owner's files: each engine takes the pictures natively, every path in the text.
    files = turn_files(list(record.media or []))
    common = dict(text=text, files=files, cwd=folder, session_id=session_id, adopt=adopt, title=title,
                  setting=setting, security=security, model=fresh.engine_model,
                  effort=fresh.engine_effort, timeout_s=timeout_s, on_text=live.text,
                  on_message=live.message, should_cancel=lambda: False, on_started=started,
                  on_session=session, on_compaction=live.compaction)
    async def spent(usage: dict[str, int]) -> None:
        # Each model call as the engine reports it: a stopped turn keeps it.
        await manager._count_usage(run_id, usage)

    if engine == "claude_code":
        binary = claude_bin(config)
        if binary is None:
            return _error(UNAVAILABLE["missing"].format(engine=name), "missing")
        if session_id:
            from flowly.code_sessions.outside import claude_open_elsewhere

            if await claude_open_elsewhere(binary, session_id, own_pids=manager.engine_pids()):
                return _error(OPEN_ELSEWHERE, "open_elsewhere")
        callback = prompts.claude_permission_callback(
            manager=manager, record=record, thread=fresh,
            timeout_s=float(settings.approval_timeout_seconds))
        result: EngineTurn = await _runner(manager, "claude_code")(
            claude_bin=binary, on_permission=callback, on_usage=spent, **common)
    else:
        binary = codex_bin(config)
        if binary is None:
            return _error(UNAVAILABLE["missing"].format(engine=name), "missing")
        callback = prompts.codex_approval_callback(
            manager=manager, record=record, thread=fresh,
            timeout_s=float(settings.approval_timeout_seconds))

        async def step(tool: str) -> None:
            await manager._progress(run_id, {"phase": "tool", "tool": tool})

        common["model"], common["effort"] = await _codex_choice(binary, common["model"], common["effort"])
        result = await _runner(manager, "codex")(
            codex_bin=binary, approval_callback=callback, on_step=step, on_usage=spent, **common)

    if result.session_id:
        session(result.session_id)
    if result.usage:
        await manager._count_usage(run_id, result.usage)
    if result.model:
        manager.registry.update(run_id, model=result.model)
    if result.context_used > 0:
        manager.registry.update_thread(
            thread.thread_id, engine_context_used=result.context_used,
            # A turn that does not say its size keeps the one known.
            **({"engine_context_window": result.context_window} if result.context_window > 0 else {}))
    if result.status == "ok":
        final = result.final_text or f"{name} ended the turn without a reply."
        await live.finish(final)
        return final, "ok", None, None
    await live.finish("")
    message = result.error or f"{name} stopped."
    return _error(message, result.error_code or "engine_stopped")
