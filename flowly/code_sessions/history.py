"""What was said in a session before Flowly continued it.

Codex gives a thread's past turns through its own interface
(``thread/turns/list``, no model call), so they are read there and shown in
the rows Flowly's own sessions have. Claude Code's command line gives no
past messages (Anthropic's Agent SDK does; Flowly does not carry it), and
Flowly reads nothing under ``~/.claude``: they stay in Claude Code, which
still knows them.
"""

from __future__ import annotations

import asyncio
import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.code_sessions.outside import ListFailed

#: Turns in one page. A turn can hold a hundred calls.
PAGE_TURNS = 8
MAX_PAGE_TURNS = 30
HISTORY_TIMEOUT_S = 15.0
#: What one call's arguments or result shows of itself: this is for reading back.
CALL_CHARS = 2_000
#: Past this a page's calls are cut to a line, so it always fits one reply.
PAGE_CHARS = 500_000
SHORT_CALL_CHARS = 160

#: Codex's editor extensions put what was open in front of the person's own words.
_IDE_CONTEXT = "# Context from my IDE setup"
_IDE_REQUEST = "## My request for Codex:"


def _when(seconds: Any) -> str | None:
    if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    return datetime.fromtimestamp(float(seconds), timezone.utc).isoformat()


def _own_words(text: str) -> str:
    if text.startswith(_IDE_CONTEXT) and _IDE_REQUEST in text:
        return text.split(_IDE_REQUEST, 1)[1].strip()
    return text


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _cut_calls(rows: list[dict[str, Any]], limit: int) -> None:
    for row in rows:
        if row.get("role") == "tool" and isinstance(row.get("content"), str):
            row["content"] = _cut(row["content"], limit)
        for call in row.get("tool_calls") or []:
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if not isinstance(arguments, str) or len(arguments) <= limit:
                continue
            # Still an object, so a client reads its short values as before.
            try:
                parsed = json.loads(arguments)
            except ValueError:
                parsed = None
            kept = ({key: _cut(value, max(40, limit // max(1, len(parsed)))) for key, value in parsed.items()
                     if isinstance(value, str)} if isinstance(parsed, dict) else {})
            function["arguments"] = json.dumps(kept, ensure_ascii=False)


async def turn_rows(turn: dict[str, Any]) -> list[dict[str, Any]]:
    """One past Codex turn as conversation rows: the person's words, the calls, the replies."""
    from flowly.codex.projector import CodexEventProjector

    turn_id = str(turn.get("id") or "")
    projector = CodexEventProjector()
    for item in turn.get("items") or []:
        if isinstance(item, dict):
            await projector.handle_notification({"method": "item/completed", "params": {"item": item}})
    rows = [dict(message) for message in projector.finalize_turn().messages]
    began, ended = _when(turn.get("startedAt")), _when(turn.get("completedAt"))
    for index, row in enumerate(rows):
        row["id"] = f"codex:{turn_id}:{index}"
        row["run_id"] = f"codex:{turn_id}"
        at = began if row.get("role") == "user" else (ended or began)
        if at:
            row["timestamp"] = at
        if row.get("role") == "user" and isinstance(row.get("content"), str):
            row["content"] = _own_words(row["content"])
    if turn.get("status") == "interrupted" and rows and rows[-1].get("role") == "assistant":
        rows[-1]["aborted"] = True
    return rows


async def codex_history(codex_bin: str, session_id: str, *, cursor: str = "", limit: int = PAGE_TURNS,
                        before: float | None = None, timeout_s: float = HISTORY_TIMEOUT_S,
                        ) -> tuple[list[dict[str, Any]], str]:
    """One page of a Codex thread's past turns, oldest first, and the cursor of the page before it.

    ``before``: only turns that began before this time (what a copy made
    then was made of). Raises :class:`ListFailed` when it cannot be read.
    """
    from flowly.codex.app_server import CodexAppServerClient

    async def read() -> dict[str, Any]:
        client = await CodexAppServerClient.spawn(codex_bin=codex_bin, cwd=str(Path.home()),
                                                  client_name="flowly-list")
        try:
            params: dict[str, Any] = {"threadId": session_id, "itemsView": "full",
                                      "limit": max(1, min(int(limit), MAX_PAGE_TURNS))}
            if cursor:
                params["cursor"] = cursor
            return await client.request("thread/turns/list", params, timeout=timeout_s)
        finally:
            await asyncio.shield(client.close(grace=1.0))

    try:
        page = await asyncio.wait_for(read(), timeout_s)
    except asyncio.TimeoutError as exc:
        logger.info("[code-sessions] codex thread/turns/list did not answer in {}s", timeout_s)
        raise ListFailed("timeout") from exc
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.info("[code-sessions] codex thread/turns/list failed: {}", type(exc).__name__)
        raise ListFailed("unreadable") from exc
    if not isinstance(page, dict):
        raise ListFailed("unreadable")
    rows: list[dict[str, Any]] = []
    # Codex gives the newest turn first.
    for turn in reversed([t for t in page.get("data") or [] if isinstance(t, dict)]):
        began = turn.get("startedAt")
        if before is not None and isinstance(began, (int, float)) and began >= before:
            continue
        rows += await turn_rows(turn)
    _cut_calls(rows, CALL_CHARS)
    if sum(len(str(row.get("content") or "")) + len(str(row.get("tool_calls") or "")) for row in rows) > PAGE_CHARS:
        _cut_calls(rows, SHORT_CALL_CHARS)
    following = page.get("nextCursor")
    return rows, following if isinstance(following, str) else ""
