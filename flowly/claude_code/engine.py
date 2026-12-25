"""Run an agent's whole turn on Claude Code.

When an agent's provider is Claude Code, ``AgentLoop._run_llm_tool_loop``
hands the turn here instead of calling a model: Claude Code plans, calls its
own tools and Flowly's, and writes the reply. Flowly keeps what is Flowly's:

* the agent: Flowly's system prompt goes to Claude Code as an appended
  system prompt file, so the agent keeps its name, memory and manner;
* the conversation: Claude Code's own conversation is resumed turn after
  turn (``provider_continuity``); when it is gone, a new one starts with a
  text summary of Flowly's history;
* the transcript: every Claude Code tool call and result becomes a Flowly
  call/result pair, live on every client and saved with the turn;
* the owner's say: Claude Code's permission prompts become approval cards
  (``flowly.claude_code.approvals``); a turn the owner allowed no tools runs
  with none, Claude Code's own included;
* Flowly's tools: web, skills, media, board, the agent's memory and the
  owner's workflows reach Claude Code through a grant that lives only for this
  turn. The grant carries the turn's context, so the ``workflow`` tool knows
  whether the owner wrote the turn, and a workflow step's trial refuses
  Flowly's outward tools, as in Flowly's own loop;
* a trial run of a workflow: Claude Code's own tools (Bash, Write, WebFetch…)
  never pass through Flowly, so nothing can hold them inside this computer. A
  trial step on a turn with tools is refused before Claude Code starts.

Errors become a short reply and an ``error_out`` card, like a provider's.
"""

from __future__ import annotations

import copy
import json
import time
from contextlib import AsyncExitStack
from datetime import datetime
from typing import Any, Awaitable, Callable

from loguru import logger

from flowly.agent.delegation import current_turn
from flowly.claude_code.approvals import build_permission_callback, current_permission_flags
from flowly.claude_code.availability import (
    SANDBOXED_MESSAGE,
    SANDBOXED_TITLE,
    claude_bin_for,
    sandboxed,
)
from flowly.claude_code.projector import UNFINISHED_RESULT, ClaudeTurnResult
from flowly.claude_code.session import TurnRequest, run_turn
from flowly.group_talk import CLAUDE_CODE_TALK_TOOLS, talk_permission
from flowly.integrations.model_catalog import _CLAUDE_CODE_EFFORTS
from flowly.providers.anthropic_provider import _content_part_to_anthropic
from flowly.providers.claude_code_provider import ClaudeCodeProvider, claude_code_model_fits
from flowly.providers.effort import clamp_effort
from flowly.workflows.step_binding import current_step

#: ``provider_continuity["provider"]`` of a Claude Code conversation; its
#: ``continuity_id`` is Claude Code's session id.
CONTINUITY_PROVIDER = "claude_code"
SEED_MESSAGES = 40
SEED_CHARS = 24_000
DETAIL_CHARS = 200
#: How long the owner has to answer a prompt when the exec settings say nothing.
DEFAULT_APPROVAL_TIMEOUT_S = 120.0

NO_TRIAL_TITLE = "A trial run can't use Claude Code"
NO_TRIAL_MESSAGE = (
    "This agent runs on Claude Code, whose own tools can't be held back in a trial, so nothing ran. "
    "Run the workflow for real, or give this step an agent on another provider."
)

ENGINE_NOTE = (
    "# Running on Claude Code\n\n"
    "This turn runs inside Claude Code on the owner's own Claude plan. Flowly's own "
    "tools are the `flowly-agent` MCP server's tools (web, skills, media, board, your "
    "memory and the owner's workflows: `workflow`). A Flowly tool named above that is "
    "not in your tool list is not available on this turn: use Claude Code's own tools "
    "instead, or say what you cannot do."
)

Emit = Callable[[int, dict], Awaitable[None]]


def engine_provider(provider: Any) -> ClaudeCodeProvider | None:
    return provider if isinstance(provider, ClaudeCodeProvider) else None


# ── what Claude Code is given ─────────────────────────────────────────────


