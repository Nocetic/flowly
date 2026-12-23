"""Going on with a code session: its settings, how full it is, what was said before.

A fake ``codex app-server`` answers ``thread/turns/list`` in the shape the
real one gave on 2026-12-23 (codex-cli 0.156.0: newest turn first, full
items, times in seconds).
"""

from __future__ import annotations

import json

import pytest

from flowly.agent.subagent_threads import decode_thread
from flowly.channels.feature_rpc import FeatureRpcError
from flowly.code_sessions import EngineTurn, availability
from flowly.code_sessions import history as past
from flowly.code_sessions.outside import ListFailed

from tests.test_code_session_list import _fake
from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    FakeEngine,
    _ended,
    _folder,
    _manager,
    _spawn,
    engines_here,
    home,
)
from tests.test_feature_rpc_code_sessions import _call, _start_params, wired  # noqa: F401 — fixture

OUTSIDE = "T-history-0001"


def _turn(number: int, *items: dict, status: str = "completed") -> dict:
    return {"id": f"turn-{number}", "status": status, "startedAt": 1000 * number, "completedAt": 1000 * number + 60,
            "itemsView": "full", "items": list(items)}


def _said(text: str) -> dict:
    return {"type": "userMessage", "id": "u1", "clientId": None, "content": [{"type": "text", "text": text, "text_elements": []}]}


def _replied(text: str) -> dict:
    return {"type": "agentMessage", "id": "m1", "text": text, "phase": "final_answer"}


def _ran(command: str, output: str) -> dict:
    return {"type": "commandExecution", "id": "c1", "command": command, "cwd": "/work", "aggregatedOutput": output,
            "exitCode": 0, "status": "completed"}


TURNS = {
    "": {"data": [_turn(3, _said("Now the tests"), _replied("They pass.")),
                  _turn(2, _said("Fix it"), {"type": "reasoning", "id": "r", "summary": [], "content": []},
                        _ran("git diff", "x" * 9000), {"type": "webSearch", "id": "w1", "query": "relay 502", "results": None, "action": None},
                        _replied("Fixed."))], "nextCursor": "older"},
    "older": {"data": [_turn(1, _said("# Context from my IDE setup:\n\n## Open tabs: a.py\n\n## My request for Codex:\nWhat is this?"),
                             _replied("A relay."), status="interrupted")], "nextCursor": None},
}


def _codex(tmp_path) -> str:
    log = tmp_path / "turns.log"
    return _fake(tmp_path / "codex", f"""
import json, sys
pages = json.loads({json.dumps(json.dumps(TURNS))})
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    if msg["method"] == "initialize":
        answer = {{"result": {{"userAgent": "fake"}}}}
    elif msg["method"] == "thread/turns/list" and msg["params"]["threadId"] == {OUTSIDE!r}:
        open({str(log)!r}, "a").write(json.dumps(msg["params"]) + "\\n")
        answer = {{"result": pages[msg["params"].get("cursor") or ""]}}
    else:
        answer = {{"error": {{"code": -32602, "message": "no"}}}}
    print(json.dumps({{"id": msg["id"], **answer}}), flush=True)
""")


def _texts(messages: list[dict]) -> list[tuple[str, str]]:
    return [(m["role"], m["content"][0]["text"][:20]) for m in messages]


# ── What was said before ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_codex_sessions_past_turns_read_like_flowlys_own(tmp_path, home, wired, monkeypatch):
    wired(_manager(home, tmp_path))
    monkeypatch.setattr(availability, "codex_bin", lambda config: _codex(tmp_path))
    out = await _call("code.sessions.history", {"engine": "codex", "sessionId": OUTSIDE, "limit": 2})
    assert out["readable"] is True and out["nextCursor"] == "older"
    # Oldest first; what Codex thought is not shown.
    assert _texts(out["messages"]) == [
        ("user", "Fix it"), ("assistant", ""), ("tool", "x" * 20), ("assistant", ""), ("tool", "(no results)"),
        ("assistant", "Fixed."), ("user", "Now the tests"), ("assistant", "They pass.")]
    names = [m["tool_calls"][0]["function"]["name"] for m in out["messages"] if m.get("tool_calls")]
    assert names == ["exec", "web_search"]
    # Each turn is one run, each row has its own id and time, long output is cut.
    assert out["messages"][0]["runId"] == out["messages"][5]["runId"] != out["messages"][6]["runId"]
    assert len({m["id"] for m in out["messages"]}) == len(out["messages"])
    assert out["messages"][0]["timestamp"].startswith("1970-01-01T00:33:20")
    assert len(out["messages"][2]["content"][0]["text"]) <= past.CALL_CHARS + 1

    older = await _call("code.sessions.history", {"engine": "codex", "sessionId": OUTSIDE, "cursor": "older"})
    # What the editor put in front of the person's words is left out.
    assert _texts(older["messages"]) == [("user", "What is this?"), ("assistant", "A relay.")]
    assert older["messages"][1]["aborted"] is True and older["nextCursor"] is None


