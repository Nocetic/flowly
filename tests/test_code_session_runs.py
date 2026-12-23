"""Code sessions run their turns on Claude Code or Codex inside subagent threads.

The engines' turn functions are replaced by fakes (``manager.engine_runners``)
that report rows the way the real runners do; everything else is the real
manager, registry, thread store and stream.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from flowly.agent.subagent import SubagentManager
from flowly.agent.subagent_registry import SubagentRegistry
from flowly.agent.subagent_threads import THREAD_IDLE_CLOSE_SECONDS, thread_session_key
from flowly.bus.queue import MessageBus
from flowly.code_sessions import EngineTurn
from flowly.config.schema import Config
from flowly.providers.base import LLMProvider, LLMResponse

CHAT = "desktop:chat-1"


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("FLOWLY_HOME", str(path))
    return path


@pytest.fixture(autouse=True)
def engines_here(monkeypatch):
    """Both engines installed and signed in; no window has a session open."""
    from flowly.code_sessions import availability, outside

    async def no_reason(config, engine):
        return ""

    async def not_open(claude_bin, session_id, *, own_pids):
        return False

    monkeypatch.setattr(availability, "engine_reason", no_reason)
    monkeypatch.setattr(availability, "claude_bin", lambda config: "/usr/local/bin/claude")
    monkeypatch.setattr(availability, "codex_bin", lambda config: "/usr/local/bin/codex")
    monkeypatch.setattr(outside, "claude_open_elsewhere", not_open)


class _Provider(LLMProvider):
    """Flowly's own model; a code session must never call it."""

    def __init__(self) -> None:
        super().__init__(api_key="unused")
        self.calls = 0

    def get_default_model(self) -> str:
        return "flowly-model"

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls += 1
        return LLMResponse(content="Flowly's own answer.", usage={"prompt_tokens": 1, "completion_tokens": 1})


class FakeEngine:
    """Reports two rows and a reply per turn, like a real runner; keeps what it was given."""

    def __init__(self, session_id: str = "S1") -> None:
        self.session_id = session_id
        self.calls: list[dict[str, Any]] = []
        self.gate: asyncio.Event | None = None
        self.reply = "Fixed the bug."
        self.result: EngineTurn | None = None
        self.sleep = 0.0

    async def __call__(self, **kwargs: Any) -> EngineTurn:
        self.calls.append(kwargs)
        kwargs["on_started"](424242)
        kwargs["on_session"](kwargs["session_id"] or self.session_id)
        await kwargs["on_text"]("Looking at it. ")
        await kwargs["on_message"]({"role": "assistant", "content": "Looking at it.", "tool_calls": [
            {"id": f"t{len(self.calls)}", "type": "function",
             "function": {"name": "read_file", "arguments": "{\"path\": \"a.py\"}"}}]})
        await kwargs["on_message"]({"role": "tool", "tool_call_id": f"t{len(self.calls)}",
                                    "name": "read_file", "content": "print('a')"})
        if self.gate is not None:
            await self.gate.wait()
        if self.sleep:
            await asyncio.sleep(self.sleep)
        if self.result is not None:
            return self.result
        await kwargs["on_message"]({"role": "assistant", "content": self.reply})
        return EngineTurn(final_text=self.reply, session_id=kwargs["session_id"] or self.session_id,
                          usage={"input_tokens": 10, "output_tokens": 5}, model="claude-x")


def _config(**changes: Any) -> Config:
    config = Config()
    config.tools.code_sessions.enabled = True
    for key, value in changes.items():
        setattr(config.tools.code_sessions, key, value)
    return config


def _manager(home: Path, workspace: Path, *, engine: FakeEngine | None = None, codex: FakeEngine | None = None,
             config: Config | None = None) -> SubagentManager:
    manager = SubagentManager(provider=_Provider(), workspace=workspace, bus=MessageBus(),
                              registry=SubagentRegistry(home / "subagents" / "runs.json"),
                              state_dir=workspace, max_iterations=5)
    manager.app_config = config or _config()
    manager.engine_runners = {"claude_code": engine or FakeEngine(), "codex": codex or FakeEngine("T1")}
    return manager


