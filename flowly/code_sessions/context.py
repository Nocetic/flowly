"""How full a Claude Code session is, from its own record (see ``claude_history``).

The record says how many tokens the last model call held, not how large the
model's context is. The size comes from what Claude Code itself said in
another session on the same model, then from the model catalogue; it is never
guessed: without it only the tokens are given.
"""

from __future__ import annotations

import asyncio
from typing import Any

from loguru import logger

from flowly.code_sessions import claude_history

_CATALOGUE_TIMEOUT_S = 6.0


async def _size(registry: Any, model: str) -> int:
    for thread in registry.threads():
        if thread.engine != "claude_code" or not thread.engine_context_window:
            continue
        runs = registry.runs_of_thread(thread)
        if runs and runs[-1].model == model:
            return int(thread.engine_context_window)
    from flowly.integrations.model_catalog import fetch_models, get_context_window

    # The catalogue's name for it; "[1m]" is Claude Code's own mark.
    model = f"anthropic/{model.split('[', 1)[0]}"
    size = get_context_window(model)
    if not size:
        try:
            await asyncio.wait_for(fetch_models("openrouter"), _CATALOGUE_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 — without it the size stays unknown
            logger.debug("[code-sessions] no model catalogue: {}", type(exc).__name__)
        size = get_context_window(model)
    return int(size or 0)


async def claude_context(registry: Any, session_id: str) -> tuple[int, int]:
    """Tokens held and the context's size; 0 for what is not known."""
    def read() -> tuple[int, str]:
        path = claude_history.record_path(session_id)
        return claude_history.read_context(path) if path else (0, "")

    try:
        used, model = await asyncio.to_thread(read)
    except OSError as exc:
        logger.info("[code-sessions] a Claude Code record could not be read: {}", type(exc).__name__)
        return 0, 0
    size = await _size(registry, model) if used and model else 0
    # A session larger than the size found runs on another one.
    return used, size if size >= used else 0
