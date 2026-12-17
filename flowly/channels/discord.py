"""Discord channel implementation using Discord Gateway websocket."""

import asyncio
import json
import re
from typing import Any

import httpx
import websockets
from loguru import logger

from flowly.bus.events import OutboundMessage
from flowly.bus.queue import MessageBus
from flowly.channels.base import BaseChannel, ChannelSendError
from flowly.config.schema import DiscordConfig
from flowly.profile import get_flowly_home

DISCORD_API_BASE = "https://discord.com/api/v10"
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024  # 20MB


class DiscordChannel(BaseChannel):
    """Discord channel using Gateway websocket."""

    name = "discord"

    def __init__(self, config: DiscordConfig, bus: MessageBus):
        super().__init__(config, bus)
        self.config: DiscordConfig = config
        self._ws: websockets.WebSocketClientProtocol | None = None
        self._seq: int | None = None
        self._heartbeat_task: asyncio.Task | None = None
        self._typing_tasks: dict[str, asyncio.Task] = {}
        self._http: httpx.AsyncClient | None = None
        self._bot_user_id: str = ""

    async def start(self) -> None:
        """Start the Discord gateway connection."""
        if not self.config.token:
            logger.error("Discord bot token not configured")
            return

        self._running = True
        self._http = httpx.AsyncClient(timeout=30.0)

        while self._running:
            try:
                logger.info("Connecting to Discord gateway...")
                async with websockets.connect(self.config.gateway_url) as ws:
                    self._ws = ws
                    await self._gateway_loop()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.warning(f"Discord gateway error: {e}")
                if self._running:
                    logger.info("Reconnecting to Discord gateway in 5 seconds...")
                    await asyncio.sleep(5)

    async def stop(self) -> None:
        """Stop the Discord channel."""
        self._running = False
        if self._heartbeat_task:
            self._heartbeat_task.cancel()
            self._heartbeat_task = None
        for task in self._typing_tasks.values():
            task.cancel()
        self._typing_tasks.clear()
        if self._ws:
            await self._ws.close()
            self._ws = None
        if self._http:
            await self._http.aclose()
            self._http = None

    async def send(self, msg: OutboundMessage) -> None:
        """Send a message through Discord REST API.

        Raises :class:`ChannelSendError` when the message did not go out after
        three attempts. An empty message is skipped without raising (Discord
        would refuse it).
        """
        if not (msg.content or "").strip():
            logger.debug("Skipping empty Discord message")
            await self._stop_typing(msg.chat_id)
            return
        if not self._http:
            logger.warning("Discord HTTP client not initialized")
            raise ChannelSendError("Discord", "it is not running")

        url = f"{DISCORD_API_BASE}/channels/{msg.chat_id}/messages"
        payload: dict[str, Any] = {"content": msg.content}

        if msg.reply_to:
            payload["message_reference"] = {"message_id": msg.reply_to}
            payload["allowed_mentions"] = {"replied_user": False}

        headers = {"Authorization": f"Bot {self.config.token}"}

        try:
            last_error: Exception | None = None
            for attempt in range(3):
                try:
                    response = await self._http.post(url, headers=headers, json=payload)
                    if response.status_code == 429:
                        data = response.json()
                        retry_after = float(data.get("retry_after", 1.0))
                        logger.warning(f"Discord rate limited, retrying in {retry_after}s")
                        last_error = None
                        await asyncio.sleep(retry_after)
                        continue
                    response.raise_for_status()
                    return
                except Exception as e:
                    last_error = e
                    if attempt == 2:
                        logger.error(f"Error sending Discord message: {e}")
                    else:
                        await asyncio.sleep(1)
            if last_error is None:
                logger.error("Discord kept rate limiting the message; gave up after 3 attempts")
                raise ChannelSendError("Discord", "Discord kept rate limiting it")
            raise ChannelSendError("Discord", f"Discord refused it ({last_error})") from last_error
        finally:
            await self._stop_typing(msg.chat_id)

    async def _gateway_loop(self) -> None:
        """Main gateway loop: identify, heartbeat, dispatch events."""
        if not self._ws:
            return

        async for raw in self._ws:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning(f"Invalid JSON from Discord gateway ({len(raw)} characters)")
                continue

            op = data.get("op")
            event_type = data.get("t")
            seq = data.get("s")
            payload = data.get("d")

            if seq is not None:
                self._seq = seq

            if op == 10:
                # HELLO: start heartbeat and identify
                interval_ms = payload.get("heartbeat_interval", 45000)
                await self._start_heartbeat(interval_ms / 1000)
                await self._identify()
            elif op == 0 and event_type == "READY":
                self._bot_user_id = str(((payload or {}).get("user") or {}).get("id") or "")
                logger.info(f"Discord gateway READY (bot user {self._bot_user_id or 'unknown'})")
            elif op == 0 and event_type == "MESSAGE_CREATE":
                await self._handle_message_create(payload)
            elif op == 7:
                # RECONNECT: exit loop to reconnect
                logger.info("Discord gateway requested reconnect")
                break
            elif op == 9:
                # INVALID_SESSION: reconnect
                logger.warning("Discord gateway invalid session")
                break

    async def _identify(self) -> None:
        """Send IDENTIFY payload."""
        if not self._ws:
            return

        identify = {
            "op": 2,
            "d": {
                "token": self.config.token,
                "intents": self.config.intents,
                "properties": {
                    "os": "flowly",
                    "browser": "flowly",
                    "device": "flowly",
                },
            },
        }
        await self._ws.send(json.dumps(identify))

    async def _start_heartbeat(self, interval_s: float) -> None:
        """Start or restart the heartbeat loop."""
        if self._heartbeat_task:
            self._heartbeat_task.cancel()

        async def heartbeat_loop() -> None:
            while self._running and self._ws:
                payload = {"op": 1, "d": self._seq}
                try:
                    await self._ws.send(json.dumps(payload))
                except Exception as e:
                    logger.warning(f"Discord heartbeat failed: {e}")
                    break
                await asyncio.sleep(interval_s)

        self._heartbeat_task = asyncio.create_task(heartbeat_loop())

    async def _handle_message_create(self, payload: dict[str, Any]) -> None:
        """Handle incoming Discord messages."""
        author = payload.get("author") or {}
        if author.get("bot"):
            return

        sender_id = str(author.get("id", ""))
        channel_id = str(payload.get("channel_id", ""))
        content = payload.get("content") or ""

        if not sender_id or not channel_id:
            return

        if not self.is_allowed(sender_id):
            return

        is_guild = bool(payload.get("guild_id"))
        should_respond = not is_guild or self._should_respond_in_guild(
            payload, channel_id, content
        )
        # When we won't reply, still passively record the message so the next
        # mention has the channel's context. Scoped to "mention" policy: open
        # answers everything (nothing to observe) and allowlist deliberately
        # ignores channels it isn't in, so neither should buffer.
        observe = (
            is_guild
            and not should_respond
            and self.config.group_policy == "mention"
            and getattr(self.config, "group_context", "listen") == "listen"
        )
        if not should_respond and not observe:
            return

        content = self._strip_bot_mention(content)
        content = self._humanize_mentions(payload, content)
        sender_name = self._author_name(payload)

        # Observed (not answered): forward bare text tagged group_observe so the
        # loop files it into the channel's context buffer — no LLM turn, no
        # typing indicator, no attachment download.
        if observe:
            await self._handle_message(
                sender_id=sender_id,
                chat_id=channel_id,
                content=content or "[non-text message]",
                metadata={
                    "message_id": str(payload.get("id", "")),
                    "guild_id": payload.get("guild_id"),
                    "sender_name": sender_name,
                    "group_observe": True,
                },
            )
            return

        # Label server messages with the human sender so the agent can tell
        # channel members apart — raw content gives it no speaker at all.
        if is_guild and sender_name:
            content = f"[{sender_name}]: {content}" if content else f"[{sender_name}]:"

        content_parts = [content] if content else []
        media_paths: list[str] = []
        media_dir = get_flowly_home() / "media"

        for attachment in payload.get("attachments") or []:
            url = attachment.get("url")
            filename = attachment.get("filename") or "attachment"
            size = attachment.get("size") or 0
            if not url or not self._http:
                continue
            if size and size > MAX_ATTACHMENT_BYTES:
                content_parts.append(f"[attachment: {filename} - too large]")
                continue
            try:
                media_dir.mkdir(parents=True, exist_ok=True)
                safe_name = filename.replace("/", "_").replace("\\", "_")
                file_path = media_dir / f"{attachment.get('id', 'file')}_{safe_name}"
                resp = await self._http.get(url)
                resp.raise_for_status()
                file_path.write_bytes(resp.content)
                media_paths.append(str(file_path))
                content_parts.append(f"[attachment: {file_path}]")
            except Exception as e:
                logger.warning(f"Failed to download Discord attachment: {e}")
                content_parts.append(f"[attachment: {filename} - download failed]")

        reply_to = (payload.get("referenced_message") or {}).get("id")

        await self._start_typing(channel_id)

        await self._handle_message(
            sender_id=sender_id,
            chat_id=channel_id,
            content="\n".join(p for p in content_parts if p) or "[empty message]",
            media=media_paths,
            metadata={
                "message_id": str(payload.get("id", "")),
                "guild_id": payload.get("guild_id"),
                "reply_to": reply_to,
                "sender_name": sender_name,
                # A server channel is a room: its lines are not the owner's
                # own words for memory. A DM has no guild.
                "is_group": bool(payload.get("guild_id")),
            },
        )

    def _should_respond_in_guild(self, payload: dict[str, Any], channel_id: str, content: str) -> bool:
        """Gate server-channel messages by ``group_policy`` (DMs never pass here)."""
        policy = self.config.group_policy
        if policy == "open":
            return True
        if policy == "allowlist":
            return channel_id in self.config.group_allow_from
        # "mention" (default): the bot is @-mentioned, or the message replies
        # to one of the bot's own messages.
        if self._bot_user_id:
            if any(
                str(m.get("id")) == self._bot_user_id
                for m in payload.get("mentions") or []
            ):
                return True
            ref_author = (payload.get("referenced_message") or {}).get("author") or {}
            if str(ref_author.get("id") or "") == self._bot_user_id:
                return True
            return f"<@{self._bot_user_id}>" in content or f"<@!{self._bot_user_id}>" in content
        return False

    def _strip_bot_mention(self, content: str) -> str:
        if not content or not self._bot_user_id:
            return content
        return re.sub(rf"<@!?{re.escape(self._bot_user_id)}>\s*", "", content).strip()

    def _humanize_mentions(self, payload: dict[str, Any], content: str) -> str:
        """Rewrite raw ``<@id>`` mentions as ``@name`` using the payload's mention list."""
        if not content:
            return content
        for m in payload.get("mentions") or []:
            user_id = str(m.get("id") or "")
            name = m.get("global_name") or m.get("username") or ""
            if user_id and name:
                content = content.replace(f"<@!{user_id}>", f"@{name}")
                content = content.replace(f"<@{user_id}>", f"@{name}")
        return content

    @staticmethod
    def _author_name(payload: dict[str, Any]) -> str:
        """Best human name for the message author (guild nick > global > username)."""
        author = payload.get("author") or {}
        member = payload.get("member") or {}
        return (
            member.get("nick")
            or author.get("global_name")
            or author.get("username")
            or ""
        )

    async def _start_typing(self, channel_id: str) -> None:
        """Start periodic typing indicator for a channel."""
        await self._stop_typing(channel_id)

        async def typing_loop() -> None:
            url = f"{DISCORD_API_BASE}/channels/{channel_id}/typing"
            headers = {"Authorization": f"Bot {self.config.token}"}
            while self._running:
                try:
                    if self._http:
                        await self._http.post(url, headers=headers)
                except Exception:
                    pass
                await asyncio.sleep(8)

        self._typing_tasks[channel_id] = asyncio.create_task(typing_loop())

    async def _stop_typing(self, channel_id: str) -> None:
        """Stop typing indicator for a channel."""
        task = self._typing_tasks.pop(channel_id, None)
        if task:
            task.cancel()