def _folder(tmp_path: Path, name: str = "repo") -> Path:
    folder = tmp_path / name
    folder.mkdir(parents=True, exist_ok=True)
    return folder.resolve()


async def _spawn(manager: SubagentManager, folder: Path, *, engine: str = "claude_code",
                 task: str = "Fix the media preview bug", **extra: Any) -> dict[str, Any]:
    return json.loads(await manager.spawn(
        task=task, origin="owner", origin_channel="desktop", origin_chat_id="chat-1",
        parent_session_key=CHAT, engine=engine, cwd=str(folder), **extra,
    ))


async def _ended(manager: SubagentManager, run_id: str, rounds: int = 500):
    for _ in range(rounds):
        await asyncio.sleep(0.01)
        record = manager.registry.get(run_id)
        if record is not None and record.ended_at is not None and run_id not in manager._running_tasks:
            return record
    return manager.registry.get(run_id)


async def _idle(manager: SubagentManager, rounds: int = 500) -> None:
    for _ in range(rounds):
        await asyncio.sleep(0.01)
        if not manager._running_tasks:
            await asyncio.sleep(0.05)
            if not manager._running_tasks:
                return


def _rows(manager: SubagentManager, thread_id: str) -> list[dict[str, Any]]:
    session = manager.registry.thread_store.sessions.read(thread_session_key(thread_id))
    return [m for m in session.messages if m.get("role") in ("user", "assistant", "tool")]


# ── A first turn ─────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_engine_spawn_is_a_thread_with_a_saved_turn(tmp_path, home):
    folder = _folder(tmp_path)
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)

    out = await _spawn(manager, folder, permission="ask", engine_model="opus", engine_effort="high")
    assert out["status"] == "started" and out["engine"] == "claude_code" and out["cwd"] == str(folder)
    record = await _ended(manager, out["run_id"])

    assert record.outcome == "ok" and record.result_preview.startswith("Fixed the bug.")
    assert (record.engine, record.cwd, record.resumable, record.engine_pid) == (
        "claude_code", str(folder), False, 424242)
    assert record.model == "claude-x" and record.usage
    thread = manager.registry.get_thread(out["agent_id"])
    assert (thread.engine, thread.cwd, thread.engine_session_id) == ("claude_code", str(folder), "S1")
    assert (thread.permission, thread.engine_model, thread.engine_effort) == ("ask", "opus", "high")
    # The engine got the task, the folder and the session's own settings; no session to resume.
    call = engine.calls[0]
    assert (call["text"], call["cwd"], call["session_id"], call["adopt"]) == (
        "Fix the media preview bug", str(folder), "", "")
    assert (call["setting"], call["model"], call["effort"]) == ("ask", "opus", "high")
    assert call["timeout_s"] == manager.app_config.tools.code_sessions.turn_timeout_seconds
    # The thread keeps what the engine did, closing with its reply (once).
    rows = _rows(manager, thread.thread_id)
    assert [r["role"] for r in rows] == ["user", "assistant", "tool", "assistant"]
    assert rows[1]["tool_calls"][0]["function"]["name"] == "read_file"
    assert rows[-1]["content"] == "Fixed the bug."
    # Flowly's own model was never asked.
    assert manager.provider.calls == 0


@pytest.mark.asyncio
async def test_a_follow_up_resumes_the_same_session(tmp_path, home):
    folder = _folder(tmp_path)
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, folder)
    await _ended(manager, out["run_id"])

    second = await manager.followup(out["agent_id"], "Now add a test", parent_session_key=CHAT,
                                    origin="owner", written_by="owner")
    assert second["status"] == "started" and second["turn"] == 2
    record = await _ended(manager, second["run_id"])

    assert record.outcome == "ok" and record.written_by == "owner" and record.trigger == "followup"
    assert record.engine == "claude_code" and record.resumable is False
    assert engine.calls[1]["session_id"] == "S1" and engine.calls[1]["text"] == "Now add a test"
    rows = _rows(manager, out["agent_id"])
    assert [r["role"] for r in rows].count("user") == 2


