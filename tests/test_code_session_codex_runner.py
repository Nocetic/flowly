"""A code session's Codex turn, against the scripted client of
tests/test_codex_session.py (no subprocess)."""

from __future__ import annotations

from typing import Any

import pytest

from flowly.code_sessions.codex_runner import run_codex_turn
from flowly.codex.session import CodexSession, CodexSessionConfig
from tests.test_codex_session import FakeCodexClient

AUTO = {"approvalPolicy": "on-request", "sandbox": "workspace-write", "approvalsReviewer": "auto_review"}
ASK = {"approvalPolicy": "untrusted", "sandbox": "workspace-write", "approvalsReviewer": "user"}


def _echo(settings: dict[str, str], thread: str = "thr_1") -> dict[str, Any]:
    return {"thread": {"id": thread}, "model": "gpt-5.5", "approvalPolicy": settings["approvalPolicy"],
            "approvalsReviewer": settings["approvalsReviewer"], "sandbox": {"type": "workspaceWrite"}}


class Harness:
    def __init__(self) -> None:
        self.fake = FakeCodexClient()
        self.sessions: list[CodexSession] = []
        self.messages: list[dict] = []
        self.text: list[str] = []
        self.steps: list[str] = []
        self.pids: list[int] = []
        self.cancel = False

    def factory(self, *, config: CodexSessionConfig, approval_callback=None) -> CodexSession:
        session = CodexSession(config=config, approval_callback=approval_callback)
        fake = self.fake

        async def ensure_client():
            session._client = fake  # type: ignore[assignment]
            return fake

        session.ensure_client = ensure_client  # type: ignore[method-assign]
        self.sessions.append(session)
        return session

    def reply(self, text: str = "done") -> None:
        self.fake.script_response("turn/start", {"turn": {"id": "trn_1"}})
        self.fake.script_notification("item/started", {"item": {"id": "c1", "type": "commandExecution"}})
        self.fake.script_notification("item/completed", {"item": {
            "id": "c1", "type": "commandExecution", "command": "npm test", "aggregatedOutput": "ok",
            "exitCode": 0, "status": "completed"}})
        self.fake.script_notification("item/completed", {"item": {
            "id": "m1", "type": "agentMessage", "text": text, "phase": "final_answer"}})
        self.fake.script_notification("turn/completed", {"turn": {"status": "completed"}})

    async def run(self, **kw):
        async def on_text(delta):
            self.text.append(delta)

        async def on_message(message):
            self.messages.append(message)

        async def on_step(tool):
            self.steps.append(tool)

        async def approve(request):
            return {"decision": "accept"}

        args = dict(codex_bin="codex", text="Fix the preview", cwd="/work/app", session_id="", adopt="",
                    title="Fix the preview", setting="auto", security="full", model="", effort="",
                    timeout_s=600, on_text=on_text, on_message=on_message, approval_callback=approve,
                    should_cancel=lambda: self.cancel, on_started=self.pids.append, on_step=on_step,
                    session_factory=self.factory)
        args.update(kw)
        return await run_codex_turn(**args)

    def sent(self, method: str) -> list[dict]:
        return [params or {} for m, params, _ in self.fake.requests if m == method]


@pytest.fixture
def h() -> Harness:
    return Harness()


async def test_a_first_turn_starts_names_and_confirms_a_thread(h):
    h.fake.script_response("thread/start", _echo(AUTO))
    h.reply("all green")
    turn = await h.run()
    start = h.sent("thread/start")[0]
    assert {k: start[k] for k in AUTO} == AUTO and start["cwd"] == "/work/app"
    assert h.sent("thread/name/set") == [{"threadId": "thr_1", "name": "Fix the preview"}]
    assert (turn.status, turn.final_text, turn.session_id, turn.model) == ("ok", "all green", "thr_1", "gpt-5.5")
    assert [m["role"] for m in h.messages] == ["assistant", "tool", "assistant"]
    assert h.steps == ["exec_command"]
    assert h.fake.closed
    assert h.sessions[0]._config.pass_saved_secrets is False
    assert h.sessions[0]._config.managed_tool_callback is False


async def test_ask_sends_the_asking_settings(h):
    h.fake.script_response("thread/start", _echo(ASK))
    h.reply()
    turn = await h.run(setting="ask")
    assert {k: h.sent("thread/start")[0][k] for k in ASK} == ASK
    assert turn.status == "ok"


async def test_an_unconfirmed_setting_runs_nothing(h):
    h.fake.script_response("thread/start", {"thread": {"id": "thr_1"}, "approvalPolicy": "never",
                                            "approvalsReviewer": "user", "sandbox": {"type": "dangerFullAccess"}})
    turn = await h.run()
    assert (turn.status, turn.error_code) == ("error", "settings_refused")
    assert h.sent("turn/start") == []
    assert h.fake.closed


async def test_deny_runs_no_process(h):
    turn = await h.run(security="deny")
    assert (turn.status, turn.error_code) == ("error", "not_allowed")
    assert h.sessions == []


async def test_a_later_turn_resumes_with_the_settings(h):
    h.fake.script_response("thread/resume", _echo(AUTO))
    h.reply()
    turn = await h.run(session_id="thr_1")
    resume = h.sent("thread/resume")[0]
    assert resume["threadId"] == "thr_1" and {k: resume[k] for k in AUTO} == AUTO
    assert h.sent("thread/start") == [] and h.sent("thread/name/set") == []
    assert turn.session_id == "thr_1"


