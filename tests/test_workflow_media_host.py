"""The private calls of picture and video steps: only the profile host reaches them, and what the host reads."""

from __future__ import annotations

import inspect
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from flowly.cli import gateway_cmd
from flowly.gateway import server as server_module
from flowly.gateway.server import GatewayServer
from flowly.live_voice.authority import HOST_OWNER, current_request_owner, sign_profile_hop
from flowly.profile_host import ProfileHost
from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.media_jobs import WorkflowMediaJobs
from flowly.workflows.runners.media import CAPABILITY, GENERATE, STOP, NotSent
from tests.test_chat_command_transport import Socket
from tests.test_profile_host_workflows import home  # noqa: F401 - a fixture

PARAMS = {"jobId": "wf-r1-p-1", "kind": "image", "prompt": "x", "model": "", "size": "", "count": 1,
          "sources": [], "sessionKey": "desktop:profile-flow:r1:p"}


class Jobs:
    def __init__(self) -> None:
        self.calls: list[tuple[str, Any, Any]] = []

    async def generate(self, params: Any) -> dict[str, Any]:
        self.calls.append(("generate", params, current_request_owner()))
        return {"made": 1, "files": ["/m/a.png"], "media": [], "model": "m"}

    async def stop(self, params: Any) -> dict[str, Any]:
        self.calls.append(("stop", params, current_request_owner()))
        return {"stopping": True, "known": True, "ended": True, "made": 0}


# ── the gateway answers only the host ───────────────────────────────


@pytest.mark.parametrize("method", [GENERATE, STOP])
@pytest.mark.parametrize("transport", ["private", "signed", "ordinary"])
async def test_only_the_profile_host_reaches_the_media_calls(transport: str, method: str) -> None:
    server = GatewayServer(host="127.0.0.1", auth_token="g" * 48, require_loopback_auth=True)
    server.set_managed_runtime_control("runtime-1", lambda: None)
    jobs = server.workflow_media = Jobs()
    ws = Socket()
    if transport == "private":
        server._profile_host_socket = ws
    params = PARAMS if method == GENERATE else {"jobId": "wf-r1-p-1"}
    frame: dict[str, Any] = {"id": "media-1", "method": method, "params": params}
    if transport == "signed":
        frame["voiceAuthority"] = sign_profile_hop(server.voice_parent_key, "runtime-1", frame["id"], method, params, None)
    await server._handle_ws_rpc(ws, "parent" if transport != "ordinary" else "client", frame)
    if transport == "ordinary":
        assert ws.sent[-1]["error"]["code"] == "FORBIDDEN"
        assert jobs.calls == []
        return
    [(called, given, owner)] = jobs.calls
    assert called == ("generate" if method == GENERATE else "stop") and given == params
    # Made as the owner's own media, not under any account's scope.
    assert owner == HOST_OWNER
    assert "result" in ws.sent[-1]


async def test_a_gateway_without_media_jobs_says_it_cannot() -> None:
    server = GatewayServer(host="127.0.0.1")
    ws = server._profile_host_socket = Socket()
    await server._handle_ws_rpc(ws, "parent", {"id": "m", "method": GENERATE, "params": PARAMS})
    assert ws.sent[-1]["error"]["code"] == "UNAVAILABLE"


async def test_a_fault_on_the_gateway_is_an_answer_not_a_lost_one() -> None:
    server = GatewayServer(host="127.0.0.1")
    server.workflow_media = SimpleNamespace(generate=AsyncMock(side_effect=RuntimeError("boom")),
                                            stop=AsyncMock(side_effect=RuntimeError("boom")))
    ws = server._profile_host_socket = Socket()
    await server._handle_ws_rpc(ws, "parent", {"id": "m", "method": GENERATE, "params": PARAMS})
    assert ws.sent[-1]["result"]["made"] == 0 and ws.sent[-1]["result"]["code"] == "GENERATION_FAILED"
    await server._handle_ws_rpc(ws, "parent", {"id": "s", "method": STOP, "params": {"jobId": "x"}})
    assert ws.sent[-1]["result"] == {"stopping": False, "known": True, "ended": False}


def test_a_long_media_call_does_not_hold_up_the_hosts_socket() -> None:
    assert {GENERATE, STOP} <= server_module._PROFILE_HOST_LONG_RUNNING_METHODS


def test_every_gateway_makes_media_for_its_flows_and_says_so() -> None:
    assert CAPABILITY in gateway_cmd._LOCAL_RUNTIME_CAPABILITIES
    assert isinstance(gateway_cmd.workflow_media_jobs(), WorkflowMediaJobs)
    source = inspect.getsource(gateway_cmd.gateway)
    assert "gateway_server.workflow_media = workflow_media_jobs()" in source


# ── the host's call into an agent ───────────────────────────────────


def a_runtime(*, capable: bool = True, closed: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        capabilities=frozenset({CAPABILITY} if capable else set()),
        ws=SimpleNamespace(closed=closed), process=None,
    )


async def test_the_main_agent_is_reached_through_the_private_socket(home: Path) -> None:  # noqa: F811
    host = ProfileHost()
    host._target_rpc = AsyncMock(return_value={"made": 1})  # type: ignore[method-assign]
    assert await host._workflow_media_call("default", GENERATE, PARAMS, 360) == {"made": 1}
    host._target_rpc.assert_awaited_once_with("default", GENERATE, PARAMS, 360)
    host._target_rpc = AsyncMock(side_effect=ProfileHostError("DEFAULT_PROFILE_UNAVAILABLE", "no"))  # type: ignore[method-assign]
    with pytest.raises(NotSent):
        await host._workflow_media_call("default", GENERATE, PARAMS, 360)
    host._target_rpc = AsyncMock(side_effect=ProfileHostError("PROFILE_RPC_TIMEOUT", "late"))  # type: ignore[method-assign]
    with pytest.raises(ProfileHostError):
        await host._workflow_media_call("default", GENERATE, PARAMS, 360)


