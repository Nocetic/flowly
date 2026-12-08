"""Native Anthropic Messages API provider.

Flowly's internal message/tool contract is OpenAI chat-completions shaped.
Anthropic BYOK is not: direct Anthropic calls must use ``/v1/messages`` with
``x-api-key`` auth, ``system`` as a top-level field, and tool calls represented
as ``tool_use`` / ``tool_result`` content blocks. This provider performs that
translation while returning the same ``LLMResponse`` objects as the existing
OpenAI-compatible provider.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
from urllib.parse import urlparse
from typing import Any, AsyncIterator

import httpx
from loguru import logger

from flowly.providers.base import (
    PROVIDER_REPLAY_KEY,
    LLMProvider,
    LLMResponse,
    ToolCallRequest,
    error_info_from_exception,
)
from flowly.providers.effort import anthropic_request, anthropic_takes_sampling
from flowly.providers.key_rotator import KeyRotator, classify_error
from flowly.providers.prompt_caching import apply_cache_control, is_cacheable_model
from flowly.providers.tool_preview import ToolPreviewSnapshots

_DEFAULT_ANTHROPIC_BASE = "https://api.anthropic.com/v1"
_ANTHROPIC_VERSION = "2023-06-01"
_USER_AGENT = "flowly/anthropic-provider"

# ── thinking blocks ───────────────────────────────────────────────────────
#
# A model that thinks returns ``thinking`` (signed) and ``redacted_thinking``
# blocks beside its text and tool calls. They are kept with the assistant
# message (``LLMResponse.provider_replay``, persisted by the loop) in the order
# they came, and sent back unchanged, so the model keeps its reasoning across
# tool calls and turns. The API checks each block's signature against the
# conversation before it; a block the history no longer matches (compaction,
# a rebuilt system prompt) is refused with a 400. Then every block that
# request carried is remembered as refused and left out, and the request is
# sent once more (the API's documented recovery: a history without thinking
# blocks is always valid). Only Anthropic's own API verifies the signatures:
# blocks go nowhere else.
_REPLAY_PROVIDER = "anthropic"
_THINKING_TYPES = frozenset({"thinking", "redacted_thinking"})
#: Fingerprints of thinking blocks a request was refused for.
_REJECTED_THINKING: set[str] = set()
_REJECTED_THINKING_LIMIT = 4096


def _thinking_fingerprint(block: dict[str, Any]) -> str | None:
    kind = block.get("type")
    value = block.get("signature" if kind == "thinking" else "data")
    if kind not in _THINKING_TYPES or not isinstance(value, str) or not value:
        return None
    return hashlib.sha256(f"{kind}\0{value}".encode("utf-8", "replace")).hexdigest()


def _thinking_refused(exc: Exception) -> bool:
    if not isinstance(exc, AnthropicAPIError) or exc.status_code != 400:
        return False
    text = str(exc).lower()
    return "signature" in text or ("thinking" in text and "block" in text)


def _remember_refused(blocks: list[dict[str, Any]]) -> None:
    if len(_REJECTED_THINKING) > _REJECTED_THINKING_LIMIT:
        _REJECTED_THINKING.clear()
    for block in blocks:
        fingerprint = _thinking_fingerprint(block)
        if fingerprint:
            _REJECTED_THINKING.add(fingerprint)


class _ThinkingCollector:
    """The thinking blocks of one response, and where each content block
    sat: ``t`` a thinking block, ``x`` text, ``u:<id>`` a tool call."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.layout: list[str] = []
        self._open: dict[int, dict[str, Any]] = {}

    def start(self, block: dict[str, Any], index: int | None = None) -> None:
        kind = block.get("type")
        if kind == "thinking":
            item = {"type": "thinking", "thinking": str(block.get("thinking") or ""),
                    "signature": str(block.get("signature") or "")}
        elif kind == "redacted_thinking":
            item = {"type": "redacted_thinking", "data": str(block.get("data") or "")}
        else:
            if kind == "text" and (not self.layout or self.layout[-1] != "x"):
                self.layout.append("x")
            elif kind == "tool_use":
                self.layout.append(f"u:{block.get('id') or ''}")
            return
        self.items.append(item)
        self.layout.append("t")
        if index is not None:
            self._open[index] = item

    def delta(self, index: int, delta: dict[str, Any]) -> None:
        item = self._open.get(index)
        if item is None:
            return
        if delta.get("type") == "thinking_delta" and isinstance(delta.get("thinking"), str):
            item["thinking"] += delta["thinking"]
        elif delta.get("type") == "signature_delta" and isinstance(delta.get("signature"), str):
            item["signature"] += delta["signature"]

    def replay(self, model: str) -> dict[str, Any]:
        """The envelope the loop keeps with the assistant message; empty when
        the response carried no block worth sending back."""
        items = [item for item in self.items if _thinking_fingerprint(item)]
        if not items or len(items) != len(self.items):
            return {}
        return {"provider": _REPLAY_PROVIDER, "model": model, "items": items, "layout": list(self.layout)}


