"""Turn Claude Code's stream-json output into Flowly's messages and reply text.

Claude Code (``claude -p --output-format stream-json --verbose
--include-partial-messages``) writes one JSON event per line. The shapes below
were recorded from CLI 2.1.305 by ``scripts/claude_code_contract_probe.py``
into ``tests/fixtures/claude_code/``:

* ``stream_event`` with a ``content_block_delta`` / ``text_delta``: reply text
  as it is written (``partial_turn``).
* ``assistant``: a finished content block — ``text`` or ``tool_use``
  (``text_turn``, ``tool_turn``). An API error comes as an assistant event
  with an ``error`` field (``signed_out``: ``"authentication_failed"``).
* ``user`` with ``tool_result`` blocks: what a tool returned (``tool_turn``).
* ``rate_limit_event``: the plan's limit state (``text_turn``).
* ``result``: the turn's end, with ``session_id``, ``usage``, ``is_error`` and
  ``errors`` (``resume_missing``).

Tokens are counted per model call as they come, not only from ``result``: a
turn that is stopped never sends one. A call's input and cache counts come
with its ``message_start``; its final output count with its ``message_delta``
(the ``assistant`` event's count is the one of the moment its block ended,
lower). Each field keeps the highest count seen per message id, so a
repeated event counts nothing twice. When ``result`` comes it settles the
turn: each field becomes the higher of the two, which brings in what was not
streamed here (a Claude Code sub-agent's calls).

Events of Claude Code's own sub-agents carry a ``parent_tool_use_id``; only
the agent's own conversation is projected. ``system`` events tell the model
(``init``) and when Claude Code sums the conversation up (``status``,
``compact_boundary``: ``on_compaction``). Everything else is ignored.

Tool calls become OpenAI-shape message pairs in Flowly's transcript: an
assistant message with ``tool_calls``, then one ``tool`` message per result,
ids being Claude's ``tool_use`` ids. Claude Code's own tools are named
``claude_<name>`` (``Bash`` → ``claude_bash``); Flowly's tools, reached
through Flowly's MCP server, keep their Flowly names.
"""

from __future__ import annotations

import asyncio
import copy
import json
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Literal

from loguru import logger

#: The name Flowly's MCP server has in the config given to Claude Code. Not
#: plain "flowly": a person may have registered Flowly's MCP server in their
#: own Claude Code under that name.
FLOWLY_MCP_SERVER = "flowly-agent"
#: A projected tool result is cut here; Claude Code keeps the whole one.
MAX_RESULT_CHARS = 32_000
UNFINISHED_RESULT = "(Claude Code ended before this finished)"

ErrorKind = Literal["auth", "limit", "resume_missing", "other"]

# Classification, structured fields first. Sources:
# * assistant ``error`` values: ``authentication_failed`` recorded in
#   fixtures/claude_code/signed_out.jsonl; the others are the Agent SDK's
#   documented values for the same field (not reproducible on demand).
# * ``rate_limit_event.rate_limit_info.status == "rejected"``: the field is
#   recorded in text_turn.jsonl ("allowed"); "rejected" is its refusal value.
# * ``result.errors`` "No conversation found with session ID":
#   fixtures/claude_code/resume_missing.jsonl.
_ASSISTANT_ERROR_KINDS: dict[str, ErrorKind] = {
    "authentication_failed": "auth",
    "rate_limit": "limit",
    "billing_error": "limit",
}
_RESUME_MISSING_TEXT = "No conversation found with session ID"


@dataclass
class ClaudeTurnResult:
    #: Reply text after the last tool call; on an error, what was written before it.
    final_text: str
    session_id: str | None
    usage: dict[str, int] = field(default_factory=dict)
    error_kind: ErrorKind | None = None
    error_text: str = ""
    #: When the plan's limit resets (epoch seconds), if Claude Code said.
    resets_at: int | None = None
    #: The owner stopped the turn (set by the session, never an error).
    cancelled: bool = False
    #: The model Claude Code said it runs (its ``init`` event), if it said.
    model: str = ""
    #: Tokens the last model call held, and the size of the model's context; 0: not said.
    context_used: int = 0
    context_window: int = 0


def flowly_tool_name(claude_name: str) -> str:
    """The name a Claude Code tool has in Flowly's transcript."""
    name = str(claude_name or "")
    if name.startswith("mcp__"):
        _, _, rest = name.partition("mcp__")
        server, _, tool = rest.partition("__")
        if server == FLOWLY_MCP_SERVER and tool:
            return tool
        return f"claude_mcp_{server}_{tool}" if tool else f"claude_mcp_{server}"
    return f"claude_{name.lower()}"


