"""Where web_fetch may end up: never inside this computer's network."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from flowly.agent.tools import web

PUBLIC = "93.184.216.34"


@pytest.fixture
def internet(monkeypatch):
    """Pages by URL, names by address; every request made is recorded."""
    pages: dict[str, httpx.Response] = {}
    names = {"news.example": PUBLIC, "trick.example": "127.0.0.1", "metadata.example": "169.254.169.254"}
    asked: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        return pages[str(request.url)]

    client = httpx.AsyncClient
    monkeypatch.setattr(web.httpx, "AsyncClient", lambda *a, **k: client(transport=httpx.MockTransport(handle)))

    async def lookup(self: Any, host: str, port: Any, **_kwargs: Any) -> list[Any]:
        if host not in names:
            raise OSError("unknown name")
        return [(0, 0, 0, "", (names[host], 0))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", lookup)
    return pages, asked


async def fetch(url: str, **options: Any) -> dict[str, Any]:
    return json.loads(await web.WebFetchTool().execute(url, **options))


@pytest.mark.parametrize("target", [
    "http://127.0.0.1:18790/api", "http://localhost/admin", "http://trick.example/", "http://metadata.example/latest",
])
async def test_a_page_cannot_send_it_into_the_private_network(internet, target):
    pages, asked = internet
    pages["https://news.example/a"] = httpx.Response(302, headers={"location": target})
    pages[target] = httpx.Response(200, text="secret")
    result = await fetch("https://news.example/a")
    assert "error" in result and "secret" not in json.dumps(result)
    assert asked == ["https://news.example/a"]


async def test_a_public_name_for_a_private_address_is_refused(internet):
    pages, asked = internet
    pages["http://trick.example/"] = httpx.Response(200, text="secret")
    assert "private address" in (await fetch("http://trick.example/"))["error"]
    assert asked == []


async def test_an_ordinary_redirect_is_followed(internet):
    pages, _ = internet
    pages["https://news.example/old"] = httpx.Response(301, headers={"location": "/new"})
    pages["https://news.example/new"] = httpx.Response(200, text="Hello there")
    result = await fetch("https://news.example/old")
    assert result["text"] == "Hello there" and result["finalUrl"] == "https://news.example/new"


async def test_a_redirect_without_an_end_ends(internet):
    pages, asked = internet
    pages["https://news.example/loop"] = httpx.Response(302, headers={"location": "/loop"})
    assert (await fetch("https://news.example/loop"))["error"] == "Too many redirects"
    assert len(asked) == 6


async def test_how_much_of_a_page_comes_back_is_bounded(internet, monkeypatch):
    pages, _ = internet
    pages["https://news.example/big"] = httpx.Response(200, text="x" * 400_000)
    assert (await fetch("https://news.example/big", maxChars=10_000_000))["length"] == 200_000
    monkeypatch.setattr(web, "_MAX_PAGE_BYTES", 1_000)
    assert (await fetch("https://news.example/big"))["originalLength"] == 1_000
