"""Starts a flow from a message in a connected channel.

``channel_message`` turns what an adapter handed over into one plain shape;
``MessageSource.offer`` matches it against the live starts. Between the two
the message may cross from a named agent's gateway to the host
(``GatewayServer.send_workflow_message``), so the shape is JSON and ``offer``
reads it as something another process wrote.

The shape, with what is not known left out::

    {"channel", "chat_id", "text", "group"?: bool, "id"?, "sender"?,
     "sender_id"?, "username"?, "chat"?}

Everything in it was written by someone else: no text or name is ever logged.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

from loguru import logger

from flowly.bus.events import InboundMessage
from flowly.workflows.models import (
    MAX_OUTPUT_CHARS,
    MESSAGE_CHANNELS,
    MESSAGE_PLACES,
)
from flowly.workflows.sources.base import Fire, Watched

__all__ = ["MessageSource", "channel_message"]

_MAX_NAME_CHARS = 200
_NAMES = ("id", "sender", "sender_id", "username", "chat", "chat_id")
# What an adapter writes when a message has no words, for the agent to read.
_STAND_INS = frozenset({"[empty message]", "[non-text message]", "(attachment)"})
_PHONE = re.compile(r"\+?\(?\d(?:[\s().-]*\d){6,}")


# ── what an adapter handed over ─────────────────────────────────────


def channel_message(msg: InboundMessage) -> dict[str, Any] | None:
    """The message as the workflows read it; None for one that is never offered.

    Not offered: an app's or the web's chat, a channel no flow can listen to,
    and a command to the agent.
    """
    if msg.channel not in MESSAGE_CHANNELS or msg.metadata.get("is_command"):
        return None
    facts = _facts(msg)
    text = _words(msg, facts.pop("label", ""))
    if text.startswith("/"):
        return None
    return _clean({"channel": msg.channel, "chat_id": msg.chat_id, "text": text, **facts})


def _facts(msg: InboundMessage) -> dict[str, Any]:
    """Who wrote and where, from the metadata each adapter gives in its own way.

    ``label`` is the speaker an adapter put before the text for its agent. It
    is named only when the adapter did so: a sender may type the same signs.
    """
    meta = msg.metadata
    if msg.channel == "telegram":
        sender_id, _, username = msg.sender_id.partition("|")  # "id|username", for the allow list
        return {"id": meta.get("message_id"), "sender": meta.get("first_name"), "sender_id": sender_id,
                "username": username, "chat": meta.get("chat_name"), "group": bool(meta.get("is_group"))}
    if msg.channel == "whatsapp":
        group = bool(meta.get("is_group"))
        # In a group the message's own sender is the group; an older bridge does not say who wrote.
        writer = meta.get("participant") if group else msg.chat_id
        user, _, server = writer.partition("@") if isinstance(writer, str) else ("", "", "")
        user = user.partition(":")[0]  # "number:device"
        # Any other server's id is not a number to call someone by.
        number = user if server == "s.whatsapp.net" else ""
        name = meta.get("push_name")
        return {"id": meta.get("message_id"), "sender": name if isinstance(name, str) and name.strip() else number,
                "sender_id": user, "group": group}
    if msg.channel == "imessage":
        group = bool(meta.get("is_group"))
        return {"id": meta.get("message_guid"), "sender": msg.sender_id, "sender_id": msg.sender_id,
                "chat": meta.get("chat_name"), "group": group,
                "label": f"[from: {meta.get('group_sender')}]" if group else ""}
    observed = bool(meta.get("group_observe"))
    if msg.channel == "discord":
        group, message_id, chat = bool(meta.get("guild_id")), meta.get("message_id"), None
    else:
        meta = meta.get("slack") or {}
        group = meta.get("channel_type") != "im"
        message_id, chat = (meta.get("event") or {}).get("ts"), meta.get("channel_name")
    sender = meta.get("sender_name")
    return {"id": message_id, "sender": sender, "sender_id": msg.sender_id, "chat": chat, "group": group,
            "label": f"[{sender}]:" if group and sender and not observed else ""}


def _words(msg: InboundMessage, label: str) -> str:
    """What the sender wrote: no speaker label, no stand-in words, no path of a saved file."""
    text = msg.content or ""
    if label and text.startswith(label):
        text = text[len(label):]
    if msg.media:
        lines = text.split("\n")
        text = "\n".join(line for line in lines if not _names_a_file(line.strip(), msg.media))
    text = text.strip()
    return "" if text in _STAND_INS else text


def _names_a_file(line: str, media: list[str]) -> bool:
    """``[image: /where/it/was/saved]``, as the adapters tell their agent about a file."""
    return line.startswith("[") and any(line.endswith(f": {path}]") for path in media)


def _clean(raw: Any) -> dict[str, Any] | None:
    """The known keys of a message, bounded; None when it does not say what, where and on which channel."""
    if not isinstance(raw, dict) or not isinstance(raw.get("text"), str):
        return None
    channel = raw.get("channel")
    if not isinstance(channel, str) or channel not in MESSAGE_CHANNELS:
        return None
    message: dict[str, Any] = {"channel": channel}
    for key in _NAMES:
        value = raw.get(key)
        if isinstance(value, bool) or not isinstance(value, (str, int)):
            continue
        name = " ".join(str(value).split())[:_MAX_NAME_CHARS]
        if name:
            message[key] = name
    if "chat_id" not in message:
        return None
    if isinstance(raw.get("group"), bool):
        message["group"] = raw["group"]
    message["text"] = raw["text"][:MAX_OUTPUT_CHARS]
    return message


# ── the source ──────────────────────────────────────────────────────


class MessageSource:
    """Hears of each message as it arrives; it polls nothing and keeps no place."""

    kind = "message"

    def __init__(self, fire: Fire, *, listening: Callable[[], Awaitable[None]] | None = None) -> None:
        """``listening`` returns once ``watch`` was given the live starts (a message may come before)."""
        self._fire = fire
        self._listening = listening
        self._starts: list[Watched] = []

    def watch(self, starts: list[Watched]) -> None:
        self._starts = [start for start in starts if start.event.get("kind") == self.kind]

    def problem(self, workflow_id: str, node_id: str) -> str:
        """Always "": a channel that is not connected is the save checks' to say."""
        return ""

    async def close(self) -> None:
        self._starts = []

    async def offer(self, profile: str, message: Any) -> bool:
        """A message to ``profile``'s agent: start every flow that listens for it. Never raises.

        True when the message is the flows' alone: a flow took it whose start
        does not ask the agent to answer too (``answers``). False leaves it to
        the agent as before, also when every flow it fits let it go (a limit).
        """
        if not self._starts and self._listening is not None:
            try:
                await self._listening()
            except Exception as exc:
                logger.warning("[Workflows] A message was not matched to the flows: {}", type(exc).__name__)
        if not self._starts:
            return False
        heard = _clean(message)
        if heard is None:
            return False
        place = f"{heard['channel']}:{heard['chat_id']}"
        # Without an id nothing can tell a repeat from the same words sent twice.
        key = f"{place}:{heard.get('id') or uuid.uuid4().hex}"
        taken = False
        for start in tuple(self._starts):
            if not _matches(start.event, profile, heard):
                continue
            # A flow turned off while an earlier one was being told listens no more.
            # By what it says: the same set given again brings new objects.
            if not any(_same(live, start) for live in self._starts):
                continue
            try:
                fired = await self._fire(start.workflow_id, start.node_id, key=key, values=_values(heard), item=place)
            except Exception as exc:
                logger.warning("[Workflows] A message could not start flow {}: {}",
                               start.workflow_id, type(exc).__name__)
                continue
            if fired is True and start.event.get("answers") is not True:
                taken = True
        return taken


