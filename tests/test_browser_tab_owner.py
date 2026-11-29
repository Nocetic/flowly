"""Every browser action names the conversation it belongs to.

Flowly's browser is one browser with many chats driving it. A chat that names
no tab works in its own tab, and the tab list tells it which tabs are its own,
another chat's, or the person's. Only the browser can keep that ledger, and it
can only keep it if each request says whose it is: an opaque id, stable for one
conversation and never the conversation's key itself.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

import flowly.profile
from flowly.agent.tool_context import tool_execution_scope
from flowly.gateway.server import GatewayServer, browser_tab_owner


class FakeWebSocket:
    def __init__(self) -> None:
        self.closed = False
        self.messages: list[dict[str, Any]] = []

    async def send_json(self, data: dict[str, Any]) -> None:
        self.messages.append(data)


def _server() -> tuple[GatewayServer, FakeWebSocket]:
    server = GatewayServer(host="127.0.0.1", port=0)
    socket = FakeWebSocket()
    server._ws_clients["desktop"] = socket  # type: ignore[assignment]
    server._register_browser_provider("desktop", {"providerId": "flowly-embedded-browser", "type": "embedded"})
    return server, socket


async def _request_frame(server: GatewayServer, socket: FakeWebSocket, request_id: str) -> dict[str, Any]:
    """Send one action, answer it, and return the frame the browser received."""
    task = asyncio.create_task(server.send_browser_tool_request(request_id, "read_page", {}))
    for _ in range(50):
        frame = next((m for m in socket.messages if m.get("id") == request_id), None)
        if frame is not None:
            break
        await asyncio.sleep(0)
    else:
        task.cancel()
        raise AssertionError("the request never reached the browser")
    server._handle_browser_tool_result({"id": request_id, "result": {"ok": True}}, "desktop")
    assert await task == {"ok": True}
    return frame


async def _frame_for(session_key: str | None, request_id: str) -> dict[str, Any]:
    server, socket = _server()
    if session_key is None:
        return await _request_frame(server, socket, request_id)
    with tool_execution_scope(session_key):
        return await _request_frame(server, socket, request_id)


@pytest.mark.asyncio
async def test_a_request_names_its_conversation_with_an_opaque_owner() -> None:
    frame = await _frame_for("telegram:4815162342", "r1")
    owner = frame["owner"]
    assert owner == browser_tab_owner("telegram:4815162342")
    assert owner.startswith("chat_") and len(owner) == len("chat_") + 32
    # Opaque: nothing of the conversation's key reaches the browser.
    assert "telegram" not in owner and "4815162342" not in owner


@pytest.mark.asyncio
async def test_one_conversation_keeps_one_owner_and_two_never_share_one() -> None:
    first = await _frame_for("desktop:a", "r1")
    again = await _frame_for("desktop:a", "r2")
    other = await _frame_for("desktop:b", "r3")
    assert first["owner"] == again["owner"]
    assert first["owner"] != other["owner"]


@pytest.mark.asyncio
async def test_an_action_with_no_conversation_carries_no_owner() -> None:
    frame = await _frame_for(None, "r1")
    assert "owner" not in frame


def test_the_same_key_in_another_agent_is_another_owner(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(flowly.profile, "get_flowly_home", lambda: tmp_path / "one")
    one = browser_tab_owner("desktop:main")
    monkeypatch.setattr(flowly.profile, "get_flowly_home", lambda: tmp_path / "two")
    assert browser_tab_owner("desktop:main") != one


def test_the_agent_is_told_whose_each_tab_is() -> None:
    from flowly.agent.tools.browser_tab import BrowserTabTool

    description = BrowserTabTool().description
    assert "openedBy" in description
    for value in ("this_chat", "another_chat", "person"):
        assert value in description
    assert "inFront" in description
    # The tab-group wording of the old extension is gone.
    assert "Flowly group" not in description
    tab_id = BrowserTabTool().parameters["properties"]["tabId"]["description"]
    assert "group" not in tab_id


@pytest.mark.asyncio
async def test_a_chat_that_finds_the_browser_busy_is_told_to_wait_and_retry() -> None:
    """Chats share one browser that does one action at a time; the second one waits its turn."""
    import json
    from types import SimpleNamespace

    from flowly.agent.tools.browser_tab import BrowserTabTool

    async def busy(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"error": "Browser provider is busy with another action", "error_code": "BROWSER_BUSY"}

    gateway = SimpleNamespace(has_browser_provider=lambda: True, send_browser_tool_request=busy)
    result = json.loads(await BrowserTabTool(gateway_server=gateway).execute(action="read_page"))
    assert result["error_code"] == "BROWSER_BUSY"
    assert "another of your chats" in result["hint"].lower()
    assert "retry" in result["hint"].lower()


@pytest.mark.asyncio
async def test_the_browser_can_ask_which_owner_a_conversation_is() -> None:
    """Flowly Desktop shows a chat's own tab when the person opens that chat. It knows the chat's key,
    not how Core turns it into an owner, so it asks the gateway: one rule, kept in one place."""
    import aiohttp
    from aiohttp.test_utils import TestServer
    from unittest.mock import AsyncMock

    gateway = GatewayServer(host="127.0.0.1", port=0, on_chat_message=AsyncMock())
    http_server = TestServer(gateway._create_app())
    await http_server.start_server()
    session = aiohttp.ClientSession()
    sockets: list[Any] = []

    async def connect(client_id: str) -> Any:
        url = str(http_server.make_url(f"/ws?clientId={client_id}")).replace("http://", "ws://", 1)
        socket = await session.ws_connect(url)
        sockets.append(socket)
        return socket

    async def rpc(socket: Any, rpc_id: str, method: str, params: dict[str, Any]) -> dict[str, Any]:
        await socket.send_json({"type": "rpc", "id": rpc_id, "method": method, "params": params})
        while True:
            reply = await asyncio.wait_for(socket.receive_json(), timeout=2)
            if reply.get("id") == rpc_id:
                return reply

    try:
        browser = await connect("flowly-embedded-browser")
        other = await connect("someone-else")
        # Only the connection that holds a registered browser gets an answer: it is the one with tabs.
        refused = await rpc(browser, "early", "browser.provider.tab_owner", {"sessionKey": "web:abc"})
        assert refused["error"]["code"] == "BROWSER_PROVIDER_UNAVAILABLE"
        await rpc(browser, "reg", "browser.provider.register",
                  {"providerId": "flowly-embedded-browser", "type": "embedded"})

        answer = await rpc(browser, "a", "browser.provider.tab_owner", {"sessionKey": "web:abc"})
        assert answer["result"] == {"owner": browser_tab_owner("web:abc")}
        again = await rpc(browser, "b", "browser.provider.tab_owner", {"sessionKey": "web:abc"})
        assert again["result"] == answer["result"]

        stranger = await rpc(other, "c", "browser.provider.tab_owner", {"sessionKey": "web:abc"})
        assert stranger["error"]["code"] == "BROWSER_PROVIDER_UNAVAILABLE"
        for bad in ({}, {"sessionKey": ""}, {"sessionKey": 42}, {"sessionKey": "x" * 257}):
            reply = await rpc(browser, "bad", "browser.provider.tab_owner", bad)
            assert reply["error"]["code"] == "INVALID_REQUEST", bad
    finally:
        for socket in sockets:
            await socket.close()
        await session.close()
        await http_server.close()
