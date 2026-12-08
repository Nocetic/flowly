"""Base LLM provider interface."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Iterator

from flowly.providers.tool_preview import ToolCallPreview

# Prompt-only control row. It is never persisted as a conversation message;
# eligible Responses providers translate it into an opaque input item while
# every other provider sees no row at all.
PROVIDER_COMPACTION_CHECKPOINT_KEY = "_provider_compaction_checkpoint"
# Per-assistant-message Responses output sidecar. The visible transcript keeps
# normal role/content/tool fields; eligible providers replay this envelope to
# preserve opaque reasoning continuity and exact output-item metadata.
PROVIDER_REPLAY_KEY = "_provider_replay"


@dataclass
class ToolCallRequest:
    """A tool call request from the LLM."""
    id: str
    name: str
    arguments: dict[str, Any]
    # Provider-specific metadata that must round-trip back on the next request.
    # Gemini thinking models attach ``{"google": {"thought_signature": ...}}``
    # here (the OpenAI-compat ``extra_content`` on each tool call); the API
    # rejects a follow-up turn with HTTP 400 if it isn't replayed. None for
    # providers that don't use it. See flowly/providers/openrouter_provider.py.
    extra_content: dict[str, Any] | None = None


@dataclass(frozen=True)
class LLMErrorInfo:
    """Provider error signals that are safe to route on programmatically.

    Raw provider payloads remain in server logs. Only stable status/type/code
    fields cross the provider boundary so retry and compaction policy never
    has to infer a 413 or 429 from user-facing text when the SDK exposed it.
    """

    status_code: int | None = None
    code: str | None = None
    type: str | None = None
    retry_after_seconds: float | None = None
    # A request refused because the model's context window cannot hold even
    # the agent's fixed overhead (``code == "context_window_too_small"``):
    # the window, that overhead, and the window the agent needs.
    context_window: int | None = None
    fixed_overhead: int | None = None
    required_context: int | None = None


class ProviderHTTPError(RuntimeError):
    """HTTP failure with structured metadata for non-SDK providers."""

    def __init__(
        self,
        provider: str,
        status_code: int,
        detail: str,
        *,
        code: str | None = None,
        error_type: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        super().__init__(f"{provider} HTTP {status_code}: {detail}")
        mapping = _error_mapping(detail)
        self.status_code = status_code
        self.code = code or mapping.get("code")
        self.type = error_type or mapping.get("type")
        self.retry_after_seconds = retry_after_seconds


def _error_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        nested = value.get("error")
        return nested if isinstance(nested, dict) else value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError, json.JSONDecodeError):
            return {}
        return _error_mapping(parsed)
    return {}


def error_info_from_exception(exc: Exception) -> LLMErrorInfo | None:
    """Extract stable routing metadata from SDK or direct-HTTP exceptions."""

    response = getattr(exc, "response", None)
    status = getattr(exc, "status_code", None)
    if status is None and response is not None:
        status = getattr(response, "status_code", None)
    try:
        status_code = int(status) if status is not None else None
    except (TypeError, ValueError):
        status_code = None
    if status_code is None:
        match = re.search(r"\bHTTP\s+(\d{3})\b", str(exc), re.IGNORECASE)
        if match:
            status_code = int(match.group(1))

    body = getattr(exc, "body", None)
    mapping = _error_mapping(body)
    code = getattr(exc, "code", None) or mapping.get("code")
    error_type = getattr(exc, "type", None) or mapping.get("type")

    retry_after = getattr(exc, "retry_after_seconds", None)
    headers = getattr(response, "headers", None)
    if retry_after is None and headers is not None:
        try:
            retry_after = headers.get("retry-after") or headers.get("Retry-After")
        except Exception:
            retry_after = None
    try:
        retry_after_seconds = float(retry_after) if retry_after is not None else None
    except (TypeError, ValueError):
        retry_after_seconds = None

    info = LLMErrorInfo(
        status_code=status_code,
        code=str(code) if code is not None else None,
        type=str(error_type) if error_type is not None else None,
        retry_after_seconds=retry_after_seconds,
    )
    if all(value is None for value in (
        info.status_code,
        info.code,
        info.type,
        info.retry_after_seconds,
    )):
        return None
    return info


@dataclass
class LLMResponse:
    """Response from an LLM provider."""
    content: str | None
    tool_calls: list[ToolCallRequest] = field(default_factory=list)
    finish_reason: str = "stop"
    usage: dict[str, int] = field(default_factory=dict)
    error_info: LLMErrorInfo | None = None
    # True when text from this attempt already reached a live stream callback.
    # Retrying an error after that point would duplicate or contradict visible
    # output, so context recovery must fail closed and preserve the partial.
    partial_content_delivered: bool = False
    # Opaque continuity state produced by a provider. AgentLoop persists this
    # under session metadata, never in the visible transcript, and gives it
    # back only to the same provider/model/issuer on later requests.
    provider_state: dict[str, Any] = field(default_factory=dict)
    # Provider output items that must be replayed at this assistant message's
    # exact position. AgentLoop persists the opaque envelope under
    # ``PROVIDER_REPLAY_KEY``; product surfaces never expose it.
    provider_replay: dict[str, Any] = field(default_factory=dict)
    # Internal partial-argument activity keeps the stream watchdog alive.
    # Never sent to clients, persisted as history or placed in tool_calls;
    # only a completed response can authorize execution.
    tool_call_previews: list[ToolCallPreview] = field(default_factory=list)
    # Tool calls the model began in this reply that are not in ``tool_calls``
    # because the reply ended before their arguments were a complete object:
    # at the output limit (``finish_reason="length"``), or under a normal stop
    # a router reported for a cut reply (``finish_reason="error"``). They are
    # never run. The agent asks for them again; a caller that does not look
    # at this still sees a reply that is cut or failed.
    dropped_tool_calls: int = 0

    @property
    def has_tool_calls(self) -> bool:
        """Check if response contains tool calls."""
        return len(self.tool_calls) > 0


class LLMProvider(ABC):
    """
    Abstract base class for LLM providers.

    Implementations should handle the specifics of each provider's API
    while maintaining a consistent interface.
    """

    #: The agent's reasoning effort (``agents.defaults.reasoningEffort``, set by
    #: ``build_provider``); empty = the model's default. Providers that can take
    #: a level send it on every request but a ``reasoning=False`` one.
    reasoning_effort: str = ""
    #: The agent's service tier (``agents.defaults.serviceTier``, set by
    #: ``build_provider``); empty = standard speed. Only a provider whose
    #: catalogue offers tiers sends it, and never on a ``reasoning=False`` call.
    service_tier: str = ""

    def __init__(self, api_key: str | None = None, api_base: str | None = None):
        self.api_key = api_key
        self.api_base = api_base

    def turn_effort(self, reasoning: bool | None) -> str:
        """The effort a request carries: none for a call that switches
        thinking off (background work keeps the model's default behaviour)."""
        return "" if reasoning is False else self.reasoning_effort

    def turn_service_tier(self, reasoning: bool | None) -> str:
        """The tier a request carries: none for background work, which has no
        one waiting on it."""
        return "" if reasoning is False else self.service_tier

    @contextmanager
    def request_scope(
        self,
        *,
        session_key: str,
        provider_state: dict[str, Any],
        local_compaction_threshold: int | None = None,
    ) -> Iterator[None]:
        """Bind per-session provider state for one request.

        Most providers are stateless and inherit this no-op. Responses-style
        providers can override it with a ContextVar-backed scope so concurrent
        sessions never leak encrypted replay state into one another.
        """
        del session_key, provider_state, local_compaction_threshold
        yield

    def continuity_marker(
        self,
        provider_state: dict[str, Any],
        model: str | None,
    ) -> dict[str, Any] | None:
        """Return a prompt-only checkpoint row when this state is reusable."""
        del provider_state, model
        return None

    @abstractmethod
    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        timeout: float | None = None,
        purpose: str | None = None,
        reasoning: bool | None = None,
    ) -> LLMResponse:
        """
        Send a chat completion request.

        Args:
            messages: List of message dicts with 'role' and 'content'.
            tools: Optional list of tool definitions.
            model: Model identifier (provider-specific).
            max_tokens: Maximum tokens in response.
            temperature: Sampling temperature.
            purpose: Optional non-OpenAI field carried through to the
                Flowly backend (``useflowlyapp.com/api/v1/chat/completions``)
                so coaching calls hit the coaching rate-limit bucket and
                screen-capture observability rather than the chat ones.
                ``"coaching"`` is the only value the backend currently
                routes on; anything else is treated as chat.
            reasoning: ``False`` asks a thinking model to answer without
                thinking first, where the backend can say so. For short,
                capped answers (Meeting Coach), where the thinking would
                otherwise use up ``max_tokens`` and leave the answer empty.
                ``None`` keeps the model's default.

        Returns:
            LLMResponse with content and/or tool calls.
        """
        pass

    async def chat_stream(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        tool_choice: str = "auto",
        reasoning: bool | None = None,
    ) -> AsyncIterator[LLMResponse]:
        """
        Stream a chat completion request, yielding partial LLMResponse objects.

        ``reasoning`` is ``chat()``'s: ``False`` asks a thinking model to
        answer without thinking first, where the backend can say so.

        Each yielded item has either:
          - content set (text delta, tool_calls empty) — a text token
          - tool_calls set (content None) — accumulated tool calls when stream ends

        Default implementation falls back to non-streaming chat() for providers
        that don't support streaming.
        """
        response = await self.chat(
            messages=messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            reasoning=reasoning,
        )
        yield response

    @abstractmethod
    def get_default_model(self) -> str:
        """Get the default model for this provider."""
        pass