def _same(one: Watched, other: Watched) -> bool:
    return (one.workflow_id, one.node_id, one.event) == (other.workflow_id, other.node_id, other.event)


def _values(message: dict[str, Any]) -> dict[str, Any]:
    fields = {key: message[key] for key in ("sender", "sender_id", "chat", "chat_id", "channel", "group")
              if key in message}
    return {"text": message["text"], "fields": fields, "files": []}


def _matches(event: dict[str, Any], profile: str, message: dict[str, Any]) -> bool:
    if event.get("profile") != profile or event.get("channel") != message["channel"]:
        return False
    filters = {key: event.get(key) for key in ("from", "chat", "contains", "where")}
    # A filter that cannot be read matches nothing: it must not widen to "any".
    if not all(value is None or isinstance(value, str) for value in filters.values()):
        return False
    sender, chat, contains, where = ((value or "").strip() for value in filters.values())
    if where and (where not in MESSAGE_PLACES or message.get("group") is not (where == "group")):
        return False
    # The name a person shows is whatever they typed: it says nothing of who they are.
    # A chat of one person is named after them, so only a group is known by its name.
    if sender and not _is_one_of(sender, message, ("sender_id", "username")):
        return False
    if chat and not _is_one_of(chat, message, ("chat_id", "chat") if message.get("group") is True else ("chat_id",)):
        return False
    return not contains or _fold(contains) in _fold(message["text"])


def _is_one_of(wanted: str, message: dict[str, Any], keys: tuple[str, ...]) -> bool:
    """Whether ``wanted`` is the id (the first of ``keys``) or one of the names."""
    if _PHONE.fullmatch(wanted):
        keys = keys[:1]  # a number is an id; anyone can take it as their name
    names = {_name(message[key]) for key in keys if key in message}
    return _name(wanted) in names


def _name(text: str) -> str:
    """How ids and names are compared: ``@name`` and ``#channel`` as their names, a phone number by its digits."""
    if _PHONE.fullmatch(text.strip()):
        return re.sub(r"\D", "", text)
    return _fold(text).strip().lstrip("@#")


def _fold(text: str) -> str:
    """Case aside. Turkish ``İ I ı i`` are one letter here, so either language's capitals match."""
    folded = unicodedata.normalize("NFC", text).replace("İ", "i").replace("ı", "i")
    return folded.casefold()