@pytest.mark.asyncio
async def test_a_task_during_a_running_turn_waits_for_the_next(tmp_path, home):
    folder = _folder(tmp_path)
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, folder)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if engine.calls:
            break

    queued = await manager.followup(out["agent_id"], "Also check the docs", parent_session_key=CHAT,
                                    origin="owner")
    assert queued["status"] == "queued"
    # A message for the session waits too; nothing goes into the running turn.
    note = await manager.message_thread(manager.registry.get_thread(out["agent_id"]), "The docs are in docs/")
    assert note["status"] == "queued"
    assert len(engine.calls) == 1

    engine.gate.set()
    engine.gate = None
    await _idle(manager)
    assert len(engine.calls) == 2
    assert engine.calls[1]["session_id"] == "S1"
    assert engine.calls[1]["text"].endswith("Also check the docs")
    assert "The docs are in docs/" in engine.calls[1]["text"]
    thread = manager.registry.get_thread(out["agent_id"])
    assert len(thread.runs) == 2 and thread.active_run_id is None


@pytest.mark.asyncio
async def test_only_one_queued_task_starts_a_turn_at_a_time(tmp_path, home):
    folder = _folder(tmp_path)
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, folder)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if engine.calls:
            break
    for text in ("second", "third"):
        assert (await manager.followup(out["agent_id"], text, parent_session_key=CHAT,
                                       origin="owner"))["status"] == "queued"
    engine.gate.set()
    engine.gate = None
    await _idle(manager)
    assert [c["text"] for c in engine.calls] == ["Fix the media preview bug", "second", "third"]


@pytest.mark.asyncio
async def test_stopping_a_turn_drops_what_was_queued_after_it(tmp_path, home):
    folder = _folder(tmp_path)
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, folder)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if engine.calls:
            break
    assert (await manager.followup(out["agent_id"], "then this", parent_session_key=CHAT,
                                   origin="owner"))["status"] == "queued"

    stopped = json.loads(await manager.cancel(out["run_id"], by="owner"))
    assert stopped["status"] == "cancelled"
    await _idle(manager)
    assert len(engine.calls) == 1
    thread = manager.registry.get_thread(out["agent_id"])
    assert not [m for m in thread.pending_mail if m.get("kind") == "task"]
    # The stopped turn is saved as such.
    assert manager.registry.get(out["run_id"]).outcome == "cancelled"


@pytest.mark.asyncio
@pytest.mark.parametrize("engine", ["claude_code", "codex"])
async def test_a_stopped_turn_keeps_the_tokens_it_spent(tmp_path, home, engine):
    folder = _folder(tmp_path)
    fake = FakeEngine("T1")
    fake.gate = asyncio.Event()
    calls_before = fake.__call__

    async def spending(**kwargs: Any) -> EngineTurn:
        # Both engines report each model call as it comes, before the turn ends.
        await kwargs["on_usage"]({"prompt_tokens": 400, "completion_tokens": 50,
                                  "cache_read_tokens": 600, "total_tokens": 450})
        return await calls_before(**kwargs)

    manager = _manager(home, tmp_path)
    manager.engine_runners[engine] = spending
    out = await _spawn(manager, folder, engine=engine)
    for _ in range(100):
        await asyncio.sleep(0.01)
        if fake.calls:
            break
    assert json.loads(await manager.cancel(out["run_id"], by="owner"))["status"] == "cancelled"
    await _idle(manager)
    record = manager.registry.get(out["run_id"])
    assert record.outcome == "cancelled"
    assert record.usage == {"input": 400, "output": 50, "cacheRead": 600, "total": 450}