async def test_adopting_forks_and_never_writes_to_the_original(h):
    h.fake.script_response("thread/fork", _echo(AUTO, thread="thr_copy"))
    h.reply()
    turn = await h.run(adopt="thr_outside")
    fork = h.sent("thread/fork")[0]
    assert fork["threadId"] == "thr_outside"
    assert all(p.get("threadId") != "thr_outside" for p in h.sent("turn/start"))
    assert turn.session_id == "thr_copy"


async def test_open_elsewhere(h):
    h.fake.script_error("thread/resume", -32600, "thread thr_1 already has an active writer")
    turn = await h.run(session_id="thr_1")
    assert (turn.status, turn.error_code) == ("error", "open_elsewhere")


async def test_a_gone_thread_is_an_error_not_a_new_one(h):
    h.fake.script_response("thread/resume", _echo(AUTO))
    h.fake.script_error("turn/start", -32600, "thread not found: thr_1")
    turn = await h.run(session_id="thr_1")
    assert (turn.status, turn.error_code) == ("error", "session_missing")
    assert h.sent("thread/start") == []


async def test_stopping_interrupts_the_turn(h):
    h.fake.script_response("thread/start", _echo(AUTO))
    h.fake.script_response("turn/start", {"turn": {"id": "trn_1"}})
    h.cancel = True
    turn = await h.run()
    assert turn.status == "cancelled" and turn.error is None
    interrupt = h.sent("turn/interrupt")[0]
    assert interrupt["threadId"] == "thr_1" and interrupt["turnId"] == "trn_1"
    assert h.fake.closed


async def test_model_and_effort_go_with_every_turn(h):
    h.fake.script_response("thread/start", _echo(AUTO))
    h.reply()
    await h.run(model="gpt-5.5", effort="high")
    start = h.sent("turn/start")[0]
    assert (start["model"], start["effort"]) == ("gpt-5.5", "high")


# ── Tokens: each model call as it comes ────────────────────────────────────

def _usage_note(turn: str, last: tuple[int, int, int], total: tuple[int, int, int]) -> dict[str, Any]:
    def breakdown(values: tuple[int, int, int]) -> dict[str, int]:
        inp, cached, out = values
        return {"inputTokens": inp, "cachedInputTokens": cached, "outputTokens": out,
                "reasoningOutputTokens": 0, "totalTokens": inp + out}
    return {"threadId": "thr_1", "turnId": turn,
            "tokenUsage": {"last": breakdown(last), "total": breakdown(total), "modelContextWindow": 272_000}}


def test_codex_tokens_read_like_claude_codes():
    from flowly.code_sessions.codex_runner import codex_usage

    # Codex counts cached input inside inputTokens; Flowly keeps it apart,
    # so the two engines' numbers read the same in one list.
    assert codex_usage({"inputTokens": 1000, "cachedInputTokens": 600, "outputTokens": 50,
                        "reasoningOutputTokens": 10, "totalTokens": 1050}) == {
        "prompt_tokens": 400, "completion_tokens": 50, "cache_read_tokens": 600, "total_tokens": 450}
    assert codex_usage({"inputTokens": 5, "outputTokens": 1}) == {
        "prompt_tokens": 5, "completion_tokens": 1, "total_tokens": 6}
    assert codex_usage(None) == {} and codex_usage({"inputTokens": "x"}) == {}


async def test_every_model_call_of_the_turn_is_counted_as_it_comes(h):
    h.fake.script_response("thread/start", _echo(AUTO))
    h.fake.script_response("turn/start", {"turn": {"id": "trn_1"}})
    # What a resumed thread restores from its last turn is not this turn's.
    h.fake.script_notification("thread/tokenUsage/updated", _usage_note("trn_0", (9, 0, 9), (90, 0, 9)))
    h.fake.script_notification("thread/tokenUsage/updated", _usage_note("trn_1", (1000, 600, 50), (1090, 600, 59)))
    h.fake.script_notification("thread/tokenUsage/updated", _usage_note("trn_1", (1000, 600, 50), (1090, 600, 59)))
    h.fake.script_notification("item/completed", {"item": {
        "id": "m1", "type": "agentMessage", "text": "done", "phase": "final_answer"}})
    h.fake.script_notification("turn/completed", {"turn": {"status": "completed"}})
    # The last call's count can land just after the turn's end.
    h.fake.script_notification("thread/tokenUsage/updated", _usage_note("trn_1", (1200, 1000, 30), (2290, 1600, 89)))
    counted: list[dict] = []

    async def on_usage(usage):
        counted.append(usage)

    turn = await h.run(on_usage=on_usage)
    assert turn.status == "ok" and turn.usage == {}
    # How full it is: what the last call held, not the turn's sum.
    assert (turn.context_used, turn.context_window) == (1230, 272_000)
    assert counted == [
        {"prompt_tokens": 400, "completion_tokens": 50, "cache_read_tokens": 600, "total_tokens": 450},
        {"prompt_tokens": 200, "completion_tokens": 30, "cache_read_tokens": 1000, "total_tokens": 230},
    ]


def test_a_model_the_account_cannot_use_says_so() -> None:
    from flowly.code_sessions.codex_runner import engine_turn
    from flowly.codex.session import TurnResult

    result = TurnResult()
    result.thread_id = "thr"
    result.error = "The 'gpt-x' model is not supported when using Codex with a ChatGPT account."

    turn = engine_turn(result, timeout_s=600)

    assert turn.status == "error"
    assert turn.error_code == "model_unavailable"
    assert "gpt-x" in turn.error
    assert "another model" in turn.error
