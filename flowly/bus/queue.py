"""Async message queue for decoupled channel-agent communication."""

import asyncio
from typing import Callable, Awaitable

from loguru import logger

from flowly.bus.events import InboundMessage, OutboundMessage
from flowly.live_voice.bus_authority import bind_bus_message, bus_message_scope

# An outbound entry that carries nothing: the dispatcher settles it when it
# gets there, so whoever put it knows every message before it was sent.
_FLUSH = "_flowly_outbound_flush"


class MessageBus:
    """
    Async message bus that decouples chat channels from the agent core.
    
    Channels push messages to the inbound queue, and the agent processes
    them and pushes responses to the outbound queue.
    """
    
    def __init__(self):
        self.inbound: asyncio.Queue[InboundMessage] = asyncio.Queue()
        self.outbound: asyncio.Queue[OutboundMessage] = asyncio.Queue()
        self._outbound_subscribers: dict[str, list[Callable[[OutboundMessage], Awaitable[None]]]] = {}
        self._running = False
    
    async def publish_inbound(self, msg: InboundMessage) -> None:
        """Publish a message from a channel to the agent."""
        await self.inbound.put(bind_bus_message(msg, inbound=True))
    
    async def consume_inbound(self) -> InboundMessage:
        """Consume the next inbound message (blocks until available)."""
        return await self.inbound.get()
    
    async def publish_outbound(self, msg: OutboundMessage) -> None:
        """Publish a response from the agent to channels."""
        await self.outbound.put(bind_bus_message(msg, inbound=False))
    
    async def consume_outbound(self) -> OutboundMessage:
        """Consume the next outbound message (blocks until available)."""
        return await self.outbound.get()

    async def flush_outbound(self, timeout: float = 2.0) -> bool:
        """Wait until every outbound message published before this call has
        been handed to its channel.

        An event sent straight to a client (a clarify request) must not
        overtake what the agent published just before it (the call that
        asks it, as tool progress): a surface would draw the question before
        the call and move it when the call came (2026-12-04, "kaybolup
        hemen geri geliyor"). True when the queue got there in time.
        """
        done: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        await self.outbound.put(OutboundMessage(channel="", chat_id="", content="", metadata={_FLUSH: done}))
        try:
            await asyncio.wait_for(asyncio.shield(done), timeout)
            return True
        except asyncio.TimeoutError:
            return False

    @staticmethod
    def settle_flush(msg: OutboundMessage) -> bool:
        """True when ``msg`` is a flush mark (settled now), not a message to send."""
        done = msg.metadata.get(_FLUSH) if isinstance(msg.metadata, dict) else None
        if not isinstance(done, asyncio.Future):
            return False
        if not done.done():
            done.set_result(None)
        return True
    
    def subscribe_outbound(
        self, 
        channel: str, 
        callback: Callable[[OutboundMessage], Awaitable[None]]
    ) -> None:
        """Subscribe to outbound messages for a specific channel."""
        if channel not in self._outbound_subscribers:
            self._outbound_subscribers[channel] = []
        self._outbound_subscribers[channel].append(callback)
    
    async def dispatch_outbound(self) -> None:
        """
        Dispatch outbound messages to subscribed channels.
        Run this as a background task.
        """
        self._running = True
        while self._running:
            try:
                msg = await asyncio.wait_for(self.outbound.get(), timeout=1.0)
                if self.settle_flush(msg):
                    continue
                subscribers = self._outbound_subscribers.get(msg.channel, [])
                for callback in subscribers:
                    try:
                        with bus_message_scope(msg) as allowed:
                            if allowed:
                                await callback(msg)
                    except Exception as e:
                        logger.error(f"Error dispatching to {msg.channel}: {e}")
            except asyncio.TimeoutError:
                continue
    
    def stop(self) -> None:
        """Stop the dispatcher loop."""
        self._running = False
    
    @property
    def inbound_size(self) -> int:
        """Number of pending inbound messages."""
        return self.inbound.qsize()
    
    @property
    def outbound_size(self) -> int:
        """Number of pending outbound messages."""
        return self.outbound.qsize()
