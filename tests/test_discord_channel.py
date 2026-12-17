"""Tests for the Discord channel's server-message gating and speaker labels.

MESSAGE_CREATE payloads are fed straight into ``_handle_message_create``;
no gateway or REST call is made. Before ``group_policy`` existed the bot
answered every message in every server channel it could read.
"""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock

from flowly.channels.discord import DiscordChannel
from flowly.config.schema import DiscordConfig


def _run(coro):
    loop = asyncio.new_event_loop()
    try:
        return loop.run_until_complete(coro)
    finally:
        loop.close()


def _make_channel(
    group_policy: str = "mention",
    group_allow_from: list[str] | None = None,
    group_context: str = "listen",
) -> tuple[DiscordChannel, list[dict]]:
    config = DiscordConfig(
        enabled=True,
        token="t",
        group_policy=group_policy,
        group_allow_from=group_allow_from or [],
        group_context=group_context,
    )
    channel = DiscordChannel(config, MagicMock())
    channel._bot_user_id = "BOT1"

    handled: list[dict] = []

    async def record(**kwargs):
        handled.append(kwargs)

    channel._handle_message = record  # type: ignore[method-assign]

    async def no_typing(channel_id: str) -> None:
        return None

    channel._start_typing = no_typing  # type: ignore[method-assign]
    return channel, handled


def _payload(
    content: str,
    guild_id: str | None = "G1",
    mentions: list[dict] | None = None,
    referenced_author: str | None = None,
    nick: str | None = None,
) -> dict:
    p: dict = {
        "id": "M1",
        "channel_id": "CH1",
        "content": content,
        "author": {"id": "U1", "username": "ozan", "global_name": "Ozan"},
        "mentions": mentions or [],
    }
    if guild_id:
        p["guild_id"] = guild_id
    if referenced_author:
        p["referenced_message"] = {"author": {"id": referenced_author}}
    if nick:
        p["member"] = {"nick": nick}
    return p


def _feed(channel: DiscordChannel, payload: dict) -> None:
    _run(channel._handle_message_create(payload))


def _bot_mention(uid: str = "BOT1") -> dict:
    return {"id": uid, "username": "flowly", "global_name": "Flowly"}


# ── group policy gating ─────────────────────────────────────────────


def test_mention_policy_does_not_reply_to_plain_guild_message():
    # Not answered; with listen default it's observed instead — covered by
    # test_unanswered_guild_message_is_observed below.
    channel, handled = _make_channel("mention", group_context="off")
    _feed(channel, _payload("günaydın ekip"))
    assert handled == []


def test_mention_policy_answers_when_bot_is_mentioned():
    channel, handled = _make_channel("mention")
    _feed(channel, _payload("<@BOT1> özet çıkar", mentions=[_bot_mention()]))
    assert len(handled) == 1
    assert "özet çıkar" in handled[0]["content"]


def test_mention_policy_answers_replies_to_the_bot():
    channel, handled = _make_channel("mention")
    _feed(channel, _payload("devamını yazar mısın", referenced_author="BOT1"))
    assert len(handled) == 1


def test_open_policy_answers_plain_guild_messages():
    channel, handled = _make_channel("open")
    _feed(channel, _payload("herkese merhaba"))
    assert len(handled) == 1


def test_allowlist_policy_gates_by_channel_id():
    channel, handled = _make_channel("allowlist", group_allow_from=["CH1"])
    _feed(channel, _payload("selam"))
    assert len(handled) == 1

    other, other_handled = _make_channel("allowlist", group_allow_from=["CH9"])
    _feed(other, _payload("selam"))
    assert other_handled == []


def test_dms_bypass_group_policy():
    channel, handled = _make_channel("mention")
    _feed(channel, _payload("selam", guild_id=None))
    assert len(handled) == 1


# ── speaker identity ────────────────────────────────────────────────


def test_guild_message_is_labeled_with_sender_name():
    channel, handled = _make_channel("open")
    _feed(channel, _payload("raporu attım"))
    assert handled[0]["content"] == "[Ozan]: raporu attım"
    assert handled[0]["metadata"]["sender_name"] == "Ozan"


def test_guild_nick_wins_over_global_name():
    channel, handled = _make_channel("open")
    _feed(channel, _payload("selam", nick="Kaptan"))
    assert handled[0]["content"].startswith("[Kaptan]:")


def test_dm_content_is_not_labeled():
    channel, handled = _make_channel("open")
    _feed(channel, _payload("selam", guild_id=None))
    assert handled[0]["content"] == "selam"


