"""A web request to a flow's own address starts it.

The source is tested by itself, then through the gateway's real HTTP server and
the Flowly server's call, since what must hold (who may call, what is never
logged) is decided by what stands around it.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import logging
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from loguru import logger

from flowly.bus.queue import MessageBus
from flowly.channels.flowly_server import FlowlyServerChannel
from flowly.gateway import server as server_module
from flowly.gateway.auth import AuthFailureLimiter
from flowly.gateway.server import GatewayServer
from flowly.gateway_logs.bridge import LoguruBridge
from flowly.live_voice.authority import RequestOwner, current_request_owner, request_owner_scope
from flowly.workflows.sources.base import Source, Watched
from flowly.workflows.sources.webhook import (
    HOOK_PATH,
    MAX_BODY_BYTES,
    MAX_REQUESTS_A_MINUTE,
    WebhookSource,
    event_key,
)
from tests.test_flowly_server_channel import _channel as a_power_channel
from tests.test_flowly_server_channel import _config as server_config
from tests.test_flowly_server_voice_authority import _enabled_channel
from tests.test_workflow_service import Host

FLOW, NODE = "wf-1", "node-1"
WRONG = "A" * 43


def declared(name: str, kind: str = "text", *, optional: bool = False, options: list[str] | None = None) -> dict:
    return {"name": name, "type": kind, "optional": optional, "options": options or []}


class Service:
    """The two calls the workflow service gives a source, recorded."""

    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.states: dict[tuple[str, str], dict[str, Any]] = {}
        self.saves = True
        self.answer: Any = True

    async def fire(self, workflow_id: str, node_id: str, *, key: str, values: dict, item: str = "") -> bool:
        self.events.append({"flow": workflow_id, "node": node_id, "key": key, "values": values,
                            "owner": current_request_owner()})
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def save(self, workflow_id: str, node_id: str, state: dict[str, Any]) -> bool:
        if self.saves:
            self.states[(workflow_id, node_id)] = state
        return self.saves


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


class Hooks:
    """A source with its service; ``live`` makes an address and turns the flow on."""

    def __init__(self) -> None:
        self.service, self.clock = Service(), Clock()
        self.source = WebhookSource(self.service.fire, self.service.save, clock=self.clock)
        self.on: dict[tuple[str, str], dict[str, Any]] = {}

    def live(self, *fields: dict[str, Any], flow: str = FLOW, node: str = NODE) -> str:
        token = self.source.address(flow, node, False, self.service.states.get((flow, node), {}))
        self.on[(flow, node)] = {"kind": "webhook", **({"fields": list(fields)} if fields else {})}
        self.sync()
        return token

    def off(self, flow: str = FLOW, node: str = NODE) -> None:
        self.on.pop((flow, node))
        self.sync()

    def sync(self) -> None:
        self.source.watch([Watched(*where, event, self.service.states.get(where, {}))
                           for where, event in self.on.items()])

    def renew(self) -> str:
        return self.source.address(FLOW, NODE, True, self.service.states[(FLOW, NODE)])

    @property
    def events(self) -> list[dict[str, Any]]:
        return self.service.events


@pytest.fixture
def hooks() -> Hooks:
    return Hooks()


# ── the address ─────────────────────────────────────────────────────


def test_it_is_a_source(hooks: Hooks) -> None:
    assert isinstance(hooks.source, Source) and hooks.source.kind == "webhook"


async def test_an_address_is_made_once_and_kept(hooks: Hooks) -> None:
    token = hooks.source.address(FLOW, NODE, False, {})
    assert len(token) == 43
    assert hooks.service.states[(FLOW, NODE)] == {"token": token}
    assert hooks.source.address(FLOW, NODE, False, hooks.service.states[(FLOW, NODE)]) == token


async def test_an_address_made_before_the_flow_is_on_works_once_it_is(hooks: Hooks) -> None:
    token = hooks.source.address(FLOW, NODE, False, {})
    assert (await hooks.source.receive(token, b"hi")).code == "NOT_FOUND"
    hooks.live()
    assert (await hooks.source.receive(token, b"hi")).ok
    hooks.off()
    assert (await hooks.source.receive(token, b"hi")).code == "NOT_FOUND"
    assert len(hooks.events) == 1


async def test_a_renewed_address_stops_the_old_one_before_the_service_syncs(hooks: Hooks) -> None:
    old = hooks.live()
    new = hooks.renew()
    assert new != old
    assert (await hooks.source.receive(old, b"hi")).code == "NOT_FOUND"
    assert (await hooks.source.receive(new, b"hi")).ok


async def test_an_address_that_was_not_saved_is_not_given_out_and_the_old_one_stays(hooks: Hooks) -> None:
    old = hooks.live()
    hooks.service.saves = False
    with pytest.raises(RuntimeError) as caught:
        hooks.renew()
    assert old not in str(caught.value)
    assert (await hooks.source.receive(old, b"hi")).ok


async def test_a_start_without_an_address_says_so(hooks: Hooks) -> None:
    hooks.source.watch([Watched(FLOW, NODE, {"kind": "webhook"}, {})])
    assert "no web address" in hooks.source.problem(FLOW, NODE)
    hooks.live()
    assert hooks.source.problem(FLOW, NODE) == ""


async def test_after_close_nothing_is_at_any_address(hooks: Hooks) -> None:
    token = hooks.live()
    await hooks.source.close()
    assert (await hooks.source.receive(token, b"hi")).code == "NOT_FOUND"


@pytest.mark.parametrize("token", ["", "short", WRONG, WRONG + "\n", "ü" * 43, "A" * 100_000, None, 7])
async def test_any_other_token_is_the_same_not_found_and_leaves_nothing_behind(hooks: Hooks, token: Any) -> None:
    hooks.live()
    held = len(hooks.source._live)
    result = await hooks.source.receive(token, b"x" * (MAX_BODY_BYTES + 1), "text/plain; charset=latin-1")
    assert (result.code, result.status) == ("NOT_FOUND", 404)
    assert len(hooks.source._live) == held


# ── what a request gives ────────────────────────────────────────────


async def test_the_body_is_the_text_and_declared_fields_are_read_from_it(hooks: Hooks) -> None:
    token = hooks.live(
        declared("title"), declared("count", "number"), declared("urgent", "yes_no"), declared("tags", "list"),
        declared("size", "choice", options=["Small", "Large"]), declared("note", optional=True),
        declared("age", "number", optional=True),
    )
    body = json.dumps({"title": "Hi", "count": 3, "urgent": False, "tags": ["a", "b"], "size": "large",
                       "age": "old", "extra": "x", "nested": {"title": "no"}})
    assert (await hooks.source.receive(token, body.encode(), "application/json", "k-1")).ok
    (event,) = hooks.events
    assert (event["flow"], event["node"], event["key"]) == (FLOW, NODE, "k-1")
    # A value the flow can do without is left out when it is not what was declared.
    assert event["values"] == {"text": body, "files": [], "fields": {
        "title": "Hi", "count": 3, "urgent": False, "tags": ["a", "b"], "size": "Large"}}


async def test_without_declared_fields_any_text_is_taken(hooks: Hooks) -> None:
    token = hooks.live()
    for body, text in ((b"", ""), ("merhaba ı".encode(), "merhaba ı"), (b"\xef\xbb\xbf{}", "{}")):
        assert (await hooks.source.receive(token, body)).ok
        assert hooks.events[-1]["values"]["text"] == text


@pytest.mark.parametrize(("field", "body"), [
    (declared("title"), {}),
    (declared("title"), {"title": None}),
    (declared("title"), {"title": "  "}),
    (declared("title"), {"title": {"secret": "s3cr3t"}}),
    (declared("title", "number"), {"title": "s3cr3t"}),
    (declared("title", "number"), {"title": True}),
    (declared("title", "yes_no"), {"title": "s3cr3t"}),
    (declared("title", "list"), {"title": ["a", {"s3cr3t": 1}]}),
    (declared("title", "choice", options=["a"]), {"title": "s3cr3t"}),
])
async def test_a_missing_or_wrong_field_is_named_and_the_body_never_repeated(hooks: Hooks, field: dict, body: dict) -> None:
    token = hooks.live(field)
    result = await hooks.source.receive(token, json.dumps(body).encode())
    assert (result.code, result.status) == ("INVALID", 400)
    assert '"title"' in result.message and "s3cr3t" not in result.message
    assert not hooks.events


@pytest.mark.parametrize("body", [b"s3cr3t", b"[1]", b"", b"[" * 200_000, b'{"title": ' + b"9" * 5000 + b"}"])
async def test_a_body_that_is_no_json_object_is_refused_only_when_a_field_is_needed(hooks: Hooks, body: bytes) -> None:
    result = await hooks.source.receive(hooks.live(declared("title")), body)
    assert result.code == "INVALID" and '"title"' in result.message and "s3cr3t" not in result.message
    assert (await hooks.source.receive(hooks.live(declared("title", optional=True)), body)).ok


FORM = [{"name": "name", "type": "text"}, {"name": "age", "type": "number"}, {"name": "news", "type": "yes_no"},
        {"name": "topics", "type": "list", "optional": True}]


async def test_an_ordinary_web_form_is_read_like_json(hooks: Hooks) -> None:
    token = hooks.live(*FORM)
    body = b"name=Ay%C5%9Fe+K.&age=41&news=on&topics=a&topics=b&utm=1"
    said = await hooks.source.receive(token, body, "application/x-www-form-urlencoded; charset=UTF-8")
    assert said.ok
    assert hooks.events[-1]["values"]["fields"] == {"name": "Ayşe K.", "age": 41, "news": True, "topics": ["a", "b"]}


@pytest.mark.parametrize(("body", "names"), [(b"age=41&news=on", "name"), (b"name=A&age=old&news=on", "age"), (b"", "name")])
async def test_a_web_form_without_what_the_flow_needs_is_refused_by_name(hooks: Hooks, body: bytes, names: str) -> None:
    said = await hooks.source.receive(hooks.live(*FORM), body, "application/x-www-form-urlencoded")
    assert said.code == "INVALID" and f'"{names}"' in said.message
    assert hooks.events == []


@pytest.mark.parametrize(("body", "content_type"), [
    (b"\xff\xfe", ""), ("é".encode("latin-1"), "text/plain"), (b"plain", "text/plain; charset=utf-16"),
])
async def test_what_is_not_utf8_is_refused(hooks: Hooks, body: bytes, content_type: str) -> None:
    result = await hooks.source.receive(hooks.live(), body, content_type)
    assert (result.code, result.status) == ("NOT_TEXT", 415)


async def test_a_body_at_the_limit_is_taken_and_one_byte_more_is_not(hooks: Hooks) -> None:
    token = hooks.live()
    assert (await hooks.source.receive(token, b"x" * MAX_BODY_BYTES)).ok
    result = await hooks.source.receive(token, b"x" * (MAX_BODY_BYTES + 1))
    assert (result.code, result.status) == ("TOO_LARGE", 413)


async def test_the_key_is_the_senders_bounded_or_a_fresh_one(hooks: Hooks) -> None:
    token = hooks.live()
    long = "k" * 5000
    for key in ("", "", long + "1", long + "2", long + "1", "\udcff" * 300):
        assert (await hooks.source.receive(token, b"hi", "", key)).ok
    keys = [event["key"] for event in hooks.events]
    assert keys[0] != keys[1] and keys[2] != keys[3] and keys[2] == keys[4]
    assert all(0 < len(key) <= 200 for key in keys)


def test_the_key_comes_from_the_first_header_that_says_one() -> None:
    assert event_key({"Idempotency-Key": "a", "X-GitHub-Delivery": "b"}) == "a"
    assert event_key({"Idempotency-Key": " ", "X-GitHub-Delivery": "b"}) == "b"
    assert event_key({}) == ""


async def test_a_second_try_is_taken_too(hooks: Hooks) -> None:
    token = hooks.live()
    hooks.service.answer = False  # seen before
    assert (await hooks.source.receive(token, b"hi", "", "k")).ok


async def test_a_flow_turned_off_while_its_event_is_saved_is_not_found(hooks: Hooks) -> None:
    token = hooks.live()

    async def turned_off(*_args: Any, **_kwargs: Any) -> bool:
        hooks.off()
        return False

    hooks.source._fire = turned_off
    assert (await hooks.source.receive(token, b"hi")).code == "NOT_FOUND"


async def test_the_event_does_not_carry_the_account_the_request_came_in_with(hooks: Hooks) -> None:
    token = hooks.live()
    with request_owner_scope(RequestOwner("account-uid-1")):
        assert (await hooks.source.receive(token, b"hi")).ok
    assert hooks.events[0]["owner"] is None


# ── the limit ───────────────────────────────────────────────────────


async def test_sixty_a_minute_for_each_address(hooks: Hooks) -> None:
    token, other = hooks.live(), hooks.live(flow="wf-2")
    for _ in range(MAX_REQUESTS_A_MINUTE):
        assert (await hooks.source.receive(token, b"hi")).ok
        hooks.sync()  # any flow's change tells the source its starts again; the count stays
    hooks.clock.now += 20
    result = await hooks.source.receive(token, b"hi")
    assert (result.code, result.status, result.retry_after) == ("RATE_LIMITED", 429, 40)
    assert (await hooks.source.receive(other, b"hi")).ok
    hooks.clock.now += 40
    assert (await hooks.source.receive(token, b"hi")).ok


async def test_a_body_is_read_only_for_an_address_that_may_be_called(hooks: Hooks) -> None:
    read: list[int] = []

    async def body(limit: int) -> bytes:
        read.append(limit)
        return b"hi"

    token = hooks.live()
    assert (await hooks.source.receive(WRONG, body)).code == "NOT_FOUND"
    assert not read
    for _ in range(MAX_REQUESTS_A_MINUTE):
        assert (await hooks.source.receive(token, body)).ok
    assert (await hooks.source.receive(token, body)).code == "RATE_LIMITED"
    assert read == [MAX_BODY_BYTES] * MAX_REQUESTS_A_MINUTE


async def test_an_address_renewed_while_the_body_comes_in_is_not_found(hooks: Hooks) -> None:
    token = hooks.live()

    async def body(_limit: int) -> bytes:
        hooks.renew()
        return b"hi"

    assert (await hooks.source.receive(token, body)).code == "NOT_FOUND"
    assert not hooks.events


# ── with the real workflow service ──────────────────────────────────


async def test_the_service_gives_the_address_and_starts_the_flow(tmp_path: Path) -> None:
    async def hook_address(workflow_id: str, node_id: str, renew: bool) -> dict[str, Any]:
        token = source.address(workflow_id, node_id, renew, service.trigger_state(workflow_id, node_id))
        return {"localUrl": token, "publicUrl": None}

    source = WebhookSource(lambda *a, **k: service.event(*a, **k), lambda *a: service.save_state(*a))
    service = Host(tmp_path).service(sources=[source], hook_address=hook_address)
    try:
        await service.start()
        created = await service.dispatch("profiles.workflows.create", {"name": "Hook", "steps": [
            {"ref": "start", "kind": "when", "config": {"event": {"kind": "webhook", "fields": [declared("title")]}}},
            {"ref": "tell", "kind": "send", "config": {"target": {"kind": "devices"}, "text": "{{start.title}}"}},
        ]})
        flow = created["workflow"]
        node = next(node["id"] for node in flow["nodes"] if node["kind"] == "when")
        asked = {"id": flow["id"], "nodeId": node}
        token = (await service.dispatch("profiles.workflows.hook", asked))["localUrl"]
        assert (await source.receive(token, b'{"title": "Hi"}')).code == "NOT_FOUND"
        await service.dispatch("profiles.workflows.edit", {
            "id": flow["id"], "baseRevision": flow["revision"], "state": "on"})
        assert (await source.receive(token, b'{"title": "Hi"}', "", "one")).ok
        assert (await source.receive(token, b'{"title": "Hi"}', "", "one")).ok
        for _ in range(200):
            runs = (await service.dispatch("profiles.workflows.runs.list", {"id": flow["id"]}))["runs"]
            if runs:
                break
            await asyncio.sleep(0.01)
        assert [run["trigger"] for run in runs] == [{"kind": "webhook", "nodeId": node, "key": "one"}]
        renewed = (await service.dispatch("profiles.workflows.hook", {**asked, "renew": True}))["localUrl"]
        assert (await source.receive(token, b'{"title": "Hi"}')).code == "NOT_FOUND"
        assert (await source.receive(renewed, b'{"title": "Hi"}')).ok
    finally:
        await service.shutdown()


# ── the gateway's route ─────────────────────────────────────────────


@pytest.fixture
async def gateway(hooks: Hooks):
    server = GatewayServer(host="127.0.0.1", port=0, auth_token="edge-secret", require_loopback_auth=True,
                           advertise_control=False)
    server.workflow_hooks = hooks.source
    await server.start()
    try:
        yield server
    finally:
        await server.stop()


async def call(server: GatewayServer, token: str, method: str = "POST", **kwargs: Any) -> tuple[int, dict, Any]:
    async with aiohttp.ClientSession() as session:
        async with session.request(method, server.workflow_hook_url(token), **kwargs) as response:
            raw = await response.read()
            return response.status, dict(response.headers), json.loads(raw) if raw else None


async def test_the_route_takes_a_request_without_the_gateways_token(gateway: GatewayServer, hooks: Hooks) -> None:
    token = hooks.live(declared("title"))
    status, headers, body = await call(gateway, token, json={"title": "Hi"}, headers={
        "X-GitHub-Delivery": "d-1", "X-Flowly-Voice-Access": "not-a-certificate", "Origin": "https://example.test"})
    assert (status, body) == (202, {"ok": True})
    assert hooks.events[0]["key"] == "d-1" and hooks.events[0]["owner"] is None
    assert not [name for name in headers if name.lower().startswith("access-control-")]


async def test_a_preflight_opens_nothing(gateway: GatewayServer, hooks: Hooks) -> None:
    status, headers, _ = await call(gateway, hooks.live(), "OPTIONS", headers={
        "Origin": "https://example.test", "Access-Control-Request-Method": "POST"})
    assert status == 405
    assert not [name for name in headers if name.lower().startswith("access-control-")]


async def test_only_this_route_is_outside_the_token_auth(gateway: GatewayServer) -> None:
    async with aiohttp.ClientSession() as session:
        for path in ("/hooks", "/hooks/other/x", "/api/cron/health"):
            assert (await session.get(f"http://127.0.0.1:{gateway.port}{path}")).status == 401


async def test_every_wrong_address_is_the_same_404(gateway: GatewayServer, hooks: Hooks) -> None:
    token = hooks.live()
    paused = hooks.live(flow="wf-2")
    hooks.off("wf-2")
    answers = [await call(gateway, wrong, data=b"hi") for wrong in (WRONG, paused, "", token + "/", "a/b")]
    assert {(status, json.dumps(body)) for status, _, body in answers} == {(404, json.dumps(answers[0][2]))}
    gateway.workflow_hooks = None  # where no flows run
    assert (await call(gateway, token, data=b"hi"))[2] == answers[0][2]


async def test_refusals_say_what_is_wrong(gateway: GatewayServer, hooks: Hooks) -> None:
    token = hooks.live(declared("title"))
    status, _, body = await call(gateway, token, json={"titel": "s3cr3t"})
    assert status == 400 and '"title"' in body["detail"] and "s3cr3t" not in json.dumps(body)
    assert (await call(gateway, token, data=b"\xff"))[0] == 415
    status, headers, _ = await call(gateway, token, "GET")
    assert (status, headers["Allow"]) == (405, "POST")
    for _ in range(MAX_REQUESTS_A_MINUTE):
        status, headers, _ = await call(gateway, token, json={"title": "Hi"})
    assert status == 429 and 0 < int(headers["Retry-After"]) <= 60


async def test_the_body_limit_holds_without_a_length_and_for_a_packed_body(gateway: GatewayServer, hooks: Hooks) -> None:
    token = hooks.live()
    sent = 0

    async def endless():
        nonlocal sent
        while sent < 50 * MAX_BODY_BYTES:
            sent += 65536
            yield b"x" * 65536

    assert (await call(gateway, token, data=b"x" * (MAX_BODY_BYTES + 1)))[0] == 413
    packed = gzip.compress(b"x" * (40 * MAX_BODY_BYTES))
    assert len(packed) < MAX_BODY_BYTES
    assert (await call(gateway, token, data=packed, headers={"Content-Encoding": "gzip"}))[0] == 413
    try:
        assert (await call(gateway, token, data=endless()))[0] == 413
    except aiohttp.ClientConnectionError:
        pass  # closed while we still sent
    assert not hooks.events


async def test_a_body_that_never_ends_is_let_go(gateway: GatewayServer, hooks: Hooks, monkeypatch: Any) -> None:
    monkeypatch.setattr(server_module, "_WORKFLOW_HOOK_BODY_SECONDS", 0.05)
    token = hooks.live()
    reader, writer = await asyncio.open_connection("127.0.0.1", gateway.port)
    writer.write(f"POST {HOOK_PATH}{token} HTTP/1.1\r\nHost: x\r\nContent-Length: 10\r\n\r\nhi".encode())
    assert b" 408 " in await asyncio.wait_for(reader.readline(), 5)
    writer.close()
    assert not hooks.events


async def test_wrong_addresses_do_not_lock_the_owner_out_and_are_slowed(
    gateway: GatewayServer, hooks: Hooks, monkeypatch: Any
) -> None:
    monkeypatch.setattr(server_module, "auth_peer_key", lambda remote: "203.0.113.9")
    gateway._auth_failures = AuthFailureLimiter(limit=3)
    gateway._hook_guesses = server_module._HookGuesses(AuthFailureLimiter(limit=3))
    token = hooks.live()
    paused = hooks.live(flow="wf-2")
    hooks.off("wf-2")
    for _ in range(10):  # a service that still calls a flow that is off is not guessing
        assert (await call(gateway, paused, data=b"hi"))[0] == 404
    assert (await call(gateway, token, data=b"hi"))[0] == 202
    for guess in ("b", "c"):
        assert (await call(gateway, guess * 43, data=b"hi"))[0] == 404
    status, headers, _ = await call(gateway, token, data=b"hi")
    assert status == 429 and int(headers["Retry-After"]) > 0

    async def owner(secret: str) -> int:
        async with aiohttp.ClientSession() as session:
            url = f"http://127.0.0.1:{gateway.port}/api/cron/health"
            return (await session.get(url, headers={"X-Flowly-Token": secret})).status

    assert await owner("edge-secret") not in (401, 429)
    # Nor do failed sign-ins from an address stop the services behind it.
    gateway._hook_guesses = server_module._HookGuesses()
    for _ in range(3):
        assert await owner("guess") == 401
    assert await owner("edge-secret") == 429
    assert (await call(gateway, token, data=b"hi"))[0] == 202


def test_guesses_are_remembered_in_a_bounded_number() -> None:
    guesses = server_module._HookGuesses()
    for n in range(guesses._MAX_REMEMBERED + 50):
        guesses.missed(f"203.0.{n % 250}.{n // 250}", f"guess-{n}")
    assert len(guesses._tried) == guesses._MAX_REMEMBERED


@pytest.mark.parametrize(("host", "url"), [
    ("127.0.0.1", "http://127.0.0.1:8"), ("0.0.0.0", "http://127.0.0.1:8"), ("::1", "http://[::1]:8"),
    ("192.168.1.5", "http://192.168.1.5:8"),
])
def test_the_local_address_is_one_this_computer_reaches(host: str, url: str) -> None:
    server = GatewayServer(host=host, port=8, auth_token="t", advertise_control=False)
    assert server.workflow_hook_url("tok") == f"{url}/hooks/workflows/tok"


# ── nothing in a log ────────────────────────────────────────────────


async def test_neither_the_token_nor_the_body_is_in_any_log(
    gateway: GatewayServer, hooks: Hooks, monkeypatch: Any
) -> None:
    """As ``flowly gateway --verbose`` logs: every library's line, with the values of a traceback's frames."""
    lines: list[str] = []
    sink = logger.add(lambda line: lines.append(str(line)), level=0, diagnose=True, backtrace=True)
    root, bridge = logging.getLogger(), LoguruBridge()
    before = root.level
    root.addHandler(bridge)
    root.setLevel(logging.DEBUG)
    try:
        token = hooks.live(declared("title"))
        where = f"http://127.0.0.1:{gateway.port}"
        good = {"title": "s3cr3t"}
        assert (await call(gateway, token, json=good))[0] == 202
        assert (await call(gateway, token, json={"x": "s3cr3t"}))[0] == 400
        assert (await call(gateway, token, data=b"s3cr3t\xff"))[0] == 415
        assert (await call(gateway, token, data=b"s3cr3t", headers={"Content-Encoding": "gzip"}))[0] == 400
        # Not read at all here: what is left of it is aiohttp's to deal with.
        assert (await call(gateway, WRONG, data=b"s3cr3t", headers={"Content-Encoding": "gzip"}))[0] == 404
        assert (await call(gateway, token, "GET"))[0] == 405
        hooks.service.answer = OSError(f"disk s3cr3t {token}")
        assert (await call(gateway, token, json=good))[0] == 503
        monkeypatch.setattr(hooks.source, "receive", lambda *a: (_ for _ in ()).throw(ValueError(token)))
        assert (await call(gateway, token, json=good))[0] == 400
        async with aiohttp.ClientSession() as session:
            for path in (f"/Hooks/Workflows/{token}", f"/hooks/w%6Frkflows/{token}", f"//hooks/workflows/{token}"):
                await session.post(where + path, json=good)
            await session.get(f"{where}/health")
    finally:
        root.removeHandler(bridge)
        root.setLevel(before)
        logger.remove(sink)
    said = "".join(lines)
    assert "/health" in said  # the access log is on, so its silence means something
    assert token not in said and "s3cr3t" not in said


# ── the Flowly server's call ────────────────────────────────────────


def hook_call(token: str, body: Any = '{"title": "Hi"}', **extra: Any) -> dict[str, Any]:
    return {"type": "rpc", "id": "h1", "method": "workflows.hook",
            "params": {"token": token, "body": body, "contentType": "application/json", "key": ""}, **extra}


async def through(channel: FlowlyServerChannel, socket: Any, frame: dict[str, Any]) -> dict[str, Any]:
    socket.sent.clear()
    await channel._handle_relay_message(socket, frame)
    await channel.wait_for_power_tasks()
    return socket.rpc("h1")


async def test_the_server_passes_a_request_on(hooks: Hooks) -> None:
    channel, socket, *_ = a_power_channel()
    channel.set_workflow_hooks(hooks.source)
    token = hooks.live(declared("title"))
    assert (await through(channel, socket, hook_call(token)))["result"] == {"ok": True}
    assert hooks.events[0]["values"]["fields"] == {"title": "Hi"}
    for params, code in (
        ({"token": WRONG}, "NOT_FOUND"), ({"token": WRONG, "body": "\ud800"}, "NOT_FOUND"), ({"body": "{}"}, "INVALID"),
        ({"body": "\ud800"}, "INVALID"), ({"body": {"title": "Hi"}}, "INVALID"),
        ({"body": "x" * (MAX_BODY_BYTES + 1)}, "INVALID"),
    ):
        frame = hook_call(token)
        frame["params"].update(params)
        assert (await through(channel, socket, frame))["error"]["code"] == code
    for _ in range(MAX_REQUESTS_A_MINUTE):
        answer = await through(channel, socket, hook_call(token))
    assert answer["error"]["code"] == "RATE_LIMITED" and answer["error"]["retryable"] is True


async def test_a_clients_session_cannot_make_the_servers_call(hooks: Hooks) -> None:
    token = hooks.live()
    for make in (a_power_channel, _enabled_channel):
        channel, socket, *_ = make()
        channel.set_workflow_hooks(hooks.source)
        for session in ("c-1", "srv-default-conv1"):
            await channel._handle_relay_message(socket, hook_call(token, sessionId=session))
            await channel.wait_for_power_tasks()
    assert not hooks.events
    assert {frame["error"]["code"] for frame in socket.sent} == {"FORBIDDEN"}


async def test_only_a_request_that_was_taken_keeps_a_cloud_machine_awake(hooks: Hooks) -> None:
    channel, socket, monitor, _ = a_power_channel()
    channel.set_workflow_hooks(hooks.source)
    token = hooks.live()
    touched: list[bool] = []
    monitor.touch = lambda: touched.append(True)
    await through(channel, socket, hook_call(WRONG))
    assert not touched
    await through(channel, socket, hook_call(token))
    assert touched == [True]


async def test_a_sleeping_machine_takes_no_request(hooks: Hooks) -> None:
    channel, socket, monitor, _ = a_power_channel()
    channel.set_workflow_hooks(hooks.source)
    assert (await monitor.sleep(10))["ok"] is True
    assert (await through(channel, socket, hook_call(hooks.live())))["error"]["code"] == "AGENT_SLEEPING"
    assert not hooks.events


def features(channel: FlowlyServerChannel) -> list[str]:
    return channel._relay_connection()[1]["additional_headers"]["X-Flowly-Agent-Features"].split(",")


def test_core_says_it_answers_the_call_only_where_flows_run(hooks: Hooks) -> None:
    channel = FlowlyServerChannel(server_config(), MessageBus())
    assert "workflow-hooks-v1" not in features(channel)
    channel.set_workflow_hooks(hooks.source)
    assert "workflow-hooks-v1" in features(channel)


async def test_the_public_address_is_there_while_the_server_has_the_route(hooks: Hooks) -> None:
    channel, socket, *_ = a_power_channel()
    channel.set_workflow_hooks(hooks.source)
    channel._on_connected(socket)
    assert channel.public_hook_url("tok") is None
    await channel._handle_relay_message(socket, {"type": "ready", "features": ["workflow-hooks-v1"]})
    assert channel.serves_public_hooks
    assert channel.public_hook_url("tok") == "https://cloud.example.test/v1/hooks/host-1/tok"
    channel._ws = None
    assert channel.public_hook_url("tok") is None
    channel._ws = socket
    channel._on_connected(socket)  # reconnected to a server without it
    await channel._handle_relay_message(socket, {"type": "ready", "features": "workflow-hooks-v1"})
    assert channel.public_hook_url("tok") is None


async def test_a_client_cannot_say_what_the_server_can_do(hooks: Hooks) -> None:
    channel, socket, *_ = a_power_channel()
    channel.set_workflow_hooks(hooks.source)
    await channel._handle_relay_message(
        socket, {"type": "ready", "sessionId": "c-1", "features": ["workflow-hooks-v1"]})
    assert channel.public_hook_url("tok") is None