@pytest.mark.asyncio
async def test_a_copy_shows_only_what_came_before_it(tmp_path, home, wired, monkeypatch):
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    monkeypatch.setattr(availability, "codex_bin", lambda config: _codex(tmp_path))
    out = await _call("code.sessions.start", _start_params(
        _folder(tmp_path), engine="codex", adopt={"engine": "codex", "sessionId": OUTSIDE}))
    await _ended(manager, out["runId"])
    # The original went on after the copy was made (its third turn).
    manager.registry.update_thread(out["threadId"], created_at=2500.0)
    monkeypatch.setattr(manager.registry.get_thread(out["threadId"]), "created_at", 2500.0)
    history = await _call("code.sessions.history", {"threadId": out["threadId"]})
    assert [text for role, text in _texts(history["messages"]) if role == "user"] == ["Fix it"]


@pytest.mark.asyncio
async def test_claude_code_is_said_not_to_give_its_past_and_nothing_is_run(tmp_path, home, wired, monkeypatch):
    manager = wired(_manager(home, tmp_path))
    monkeypatch.setattr(availability, "codex_bin", lambda config: pytest.fail("no engine is asked"))
    nothing = {"readable": False, "messages": [], "nextCursor": None}
    assert await _call("code.sessions.history", {"engine": "claude_code", "sessionId": "S-terminal-1"}) == nothing
    started = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, started["run_id"])
    # A session Flowly began has nothing before it.
    assert await _call("code.sessions.history", {"threadId": started["agent_id"]}) == nothing


@pytest.mark.asyncio
async def test_a_history_that_cannot_be_read_says_so(tmp_path, home, wired, monkeypatch):
    wired(_manager(home, tmp_path))
    monkeypatch.setattr(availability, "codex_bin", lambda config: _codex(tmp_path))
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.history", {"engine": "codex", "sessionId": "T-unknown-0001"})
    # Not UNAVAILABLE: that is code sessions being off, which a client does not ask again.
    assert error.value.code == "UNREADABLE"
    with pytest.raises(ListFailed):
        await past.codex_history(_codex(tmp_path), "T-unknown-0001")
    for params in ({"engine": "codex"}, {"engine": "codex", "sessionId": "--flag-like"}, {"engine": "vim", "sessionId": OUTSIDE},
                   {"engine": "codex", "sessionId": OUTSIDE, "limit": 0}, {"threadId": "nope"}):
        with pytest.raises(FeatureRpcError) as error:
            await _call("code.sessions.history", params)
        assert error.value.code == "INVALID"


@pytest.mark.asyncio
async def test_a_page_of_very_long_turns_still_fits_one_reply(monkeypatch, tmp_path):
    big = {"data": [_turn(1, _said("Go"), *[_ran("y" * 5000, "x" * 5000) | {"id": f"c{n}"} for n in range(200)], _replied("Done."))]}
    monkeypatch.setitem(TURNS, "", big)
    rows, _ = await past.codex_history(_codex(tmp_path), OUTSIDE)
    assert len(json.dumps(rows)) < past.PAGE_CHARS
    assert rows[0]["content"] == "Go" and rows[-1]["content"] == "Done."
    # Cut arguments are still an object a client can read.
    assert set(json.loads(rows[1]["tool_calls"][0]["function"]["arguments"])) >= {"command"}


# ── Its settings ────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_changed_setting_is_in_force_from_the_next_turn(tmp_path, home, wired):
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path), permission="auto"))
    await _ended(manager, out["runId"])
    changed = await _call("code.sessions.update", {"threadId": out["threadId"], "model": "opus", "effort": "max", "permission": "ask"})
    thread = changed["thread"]
    assert (thread["engineModel"], thread["engineEffort"], thread["permission"]) == ("opus", "max", "ask")
    sent = await _call("code.sessions.send", {"threadId": out["threadId"], "text": "Go on"})
    await _ended(manager, sent["runId"])
    assert [(c["model"], c["effort"], c["setting"]) for c in engine.calls] == [("", "", "auto"), ("opus", "max", "ask")]
    # Back to the default is asked for by name: the session keeps the model it last ran.
    back = await _call("code.sessions.update", {"threadId": out["threadId"], "model": "", "effort": ""})
    assert (back["thread"]["engineModel"], back["thread"]["engineEffort"], back["thread"]["permission"]) == ("default", None, "ask")


