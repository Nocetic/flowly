"""What was said in a Claude Code session, read from its own record.

The records here have the shape of the real ones (Claude Code 2.1.331-353,
2026-12-23), written for the test: no real conversation is in them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flowly.channels.feature_rpc import FeatureRpcError
from flowly.code_sessions import claude_history as record
from flowly.code_sessions import context as context_mod

from tests.test_code_session_runs import FakeEngine, _ended, _folder, _manager, engines_here, home  # noqa: F401
from tests.test_feature_rpc_code_sessions import _call, _start_params, wired  # noqa: F401 — fixture

SESSION = "0f3c1a52-1111-4222-8333-444455556666"


class Book:
    """Writes one session's record, each entry hanging off the last."""

    def __init__(self, config: Path, session: str = SESSION, folder: str = "-work-app") -> None:
        self.path = config / "projects" / folder / f"{session}.jsonl"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch()
        self.count = 0
        self.last: str | None = None

    def raw(self, **entry) -> None:
        with open(self.path, "a", encoding="utf-8") as file:
            file.write(json.dumps(entry) + "\n")

    def add(self, kind: str, *, parent: str | None = "last", **fields) -> str:
        self.count += 1
        uuid = f"e{self.count}"
        self.raw(parentUuid=self.last if parent == "last" else parent, isSidechain=False, type=kind, uuid=uuid,
                 timestamp=f"2026-12-01T10:{self.count // 60:02d}:{self.count % 60:02d}.000Z", **fields)
        self.last = uuid
        return uuid

    def asks(self, text, **fields) -> str:
        return self.add("user", message={"role": "user", "content": text}, **{"origin": {"kind": "human"}, **fields})

    def says(self, text: str, **usage) -> str:
        return self.add("assistant", message={"id": f"m{self.count}", "role": "assistant", "model": "claude-opus-5-5",
                                              "content": [{"type": "text", "text": text}], "usage": usage})

    def calls(self, call: str, name: str, message: str | None = None, **given) -> str:
        return self.add("assistant", message={"id": message or f"m{self.count}", "role": "assistant", "content": [
            {"type": "tool_use", "id": call, "name": name, "input": given}]})

    def gets(self, call: str, content, *, parent: str | None = "last", **fields) -> str:
        return self.add("user", parent=parent, message={"role": "user", "content": [
            {"type": "tool_result", "tool_use_id": call, "content": content, **fields}]})

    def sums_up(self, logical: str | None = "never-saved") -> None:
        self.add("system", parent=None, logicalParentUuid=logical, subtype="compact_boundary",
                 compactMetadata={"trigger": "auto", "preTokens": 900_000, "postTokens": 60_000})
        self.add("user", isCompactSummary=True, isVisibleInTranscriptOnly=True,
                 message={"role": "user", "content": "This session is being continued from a previous conversation"})


@pytest.fixture
def book(tmp_path, monkeypatch) -> Book:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    return Book(tmp_path / "claude")


def _shown(rows: list[dict]) -> list[tuple]:
    return [(row.get("kind") or row["role"], row["content"]) for row in rows]


def test_a_conversation_reads_like_flowlys_own(book):
    book.raw(type="custom-title", customTitle="Relay")
    book.asks("Why the 502?")
    book.add("assistant", message={"id": "m", "role": "assistant", "content": [{"type": "thinking", "thinking": "hidden"}]})
    book.says("Looking.")
    book.calls("t1", "Bash", command="tail relay.log")
    book.gets("t1", [{"type": "text", "text": "timeout"}, {"type": "image", "source": {"type": "base64", "data": "AAAA"}}])
    book.calls("t2", "Read", file_path="/a.ts")
    book.gets("t2", "no such file", is_error=True)
    book.says("A timeout in the proxy.")
    rows, following = record.read_page(book.path, turns=8)
    assert _shown(rows) == [
        ("user", "Why the 502?"), ("assistant", "Looking."), ("tool", "timeout\n[image]"), ("assistant", ""),
        ("tool", "Error: no such file"), ("assistant", "A timeout in the proxy.")]
    assert [row["tool_calls"][0]["function"]["name"] for row in rows if row.get("tool_calls")] == ["claude_bash", "claude_read"]
    assert len({row["id"] for row in rows}) == len(rows) and {row["run_id"] for row in rows} == {rows[0]["id"]}
    assert following == ""