def _result_text(content: Any) -> str:
    """A ``tool_result``'s content as plain text."""
    if isinstance(content, str):
        text = content
    elif isinstance(content, list):
        parts = []
        for block in content:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                parts.append(str(block.get("text") or ""))
            elif kind == "image":
                parts.append("[image]")
            elif kind == "tool_reference":
                parts.append(f"[tool {block.get('tool_name') or ''}]")
        text = "\n".join(p for p in parts if p)
    elif content is None:
        text = ""
    else:
        text = json.dumps(content, ensure_ascii=False)
    if len(text) > MAX_RESULT_CHARS:
        text = text[:MAX_RESULT_CHARS] + f"\n… ({len(text) - MAX_RESULT_CHARS} more characters)"
    return text


def _tool_result_media(name: str, content: Any, text: str) -> list[str]:
    """The pictures a tool result carries, kept for its row (flowly.agent.tool_media).

    Claude Code passes a picture a tool returned (its own Read of an image, an
    MCP server's render, Flowly's screenshot) as a base64 ``image`` block,
    which the transcript text only marks ``[image]``.
    """
    from flowly.agent.tool_media import MAX_TOOL_MEDIA, store_base64_image, tool_media

    paths: list[str] = []
    for block in content if isinstance(content, list) else []:
        if len(paths) >= MAX_TOOL_MEDIA:
            break
        source = block.get("source") if isinstance(block, dict) and block.get("type") == "image" else None
        if isinstance(source, dict) and source.get("type") == "base64":
            kept = store_base64_image(source.get("data"))
            if kept and kept not in paths:
                paths.append(kept)
    for path in tool_media(name, text):
        if len(paths) >= MAX_TOOL_MEDIA:
            break
        if path not in paths:
            paths.append(path)
    return paths


def _usage(data: Any) -> dict[str, int]:
    from flowly.providers.anthropic_provider import _usage_from_anthropic

    return _usage_from_anthropic(data if isinstance(data, dict) else None)


#: Anthropic's usage fields a model call reports, as Claude Code passes them on.
_RAW_USAGE_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def _raw_counts(data: Any) -> dict[str, int]:
    if not isinstance(data, dict):
        return {}
    counts: dict[str, int] = {}
    for key in _RAW_USAGE_KEYS:
        value = data.get(key)
        if type(value) is int and value > 0:
            counts[key] = value
    return counts


def _higher(a: dict[str, int], b: dict[str, int]) -> dict[str, int]:
    return {key: max(a.get(key, 0), b.get(key, 0)) for key in _RAW_USAGE_KEYS if a.get(key) or b.get(key)}