@pytest.mark.asyncio
async def test_codex_goes_back_to_the_model_its_own_setting_names(tmp_path, home, wired, monkeypatch):
    from flowly.code_sessions import models

    rows = [{"id": "gpt-a", "isDefault": True}, {"id": "gpt-mine", "configured": True}]

    async def listed(engine, binary, **_):
        return rows

    monkeypatch.setattr(models, "engine_models", listed)
    monkeypatch.setattr(availability, "codex_bin", lambda config: "/bin/codex")
    manager = wired(_manager(home, tmp_path))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path), engine="codex"))
    await _ended(manager, out["runId"])

    async def model_after_reset() -> str:
        return (await _call("code.sessions.update", {"threadId": out["threadId"], "model": ""}))["thread"]["engineModel"]

    assert await model_after_reset() == "gpt-mine"
    # A configured model the account lacks is never run.
    rows[1]["listed"] = False
    assert await model_after_reset() == "gpt-a"


@pytest.mark.asyncio
async def test_a_setting_the_engine_does_not_take_changes_nothing(tmp_path, home, wired, monkeypatch):
    manager = wired(_manager(home, tmp_path))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    await _ended(manager, out["runId"])
    for change in ({"model": "--dangerous"}, {"effort": "none"}, {"permission": "never"}, {"permission": ""}, {}):
        with pytest.raises(FeatureRpcError) as error:
            await _call("code.sessions.update", {"threadId": out["threadId"], **change})
        assert error.value.code == "INVALID", change
    thread = manager.registry.get_thread(out["threadId"])
    assert (thread.engine_model, thread.engine_effort) == ("", "")
    # A closed session takes no more turns, so nothing about it is changed.
    monkeypatch.setattr(thread, "status", "closed")
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.update", {"threadId": out["threadId"], "permission": "ask"})
    assert error.value.code == "INVALID"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ("code.sessions.update", "code.sessions.history"))
async def test_a_shared_account_neither_reads_nor_changes_a_session(tmp_path, home, wired, method):
    from flowly.live_voice.authority import RequestOwner, request_owner_scope

    manager = wired(_manager(home, tmp_path))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    await _ended(manager, out["runId"])
    with request_owner_scope(RequestOwner("voice-account")):
        with pytest.raises(FeatureRpcError) as error:
            await _call(method, {"threadId": out["threadId"], "permission": "auto"})
    assert error.value.code == "FORBIDDEN"


# ── How full it is ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_session_says_how_full_its_context_is(tmp_path, home, wired):
    engine = FakeEngine()
    engine.result = EngineTurn(final_text="ok", session_id="S1", context_used=42_000, context_window=1_000_000)
    manager = wired(_manager(home, tmp_path, engine=engine))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    assert out["run"]["contextUsed"] is None and out["run"]["contextWindow"] is None
    await _ended(manager, out["runId"])

    async def shown() -> tuple:
        thread = (await _call("subagents.history", {"threadId": out["threadId"]}))["thread"]
        run = thread["runs"][-1]
        assert (run["contextUsed"], run["contextWindow"]) == (thread["contextUsed"], thread["contextWindow"])
        return thread["contextUsed"], thread["contextWindow"]

    assert await shown() == (42_000, 1_000_000)
    # A turn that does not say the size keeps the one known; one that says nothing changes nothing.
    for used, expected in ((50_000, (50_000, 1_000_000)), (0, (50_000, 1_000_000))):
        engine.result = EngineTurn(final_text="ok", session_id="S1", context_used=used)
        sent = await _call("code.sessions.send", {"threadId": out["threadId"], "text": "Go on"})
        await _ended(manager, sent["runId"])
        assert await shown() == expected


def test_an_unreadable_context_never_enters_a_record(tmp_path):
    from dataclasses import asdict

    from flowly.agent.subagent_threads import SubagentThreadRecord, thread_session_key

    thread_id = "aaaaaaaa-2222-4333-8444-555555555555"
    record = asdict(SubagentThreadRecord(thread_id=thread_id, parent_session_key="web:c", child_session_key=thread_session_key(thread_id)))
    # One an older Flowly wrote has no such fields.
    older = {k: v for k, v in record.items() if not k.startswith("engine_context")}
    assert decode_thread(older).engine_context_used == 0
    with pytest.raises(ValueError):
        decode_thread(record | {"engine_context_used": -1})
