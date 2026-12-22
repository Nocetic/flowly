"""A message in a connected channel starts a workflow.

The adapters are the real ones: each test feeds one what its platform sends
and reads what the workflows are offered, so a change in how an adapter labels
a speaker shows here.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from loguru import logger

from flowly.bus.queue import MessageBus
from flowly.channels.base import BaseChannel
from flowly.channels.discord import DiscordChannel
from flowly.channels.imessage import IMessageChannel
from flowly.channels.slack import SlackChannel
from flowly.channels.telegram import TelegramChannel
from flowly.channels.whatsapp import WhatsAppChannel
from flowly.config.schema import (
    DiscordConfig,
    IMessageConfig,
    SlackConfig,
    TelegramConfig,
    WhatsAppConfig,
)
from flowly.gateway.server import GatewayServer
from flowly.live_voice.authority import (
    RequestOwner,
    current_request_owner,
    request_owner_scope,
    sign_profile_hop,
)
from flowly.workflows.models import MAX_OUTPUT_CHARS
from flowly.workflows.sources.base import Source, Watched
from flowly.workflows.sources.message import MessageSource


def a_bus() -> tuple[MessageBus, list[dict[str, Any]]]:
    bus = MessageBus()
    offered: list[dict[str, Any]] = []
    bus.set_message_offer(offered.append)
    return bus, offered


async def settle() -> None:
    for _ in range(10):
        await asyncio.sleep(0)


class PlainChannel(BaseChannel):
    name = "telegram"

    async def start(self) -> None: ...

    async def stop(self) -> None: ...

    async def send(self, msg: Any) -> None: ...


def a_channel(bus: Any, name: str = "telegram", allow_from: list[str] | None = None) -> PlainChannel:
    channel = PlainChannel(SimpleNamespace(allow_from=allow_from or []), bus)
    channel.name = name
    return channel


# ── the real adapters ───────────────────────────────────────────────


def a_discord(bus: Any) -> DiscordChannel:
    channel = DiscordChannel(DiscordConfig(enabled=True, token="t", group_policy="mention"), bus)
    channel._bot_user_id = "BOT1"
    channel._start_typing = AsyncMock()  # type: ignore[method-assign]
    return channel


def discord_message(content: str, **extra: Any) -> dict[str, Any]:
    return {"id": "900", "channel_id": "C7", "content": content,
            "author": {"id": "55", "username": "ayse", "global_name": "Ayşe K"}, **extra}


async def test_discord_takes_the_speaker_out_of_the_text() -> None:
    bus, offered = a_bus()
    mention = {"mentions": [{"id": "BOT1", "username": "flowly"}], "guild_id": "G1"}
    await a_discord(bus)._handle_message_create(discord_message("<@BOT1> the invoice is late", **mention))
    await settle()
    assert (await bus.consume_inbound()).content.startswith("[Ayşe K]: ")  # the agent still sees who spoke
    assert offered == [{"channel": "discord", "id": "900", "text": "the invoice is late", "sender": "Ayşe K",
                        "sender_id": "55", "chat_id": "C7", "group": True}]


async def test_discord_direct_and_observed_messages() -> None:
    bus, offered = a_bus()
    channel = a_discord(bus)
    await channel._handle_message_create(discord_message("[Ayşe K]: is what I typed"))
    await channel._handle_message_create(discord_message("[Ayşe K]: typed in a server", guild_id="G1"))
    await settle()
    # Neither was labelled by the adapter, so what looks like a label is the sender's own words.
    assert [m["text"] for m in offered] == ["[Ayşe K]: is what I typed", "[Ayşe K]: typed in a server"]
    assert [m["group"] for m in offered] == [False, True]
    assert [m["id"] for m in offered] == ["900", "900"]


def a_slack(bus: Any) -> tuple[SlackChannel, AsyncMock, Any]:
    channel = SlackChannel(SlackConfig(enabled=True, bot_token="xoxb", app_token="xapp"), bus)
    channel._bot_user_id = "UBOT"
    web = AsyncMock()
    web.users_info = AsyncMock(return_value={"user": {"profile": {"display_name": "Mert"}}})
    web.conversations_info = AsyncMock(return_value={"channel": {"name": "genel"}})
    web.conversations_members = AsyncMock(return_value={"members": []})
    channel._web_client = web
    client = SimpleNamespace(send_socket_mode_response=AsyncMock())

    async def feed(text: str, ts: str, channel_type: str = "channel") -> None:
        event = {"type": "message", "user": "U1", "channel": "C1", "text": text, "ts": ts,
                 "channel_type": channel_type}
        await channel._on_socket_request(client, SimpleNamespace(
            type="events_api", envelope_id="e", payload={"event": event}))

    return channel, web, feed


async def test_slack_names_the_sender_and_the_channel() -> None:
    bus, offered = a_bus()
    _channel, _web, feed = a_slack(bus)
    await feed("<@UBOT> deploy is done", "100.1", "channel")
    await feed("only listening", "100.2", "channel")
    await feed("hello", "100.3", "im")
    await settle()
    assert offered == [
        {"channel": "slack", "id": "100.1", "text": "deploy is done", "sender": "Mert", "sender_id": "U1",
         "chat": "genel", "chat_id": "C1", "group": True},
        {"channel": "slack", "id": "100.2", "text": "only listening", "sender": "Mert", "sender_id": "U1",
         "chat": "genel", "chat_id": "C1", "group": True},
        {"channel": "slack", "id": "100.3", "text": "hello", "sender": "Mert", "sender_id": "U1",
         "chat_id": "C1", "group": False},
    ]


async def test_a_busy_slack_channel_is_looked_up_once() -> None:
    bus, offered = a_bus()
    _channel, web, feed = a_slack(bus)
    gate = asyncio.Event()

    async def info(channel: str) -> dict[str, Any]:
        await gate.wait()
        return {"channel": {"name": "genel"}}

    web.conversations_info = AsyncMock(side_effect=info)
    together = [asyncio.create_task(feed(f"line {n}", f"200.{n}")) for n in range(5)]
    await settle()
    gate.set()
    await asyncio.gather(*together)
    await feed("one more", "201.1")
    await feed("<@UBOT> and an answered one", "201.2")
    await settle()
    assert [m["chat"] for m in offered] == ["genel"] * 7
    assert web.conversations_info.await_count == 1
    assert web.conversations_members.await_count == 1  # who is there is only for an answer


@pytest.mark.parametrize("hangs", [False, True])
async def test_a_slack_channel_without_a_name_still_passes_its_messages(
    hangs: bool, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("flowly.channels.slack.CHANNEL_NAME_SECONDS", 0.02)
    bus, offered = a_bus()
    _channel, web, feed = a_slack(bus)

    async def info(channel: str) -> dict[str, Any]:
        if hangs:
            await asyncio.Event().wait()
        raise RuntimeError("missing_scope")

    web.conversations_info = AsyncMock(side_effect=info)
    for n in range(3):
        await feed(f"line {n}", f"200.{n}")
    await settle()
    assert [m["text"] for m in offered] == ["line 0", "line 1", "line 2"]
    assert all("chat" not in m for m in offered)
    assert web.conversations_info.await_count == 1


async def test_telegram_splits_the_id_from_the_user_name() -> None:
    bus, offered = a_bus()
    channel = TelegramChannel(TelegramConfig(enabled=True, token="t", dm_policy="open"), bus)
    channel._start_typing_loop = AsyncMock()  # type: ignore[method-assign]
    message = MagicMock(message_id=12, chat_id=-100, text="new order", caption=None, photo=None, voice=None,
                        audio=None, document=None)
    message.chat.type, message.chat.title = "supergroup", "Orders"
    user = SimpleNamespace(id=42, username="hakan", first_name="Hakan", last_name=None)
    await channel._on_message(SimpleNamespace(message=message, effective_user=user), MagicMock())
    await settle()
    assert offered == [{"channel": "telegram", "id": "12", "text": "new order", "sender": "Hakan",
                        "sender_id": "42", "username": "hakan", "chat": "Orders", "chat_id": "-100",
                        "group": True}]


async def from_whatsapp(**data: Any) -> tuple[MessageBus, list[dict[str, Any]]]:
    bus, offered = a_bus()
    await WhatsAppChannel(WhatsAppConfig(enabled=True), bus)._handle_bridge_message(json.dumps(
        {"type": "message", "id": "W1", "content": "hi", "timestamp": 1, **data}))
    await settle()
    return bus, offered


async def test_whatsapp_says_who_wrote_in_a_group() -> None:
    bus, offered = await from_whatsapp(sender="120363@g.us", isGroup=True,
                                       participant="905551112233:7@s.whatsapp.net", pushName="Ayşe")
    assert offered == [{"channel": "whatsapp", "id": "W1", "text": "hi", "sender": "Ayşe",
                        "sender_id": "905551112233", "chat_id": "120363@g.us", "group": True}]
    # Who may write and which session it is go by the group, as before.
    inbound = await bus.consume_inbound()
    assert (inbound.sender_id, inbound.chat_id) == ("120363", "120363@g.us")


async def test_whatsapp_direct_chat_has_a_name_when_the_bridge_gives_one() -> None:
    direct = {"sender": "905551112233@s.whatsapp.net", "isGroup": False}
    _bus, named = await from_whatsapp(**direct, pushName="Ayşe")
    _bus, unnamed = await from_whatsapp(**direct)
    assert [(m[0]["sender"], m[0]["sender_id"]) for m in (named, unnamed)] == [
        ("Ayşe", "905551112233"), ("905551112233", "905551112233")]


@pytest.mark.parametrize("extra", [{}, {"participant": None, "pushName": ""}, {"participant": 5, "pushName": ["x"]}])
async def test_whatsapp_with_an_old_bridge_leaves_the_writer_out(extra: dict[str, Any]) -> None:
    _bus, offered = await from_whatsapp(sender="120363@g.us", isGroup=True, **extra)
    assert offered == [{"channel": "whatsapp", "id": "W1", "text": "hi", "chat_id": "120363@g.us", "group": True}]


async def test_a_whatsapp_id_that_is_no_number_is_not_shown_as_a_name() -> None:
    _bus, offered = await from_whatsapp(sender="120363@g.us", isGroup=True, participant="777888999000@lid")
    assert offered[0]["sender_id"] == "777888999000" and "sender" not in offered[0]


async def test_imessage_takes_the_speaker_out_of_a_group_message() -> None:
    bus, offered = a_bus()
    config = IMessageConfig(enabled=True, dm_policy="open", group_policy="open")
    channel = IMessageChannel(config, bus)
    await channel._on_bb_event({"type": "new-message", "data": {
        "guid": "G-1", "text": "dinner at 8", "handle": {"address": "+905551112233"},
        "chats": [{"guid": "iMessage;+;chat9", "chatIdentifier": "chat9", "displayName": "Family", "style": 43}]}})
    await settle()
    assert (await bus.consume_inbound()).content == "[from: +905551112233] dinner at 8"
    assert offered == [{"channel": "imessage", "id": "G-1", "text": "dinner at 8", "sender": "+905551112233",
                        "sender_id": "+905551112233", "chat": "Family", "chat_id": "chat9", "group": True}]


async def test_no_adapter_logs_what_was_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flowly.providers.transcription.GroqTranscriptionProvider.transcribe",
                        AsyncMock(return_value="secret words"))
    lines: list[str] = []
    sink = logger.add(lines.append, level=0)
    try:
        bus, offered = a_bus()
        _channel, _web, feed = a_slack(bus)
        await feed("secret words", "300.1")
        telegram = TelegramChannel(TelegramConfig(enabled=True, token="t", dm_policy="open"), bus, groq_api_key="k")
        telegram._start_typing_loop = AsyncMock()  # type: ignore[method-assign]
        telegram._app = MagicMock()
        telegram._app.bot.get_file = AsyncMock(return_value=MagicMock(download_to_drive=AsyncMock()))
        message = MagicMock(message_id=1, chat_id=7, text="secret words", caption=None, photo=None, audio=None,
                            document=None, voice=SimpleNamespace(file_id="voice-file", mime_type="audio/ogg"))
        message.chat.type = "private"
        user = SimpleNamespace(id=42, username=None, first_name="Hakan", last_name=None)
        await telegram._on_message(SimpleNamespace(message=message, effective_user=user), MagicMock())
        await WhatsAppChannel(WhatsAppConfig(enabled=True), bus)._handle_bridge_message('{"content": "secret words"')
        await settle()
    finally:
        logger.remove(sink)
    assert [m["text"] for m in offered] == ["secret words", "secret words\n[transcription: secret words]"]
    assert any("Transcribed" in line for line in lines) and any("Invalid JSON" in line for line in lines)
    assert "secret" not in "".join(lines)


# ── what is offered, and what is not ────────────────────────────────


async def test_commands_strangers_and_app_chats_are_not_offered() -> None:
    bus, offered = a_bus()
    channel = a_channel(bus, allow_from=["1"])
    await channel._handle_message("1", "c", "Start fresh", metadata={"is_command": True})
    await channel._handle_message("1", "c", "/status")
    await channel._handle_message("2", "c", "let me in")
    await a_channel(bus, "web")._handle_message("1", "c", "from the app")
    await a_channel(bus, "email")._handle_message("1", "c", "a mail")
    await a_channel(bus, "discord")._handle_message(
        "1", "c", "[Ayşe]: /status", metadata={"guild_id": "G", "sender_name": "Ayşe"})
    await settle()
    assert offered == []
    assert bus.inbound_size == 5  # the agent got all but the stranger's


async def test_a_saved_files_path_and_stand_in_words_are_not_the_message() -> None:
    bus, offered = a_bus()
    channel = a_channel(bus)
    path = "/Users/someone/.flowly/media/AgAC.jpg"
    await channel._handle_message("1", "c", f"the receipt\n[image: {path}]", media=[path])
    await channel._handle_message("1", "c", f"[image: {path}]", media=[path])
    await channel._handle_message("1", "c", "[empty message]")
    await settle()
    assert [m["text"] for m in offered] == ["the receipt", "", ""]
    assert path not in json.dumps(offered)


async def test_long_texts_and_names_are_bounded() -> None:
    bus, offered = a_bus()
    await a_channel(bus)._handle_message("1", "c", "x" * (MAX_OUTPUT_CHARS + 5),
                                         metadata={"first_name": "A\nB " + "n" * 500})
    await settle()
    assert len(offered[0]["text"]) == MAX_OUTPUT_CHARS
    assert offered[0]["sender"].startswith("A B n") and len(offered[0]["sender"]) <= 200


# ── the agent's own message comes first ─────────────────────────────


async def test_without_a_listener_nothing_changes() -> None:
    bus = MessageBus()
    await a_channel(bus)._handle_message("1", "c", "hello")
    assert (await bus.consume_inbound()).content == "hello"
    assert len(asyncio.all_tasks()) == 1


async def test_a_failing_listener_does_not_touch_the_message_or_the_next_offer() -> None:
    bus = MessageBus()
    seen: list[str] = []

    async def listener(message: dict[str, Any]) -> None:
        seen.append(message["text"])
        raise RuntimeError(f"could not take {message['text']}")

    bus.set_message_offer(listener)
    lines: list[str] = []
    sink = logger.add(lines.append, level=0, backtrace=True, diagnose=True)
    try:
        for text in ("secret one", "secret two"):
            await a_channel(bus)._handle_message("1", "c", text)
        await settle()
    finally:
        logger.remove(sink)
    assert [(await bus.consume_inbound()).content for _ in range(2)] == ["secret one", "secret two"]
    assert seen == ["secret one", "secret two"]
    assert lines and "secret" not in "".join(lines)


async def test_metadata_nobody_expected_does_not_touch_the_message() -> None:
    bus, offered = a_bus()
    await a_channel(bus, "slack")._handle_message("1", "c", "hello", metadata={"slack": "not an object"})
    await settle()
    assert (await bus.consume_inbound()).content == "hello"
    assert offered == []


async def test_a_slow_listener_delays_the_agent_only_a_little_and_keeps_the_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("flowly.bus.queue.ASK_SECONDS", 0.05)
    bus = MessageBus()
    gate = asyncio.Event()
    seen: list[str] = []

    async def listener(message: dict[str, Any]) -> None:
        await gate.wait()
        seen.append(message["text"])

    bus.set_message_offer(listener)
    channel = a_channel(bus)
    for text in ("one", "two", "three"):
        await asyncio.wait_for(channel._handle_message("1", "c", text), 0.5)
    assert bus.inbound_size == 3 and seen == []
    gate.set()
    await settle()
    assert seen == ["one", "two", "three"]


async def test_a_listener_that_never_answers_does_not_pile_up_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flowly.bus.queue.MAX_WAITING_OFFERS", 2)
    monkeypatch.setattr("flowly.bus.queue.OFFER_SECONDS", 0.05)
    monkeypatch.setattr("flowly.bus.queue.ASK_SECONDS", 0.01)
    bus = MessageBus()
    seen: list[str] = []

    async def listener(message: dict[str, Any]) -> None:
        seen.append(message["text"])
        if message["text"] == "0":
            await asyncio.Event().wait()

    bus.set_message_offer(listener)
    # Arriving together, as on a busy channel: the ones past the limit are not kept.
    await asyncio.gather(*(a_channel(bus)._handle_message("1", "c", str(number)) for number in range(6)))
    assert bus.inbound_size == 6
    await asyncio.sleep(0.15)
    assert seen == ["0", "1"]  # the two the limit keeps; the four after them were let go


async def test_a_message_a_flow_took_never_reaches_the_agent() -> None:
    bus = MessageBus()
    bus.set_message_offer(lambda message: message["text"] == "özet")
    channel = a_channel(bus)
    await channel._handle_message("1", "c", "özet")
    await channel._handle_message("1", "c", "hello")
    assert bus.inbound_size == 1
    assert (await bus.consume_inbound()).content == "hello"


async def test_flows_that_do_not_answer_in_time_leave_the_message_to_the_agent_and_still_hear_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("flowly.bus.queue.ASK_SECONDS", 0.05)
    bus = MessageBus()
    gate = asyncio.Event()
    seen: list[str] = []

    async def listener(message: dict[str, Any]) -> bool:
        await gate.wait()
        seen.append(message["text"])
        return True

    bus.set_message_offer(listener)
    await asyncio.wait_for(a_channel(bus)._handle_message("1", "c", "özet"), 1)
    assert bus.inbound_size == 1 and seen == []
    gate.set()
    await settle()
    assert seen == ["özet"]


async def test_an_offer_carries_no_account() -> None:
    bus = MessageBus()
    owners: list[Any] = []
    bus.set_message_offer(lambda _message: owners.append(current_request_owner()))
    with request_owner_scope(RequestOwner("account-uid-1")):
        await a_channel(bus)._handle_message("1", "c", "hello")
        await settle()
    assert owners == [None]


# ── the source: filters and values ──────────────────────────────────


MESSAGE = {"channel": "telegram", "id": "12", "text": "Yeni SİPARİŞ geldi", "sender": "Hakan Ören",
           "sender_id": "42", "username": "hakan", "chat": "Siparişler", "chat_id": "-100", "group": True}


def watched(node_id: str = "n1", **event: Any) -> Watched:
    config = {"kind": "message", "profile": "default", "channel": "telegram", **event}
    return Watched(workflow_id="w1", node_id=node_id, event=config, state={})


def a_source(*starts: Any) -> tuple[MessageSource, list[tuple[str, str, dict[str, Any]]]]:
    fired: list[tuple[str, str, dict[str, Any]]] = []

    async def fire(workflow_id: str, node_id: str, **rest: Any) -> bool:
        fired.append((workflow_id, node_id, rest))
        return True

    source = MessageSource(fire)
    assert isinstance(source, Source)
    source.watch(list(starts))
    return source, fired


async def test_a_message_fires_with_the_contracts_values() -> None:
    source, fired = a_source(watched())
    await source.offer("default", MESSAGE)
    assert fired == [("w1", "n1", {
        "key": "telegram:-100:12",
        "item": "telegram:-100",
        "values": {"text": "Yeni SİPARİŞ geldi", "files": [], "fields": {
            "sender": "Hakan Ören", "sender_id": "42", "chat": "Siparişler", "chat_id": "-100",
            "channel": "telegram", "group": True}},
    })]


async def test_what_is_not_known_is_left_out() -> None:
    source, fired = a_source(watched())
    await source.offer("default", {"channel": "telegram", "text": "hi", "chat_id": "7", "group": False,
                                   "sender": ""})
    await source.offer("default", {"channel": "telegram", "text": "hi", "chat_id": "7", "group": False})
    assert fired[0][2]["values"]["fields"] == {"chat_id": "7", "channel": "telegram", "group": False}
    keys = [item[2]["key"] for item in fired]
    assert len(set(keys)) == 2 and all(key.startswith("telegram:7:") for key in keys)


@pytest.mark.parametrize(("event", "starts"), [
    ({}, True),
    ({"profile": "writer"}, False),
    ({"channel": "slack"}, False),
    ({"from": "42"}, True),
    ({"from": "@Hakan"}, True),
    # A name shown is whatever its owner typed: it lets nobody in.
    ({"from": "hakan ören"}, False),
    ({"from": " "}, True),
    ({"chat": "siparişler"}, True),
    ({"chat": "#Siparişler"}, True),
    ({"chat": "-100"}, True),
    ({"chat": "Sipariş"}, False),
    ({"contains": "sipariş"}, True),
    ({"contains": "fatura"}, False),
    ({"where": "group"}, True),
    ({"where": "direct"}, False),
    ({"from": "42", "contains": "fatura"}, False),
    # A filter this version cannot read must not widen to "any message".
    ({"where": "somewhere"}, False),
    ({"from": 42}, False),
])
async def test_filters(event: dict[str, Any], starts: bool) -> None:
    source, fired = a_source(watched(**event))
    await source.offer("default", MESSAGE)
    assert bool(fired) is starts


async def test_a_chat_of_one_person_is_not_known_by_the_name_they_took() -> None:
    source, fired = a_source(watched(chat="Siparişler"))
    direct = {**MESSAGE, "chat_id": "77", "chat": "Siparişler", "group": False}
    await source.offer("default", direct)
    assert fired == []
    await source.offer("default", {**direct, "chat_id": "-100", "group": True})
    assert len(fired) == 1


async def test_a_phone_number_matches_however_it_is_written() -> None:
    source, fired = a_source(watched(channel="whatsapp", **{"from": "+90 (555) 111-22-33"}))
    for number in ("905551112233", "905551112234"):
        await source.offer("default", {"channel": "whatsapp", "id": number, "text": "hi", "sender_id": number,
                                       "chat_id": number, "group": False})
    assert [item[2]["values"]["fields"]["sender_id"] for item in fired] == ["905551112233"]


async def test_nobody_passes_for_a_number_by_taking_it_as_a_name() -> None:
    source, fired = a_source(watched(channel="whatsapp", **{"from": "+90 555 111 22 33"}))
    await source.offer("default", {"channel": "whatsapp", "id": "1", "text": "hi", "sender_id": "905559998877",
                                   "sender": "+905551112233", "chat_id": "1@g.us", "group": True})
    assert fired == []


async def test_a_message_a_flow_took_is_the_flows_alone() -> None:
    source, fired = a_source(watched(contains="sipariş"))
    assert await source.offer("default", MESSAGE) is True
    assert await source.offer("default", {**MESSAGE, "id": "13", "text": "hello"}) is False
    assert len(fired) == 1


async def test_the_agent_answers_too_when_the_start_says_so_or_the_flow_let_it_go() -> None:
    source, fired = a_source(watched(answers=True))
    assert await source.offer("default", MESSAGE) is False
    assert len(fired) == 1

    async def full(*_args: Any, **_rest: Any) -> bool:
        return False  # the flow's limit was reached: nothing will answer it

    refused = MessageSource(full)
    refused.watch([watched()])
    assert await refused.offer("default", MESSAGE) is False


async def test_one_quiet_flow_among_others_keeps_the_agent_quiet() -> None:
    source, fired = a_source(watched("n1", answers=True), watched("n2"))
    assert await source.offer("default", MESSAGE) is True
    assert [node for _flow, node, _rest in fired] == ["n1", "n2"]


async def test_watch_replaces_the_whole_set_and_close_ends_it() -> None:
    source, fired = a_source(watched("old"))
    source.watch([watched("new"), Watched("w2", "x", {"kind": "email"}, {})])
    await source.offer("default", MESSAGE)
    assert [item[1] for item in fired] == ["new"]
    await source.close()
    await source.offer("default", MESSAGE)
    assert len(fired) == 1


async def test_a_flow_turned_off_meanwhile_is_not_started() -> None:
    fired: list[str] = []

    async def fire(workflow_id: str, node_id: str, **_rest: Any) -> bool:
        fired.append(node_id)
        source.watch([])
        return True

    source = MessageSource(fire)
    source.watch([watched("first"), watched("second")])
    await source.offer("default", MESSAGE)
    assert fired == ["first"]


async def test_the_same_set_again_meanwhile_keeps_a_message_for_the_others() -> None:
    fired: list[str] = []

    async def fire(workflow_id: str, node_id: str, **_rest: Any) -> bool:
        fired.append(node_id)
        # Any flow that is saved brings the whole set again, each start as a new object.
        source.watch([watched("first"), watched("second"), watched("third", contains="SİPARİŞ")])
        return True

    source = MessageSource(fire)
    source.watch([watched("first"), watched("second"), watched("third")])
    await source.offer("default", MESSAGE)
    assert fired == ["first", "second"]


async def test_one_failing_flow_does_not_keep_the_others_from_starting() -> None:
    fired: list[str] = []

    async def fire(workflow_id: str, node_id: str, **_rest: Any) -> None:
        if node_id == "bad":
            raise RuntimeError("no room")
        fired.append(node_id)

    source = MessageSource(fire)
    source.watch([watched("bad"), watched("good")])
    await source.offer("default", MESSAGE)
    assert fired == ["good"]


@pytest.mark.parametrize("message", [
    None, [], "text", {}, {"channel": "web", "text": "hi"}, {"channel": "telegram", "text": 5},
    {"channel": ["telegram"], "text": "hi"}, {"channel": "telegram", "text": "hi"},
])
async def test_a_message_that_cannot_be_read_starts_nothing(message: Any) -> None:
    source, fired = a_source(watched(), watched("n2", channel="web"))
    await source.offer("default", message)
    assert fired == []


async def test_what_another_process_sends_is_bounded_again() -> None:
    source, fired = a_source(watched())
    await source.offer("default", {**MESSAGE, "text": "x" * (MAX_OUTPUT_CHARS * 2), "group": "yes",
                                   "chat": {"name": "x"}, "extra": "ignored"})
    values = fired[0][2]["values"]
    assert len(values["text"]) == MAX_OUTPUT_CHARS
    assert set(values["fields"]) == {"sender", "sender_id", "chat_id", "channel"}


# ── a named agent's message goes to the host ────────────────────────


class Socket:
    closed = False

    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send_json(self, frame: dict[str, Any]) -> None:
        self.sent.append(frame)


def a_named_gateway() -> GatewayServer:
    server = GatewayServer(host="127.0.0.1", auth_token="g" * 48, require_loopback_auth=True)
    server.set_managed_runtime_control("runtime-1", lambda: None)
    return server


async def mark_as_the_hosts(server: GatewayServer, ws: Socket, client_id: str) -> None:
    server._ws_clients[client_id] = ws  # type: ignore[assignment]
    server.on_workflow_deliver = AsyncMock(return_value={"delivered": True, "where": "x"})
    params = {"channel": "telegram", "to": "42", "text": "Hi", "files": []}
    frame = {"id": "mark-1", "method": "runtime.workflow.deliver", "params": params}
    frame["voiceAuthority"] = sign_profile_hop(server.voice_parent_key, "runtime-1", "mark-1",
                                               "runtime.workflow.deliver", params, None)
    await server._handle_ws_rpc(ws, client_id, frame)


async def test_a_named_agents_message_goes_to_the_host_alone() -> None:
    server = a_named_gateway()
    link, app = Socket(), Socket()
    await mark_as_the_hosts(server, link, "host-link")
    server._ws_clients["desktop"] = app  # type: ignore[assignment]
    bus = MessageBus()
    bus.set_message_offer(server.send_workflow_message)
    await a_channel(bus)._handle_message("42|hakan", "-100", "new order", metadata={"message_id": 12})
    await settle()
    frames = [frame for frame in link.sent if frame.get("type") == "workflow_message"]
    assert [{key: value for key, value in frame.items() if key != "id"} for frame in frames] == [
        {"type": "workflow_message", "message": {
            "channel": "telegram", "id": "12", "text": "new order", "sender_id": "42", "username": "hakan",
            "chat_id": "-100", "group": False}}]
    assert app.sent == []


async def test_a_named_agent_hears_from_the_host_whether_a_flow_took_its_message() -> None:
    server = a_named_gateway()
    link = Socket()
    await mark_as_the_hosts(server, link, "host-link")
    for taken in (True, False):
        asking = asyncio.create_task(server.send_workflow_message({"channel": "telegram", "text": "özet"}))
        await settle()
        frame = link.sent[-1]
        assert frame["type"] == "workflow_message" and frame["id"]
        # Only the host's own connection answers it.
        server._handle_workflow_result({"type": "workflow_result", "id": frame["id"], "result": {"taken": True}},
                                       "desktop")
        assert not asking.done()
        server._handle_workflow_result({"type": "workflow_result", "id": frame["id"], "result": {"taken": taken}},
                                       "host-link")
        assert await asyncio.wait_for(asking, 1) is taken


async def test_a_message_waits_a_little_for_the_host_to_connect(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flowly.gateway.server._WORKFLOW_MESSAGE_POLL_SECONDS", 0.01)
    server = a_named_gateway()
    link = Socket()
    sending = asyncio.create_task(server.send_workflow_message({"channel": "telegram", "text": "hi"}))
    await asyncio.sleep(0.03)
    assert not sending.done()
    await mark_as_the_hosts(server, link, "host-link")
    for _ in range(100):
        asked = [frame for frame in link.sent if frame.get("type") == "workflow_message"]
        if asked:
            break
        await asyncio.sleep(0.01)
    server._handle_workflow_result({"type": "workflow_result", "id": asked[0]["id"], "result": {"taken": True}},
                                   "host-link")
    assert await asyncio.wait_for(sending, 1) is True


async def test_without_a_host_the_message_is_let_go(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flowly.gateway.server._WORKFLOW_MESSAGE_WAIT_SECONDS", 0.03)
    monkeypatch.setattr("flowly.gateway.server._WORKFLOW_MESSAGE_POLL_SECONDS", 0.01)
    server = a_named_gateway()
    app = Socket()
    server._ws_clients["desktop"] = app  # type: ignore[assignment]
    assert await server.send_workflow_message({"channel": "telegram", "text": "hi"}) is False
    assert app.sent == []


async def test_with_workflows_off_the_message_is_let_go_at_once() -> None:
    # A home that never turned flows on: no channel message waits for a host.
    server = a_named_gateway()
    server.workflow_switch = lambda: False
    started = asyncio.get_running_loop().time()
    assert await server.send_workflow_message({"channel": "telegram", "text": "hi"}) is False
    assert asyncio.get_running_loop().time() - started < 0.05


async def test_long_after_the_host_went_the_message_is_let_go_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # A named agent run on its own, or a host that never came back: waiting
    # for it would hold every message of every channel for seconds.
    monkeypatch.setattr("flowly.gateway.server._WORKFLOW_MESSAGE_POLL_SECONDS", 0.01)
    server = a_named_gateway()
    server._workflow_host_gone_at -= 60.0
    started = asyncio.get_running_loop().time()
    assert await server.send_workflow_message({"channel": "telegram", "text": "hi"}) is False
    assert asyncio.get_running_loop().time() - started < 0.05
