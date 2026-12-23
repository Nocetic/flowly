"""Claude Code's recorded stream becomes Flowly's reply text and transcript."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flowly.claude_code.projector import (
    MAX_RESULT_CHARS,
    UNFINISHED_RESULT,
    ClaudeCodeProjector,
    flowly_tool_name,
)

FIXTURES = Path(__file__).parent / "fixtures" / "claude_code"


class Run:
    def __init__(self):
        self.text: list[str] = []
        self.messages: list[dict] = []
        self.spent: list[dict] = []

        async def on_text(delta):
            self.text.append(delta)

        async def on_message(message):
            self.messages.append(message)

        async def on_usage(usage):
            self.spent.append(usage)

        self.projector = ClaudeCodeProjector(on_text, on_message, on_usage=on_usage)

    def spent_total(self) -> dict[str, int]:
        total: dict[str, int] = {}
        for usage in self.spent:
            for key, value in usage.items():
                total[key] = total.get(key, 0) + value
        return {key: value for key, value in total.items() if value}

    async def replay(self, events):
        exit_line = {"returncode": 0, "stderr": []}
        for event in events:
            if event.get("type") == "_exit":
                exit_line = event
            elif event.get("type") != "_sent":
                await self.projector.feed(event)
        await self.projector.close_open_calls()
        return self.projector.finish(exit_line["returncode"], exit_line["stderr"])


def _fixture(name: str) -> list[dict]:
    return [json.loads(line) for line in (FIXTURES / f"{name}.jsonl").read_text().splitlines() if line.strip()]


def _event(kind: str, **fields) -> dict:
    return {"type": kind, "session_id": "s-1", "parent_tool_use_id": None, **fields}


def _assistant(*blocks, message_id="msg_1") -> dict:
    return _event("assistant", message={"id": message_id, "role": "assistant", "content": list(blocks)})


def _results(*blocks) -> dict:
    return _event("user", message={"role": "user", "content": list(blocks)})


def _success(text="done") -> dict:
    return _event("result", subtype="success", is_error=False, result=text,
                  usage={"input_tokens": 3, "output_tokens": 5, "cache_read_input_tokens": 7,
                         "cache_creation_input_tokens": 11})


# ── recorded turns ────────────────────────────────────────────────────────


async def test_text_turn_final_text_and_session_id():
    run = Run()
    result = await run.replay(_fixture("text_turn"))
    assert result.final_text == "ready"
    assert result.session_id == "00000000-0000-4000-8000-000000000001"
    assert result.error_kind is None
    assert run.text == ["ready"]
    assert run.messages == []


async def test_partial_turn_streams_text_deltas_in_order():
    run = Run()
    result = await run.replay(_fixture("partial_turn"))
    assert result.error_kind is None
    assert run.text and "".join(run.text) == result.final_text


async def test_partial_text_is_not_sent_twice():
    """The finished assistant event repeats what the deltas already sent."""
    run = Run()
    await run.replay([
        _event("stream_event", event={"type": "message_start", "message": {"id": "msg_9"}}),
        _event("stream_event", event={"type": "content_block_delta",
                                      "delta": {"type": "text_delta", "text": "Hel"}}),
        _event("stream_event", event={"type": "content_block_delta",
                                      "delta": {"type": "text_delta", "text": "lo"}}),
        _assistant({"type": "text", "text": "Hello"}, message_id="msg_9"),
        _success("Hello"),
    ])
    assert run.text == ["Hel", "lo"]


async def test_tool_turn_emits_call_then_result_pair():
    run = Run()
    result = await run.replay(_fixture("tool_turn"))
    assert result.final_text == "probe"
    call, answer = run.messages
    assert call["role"] == "assistant"
    (tool_call,) = call["tool_calls"]
    assert tool_call["function"]["name"] == "claude_bash"
    assert json.loads(tool_call["function"]["arguments"])["command"] == "echo probe"
    assert answer == {"role": "tool", "tool_call_id": tool_call["id"], "name": "claude_bash",
                      "content": "probe"}


async def test_usage_uses_flowly_keys():
    run = Run()
    result = await run.replay(_fixture("tool_turn"))
    assert result.usage["prompt_tokens"] == 4
    assert result.usage["completion_tokens"] == 78
    assert result.usage["cache_read_tokens"] == 55233
    assert result.usage["cache_write_tokens"] == 7208


async def test_mcp_tool_result_blocks_become_text():
    run = Run()
    await run.replay(_fixture("mcp_turn"))
    names = [m["name"] for m in run.messages if m["role"] == "tool"]
    assert names == ["claude_toolsearch", "claude_mcp_probe_probe_value"]
    assert run.messages[-1]["content"] == "value=ok"


async def test_auth_failure_result_is_classified():
    run = Run()
    result = await run.replay(_fixture("signed_out"))
    assert result.error_kind == "auth"
    assert result.final_text == ""


async def test_missing_resume_is_classified():
    run = Run()
    result = await run.replay(_fixture("resume_missing"))
    assert result.error_kind == "resume_missing"


# ── shapes not reproducible on demand ─────────────────────────────────────


def test_flowly_tool_keeps_its_flowly_name():
    assert flowly_tool_name("mcp__flowly-agent__web_search") == "web_search"
    # A person's own registration of Flowly's server is one more MCP server.
    assert flowly_tool_name("mcp__flowly__web_search") == "claude_mcp_flowly_web_search"
    assert flowly_tool_name("mcp__github__create_issue") == "claude_mcp_github_create_issue"
    assert flowly_tool_name("Bash") == "claude_bash"
    assert flowly_tool_name("MultiEdit") == "claude_multiedit"


def _stream(ev: dict, parent: str | None = None) -> dict:
    return {"type": "stream_event", "session_id": "s-1", "parent_tool_use_id": parent, "event": ev}


def _call(message_id: str, *, start: dict, final_output: int | None, parent: str | None = None) -> list[dict]:
    """One model call as Claude Code streams it; ``final_output`` None = cut off before its end."""
    events = [_stream({"type": "message_start", "message": {"id": message_id, "usage": start}}, parent)]
    if final_output is not None:
        events.append(_stream({"type": "message_delta", "delta": {"stop_reason": "end_turn"},
                               "usage": {**start, "output_tokens": final_output}}, parent))
        events.append(_stream({"type": "message_stop"}, parent))
    return events


def _flowly(prompt: int, completion: int, cache_read: int = 0, cache_write: int = 0) -> dict[str, int]:
    usage = {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}
    if cache_read or cache_write:
        usage.update(cache_read_tokens=cache_read, cache_write_tokens=cache_write)
    return usage


START_1 = {"input_tokens": 2, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 10, "output_tokens": 1}
START_2 = {"input_tokens": 3, "cache_read_input_tokens": 200, "cache_creation_input_tokens": 0, "output_tokens": 1}


async def test_a_turn_that_never_ends_keeps_the_tokens_of_its_calls():
    # Stopped: no result event. Each call counts from its own events; the
    # second was cut off, so only what it had sent counts.
    run = Run()
    result = await run.replay(_call("m1", start=START_1, final_output=40)
                              + _call("m2", start=START_2, final_output=None))
    assert result.usage == _flowly(5, 41, 300, 10)
    assert run.spent_total() == {k: v for k, v in _flowly(5, 41, 300, 10).items() if v}


async def test_a_calls_output_is_its_final_count_not_a_snapshot():
    # Claude Code's assistant event carries the output count of the moment its
    # block ended (recorded: 16 there, 78 at the turn's end); message_delta has the final one.
    run = Run()
    snapshot = _assistant({"type": "text", "text": "hi"}, message_id="m1")
    snapshot["message"]["usage"] = {**START_1, "output_tokens": 16}
    events = _call("m1", start=START_1, final_output=None) + [snapshot] + [
        _stream({"type": "message_delta", "delta": {}, "usage": {**START_1, "output_tokens": 78}})]
    result = await run.replay(events)
    assert result.usage == _flowly(2, 78, 100, 10)


async def test_each_token_is_reported_once_as_it_comes():
    run = Run()
    events = _call("m1", start=START_1, final_output=40)
    await run.replay(events + events)  # a repeated event counts nothing twice
    assert run.spent[0]["prompt_tokens"] == 2  # the input counts when the call starts
    assert run.spent_total() == {k: v for k, v in _flowly(2, 40, 100, 10).items() if v}


async def test_the_result_settles_the_count_and_the_difference_is_reported():
    # A Claude Code sub-agent's calls are not projected; the result counts them.
    run = Run()
    inner = _call("m9", start=START_2, final_output=5, parent="toolu_task")
    result_event = _event("result", subtype="success", is_error=False, result="ok", usage={
        "input_tokens": 5, "output_tokens": 45, "cache_read_input_tokens": 300,
        "cache_creation_input_tokens": 10})
    result = await run.replay(_call("m1", start=START_1, final_output=40) + inner + [result_event])
    assert result.usage == _flowly(5, 45, 300, 10)
    assert run.spent_total() == {k: v for k, v in _flowly(5, 45, 300, 10).items() if v}


@pytest.mark.parametrize("name", ["partial_turn", "tool_turn", "mcp_turn", "permission_turn"])
async def test_recorded_turns_report_exactly_their_result(name):
    run = Run()
    result = await run.replay(_fixture(name))
    assert run.spent_total() == {k: v for k, v in result.usage.items() if v}


async def test_subagent_events_are_not_projected():
    run = Run()
    inner = _assistant({"type": "tool_use", "id": "toolu_inner", "name": "Read", "input": {}})
    inner["parent_tool_use_id"] = "toolu_task"
    result = await run.replay([inner, _success("ok")])
    assert run.messages == []
    assert result.final_text == "ok"


async def test_limit_result_is_classified():
    run = Run()
    result = await run.replay([
        _event("rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": 1796794800,
                                                    "rateLimitType": "five_hour"}),
        _event("assistant", error="rate_limit", message={"id": "m", "content": [
            {"type": "text", "text": "Claude usage limit reached"}]}),
        _event("result", subtype="success", is_error=True, result="Claude usage limit reached"),
        {"type": "_exit", "returncode": 1, "stderr": []},
    ])
    assert result.error_kind == "limit"
    assert result.resets_at == 1796794800


async def test_rejected_limit_alone_marks_a_failed_turn_as_limit():
    run = Run()
    result = await run.replay([
        _event("rate_limit_event", rate_limit_info={"status": "rejected", "resetsAt": 1796794800}),
        _event("result", subtype="success", is_error=True, result="API Error"),
    ])
    assert result.error_kind == "limit"


async def test_successful_turn_ignores_limit_events():
    run = Run()
    result = await run.replay([
        _event("rate_limit_event", rate_limit_info={"status": "allowed_warning", "resetsAt": 1}),
        _success("fine"),
    ])
    assert result.error_kind is None
    assert result.resets_at is None


async def test_exit_without_result_is_an_error_with_stderr():
    run = Run()
    result = await run.replay([{"type": "_exit", "returncode": 2, "stderr": ["", "boom happened"]}])
    assert result.error_kind == "other"
    assert result.error_text == "boom happened"


async def test_unpaired_tool_use_is_closed_on_finish():
    run = Run()
    result = await run.replay([
        _assistant({"type": "text", "text": "Checking."},
                   {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls"}}),
        {"type": "_exit", "returncode": -2, "stderr": []},
    ])
    call, answer = run.messages
    assert call["content"] == "Checking."
    assert call["tool_calls"][0]["id"] == "toolu_1"
    assert answer == {"role": "tool", "tool_call_id": "toolu_1", "name": "claude_bash",
                      "content": UNFINISHED_RESULT}
    assert result.error_kind == "other"


async def test_parallel_calls_share_one_assistant_message():
    run = Run()
    await run.replay([
        _assistant({"type": "tool_use", "id": "a", "name": "Read", "input": {"file_path": "x"}}),
        _assistant({"type": "tool_use", "id": "b", "name": "Read", "input": {"file_path": "y"}}),
        _results({"type": "tool_result", "tool_use_id": "a", "content": "X"}),
        _results({"type": "tool_result", "tool_use_id": "b", "content": "Y", "is_error": True}),
        _assistant({"type": "text", "text": "Both read."}, message_id="msg_2"),
        _success("Both read."),
    ])
    roles = [m["role"] for m in run.messages]
    assert roles == ["assistant", "tool", "tool"]
    assert [c["id"] for c in run.messages[0]["tool_calls"]] == ["a", "b"]
    assert run.messages[2]["content"] == "Error: Y"


async def test_text_before_tools_is_not_the_final_reply():
    run = Run()
    result = await run.replay([
        _assistant({"type": "text", "text": "Let me look."},
                   {"type": "tool_use", "id": "t", "name": "Bash", "input": {}}),
        _results({"type": "tool_result", "tool_use_id": "t", "content": "ok"}),
        _assistant({"type": "text", "text": "All good."}, message_id="msg_2"),
        {"type": "_exit", "returncode": 0, "stderr": []},  # no result event
    ])
    assert result.final_text == "All good."


async def test_long_tool_result_is_cut():
    run = Run()
    await run.replay([
        _assistant({"type": "tool_use", "id": "t", "name": "Read", "input": {}}),
        _results({"type": "tool_result", "tool_use_id": "t", "content": "x" * (MAX_RESULT_CHARS + 10)}),
        _success(),
    ])
    content = run.messages[-1]["content"]
    assert content.startswith("x" * MAX_RESULT_CHARS)
    assert content.endswith("(10 more characters)")


@pytest.mark.parametrize("garbage", [None, "text", 3, [], {"type": "user", "message": None}])
async def test_odd_events_are_ignored(garbage):
    run = Run()
    await run.projector.feed(garbage)
    assert run.messages == [] and run.text == []


async def test_a_picture_a_tool_returned_is_kept_for_its_row(tmp_path, monkeypatch):
    """Claude Code's transcript text only marks a picture ``[image]``; the row shows it."""
    import base64
    import io

    from PIL import Image

    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    buffer = io.BytesIO()
    Image.new("RGB", (16, 16), (200, 40, 40)).save(buffer, "PNG")
    data = base64.b64encode(buffer.getvalue()).decode()
    run = Run()
    await run.replay([
        _assistant({"type": "tool_use", "id": "t1", "name": "Read", "input": {"file_path": "/x/render.png"}}),
        _results({"type": "tool_result", "tool_use_id": "t1", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": data}},
        ]}),
        _success(),
    ])
    [tool] = [m for m in run.messages if m["role"] == "tool"]
    assert tool["content"] == "[image]"
    [kept] = tool["media"]
    assert Path(kept).parent == (tmp_path / "media").resolve() and Path(kept).name.startswith("tool-")
    assert Path(kept).read_bytes() == buffer.getvalue()


