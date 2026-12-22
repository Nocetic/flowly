"""One Codex turn of a code session.

The worker is plain Codex (``codex app-server``): no Flowly tools, none of
the agent's saved secrets, and nothing written into ``~/.codex/config.toml``.
The session's permission setting is sent with the thread and checked
against what Codex echoes; a thread Codex will not confirm never runs.
Adopting an outside thread always continues in a copy (``thread/fork``).
One app-server process per turn: it is closed when the turn ends, and Codex
ends its own commands when it exits.
"""

from __future__ import annotations

import re
from typing import Any, Awaitable, Callable

from loguru import logger

from flowly.code_sessions import COMPACTION_ITEM, EngineTurn
from flowly.code_sessions.files import TurnFile, with_files_note
from flowly.code_sessions.permissions import codex_settings
from flowly.codex.app_server import CodexSpawnError
from flowly.codex.session import CodexSession, CodexSessionConfig, TurnResult

_DETAIL_CHARS = 300

#: Codex item types shown as the session's current step.
_STEP_TOOLS = {
    "commandExecution": "exec_command",
    "fileChange": "apply_patch",
    "mcpToolCall": "mcp_tool",
    "webSearchCall": "web_search",
    "webSearch": "web_search",
    "dynamicToolCall": "tool",
}


def codex_usage(breakdown: Any) -> dict[str, int]:
    """One model call's ``TokenUsageBreakdown`` as Flowly counts tokens.

    Codex counts cached input inside ``inputTokens``; Flowly keeps it apart
    (as Claude Code reports it), so both engines read the same in one list.
    """
    if not isinstance(breakdown, dict):
        return {}
    try:
        given = int(breakdown.get("inputTokens") or 0)
        cached = int(breakdown.get("cachedInputTokens") or 0)
        output = int(breakdown.get("outputTokens") or 0)
    except (TypeError, ValueError):
        return {}
    prompt = max(0, given - cached)
    usage = {"prompt_tokens": prompt, "completion_tokens": max(0, output),
             "total_tokens": prompt + max(0, output)}
    if cached > 0:
        usage["cache_read_tokens"] = cached
    return usage


def engine_turn(result: TurnResult, *, timeout_s: float) -> EngineTurn:
    """A Codex result as a code session's turn."""
    turn = EngineTurn(final_text=result.final_text, session_id=result.thread_id, model=result.model)
    if result.cancelled:
        turn.status = "cancelled"
        return turn
    error = result.error or ""
    if not error:
        if not turn.final_text.strip():
            turn.final_text = "Codex ended the turn without a reply."
        return turn
    lowered = error.lower()
    turn.status = "error"
    if "authentication failed" in lowered or "codex login" in lowered:
        turn.error_code = "signed_out"
        turn.error = "Codex is signed out on this computer. Sign in to Codex again, then continue."
    elif "binary not found" in lowered:
        turn.error_code = "engine_missing"
        turn.error = "Codex is not installed on this computer."
    elif "active writer" in lowered:
        turn.error_code = "open_elsewhere"
        turn.error = ("This session is open in another window. Close it there, "
                      "or continue here in a copy.")
    elif any(s in lowered for s in ("thread not found", "no rollout found", "unknown thread", "no such thread")):
        turn.error_code = "session_missing"
        turn.error = "This Codex session no longer exists on this computer."
    elif "permission settings" in lowered:
        turn.error_code = "settings_refused"
        turn.error = "Codex did not accept this session's permission setting, so nothing was run."
    elif "model is not supported" in lowered or "model_not_found" in lowered:
        name = re.search(r"'([^']+)' model", error)
        turn.error_code = "model_unavailable"
        turn.error = (f"Codex refused {name.group(1) if name else 'this model'}: your plan may not include it, "
                      "or Codex on this computer needs an update. Pick another model for this session, then continue.")
    elif "deadline" in lowered:
        turn.error_code = "timeout"
        turn.error = f"Codex worked longer than {int(timeout_s // 60)} minutes on this turn and was stopped."
    else:
        detail = next((line.strip() for line in error.splitlines() if line.strip()), "")
        turn.error_code = "engine_stopped"
        turn.error = "Codex stopped." + (f" {detail[:_DETAIL_CHARS]}" if detail else "")
    return turn


