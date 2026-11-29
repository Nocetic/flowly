"""Flowly's browser is the one in Flowly: no Chrome extension remains.

The agent's browser is Flowly Desktop's embedded browser (or, on a cloud
computer, the screen's browser). The Chrome extension and everything that
existed only for it are gone: its registration method, its provider type, its
status route, its permission to open the local socket, and every word the
agent reads about it.
"""

from __future__ import annotations

import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from flowly.gateway.auth import host_origin_allowed, loopback_ws_allowed
from flowly.gateway.server import GatewayServer

ROOT = Path(__file__).resolve().parents[1]


class FakeWebSocket:
    closed = False

    async def send_json(self, data: dict[str, Any]) -> None:
        pass


def _server(*client_ids: str) -> GatewayServer:
    server = GatewayServer(host="127.0.0.1", port=0)
    server._ws_clients.update({client_id: FakeWebSocket() for client_id in client_ids})  # type: ignore[arg-type]
    return server


async def _gateway() -> tuple[GatewayServer, TestServer, aiohttp.ClientSession]:
    gateway = GatewayServer(host="127.0.0.1", port=0, on_chat_message=AsyncMock())
    http = TestServer(gateway._create_app())
    await http.start_server()
    return gateway, http, aiohttp.ClientSession()


def _ws_url(http: TestServer, client_id: str) -> str:
    return str(http.make_url(f"/ws?clientId={client_id}")).replace("http://", "ws://", 1)


async def _rpc(ws: aiohttp.ClientWebSocketResponse, method: str, params: dict) -> dict:
    await ws.send_json({"type": "rpc", "id": method, "method": method, "params": params})
    while True:
        frame = await ws.receive_json(timeout=2)
        if frame.get("type") == "rpc" and frame.get("id") == method:
            return frame


# -- The gateway ---------------------------------------------------------------


async def test_the_extensions_registration_is_refused_and_registers_nothing() -> None:
    gateway, http, session = await _gateway()
    try:
        async with session.ws_connect(_ws_url(http, "old-extension")) as ws:
            reply = await _rpc(ws, "extension.register", {})
            assert reply["error"]["code"] == "INVALID_REQUEST"
            assert "extension.register" in reply["error"]["message"]
            assert gateway.has_browser_provider() is False
            assert gateway._list_browser_providers() == []
    finally:
        await session.close()
        await http.close()


@pytest.mark.parametrize(
    "label", ["chrome_extension", "extension", "chrome", "browser", "browser_extension", "chrome-extension"]
)
def test_no_chrome_provider_type_is_accepted(label: str) -> None:
    server = _server("client-1")
    with pytest.raises(ValueError, match="type must be one of: embedded"):
        server._register_browser_provider("client-1", {"providerId": "p", "type": label})
    assert server.has_browser_provider() is False


def test_flowlys_own_browser_registers_as_before() -> None:
    server = _server("desktop")
    for params in (
        {"providerId": "flowly-embedded-browser", "type": "embedded", "displayName": "Flowly Browser"},
        {"providerId": "flowly-embedded-browser", "type": "embedded_browser"},
        {"providerId": "flowly-embedded-browser"},
    ):
        provider = server._register_browser_provider("desktop", params)["provider"]
        assert provider["type"] == "embedded"
        assert provider["active"] is True
    assert provider["displayName"] == "Flowly Browser"
    assert server.has_browser_provider() is True


async def test_the_browser_status_lives_at_the_browser_route() -> None:
    gateway, http, session = await _gateway()
    try:
        gone = await session.get(http.make_url("/api/extension/status"))
        assert gone.status == 404
        async with session.ws_connect(_ws_url(http, "desktop")) as ws:
            await _rpc(ws, "browser.provider.register", {"providerId": "flowly-embedded-browser", "type": "embedded"})
            response = await session.get(http.make_url("/api/browser/status"))
            body = await response.json()
        assert response.status == 200
        assert body["connected"] is True
        assert body["active_provider"] == "flowly-embedded-browser"
        assert [provider["type"] for provider in body["providers"]] == ["embedded"]
        assert not any("client" in key for key in body)
    finally:
        await session.close()
        await http.close()


def _req(origin: str, host: str = "localhost:18790", url_host: str = "localhost") -> Any:
    return SimpleNamespace(headers={"Origin": origin}, host=host, url=SimpleNamespace(host=url_host))


@pytest.mark.parametrize(
    "origin",
    [
        "chrome-extension://abcdefghijklmnop",
        "moz-extension://4b1c2d3e-0000-4000-8000-000000000000",
        "safari-web-extension://ABCDEF",
        "extension://abcdef",
        "ms-browser-extension://abcdef",
    ],
)
def test_a_browser_extension_cannot_open_the_gateways_socket(origin: str) -> None:
    # With no Flowly extension, any extension that connects is someone else's:
    # on a token-less loopback gateway it would otherwise drive the agent.
    assert host_origin_allowed(_req(origin)) is False
    assert loopback_ws_allowed(_req(origin)) is False


# -- What the agent reads ------------------------------------------------------

_EXTENSION_WORDS = re.compile(
    r"chrome extension|browser extension|flowly extension|the extension\b|extension's|"
    r"extension\.register|side panel|tab group|web store|cyan",
    re.IGNORECASE,
)


def _agent_facing_texts() -> dict[str, str]:
    from flowly.agent import context
    from flowly.agent.tools import browser_tab

    tool = browser_tab.BrowserTabTool()
    texts = {
        "browser_tab.description": tool.description,
        "browser_tab.parameters": str(tool.parameters),
        "browser_tab.hints": "\n".join(browser_tab._ERROR_HINTS.values()),
        "context._BROWSER_TAB_GUIDANCE": context._BROWSER_TAB_GUIDANCE,
    }
    skill = ROOT / "flowly" / "skills" / "flowly-browser"
    for path in sorted(skill.rglob("*.md")):
        texts[str(path.relative_to(ROOT))] = path.read_text(encoding="utf-8")
    return texts


def test_nothing_the_agent_reads_mentions_an_extension() -> None:
    found = {
        name: sorted({match.group(0).lower() for match in _EXTENSION_WORDS.finditer(text)})
        for name, text in _agent_facing_texts().items()
    }
    assert {name: words for name, words in found.items() if words} == {}


async def test_with_no_browser_the_agent_is_told_where_one_comes_from() -> None:
    from flowly.agent.tools.browser_tab import BrowserTabTool

    tool = BrowserTabTool(gateway_server=SimpleNamespace(has_browser_provider=lambda: False))
    result = await tool.execute(action="read_page")
    assert "Flowly Desktop" in result
    assert not _EXTENSION_WORDS.search(result)