def _replayed_thinking(envelope: Any, model: str) -> tuple[list[dict[str, Any]], list[str]] | None:
    """The thinking blocks to send back with one assistant message, and their
    layout; None when there are none for ``model`` (another provider's or
    model's envelope, or blocks refused before)."""
    if not isinstance(envelope, dict) or envelope.get("provider") != _REPLAY_PROVIDER:
        return None
    if envelope.get("model") != model:
        return None
    items = envelope.get("items")
    layout = envelope.get("layout")
    if not isinstance(items, list) or not isinstance(layout, list):
        return None
    blocks: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict) or item.get("type") not in _THINKING_TYPES:
            return None
        fingerprint = _thinking_fingerprint(item)
        if fingerprint is None or fingerprint in _REJECTED_THINKING:
            return None
        blocks.append(copy.deepcopy(item))
    if not blocks or layout.count("t") != len(blocks):
        return None
    return blocks, [str(token) for token in layout]


_STOP_REASON_MAP = {
    "end_turn": "stop",
    "tool_use": "tool_calls",
    "max_tokens": "length",
    "stop_sequence": "stop",
    "refusal": "content_filter",
    "model_context_window_exceeded": "length",
}


class AnthropicAPIError(RuntimeError):
    """HTTP/API error raised before conversion to an ``LLMResponse``."""

    def __init__(
        self,
        status_code: int,
        message: str,
        *,
        code: str | None = None,
        error_type: str | None = None,
    ):
        super().__init__(f"Anthropic HTTP {status_code}: {message}")
        self.status_code = status_code
        self.code = code
        self.type = error_type


def _normalize_base_url(api_base: str | None) -> str:
    base = (api_base or _DEFAULT_ANTHROPIC_BASE).strip().rstrip("/")
    if not base:
        base = _DEFAULT_ANTHROPIC_BASE
    if base.endswith("/messages"):
        base = base[: -len("/messages")].rstrip("/")
    if not base.endswith("/v1"):
        base = f"{base}/v1"
    return base


# OpenRouter and Flowly write a Claude version with a dot ("claude-haiku-5.5");
# Anthropic's API ids use a dash ("claude-haiku-5-5").
_DOTTED_CLAUDE_VERSION = re.compile(r"\b(claude-(?:haiku|sonnet|opus|fable)-\d+)\.(\d+)\b")


def _strip_known_prefixes(model: str) -> str:
    resolved = model
    for prefix in ("openrouter/anthropic/", "anthropic/"):
        if resolved.startswith(prefix):
            resolved = resolved[len(prefix):]
            break
    return _DOTTED_CLAUDE_VERSION.sub(r"\1-\2", resolved)


def _strip_internal_keys(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    changed = False
    for msg in messages:
        if isinstance(msg, dict) and any(str(k).startswith("_") for k in msg):
            out.append({k: v for k, v in msg.items() if not str(k).startswith("_")})
            changed = True
        else:
            out.append(msg)
    return out if changed else messages


def _parse_args(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw) if raw else {}
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"raw": raw}
    if raw is None:
        return {}
    return {"value": raw}