async def run_codex_turn(
    *,
    codex_bin: str,
    text: str,
    cwd: str,
    session_id: str,
    adopt: str,
    title: str,
    setting: str,
    security: str,
    model: str,
    effort: str,
    timeout_s: float,
    on_text: Callable[[str], Awaitable[None]],
    on_message: Callable[[dict], Awaitable[None]],
    approval_callback: Callable[[dict[str, Any]], Awaitable[dict[str, Any]]],
    should_cancel: Callable[[], bool],
    on_started: Callable[[int], None] | None = None,
    on_step: Callable[[str], Awaitable[None]] | None = None,
    on_session: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, int]], Awaitable[None]] | None = None,
    on_compaction: Callable[..., Awaitable[None]] | None = None,
    session_factory: Callable[..., CodexSession] = CodexSession,
    files: list[TurnFile] | None = None,
) -> EngineTurn:
    """Run one turn. ``session_id``: the Codex thread to continue (empty for
    the first turn). ``adopt``: on a first turn, an outside thread to copy.
    ``on_usage`` gets each model call's tokens as Codex reports them, so a
    turn that is stopped keeps what it spent. ``files``: the owner's files;
    pictures go as Codex's own ``localImage`` inputs, every file's path in
    the text."""
    settings = codex_settings(setting, security)
    if settings is None:
        return EngineTurn(status="error", error_code="not_allowed", session_id=session_id,
                          error="Flowly's permission mode blocks commands, so Codex cannot work here. "
                                "Change it in Permissions to continue.")
    own = bool(session_id)
    config = CodexSessionConfig(
        codex_bin=codex_bin,
        cwd=cwd,
        turn_timeout_s=float(timeout_s),
        # A long build or test run is silent; the turn's own limit bounds it.
        post_tool_quiet_timeout_s=float(timeout_s),
        client_name="flowly",
        managed_tool_callback=False,
        thread_settings=settings,
        thread_name="" if own else title[:120],
        fork_from=adopt if adopt and not own else "",
        model=model,
        effort=effort,
        pass_saved_secrets=False,
    )
    session = session_factory(config=config, approval_callback=approval_callback)
    if own:
        session.set_thread_id(session_id)

    told: list[str] = []

    def tell_session() -> None:
        thread_id = session.thread_id or ""
        if on_session is None or not thread_id or thread_id in told:
            return
        told.append(thread_id)
        try:
            on_session(thread_id)
        except Exception:  # noqa: BLE001 — bookkeeping never fails the turn
            logger.opt(exception=True).warning("[code-sessions] could not keep Codex's thread id")

    counted_total = [0]
    context = {"used": 0, "window": 0}

    async def count(params: dict[str, Any]) -> None:
        # Only this turn's calls (a resumed thread may restore its last
        # turn's count), each once: the thread's running total must grow.
        if not params.get("turnId") or params.get("turnId") != session.current_turn_id:
            return
        usage = params.get("tokenUsage") if isinstance(params.get("tokenUsage"), dict) else {}
        for key, value in (("used", (usage.get("last") or {}).get("totalTokens") if isinstance(usage.get("last"), dict) else None),
                           ("window", usage.get("modelContextWindow"))):
            if type(value) is int and value > 0:
                context[key] = value
        if on_usage is None:
            return
        try:
            total = int((usage.get("total") or {}).get("totalTokens") or 0)
        except (AttributeError, TypeError, ValueError):
            return
        if total <= counted_total[0]:
            return
        counted_total[0] = total
        last = codex_usage(usage.get("last"))
        if last:
            try:
                await on_usage(last)
            except Exception:  # noqa: BLE001 — bookkeeping never fails the turn
                logger.opt(exception=True).warning("[code-sessions] could not count Codex's tokens")

    async def notified(note: dict[str, Any]) -> None:
        # The thread exists once Codex sends anything about the turn.
        tell_session()
        if note.get("method") == "thread/tokenUsage/updated":
            await count(note.get("params") or {})
            return
        if note.get("method") not in ("item/started", "item/completed"):
            return
        params = note.get("params") or {}
        item = params.get("item") if isinstance(params.get("item"), dict) else params
        if item.get("type") == COMPACTION_ITEM and on_compaction is not None:
            await on_compaction("started" if note["method"] == "item/started" else "completed", before=context["used"])
            return
        if on_step is None or note.get("method") != "item/started":
            return
        tool = _STEP_TOOLS.get(str(item.get("type") or ""))
        if tool:
            await on_step(tool)

    try:
        try:
            await session.ensure_client()
        except CodexSpawnError as exc:
            return engine_turn(TurnResult(error=str(exc)), timeout_s=timeout_s)
        if on_started is not None and session.pid:
            try:
                on_started(session.pid)
            except Exception:  # noqa: BLE001 — bookkeeping never fails the turn
                logger.opt(exception=True).warning("[code-sessions] could not record Codex's process")
        pictures = [file.path for file in files or [] if file.picture]
        result = await session.run_turn(
            with_files_note(text, files or [], set(pictures)), stream_callback=on_text,
            on_message=on_message, on_notification=notified, should_cancel=should_cancel,
            images=pictures,
        )
        tell_session()
    finally:
        await session.close()
    turn = engine_turn(result, timeout_s=timeout_s)
    turn.context_used, turn.context_window = context["used"], context["window"]
    if own and not turn.session_id:
        turn.session_id = session_id
    return turn
