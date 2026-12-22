"""When Claude Code or Codex sums its conversation up, the session shows it: live, then as a line in its place."""

from __future__ import annotations

import pytest

from flowly.claude_code.projector import ClaudeCodeProjector
from flowly.code_sessions import history as past
from flowly.code_sessions.runner import _Live

from tests.test_code_session_codex_runner import AUTO, _echo, h  # noqa: F401 — fixture
from tests.test_code_session_runs import FakeEngine, _ended, _folder, _manager, _spawn, engines_here, home  # noqa: F401
from tests.test_feature_rpc_code_sessions import _call, wired  # noqa: F401 — fixture


@pytest.mark.asyncio
async def test_claude_codes_events_tell_a_summary_and_its_text_is_no_message():
    told, messages = [], []

    async def on_message(message):
        messages.append(message)

    async def on_compaction(phase, **facts):
        told.append((phase, facts))

    async def on_text(text):
        messages.append(text)

    projector = ClaudeCodeProjector(on_text, on_message, on_compaction=on_compaction)
    for event in ({"type": "system", "subtype": "status", "status": "compacting"},
                  {"type": "system", "subtype": "compact_boundary", "compact_metadata": {"trigger": "auto", "pre_tokens": 900}},
                  {"type": "system", "subtype": "status", "status": None, "compact_result": "success"},
                  {"type": "user", "isSynthetic": True, "message": {"role": "user", "content": "This session is being continued"}},
                  {"type": "system", "subtype": "compact_boundary", "parent_tool_use_id": "t1"},
                  {"type": "system", "subtype": "status", "status": None, "compact_result": "failed", "compact_error": "x"}):
        await projector.feed(event)
    assert told == [("started", {}), ("completed", {"before": 900, "after": 0}), ("failed", {})]
    assert messages == []


async def test_codexs_item_tells_a_summary(h):
    told = []

    async def on_compaction(phase, **facts):
        told.append(phase)

    h.fake.script_response("thread/start", _echo(AUTO))
    for method in ("item/started", "item/completed"):
        h.fake.script_notification(method, {"item": {"id": "k1", "type": "contextCompaction"}})
    h.reply()
    turn = await h.run(on_compaction=on_compaction)
    assert told == ["started", "completed"] and turn.status == "ok"
    assert [m["role"] for m in h.messages if m.get("tool_calls") or m["role"] == "tool"] == ["assistant", "tool"]


@pytest.mark.asyncio
async def test_codexs_past_turns_keep_the_line():
    rows = await past.turn_rows({"id": "t", "status": "completed", "startedAt": 1, "completedAt": 2, "items": [
        {"type": "userMessage", "id": "u", "content": [{"type": "text", "text": "Go"}]},
        {"type": "contextCompaction", "id": "k"},
        {"type": "agentMessage", "id": "a", "text": "Done."}]})
    assert [row.get("kind") or row["role"] for row in rows] == ["user", "context_boundary", "assistant"]


class _SumsUp(FakeEngine):
    async def __call__(self, **kwargs):
        await kwargs["on_compaction"]("started")
        await kwargs["on_compaction"]("completed", before=900_000, after=60_000)
        return await super().__call__(**kwargs)


@pytest.mark.asyncio
async def test_the_line_is_live_and_stays_in_the_session(tmp_path, home, wired, monkeypatch):
    manager = wired(_manager(home, tmp_path, engine=_SumsUp()))
    sent, phases = [], []
    open_stream, progress = manager._open_stream, manager._progress

    async def opened(*args, **kwargs):
        stream = await open_stream(*args, **kwargs)
        if stream is not None:
            send = stream._send
            stream._send = lambda event, payload, **kw: (sent.append((event, payload)), send(event, payload, **kw))[1]
        return stream

    async def progressed(run_id, activity):
        phases.append(activity.get("phase"))
        return await progress(run_id, activity)

    monkeypatch.setattr(manager, "_open_stream", opened)
    monkeypatch.setattr(manager, "_progress", progressed)
    started = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, started["run_id"])
    live = [payload for event, payload in sent if event == "compaction"]
    assert [payload["phase"] for payload in live] == ["started", "completed"] and "compacting" in phases
    # The line itself is never streamed as something the tool said.
    assert not any("ummar" in str(payload.get("content") or payload.get("text") or "") for event, payload in sent if event == "chat")
    history = await _call("subagents.history", {"runId": started["run_id"]})
    kinds = [m.get("kind") or m["role"] for m in history["messages"]]
    assert kinds == ["subagent_task", "context_boundary", "assistant", "tool", "assistant"]
    # One name for both, so a reread never draws it twice.
    assert history["messages"][1]["id"] == f"boundary:{live[1]['compactionId']}"


@pytest.mark.asyncio
async def test_a_summary_without_a_live_view_is_still_kept():
    class Manager:
        async def _stream_sync(self, *_): ...
        async def _progress(self, *_): ...

    class State:
        journal: list = []
        messages: list = []

    live = _Live(Manager(), "run", State(), None)
    await live.message({"role": "assistant", "content": "Before."})
    await live.compaction("completed")
    assert [row.get("kind") or row["role"] for row in State.journal] == ["assistant", "context_boundary"]