# ── Limits ───────────────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_second_session_in_the_same_or_a_parent_folder_is_refused(tmp_path, home):
    folder = _folder(tmp_path, "repo/app")
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine)
    first = await _spawn(manager, folder, task="First")
    assert first["status"] == "started"

    for other in (folder, folder.parent, _folder(tmp_path, "repo/app/src")):
        refused = await _spawn(manager, other, engine="codex", task="Second")
        assert refused["status"] == "rejected"
        assert refused["error"] == (f"Another code session is working in {folder}: 'First'. "
                                    "It can take this task when it finishes.")
    # A folder beside it is fine.
    beside = await _spawn(manager, _folder(tmp_path, "repo/other"), engine="codex", task="Beside")
    assert beside["status"] == "started"
    engine.gate.set()
    await _idle(manager)


@pytest.mark.asyncio
async def test_the_concurrency_limit(tmp_path, home):
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = _manager(home, tmp_path, engine=engine, config=_config(max_concurrent=1))
    assert (await _spawn(manager, _folder(tmp_path, "a")))["status"] == "started"
    refused = await _spawn(manager, _folder(tmp_path, "b"))
    assert refused["status"] == "rejected"
    assert refused["error"] == "1 code sessions are working on this computer, which is the limit."
    engine.gate.set()
    await _idle(manager)


@pytest.mark.asyncio
async def test_a_folder_that_is_too_broad_is_refused_before_anything_runs(tmp_path, home):
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    refused = await _spawn(manager, Path.home())
    assert refused["status"] == "rejected" and refused["code"] == "folder_too_broad"
    assert engine.calls == [] and manager.registry.all() == []


@pytest.mark.asyncio
async def test_an_unknown_engine_or_a_system_origin_is_refused(tmp_path, home):
    manager = _manager(home, tmp_path)
    folder = _folder(tmp_path)
    assert (await _spawn(manager, folder, engine="opencode"))["status"] == "rejected"
    system = json.loads(await manager.spawn(task="x", origin="system", parent_session_key=CHAT,
                                            engine="codex", cwd=str(folder)))
    assert system["status"] == "rejected"


# ── How a turn ends ──────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_an_engine_error_ends_the_run_with_its_code(tmp_path, home):
    engine = FakeEngine()
    engine.result = EngineTurn(status="error", error="Claude Code is not signed in.", error_code="signed_out")
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path))
    record = await _ended(manager, out["run_id"])
    assert (record.outcome, record.error_code) == ("error", "signed_out")
    assert "not signed in" in (record.error or "")
    # What the engine did before the error is kept.
    roles = [r["role"] for r in _rows(manager, out["agent_id"])]
    assert roles[:3] == ["user", "assistant", "tool"]


@pytest.mark.asyncio
async def test_an_engine_that_cannot_run_here_says_why(tmp_path, home, monkeypatch):
    from flowly.code_sessions import availability

    async def signed_out(config, engine):
        return "signed_out"

    monkeypatch.setattr(availability, "engine_reason", signed_out)
    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path), engine="codex")
    record = await _ended(manager, out["run_id"])
    assert (record.outcome, record.error_code) == ("error", "signed_out")
    assert record.error == "Codex is not signed in on this computer. Sign in to Codex, then try again."
    assert manager.engine_runners["codex"].calls == []


@pytest.mark.asyncio
async def test_the_turn_timeout(tmp_path, home, monkeypatch):
    engine = FakeEngine()
    engine.sleep = 5
    manager = _manager(home, tmp_path, engine=engine)
    monkeypatch.setattr(manager, "_engine_timeout", lambda: 1)
    out = await _spawn(manager, _folder(tmp_path))
    record = await _ended(manager, out["run_id"], rounds=400)
    assert record.outcome == "timeout"
    assert manager.registry.get_thread(out["agent_id"]).active_run_id is None


@pytest.mark.asyncio
async def test_open_elsewhere_refuses_the_turn(tmp_path, home, monkeypatch):
    from flowly.code_sessions import outside

    seen: list[tuple[str, set[int]]] = []

    async def open_there(claude_bin, session_id, *, own_pids):
        seen.append((session_id, set(own_pids)))
        return True

    engine = FakeEngine()
    manager = _manager(home, tmp_path, engine=engine)
    out = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, out["run_id"])
    monkeypatch.setattr(outside, "claude_open_elsewhere", open_there)

    second = await manager.followup(out["agent_id"], "again", parent_session_key=CHAT, origin="owner")
    record = await _ended(manager, second["run_id"])
    assert (record.outcome, record.error_code) == ("error", "open_elsewhere")
    assert record.error == "This session is open in another window. Close it there, or continue here in a copy."
    assert seen == [("S1", set())] and len(engine.calls) == 1


