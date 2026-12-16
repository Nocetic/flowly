"""Base channel interface for chat platforms."""

from abc import ABC, abstractmethod
from typing import Any

from loguru import logger

from flowly.bus.events import InboundMessage, OutboundMessage
from flowly.bus.queue import MessageBus


class ChannelSendError(RuntimeError):
    """A channel's ``send`` did not deliver the message, or delivered only part of it.

    ``send`` raises it instead of returning quietly, so a caller that must know
    (a workflow's Send step) can say the message did not go out. The outbound
    dispatcher catches and logs it like any other send error and moves on.
    Nothing to send (an empty message) is not a failure and never raises.
    """

    def __init__(self, channel: str, reason: str, *, partial: bool = False) -> None:
        self.channel = channel
        self.reason = reason
        self.partial = partial
        if partial:
            text = f"{channel} sent only part of the message: {reason}"
        else:
            text = f"{channel} did not send the message: {reason}"
        super().__init__(text)


class BaseChannel(ABC):
    """
    Abstract base class for chat channel implementations.
    
    Each channel (Telegram, Discord, etc.) should implement this interface
    to integrate with the flowly message bus.
    """
    
    name: str = "base"
    
    def __init__(self, config: Any, bus: MessageBus):
        """
        Initialize the channel.
        
        Args:
            config: Channel-specific configuration.
            bus: The message bus for communication.
        """
        self.config = config
        self.bus = bus
        self._running = False
    
    @abstractmethod
    async def start(self) -> None:
        """
        Start the channel and begin listening for messages.
        
        This should be a long-running async task that:
        1. Connects to the chat platform
        2. Listens for incoming messages
        3. Forwards messages to the bus via _handle_message()
        """
        pass
    
    @abstractmethod
    async def stop(self) -> None:
        """Stop the channel and clean up resources."""
        pass
    
    @abstractmethod
    async def send(self, msg: OutboundMessage) -> None:
        """
        Send a message through this channel.
        
        Args:
            msg: The message to send.
        """
        pass
    
    def is_allowed(self, sender_id: str) -> bool:
        """
        Check if a sender is allowed to use this bot.
        
        Args:
            sender_id: The sender's identifier.
        
        Returns:
            True if allowed, False otherwise.
        """
        allow_list = getattr(self.config, "allow_from", [])
        
        # If no allow list, allow everyone
        if not allow_list:
            return True
        
        sender_str = str(sender_id)
        if sender_str in allow_list:
            return True
        if "|" in sender_str:
            for part in sender_str.split("|"):
                if part and part in allow_list:
                    return True
        return False
    
    async def _handle_message(
        self,
        sender_id: str,
        chat_id: str,
        content: str,
        media: list[str] | None = None,
        metadata: dict[str, Any] | None = None
    ) -> None:
        """
        Handle an incoming message from the chat platform.
        
        This method checks permissions and forwards to the bus.
        
        Args:
            sender_id: The sender's identifier.
            chat_id: The chat/channel identifier.
            content: Message text content.
            media: Optional list of media URLs.
            metadata: Optional channel-specific metadata.
        """
        if not self.is_allowed(sender_id):
            return
        
        msg = InboundMessage(
            channel=self.name,
            sender_id=str(sender_id),
            chat_id=str(chat_id),
            content=content,
            media=media or [],
            metadata=metadata or {}
        )
        
        # A message that started a flow is the flow's: its agent does not answer it as well.
        if await self._offer_to_workflows(msg):
            return
        await self.bus.publish_inbound(msg)

    async def _offer_to_workflows(self, msg: InboundMessage) -> bool:
        """Let the flows that listen to this channel hear of a message; True when one took it.

        False on any doubt (no flows, a message they never get, a failure, no
        answer in time): the agent then has it as before.
        """
        try:
            if not self.bus.has_message_offer:
                return False
            from flowly.workflows.sources.message import channel_message

            message = channel_message(msg)
            return message is not None and await self.bus.ask_message(message) is True
        except Exception as exc:
            # Only the kind of error: its words may hold the message's.
            logger.warning("[{}] A message could not be offered to the workflows: {}", self.name, type(exc).__name__)
            return False
    
    @property
    def is_running(self) -> bool:
        """Check if the channel is running."""
        return self._running
