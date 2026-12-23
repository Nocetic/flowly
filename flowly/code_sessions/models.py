"""The models each engine offers this computer's sign-in, read from the engine.

Neither list is Flowly's guess: both come from the program itself, and
reading them sends no message to a model.

* Claude Code: the ``initialize`` answer of ``claude -p`` in stream-json
  mode (the list its own model picker shows, with each model's effort
  levels). No message follows, so no model is called; the session is not
  kept (``--no-session-persistence``) and only project settings are read
  (``--setting-sources project``, in an empty folder), so the owner's own
  hooks do not run each time the list is read.
* Codex: ``model/list`` of a short-lived ``codex app-server``, the same
  answer its own pickers read.

Each row is ``{"id", "name", "description", "efforts", "defaultEffort",
"isDefault"}`` (Codex rows also ``configured`` and ``listed``: see
:func:`codex_rows`); ``id`` is what a session's ``model`` takes. A list is kept
for ``MODELS_MAX_AGE_S`` per engine and program. A list that cannot be read
raises :class:`ModelsUnavailable` (the client then takes a typed name).
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
from typing import Any

from loguru import logger

MODELS_TIMEOUT_S = 20.0
MODELS_MAX_AGE_S = 600.0
_CODEX_PAGES = 5
_REQUEST_ID = "flowly-models"

_kept: dict[tuple[str, str], tuple[float, list[dict[str, Any]]]] = {}


class ModelsUnavailable(Exception):
    """The engine did not give its model list (``code``: timeout | unreadable)."""

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def forget_models() -> None:
    _kept.clear()


async def engine_models(engine: str, binary: str, *, refresh: bool = False,
                        timeout_s: float = MODELS_TIMEOUT_S) -> list[dict[str, Any]]:
    """``engine``'s models through ``binary``, kept for a while unless ``refresh``."""
    key = (engine, binary)
    kept = _kept.get(key)
    if kept and not refresh and time.monotonic() - kept[0] < MODELS_MAX_AGE_S:
        return [dict(row) for row in kept[1]]
    read = claude_models if engine == "claude_code" else codex_models
    try:
        rows = await asyncio.wait_for(read(binary, timeout_s=timeout_s), timeout_s + 5.0)
    except asyncio.TimeoutError as exc:
        logger.info("[code-sessions] {} model list did not answer in {}s", engine, timeout_s)
        raise ModelsUnavailable("timeout") from exc
    except (asyncio.CancelledError, ModelsUnavailable):
        raise
    except Exception as exc:
        logger.info("[code-sessions] {} model list failed: {}", engine, type(exc).__name__)
        raise ModelsUnavailable("unreadable") from exc
    if not rows:
        raise ModelsUnavailable("unreadable")
    _kept[key] = (time.monotonic(), rows)
    return [dict(row) for row in rows]


def _text(value: Any, limit: int = 200) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def _levels(values: Any) -> list[str]:
    out: list[str] = []
    for value in values if isinstance(values, list) else []:
        level = _text(value.get("reasoningEffort") if isinstance(value, dict) else value, 32)
        if level and level not in out:
            out.append(level)
    return out


