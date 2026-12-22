"""How full a Codex session is, from the last count in its own record.

Codex tells it during a turn, or when a session is reopened, and reopening
writes to the session: a look must not. The count is also in the session's
record, whose place Codex gives itself (``thread/read``, which changes
nothing). The owner's decision, 2026-12-23: of the one session its owner
opens, that one line is read, read only; no other line is even parsed.

Codex compresses older records (``.jsonl.zst``) and still names the plain
file; those are read when this computer can open them. Whatever is not
understood is "not known", as before the next turn.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.code_sessions.claude_history import SCAN_BYTES, _lines_back

READ_TIMEOUT_S = 10.0
#: A larger compressed record is left alone: it can only be read from its start.
COMPRESSED_BYTES = 32 * 1024 * 1024
UNPACKED_BYTES = 512 * 1024 * 1024
_COUNT = b'"token_count"'
_SUMMARY = b'"type":"compacted"'
_HEAD = 200


def _count(line: bytes) -> tuple[int, int] | None:
    try:
        info = json.loads(line)["payload"]["info"]
        used, window = info["last_token_usage"]["total_tokens"], info["model_context_window"]
    except (ValueError, KeyError, TypeError):
        return None
    if type(used) is not int or used <= 0:
        return None
    return used, window if type(window) is int and window >= used else 0


def _from_plain(path: Path) -> tuple[int, int]:
    size = path.stat().st_size
    with open(path, "rb") as handle:
        for offset, line in _lines_back(handle, size):
            if size - offset > SCAN_BYTES or _SUMMARY in line[:_HEAD]:
                break  # summed up since: the count before it no longer holds
            if _COUNT in line[:_HEAD] and (found := _count(line)):
                return found
    return 0, 0


def _from_compressed(path: Path) -> tuple[int, int]:
    try:
        import zstandard
    except ImportError:
        return 0, 0
    if path.stat().st_size > COMPRESSED_BYTES:
        return 0, 0
    held, read = (0, 0), 0
    try:
        with open(path, "rb") as raw, zstandard.ZstdDecompressor().stream_reader(raw, read_across_frames=True) as plain:
            for line in io.BufferedReader(plain):
                read += len(line)
                if read > UNPACKED_BYTES:
                    return 0, 0
                if _SUMMARY in line[:_HEAD]:
                    held = (0, 0)
                elif _COUNT in line[:_HEAD]:
                    held = _count(line) or held
    except zstandard.ZstdError:
        return 0, 0
    return held


def read_context(path: str, session_id: str) -> tuple[int, int]:
    """Tokens held and the context's size; 0 for what is not known."""
    record = Path(path)
    # Codex's answer, checked: a record of this session, and nothing else.
    if not record.is_absolute() or record.suffix != ".jsonl" or not record.stem.endswith(session_id):
        return 0, 0
    if record.is_file():
        return _from_plain(record)
    compressed = Path(f"{path}.zst")
    return _from_compressed(compressed) if compressed.is_file() else (0, 0)


async def codex_context(codex_bin: str, session_id: str, *, timeout_s: float = READ_TIMEOUT_S) -> tuple[int, int]:
    from flowly.codex.app_server import CodexAppServerClient

    async def place() -> Any:
        client = await CodexAppServerClient.spawn(codex_bin=codex_bin, cwd=str(Path.home()), client_name="flowly-list")
        try:
            answer = await client.request("thread/read", {"threadId": session_id, "includeTurns": False}, timeout=timeout_s)
        finally:
            await asyncio.shield(client.close(grace=1.0))
        thread = answer.get("thread") if isinstance(answer, dict) else None
        return thread.get("path") if isinstance(thread, dict) else None

    try:
        path = await asyncio.wait_for(place(), timeout_s)
        if not isinstance(path, str) or not path:
            return 0, 0
        return await asyncio.to_thread(read_context, os.path.normpath(path), session_id)
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 — unknown until the next turn says it
        logger.info("[code-sessions] a Codex session's context could not be read: {}", type(exc).__name__)
        return 0, 0