def _text_of(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(str(part.get("text") or "") for part in content
                         if isinstance(part, dict) and part.get("type") in ("text", "input_text", "output_text"))
    return "" if content is None else str(content)


def _leading_system(messages: list[dict]) -> int:
    count = 0
    for message in messages:
        if not isinstance(message, dict) or message.get("role") != "system":
            break
        count += 1
    return count


def system_prompt(messages: list[dict]) -> str:
    """Flowly's prompt for the turn: the leading run of system messages
    (stable prompt and this turn's guidance), then the engine note."""
    parts = [_text_of(m.get("content")).strip() for m in messages[:_leading_system(messages)]]
    return "\n\n".join([p for p in parts if p] + [ENGINE_NOTE])


def user_blocks(content: Any) -> list[dict]:
    """The turn's user content as Anthropic blocks (text and images only)."""
    parts = content if isinstance(content, list) else [content]
    blocks = []
    for part in parts:
        block = _content_part_to_anthropic(part)
        if block and block.get("type") in ("text", "image"):
            block.pop("cache_control", None)
            blocks.append(block)
    return blocks or [{"type": "text", "text": "(empty message)"}]


def seed_text(messages: list[dict]) -> str:
    """Flowly's earlier conversation as text, for a new Claude Code
    conversation: user and assistant words only, the latest first kept."""
    history = messages[_leading_system(messages):-1]
    lines = []
    for message in history[-SEED_MESSAGES:]:
        role = message.get("role") if isinstance(message, dict) else None
        if role not in ("user", "assistant"):
            continue
        text = _text_of(message.get("content")).strip()
        if text:
            lines.append(f"{'Owner' if role == 'user' else 'You'}: {text}")
    kept: list[str] = []
    size = 0
    for line in reversed(lines):
        if size + len(line) + 2 > SEED_CHARS:
            break
        kept.append(line)
        size += len(line) + 2
    return "\n\n".join(reversed(kept))


def resume_id(provider_state: dict | None) -> str | None:
    state = provider_state or {}
    session_id = state.get("continuity_id")
    if state.get("provider") == CONTINUITY_PROVIDER and isinstance(session_id, str) and session_id:
        return session_id
    return None


def engine_model(selected: str | None, provider: ClaudeCodeProvider) -> str:
    """The agent's model when Claude Code can run it, else Claude Code's own."""
    for model in (selected, getattr(provider.config, "model", "")):
        if model and claude_code_model_fits(model):
            return model
    return ""


def engine_effort(provider: ClaudeCodeProvider) -> str:
    effort = str(getattr(provider, "reasoning_effort", "") or "")
    return clamp_effort(effort, _CLAUDE_CODE_EFFORTS) if effort else ""


# ── errors ────────────────────────────────────────────────────────────────


def _resets(epoch: int | None) -> str:
    if not epoch:
        return "It resets by itself."
    when = datetime.fromtimestamp(epoch)
    shown = when.strftime("%H:%M") if when.date() == datetime.now().date() else when.strftime("%b %d, %H:%M")
    return f"It resets at {shown}."


def failure(result: ClaudeTurnResult) -> dict:
    """The error card for a failed turn (the shape of ``present_provider_error``)."""
    if result.error_kind == "auth":
        return {"code": "CLAUDE_CODE_SIGNED_OUT", "title": "Claude Code is signed out on this computer",
                "message": "Sign in again from Providers, then try again.",
                "retryable": False, "category": "auth"}
    if result.error_kind == "limit":
        return {"code": "CLAUDE_CODE_LIMIT_REACHED", "title": "Your Claude plan's limit is reached",
                "message": _resets(result.resets_at), "retryable": False, "category": "rate_limit"}
    detail = next((line.strip() for line in (result.error_text or "").splitlines() if line.strip()), "")
    return {"code": "CLAUDE_CODE_STOPPED", "title": "Claude Code stopped",
            "message": (detail[:DETAIL_CHARS] or "It ended without a reply.") + " Try again.",
            "retryable": True, "category": "transient"}


# ── the turn ──────────────────────────────────────────────────────────────


def _approval_timeout(owner: Any) -> float:
    try:
        return float(owner._main_config.tools.exec.approval_timeout_seconds)
    except (AttributeError, TypeError, ValueError):
        return DEFAULT_APPROVAL_TIMEOUT_S


def _cwd(owner: Any, provider: ClaudeCodeProvider, session_key: str) -> str:
    from flowly.runtime_cwd import resolve_runtime_cwd

    return str(resolve_runtime_cwd(
        session_key=session_key or None, explicit=getattr(provider.config, "cwd", "") or None,
        config=getattr(owner, "_main_config", None), workspace=getattr(owner, "workspace", None),
    ))


def tool_ceiling(owner: Any, session_key: str, platform: str, disabled_tools: list[str] | None) -> frozenset[str]:
    """The Flowly tools this turn may use: what Flowly's own model would be
    offered here (routing, probes, disabled tools), narrowed by the turn's
    positive allowlist when it has one. The registry scopes each tool call the
    same way; the bridge then keeps only the tools it can lend."""
    from flowly.agent.tool_context import current_tool_origin

    ceiling = frozenset(owner._routed_tool_names(platform or None, disabled_tools=disabled_tools))
    origin = current_tool_origin()
    if origin is not None and origin.session_key == session_key and origin.allowed_tools is not None:
        ceiling &= origin.allowed_tools
    return ceiling


def _take_guidance(owner: Any, run_id: str) -> list[dict]:
    """Stop taking messages into this run, and take any already accepted.

    Claude Code's turn cannot take a message halfway, so a message sent now
    waits and becomes the next turn (``chat.send`` falls back to the queue
    when a run no longer accepts guidance).
    """
    if not run_id:
        return []
    steering = owner._steering()
    steering.close(run_id)
    return steering.take(run_id)


async def run_engine_turn(
    owner: Any,
    provider: ClaudeCodeProvider,
    *,
    messages: list[dict],
    session_key: str,
    run_id: str,
    model: str | None,
    tools_allowed: bool,
    tool_platform: str,
    disabled_tools: list[str] | None,
    stream_callback: Callable[[str], Awaitable[None]] | None,
    emit: Emit,
    progress: Any,
    provider_state: dict | None,
    provider_state_out: dict | None,
    turn_messages_out: list | None,
    error_out: dict | None,
    spent_out: dict | None = None,
) -> tuple[str, list[dict], list[str], dict, list[dict]]:
    """Run the turn on Claude Code; returns ``_run_llm_tool_loop``'s 5-tuple."""
    from flowly.agent.run_steering import steered_message_text
    from flowly.exec.approval_manager import get_approval_manager

    if sandboxed():
        # Nothing can start: Claude Code would only report it is signed out.
        # Checked before taking guidance, so a waiting message stays queued.
        card = {"code": "CLAUDE_CODE_SANDBOXED", "title": SANDBOXED_TITLE, "message": SANDBOXED_MESSAGE,
                "retryable": False, "category": "auth"}
        logger.warning("[ClaudeCode] turn refused: the agent runs inside Flowly's sandbox")
        if error_out is not None:
            error_out.update(card)
        await progress.settle("failed")
        usage = dict.fromkeys(("prompt_tokens", "completion_tokens", "total_tokens",
                               "cache_read_tokens", "cache_write_tokens"), 0)
        return f"{card['title']}\n\n{card['message']}", [], [], usage, messages

    step = current_step()
    if step is not None and step.trial and tools_allowed:
        # A trial keeps the step's calls inside this computer; Claude Code's
        # own tools would not be. Nothing starts, and the step fails saying so.
        card = {"code": "CLAUDE_CODE_NO_TRIAL", "title": NO_TRIAL_TITLE, "message": NO_TRIAL_MESSAGE,
                "retryable": False, "category": "unsupported"}
        logger.info("[ClaudeCode] trial run {} step {} refused: Claude Code's own tools", step.run_id, step.node_id)
        if error_out is not None:
            error_out.update(card)
        await progress.settle("failed")
        usage = dict.fromkeys(("prompt_tokens", "completion_tokens", "total_tokens",
                               "cache_read_tokens", "cache_write_tokens"), 0)
        return f"{card['title']}\n\n{card['message']}", [], [], usage, messages

    cfg = provider.config
    content = user_blocks(messages[-1].get("content") if messages else "")
    taken = _take_guidance(owner, run_id)
    told = ""
    for guidance in taken:
        # A workflow's conversation: what "this" is may have changed since the
        # message before, and so may the flow.
        note = owner._flow_note(session_key, str(guidance.get("id") or ""))
        if note and note != told:
            content.append({"type": "text", "text": note})
            told = note
        content.append({"type": "text", "text": steered_message_text(str(guidance.get("content") or ""))})

    # Agents talking among themselves: Claude Code keeps its own look-ups, gets
    # none of Flowly's tools, and is answered here instead of by the owner.
    turn = current_turn()
    talk = tools_allowed and turn is not None and turn.group_talk
    mode, prompts = ("manual", "host") if talk else current_permission_flags()
    req = TurnRequest(
        system_prompt=system_prompt(messages), user_content=content,
        resume_session_id=resume_id(provider_state), seed_text=seed_text(messages),
        permission_mode=mode, permission_prompts=prompts,
        model=engine_model(model, provider), effort=engine_effort(provider),
        cwd=_cwd(owner, provider, session_key), own_setup=bool(getattr(cfg, "use_own_setup", True)) and not talk, hooks=not talk,
        tools_allowed=tools_allowed, only_tools=CLAUDE_CODE_TALK_TOOLS if talk else None,
    )
    tool_results: list[dict] = []
    tool_names: list[str] = []
    calls: dict[str, str] = {}
    index = 0

    async def on_text(delta: str) -> None:
        owner._touch_activity("receiving Claude Code reply")
        if stream_callback is not None:
            try:
                await stream_callback(delta)
            except Exception as exc:  # noqa: BLE001 — a client never fails the turn
                logger.warning("[ClaudeCode] stream callback failed: {}", type(exc).__name__)

    async def on_message(message: dict) -> None:
        nonlocal index
        messages.append(message)
        if turn_messages_out is not None:
            turn_messages_out.append(copy.deepcopy(message))
        if message.get("role") == "assistant":
            for call in message.get("tool_calls") or []:
                name = call.get("function", {}).get("name", "")
                calls[call.get("id", "")] = name
                tool_names.append(name)
                owner._touch_activity(f"executing tool: {name}", tool=name)
        elif message.get("role") == "tool":
            text = str(message.get("content") or "")
            failed = text.startswith("Error") or text == UNFINISHED_RESULT
            tool_results.append({"tool": calls.get(message.get("tool_call_id", ""), message.get("name", "")),
                                 "success": not failed, "result": text})
        await emit(index, message)
        index += 1

    async def on_calls(made: list[dict]) -> None:
        # Under the index their transcript message will have, so every client
        # keeps them as one step.
        await progress.announce(index, made)
        for call in made:
            function = call["function"]
            await progress.start(call["id"], function["name"], json.loads(function["arguments"]))

    def should_cancel() -> bool:
        return bool(run_id and owner.is_run_aborted(run_id)) or bool(owner._interrupt_requested)

    permission = talk_permission() if talk else build_permission_callback(
        approval_manager=get_approval_manager(), session_key=session_key, timeout_s=_approval_timeout(owner),
    )
    claude_bin = claude_bin_for(cfg) or provider.claude_bin
    started = time.monotonic()

    async def run(launch: Any) -> ClaudeTurnResult:
        req.launch = launch
        return await run_turn(cfg, claude_bin, req, on_text=on_text, on_message=on_message, on_calls=on_calls,
                              on_permission=permission, should_cancel=should_cancel)

    async with AsyncExitStack() as stack:
        launch = None
        if tools_allowed and session_key and not talk:
            from flowly.agent.tool_context import tool_execution_scope
            from flowly.mcp.server.managed_tools import managed_tool_launch
            from flowly.mcp.server.tool_runtime import ToolBridgeError

            ttl = min(28800.0, max(60.0, float(getattr(cfg, "turn_timeout_s", 1800)) + 60.0))
            stack.enter_context(tool_execution_scope(
                session_key, allowed_tools=tool_ceiling(owner, session_key, tool_platform, disabled_tools)))
            try:
                launch = await stack.enter_async_context(managed_tool_launch(
                    owner, session_key, allow_writes=True, ttl=ttl, include_memory=True))
            except (ToolBridgeError, OSError) as exc:
                # Claude Code still runs with its own tools; Flowly's sit this turn out.
                logger.warning("[ClaudeCode] Flowly's tools unavailable this turn: {}", exc)
        result = await run(launch)

    usage = {key: int(result.usage.get(key, 0) or 0) for key in (
        "prompt_tokens", "completion_tokens", "total_tokens", "cache_read_tokens", "cache_write_tokens")}
    if spent_out is not None:
        # Claude Code counts the whole turn already, a stopped one's included.
        spent_out.update({key: value for key, value in usage.items() if key != "total_tokens"})
    logger.info("[ClaudeCode] turn ended in {:.1f}s: tools={} error={} cancelled={}",
                time.monotonic() - started, len(tool_names), result.error_kind, result.cancelled)

    if result.session_id and provider_state_out is not None:
        provider_state_out.clear()
        provider_state_out.update({"provider": CONTINUITY_PROVIDER, "continuity_id": result.session_id})

    aborted = bool(run_id and owner.is_run_aborted(run_id))
    if not aborted and owner._interrupt_requested:
        # The cron watchdog's interrupt ends the turn as it does a model's.
        reason = owner._interrupt_reason or "inactivity timeout"
        owner.clear_interrupt()
        await progress.settle("stopped")
        raise RuntimeError(f"Interrupted: {reason}")

    final = result.final_text
    if result.error_kind and not result.cancelled and not aborted:
        card = failure(result)
        logger.warning("[ClaudeCode] turn failed: {} ({})", card["code"], result.error_text[:DETAIL_CHARS])
        if error_out is not None:
            error_out.update(card)
        final = f"{card['title']}\n\n{card['message']}"
    elif not final.strip() and not aborted and not result.cancelled:
        final = "✓ Action completed." if tool_names else "Claude Code ended without a reply."

    await progress.settle("stopped" if aborted or result.cancelled else "failed")
    return final, tool_results, tool_names, usage, messages