def claude_rows(models: Any) -> list[dict[str, Any]]:
    """Picker rows from Claude Code's ``initialize`` ``models``."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in models if isinstance(models, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = _text(item.get("value"), 100)
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        efforts = _levels(item.get("supportedEffortLevels")) if item.get("supportsEffort") is not False else []
        rows.append({
            "id": model_id,
            "name": _text(item.get("displayName")) or model_id,
            "description": _text(item.get("description"), 400),
            "efforts": efforts,
            "defaultEffort": "",
            # "default" is Claude Code's own choice for the plan.
            "isDefault": model_id == "default",
        })
    return rows


def _codex_row(item: dict[str, Any], model_id: str) -> dict[str, Any]:
    return {
        "id": model_id,
        "name": _text(item.get("displayName")) or model_id,
        "description": _text(item.get("description"), 400),
        "efforts": _levels(item.get("supportedReasoningEfforts")),
        "defaultEffort": _text(item.get("defaultReasoningEffort"), 32),
        "isDefault": item.get("isDefault") is True,
        "configured": False,
        "listed": True,
    }


def codex_rows(models: Any, *, configured: tuple[str, str] = ("", "")) -> list[dict[str, Any]]:
    """Picker rows from Codex's ``model/list`` ``data`` (hidden ones left out).

    ``configured``: the model and effort Codex's own config names, which it
    runs when a session names none. That model is the default row (a hidden
    one is offered for it), with its effort when the model takes it. One the
    account's catalog lacks is a row of its own, ``listed`` false and never
    the default: Codex would refuse it (see :func:`runnable_choice`).
    """
    wanted, wanted_effort = (_text(configured[0], 100), _text(configured[1], 32))
    rows: list[dict[str, Any]] = []
    hidden: dict[str, dict[str, Any]] = {}
    seen: set[str] = set()
    for item in models if isinstance(models, list) else []:
        if not isinstance(item, dict):
            continue
        model_id = _text(item.get("model") or item.get("id"), 100)
        if not model_id or model_id in seen:
            continue
        seen.add(model_id)
        if item.get("hidden") is True:
            hidden[model_id] = _codex_row(item, model_id)
            continue
        rows.append(_codex_row(item, model_id))
    if not wanted:
        return rows
    row = next((r for r in rows if r["id"] == wanted), None)
    if row is None and wanted in hidden:
        row = hidden[wanted]
        rows.append(row)
    if row is None:
        rows.append({"id": wanted, "name": wanted, "description": "", "efforts": [],
                     "defaultEffort": "", "isDefault": False,
                     "configured": True, "configuredEffort": wanted_effort, "listed": False})
        return rows
    for other in rows:
        other["isDefault"] = other is row
    row["configured"] = True
    row["configuredEffort"] = wanted_effort
    if wanted_effort in row["efforts"]:
        row["defaultEffort"] = wanted_effort
    return rows


def runnable_choice(rows: list[dict[str, Any]], model: str, effort: str) -> tuple[str, str]:
    """The model and effort a Codex turn sends, from the session's own choice.

    An empty value leaves it to Codex's config. Two settings there would make
    Codex refuse the turn, so they are replaced: a configured model the
    account's catalog lacks (the list's default runs instead), and a
    configured effort the model that runs does not take (its own default).
    """
    configured = next((r for r in rows if r.get("configured")), None)
    if configured is None:
        return model, effort
    if model:
        target = next((r for r in rows if r["id"] == model), None)
    elif configured.get("listed") is False:
        target = next((r for r in rows if r.get("isDefault") and r.get("listed") is not False), None)
        if target is None:
            return model, effort
        model = target["id"]
    else:
        target = configured
    efforts = (target or {}).get("efforts") or []
    if not efforts:
        return model, effort
    own = target.get("defaultEffort", "") if target.get("defaultEffort", "") in efforts else ""
    if effort:
        return model, effort if effort in efforts else own
    wanted = configured.get("configuredEffort", "")
    return model, own if wanted and wanted not in efforts else ""


async def claude_models(binary: str, *, timeout_s: float = MODELS_TIMEOUT_S) -> list[dict[str, Any]]:
    from flowly.claude_code.cli import end_tree, own_group_kwargs

    with tempfile.TemporaryDirectory(prefix="flowly-models-") as folder:
        process = await asyncio.create_subprocess_exec(
            binary, "-p", "--input-format", "stream-json", "--output-format", "stream-json",
            "--verbose", "--setting-sources", "project", "--no-session-persistence",
            cwd=folder, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL, limit=4 * 1024 * 1024, **own_group_kwargs(),
        )
        try:
            assert process.stdin is not None and process.stdout is not None
            request = {"type": "control_request", "request_id": _REQUEST_ID,
                       "request": {"subtype": "initialize"}}
            process.stdin.write((json.dumps(request) + "\n").encode())
            await process.stdin.drain()

            async def answer() -> dict[str, Any]:
                while True:
                    line = await process.stdout.readline()
                    if not line:
                        raise ModelsUnavailable("unreadable")
                    try:
                        event = json.loads(line)
                    except ValueError:
                        continue
                    if not isinstance(event, dict) or event.get("type") != "control_response":
                        continue
                    response = event.get("response")
                    if not isinstance(response, dict) or response.get("request_id") not in (None, _REQUEST_ID):
                        continue
                    if response.get("subtype") == "error":
                        raise ModelsUnavailable("unreadable")
                    inner = response.get("response")
                    return inner if isinstance(inner, dict) else response

            reply = await asyncio.wait_for(answer(), timeout_s)
        finally:
            # Shielded: a deadline cancels the read, and the program must end anyway.
            await asyncio.shield(_close(process, end_tree))
    return claude_rows(reply.get("models"))


async def _close(process: asyncio.subprocess.Process, end_tree: Any) -> None:
    if process.returncode is not None:
        return
    try:
        if process.stdin is not None and not process.stdin.is_closing():
            process.stdin.close()
        await asyncio.wait_for(process.wait(), 3.0)
    except (asyncio.TimeoutError, OSError):
        await end_tree(process)


async def codex_models(binary: str, *, timeout_s: float = MODELS_TIMEOUT_S) -> list[dict[str, Any]]:
    from pathlib import Path

    from flowly.codex.app_server import CodexAppServerClient

    client = await CodexAppServerClient.spawn(codex_bin=binary, cwd=str(Path.home()),
                                              client_name="flowly-list")
    try:
        items: list[Any] = []
        cursor = ""
        for _ in range(_CODEX_PAGES):
            params: dict[str, Any] = {"includeHidden": True}
            if cursor:
                params["cursor"] = cursor
            page = await client.request("model/list", params, timeout=timeout_s)
            if not isinstance(page, dict):
                raise ModelsUnavailable("unreadable")
            items += page.get("data") if isinstance(page.get("data"), list) else []
            cursor = page.get("nextCursor") if isinstance(page.get("nextCursor"), str) else ""
            if not cursor:
                break
        configured = await _codex_configured(client, timeout_s)
    finally:
        await asyncio.shield(client.close(grace=1.0))
    return codex_rows(items, configured=configured)


async def _codex_configured(client: Any, timeout_s: float) -> tuple[str, str]:
    """The model and effort Codex's own config names (``config/read``), or empty."""
    try:
        answer = await client.request("config/read", {}, timeout=timeout_s)
    except Exception as exc:
        logger.info("[code-sessions] Codex config/read failed: {}", type(exc).__name__)
        return ("", "")
    config = answer.get("config") if isinstance(answer, dict) else None
    if not isinstance(config, dict):
        return ("", "")
    return (_text(config.get("model"), 100), _text(config.get("model_reasoning_effort"), 32))
