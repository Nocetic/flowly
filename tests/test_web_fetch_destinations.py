"""Where web_fetch may end up: never inside this computer's network."""

from __future__ import annotations

import asyncio
import json
import socket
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


@pytest.mark.parametrize("host", [
    "[::ffff:127.0.0.1]:18790", "[::ffff:169.254.169.254]", "[64:ff9b::7f00:1]", "0:18790", "0.0.0.0", "[::]:18790",
    "100.100.100.200", "app.localhost", "localhost.", "[fe80::1]", "255.255.255.255",
])
async def test_no_way_of_writing_an_address_gets_in(internet, monkeypatch, host):
    pages, asked = internet

    async def system(self: Any, name: str, port: Any, **_kwargs: Any) -> list[Any]:
        # As the system reads the odd forms.
        return [(0, 0, 0, "", ({"0": "0.0.0.0"}.get(name, name), 0))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", system)
    pages["https://93.184.216.34/a"] = httpx.Response(302, headers={"location": f"http://{host}/"})
    assert "error" in await fetch("https://93.184.216.34/a")
    assert asked == ["https://93.184.216.34/a"]


async def test_a_public_address_written_inside_an_ipv6_one_is_public(internet, monkeypatch):
    async def lookup(self: Any, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [(0, 0, 0, "", ("64:ff9b::5db8:d822", 0))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", lookup)
    assert await web._validate_destination("https://news.example/") == (True, "")


@pytest.mark.parametrize("proxies", [
    {}, {"https://": "http://proxy.example:3128"},
    {"http://": "http://proxy.example:3128", "all://*rebind.example": None},
])
async def test_a_name_that_changes_its_answer_does_not_get_in(monkeypatch, proxies):
    """Public when it is checked, this computer when it is connected to."""
    reached: list[bytes] = []

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        reached.append(await reader.read(16))
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    answers = [PUBLIC, "127.0.0.1", "127.0.0.1"]

    async def lookup(self: Any, *_args: Any, **_kwargs: Any) -> list[Any]:
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers.pop(0), port))]

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", lookup)
    monkeypatch.setattr(web, "get_environment_proxies", lambda: proxies)
    async with server:
        result = await fetch(f"http://rebind.example:{port}/")
    assert "private address" in result["error"] and reached == []


async def test_a_page_is_read_over_a_checked_connection(monkeypatch):
    """The same client, to an address that is let through: the page comes."""
    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        asked = await reader.readuntil(b"\r\n\r\n")
        assert b"Host: rebind.example" in asked
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 5\r\n\r\nhello")
        await writer.drain()
        writer.close()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    real = asyncio.base_events.BaseEventLoop.getaddrinfo

    async def lookup(self: Any, host: Any, *args: Any, **kwargs: Any) -> list[Any]:
        return await real(self, "127.0.0.1", *args, **kwargs)

    monkeypatch.setattr("asyncio.base_events.BaseEventLoop.getaddrinfo", lookup)
    monkeypatch.setattr(web, "_blocked_network", lambda _raw: None)
    monkeypatch.setattr(web, "get_environment_proxies", dict)
    async with server:
        assert (await fetch(f"http://rebind.example:{port}/"))["text"] == "hello"


async def test_a_page_that_never_ends_does_not_hold_the_turn(internet, monkeypatch):
    async def slow(*_args: Any) -> None:
        await asyncio.sleep(5)

    monkeypatch.setattr(web, "_read_page", slow)
    monkeypatch.setattr(web, "_PAGE_SECONDS", 0.05)
    assert "took longer" in (await fetch("https://news.example/slow"))["error"]


async def test_json_cut_at_its_bound_is_still_shown(internet, monkeypatch):
    pages, _ = internet
    monkeypatch.setattr(web, "_MAX_PAGE_BYTES", 1_000)
    pages["https://news.example/data"] = httpx.Response(200, json={"rows": ["x" * 50] * 100})
    result = await fetch("https://news.example/data")
    assert result["extractor"] == "raw" and result["text"].startswith('{"rows"')