def test_only_the_persons_own_words_are_theirs(book):
    book.asks([{"type": "text", "text": "<system-reminder>note</system-reminder>"}, {"type": "text", "text": "Fix it"}])
    book.says("Fixed.")
    book.asks("caveat", isMeta=True)
    book.asks("<command-name>/compact</command-name><command-args>keep the plan</command-args>", origin=None)
    book.asks("<local-command-stdout>done</local-command-stdout>", origin=None)
    book.asks("<bash-input>git status</bash-input>")
    book.asks("<task-notification>build ended</task-notification>", origin={"kind": "task-notification"})
    book.asks('<pasted_content id="a1">\nthe log\n</pasted_content>\nWhat is this?')
    book.add("attachment", attachment={"type": "queued_command", "commandMode": "prompt", "prompt": "And the tests"})
    book.add("attachment", attachment={"type": "file", "content": "x"})
    book.asks([{"type": "image", "source": {}}])
    rows, _ = record.read_page(book.path, turns=20)
    assert [text for kind, text in _shown(rows) if kind == "user"] == [
        "Fix it", "/compact keep the plan", "! git status", "the log\n\nWhat is this?", "And the tests", "[image]"]


def test_an_edited_message_shows_only_the_way_taken(book):
    first = book.asks("One")
    book.says("Answer one")
    book.asks("Two, as first written")
    book.says("Dropped")
    book.last = first
    book.says("Answer one, again")
    book.asks("Two, rewritten")
    # A sub-agent's own talk and a cut last line are not the conversation.
    book.raw(type="user", uuid="s1", parentUuid=book.last, isSidechain=True, message={"role": "user", "content": "sub"})
    with open(book.path, "a") as file:
        file.write('{"type":"assistant","uuid":"zz","mess')
    rows, _ = record.read_page(book.path, turns=8)
    assert _shown(rows) == [("user", "One"), ("assistant", "Answer one, again"), ("user", "Two, rewritten")]


def test_tools_run_together_all_show(book):
    book.asks("Check both")
    first = book.calls("t1", "Bash", message="m-one", command="a")
    second = book.calls("t2", "Bash", message="m-one", command="b")
    book.gets("t1", "ran a", parent=first)
    book.gets("t2", "ran b", parent=second)
    book.says("Both ran.")
    rows, _ = record.read_page(book.path, turns=8)
    assert [row["tool_call_id"] for row in rows if row["role"] == "tool"] == ["t1", "t2"]
    # And when the conversation went on from the first one's result.
    book.last = "e4"
    book.says("From the first.")
    rows, _ = record.read_page(book.path, turns=8)
    assert [row["tool_call_id"] for row in rows if row["role"] == "tool"] == ["t1", "t2"]
    assert rows[-1]["content"] == "From the first."


def test_a_summary_is_a_line_and_what_came_before_it_stays(book):
    book.asks("Before")
    book.says("Old answer")
    book.sums_up()
    book.says("Going on")
    book.asks("After")
    rows, _ = record.read_page(book.path, turns=8)
    assert [kind for kind, _ in _shown(rows)] == ["user", "assistant", "context_boundary", "assistant", "user"]
    assert rows[2]["boundaryKind"] == "compaction"
    # Its text was written for the model.
    assert "being continued" not in json.dumps(rows)


def test_pages_meet_without_a_gap_or_a_repeat(book, monkeypatch):
    monkeypatch.setattr(record, "_CHUNK", 97)
    for number in range(9):
        book.asks(f"Q{number} ç")
        if number == 4:
            book.sums_up()
        book.raw(type="api-request-blob", uuid=f"b{number}", body="x" * 500)
        book.says(f"A{number}")
    whole, _ = record.read_page(book.path, turns=100)
    pages, cursor = [], ""
    while True:
        rows, cursor = record.read_page(book.path, cursor=cursor, turns=2)
        pages = rows + pages
        if not cursor:
            break
    assert [row["id"] for row in pages] == [row["id"] for row in whole] and len(whole) == 19
    with pytest.raises(ValueError):
        record.read_page(book.path, cursor="../../etc", turns=2)


def test_a_very_long_turn_is_read_in_parts_and_no_call_loses_its_result(book, monkeypatch):
    monkeypatch.setattr(record, "PAGE_ENTRIES", 5)
    book.asks("Long")
    for number in range(12):
        book.calls(f"t{number}", "Bash", command=str(number))
        book.gets(f"t{number}", f"out {number}")
    cursor, seen = "", []
    while True:
        rows, cursor = record.read_page(book.path, cursor=cursor, turns=8)
        calls = [call["id"] for row in rows for call in row.get("tool_calls", [])]
        assert calls == [row["tool_call_id"] for row in rows if row["role"] == "tool"]
        seen = calls + seen
        if not cursor:
            break
    assert seen == [f"t{number}" for number in range(12)]


def test_a_stopped_reply_says_so(book):
    book.asks("Go")
    book.says("Half")
    book.asks([{"type": "text", "text": "[Request interrupted by user]"}], origin=None)
    rows, _ = record.read_page(book.path, turns=8)
    assert rows[-1]["content"] == "Half" and rows[-1]["aborted"] is True and len(rows) == 2