async def test_a_named_agent_is_started_and_asked_signed(home: Path) -> None:  # noqa: F811
    host = ProfileHost()
    runtime = a_runtime()
    host._ensure_runtime = AsyncMock(return_value=runtime)  # type: ignore[method-assign]
    host._rpc = AsyncMock(return_value={"made": 1})  # type: ignore[method-assign]
    assert await host._workflow_media_call("mira", GENERATE, PARAMS, 360) == {"made": 1}
    host._rpc.assert_awaited_once_with(runtime, GENERATE, PARAMS, 360)


@pytest.mark.parametrize("failure", [
    FileNotFoundError("gone"), ProfileHostError("PROFILE_STOPPED", "stopped by its owner"),
])
async def test_an_agent_that_cannot_be_started_was_never_asked(home: Path, failure: Exception) -> None:  # noqa: F811
    host = ProfileHost()
    host._ensure_runtime = AsyncMock(side_effect=failure)  # type: ignore[method-assign]
    host._rpc = AsyncMock()  # type: ignore[method-assign]
    with pytest.raises(NotSent):
        await host._workflow_media_call("mira", GENERATE, PARAMS, 360)
    host._rpc.assert_not_awaited()


async def test_an_older_agent_is_never_asked(home: Path) -> None:  # noqa: F811
    host = ProfileHost()
    host._ensure_runtime = AsyncMock(return_value=a_runtime(capable=False))  # type: ignore[method-assign]
    host._rpc = AsyncMock()  # type: ignore[method-assign]
    with pytest.raises(NotSent) as refused:
        await host._workflow_media_call("mira", GENERATE, PARAMS, 360)
    assert "older Flowly" in refused.value.reason
    host._rpc.assert_not_awaited()


async def test_a_refusal_before_the_frame_left_is_not_sent_and_a_timeout_is_lost(home: Path) -> None:  # noqa: F811
    host = ProfileHost()
    host._ensure_runtime = AsyncMock(return_value=a_runtime())  # type: ignore[method-assign]
    host._rpc = AsyncMock(side_effect=ProfileHostError("PROFILE_OFFLINE", "offline"))  # type: ignore[method-assign]
    with pytest.raises(NotSent):
        await host._workflow_media_call("mira", GENERATE, PARAMS, 360)
    host._rpc = AsyncMock(side_effect=ProfileHostError("PROFILE_RPC_TIMEOUT", "late"))  # type: ignore[method-assign]
    with pytest.raises(ProfileHostError):
        await host._workflow_media_call("mira", GENERATE, PARAMS, 360)


@pytest.mark.parametrize("method,params", [(STOP, {"jobId": "j"}), (GENERATE, {"jobId": "j", "attach": True})])
async def test_a_stop_or_a_take_up_never_starts_an_agent(home: Path, method: str, params: dict) -> None:  # noqa: F811
    host = ProfileHost()
    host._ensure_runtime = AsyncMock()  # type: ignore[method-assign]
    host._rpc = AsyncMock(return_value={"ok": True})  # type: ignore[method-assign]
    with pytest.raises(NotSent):
        await host._workflow_media_call("mira", method, params, 12)
    host._ensure_runtime.assert_not_awaited()
    runtime = a_runtime()
    host._runtimes["mira"] = runtime  # type: ignore[assignment]
    assert await host._workflow_media_call("mira", method, params, 12) == {"ok": True}
    host._ensure_runtime.assert_not_awaited()


# ── what the save checks read ───────────────────────────────────────


def write_config(folder: Path, media: dict[str, Any] | None) -> None:
    config: dict[str, Any] = {"workflows": {"enabled": True}}
    if media is not None:
        config["tools"] = {"mediaGeneration": media}
    (folder / "config.json").write_text(json.dumps(config), encoding="utf-8")


def ready_of(host: ProfileHost) -> Any:
    return host._workflow_check_env().media_ready("default")


def test_the_check_env_reads_the_agents_media_settings(home: Path, monkeypatch) -> None:  # noqa: F811
    import flowly.media.settings as media_settings

    def never(*_a: Any) -> str:
        raise AssertionError("the host must not open an agent's saved secrets")

    monkeypatch.setattr(media_settings, "saved_key", never)
    host = ProfileHost()
    write_config(home, {"enabled": True, "apiKey": "k", "defaults": {"textToVideo": "fal-ai/kling/t2v"}})
    ready = ready_of(host)
    assert (ready.known, ready.why, ready.text_to_video, ready.image_to_video) == (True, "", "fal-ai/kling/t2v", "")
    assert ready.text_to_image == "fal-ai/flux/dev" and ready.edit == ""

    write_config(home, {"enabled": False, "apiKey": "k"})
    assert "off" in ready_of(host).why
    write_config(home, None)
    assert ready_of(host).why  # nothing set up, nothing saved
    # A key may be in the agent's saved secrets: the host does not open them, and says nothing.
    (home / "secrets").mkdir()
    (home / "secrets" / "vault.json").write_text("{}", encoding="utf-8")
    assert ready_of(host).why == ""
    assert host._workflow_check_env().media_ready("nobody").known is False
