"""A person's message in a named agent's chat reaches every other open view of it.

Two apps with the same named agent's chat open, both through the Flowly server
or the relay (a home that keeps no chats on the server reads them from here,
server A11), or both on this gateway: each hears the agent's reply, because
both are bound to the conversation. The person's own words went only to the
app that sent them, so the other app showed the reply under no question until
it read the history again (Windows Desktop, 2026-12-05). They are now told to
the other views as the run's ``user`` state, in the shape the main agent's
chat already has (``GatewayServer._tell_other_views``); the sender, which
shows its message already, is never told it, and a resend is told once.
"""

from __future__ import annotations

import json
from unittest.mock import AsyncMock

import pytest

import flowly.profile as profiles
from flowly.bus.queue import MessageBus
from flowly.channels.web import WebChannel
from flowly.config.schema import WebChannelConfig
from flowly.gateway.server import GatewayServer
from flowly.profile_host import ProfileHost

HOME = "desktop:profile-home"


@pytest.fixture
def profile_roots(tmp_path, monkeypatch: pytest.MonkeyPatch):
    default = tmp_path / ".flowly"
    root = default / "profiles"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", root)
    default.mkdir(parents=True)
    (default / "workspace").mkdir()
    return default, root


class _Socket:
    closed = False

    def __init__(self) -> None:
        self.messages: list[dict] = []

    async def send(self, payload: str) -> None:
        self.messages.append(json.loads(payload))

    async def send_json(self, frame: dict) -> None:
        self.messages.append(frame)


def _told(frames: list[dict]) -> list[tuple[str, dict]]:
    """(relay session, profile envelope) of each person's message told."""
    return [(frame.get("sessionId", ""), frame["data"]) for frame in frames
            if frame.get("event") == "profile.event"
            and frame["data"].get("type") == "chat" and frame["data"]["data"].get("state") == "user"]


def _relay(host: ProfileHost) -> tuple[WebChannel, list[dict]]:
    channel = WebChannel(config=WebChannelConfig(enabled=True), bus=MessageBus())
    forwarded: list[dict] = []

    async def capture(payload: str) -> None:
        forwarded.append(json.loads(payload))

    channel._send_or_queue = capture  # type: ignore[method-assign]
    channel.set_profile_host(host)
    return channel, forwarded


async def _relay_send(channel: WebChannel, session_id: str, inner: dict) -> _Socket:
    socket = _Socket()
    await channel._handle_rpc(socket, {
        "type": "rpc", "id": "rpc-1", "method": "profiles.rpc", "sessionId": session_id,
        "params": {"name": "writer", "method": "chat.send", "params": inner},
    })
    return socket


@pytest.mark.asyncio
async def test_relay_tells_another_view_of_the_agents_chat_the_persons_message(profile_roots) -> None:
    profiles.create_profile("writer", local_runtime=True)
    host = ProfileHost()
    host.dispatch = AsyncMock(return_value={"runId": "m1", "status": "accepted", "replayed": False})  # type: ignore[method-assign]
    channel, forwarded = _relay(host)
    channel._bind_profile_conversation("writer", HOME, "desktop")  # Desktop has the chat open
    channel._bind_profile_conversation("writer", "ios:other", "elsewhere")  # another of its chats

    phone = await _relay_send(channel, "phone", {"sessionKey": HOME, "idempotencyKey": "m1", "message": "plan my week"})

    assert phone.messages[0]["result"]["runId"] == "m1"
    told = _told(forwarded)
    assert [session for session, _ in told] == ["desktop"]
    envelope = told[0][1]
    assert envelope["hostId"] == host.host_id
    assert envelope["profile"] == "writer"
    assert envelope["botId"] == profiles.ensure_profile_bot_id("writer").bot_id
    assert envelope["data"] == {
        "state": "user", "runId": "m1", "sessionKey": HOME,
        "message": {"role": "user", "content": [{"type": "text", "text": "plan my week"}]},
    }


@pytest.mark.asyncio
async def test_relay_tells_a_resent_message_once_and_never_an_empty_one(profile_roots) -> None:
    profiles.create_profile("writer", local_runtime=True)
    host = ProfileHost()
    host.dispatch = AsyncMock(return_value={"runId": "m1", "status": "accepted", "replayed": True})  # type: ignore[method-assign]
    channel, forwarded = _relay(host)
    channel._bind_profile_conversation("writer", HOME, "desktop")

    await _relay_send(channel, "phone", {"sessionKey": HOME, "idempotencyKey": "m1", "message": "plan my week"})
    assert _told(forwarded) == []

    host.dispatch = AsyncMock(return_value={"runId": "m2", "status": "accepted", "replayed": False})  # type: ignore[method-assign]
    await _relay_send(channel, "phone", {"sessionKey": HOME, "idempotencyKey": "m2", "message": "  ",
                                         "attachments": [{"type": "image", "content": "aGk="}]})
    assert _told(forwarded) == []


@pytest.mark.asyncio
async def test_gateway_tells_another_client_of_the_agents_chat_the_persons_message(profile_roots) -> None:
    profiles.create_profile("writer", local_runtime=True)
    host = ProfileHost()
    host.dispatch = AsyncMock(return_value={"runId": "m1", "status": "accepted", "replayed": False})  # type: ignore[method-assign]
    server = GatewayServer()
    server._profile_host = host
    phone, desktop, elsewhere = _Socket(), _Socket(), _Socket()
    server._ws_clients.update({"phone": phone, "desktop": desktop, "elsewhere": elsewhere})
    read = {"name": "writer", "method": "chat.history", "params": {"sessionKey": HOME}}
    server._bind_profile_client_request("desktop", "profiles.rpc", read)
    server._bind_profile_client_request("elsewhere", "profiles.rpc",
                                        {**read, "params": {"sessionKey": "ios:other"}})

    await server._handle_profile_host_rpc(phone, "phone", "rpc-1", "profiles.rpc", {
        "name": "writer", "method": "chat.send",
        "params": {"sessionKey": HOME, "idempotencyKey": "m1", "message": "plan my week"},
    })

    assert _told(desktop.messages) and _told(desktop.messages)[0][1]["data"]["runId"] == "m1"
    assert _told(phone.messages) == []
    assert _told(elsewhere.messages) == []


@pytest.mark.asyncio
async def test_telling_the_other_views_never_fails_the_message(profile_roots) -> None:
    profiles.create_profile("writer", local_runtime=True)
    host = ProfileHost()
    host.dispatch = AsyncMock(return_value={"runId": "m1", "status": "accepted", "replayed": False})  # type: ignore[method-assign]

    def broken(*_args, **_kwargs):
        raise RuntimeError("no envelope")

    host.person_message_envelope = broken  # type: ignore[method-assign]
    channel, forwarded = _relay(host)
    channel._bind_profile_conversation("writer", HOME, "desktop")
    phone = await _relay_send(channel, "phone", {"sessionKey": HOME, "idempotencyKey": "m1", "message": "plan my week"})
    assert phone.messages == [{"type": "rpc", "id": "rpc-1", "sessionId": "phone",
                               "result": {"runId": "m1", "status": "accepted", "replayed": False}}]
    assert _told(forwarded) == []

    server = GatewayServer()
    server._profile_host = host
    sender = _Socket()
    server._ws_clients["phone"] = sender
    await server._handle_profile_host_rpc(sender, "phone", "rpc-2", "profiles.rpc", {
        "name": "writer", "method": "chat.send",
        "params": {"sessionKey": HOME, "idempotencyKey": "m1", "message": "plan my week"},
    })
    assert any(frame.get("id") == "rpc-2" and "result" in frame for frame in sender.messages)
