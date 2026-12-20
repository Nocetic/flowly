"""One turn on Claude Code: arguments, private files, resume, prompts, stopping.

A fake ``claude`` (a Python script) records what it was given and plays a
scenario: a recorded fixture, a permission prompt, or a process that will not
end.
"""

from __future__ import annotations

import json
import os
import stat
import sys
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest

from flowly.claude_code import session as session_mod
from flowly.claude_code.session import TurnRequest, build_argv, run_turn
from flowly.mcp.server.tool_bridge import GRANT_ENV

FIXTURES = Path(__file__).parent / "fixtures" / "claude_code"

FAKE = r'''#!{python}
import json, os, signal, subprocess, sys, time
D = {dir!r}
scenario = json.load(open(os.path.join(D, "scenario.json")))
argv = sys.argv[1:]
def arg(flag):
    return argv[argv.index(flag) + 1] if flag in argv else None
rec = {{"argv": argv, "env": sorted(os.environ), "cwd": os.getcwd(), "pid": os.getpid()}}
pf = arg("--append-system-prompt-file")
if pf:
    rec["prompt_file"] = pf
    rec["prompt_mode"] = oct(os.stat(pf).st_mode & 0o777)
    rec["prompt_dir_mode"] = oct(os.stat(os.path.dirname(pf)).st_mode & 0o777)
    rec["prompt"] = open(pf).read()
mf = arg("--mcp-config")
if mf:
    rec["mcp_file"] = mf
    rec["mcp_mode"] = oct(os.stat(mf).st_mode & 0o777)
    rec["mcp"] = json.load(open(mf))
rec["stdin"] = json.loads(sys.stdin.readline())
def out(event):
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()
def save():
    with open(os.path.join(D, "record.jsonl"), "a") as f:
        f.write(json.dumps(rec) + "\n")
def replay(name):
    save()
    rc, err = 0, []
    for line in open(os.path.join(scenario["fixtures"], name + ".jsonl")):
        e = json.loads(line)
        if e["type"] == "_exit":
            rc, err = e["returncode"], e["stderr"]
        elif e["type"] != "_sent":
            out(e)
    for line in err:
        sys.stderr.write(line + "\n")
    sys.exit(rc)
mode = scenario["mode"]
if scenario.get("resume_missing") and "--resume" in argv:
    mode = "replay:resume_missing"
if mode.startswith("replay:"):
    replay(mode.split(":", 1)[1])
sid = {{"session_id": "s-fake"}}
out(dict(type="system", subtype="init", **sid))
if mode in ("permission", "unknown_request"):
    sub = "can_use_tool" if mode == "permission" else "hook_callback"
    out({{"type": "control_request", "request_id": "req-1", "request": {{
        "subtype": sub, "tool_name": "Write", "input": {{"file_path": "/tmp/x", "content": "y"}},
        "tool_use_id": "toolu_w"}}}})
    rec["answer"] = json.loads(sys.stdin.readline())
    save()
    out(dict(type="assistant", message={{"id": "m1", "content": [{{"type": "text", "text": "written"}}]}},
             parent_tool_use_id=None, **sid))
    out(dict(type="result", subtype="success", is_error=False, result="written", **sid))
    sys.exit(0)
if mode == "stubborn":
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    child = subprocess.Popen(["sleep", "30"])
    rec["child"] = child.pid
    save()
    out(dict(type="assistant", message={{"id": "m1", "content": [{{"type": "text", "text": "partial"}}]}},
             parent_tool_use_id=None, **sid))
    time.sleep(30)
    sys.exit(0)
if mode == "slow":
    save()
    time.sleep(30)
    sys.exit(0)
if mode == "spent":
    # One whole model call, then a second that never ends: stopped mid-turn.
    save()
    def stream(ev):
        out(dict(type="stream_event", event=ev, parent_tool_use_id=None, **sid))
    stream({{"type": "message_start", "message": {{"id": "m1", "usage": {{
        "input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10,
        "output_tokens": 1}}}}}})
    stream({{"type": "content_block_delta", "index": 0, "delta": {{"type": "text_delta", "text": "working"}}}})
    stream({{"type": "message_delta", "delta": {{"stop_reason": "tool_use"}}, "usage": {{
        "input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10,
        "output_tokens": 40}}}})
    stream({{"type": "message_stop"}})
    stream({{"type": "message_start", "message": {{"id": "m2", "usage": {{
        "input_tokens": 3, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 0,
        "output_tokens": 1}}}}}})
    time.sleep(30)
    sys.exit(0)
'''