def _content_part_to_anthropic(part: Any) -> dict[str, Any] | None:
    if isinstance(part, str):
        return {"type": "text", "text": part}
    if not isinstance(part, dict):
        return None

    part_type = str(part.get("type") or "").lower()
    if part_type in {"text", "input_text", "output_text"}:
        text = part.get("text")
        # Drop empty / whitespace-only text parts. The Anthropic Messages API
        # rejects a text block whose text is empty ("text content blocks must be
        # non-empty"), and one such block persisted in history 400s every later
        # request in that conversation. tool_use / image parts are unaffected.
        if isinstance(text, str) and text.strip():
            block: dict[str, Any] = {"type": "text", "text": text}
            if isinstance(part.get("cache_control"), dict):
                block["cache_control"] = part["cache_control"]
            return block
        return None

    if part_type == "image":
        source = part.get("source")
        if isinstance(source, dict):
            return {"type": "image", "source": source}
        return None

    if part_type in {"image_url", "input_image"}:
        image_ref = part.get("image_url")
        if isinstance(image_ref, dict):
            url = image_ref.get("url")
        else:
            url = image_ref
        if not isinstance(url, str) or not url:
            return None
        if url.startswith("data:") and ";base64," in url:
            media_type, data = url[5:].split(";base64,", 1)
            return {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": media_type or "image/png",
                    "data": data,
                },
            }
        return {"type": "image", "source": {"type": "url", "url": url}}

    # Already-native blocks that are valid on the request path.
    if part_type in {"tool_result", "tool_use"}:
        return dict(part)
    return None


def _content_to_blocks(content: Any, *, empty_text: str) -> list[dict[str, Any]]:
    # The placeholder is only emitted when it is itself non-empty. A blank
    # ``empty_text`` (the assistant / system path) yields NO block, so this
    # function never produces an empty text block: the assistant caller falls
    # back to its own non-empty "(empty)" placeholder, and the system path
    # simply omits it. Non-blank placeholders (user, tool_result) are kept.
    def _placeholder() -> list[dict[str, Any]]:
        return [{"type": "text", "text": empty_text}] if empty_text.strip() else []

    if isinstance(content, list):
        blocks = [
            block for block in (_content_part_to_anthropic(part) for part in content)
            if block is not None
        ]
        return blocks or _placeholder()
    if content is None:
        return _placeholder()
    text = str(content)
    if not text.strip():
        return _placeholder()
    return [{"type": "text", "text": text}]


def _apply_message_cache_control(blocks: list[dict[str, Any]], msg: dict[str, Any]) -> None:
    marker = msg.get("cache_control")
    if not isinstance(marker, dict):
        return
    # A thinking block takes no cache marker.
    for block in reversed(blocks):
        if block.get("type") not in _THINKING_TYPES:
            block["cache_control"] = marker
            return


def _assistant_message_to_anthropic(
    msg: dict[str, Any],
    thinking: tuple[list[dict[str, Any]], list[str]] | None = None,
) -> dict[str, Any]:
    text_blocks: list[dict[str, Any]] = []
    content = msg.get("content")
    if content not in (None, ""):
        text_blocks.extend(_content_to_blocks(content, empty_text=""))

    tool_blocks: list[dict[str, Any]] = []
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        tool_blocks.append({
            "type": "tool_use",
            "id": str(tc.get("id") or f"toolu_{len(text_blocks) + len(tool_blocks)}"),
            "name": name,
            "input": _parse_args(fn.get("arguments")),
        })

    if thinking is None:
        blocks = text_blocks + tool_blocks
    else:
        blocks = _laid_out(thinking, text_blocks, tool_blocks)
    if not any(block.get("type") not in _THINKING_TYPES for block in blocks):
        blocks.append({"type": "text", "text": "(empty)"})
    _apply_message_cache_control(blocks, msg)
    return {"role": "assistant", "content": blocks}


