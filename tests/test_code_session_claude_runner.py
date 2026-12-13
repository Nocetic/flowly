"""A code session's Claude Code turn, against a fake ``claude``.

The fake (tests/test_claude_code_session.py) records its argv and replays
recorded fixtures: tests/fixtures/code_sessions/claude_code (phase 0
probes) and tests/fixtures/claude_code.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flowly.claude_code import session as session_mod
from flowly.code_sessions.claude_runner import run_claude_turn
from tests.test_claude_code_session import FIXTURES, Fake, Sink

CODE_FIXTURES = Path(__file__).parent / "fixtures" / "code_sessions" / "claude_code"


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "STOP_GRACE_SECONDS", 0.5)
    return Fake(tmp_path)


async def _turn(fake: Fake, *, sink: Sink | None = None, **kw):
    sink = sink or Sink()
    args = dict(claude_bin=str(fake.path), text="Fix the preview", cwd=str(fake.dir), session_id="",
                adopt="", title="Fix the preview", setting="auto", security="full", model="",
                effort="", timeout_s=60, on_text=sink.on_text, on_message=sink.on_message,
                on_permission=sink.on_permission, should_cancel=lambda: sink.cancel)
    args.update(kw)
    return await run_claude_turn(**args), sink


def _argv(fake: Fake, n: int = 0) -> list[str]:
    return fake.records()[n]["argv"]


async def test_a_first_turn_starts_a_named_plain_claude_code_session(fake):
    fake.play("replay:start_named", fixtures=str(CODE_FIXTURES))
    turn, _ = await _turn(fake)
    argv = _argv(fake)
    assert turn.status == "ok" and turn.final_text == "ready"
    assert turn.session_id == "00000000-0000-4000-8000-000000000001"
    assert turn.model == "claude-haiku-5-5"
    assert argv[argv.index("--name") + 1] == "Fix the preview"
    assert "--session-id" in argv
    for absent in ("--append-system-prompt-file", "--mcp-config", "--fork-session", "--setting-sources",
                   "--strict-mcp-config", "--model", "--effort"):
        assert absent not in argv
    assert argv[argv.index("--permission-mode") + 1] == "auto"
    assert fake.records()[0]["cwd"] == str(fake.dir.resolve()) or fake.records()[0]["cwd"] == str(fake.dir)
    assert fake.records()[0]["stdin"]["message"]["content"] == [{"type": "text", "text": "Fix the preview"}]


async def test_a_later_turn_resumes_the_same_session(fake):
    fake.play("replay:resume", fixtures=str(CODE_FIXTURES))
    turn, _ = await _turn(fake, session_id="S1")
    argv = _argv(fake)
    assert argv[argv.index("--resume") + 1] == "S1"
    assert "--fork-session" not in argv and "--name" not in argv
    assert turn.status == "ok"


async def test_adopting_an_outside_session_always_forks(fake):
    fake.play("replay:fork", fixtures=str(CODE_FIXTURES))
    turn, _ = await _turn(fake, adopt="OUTSIDE")
    argv = _argv(fake)
    assert argv[argv.index("--resume") + 1] == "OUTSIDE"
    assert "--fork-session" in argv
    assert turn.session_id and turn.session_id != "OUTSIDE"


async def test_continue_the_latest_session_in_a_copy(fake):
    fake.play("replay:continue_fork", fixtures=str(CODE_FIXTURES))
    await _turn(fake, adopt="latest")
    argv = _argv(fake)
    assert "--continue" in argv and "--fork-session" in argv


async def test_a_later_turn_of_an_adopted_session_resumes_its_copy(fake):
    fake.play("replay:resume", fixtures=str(CODE_FIXTURES))
    await _turn(fake, session_id="COPY", adopt="OUTSIDE")
    argv = _argv(fake)
    assert argv[argv.index("--resume") + 1] == "COPY"
    assert "--fork-session" not in argv


async def test_a_gone_session_is_an_error_not_a_new_one(fake):
    fake.play("replay:text_turn", resume_missing=True, fixtures=str(FIXTURES))
    turn, _ = await _turn(fake, session_id="S1")
    assert turn.status == "error" and turn.error_code == "session_missing"
    assert len(fake.records()) == 1


async def test_signed_out_is_a_plain_error(fake):
    fake.play("replay:signed_out", fixtures=str(FIXTURES))
    turn, _ = await _turn(fake)
    assert (turn.status, turn.error_code) == ("error", "signed_out")
    assert "Sign in" in turn.error


async def test_ask_and_deny_settings(fake):
    fake.play("replay:start_named", fixtures=str(CODE_FIXTURES))
    await _turn(fake, setting="ask")
    argv = _argv(fake)
    assert argv[argv.index("--permission-mode") + 1] == "manual"
    await _turn(fake, setting="auto", security="deny")
    argv = _argv(fake, 1)
    assert argv[argv.index("--permission-prompts") + 1] == "none"


async def test_model_and_effort_only_when_given(fake):
    fake.play("replay:start_named", fixtures=str(CODE_FIXTURES))
    await _turn(fake, model="opus", effort="high")
    argv = _argv(fake)
    assert argv[argv.index("--model") + 1] == "opus"
    assert argv[argv.index("--effort") + 1] == "high"


async def test_a_stopped_turn_is_cancelled_not_an_error(fake):
    fake.play("slow")
    sink = Sink()
    sink.cancel = True
    turn, _ = await _turn(fake, sink=sink)
    assert turn.status == "cancelled" and turn.error is None
