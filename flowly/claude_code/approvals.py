"""Claude Code's permission prompts, answered by the agent's owner.

Claude Code asks before it runs a command or changes a file, as its own
permission mode decides. Flowly answers every such prompt through the same
:class:`~flowly.exec.approval_manager.ApprovalManager` as its own ``exec``
tool, so the card reaches the owner wherever they are (Desktop, phone push,
chat channels), and a cron run follows ``tools.exec.cronMode``.

The owner's exec mode picks Claude Code's permission mode, as for Codex
("Ask leaves approvals to the user, Auto to its reviewer"):

=====================  ===================  ==================
Flowly mode            ``--permission-mode``  ``--permission-prompts``
=====================  ===================  ==================
Ask (full / always)    manual               host
Auto (allowlist)       auto                 host
YOLO (full / off)      auto                 host
security ``deny``      manual               none
anything else          manual               host
=====================  ===================  ==================

``auto`` lets Claude Code's own reviewer pass safe actions; whatever it
still asks about comes to the owner. Flowly never answers a prompt itself,
and ``bypassPermissions`` is never used.

Cards reuse the existing kinds, so every app shows them already: a shell
command is ``exec`` (a code block), anything else is ``action`` (a sentence).
"""

from __future__ import annotations

import json
import secrets
import time
from typing import Any, Awaitable, Callable

from loguru import logger

from flowly.claude_code.projector import FLOWLY_MCP_SERVER, flowly_tool_name
from flowly.exec.types import ExecRequest, PendingApproval

DECLINED_MESSAGE = "The owner declined this."
_SUMMARY_JSON_CHARS = 200
_EDIT_TOOLS = {"Edit": "Edit", "MultiEdit": "Edit", "Write": "Write"}


def permission_flags(security: str, ask: str) -> tuple[str, str]:
    """``(permission_mode, permission_prompts)`` for the owner's exec mode."""
    if security == "deny":
        return "manual", "none"
    if security == "allowlist" or (security == "full" and ask == "off"):
        return "auto", "host"
    return "manual", "host"


def current_permission_flags() -> tuple[str, str]:
    """The flags for the exec mode saved now; Ask's when it cannot be read."""
    try:
        from flowly.exec.approvals import ExecApprovalStore

        store = ExecApprovalStore()
        store.load()
        return permission_flags(str(store.config.security), str(store.config.ask))
    except Exception as exc:  # noqa: BLE001 — fail toward asking
        logger.warning("[ClaudeCode] exec mode unreadable, asking for everything: {}", type(exc).__name__)
        return "manual", "host"


def _compact(value: Any) -> str:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return text if len(text) <= _SUMMARY_JSON_CHARS else text[:_SUMMARY_JSON_CHARS] + "…"


def describe(request: dict) -> tuple[str, str]:
    """``(kind, text)`` for the card: the command, or a sentence."""
    tool = str(request.get("tool_name") or "")
    data = request.get("input") if isinstance(request.get("input"), dict) else {}
    if tool == "Bash" and str(data.get("command") or "").strip():
        return "exec", str(data["command"])
    if tool in _EDIT_TOOLS and data.get("file_path"):
        return "action", f"{_EDIT_TOOLS[tool]} {data['file_path']}"
    if tool == "NotebookEdit" and data.get("notebook_path"):
        return "action", f"Edit {data['notebook_path']}"
    if tool == "WebFetch" and data.get("url"):
        return "action", f"Open {data['url']}"
    if tool.startswith(f"mcp__{FLOWLY_MCP_SERVER}__"):
        # Flowly's own tool: the owner knows it by its name, not by the server it is lent through.
        label = flowly_tool_name(tool)
    else:
        label = str(request.get("display_name") or tool or "a tool")
    return "action", f"Use {label}: {_compact(data)}" if data else f"Use {label}"


def _always_rules(request: dict) -> list[dict] | None:
    """The session rule "allow always" adds, or None to allow just this once.

    Narrow on purpose: Claude Code's own rule suggestion for a shell command
    (``Bash(npm test:*)``), the tool itself for anything else. A suggestion
    that would change the permission mode or add directories is never used,
    and the rule is kept for Claude Code's session only, never written to a
    settings file.
    """
    tool = str(request.get("tool_name") or "")
    if tool == "Bash":
        rules = []
        for suggestion in request.get("permission_suggestions") or []:
            if (isinstance(suggestion, dict) and suggestion.get("type") == "addRules"
                    and suggestion.get("behavior", "allow") == "allow"):
                rules += [r for r in suggestion.get("rules") or []
                          if isinstance(r, dict) and r.get("toolName") == "Bash" and r.get("ruleContent")]
        return rules or None
    return [{"toolName": tool}] if tool else None


def build_permission_callback(
    *,
    approval_manager: Any,
    session_key: str,
    timeout_s: float,
) -> Callable[[dict], Awaitable[dict]]:
    """Answer a ``can_use_tool`` request with the owner's decision."""

    async def answer(request: dict) -> dict:
        kind, text = describe(request)
        data = request.get("input") if isinstance(request.get("input"), dict) else {}
        reasons = [str(request["description"])] if request.get("description") else []
        if kind == "exec" and data.get("description"):
            reasons = [str(data["description"])]
        now = time.time()
        pending = PendingApproval(
            id=f"claude_code_{secrets.token_hex(8)}",
            request=ExecRequest(command=text, cwd=None, session_key=session_key or None),
            created_at=now,
            expires_at=now + timeout_s,
            session_key=session_key or None,
            risk_reasons=reasons,
            kind=kind,
            supports_always=_always_rules(request) is not None,
        )
        try:
            decision = await approval_manager.request_and_wait(pending)
        except Exception:  # noqa: BLE001 — never leave Claude Code waiting
            logger.exception("[ClaudeCode] approval failed; declining")
            decision = None
        if decision not in ("allow-once", "allow-always"):
            return {"behavior": "deny", "message": DECLINED_MESSAGE}
        response: dict[str, Any] = {"behavior": "allow", "updatedInput": data}
        rules = _always_rules(request) if decision == "allow-always" else None
        if rules:
            response["updatedPermissions"] = [{
                "type": "addRules", "rules": rules, "behavior": "allow", "destination": "session",
            }]
        return response

    return answer
