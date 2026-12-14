"""A channel adapter's ``send`` says when a message did not go out.

A workflow "Send" step awaits the adapter's own ``send`` and reads an
exception as "not delivered". Adapters used to log their failures and return,
so a failed send read as sent. These tests cover the shared
``ChannelSendError``, the Telegram, WhatsApp and email adapters (Slack,
Discord, Teams and iMessage are covered in their own test files), and the
outbound dispatcher, which must keep running when an adapter raises.

No network is touched: every transport is a fake.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from flowly.bus.events import OutboundMessage
from flowly.bus.queue import MessageBus
from flowly.channels.base import ChannelSendError
from flowly.channels.email import EmailChannel
from flowly.channels.manager import ChannelManager
from flowly.channels.telegram import TelegramChannel
from flowly.channels.whatsapp import WhatsAppChannel
from flowly.config.schema import TelegramConfig, WhatsAppConfig


def _out(channel: str, chat_id: str, content: str = "hello", media: list[str] | None = None) -> OutboundMessage:
    return OutboundMessage(channel=channel, chat_id=chat_id, content=content, media=media or [])


# ── the shared error ─────────────────────────────────────────────────


def test_channel_send_error_names_the_channel_in_plain_words() -> None:
    error = ChannelSendError("Telegram", "it is not running")
    assert isinstance(error, RuntimeError)
    assert str(error) == "Telegram did not send the message: it is not running"
    assert error.channel == "Telegram"
    assert error.partial is False


def test_channel_send_error_says_when_part_was_sent() -> None:
    error = ChannelSendError("Slack", "the second part failed", partial=True)
    assert str(error) == "Slack sent only part of the message: the second part failed"
    assert error.partial is True


# ── Telegram ─────────────────────────────────────────────────────────


class FakeTelegramBot:
    """Records every call; each method fails when told to."""

    def __init__(
        self,
        *,
        fail_html: bool = False,
        fail_plain: bool = False,
        fail_photo: bool = False,
        fail_group: bool = False,
        fail_document: bool = False,
        fail_after_messages: int | None = None,
    ) -> None:
        self.fail_html = fail_html
        self.fail_plain = fail_plain
        self.fail_photo = fail_photo
        self.fail_group = fail_group
        self.fail_document = fail_document
        self.fail_after_messages = fail_after_messages
        self.messages: list[dict] = []
        self.photos: list[dict] = []
        self.groups: list[dict] = []
        self.documents: list[str] = []

    async def send_message(self, **kwargs) -> None:
        if self.fail_after_messages is not None and len(self.messages) >= self.fail_after_messages:
            raise RuntimeError("Forbidden: bot was blocked by the user")
        if kwargs.get("parse_mode") == "HTML" and self.fail_html:
            raise RuntimeError("Can't parse entities")
        if kwargs.get("parse_mode") is None and self.fail_plain:
            raise RuntimeError("Chat not found")
        self.messages.append(kwargs)

    async def send_photo(self, **kwargs) -> None:
        if self.fail_photo:
            raise RuntimeError("PHOTO_INVALID_DIMENSIONS")
        self.photos.append(kwargs)

    async def send_media_group(self, **kwargs) -> None:
        if self.fail_group:
            raise RuntimeError("Bad Request: group send failed")
        self.groups.append(kwargs)

    async def send_document(self, **kwargs) -> None:
        if self.fail_document:
            raise RuntimeError("Request Entity Too Large")
        self.documents.append(kwargs["document"].filename)


def _telegram(bot: FakeTelegramBot | None) -> TelegramChannel:
    channel = TelegramChannel(TelegramConfig(enabled=True), MessageBus())
    channel._app = SimpleNamespace(bot=bot) if bot is not None else None
    return channel


def _image(tmp_path: Path, name: str = "chart.png") -> str:
    path = tmp_path / name
    path.write_bytes(b"\x89PNG\r\n\x1a\n")
    return str(path)


@pytest.mark.asyncio
async def test_telegram_not_running_raises() -> None:
    with pytest.raises(ChannelSendError, match="Telegram did not send the message"):
        await _telegram(None).send(_out("telegram", "123"))


@pytest.mark.asyncio
async def test_telegram_bad_chat_id_raises() -> None:
    bot = FakeTelegramBot()
    with pytest.raises(ChannelSendError, match="not-a-chat"):
        await _telegram(bot).send(_out("telegram", "not-a-chat"))
    assert bot.messages == []


@pytest.mark.asyncio
async def test_telegram_text_failure_after_plain_fallback_raises() -> None:
    bot = FakeTelegramBot(fail_html=True, fail_plain=True)
    with pytest.raises(ChannelSendError) as caught:
        await _telegram(bot).send(_out("telegram", "123"))
    assert caught.value.partial is False


@pytest.mark.asyncio
async def test_telegram_plain_text_fallback_success_does_not_raise() -> None:
    bot = FakeTelegramBot(fail_html=True)
    await _telegram(bot).send(_out("telegram", "123", "hello **world**"))
    assert [m["text"] for m in bot.messages] == ["hello **world**"]


@pytest.mark.asyncio
async def test_telegram_later_chunk_failing_raises_partial() -> None:
    bot = FakeTelegramBot(fail_after_messages=1)
    long_content = "\n".join(f"line {i} " + "x" * 40 for i in range(200))
    with pytest.raises(ChannelSendError) as caught:
        await _telegram(bot).send(_out("telegram", "123", long_content))
    assert caught.value.partial is True
    assert "only part" in str(caught.value)
    assert len(bot.messages) == 1


@pytest.mark.asyncio
async def test_telegram_empty_message_is_a_silent_no_op() -> None:
    bot = FakeTelegramBot(fail_html=True, fail_plain=True)
    await _telegram(bot).send(_out("telegram", "123", "   "))
    await _telegram(None).send(_out("telegram", "123", ""))
    assert bot.messages == []


@pytest.mark.asyncio
async def test_telegram_photo_falls_back_to_document_without_raising(tmp_path) -> None:
    bot = FakeTelegramBot(fail_photo=True)
    await _telegram(bot).send(_out("telegram", "123", "look", [_image(tmp_path)]))
    assert bot.documents == ["chart.png"]


@pytest.mark.asyncio
async def test_telegram_photo_and_document_fallback_failing_raises(tmp_path) -> None:
    bot = FakeTelegramBot(fail_photo=True, fail_document=True)
    with pytest.raises(ChannelSendError, match="chart.png"):
        await _telegram(bot).send(_out("telegram", "123", "look", [_image(tmp_path)]))


@pytest.mark.asyncio
async def test_telegram_media_group_falls_back_to_documents_without_raising(tmp_path) -> None:
    bot = FakeTelegramBot(fail_group=True)
    media = [_image(tmp_path, "a.png"), _image(tmp_path, "b.png")]
    await _telegram(bot).send(_out("telegram", "123", "two", media))
    assert bot.documents == ["a.png", "b.png"]


@pytest.mark.asyncio
async def test_telegram_media_group_fallback_failing_raises(tmp_path) -> None:
    bot = FakeTelegramBot(fail_group=True, fail_document=True)
    media = [_image(tmp_path, "a.png"), _image(tmp_path, "b.png")]
    with pytest.raises(ChannelSendError) as caught:
        await _telegram(bot).send(_out("telegram", "123", "two", media))
    assert caught.value.partial is False


@pytest.mark.asyncio
async def test_telegram_document_failing_after_text_raises_partial(tmp_path) -> None:
    bot = FakeTelegramBot(fail_document=True)
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF")
    with pytest.raises(ChannelSendError) as caught:
        await _telegram(bot).send(_out("telegram", "123", "the report", [str(report)]))
    assert caught.value.partial is True
    assert "report.pdf" in str(caught.value)
    assert [m["text"] for m in bot.messages] == ["the report"]


@pytest.mark.asyncio
async def test_telegram_text_and_files_sent_does_not_raise(tmp_path) -> None:
    bot = FakeTelegramBot()
    report = tmp_path / "report.pdf"
    report.write_bytes(b"%PDF")
    await _telegram(bot).send(_out("telegram", "123", "both", [_image(tmp_path), str(report)]))
    assert len(bot.photos) == 1
    assert bot.documents == ["report.pdf"]


# ── WhatsApp ─────────────────────────────────────────────────────────


class FakeBridgeSocket:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        if self.fail:
            raise ConnectionError("bridge closed the connection")
        self.sent.append(json.loads(raw))


def _whatsapp(socket: FakeBridgeSocket | None) -> WhatsAppChannel:
    channel = WhatsAppChannel(WhatsAppConfig(enabled=True), MessageBus())
    channel._ws = socket
    channel._connected = socket is not None
    return channel


@pytest.mark.asyncio
async def test_whatsapp_not_connected_raises() -> None:
    with pytest.raises(ChannelSendError, match="WhatsApp did not send the message"):
        await _whatsapp(None).send(_out("whatsapp", "905551112233@s.whatsapp.net"))


@pytest.mark.asyncio
async def test_whatsapp_bridge_error_raises() -> None:
    with pytest.raises(ChannelSendError) as caught:
        await _whatsapp(FakeBridgeSocket(fail=True)).send(_out("whatsapp", "905551112233@s.whatsapp.net"))
    assert isinstance(caught.value.__cause__, ConnectionError)


@pytest.mark.asyncio
async def test_whatsapp_sent_message_does_not_raise() -> None:
    socket = FakeBridgeSocket()
    await _whatsapp(socket).send(_out("whatsapp", "905551112233@s.whatsapp.net", "hi"))
    assert socket.sent == [{"type": "send", "to": "905551112233@s.whatsapp.net", "text": "hi"}]


@pytest.mark.asyncio
async def test_whatsapp_empty_message_does_not_raise() -> None:
    await _whatsapp(FakeBridgeSocket()).send(_out("whatsapp", "905551112233@s.whatsapp.net", ""))


# ── Email (Gmail) ────────────────────────────────────────────────────


def _email(monkeypatch, handler, *, token: str | None = "token") -> EmailChannel:
    monkeypatch.setattr(
        "flowly.channels.email.gmail_auth.get_valid_access_token",
        lambda: (token, "me@example.test" if token else None),
    )
    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        return real_client(transport=httpx.MockTransport(handler))

    monkeypatch.setattr("flowly.channels.email.httpx.AsyncClient", client)
    return EmailChannel(SimpleNamespace(poll_interval_seconds=30, allow_from=[]), MessageBus())


@pytest.mark.asyncio
async def test_email_without_gmail_token_raises(monkeypatch) -> None:
    channel = _email(monkeypatch, lambda request: httpx.Response(200), token=None)
    with pytest.raises(ChannelSendError, match="Email did not send the message"):
        await channel.send(_out("email", "you@example.test"))


@pytest.mark.asyncio
async def test_email_rejected_by_gmail_raises(monkeypatch) -> None:
    channel = _email(monkeypatch, lambda request: httpx.Response(400, text="Invalid To header"))
    with pytest.raises(ChannelSendError, match="400"):
        await channel.send(_out("email", "not an address"))


@pytest.mark.asyncio
async def test_email_transport_error_raises(monkeypatch) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("offline", request=request)

    channel = _email(monkeypatch, handler)
    with pytest.raises(ChannelSendError) as caught:
        await channel.send(_out("email", "you@example.test"))
    assert isinstance(caught.value.__cause__, httpx.ConnectError)


@pytest.mark.asyncio
async def test_email_sent_does_not_raise(monkeypatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "m1"})

    channel = _email(monkeypatch, handler)
    await channel.send(_out("email", "you@example.test"))
    assert len(seen) == 1


# ── the outbound dispatcher ──────────────────────────────────────────


@pytest.mark.asyncio
async def test_channel_manager_keeps_dispatching_after_an_adapter_raises() -> None:
    bus = MessageBus()
    delivered: list[str] = []
    second = asyncio.Event()

    class Flaky:
        async def send(self, message: OutboundMessage) -> None:
            if message.content == "first":
                raise ChannelSendError("Slack", "it is not running")
            delivered.append(message.content)
            second.set()

    manager = object.__new__(ChannelManager)
    manager.bus, manager.channels = bus, {"slack": Flaky()}
    dispatch = asyncio.create_task(manager._dispatch_outbound())
    try:
        await bus.publish_outbound(_out("slack", "C1", "first"))
        await bus.publish_outbound(_out("slack", "C1", "second"))
        await asyncio.wait_for(second.wait(), 3)
    finally:
        dispatch.cancel()
        await dispatch
    assert delivered == ["second"]
