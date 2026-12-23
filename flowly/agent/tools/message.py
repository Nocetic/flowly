"""Message tool for sending messages and media to users."""

from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable, Awaitable

from loguru import logger

from flowly.agent.tools._arg_coercion import coerce_str_list
from flowly.agent.tools.base import Tool
from flowly.bus.events import OutboundMessage
from flowly.media.assets import DOCUMENT_TYPES, guess_mime
from flowly.workflows.step_binding import current_step


# Supported media MIME types
SUPPORTED_IMAGE_TYPES = {"image/jpeg", "image/png", "image/gif", "image/webp"}
SUPPORTED_DOCUMENT_TYPES = set(DOCUMENT_TYPES.values())
SUPPORTED_MEDIA_TYPES = SUPPORTED_IMAGE_TYPES | SUPPORTED_DOCUMENT_TYPES

HELD_FOR_THE_FLOW = (
    "Not sent: a later step of this workflow sends this step's result, so sending it here would send it twice. "
    "Write the result as your reply instead. Only if the task itself asks for this message, call the tool again."
)
#: Chats whose first try was held, kept so that the second goes.
_MAX_HELD = 512

# Maximum media file size (10MB)
MAX_MEDIA_SIZE = 10 * 1024 * 1024


class MessageTool(Tool):
    """
    Tool to send messages and media to users on chat channels.

    Supports:
    - Text messages
    - Images (jpg, png, gif, webp)
    - Documents (pdf, txt, zip)

    Media files are validated for existence, type, and size before sending.
    """

    effect = "outward"

    def __init__(
        self,
        send_callback: Callable[[OutboundMessage], Awaitable[None]] | None = None,
        default_channel: str = "",
        default_chat_id: str = "",
        known_channels: Callable[[], set[str]] | None = None,
    ):
        """
        Initialize the message tool.

        Args:
            send_callback: Async function to send OutboundMessage.
            default_channel: Default channel for messages.
            default_chat_id: Default chat ID for messages.
        """
        self._send_callback = send_callback
        self._default_channel = default_channel
        self._default_chat_id = default_chat_id
        self._known_channels = known_channels
        self._held: OrderedDict[tuple[str, str, str, str], None] = OrderedDict()

    def _held_for_the_flow(self, channel: str, chat_id: str) -> bool:
        """Whether this is a workflow step's first try to write to a chat while a later step sends."""
        step = current_step()
        if step is None or not step.sends_later:
            return False
        key = (step.run_id, step.node_id, channel, chat_id)
        if key in self._held:
            return False
        self._held[key] = None
        while len(self._held) > _MAX_HELD:
            self._held.popitem(last=False)
        return True

    def set_known_channels(self, known_channels: Callable[[], set[str]] | None) -> None:
        """Wire the directory of channels that can actually be reached.

        Read through a callable rather than copied: channels start and stop
        while the agent runs, and a snapshot taken at construction would
        refuse a channel that has since come up.
        """
        self._known_channels = known_channels

    def set_context(self, channel: str, chat_id: str) -> None:
        """Set the current message context (channel and chat_id)."""
        self._default_channel = channel
        self._default_chat_id = chat_id

    def set_send_callback(self, callback: Callable[[OutboundMessage], Awaitable[None]]) -> None:
        """Set the callback for sending messages."""
        self._send_callback = callback

    @property
    def name(self) -> str:
        return "message"

    @property
    def description(self) -> str:
        return (
            "Send a message to the user on a specific chat channel (Telegram, "
            "WhatsApp, etc.), optionally with media attachments (images, "
            "documents). Use media_paths to attach files like screenshots. "
            "The content will be sent as the caption for media messages.\n\n"
            "IMPORTANT — only call this tool when you need to route content "
            "to a named channel. For normal conversation in the current "
            "thread, reply with text directly. Do NOT wrap a conversational "
            "reply in this tool."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": "The message text to send. Used as caption when sending media."
                },
                "media_paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "Optional list of file paths to send as media attachments. "
                        "Supports images (jpg, png, gif, webp) and documents (PDF, Office, text, "
                        "Markdown, CSV, JSON, RTF, zip). "
                        "Example: [\"/path/to/screenshot.png\"]"
                    )
                },
                "channel": {
                    "type": "string",
                    "description": "Optional: target channel (telegram, whatsapp, etc.)"
                },
                "chat_id": {
                    "type": "string",
                    "description": "Optional: target chat/user ID"
                }
            },
            "required": ["content"]
        }

    def _unreachable_channel(self, channel: str) -> str | None:
        """Refuse a channel nothing will deliver, and say what is real.

        The outbound dispatcher looks the channel up long after this tool has
        returned: an unknown name is logged and the message dropped, while the
        tool has already reported it sent. So a model that invents a plausible
        channel — ``agent`` to reach another bot, say — is told the message
        arrived when it was thrown away, and the reader waits for a reply that
        was never going to come.

        Only refuse when the directory is known. An unwired tool keeps its old
        behaviour rather than refusing everything.
        """
        if self._known_channels is None:
            return None
        try:
            known = set(self._known_channels())
        except Exception:
            return None
        if not known or channel in known:
            return None
        listed = ", ".join(sorted(known))
        hint = (
            " To reach another bot, use message_profile."
            if channel in {"agent", "profile", "bot"}
            else ""
        )
        return (
            f"Error: there is no '{channel}' channel, so nothing would be "
            f"delivered. Available channels: {listed}.{hint}"
        )

    async def execute(
        self,
        content: str,
        media_paths: list[str] | None = None,
        channel: str | None = None,
        chat_id: str | None = None,
        **kwargs: Any
    ) -> str:
        """
        Send a message, optionally with media attachments.

        Args:
            content: Message text content.
            media_paths: Optional list of file paths to attach.
            channel: Target channel (uses default if not specified).
            chat_id: Target chat ID (uses default if not specified).

        Returns:
            Success or error message.
        """
        # Use defaults if not specified
        channel = channel or self._default_channel
        chat_id = chat_id or self._default_chat_id

        # Validate required fields
        if not channel or not chat_id:
            return "Error: No target channel/chat specified. Cannot send message."

        if not self._send_callback:
            return "Error: Message sending not configured. Internal error."

        unreachable = self._unreachable_channel(channel)
        if unreachable:
            return unreachable
        if self._held_for_the_flow(channel, str(chat_id)):
            return HELD_FOR_THE_FLOW

        # Validate and filter media paths
        validated_media: list[str] = []
        media_errors: list[str] = []

        # Defensive coercion for malformed tool arguments (see
        # `_arg_coercion.coerce_str_list` for rationale). Zero-op for the
        # macOS-typical case where media_paths is already a real list — this
        # code path only does work when a smaller model emits the argument
        # as a stringified JSON array (observed on Haiku + Windows paths).
        media_paths = coerce_str_list(
            media_paths, param_name="media_paths", tool_name="message"
        )

        if media_paths:
            for path_str in media_paths:
                validation_result = self._validate_media_file(path_str)
                if validation_result is None:
                    validated_media.append(path_str)
                else:
                    media_errors.append(validation_result)

        # Build outbound message
        msg = OutboundMessage(
            channel=channel,
            chat_id=chat_id,
            content=content,
            media=validated_media,
            metadata={
                "has_media": len(validated_media) > 0,
                "media_count": len(validated_media)
            }
        )

        # Send the message
        try:
            await self._send_callback(msg)

            # Build response
            result_parts = [f"Message sent to {channel}:{chat_id}"]

            if validated_media:
                result_parts.append(f"Attached {len(validated_media)} media file(s)")

            if media_errors:
                result_parts.append(f"Skipped {len(media_errors)} invalid file(s):")
                for error in media_errors:
                    result_parts.append(f"  - {error}")

            return "\n".join(result_parts)

        except Exception as e:
            logger.error(f"Failed to send message: {e}")
            return f"Error sending message: {str(e)}"

    def _validate_media_file(self, path_str: str) -> str | None:
        """
        Validate a media file for sending.

        Args:
            path_str: Path to the file.

        Returns:
            None if valid, error message if invalid.
        """
        try:
            path = Path(path_str).expanduser().resolve()

            # Check existence
            if not path.exists():
                return f"File not found: {path_str}"

            if not path.is_file():
                return f"Not a file: {path_str}"

            # Check file size
            file_size = path.stat().st_size
            if file_size == 0:
                return f"File is empty: {path_str}"

            if file_size > MAX_MEDIA_SIZE:
                size_mb = file_size / 1024 / 1024
                return f"File too large ({size_mb:.1f}MB > 10MB): {path_str}"

            # Check MIME type
            mime_type = guess_mime(path)
            if mime_type == "application/octet-stream":
                # Allow files with common image extensions even without MIME detection
                ext = path.suffix.lower()
                if ext in {".jpg", ".jpeg", ".png", ".gif", ".webp"}:
                    return None  # Accept based on extension
                return f"Unknown file type: {path_str}"

            if mime_type not in SUPPORTED_MEDIA_TYPES:
                return f"Unsupported file type ({mime_type}): {path_str}"

            return None  # Valid

        except Exception as e:
            return f"Error validating file: {str(e)}"

    @staticmethod
    def is_image(path: str) -> bool:
        """Check if a file path points to an image."""
        return guess_mime(path) in SUPPORTED_IMAGE_TYPES

    @staticmethod
    def is_document(path: str) -> bool:
        """Check if a file path points to a document."""
        return guess_mime(path) in SUPPORTED_DOCUMENT_TYPES
