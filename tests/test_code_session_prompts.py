"""What a code session asks goes to its owner, and nothing is allowed without them.

Permission prompts go through Flowly's approval manager with the
conversation's key and the session's ``source``; Claude Code's question tool
becomes the owner's question card. Stopping the session while a prompt waits
closes the prompt.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from flowly.clarify.types import QuestionAnswer
from flowly.code_sessions import prompts
from flowly.exec.approval_manager import ApprovalManager
from flowly.exec.wire import approval_to_wire

from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    CHAT,
    FakeEngine,
    _ended,
    _folder,
    _idle,
    _manager,
    _spawn,
    engines_here,
    home,
)

QUESTION = {
    "subtype": "can_use_tool", "tool_name": "AskUserQuestion", "display_name": "AskUserQuestion",
    "input": {"questions": [{"question": "Do you prefer Red or Blue?", "header": "Color", "options": [
        {"label": "Red", "description": "Choose Red"}, {"label": "Blue", "description": "Choose Blue"}],
        "multiSelect": False}]},
    "tool_use_id": "toolu_q", "requires_user_interaction": True,
}


def _bash(command: str = "npm test") -> dict[str, Any]:
    return {"subtype": "can_use_tool", "tool_name": "Bash", "display_name": "Bash",
            "input": {"command": command, "description": "Run the tests"},
            "permission_suggestions": [], "tool_use_id": "toolu_b"}


class Owner:
    """The approval manager: records each card and answers ``decision`` (or raises)."""

    def __init__(self, decision: Any = "allow-once", *, raises: bool = False, hold: asyncio.Event | None = None):
        self.decision = decision
        self.raises = raises
        self.hold = hold
        self.cards: list[Any] = []
        self.phases: list[str] = []
        self.manager: Any = None
        self.run_id = ""

    async def request_and_wait(self, pending: Any) -> Any:
        self.cards.append(pending)
        if self.manager is not None:
            self.phases.append(self.manager.registry.get(self.run_id).activity.get("phase"))
        if self.hold is not None:
            await self.hold.wait()
        if self.raises:
            raise RuntimeError("surface down")
        return self.decision


class Asker:
    """The question manager: answers the first question it is shown."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.asked: list[Any] = []

    async def request_and_wait(self, pending: Any) -> Any:
        self.asked.append(pending)
        if callable(self.answer):
            return self.answer(pending)
        return self.answer


def _session(tmp_path: Path, engine: str = "claude_code"):
    folder = str(tmp_path)
    record = SimpleNamespace(run_id="r1", thread_id="t1", engine=engine, cwd=folder,
                             parent_session_key=CHAT, display_name="Fix the bug")
    thread = SimpleNamespace(title="Fix the bug")
    return record, thread


async def _running(home: Path, tmp_path: Path):
    """A real code session whose turn is held, for the run-phase checks."""
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path))
    for _ in range(100):
        await asyncio.sleep(0.01)
        if engine.calls:
            break
    return manager, engine, out


# ── Permission prompts ───────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_prompt_carries_the_parents_key_and_source(tmp_path):
    record, thread = _session(tmp_path)
    owner = Owner("allow-once")
    answer = prompts.claude_permission_callback(manager=None, record=record, thread=thread, timeout_s=1800,
                                                approval_manager=owner)
    result = await answer(_bash())
    assert result["behavior"] == "allow"
    card = owner.cards[0]
    assert card.session_key == CHAT and card.request.command == "npm test"
    assert card.request.cwd == str(tmp_path)
    assert card.source == {"runId": "r1", "threadId": "t1", "engine": "claude_code",
                           "cwd": str(tmp_path), "title": "Fix the bug"}
    assert 1799 <= card.expires_at - card.created_at <= 1801
    # The card every surface gets says which session asks.
    assert approval_to_wire(card)["source"]["engine"] == "claude_code"


def test_a_card_without_a_source_is_as_it_was():
    from flowly.exec.types import ExecRequest, PendingApproval

    pending = PendingApproval(id="a", request=ExecRequest(command="ls"), created_at=0, expires_at=1)
    assert "source" not in approval_to_wire(pending)


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", None])
async def test_deny_and_timeout_answer_the_engine(tmp_path, decision):
    record, thread = _session(tmp_path)
    answer = prompts.claude_permission_callback(manager=None, record=record, thread=thread, timeout_s=60,
                                                approval_manager=Owner(decision))
    result = await answer(_bash())
    assert result["behavior"] == "deny"


@pytest.mark.asyncio
async def test_nothing_is_allowed_without_a_decision(tmp_path):
    record, thread = _session(tmp_path)
    answer = prompts.claude_permission_callback(manager=None, record=record, thread=thread, timeout_s=60,
                                                approval_manager=Owner(raises=True))
    assert (await answer(_bash()))["behavior"] == "deny"


@pytest.mark.asyncio
async def test_the_run_says_it_is_waiting(tmp_path, home):
    manager, engine, out = await _running(home, tmp_path)
    run = manager.registry.get(out["run_id"])
    thread = manager.registry.get_thread(out["agent_id"])
    owner = Owner("allow-once")
    owner.manager, owner.run_id = manager, run.run_id
    before = dict(run.activity)
    answer = prompts.claude_permission_callback(manager=manager, record=run, thread=thread, timeout_s=60,
                                                approval_manager=owner)
    await answer(_bash())
    assert owner.phases == ["waiting_approval"]
    assert manager.registry.get(run.run_id).activity == before
    engine.gate.set()
    await _idle(manager)