@pytest.mark.parametrize("session", ("", "../secrets", "S1", SESSION + "/..", "0" * 36, SESSION[:-1] + "7"))
def test_no_other_file_is_ever_found(book, session):
    assert record.record_path(SESSION) == book.path
    assert record.record_path(session) is None


# ── Over the wire ───────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_outside_session_opens_as_its_conversation(tmp_path, home, wired, book):
    wired(_manager(home, tmp_path))
    book.asks("Why?")
    book.calls("t1", "Bash", command="x" * 9000)
    book.gets("t1", "y" * 9000)
    book.says("Because.")
    before = book.path.read_bytes(), book.path.stat().st_mtime_ns
    out = await _call("code.sessions.history", {"engine": "claude_code", "sessionId": SESSION})
    assert out["readable"] is True and out["nextCursor"] is None
    assert [m["role"] for m in out["messages"]] == ["user", "assistant", "tool", "assistant"]
    assert len(json.dumps(out)) < 9000
    # Read, and nothing more.
    assert (book.path.read_bytes(), book.path.stat().st_mtime_ns) == before
    assert [p for p in (tmp_path / "claude").rglob("*") if p.is_file()] == [book.path]
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.history", {"engine": "claude_code", "sessionId": SESSION, "cursor": "nonsense"})
    assert error.value.code == "UNREADABLE"


@pytest.mark.asyncio
async def test_a_record_that_is_gone_or_not_understood_is_not_readable(tmp_path, home, wired, book):
    wired(_manager(home, tmp_path))
    nothing = {"readable": False, "messages": [], "nextCursor": None}
    book.raw(kind="message", v=9)  # another format
    assert await _call("code.sessions.history", {"engine": "claude_code", "sessionId": SESSION}) == nothing
    book.path.unlink()
    assert await _call("code.sessions.history", {"engine": "claude_code", "sessionId": SESSION}) == nothing


@pytest.mark.asyncio
async def test_a_copy_shows_what_came_before_it_even_when_the_original_is_gone(tmp_path, home, wired, book):
    copy = "0f3c1a52-1111-4222-8333-999955556666"
    manager = wired(_manager(home, tmp_path, engine=FakeEngine(copy)))
    out = await _call("code.sessions.start", _start_params(
        _folder(tmp_path), engine="claude_code", adopt={"engine": "claude_code", "sessionId": SESSION}))
    await _ended(manager, out["runId"])
    own = Book(tmp_path / "claude", copy)
    for each in (book, own):
        each.asks("Before the copy")
        each.says("Yes")
        each.raw(parentUuid=each.last, type="user", uuid="late", timestamp="2099-01-01T00:00:00.000Z",
                 message={"role": "user", "content": "After the copy"})
    for _ in range(2):
        history = await _call("code.sessions.history", {"threadId": out["threadId"]})
        assert [m["content"][0]["text"] for m in history["messages"]] == ["Before the copy", "Yes"]
        book.path.unlink(missing_ok=True)


# ── How full it is ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_session_from_before_says_how_full_it_is(tmp_path, home, wired, book, monkeypatch):
    manager = wired(_manager(home, tmp_path, engine=FakeEngine(SESSION)))

    async def size(registry, model):
        return {"claude-opus-5-5": 1_000_000}.get(model, 0)

    monkeypatch.setattr(context_mod, "_size", size)
    book.asks("Hi")
    book.says("Hello", input_tokens=2, cache_read_input_tokens=200_000, cache_creation_input_tokens=9_000, output_tokens=998)
    asked = {"engine": "claude_code", "sessionId": SESSION}
    assert await _call("code.sessions.context", asked) == {"contextUsed": 210_000, "contextWindow": 1_000_000}
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path), engine="claude_code"))
    await _ended(manager, out["runId"])
    assert (await _call("code.sessions.context", {"threadId": out["threadId"]}))["contextUsed"] == 210_000
    # Kept with the session, so the next opening has it at once.
    assert manager.registry.get_thread(out["threadId"]).engine_context_window == 1_000_000
    # A summary since: what it left.
    book.sums_up()
    assert (await _call("code.sessions.context", asked))["contextUsed"] == 60_000


@pytest.mark.asyncio
async def test_an_unknown_size_is_never_guessed(tmp_path, home, wired, book, monkeypatch):
    wired(_manager(home, tmp_path))

    async def small(registry, model):
        return 200_000

    monkeypatch.setattr(context_mod, "_size", small)
    book.says("Hello", input_tokens=350_000)
    out = await _call("code.sessions.context", {"engine": "claude_code", "sessionId": SESSION})
    assert out == {"contextUsed": 350_000, "contextWindow": None}
    # Codex says it only in a turn.
    assert await _call("code.sessions.context", {"engine": "codex", "sessionId": "T-codex-0001"}) == {
        "contextUsed": None, "contextWindow": None}