def test_bot_mention_is_stripped_and_others_humanized():
    channel, handled = _make_channel("mention")
    _feed(
        channel,
        _payload(
            "<@BOT1> <@U2> ile konuş",
            mentions=[_bot_mention(), {"id": "U2", "username": "ayse", "global_name": "Ayşe"}],
        ),
    )
    assert handled[0]["content"] == "[Ozan]: @Ayşe ile konuş"


# ── passive channel context (Faz B / observe path) ──────────────────


def test_unanswered_guild_message_is_observed():
    channel, handled = _make_channel("mention")
    _feed(channel, _payload("günaydın ekip"))
    assert len(handled) == 1
    kw = handled[0]
    assert kw["metadata"]["group_observe"] is True
    # Bare text (no [name] prefix) + sender name in metadata for the loop.
    assert kw["content"] == "günaydın ekip"
    assert kw["metadata"]["sender_name"] == "Ozan"


def test_group_context_off_drops_unanswered_guild_messages():
    channel, handled = _make_channel("mention", group_context="off")
    _feed(channel, _payload("selam ekip"))
    assert handled == []


def test_observed_guild_message_gets_no_typing():
    called: list[str] = []

    channel, handled = _make_channel("mention")

    async def record_typing(channel_id: str) -> None:
        called.append(channel_id)

    channel._start_typing = record_typing  # type: ignore[method-assign]
    _feed(channel, _payload("selam ekip"))
    assert called == []


def test_open_policy_never_observes_it_answers():
    channel, handled = _make_channel("open")
    _feed(channel, _payload("selam"))
    assert len(handled) == 1
    assert "group_observe" not in handled[0]["metadata"]


def test_dm_is_never_observed():
    channel, handled = _make_channel("mention")
    _feed(channel, _payload("selam", guild_id=None))
    assert len(handled) == 1
    assert "group_observe" not in handled[0]["metadata"]


# ── send(): a message that did not go out raises ─────────────────────
#
# A workflow "Send" step awaits send() and reads an exception as "not
# delivered"; the outbound dispatcher logs it and moves on. REST calls go
# to an httpx MockTransport and the retry pause is skipped.


def _rest_channel(handler, monkeypatch) -> tuple[DiscordChannel, list]:
    import httpx

    channel, _ = _make_channel()
    channel._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    pauses: list[float] = []

    async def no_sleep(seconds: float) -> None:
        pauses.append(seconds)

    monkeypatch.setattr("flowly.channels.discord.asyncio.sleep", no_sleep)
    return channel, pauses


def _send(channel: DiscordChannel, content: str = "hello") -> None:
    from flowly.bus.events import OutboundMessage

    _run(channel.send(OutboundMessage(channel="discord", chat_id="CH1", content=content)))


def test_send_without_http_client_raises():
    import pytest

    from flowly.channels.base import ChannelSendError

    channel, _ = _make_channel()
    with pytest.raises(ChannelSendError, match="Discord did not send the message"):
        _send(channel)


def test_send_failing_three_times_raises(monkeypatch):
    import httpx
    import pytest

    from flowly.channels.base import ChannelSendError

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(403, json={"message": "Missing Access"})

    channel, _ = _rest_channel(handler, monkeypatch)
    with pytest.raises(ChannelSendError, match="403"):
        _send(channel)
    assert len(calls) == 3


def test_send_rate_limited_every_time_raises(monkeypatch):
    import httpx
    import pytest

    from flowly.channels.base import ChannelSendError

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"retry_after": 0.5})

    channel, pauses = _rest_channel(handler, monkeypatch)
    with pytest.raises(ChannelSendError, match="rate limit"):
        _send(channel)
    assert pauses == [0.5, 0.5, 0.5]


def test_send_succeeding_after_a_retry_does_not_raise(monkeypatch):
    import httpx

    responses = iter([httpx.Response(500), httpx.Response(200, json={"id": "M2"})])
    channel, _ = _rest_channel(lambda request: next(responses), monkeypatch)
    _send(channel)


def test_send_empty_message_is_a_silent_no_op(monkeypatch):
    import httpx

    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(400, json={"message": "Cannot send an empty message"})

    channel, _ = _rest_channel(handler, monkeypatch)
    _send(channel, "")
    _send(channel, "   ")
    assert calls == []


# ── a room's lines are not the owner's words for memory ─────────────


def test_a_guild_message_is_marked_as_a_group_and_a_dm_is_not():
    channel, handled = _make_channel("open")
    _feed(channel, _payload("herkese selam"))
    _feed(channel, _payload("kahveyi sütsüz içerim", guild_id=None))
    assert [h["metadata"]["is_group"] for h in handled] == [True, False]
