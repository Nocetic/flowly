"""A code session's permission setting, turned into each engine's own flags.

One setting works the same for both engines (the owner's decision):

=========  ==============================  ===========================================
setting    Claude Code                     Codex (thread/start, thread/resume)
=========  ==============================  ===========================================
auto       --permission-mode auto          on-request, workspace-write, auto_review
ask        --permission-mode default       untrusted, workspace-write, user
=========  ==============================  ===========================================

Flowly's ``exec.security: deny`` wins: Claude Code may ask nothing (every
prompt is declined) and a Codex turn does not run. An unknown setting, or
an exec mode that cannot be read, falls to ``ask``. Nothing here returns
a bypass: no ``bypassPermissions``, no ``never``, no ``danger-full-access``.
"""

from __future__ import annotations

from typing import Any

from loguru import logger

SETTINGS = ("auto", "ask")


def _known(setting: str) -> str:
    return setting if setting in SETTINGS else "ask"


def claude_flags(setting: str, security: str) -> tuple[str, str]:
    """``(permission_mode, permission_prompts)`` for Claude Code's TurnRequest."""
    if security == "deny":
        return "manual", "none"
    if security not in ("full", "allowlist"):
        return "manual", "host"
    return ("auto", "host") if _known(setting) == "auto" else ("manual", "host")


def codex_settings(setting: str, security: str) -> dict[str, str] | None:
    """The approval fields of a Codex thread; None when the turn may not run."""
    if security == "deny":
        return None
    if security in ("full", "allowlist") and _known(setting) == "auto":
        return {"approvalPolicy": "on-request", "sandbox": "workspace-write",
                "approvalsReviewer": "auto_review"}
    return {"approvalPolicy": "untrusted", "sandbox": "workspace-write", "approvalsReviewer": "user"}


def effective_setting(thread_permission: str, config: Any) -> str:
    """The session's own setting when it has one, else the home's."""
    if thread_permission:
        return _known(thread_permission)
    try:
        return _known(str(config.tools.code_sessions.permission))
    except AttributeError:
        return "ask"


def current_security() -> str:
    """Flowly's exec security now: "full" | "allowlist" | "deny", or "" when unreadable."""
    try:
        from flowly.exec.approvals import ExecApprovalStore

        store = ExecApprovalStore()
        store.load()
        return str(store.config.security)
    except Exception as exc:  # noqa: BLE001 — fail toward asking
        logger.warning("[code-sessions] exec mode unreadable, asking for everything: {}",
                       type(exc).__name__)
        return ""