async def test_a_tool_result_without_pictures_has_no_media(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    run = Run()
    await run.replay([
        _assistant({"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}}),
        _results({"type": "tool_result", "tool_use_id": "t1", "content": "a\nb"}),
        _success(),
    ])
    [tool] = [m for m in run.messages if m["role"] == "tool"]
    assert "media" not in tool


# ── calls shown before they have a result ─────────────────────────────────


def _use(call_id: str, name: str, **data) -> dict:
    return {"type": "tool_use", "id": call_id, "name": name, "input": data}


def _done(call_id: str) -> dict:
    return _results({"type": "tool_result", "tool_use_id": call_id, "content": "ok"})


async def test_calls_are_told_before_their_message():
    told: list = []

    async def on_text(_delta):
        pass

    async def on_message(message):
        told.append(message["role"])

    async def on_calls(calls):
        told.append([call["function"]["name"] for call in calls])
        calls.clear()  # whoever shows them cannot change what is saved

    projector = ClaudeCodeProjector(on_text, on_message, on_calls=on_calls)
    await projector.feed(_assistant(_use("a", "Bash", command="ls")))
    await projector.feed(_assistant(_use("b", "mcp__flowly-agent__workflow", action="list")))
    assert told == [["claude_bash"], ["claude_bash", "workflow"]]
    await projector.feed(_done("a"))
    # "b" still runs: a call of the next message waits, or "b" would be shown as stopped.
    await projector.feed(_assistant(_use("c", "Read", file_path="/w/a.md"), message_id="msg_2"))
    assert told[2:] == ["assistant", "tool"]
    await projector.feed(_done("b"))
    await projector.feed(_done("c"))
    await projector.feed(_assistant(_use("d", "Read", file_path="/w/b.md"), message_id="msg_3"))
    assert told[4:] == ["assistant", "tool", "tool", ["claude_read"]]


async def test_a_failing_listener_never_fails_the_turn():
    run = Run()

    async def broken(_calls):
        raise RuntimeError("no client")

    run.projector._on_calls = broken
    result = await run.replay([_assistant(_use("a", "Bash", command="ls")), _done("a"), _success()])
    assert result.final_text == "done" and [m["role"] for m in run.messages] == ["assistant", "tool"]


async def test_a_turn_says_how_full_the_context_is():
    # The last model call's own tokens, not the turn's sum; the size as the result gives it.
    run = Run()
    result = await run.replay(_fixture("tool_turn"))
    last = {}
    for event in _fixture("tool_turn"):
        usage = (event.get("message") or {}).get("usage") if event.get("type") == "assistant" else None
        if usage:
            last = usage
    held = sum(last.get(key) or 0 for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
    assert held <= result.context_used < held + 1000
    assert result.context_window == 1_000_000