class ClaudeCodeProjector:
    """Feed it Claude Code's events in order; ``finish`` gives the turn's result.

    ``on_text`` gets reply text as it arrives (for the live stream);
    ``on_message`` gets each Flowly transcript message (tool call pairs).
    ``on_calls`` gets the calls Claude Code is making, before they have a
    result: the transcript message that holds them comes only with the first
    result, so that calls made together stay in one message.
    """

    def __init__(
        self,
        on_text: Callable[[str], Awaitable[None]],
        on_message: Callable[[dict], Awaitable[None]],
        on_session: Callable[[str], None] | None = None,
        *,
        on_usage: Callable[[dict[str, int]], Awaitable[None]] | None = None,
        on_calls: Callable[[list[dict]], Awaitable[None]] | None = None,
        on_compaction: Callable[..., Awaitable[None]] | None = None,
    ) -> None:
        self._on_text = on_text
        self._on_calls = on_calls
        self._on_message = on_message
        # Told the tokens spent as they come, each once (Flowly's usage keys).
        self._on_usage = on_usage
        # Told when Claude Code sums its conversation up: "started", then "completed" or "failed".
        self._on_compaction = on_compaction
        self._calls: dict[str, dict[str, int]] = {}  # message id -> highest counts seen
        self._reported: dict[str, int] = {}
        # Told the session id once, as soon as an event carries it.
        self._on_session = on_session
        self.session_id: str | None = None
        self.model = ""
        self._text_since_tools: list[str] = []
        self._pending_text: list[str] = []
        self._pending_calls: list[dict] = []
        self._open_calls: dict[str, str] = {}  # tool_use id -> Flowly name
        self._streamed_ids: set[str] = set()
        self._current_message_id: str | None = None
        self._result: dict | None = None
        self._assistant_error: str | None = None
        self._assistant_error_text = ""
        self._limit_rejected = False
        self._resets_at: int | None = None

    @property
    def streamed_any_text(self) -> bool:
        return bool(self._streamed_ids)

    async def feed(self, event: dict) -> None:
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        if event.get("session_id") and not self.session_id:
            self.session_id = str(event["session_id"])
            if self._on_session is not None:
                try:
                    self._on_session(self.session_id)
                except Exception:  # noqa: BLE001 — bookkeeping never fails the turn
                    logger.opt(exception=True).warning("[ClaudeCode] could not keep the session id")
        if event.get("type") == "system" and event.get("subtype") == "init" and isinstance(event.get("model"), str):
            self.model = event["model"]
        if kind == "rate_limit_event":
            self._read_limit(event.get("rate_limit_info"))
            return
        if kind == "result":
            self._result = event
            if event.get("session_id"):
                self.session_id = str(event["session_id"])
            await self._report()
            return
        if event.get("parent_tool_use_id"):
            return  # a Claude Code sub-agent's own conversation
        if kind == "stream_event":
            await self._stream(event.get("event") or {})
        elif kind == "system":
            await self._summary(event)
        elif kind == "assistant":
            await self._assistant(event)
        elif kind == "user":
            await self._tool_results(event)

    async def _summary(self, event: dict) -> None:
        """``status`` (``compacting``, a failed ``compact_result``) and ``compact_boundary``."""
        if self._on_compaction is None:
            return
        if event.get("subtype") == "compact_boundary":
            facts = event.get("compact_metadata") if isinstance(event.get("compact_metadata"), dict) else {}
            before, after = (value if type(value) is int and value > 0 else 0
                             for value in (facts.get("pre_tokens"), facts.get("post_tokens")))
            await self._flush_calls()
            await self._on_compaction("completed", before=before, after=after)
        elif event.get("subtype") == "status" and event.get("status") == "compacting":
            await self._on_compaction("started")
        elif event.get("subtype") == "status" and event.get("compact_result") == "failed":
            await self._on_compaction("failed")

    def _read_limit(self, info: Any) -> None:
        if not isinstance(info, dict):
            return
        resets = info.get("resetsAt")
        if isinstance(resets, (int, float)) and resets > 0:
            self._resets_at = int(resets)
        if info.get("status") == "rejected":
            self._limit_rejected = True

    async def _stream(self, ev: dict) -> None:
        if ev.get("type") == "message_start":
            message = ev.get("message") or {}
            self._current_message_id = str(message.get("id") or "") or None
            await self._count(self._current_message_id, message.get("usage"))
            return
        if ev.get("type") == "message_delta":
            await self._count(self._current_message_id, ev.get("usage"))
            return
        if ev.get("type") != "content_block_delta":
            return
        delta = ev.get("delta") or {}
        if delta.get("type") == "text_delta" and delta.get("text"):
            if self._current_message_id:
                self._streamed_ids.add(self._current_message_id)
            await self._on_text(str(delta["text"]))

    async def _assistant(self, event: dict) -> None:
        message = event.get("message") or {}
        if event.get("error"):
            self._assistant_error = str(event["error"])
            self._assistant_error_text = " ".join(
                str(b.get("text") or "") for b in message.get("content") or []
                if isinstance(b, dict) and b.get("type") == "text"
            ).strip()
            return
        message_id = str(message.get("id") or "")
        await self._count(message_id or None, message.get("usage"))
        for block in message.get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "text" and block.get("text"):
                text = str(block["text"])
                self._pending_text.append(text)
                self._text_since_tools.append(text)
                if message_id not in self._streamed_ids:
                    await self._on_text(text)
            elif block.get("type") == "tool_use" and block.get("id"):
                name = flowly_tool_name(str(block.get("name") or ""))
                self._pending_calls.append({
                    "id": str(block["id"]),
                    "type": "function",
                    "function": {
                        "name": name,
                        "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False),
                    },
                })
                self._open_calls[str(block["id"])] = name
                self._text_since_tools = []
                await self._tell_calls()

    async def _tell_calls(self) -> None:
        # While a call of an earlier message still runs, these wait for their
        # own message: a new message's calls close the ones shown before it.
        if self._on_calls is None or len(self._open_calls) != len(self._pending_calls):
            return
        try:
            await self._on_calls(copy.deepcopy(self._pending_calls))
        except Exception:  # noqa: BLE001 — showing a call never fails the turn
            logger.opt(exception=True).warning("[ClaudeCode] could not show a running call")

    async def _flush_calls(self) -> None:
        if not self._pending_calls:
            return
        text = "".join(self._pending_text).strip()
        await self._on_message({
            "role": "assistant",
            "content": text or None,
            "tool_calls": self._pending_calls,
        })
        self._pending_calls = []
        self._pending_text = []

    async def _tool_results(self, event: dict) -> None:
        content = (event.get("message") or {}).get("content")
        if not isinstance(content, list):
            return
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "tool_result":
                continue
            call_id = str(block.get("tool_use_id") or "")
            name = self._open_calls.pop(call_id, None)
            if name is None:
                continue
            await self._flush_calls()
            text = _result_text(block.get("content"))
            if block.get("is_error"):
                text = f"Error: {text}" if text else "Error"
            message = {"role": "tool", "tool_call_id": call_id, "name": name, "content": text}
            try:
                media = await asyncio.to_thread(_tool_result_media, name, block.get("content"), text)
            except Exception:  # noqa: BLE001 — a row's pictures never fail the turn
                logger.opt(exception=True).warning("[ClaudeCode] could not keep a tool's pictures")
                media = []
            if media:
                message["media"] = media
            await self._on_message(message)

    def usage(self) -> dict[str, int]:
        """The turn's tokens so far, in Flowly's keys (see the module's note)."""
        counted: dict[str, int] = {}
        for counts in self._calls.values():
            for key, value in counts.items():
                counted[key] = counted.get(key, 0) + value
        if self._result is not None:
            counted = _higher(counted, _raw_counts(self._result.get("usage")))
        return _usage(counted) if counted else {}

    async def _count(self, message_id: str | None, data: Any) -> None:
        counts = _raw_counts(data)
        if not message_id or not counts:
            return
        self._calls[message_id] = _higher(self._calls.get(message_id, {}), counts)
        await self._report()

    async def _report(self) -> None:
        if self._on_usage is None:
            return
        now = self.usage()
        spent = {key: value - self._reported.get(key, 0) for key, value in now.items()
                 if value > self._reported.get(key, 0)}
        if not spent:
            return
        self._reported.update({key: now[key] for key in spent})
        try:
            await self._on_usage(spent)
        except Exception:  # noqa: BLE001 — counting never fails the turn
            logger.opt(exception=True).warning("[ClaudeCode] could not count the turn's tokens")

    async def close_open_calls(self) -> None:
        """Give every call still waiting a result, so the transcript stays valid."""
        await self._flush_calls()
        for call_id, name in list(self._open_calls.items()):
            await self._on_message({
                "role": "tool", "tool_call_id": call_id, "name": name, "content": UNFINISHED_RESULT,
            })
        self._open_calls.clear()

    def finish(self, returncode: int | None, stderr_tail: list[str]) -> ClaudeTurnResult:
        """The turn's result once Claude Code has exited (call ``close_open_calls`` first)."""
        result = self._result or {}
        usage = self.usage()
        text = "".join(self._text_since_tools).strip()
        if not result.get("is_error") and isinstance(result.get("result"), str) and result["result"].strip():
            text = result["result"].strip()
        kind, error_text = self._classify(result, returncode, stderr_tail)
        return ClaudeTurnResult(
            final_text=text,
            session_id=self.session_id,
            usage=usage,
            error_kind=kind,
            error_text=error_text,
            resets_at=self._resets_at if kind == "limit" else None,
            model=self.model,
            context_used=self._context_used(),
            context_window=self._context_window(),
        )

    def _context_used(self) -> int:
        """The tokens the conversation's last model call held: what it read and what it wrote."""
        if not self._calls:
            return 0
        return sum(next(reversed(self._calls.values())).values())

    def _context_window(self) -> int:
        """The size of the model's context, from the turn's result; 0 when it does not say."""
        rows = (self._result or {}).get("modelUsage")
        if not isinstance(rows, dict):
            return 0
        # Claude Code also names the small models it used on the side.
        row = rows.get(self.model) if self.model in rows else (next(iter(rows.values())) if len(rows) == 1 else None)
        window = row.get("contextWindow") if isinstance(row, dict) else None
        return window if type(window) is int and window > 0 else 0

    def _classify(self, result: dict, returncode: int | None, stderr_tail: list[str]) -> tuple[ErrorKind | None, str]:
        if result and not result.get("is_error") and self._assistant_error is None:
            return None, ""
        errors = [str(e) for e in result.get("errors") or [] if e]
        if any(_RESUME_MISSING_TEXT in e for e in errors) or any(
            _RESUME_MISSING_TEXT in line for line in stderr_tail
        ):
            return "resume_missing", (errors or stderr_tail)[0]
        if self._assistant_error in _ASSISTANT_ERROR_KINDS:
            return _ASSISTANT_ERROR_KINDS[self._assistant_error], self._assistant_error_text
        if self._limit_rejected:
            return "limit", ""
        if result:
            detail = errors[0] if errors else str(result.get("result") or self._assistant_error_text or "")
            return "other", detail.strip()
        tail = next((line for line in stderr_tail if line.strip()), "")
        return "other", tail.strip() or f"Claude Code exited ({returncode})"
