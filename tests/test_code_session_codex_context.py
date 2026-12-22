"""How full a Codex session is: the last count in the record Codex names, and nothing else of it."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from flowly.code_sessions import availability
from flowly.code_sessions import codex_context as context

from tests.test_code_session_list import _fake
from tests.test_code_session_runs import FakeEngine, _ended, _folder, _manager, engines_here, home  # noqa: F401
from tests.test_feature_rpc_code_sessions import _call, _start_params, wired  # noqa: F401 — fixture

THREAD = "0199aaaa-1111-7222-8333-444455556666"


def _line(kind: str, **payload) -> str:
    return json.dumps({"timestamp": "2026-12-01T10:00:00Z", "type": kind, "payload": payload}, separators=(",", ":"))


def _count(used: object, window: object = 258_400) -> str:
    return _line("event_msg", type="token_count", info={
        "total_token_usage": {"total_tokens": 9_000_000}, "last_token_usage": {"total_tokens": used},
        "model_context_window": window}, rate_limits=None)


def _record(tmp_path: Path, *lines: str) -> Path:
    path = tmp_path / "sessions" / f"rollout-2026-12-01T10-00-00-{THREAD}.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    return path


SAID = _line("response_item", type="message", content=[{"text": 'my words with "token_count" in them' + "x" * 300}])


@pytest.mark.parametrize("lines,expected", [
    ([_count(10), SAID, _count(61_400), SAID], (61_400, 258_400)),
    ([_count(61_400), _line("event_msg", type="token_count", info=None)], (61_400, 258_400)),
    ([_count(61_400), _line("compacted", message="summary")], (0, 0)),
    ([_line("compacted", message="summary"), _count(9_000)], (9_000, 258_400)),
    ([_count(61_400, None)], (61_400, 0)), ([_count(300_000)], (300_000, 0)), ([_count("many")], (0, 0)), ([SAID], (0, 0)), ([], (0, 0))])
def test_the_last_count_that_still_holds(tmp_path, lines, expected):
    path = _record(tmp_path, *lines)
    assert context.read_context(str(path), THREAD) == expected
    zstandard = pytest.importorskip("zstandard")
    Path(f"{path}.zst").write_bytes(zstandard.ZstdCompressor().compress(path.read_bytes()))
    path.unlink()
    assert context.read_context(str(path), THREAD) == expected


def test_no_other_line_is_parsed(tmp_path, monkeypatch):
    path = _record(tmp_path, _count(5), SAID, SAID)
    parsed = []
    loads = json.loads
    monkeypatch.setattr(context.json, "loads", lambda line: (parsed.append(line), loads(line))[1])
    assert context.read_context(str(path), THREAD) == (5, 258_400)
    assert len(parsed) == 1 and b"my words" not in parsed[0]


def test_only_this_sessions_record_is_opened(tmp_path):
    path = _record(tmp_path, _count(5))
    other = path.with_name("auth.json")
    other.write_text(_count(7))
    for place in (str(other), str(path).replace(THREAD, "x"), path.name, str(path) + ".gone"):
        assert context.read_context(place, THREAD) == (0, 0)
    Path(f"{path}.zst").write_bytes(b"not zstd")
    path.unlink()
    assert context.read_context(str(path), THREAD) == (0, 0)


def _codex(tmp_path: Path, path: Path | None) -> str:
    return _fake(tmp_path / "codex", f"""
import json, sys
for line in sys.stdin:
    msg = json.loads(line)
    if "id" not in msg:
        continue
    open({str(tmp_path / "asked")!r}, "a").write(msg["method"] + "\\n")
    answer = {{"result": {{"userAgent": "fake"}}}} if msg["method"] == "initialize" else (
        {{"result": {{"thread": {{"id": {THREAD!r}, "path": {str(path) if path else None!r}}}}}}})
    print(json.dumps({{"id": msg["id"], **answer}}), flush=True)
""")


@pytest.mark.asyncio
async def test_a_codex_session_says_how_full_it_is_without_being_reopened(tmp_path, home, wired, monkeypatch):
    path = _record(tmp_path, _count(61_400))
    before = path.read_bytes(), path.stat().st_mtime_ns
    manager = wired(_manager(home, tmp_path, codex=FakeEngine(THREAD)))
    monkeypatch.setattr(availability, "codex_bin", lambda config: _codex(tmp_path, path))
    full = {"contextUsed": 61_400, "contextWindow": 258_400}
    assert await _call("code.sessions.context", {"engine": "codex", "sessionId": THREAD}) == full
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path), engine="codex"))
    await _ended(manager, out["runId"])
    assert await _call("code.sessions.context", {"threadId": out["threadId"]}) == full
    assert manager.registry.get_thread(out["threadId"]).engine_context_used == 61_400
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert set((tmp_path / "asked").read_text().split()) == {"initialize", "thread/read"}
    # Codex names no record, or is not there: unknown, and no error.
    for binary in (_codex(tmp_path, None), None, str(tmp_path / "gone")):
        monkeypatch.setattr(availability, "codex_bin", lambda config, binary=binary: binary)
        assert await _call("code.sessions.context", {"engine": "codex", "sessionId": THREAD}) == {
            "contextUsed": None, "contextWindow": None}
