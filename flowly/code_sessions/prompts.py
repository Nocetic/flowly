"""What a code session asks its owner: permission prompts and questions.

Every prompt goes through Flowly's one ``ApprovalManager`` with the
conversation's key (so it shows where the owner talks to the agent, on the
phone too), carries ``source`` (which session asks: its run, thread,
engine, folder and title) and puts the run in ``waiting_approval`` while it
waits. Flowly never answers a prompt itself: no decision, a timeout or a
failure answers "no". Claude Code's question tool (``AskUserQuestion``)
becomes the owner's question card; its answers go back as Claude Code
expects them.
"""

from __future__ import annotations

import time
from typing import Any, Awaitable, Callable

from loguru import logger

#: Said to the engine when the owner did not answer a question.
NO_ANSWER = "The owner did not answer. Ask in your reply instead."
QUESTION_TOOL = "AskUserQuestion"


def source_of(record: Any, thread: Any) -> dict[str, Any]:
    """Which code session a prompt comes from, for the card."""
    return {
        "runId": record.run_id,
        "threadId": record.thread_id,
        "engine": record.engine,
        "cwd": record.cwd,
        "title": getattr(thread, "title", "") or record.display_name,
    }


def _questions(request: dict[str, Any]) -> tuple[Any, ...]:
    from flowly.clarify.questions import asked_from_arguments

    data = request.get("input") if isinstance(request.get("input"), dict) else {}
    raw = data.get("questions") if isinstance(data.get("questions"), list) else []
    shaped = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        labels = [str(o.get("label") or "") for o in item.get("options") or [] if isinstance(o, dict)]
        shaped.append({"question": item.get("question"), "choices": [l for l in labels if l] or None,
                       "multiple": bool(item.get("multiSelect"))})
    return asked_from_arguments(questions=shaped).questions


async def answer_question(request: dict[str, Any], *, session_key: str, source: dict[str, Any],
                          seconds: int, clarify_manager: Any) -> dict[str, Any]:
    """Claude Code's ``AskUserQuestion``, asked on the owner's question card."""
    from flowly.clarify.questions import ask_questions

    data = request.get("input") if isinstance(request.get("input"), dict) else {}
    try:
        asked = _questions(request)
    except ValueError:
        return {"behavior": "deny", "message": NO_ANSWER}
    try:
        answers = await ask_questions(clarify_manager, asked, session_key=session_key,
                                      seconds=seconds, source=source)
    except Exception:  # noqa: BLE001 — never leave the engine waiting
        logger.exception("[code-sessions] question card failed")
        answers = {}
    given: dict[str, str] = {}
    for question in asked:
        answer = answers.get(question.id)
        if answer is None or answer.skipped:
            continue
        given[question.question] = ", ".join(answer.selected) if answer.selected else str(answer.text)
    if not given:
        return {"behavior": "deny", "message": NO_ANSWER}
    return {"behavior": "allow", "updatedInput": {**data, "answers": given}}


def claude_permission_callback(*, manager: Any, record: Any, thread: Any, timeout_s: float,
                               approval_manager: Any = None, clarify_manager: Any = None,
                               ) -> Callable[[dict], Awaitable[dict]]:
    """Answer Claude Code's ``can_use_tool`` requests with the owner's decision."""
    from flowly.claude_code.approvals import build_permission_callback

    if approval_manager is None:
        from flowly.exec.approval_manager import get_approval_manager

        approval_manager = get_approval_manager()
    session_key = record.parent_session_key
    source = source_of(record, thread)
    stamped = _Stamping(approval_manager, source=source, cwd=record.cwd)
    plain = build_permission_callback(approval_manager=stamped, session_key=session_key, timeout_s=timeout_s)

    async def answer(request: dict) -> dict:
        async with _waiting(manager, record.run_id):
            if str(request.get("tool_name") or "") == QUESTION_TOOL:
                clarify = clarify_manager
                if clarify is None:
                    from flowly.clarify.manager import get_clarify_manager

                    clarify = get_clarify_manager()
                return await answer_question(request, session_key=session_key, source=source,
                                             seconds=int(timeout_s), clarify_manager=clarify)
            return await plain(request)

    return answer


def codex_approval_callback(*, manager: Any, record: Any, thread: Any, timeout_s: float,
                            approval_manager: Any = None) -> Callable[[dict], Awaitable[dict]]:
    """Answer Codex's approval requests with the owner's decision."""
    from flowly.codex.approval_bridge import (
        _COMMAND_APPROVAL,
        _FILE_CHANGE_APPROVAL,
        _build_pending_for_command,
        _build_pending_for_file_change,
        _decision_to_codex,
    )

    if approval_manager is None:
        from flowly.exec.approval_manager import get_approval_manager

        approval_manager = get_approval_manager()
    session_key = record.parent_session_key
    source = source_of(record, thread)

    async def answer(req: dict[str, Any]) -> dict[str, Any]:
        method = req.get("method", "")
        params = req.get("params") or {}
        if method == _COMMAND_APPROVAL:
            pending = _build_pending_for_command(params, session_key)
        elif method == _FILE_CHANGE_APPROVAL:
            pending = _build_pending_for_file_change(params, session_key)
        else:
            # Permission escalations and anything unknown: no.
            return {"decision": "decline"}
        now = time.time()
        pending.created_at, pending.expires_at = now, now + timeout_s
        pending.source = source
        if not pending.request.cwd or pending.request.cwd == "<codex>":
            pending.request.cwd = record.cwd
        async with _waiting(manager, record.run_id):
            try:
                decision = await approval_manager.request_and_wait(pending)
            except Exception:  # noqa: BLE001 — never leave Codex waiting
                logger.exception("[code-sessions] Codex approval failed; declining")
                decision = None
        return {"decision": _decision_to_codex(decision)}

    return answer


class _Stamping:
    """An approval manager that adds the session's source and folder to every card."""

    def __init__(self, inner: Any, *, source: dict[str, Any], cwd: str) -> None:
        self._inner = inner
        self._source = source
        self._cwd = cwd

    async def request_and_wait(self, pending: Any) -> Any:
        pending.source = self._source
        if not pending.request.cwd:
            pending.request.cwd = self._cwd
        return await self._inner.request_and_wait(pending)


class _waiting:
    """The run says it waits for the owner while a prompt is open, then what it did before."""

    def __init__(self, manager: Any, run_id: str) -> None:
        self._manager = manager
        self._run_id = run_id
        self._before: dict[str, Any] = {}

    async def __aenter__(self) -> None:
        record = self._manager.registry.get(self._run_id) if self._manager is not None else None
        self._before = dict(record.activity) if record is not None else {}
        if self._manager is not None:
            await self._manager._progress(self._run_id, {"phase": "waiting_approval"})

    async def __aexit__(self, *exc: Any) -> None:
        if self._manager is None:
            return
        record = self._manager.registry.get(self._run_id)
        if record is None or record.ended_at is not None:
            return
        try:
            await self._manager._progress(self._run_id, self._before or {"phase": "thinking"})
        except Exception:  # noqa: BLE001 — bookkeeping never fails the turn
            logger.opt(exception=True).warning("[code-sessions] could not restore the run's phase")
