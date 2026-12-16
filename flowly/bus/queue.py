"""Async message queue for decoupled channel-agent communication."""

import asyncio
import contextvars
import inspect
from collections import deque
from typing import Any, Awaitable, Callable

from loguru import logger

from flowly.bus.events import InboundMessage, OutboundMessage
from flowly.live_voice.bus_authority import bind_bus_message, bus_message_scope

# An outbound entry that carries nothing: the dispatcher settles it when it
# gets there, so whoever put it knows every message before it was sent.
_FLUSH = "_flowly_outbound_flush"

# Messages kept for a listener that is behind, and how long it may take for one.
MAX_WAITING_OFFERS = 500
OFFER_SECONDS = 60.0
# How long a channel waits to hear whether a flow took a message before its
# agent gets it anyway: the agent is never silenced by flows that are slow.
ASK_SECONDS = 3.0

# Told of a message; ``True`` when a flow took it and the agent is to leave it alone.
MessageOffer = Callable[[dict[str, Any]], Awaitable[Any] | Any]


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
        self._message_offer: MessageOffer | None = None
        self._offers: deque[tuple[dict[str, Any], asyncio.Future[bool]]] = deque()
        self._offering: asyncio.Task[None] | None = None
        self._offers_full = False

    def set_message_offer(self, offer: MessageOffer | None) -> None:
        """Who is told of each message an allowed sender wrote in a channel (the workflows), or nobody.

        ``offer`` gets the plain message (``flowly/workflows/sources/message.py``).
        """
        self._message_offer = offer

    @property
    def has_message_offer(self) -> bool:
        return self._message_offer is not None

    async def ask_message(self, message: dict[str, Any]) -> bool:
        """Tell the listener of a message, in order, and say whether a flow took it.

        True only when the listener said so within ``ASK_SECONDS``. Later, a
        listener that is behind or full, or one that fails, leaves the message
        to the agent (False); one that is only slow still hears it.
        """
        if self._message_offer is None:
            return False
        if len(self._offers) >= MAX_WAITING_OFFERS:
            if not self._offers_full:
                self._offers_full = True
                logger.warning("[Workflows] Too many messages wait to be heard; new ones are let go")
            return False
        taken: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._offers.append((message, taken))
        if self._offering is None or self._offering.done():
            # A context of its own: the sender's turn and account are not the flow's.
            self._offering = asyncio.create_task(
                self._tell_offers(), name="workflow-message-offers", context=contextvars.Context(),
            )
        try:
            return await asyncio.wait_for(asyncio.shield(taken), ASK_SECONDS)
        except asyncio.TimeoutError:
            return False

    async def _tell_offers(self) -> None:
        while self._offers:
            message, taken = self._offers.popleft()
            offer = self._message_offer
            said = False
            try:
                if offer is not None:
                    told = offer(message)
                    if inspect.isawaitable(told):
                        told = await asyncio.wait_for(told, OFFER_SECONDS)
                    said = told is True
            except Exception as exc:
                # Only the kind of error: its words may hold the message's.
                logger.warning("[Workflows] A message was not heard: {}", type(exc).__name__)
            finally:
                if not taken.done():
                    taken.set_result(said)
        self._offers_full = False
    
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