@pytest.mark.asyncio
async def test_a_codex_session_runs_on_codex(tmp_path, home):
    codex = FakeEngine("T1")
    manager = _manager(home, tmp_path, codex=codex)
    out = await _spawn(manager, _folder(tmp_path), engine="codex")
    record = await _ended(manager, out["run_id"])
    assert record.outcome == "ok" and record.engine == "codex"
    assert manager.registry.get_thread(out["agent_id"]).engine_session_id == "T1"
    assert "approval_callback" in codex.calls[0] and "on_step" in codex.calls[0]
    assert manager.engine_runners["claude_code"].calls == []


# ── Flowly's own subagents are untouched ─────────────────────────────────────

@pytest.mark.asyncio
async def test_a_flowly_subagent_still_takes_the_child_loop(tmp_path, home):
    manager = _manager(home, tmp_path)
    out = json.loads(await manager.spawn(task="Look into it", origin="agent", parent_session_key=CHAT,
                                         origin_channel="desktop", origin_chat_id="chat-1"))
    record = await _ended(manager, out["run_id"])
    assert record.outcome == "ok" and record.engine == "" and manager.provider.calls >= 1
    assert manager.engine_runners["claude_code"].calls == []
    assert manager.engine_runners["codex"].calls == []


@pytest.mark.asyncio
async def test_a_code_session_is_not_closed_when_idle(tmp_path, home):
    manager = _manager(home, tmp_path)
    out = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, out["run_id"])
    flowly_sub = json.loads(await manager.spawn(task="Look", origin="agent", parent_session_key=CHAT))
    await _ended(manager, flowly_sub["run_id"])

    # Both threads last worked long ago.
    path = home / "subagents" / "threads.json"
    threads = json.loads(path.read_text())
    old = time.time() - THREAD_IDLE_CLOSE_SECONDS - 60
    for item in threads:
        item["created_at"] = item["updated_at"] = old
        item["last_run_ended_at"] = old
    path.write_text(json.dumps(threads))
    fresh = SubagentRegistry(home / "subagents" / "runs.json")
    assert fresh.get_thread(out["agent_id"]).status == "open"
    assert fresh.get_thread(flowly_sub["agent_id"]).status == "closed"


@pytest.mark.asyncio
async def test_a_codex_session_never_runs_a_configured_model_the_account_lacks(tmp_path, home, monkeypatch):
    # Codex's config.toml names a model its catalog lacks (Codex refuses the
    # turn with model_not_found): a session that named no model runs the
    # list's default instead, at an effort that model takes.
    from flowly.code_sessions import models

    data = json.loads((Path(__file__).parent / "fixtures" / "code_sessions" / "codex_model_list.json").read_text())

    async def listed(binary, *, timeout_s=models.MODELS_TIMEOUT_S):
        return models.codex_rows(data["data"], configured=("gpt-6.3-astra", "ultra"))

    monkeypatch.setattr(models, "codex_models", listed)
    codex = FakeEngine("T1")
    manager = _manager(home, tmp_path, codex=codex)
    out = await _spawn(manager, _folder(tmp_path), engine="codex")
    record = await _ended(manager, out["run_id"])
    assert record.outcome == "ok"
    assert (codex.calls[0]["model"], codex.calls[0]["effort"]) == ("gpt-6-luna", "medium")


@pytest.mark.asyncio
async def test_a_codex_session_without_the_list_runs_as_it_was_asked(tmp_path, home):
    codex = FakeEngine("T1")
    manager = _manager(home, tmp_path, codex=codex)
    out = await _spawn(manager, _folder(tmp_path), engine="codex")
    await _ended(manager, out["run_id"])
    assert (codex.calls[0]["model"], codex.calls[0]["effort"]) == ("", "")