class Fake:
    def __init__(self, directory: Path):
        self.dir = directory
        self.path = directory / "claude"
        self.path.write_text(FAKE.format(python=sys.executable, dir=str(directory)))
        self.path.chmod(self.path.stat().st_mode | stat.S_IXUSR)
        self.play("replay:text_turn")

    def play(self, mode: str, **extra) -> None:
        (self.dir / "scenario.json").write_text(json.dumps({"mode": mode, "fixtures": str(FIXTURES), **extra}))

    def records(self) -> list[dict]:
        path = self.dir / "record.jsonl"
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


@pytest.fixture
def fake(tmp_path, monkeypatch):
    monkeypatch.setattr(session_mod, "STOP_GRACE_SECONDS", 0.5)
    return Fake(tmp_path)


CFG = SimpleNamespace(turn_timeout_s=60)


def _req(**fields) -> TurnRequest:
    base = dict(system_prompt="You are Ada, Hakan's personal agent.",
                user_content=[{"type": "text", "text": "hello"}], resume_session_id=None)
    base.update(fields)
    return TurnRequest(**base)


class Sink:
    def __init__(self):
        self.usage: list[dict] = []
        self.text: list[str] = []
        self.messages: list[dict] = []
        self.prompts: list[dict] = []
        self.cancel = False

    async def on_text(self, delta):
        self.text.append(delta)

    async def on_message(self, message):
        self.messages.append(message)

    async def on_permission(self, request):
        self.prompts.append(request)
        return {"behavior": "allow", "updatedInput": request["input"]}


async def _run(fake: Fake, req: TurnRequest, sink: Sink | None = None, cfg=CFG, **kw):
    sink = sink or Sink()
    result = await run_turn(cfg, str(fake.path), req, on_text=sink.on_text, on_message=sink.on_message,
                            on_permission=kw.get("on_permission", sink.on_permission),
                            should_cancel=kw.get("should_cancel", lambda: sink.cancel))
    return result, sink


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ── arguments, files, env ─────────────────────────────────────────────────


@pytest.mark.parametrize("mode", ["bypassPermissions"])
def test_build_argv_refuses_bypass(mode):
    with pytest.raises(ValueError):
        build_argv("claude", _req(permission_mode=mode), prompt_file="p", mcp_file=None,
                   session=("--session-id", "x"))


async def test_argv_never_bypasses_or_bares(fake):
    await _run(fake, _req())
    argv = fake.records()[0]["argv"]
    for forbidden in ("--bare", "--dangerously-skip-permissions",
                      "--allow-dangerously-skip-permissions", "bypassPermissions"):
        assert forbidden not in argv
    assert argv[:7] == ["-p", "--input-format", "stream-json", "--output-format", "stream-json",
                        "--verbose", "--include-partial-messages"]
    assert argv[argv.index("--permission-mode") + 1] == "manual"
    assert argv[argv.index("--permission-prompts") + 1] == "host"
    assert argv[argv.index("--permission-prompt-tool") + 1] == "stdio"
    assert argv[argv.index("--system-prompt-snapshot") + 1] == "off"


async def test_grant_reaches_claude_only_through_the_private_mcp_file(fake):
    launch = SimpleNamespace(command="/usr/bin/python3", args=["-m", "flowly", "mcp", "tools"],
                             env={GRANT_ENV: "grant-secret-123", "FLOWLY_QUIET": "1"})
    await _run(fake, _req(launch=launch))
    rec = fake.records()[0]
    assert "grant-secret-123" not in " ".join(rec["argv"])
    assert GRANT_ENV not in rec["env"]
    assert rec["mcp_mode"] == "0o600"
    server = rec["mcp"]["mcpServers"]["flowly-agent"]
    assert server["env"][GRANT_ENV] == "grant-secret-123"
    assert server["command"] == "/usr/bin/python3"
    assert not os.path.exists(rec["mcp_file"])


