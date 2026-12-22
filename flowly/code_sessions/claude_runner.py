"""One Claude Code turn of a code session.

The worker is plain Claude Code: no Flowly system prompt, no Flowly tools,
the person's own Claude Code setup (CLAUDE.md, hooks, plugins) as in their
terminal. Every turn continues the session's own Claude Code session; a
session that is gone is an error, never a silent new one. Adopting an
outside session always continues it in a copy (``--fork-session``).
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Awaitable, Callable

from flowly.claude_code.projector import ClaudeTurnResult
from flowly.claude_code.session import TurnRequest, run_turn
from flowly.code_sessions import ADOPT_LATEST, EngineTurn
from flowly.code_sessions.files import TurnFile, with_files_note
from flowly.code_sessions.permissions import claude_flags

_DETAIL_CHARS = 300


def _resets(epoch: int | None) -> str:
    if not epoch:
        return "It resets by itself."
    when = datetime.fromtimestamp(epoch)
    shown = when.strftime("%H:%M") if when.date() == datetime.now().date() else when.strftime("%b %d, %H:%M")
    return f"It resets at {shown}."


def engine_turn(result: ClaudeTurnResult, *, timeout_s: float) -> EngineTurn:
    """A Claude Code result as a code session's turn."""
    turn = EngineTurn(final_text=result.final_text, session_id=result.session_id or "",
                      usage=dict(result.usage), model=result.model,
                      context_used=result.context_used, context_window=result.context_window)
    if result.cancelled:
        turn.status = "cancelled"
        return turn
    kind = result.error_kind
    if not kind:
        if not turn.final_text.strip():
            turn.final_text = "Claude Code ended the turn without a reply."
        return turn
    turn.status = "error"
    if kind == "auth":
        turn.error_code = "signed_out"
        turn.error = "Claude Code is signed out on this computer. Sign in to Claude Code again, then continue."
    elif kind == "limit":
        turn.error_code = "limit_reached"
        turn.error = f"Your Claude plan's limit is reached. {_resets(result.resets_at)}"
    elif kind == "resume_missing":
        turn.error_code = "session_missing"
        turn.error = "This Claude Code session no longer exists on this computer."
    elif "took longer than" in (result.error_text or ""):
        turn.error_code = "timeout"
        turn.error = f"Claude Code worked longer than {int(timeout_s // 60)} minutes on this turn and was stopped."
    else:
        detail = next((line.strip() for line in (result.error_text or "").splitlines() if line.strip()), "")
        turn.error_code = "engine_stopped"
        turn.error = "Claude Code stopped." + (f" {detail[:_DETAIL_CHARS]}" if detail else "")
    return turn


#: The longest edge a picture is sent at (Anthropic's own limit before it downsizes).
PICTURE_EDGE = 1568


def claude_content(text: str, files: list[TurnFile]) -> list[dict]:
    """The turn's user content: its pictures as image blocks, then the text
    with every file's path (a picture that cannot be read goes by path only)."""
    from pathlib import Path

    from flowly.agent.context import _resize_image_b64

    blocks: list[dict] = []
    shown: set[str] = set()
    for file in files:
        if not file.picture:
            continue
        try:
            data, mime = _resize_image_b64(Path(file.path), file.mime, max_px=PICTURE_EDGE)
        except Exception:  # noqa: BLE001 — an unreadable picture still goes by its path
            data, mime = "", ""
        if data:
            blocks.append({"type": "image", "source": {"type": "base64", "media_type": mime, "data": data}})
            shown.add(file.path)
    blocks.append({"type": "text", "text": with_files_note(text, files, shown)})
    return blocks


async def run_claude_turn(
    *,
    claude_bin: str,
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
    on_permission: Callable[[dict], Awaitable[dict]],
    should_cancel: Callable[[], bool],
    on_started: Callable[[int], None] | None = None,
    on_session: Callable[[str], None] | None = None,
    on_usage: Callable[[dict[str, int]], Awaitable[None]] | None = None,
    on_compaction: Callable[..., Awaitable[None]] | None = None,
    files: list[TurnFile] | None = None,
) -> EngineTurn:
    """Run one turn. ``session_id``: the session to continue (empty for the
    first turn). ``adopt``: on a first turn, an outside session id to
    continue in a copy, or ``"latest"`` for the folder's latest session.
    With ``on_usage`` the tokens are told as they come (a stopped turn keeps
    them) and the returned turn carries none, so nothing counts twice.
    ``files``: the owner's files; pictures go as Claude Code's own image
    blocks, every file's path in the text."""
    mode, prompts = claude_flags(setting, security)
    own = bool(session_id)
    req = TurnRequest(
        system_prompt="",
        user_content=claude_content(text, files or []),
        resume_session_id=session_id or (adopt if adopt and adopt != ADOPT_LATEST else None),
        permission_mode=mode,
        permission_prompts=prompts,
        model=model,
        effort=effort,
        cwd=cwd,
        launch=None,
        own_setup=True,
        tools_allowed=True,
        session_name="" if own else title[:120],
        fork_session=bool(adopt) and not own,
        continue_latest=adopt == ADOPT_LATEST and not own,
        restart_if_missing=False,
    )
    result = await run_turn(
        SimpleNamespace(turn_timeout_s=timeout_s), claude_bin, req,
        on_text=on_text, on_message=on_message, on_permission=on_permission,
        should_cancel=should_cancel, on_started=on_started, on_session=on_session,
        on_usage=on_usage, on_compaction=on_compaction,
    )
    turn = engine_turn(result, timeout_s=timeout_s)
    if on_usage is not None:
        turn.usage = {}
    if own and not turn.session_id:
        turn.session_id = session_id
    return turn