def _laid_out(
    thinking: tuple[list[dict[str, Any]], list[str]],
    text_blocks: list[dict[str, Any]],
    tool_blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """The assistant's blocks in the order the model wrote them: a thinking
    block is checked against everything before it."""
    items, layout = thinking
    pending_items = list(items)
    tools = {block["id"]: block for block in tool_blocks}
    out: list[dict[str, Any]] = []
    text_placed = False
    for token in layout:
        if token == "t" and pending_items:
            out.append(pending_items.pop(0))
        elif token == "x" and not text_placed:
            out.extend(text_blocks)
            text_placed = True
        elif token.startswith("u:") and token[2:] in tools:
            out.append(tools.pop(token[2:]))
    out.extend(pending_items)
    if not text_placed:
        # Text the layout did not place goes after the leading thinking.
        lead = 0
        while lead < len(out) and out[lead].get("type") in _THINKING_TYPES:
            lead += 1
        out[lead:lead] = text_blocks
    out.extend(block for block in tool_blocks if block["id"] in tools)
    return out


def _append_tool_result(result: list[dict[str, Any]], msg: dict[str, Any]) -> None:
    content = msg.get("content")
    if isinstance(content, list):
        result_content: Any = _content_to_blocks(content, empty_text="(no output)")
    elif content is None or (isinstance(content, str) and not content.strip()):
        result_content = "(no output)"
    else:
        result_content = content if isinstance(content, str) else json.dumps(content)

    tool_result = {
        "type": "tool_result",
        "tool_use_id": str(msg.get("tool_call_id") or ""),
        "content": result_content,
    }
    if isinstance(msg.get("cache_control"), dict):
        tool_result["cache_control"] = msg["cache_control"]

    if (
        result
        and result[-1].get("role") == "user"
        and isinstance(result[-1].get("content"), list)
        and result[-1]["content"]
        and isinstance(result[-1]["content"][0], dict)
        and result[-1]["content"][0].get("type") == "tool_result"
    ):
        result[-1]["content"].append(tool_result)
    else:
        result.append({"role": "user", "content": [tool_result]})


def _messages_to_anthropic(
    messages: list[dict[str, Any]],
    thinking: list[tuple[list[dict[str, Any]], list[str]] | None] | None = None,
) -> tuple[list[dict[str, Any]] | None, list[dict[str, Any]]]:
    """``thinking`` (aligned with ``messages``) holds the blocks to send back
    with each assistant message."""
    system_blocks: list[dict[str, Any]] = []
    out: list[dict[str, Any]] = []

    for position, msg in enumerate(messages):
        if not isinstance(msg, dict):
            continue
        role = msg.get("role")
        if role == "system":
            blocks = _content_to_blocks(msg.get("content"), empty_text="")
            _apply_message_cache_control(blocks, msg)
            system_blocks.extend(blocks)
        elif role == "user":
            blocks = _content_to_blocks(msg.get("content"), empty_text="(empty message)")
            _apply_message_cache_control(blocks, msg)
            out.append({"role": "user", "content": blocks})
        elif role == "assistant":
            replay = thinking[position] if thinking is not None and position < len(thinking) else None
            out.append(_assistant_message_to_anthropic(msg, replay))
        elif role == "tool":
            _append_tool_result(out, msg)

    return (system_blocks or None), out


def _tools_to_anthropic(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
    if not tools:
        return None
    converted: list[dict[str, Any]] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        fn = tool.get("function") if isinstance(tool.get("function"), dict) else None
        if not fn:
            continue
        name = fn.get("name")
        if not isinstance(name, str) or not name:
            continue
        params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {
            "type": "object",
            "properties": {},
        }
        converted.append({
            "name": name,
            "description": str(fn.get("description") or ""),
            "input_schema": params,
        })
    return converted or None


def _tool_choice_to_anthropic(tool_choice: str | None) -> dict[str, Any] | None:
    if tool_choice in (None, "auto"):
        return {"type": "auto"}
    if tool_choice == "required":
        return {"type": "any"}
    if tool_choice == "none":
        return {"type": "none"}
    if isinstance(tool_choice, str) and tool_choice:
        return {"type": "tool", "name": tool_choice}
    return None


def _usage_from_anthropic(data: dict[str, Any] | None) -> dict[str, int]:
    if not isinstance(data, dict):
        return {}
    prompt = int(data.get("input_tokens") or data.get("prompt_tokens") or 0)
    completion = int(data.get("output_tokens") or data.get("completion_tokens") or 0)
    cache_read = int(data.get("cache_read_input_tokens") or data.get("cache_read_tokens") or 0)
    cache_write = int(
        data.get("cache_creation_input_tokens") or data.get("cache_write_tokens") or 0
    )
    usage = {
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
    }
    if cache_read or cache_write:
        usage["cache_read_tokens"] = cache_read
        usage["cache_write_tokens"] = cache_write
    return usage


def _classify_anthropic_error(exc: Exception) -> str | None:
    if isinstance(exc, AnthropicAPIError):
        if exc.status_code in (401, 403):
            return "auth_error"
        if exc.status_code == 429:
            return "rate_limit"
        if exc.status_code in (500, 502, 503, 504, 529):
            return "overload"
    if isinstance(exc, (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError)):
        return "overload"
    return classify_error(str(exc))


class AnthropicProvider(LLMProvider):
    """LLM provider for Anthropic's native Messages API."""

    def __init__(
        self,
        api_key: str | None = None,
        api_base: str | None = None,
        default_model: str = "claude-haiku-4-5",
        fallback_keys: list[str] | None = None,
        provider_name: str = "anthropic",
        request_timeout_seconds: float | None = None,
    ):
        super().__init__(api_key, api_base)
        self.default_model = default_model
        self.provider_name = provider_name
        self._base_url = _normalize_base_url(api_base)

        _env = os.getenv("FLOWLY_LLM_TIMEOUT_SECONDS")
        self.request_timeout_seconds = (
            float(_env) if _env
            else float(request_timeout_seconds) if request_timeout_seconds
            else 120.0
        )
        _stream_env = os.getenv("FLOWLY_LLM_STREAM_TIMEOUT_SECONDS")
        self.stream_timeout_seconds = (
            float(_stream_env) if _stream_env
            else self.request_timeout_seconds
        )

        all_keys: list[str] = []
        if api_key and api_key.strip():
            all_keys.append(api_key.strip())
        if fallback_keys:
            all_keys.extend(k.strip() for k in fallback_keys if k and k.strip() != api_key)
        if not all_keys:
            raise ValueError("AnthropicProvider needs a non-empty api_key.")

        self.api_key = all_keys[0]
        self._rotator: KeyRotator | None = None
        if len(all_keys) > 1:
            from flowly.audit.logger import get_audit_logger
            audit = get_audit_logger()
            self._rotator = KeyRotator(
                keys=all_keys,
                provider=provider_name,
                on_rotate=lambda prov, reason, fi, ti: audit.log_key_rotation(
                    provider=prov, reason=reason, key_index_from=fi, key_index_to=ti
                ),
            )

    def _headers(self, api_key: str | None = None) -> dict[str, str]:
        return {
            "x-api-key": api_key or self.api_key or "",
            "anthropic-version": _ANTHROPIC_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
        }

    def _redact(self, text: str) -> str:
        result = text
        if self.api_key and len(self.api_key) > 8:
            result = result.replace(self.api_key, "***")
        if self._rotator:
            for state in self._rotator._states:  # type: ignore[attr-defined]
                key = state.key
                if key and len(key) > 8:
                    result = result.replace(key, "***")
        return result

    def _error_response(self, exc: Exception) -> LLMResponse:
        message = self._redact(str(exc))
        logger.error("Anthropic call error: {}", message)
        return LLMResponse(
            content=f"Error calling LLM: {message}",
            finish_reason="error",
            error_info=error_info_from_exception(exc),
        )

    def _prepare_model(self, model: str | None) -> str:
        return _strip_known_prefixes((model or self.default_model).strip())

    def _build_payload(
        self,
        *,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None,
        model: str | None,
        max_tokens: int,
        temperature: float,
        tool_choice: str | None,
        stream: bool = False,
        effort: str = "",
    ) -> dict[str, Any]:
        resolved_model = self._prepare_model(model)
        # The agent's effort, lowered to the nearest level the model takes
        # (any other level answers 400), and thinking switched as the family
        # takes it (effort.anthropic_request).
        thinking_fields, thinks = anthropic_request(resolved_model, effort)
        # Thinking blocks go back only to a model that will think, on
        # Anthropic's own API (the one that verifies them).
        replay: list[tuple[list[dict[str, Any]], list[str]] | None] | None = None
        if thinks and self._verifies_thinking:
            replay = [
                _replayed_thinking(msg.get(PROVIDER_REPLAY_KEY), resolved_model) if isinstance(msg, dict) else None
                for msg in messages
            ]
        prepared = _strip_internal_keys(messages)
        if is_cacheable_model(resolved_model):
            prepared = apply_cache_control(prepared)
        system, anthropic_messages = _messages_to_anthropic(prepared, replay)

        payload: dict[str, Any] = {
            "model": resolved_model,
            "messages": anthropic_messages,
            "max_tokens": max_tokens,
        }
        # Thinking takes no temperature, and newer models take none at all.
        if not thinks and anthropic_takes_sampling(resolved_model):
            payload["temperature"] = temperature
        if system:
            payload["system"] = system
        anthropic_tools = _tools_to_anthropic(tools)
        if anthropic_tools:
            payload["tools"] = anthropic_tools
            choice = _tool_choice_to_anthropic(tool_choice)
            if choice:
                payload["tool_choice"] = choice
        if stream:
            payload["stream"] = True
        payload.update(copy.deepcopy(thinking_fields))
        return payload

    @property
    def _verifies_thinking(self) -> bool:
        """Anthropic's own API: the one that verifies thinking signatures."""
        host = (urlparse(self._base_url).hostname or "").lower()
        return host == "api.anthropic.com"

    @staticmethod
    def _replayed_blocks(payload: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            block
            for message in payload.get("messages") or []
            if message.get("role") == "assistant"
            for block in message.get("content") or []
            if isinstance(block, dict) and block.get("type") in _THINKING_TYPES
        ]

    def _without_refused_thinking(self, payload: dict[str, Any], exc: Exception) -> bool:
        """True when ``exc`` refused the thinking blocks ``payload`` carried:
        they are remembered and taken out of it, to be sent once more."""
        blocks = self._replayed_blocks(payload)
        if not blocks or not _thinking_refused(exc):
            return False
        _remember_refused(blocks)
        for message in payload.get("messages") or []:
            if message.get("role") != "assistant" or not isinstance(message.get("content"), list):
                continue
            kept = [block for block in message["content"] if block.get("type") not in _THINKING_TYPES]
            message["content"] = kept or [{"type": "text", "text": "(empty)"}]
        logger.warning(
            "[LLM] {} refused {} replayed thinking block(s); sending again without them",
            payload.get("model"), len(blocks),
        )
        return True

    async def _raise_for_error(self, response: httpx.Response) -> None:
        if response.status_code < 400:
            return
        error_code = None
        error_type = None
        try:
            data = response.json()
            error = data.get("error") if isinstance(data, dict) else None
            if isinstance(error, dict):
                detail = str(error.get("message") or error.get("type") or response.text)
                error_code = error.get("code")
                error_type = error.get("type")
            else:
                detail = response.text
        except Exception:
            detail = response.text
        raise AnthropicAPIError(
            response.status_code,
            self._redact(detail[:500]),
            code=str(error_code) if error_code is not None else None,
            error_type=str(error_type) if error_type is not None else None,
        )

    async def chat(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None,
        model: str | None = None,
        max_tokens: int = 4096,
        temperature: float = 0.7,
        tool_choice: str = "auto",
        timeout: float | None = None,
        purpose: str | None = None,
        reasoning: bool | None = None,
    ) -> LLMResponse:
        del purpose
        payload = self._build_payload(
            messages=messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            tool_choice=tool_choice,
            effort=self.turn_effort(reasoning),
        )
        request_timeout = timeout or self.request_timeout_seconds
        url = f"{self._base_url}/messages"

        max_attempts = self._rotator.key_count() if self._rotator else 1
        last_exc: Exception | None = None
        for attempt in range(max_attempts):
            current_key = self._rotator.current_key() if self._rotator else self.api_key
            try:
                async with httpx.AsyncClient(timeout=request_timeout) as client:
                    response = await client.post(url, json=payload, headers=self._headers(current_key))
                    try:
                        await self._raise_for_error(response)
                    except AnthropicAPIError as refused:
                        if not self._without_refused_thinking(payload, refused):
                            raise
                        response = await client.post(url, json=payload, headers=self._headers(current_key))
                        await self._raise_for_error(response)
                return self._parse_response(response.json(), payload["model"])
            except Exception as exc:
                last_exc = exc
                reason = _classify_anthropic_error(exc)
                if reason and self._rotator and attempt < max_attempts - 1:
                    logger.warning(
                        "Anthropic call failed ({}), rotating key (attempt {}/{}): {}",
                        reason,
                        attempt + 1,
                        max_attempts,
                        self._redact(str(exc))[:120],
                    )
                    self._rotator.rotate(reason=reason)
                    continue
                break

        assert last_exc is not None
        return self._error_response(last_exc)

    def _parse_response(self, data: dict[str, Any], model: str = "") -> LLMResponse:
        if not isinstance(data, dict):
            return LLMResponse(content="Error calling LLM: malformed Anthropic response", finish_reason="error")

        text_parts: list[str] = []
        tool_calls: list[ToolCallRequest] = []
        thinking = _ThinkingCollector()
        for block in data.get("content") or []:
            if not isinstance(block, dict):
                continue
            thinking.start(block)
            block_type = block.get("type")
            if block_type == "text":
                text = block.get("text")
                if isinstance(text, str):
                    text_parts.append(text)
            elif block_type == "tool_use":
                tool_calls.append(ToolCallRequest(
                    id=str(block.get("id") or f"toolu_{len(tool_calls)}"),
                    name=str(block.get("name") or ""),
                    arguments=_parse_args(block.get("input")),
                ))

        stop_reason = str(data.get("stop_reason") or "end_turn")
        return LLMResponse(
            content="".join(text_parts) or None,
            tool_calls=tool_calls,
            finish_reason=_STOP_REASON_MAP.get(stop_reason, stop_reason or "stop"),
            usage=_usage_from_anthropic(data.get("usage")),
            provider_replay=thinking.replay(model) if model else {},
        )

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
        payload = self._build_payload(
            messages=messages,
            tools=tools,
            model=model,
            max_tokens=max_tokens,
            temperature=temperature,
            tool_choice=tool_choice,
            stream=True,
            effort=self.turn_effort(reasoning),
        )
        current_key = self._rotator.current_key() if self._rotator else self.api_key
        url = f"{self._base_url}/messages"

        tool_call_accum: dict[int, dict[str, Any]] = {}
        previews = ToolPreviewSnapshots()
        thinking = _ThinkingCollector()
        finish_reason = ""
        usage: dict[str, int] = {}

        try:
            async with httpx.AsyncClient(timeout=self.stream_timeout_seconds) as client:
                # Refused replayed thinking is taken out and the request sent
                # once more, before anything was streamed.
                for attempt in range(2):
                    async with client.stream(
                        "POST",
                        url,
                        json=payload,
                        headers=self._headers(current_key),
                    ) as response:
                        if response.status_code >= 400:
                            await response.aread()
                            try:
                                await self._raise_for_error(response)
                            except AnthropicAPIError as refused:
                                if attempt == 0 and self._without_refused_thinking(payload, refused):
                                    continue
                                raise

                        async for raw_line in response.aiter_lines():
                            line = raw_line.strip()
                            if not line or not line.startswith("data:"):
                                continue
                            raw_data = line[len("data:"):].strip()
                            if not raw_data or raw_data == "[DONE]":
                                continue
                            try:
                                event = json.loads(raw_data)
                            except json.JSONDecodeError:
                                continue
                            if not isinstance(event, dict):
                                continue

                            event_type = event.get("type")
                            if event_type == "message_start":
                                usage.update(_usage_from_anthropic(
                                    (event.get("message") or {}).get("usage")
                                    if isinstance(event.get("message"), dict) else None
                                ))
                            elif event_type == "content_block_start":
                                index = int(event.get("index") or 0)
                                block = event.get("content_block")
                                if isinstance(block, dict):
                                    thinking.start(block, index)
                                if isinstance(block, dict) and block.get("type") == "tool_use":
                                    initial_input = block.get("input")
                                    tool_call_accum[index] = {
                                        "id": str(block.get("id") or f"toolu_{index}"),
                                        "name": str(block.get("name") or ""),
                                        "arguments_str": (
                                            json.dumps(initial_input)
                                            if isinstance(initial_input, dict) and initial_input else ""
                                        ),
                                    }
                                    entry = tool_call_accum[index]
                                    preview = previews.update(index, entry["id"], entry["name"], entry["arguments_str"])
                                    if preview is not None:
                                        yield LLMResponse(content=None, finish_reason="", tool_call_previews=[preview])
                            elif event_type == "content_block_delta":
                                index = int(event.get("index") or 0)
                                delta = event.get("delta")
                                if not isinstance(delta, dict):
                                    continue
                                delta_type = delta.get("type")
                                thinking.delta(index, delta)
                                if delta_type == "text_delta":
                                    text = delta.get("text")
                                    if isinstance(text, str) and text:
                                        yield LLMResponse(content=text, finish_reason="")
                                elif delta_type == "input_json_delta":
                                    partial = delta.get("partial_json")
                                    if isinstance(partial, str):
                                        entry = tool_call_accum.setdefault(
                                            index,
                                            {
                                                "id": f"toolu_{index}",
                                                "name": "",
                                                "arguments_str": "",
                                            },
                                        )
                                        entry["arguments_str"] += partial
                                        preview = previews.update(index, entry["id"], entry["name"], entry["arguments_str"])
                                        if preview is not None:
                                            yield LLMResponse(content=None, finish_reason="", tool_call_previews=[preview])
                            elif event_type == "message_delta":
                                delta = event.get("delta")
                                if isinstance(delta, dict) and delta.get("stop_reason"):
                                    finish_reason = _STOP_REASON_MAP.get(
                                        str(delta["stop_reason"]),
                                        str(delta["stop_reason"]),
                                    )
                                delta_usage = _usage_from_anthropic(event.get("usage"))
                                if delta_usage:
                                    usage.update({k: v for k, v in delta_usage.items() if v})
                            elif event_type == "error":
                                error = event.get("error")
                                detail = error.get("message") if isinstance(error, dict) else str(error)
                                yield self._error_response(RuntimeError(detail))
                                return
                    break
        except Exception as exc:
            yield self._error_response(exc)
            return

        final_usage = dict(usage)
        if final_usage:
            final_usage["total_tokens"] = (
                final_usage.get("prompt_tokens", 0)
                + final_usage.get("completion_tokens", 0)
            )

        if not finish_reason:
            yield self._error_response(RuntimeError("Stream ended before completion"))
            return

        tool_calls: list[ToolCallRequest] = []
        for index in sorted(tool_call_accum) if finish_reason in {"stop", "tool_calls"} else []:
            entry = tool_call_accum[index]
            try:
                arguments = json.loads(entry.get("arguments_str") or "{}")
                if not isinstance(arguments, dict) or not entry["name"]:
                    raise ValueError("Invalid tool arguments or missing tool name")
            except (json.JSONDecodeError, ValueError):
                # Still an error to a caller that only reads the finish reason;
                # the count lets the agent ask for the call again.
                unfinished = self._error_response(RuntimeError("Stream returned incomplete tool arguments"))
                unfinished.dropped_tool_calls = len(tool_call_accum)
                unfinished.usage = final_usage
                yield unfinished
                return
            tool_calls.append(ToolCallRequest(
                id=entry["id"],
                name=entry["name"],
                arguments=arguments,
            ))

        yield LLMResponse(
            content=None,
            tool_calls=tool_calls,
            finish_reason=finish_reason,
            usage=final_usage,
            provider_replay=thinking.replay(payload["model"]),
            # A reply cut at the limit keeps none of the calls it had begun.
            dropped_tool_calls=len(tool_call_accum) - len(tool_calls),
        )

    def get_default_model(self) -> str:
        return self.default_model