async def test_child_env_adds_nothing(fake, monkeypatch):
    monkeypatch.setenv("FLOWLY_TEST_MARKER", "1")
    await _run(fake, _req())
    child = set(fake.records()[0]["env"])
    assert child - set(os.environ) <= {"__CF_USER_TEXT_ENCODING"}
    for credential in ("ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        assert credential not in child or credential in os.environ


async def test_system_prompt_file_is_private_and_removed(fake):
    await _run(fake, _req())
    rec = fake.records()[0]
    assert rec["prompt"] == "You are Ada, Hakan's personal agent."
    assert rec["prompt_mode"] == "0o600"
    assert rec["prompt_dir_mode"] == "0o700"
    assert not os.path.exists(rec["prompt_file"])
    assert not os.path.exists(os.path.dirname(rec["prompt_file"]))


async def test_flag_choices(fake):
    await _run(fake, _req(permission_prompts="none", permission_mode="auto", model="default",
                          own_setup=True))
    await _run(fake, _req(model="opus", effort="high", own_setup=False, cwd=str(fake.dir)))
    first, second = (r["argv"] for r in fake.records())
    assert "--permission-prompt-tool" not in first
    assert first[first.index("--permission-mode") + 1] == "auto"
    assert "--model" not in first and "--setting-sources" not in first
    assert "--strict-mcp-config" not in first and "--mcp-config" not in first
    assert second[second.index("--model") + 1] == "opus"
    assert second[second.index("--effort") + 1] == "high"
    assert second[second.index("--setting-sources") + 1] == "project,local"
    assert "--strict-mcp-config" in second
    assert fake.records()[1]["cwd"] == os.path.realpath(fake.dir)


async def test_turn_without_tools_gives_claude_code_none(fake):
    """A turn the owner allowed no tools: none of Claude Code's own, no MCP
    server (theirs or Flowly's), and the grant never written to disk."""
    launch = SimpleNamespace(command="/usr/bin/python3", args=[], env={GRANT_ENV: "grant-secret-123"})
    await _run(fake, _req(launch=launch, tools_allowed=False, own_setup=True))
    rec = fake.records()[0]
    argv = rec["argv"]
    assert argv[argv.index("--tools") + 1] == ""
    assert "--strict-mcp-config" in argv
    assert "--mcp-config" not in argv and "mcp" not in rec
    assert argv.count("--strict-mcp-config") == 1


async def test_missing_binary_is_an_error(fake):
    sink = Sink()
    result = await run_turn(CFG, str(fake.dir / "nope"), _req(), on_text=sink.on_text,
                            on_message=sink.on_message, on_permission=sink.on_permission,
                            should_cancel=lambda: False)
    assert result.error_kind == "other"
    assert "could not start" in result.error_text


# ── conversation ──────────────────────────────────────────────────────────


async def test_first_turn_uses_session_id_second_resumes(fake):
    first, _ = await _run(fake, _req(seed_text="user: earlier"))
    assert first.final_text == "ready"
    assert first.session_id == "00000000-0000-4000-8000-000000000001"
    await _run(fake, _req(resume_session_id=first.session_id, seed_text="user: earlier"))
    one, two = fake.records()
    uuid.UUID(one["argv"][one["argv"].index("--session-id") + 1])
    assert "--resume" not in one["argv"]
    assert two["argv"][two["argv"].index("--resume") + 1] == first.session_id
    # A resumed conversation already has the history: no seed.
    assert two["stdin"] == {"type": "user", "message": {"role": "user", "content": [
        {"type": "text", "text": "hello"}]}}


async def test_new_conversation_without_history_sends_only_the_message(fake):
    await _run(fake, _req())
    assert fake.records()[0]["stdin"]["message"]["content"] == [{"type": "text", "text": "hello"}]


async def test_missing_resume_falls_back_to_seeded_new_session(fake):
    fake.play("replay:text_turn", resume_missing=True)
    result, _ = await _run(fake, _req(resume_session_id="gone-id", seed_text="user: hi\nassistant: hello"))
    first, second = fake.records()
    assert "--resume" in first["argv"]
    assert "--session-id" in second["argv"]
    content = second["stdin"]["message"]["content"]
    assert content[0]["text"].startswith("<earlier_conversation>")
    assert "assistant: hello" in content[0]["text"]
    assert content[1] == {"type": "text", "text": "hello"}
    assert result.error_kind is None
    assert result.final_text == "ready"


async def test_tool_calls_reach_the_transcript(fake):
    fake.play("replay:tool_turn")
    result, sink = await _run(fake, _req())
    assert [m["role"] for m in sink.messages] == ["assistant", "tool"]
    assert result.final_text == "probe"


async def test_signed_out_turn_is_an_auth_error(fake):
    fake.play("replay:signed_out")
    result, _ = await _run(fake, _req())
    assert result.error_kind == "auth"


# ── permission prompts ────────────────────────────────────────────────────


async def test_permission_prompt_is_answered_on_stdin(fake):
    fake.play("permission")
    result, sink = await _run(fake, _req())
    (asked,) = sink.prompts
    assert asked["tool_name"] == "Write"
    answer = fake.records()[0]["answer"]
    assert answer == {"type": "control_response", "response": {
        "subtype": "success", "request_id": "req-1",
        "response": {"behavior": "allow", "updatedInput": {"file_path": "/tmp/x", "content": "y"}}}}
    assert result.final_text == "written"


async def test_permission_handler_failure_denies(fake):
    fake.play("permission")

    async def broken(_request):
        raise RuntimeError("approval store down")

    await _run(fake, _req(), on_permission=broken)
    decision = fake.records()[0]["answer"]["response"]["response"]
    assert decision["behavior"] == "deny"


async def test_unknown_control_request_gets_an_error_reply(fake):
    fake.play("unknown_request")
    _, sink = await _run(fake, _req())
    assert sink.prompts == []
    response = fake.records()[0]["answer"]["response"]
    assert response["subtype"] == "error" and response["request_id"] == "req-1"


# ── stopping ──────────────────────────────────────────────────────────────


async def test_a_stopped_turn_keeps_the_tokens_of_the_calls_it_made(fake):
    fake.play("spent")
    sink = Sink()
    result, _ = await _run(fake, _req(), sink, should_cancel=lambda: bool(sink.text))
    assert result.cancelled is True
    assert result.usage == {"prompt_tokens": 5, "completion_tokens": 41, "total_tokens": 46,
                            "cache_read_tokens": 300, "cache_write_tokens": 10}


async def test_cancel_interrupts_then_kills(fake):
    fake.play("stubborn")  # ignores the interrupt
    sink = Sink()

    async def on_text(delta):
        sink.text.append(delta)
        sink.cancel = True

    sink.on_text = on_text
    started = time.monotonic()
    result, _ = await _run(fake, _req(), sink)
    elapsed = time.monotonic() - started
    rec = fake.records()[0]
    assert result.cancelled is True
    assert result.error_kind is None
    assert result.final_text == "partial"
    assert elapsed < 5
    assert not _alive(rec["pid"])
    deadline = time.monotonic() + 2
    while _alive(rec["child"]) and time.monotonic() < deadline:
        time.sleep(0.05)
    assert not _alive(rec["child"])


async def test_timeout_ends_turn_with_other_error(fake):
    fake.play("slow")
    result, _ = await _run(fake, _req(), cfg=SimpleNamespace(turn_timeout_s=0.5))
    assert result.error_kind == "other"
    assert "longer than" in result.error_text
    assert not _alive(fake.records()[0]["pid"])


# ── code sessions (flowly.code_sessions) ──────────────────────────────────


async def test_an_empty_system_prompt_adds_no_prompt_file(fake):
    await _run(fake, _req(system_prompt=""))
    argv = fake.records()[0]["argv"]
    assert "--append-system-prompt-file" not in argv
    assert "--system-prompt-snapshot" not in argv
    await _run(fake, _req())
    assert "--append-system-prompt-file" in fake.records()[1]["argv"]


async def test_a_named_session(fake):
    await _run(fake, _req(system_prompt="", session_name="Fix the preview"))
    argv = fake.records()[0]["argv"]
    assert argv[argv.index("--name") + 1] == "Fix the preview"


async def test_fork_resumes_in_a_copy(fake):
    fake.play("replay:text_turn")
    await _run(fake, _req(system_prompt="", resume_session_id="outside-1", fork_session=True))
    argv = fake.records()[0]["argv"]
    assert argv[argv.index("--resume") + 1] == "outside-1"
    assert "--fork-session" in argv


async def test_continue_latest_in_a_copy(fake):
    await _run(fake, _req(system_prompt="", continue_latest=True, fork_session=True))
    argv = fake.records()[0]["argv"]
    assert "--continue" in argv and "--fork-session" in argv
    assert "--resume" not in argv and "--session-id" not in argv


async def test_a_gone_session_is_an_error_when_a_restart_is_not_wanted(fake):
    fake.play("replay:text_turn", resume_missing=True)
    result, _ = await _run(fake, _req(system_prompt="", resume_session_id="gone", restart_if_missing=False))
    assert result.error_kind == "resume_missing"
    assert len(fake.records()) == 1


async def test_a_gone_session_is_never_restarted_for_a_fork(fake):
    fake.play("replay:text_turn", resume_missing=True)
    result, _ = await _run(fake, _req(system_prompt="", resume_session_id="gone", fork_session=True))
    assert result.error_kind == "resume_missing"
    assert len(fake.records()) == 1


async def test_on_started_gets_the_child_pid(fake):
    pids: list[int] = []
    sink = Sink()
    await run_turn(CFG, str(fake.path), _req(), on_text=sink.on_text, on_message=sink.on_message,
                   on_permission=sink.on_permission, should_cancel=lambda: False,
                   on_started=pids.append)
    assert pids == [fake.records()[0]["pid"]]


async def test_the_model_claude_code_runs_is_kept(fake):
    fake.play("replay:text_turn")
    result, _ = await _run(fake, _req())
    import json as _json
    init = next(e for e in map(_json.loads, (FIXTURES / "text_turn.jsonl").read_text().splitlines())
                if e.get("subtype") == "init")
    assert result.model == init.get("model", "")