# ── Codex ────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_codex_command_prompt_reaches_the_owner(tmp_path):
    record, thread = _session(tmp_path, engine="codex")
    owner = Owner("allow-always")
    answer = prompts.codex_approval_callback(manager=None, record=record, thread=thread, timeout_s=1800,
                                             approval_manager=owner)
    result = await answer({"method": "item/commandExecution/requestApproval",
                           "params": {"command": "/bin/zsh -lc 'npm test'", "reason": "needs network"}})
    assert result == {"decision": "acceptForSession"}
    card = owner.cards[0]
    assert card.session_key == CHAT and card.source["engine"] == "codex"
    assert card.request.cwd == str(tmp_path)
    assert 1799 <= card.expires_at - card.created_at <= 1801


@pytest.mark.asyncio
async def test_a_codex_escalation_or_unknown_prompt_is_declined_without_asking(tmp_path):
    record, thread = _session(tmp_path, engine="codex")
    owner = Owner("allow-once")
    answer = prompts.codex_approval_callback(manager=None, record=record, thread=thread, timeout_s=60,
                                             approval_manager=owner)
    for method in ("item/permissions/requestApproval", "item/somethingNew/requestApproval"):
        assert await answer({"method": method, "params": {}}) == {"decision": "decline"}
    assert owner.cards == []


@pytest.mark.asyncio
@pytest.mark.parametrize("decision", ["deny", None])
async def test_a_codex_prompt_declined_or_unanswered_is_declined(tmp_path, decision):
    record, thread = _session(tmp_path, engine="codex")
    answer = prompts.codex_approval_callback(manager=None, record=record, thread=thread, timeout_s=60,
                                             approval_manager=Owner(decision))
    result = await answer({"method": "item/fileChange/requestApproval", "params": {"changes": []}})
    assert result == {"decision": "decline"}


# ── Claude Code's questions ─────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_question_reaches_the_owner_and_its_answer_goes_back(tmp_path):
    record, thread = _session(tmp_path)
    asker = Asker("Blue")
    owner = Owner("deny")
    answer = prompts.claude_permission_callback(manager=None, record=record, thread=thread, timeout_s=1800,
                                                approval_manager=owner, clarify_manager=asker)
    result = await answer(QUESTION)
    assert result == {"behavior": "allow", "updatedInput": {
        **QUESTION["input"], "answers": {"Do you prefer Red or Blue?": "Blue"}}}
    assert owner.cards == []  # a question is not a permission prompt
    card = asker.asked[0]
    assert card.session_key == CHAT and card.source["engine"] == "claude_code"
    assert [q.choices for q in card.questions] == [("Red", "Blue")]
    assert 1799 <= card.expires_at - card.created_at <= 1801


@pytest.mark.asyncio
async def test_several_choices_and_typed_answers_go_back_as_claude_code_reads_them(tmp_path):
    record, thread = _session(tmp_path)
    request = {**QUESTION, "input": {"questions": [
        {"question": "Which formats?", "header": "Formats", "multiSelect": True,
         "options": [{"label": "PDF"}, {"label": "CSV"}, {"label": "JSON"}]},
        {"question": "Anything else?", "header": "Notes", "multiSelect": False,
         "options": [{"label": "No"}, {"label": "Yes"}]},
    ]}}
    asker = Asker(lambda pending: (QuestionAnswer("q1", selected=("PDF", "CSV")),
                                   QuestionAnswer("q2", text="Keep the old names")))
    answer = prompts.claude_permission_callback(manager=None, record=record, thread=thread, timeout_s=60,
                                                approval_manager=Owner(), clarify_manager=asker)
    result = await answer(request)
    assert result["updatedInput"]["answers"] == {"Which formats?": "PDF, CSV",
                                                 "Anything else?": "Keep the old names"}


@pytest.mark.asyncio
@pytest.mark.parametrize("given", [None, ""])
async def test_an_unanswered_question_is_declined(tmp_path, given):
    record, thread = _session(tmp_path)
    answer = prompts.claude_permission_callback(manager=None, record=record, thread=thread, timeout_s=60,
                                                approval_manager=Owner(), clarify_manager=Asker(given))
    assert await answer(QUESTION) == {"behavior": "deny", "message": prompts.NO_ANSWER}


# ── Stop ─────────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_stopping_while_a_prompt_waits_closes_the_prompt(tmp_path, home, monkeypatch):
    import flowly.exec.approval_manager as approval_module

    approvals = ApprovalManager()
    closed: list[tuple[str, str]] = []

    async def on_close(approval_id, reason, session_key):
        closed.append((approval_id, reason))

    approvals.add_close_callback(on_close)
    monkeypatch.setattr(approval_module, "get_approval_manager", lambda: approvals)

    asked = asyncio.Event()
    answers: list[Any] = []

    class Asking(FakeEngine):
        async def __call__(self, **kwargs: Any):
            self.calls.append(kwargs)
            asked.set()
            answers.append(await kwargs["on_permission"](_bash()))
            raise AssertionError("the turn went on after it was stopped")

    engine = Asking()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path))
    await asyncio.wait_for(asked.wait(), 5)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if approvals.list_pending():
            break
    pending = approvals.list_pending()
    assert len(pending) == 1 and pending[0].source["runId"] == out["run_id"]
    assert manager.registry.get(out["run_id"]).activity.get("phase") == "waiting_approval"

    stopped = json.loads(await manager.cancel(out["run_id"], by="owner"))
    assert stopped["status"] == "cancelled"
    record = await _ended(manager, out["run_id"])
    assert record.outcome == "cancelled"
    assert approvals.list_pending() == []
    assert closed == [(pending[0].id, "cancelled")]
    assert answers == []  # nothing was allowed or answered for the owner
