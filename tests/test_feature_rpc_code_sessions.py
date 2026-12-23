"""The owner's own door to code sessions: code.sessions.engines / start / send.

The real manager, registry and thread store behind feature_rpc's dispatcher;
the engines' turn functions are fakes (tests/test_code_session_runs.py).
A session the owner started, and every turn the owner wrote, reports to
nobody: no notice reaches the agent's conversation.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from flowly.channels import feature_rpc
from flowly.channels.feature_rpc import FeatureRpcError, dispatch
from flowly.profile_host_contract import PROFILE_RPC_TIMEOUTS, validate_profile_rpc

from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    CHAT,
    FakeEngine,
    _config,
    _ended,
    _folder,
    _idle,
    _manager,
    _rows,
    _spawn,
    engines_here,
    home,
)

METHODS = ("code.sessions.engines", "code.sessions.start", "code.sessions.send", "code.sessions.models",
           "code.sessions.update", "code.sessions.history", "code.sessions.context")
SETTINGS = ("code.sessions.settings.get", "code.sessions.settings.set")


@pytest.fixture
def wired(monkeypatch):
    """Point feature_rpc at a manager; returns a setter."""
    def wire(manager):
        monkeypatch.setattr(feature_rpc, "_subagent_manager_provider", lambda: manager)
        monkeypatch.setattr(feature_rpc, "_registry_provider", lambda: manager.registry)
        return manager
    yield wire


async def _call(method: str, params: dict) -> dict:
    result, restart = await dispatch(method, params)
    assert restart is False
    return result


def _start_params(folder, **changes) -> dict:
    return {"sessionKey": CHAT, "engine": "claude_code", "folder": str(folder),
            "text": "Fix the video preview in the media panel."} | changes


# ── code.sessions.engines ───────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_engines_lists_both_with_what_stops_them(tmp_path, home, wired, monkeypatch):
    from flowly.code_sessions import availability

    async def status(config):
        return [{"id": "claude_code", "name": "Claude Code", "installed": True, "signedIn": True,
                 "available": True, "reason": ""},
                {"id": "codex", "name": "Codex", "installed": True, "signedIn": False,
                 "available": False, "reason": "signed_out"}]

    forgot = []
    monkeypatch.setattr(availability, "engine_status", status)
    monkeypatch.setattr(availability, "forget_status", lambda: forgot.append(True))
    wired(_manager(home, tmp_path))
    out = await _call("code.sessions.engines", {})
    assert [e["id"] for e in out["engines"]] == ["claude_code", "codex"]
    assert out["engines"][1]["reason"] == "signed_out" and forgot == []
    await _call("code.sessions.engines", {"refresh": True})
    assert forgot == [True]


# ── code.sessions.settings ──────────────────────────────────────────────────

@pytest.fixture
def settings_here(home, monkeypatch):
    """A home whose config.json has code sessions off; both engines read as installed and signed in."""
    from flowly.code_sessions import availability

    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)
    asked = []

    async def status(config, *, as_if_on=False):
        asked.append(as_if_on)
        return [{"id": engine, "name": engine, "installed": True, "signedIn": True, "available": True, "reason": ""}
                for engine in ("claude_code", "codex")]

    monkeypatch.setattr(availability, "engine_status", status)
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.json").write_text(json.dumps({"agents": {"defaults": {"model": "m"}},
                                                  "tools": {"codeSessions": {"enabled": False}}}))
    return asked


def _file(home) -> dict:
    return json.loads((home / "config.json").read_text())


@pytest.mark.asyncio
async def test_settings_are_read_while_off_with_each_engine_as_it_would_be(home, settings_here):
    out = await _call("code.sessions.settings.get", {})
    assert out["enabled"] is False and out["permission"] == "auto" and out["reason"] is None
    assert [row["id"] for row in out["engines"]] == ["claude_code", "codex"]
    # The engines are read as with the switch on: the page says what is missing before it is turned on.
    assert settings_here == [True]


@pytest.mark.asyncio
async def test_engines_read_as_if_on_say_whether_each_is_signed_in_while_the_switch_is_off(monkeypatch):
    from types import SimpleNamespace

    from flowly.claude_code import availability as claude_availability
    from flowly.code_sessions import availability

    monkeypatch.delenv("FLY_APP_NAME", raising=False)
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)

    async def claude_status(binary):
        return SimpleNamespace(logged_in=True)

    async def codex_out(binary, **_):
        return False

    monkeypatch.setattr(claude_availability, "refresh_status", claude_status)
    monkeypatch.setattr(availability, "codex_signed_in", codex_out)
    off = _config()
    off.tools.code_sessions.enabled = False
    rows = {row["id"]: row for row in await availability.engine_status(off, as_if_on=True)}
    assert rows["claude_code"]["signedIn"] is True and rows["claude_code"]["reason"] == ""
    assert rows["codex"]["signedIn"] is False and rows["codex"]["reason"] == "signed_out"
    # Read as they are, they are off.
    assert {row["reason"] for row in await availability.engine_status(off)} == {"off"}


@pytest.mark.asyncio
async def test_turning_on_takes_effect_at_once_without_a_restart(tmp_path, home, wired, settings_here):
    manager = wired(_manager(home, tmp_path))
    manager.app_config = None  # as in production: the manager reads config.json live
    with pytest.raises(FeatureRpcError):
        await _call("code.sessions.models", {"engine": "codex"})
    out = await _call("code.sessions.settings.set", {"enabled": True, "permission": "ask"})
    assert out["enabled"] is True and out["permission"] == "ask"
    # Written where the loader reads it, the rest of the file untouched.
    assert _file(home) == {"agents": {"defaults": {"model": "m"}},
                           "tools": {"codeSessions": {"enabled": True, "permission": "ask"}}}
    assert manager.code_config().tools.code_sessions.enabled is True
    off = await _call("code.sessions.settings.set", {"enabled": False})
    assert off["enabled"] is False and off["permission"] == "ask"
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    assert str(error.value) == "Code sessions are off."


@pytest.mark.asyncio
async def test_settings_keep_the_spelling_the_file_uses_and_drop_the_tools_cached_offer(home, settings_here,
                                                                                     monkeypatch):
    (home / "config.json").write_text(json.dumps({"tools": {"code_sessions": {"enabled": False}}}))
    dropped = []
    monkeypatch.setattr(feature_rpc, "_tool_access_provider",
                        lambda: type("R", (), {"invalidate_availability": lambda self, name: dropped.append(name)})())
    await _call("code.sessions.settings.set", {"enabled": True})
    assert _file(home) == {"tools": {"code_sessions": {"enabled": True}}}
    assert dropped == ["code_session"]


@pytest.mark.asyncio
@pytest.mark.parametrize("params, code", [
    ({}, "INVALID"), ({"enabled": "yes"}, "INVALID"), ({"permission": "never"}, "INVALID"),
])
async def test_settings_refuse_bad_params_and_write_nothing(home, settings_here, params, code):
    before = _file(home)
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.settings.set", params)
    assert error.value.code == code and _file(home) == before


@pytest.mark.asyncio
async def test_only_the_owner_turns_them_on_and_never_where_they_cannot_run(home, settings_here, monkeypatch):
    from flowly.live_voice.authority import RequestOwner, request_owner_scope

    before = _file(home)
    with request_owner_scope(RequestOwner("voice-account")):
        with pytest.raises(FeatureRpcError) as error:
            await _call("code.sessions.settings.set", {"enabled": True})
    assert error.value.code == "FORBIDDEN" and _file(home) == before

    monkeypatch.setenv("FLY_APP_NAME", "flowly-cloud")
    assert (await _call("code.sessions.settings.get", {}))["reason"] == "cloud"
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.settings.set", {"enabled": True})
    assert error.value.code == "UNAVAILABLE" and _file(home) == before
    # Turning them off is never refused.
    await _call("code.sessions.settings.set", {"enabled": False})


# ── code.sessions.models ────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_models_come_from_the_engine_through_its_own_program(tmp_path, home, wired, engines_here,
                                                                   monkeypatch):
    from flowly.code_sessions import models

    asked = []

    async def engine_models(engine, binary, *, refresh=False):
        asked.append((engine, binary, refresh))
        return [{"id": "gpt-6-luna", "name": "GPT-6-Luna", "description": "", "efforts": ["low", "max"],
                 "defaultEffort": "medium", "isDefault": True}]

    monkeypatch.setattr(models, "engine_models", engine_models)
    wired(_manager(home, tmp_path))
    out = await _call("code.sessions.models", {"engine": "codex"})
    assert out == {"engine": "codex", "models": [{"id": "gpt-6-luna", "name": "GPT-6-Luna", "description": "",
                                                  "efforts": ["low", "max"], "defaultEffort": "medium",
                                                  "isDefault": True}]}
    await _call("code.sessions.models", {"engine": "claude_code", "refresh": True})
    assert asked == [("codex", "/usr/local/bin/codex", False), ("claude_code", "/usr/local/bin/claude", True)]


@pytest.mark.asyncio
async def test_models_refuse_an_unknown_engine_one_that_cannot_run_and_a_silent_one(tmp_path, home, wired,
                                                                                   engines_here, monkeypatch):
    from flowly.code_sessions import availability, models

    wired(_manager(home, tmp_path))
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.models", {"engine": "gemini"})
    assert error.value.code == "INVALID"

    async def silent(engine, binary, *, refresh=False):
        raise models.ModelsUnavailable("timeout")

    monkeypatch.setattr(models, "engine_models", silent)
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.models", {"engine": "codex"})
    assert error.value.code == "UNAVAILABLE" and "timeout" in str(error.value)

    async def signed_out(config, engine):
        return "signed_out"

    monkeypatch.setattr(availability, "engine_reason", signed_out)
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.models", {"engine": "codex"})
    assert error.value.code == "UNAVAILABLE"


@pytest.mark.asyncio
@pytest.mark.parametrize("method", METHODS)
async def test_every_method_is_unavailable_when_the_flag_is_off(tmp_path, home, wired, method):
    off = _config()
    off.tools.code_sessions.enabled = False
    wired(_manager(home, tmp_path, config=off))
    with pytest.raises(FeatureRpcError) as error:
        await _call(method, _start_params(_folder(tmp_path)) | {"threadId": "x" * 32})
    assert error.value.code == "UNAVAILABLE" and str(error.value) == "Code sessions are off."


@pytest.mark.asyncio
async def test_every_method_is_unavailable_without_a_running_agent(monkeypatch):
    monkeypatch.setattr(feature_rpc, "_subagent_manager_provider", None)
    for method in METHODS:
        with pytest.raises(FeatureRpcError) as error:
            await _call(method, {})
        assert error.value.code == "UNAVAILABLE"


@pytest.mark.asyncio
async def test_an_offer_starts_one_session_however_often_it_is_pressed(tmp_path, home, wired):
    # The composer shows the agent's offer until the owner writes; pressed
    # again (after a relaunch, from a second window) it must open the same
    # session, not start a second one in the same folder.
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    folder = _folder(tmp_path)
    first = await _call("code.sessions.start", _start_params(folder, offer="call_7"))
    assert first["run"]["offerCallId"] == "call_7"
    await _ended(manager, first["runId"])
    again = await _call("code.sessions.start", _start_params(folder, offer="call_7"))
    assert again["threadId"] == first["threadId"] and again["runId"] == first["runId"]
    assert again["already"] is True
    assert len(engine.calls) == 1
    # Another offer, or none, starts its own.
    other = await _call("code.sessions.start", _start_params(_folder(tmp_path, "b"), offer="call_8"))
    assert other["threadId"] != first["threadId"]
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(folder, offer=7))
    assert error.value.code == "INVALID"


# ── Only this computer's owner ──────────────────────────────────────────────

@pytest.mark.asyncio
@pytest.mark.parametrize("method", ("code.sessions.start", "code.sessions.send", "code.sessions.list"))
async def test_a_shared_account_cannot_start_write_into_or_list_sessions(tmp_path, home, wired, method):
    # Someone the owner shared voice or chat with reaches the agent over the
    # relay as an account. A code session works on the owner's computer with
    # their Claude or Codex plan; the list shows the owner's own work.
    from flowly.live_voice.authority import RequestOwner, request_owner_scope

    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    started = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    await _ended(manager, started["runId"])
    params = _start_params(_folder(tmp_path, "other")) | {"threadId": started["threadId"], "text": "go on"}
    with request_owner_scope(RequestOwner("voice-account")):
        with pytest.raises(FeatureRpcError) as error:
            await _call(method, params)
    assert error.value.code == "FORBIDDEN"
    assert "owner" in str(error.value)
    assert len(engine.calls) == 1  # nothing more ran


# ── code.sessions.start ─────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_start_runs_a_session_that_reports_to_nobody(tmp_path, home, wired):
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    folder = _folder(tmp_path)
    out = await _call("code.sessions.start", _start_params(
        folder, title="Video preview", permission="ask", model="opus", effort="high"))
    assert out["ok"] is True and out["threadId"] and out["runId"]
    view = out["run"]
    assert view["engine"] == "claude_code" and view["cwd"] == str(folder) and view["writtenBy"] == "owner"
    assert (view["permission"], view["engineModel"], view["engineEffort"]) == ("ask", "opus", "high")
    assert view["label"] == "Video preview" and view["deliveryState"] == "not_required"

    record = await _ended(manager, out["runId"])
    assert record.outcome == "ok" and record.origin == "owner" and record.delivery_state == "not_required"
    await asyncio.sleep(0.05)
    assert manager.bus.inbound_size == 0  # nothing reached the agent's conversation
    assert engine.calls[0]["text"] == "Fix the video preview in the media panel."
    assert engine.calls[0]["setting"] == "ask" and engine.calls[0]["model"] == "opus"


@pytest.mark.asyncio
async def test_start_adopts_a_listed_session_or_the_latest(tmp_path, home, wired):
    engine, codex = FakeEngine(), FakeEngine("T1")
    manager = wired(_manager(home, tmp_path, engine=engine, codex=codex))
    out = await _call("code.sessions.start", _start_params(
        _folder(tmp_path, "a"), adopt={"engine": "claude_code", "sessionId": "0b4c1f9e-aaaa-bbbb"}))
    await _ended(manager, out["runId"])
    assert engine.calls[0]["adopt"] == "0b4c1f9e-aaaa-bbbb" and engine.calls[0]["session_id"] == ""

    out = await _call("code.sessions.start", _start_params(
        _folder(tmp_path, "b"), adopt={"engine": "claude_code", "latest": True}))
    await _ended(manager, out["runId"])
    assert engine.calls[1]["adopt"] == "latest"

    out = await _call("code.sessions.start", _start_params(
        _folder(tmp_path, "c"), engine="codex", adopt={"engine": "codex", "sessionId": "019b2a7e-thread"}))
    await _ended(manager, out["runId"])
    assert codex.calls[0]["adopt"] == "019b2a7e-thread"


@pytest.mark.asyncio
@pytest.mark.parametrize("changes, message", [
    ({"engine": "opencode"}, "engine is claude_code or codex"),
    ({"text": "   "}, "text is required"),
    ({"sessionKey": ""}, "sessionKey is required"),
    ({"folder": 7}, "folder must be a string"),
    ({"text": "x" * 100_001}, "text is too long"),
    ({"permission": "never"}, "permission is auto or ask."),
    ({"effort": "ultra", "engine": "codex"}, "Codex takes effort none, minimal, low, medium, high, xhigh, max."),
    ({"model": "--dangerously-skip-permissions"}, "That model name is not one an engine takes."),
    ({"adopt": {"engine": "codex", "sessionId": "0b4c1f9e-aaaa"}}, "adopt must name the same engine"),
    ({"adopt": {"engine": "claude_code", "sessionId": "--fork-session"}},
     "That session id is not one an engine takes."),
    ({"adopt": {"engine": "claude_code", "sessionId": "latest"}}, "That session id is not one an engine takes."),
    ({"engine": "codex", "adopt": {"engine": "codex", "latest": True}},
     "Only Claude Code continues a folder's latest session."),
])
async def test_start_refuses_bad_params_before_anything_runs(tmp_path, home, wired, changes, message):
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(_folder(tmp_path)) | changes)
    assert error.value.code == "INVALID" and str(error.value) == message
    assert manager.registry.all() == [] and engine.calls == []


@pytest.mark.asyncio
async def test_start_refuses_a_bad_folder_and_a_busy_one(tmp_path, home, wired):
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = wired(_manager(home, tmp_path, engine=engine))
    from pathlib import Path

    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(Path.home()))
    assert error.value.code == "FOLDER_TOO_BROAD"
    # The app says why in the owner's language, from the code.
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(tmp_path / "nowhere"))
    assert error.value.code == "FOLDER_MISSING"

    folder = _folder(tmp_path)
    first = await _call("code.sessions.start", _start_params(folder))
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(folder / "."))
    assert error.value.code == "FOLDER_BUSY" and str(error.value).startswith("Another code session is working in")
    engine.gate.set()
    await _ended(manager, first["runId"])


# ── code.sessions.send ──────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_send_starts_the_next_turn_and_it_reports_to_nobody(tmp_path, home, wired):
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    # The agent started this one: its own turn reports to the agent.
    started = await _spawn(manager, _folder(tmp_path))
    await _ended(manager, started["run_id"])
    await asyncio.sleep(0.05)
    reports = manager.bus.inbound_size
    assert reports == 1

    out = await _call("code.sessions.send", {"threadId": started["agent_id"], "text": "Also add a test."})
    assert out["ok"] is True and out["run"]["writtenBy"] == "owner" and out["run"]["turn"] == 2
    record = await _ended(manager, out["runId"])
    assert record.outcome == "ok" and record.delivery_state == "not_required" and record.trigger == "followup"
    await asyncio.sleep(0.05)
    assert manager.bus.inbound_size == reports
    assert engine.calls[1]["text"] == "Also add a test." and engine.calls[1]["session_id"] == "S1"


@pytest.mark.asyncio
async def test_send_during_a_turn_is_queued_and_starts_the_next_one(tmp_path, home, wired):
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = wired(_manager(home, tmp_path, engine=engine))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    await asyncio.sleep(0.05)

    queued = await _call("code.sessions.send", {"threadId": out["threadId"], "text": "Use the new API."})
    assert queued == {"ok": True, "queued": True}
    assert manager.registry.get_thread(out["threadId"]).pending_mail[0]["writtenBy"] == "owner"
    assert len(engine.calls) == 1  # never written into the running turn

    engine.gate.set()
    await _ended(manager, out["runId"])
    await _idle(manager)
    thread = manager.registry.get_thread(out["threadId"])
    assert len(thread.runs) == 2 and thread.pending_mail == []
    second = manager.registry.get(thread.runs[1])
    assert second.written_by == "owner" and second.delivery_state == "not_required"
    assert engine.calls[1]["text"] == "Use the new API."
    assert manager.bus.inbound_size == 0


@pytest.mark.asyncio
async def test_send_to_a_flowly_subagent_is_invalid_and_leaves_it_alone(tmp_path, home, wired):
    manager = wired(_manager(home, tmp_path))
    sub = json.loads(await manager.spawn(task="Look into it", origin="agent", parent_session_key=CHAT))
    await _ended(manager, sub["run_id"])
    before = _rows(manager, sub["agent_id"])
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.send", {"threadId": sub["agent_id"], "text": "hello"})
    assert error.value.code == "INVALID" and str(error.value) == "Only a code session takes what the owner writes."
    assert _rows(manager, sub["agent_id"]) == before
    assert len(manager.registry.get_thread(sub["agent_id"]).runs) == 1


@pytest.mark.asyncio
async def test_send_refuses_empty_text_bad_ids_and_closed_sessions(tmp_path, home, wired):
    manager = wired(_manager(home, tmp_path))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    await _ended(manager, out["runId"])
    for params, message in (({"threadId": out["threadId"], "text": " "}, "text is required"),
                            ({"threadId": "../../etc", "text": "hi"}, "threadId is not a session"),
                            ({"text": "hi"}, "threadId is required")):
        with pytest.raises(FeatureRpcError) as error:
            await _call("code.sessions.send", params)
        assert error.value.code == "INVALID" and str(error.value) == message
    manager.registry.close_thread(out["threadId"], "owner")
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.send", {"threadId": out["threadId"], "text": "hi"})
    assert error.value.code == "INVALID"


# ── The agent's view ────────────────────────────────────────────────────────

@pytest.mark.asyncio
async def test_the_agents_list_says_when_the_owner_wrote_since(tmp_path, home, wired):
    from flowly.agent.tools.sessions_list import SessionsListTool
    from flowly.agent.tool_context import tool_execution_scope

    manager = wired(_manager(home, tmp_path))
    folder = _folder(tmp_path)
    started = await _spawn(manager, folder)
    await _ended(manager, started["run_id"])
    tool = SessionsListTool(registry=manager.registry, manager=manager)
    with tool_execution_scope(CHAT):
        before = await tool.execute()
    assert f"code session: Claude Code in {folder}" in before and "the owner wrote" not in before

    out = await _call("code.sessions.send", {"threadId": started["agent_id"], "text": "Also add a test."})
    await _ended(manager, out["runId"])
    with tool_execution_scope(CHAT):
        after = await tool.execute()
    assert "the owner wrote to it since you last heard from it" in after


# ── Named agents ────────────────────────────────────────────────────────────

def test_a_named_agents_host_forwards_the_methods():
    for method in METHODS + SETTINGS:
        assert method in PROFILE_RPC_TIMEOUTS
        name, params = validate_profile_rpc(method, {"threadId": "t"})
        assert name == method and params == {"threadId": "t"}


@pytest.mark.asyncio
async def test_the_setting_says_who_may_turn_it_on(home, monkeypatch):
    from flowly.channels import feature_rpc
    from flowly.code_sessions import availability

    async def status(config, **kwargs):
        return []

    monkeypatch.setattr(availability, "engine_status", status)
    for shared in (False, True):
        monkeypatch.setattr(feature_rpc, "has_voice_account", lambda shared=shared: shared)
        assert (await _call("code.sessions.settings.get", {}))["canChange"] is not shared
