"""A code session's one permission setting, for both engines.

``auto``: the engine's own auto mode decides; the owner is asked only for
what it stops at. ``ask``: the owner is asked for every step the engine
would ask about. Flowly's ``exec.security: deny`` always wins. No value
here may ever be a permission bypass.
"""

from __future__ import annotations

import pytest

from flowly.code_sessions.permissions import (
    claude_flags,
    codex_settings,
    current_security,
    effective_setting,
)
from flowly.config.schema import Config


@pytest.mark.parametrize("setting,security,expected", [
    ("auto", "full", ("auto", "host")),
    ("auto", "allowlist", ("auto", "host")),
    ("ask", "full", ("manual", "host")),
    ("ask", "allowlist", ("manual", "host")),
    ("auto", "deny", ("manual", "none")),
    ("ask", "deny", ("manual", "none")),
    ("nonsense", "full", ("manual", "host")),
    ("auto", "", ("manual", "host")),
])
def test_claude_flags(setting: str, security: str, expected: tuple[str, str]) -> None:
    assert claude_flags(setting, security) == expected


def test_codex_settings() -> None:
    assert codex_settings("auto", "full") == {
        "approvalPolicy": "on-request", "sandbox": "workspace-write", "approvalsReviewer": "auto_review"}
    assert codex_settings("ask", "allowlist") == {
        "approvalPolicy": "untrusted", "sandbox": "workspace-write", "approvalsReviewer": "user"}
    assert codex_settings("nonsense", "full") == codex_settings("ask", "full")
    assert codex_settings("auto", "deny") is None
    assert codex_settings("auto", "") == codex_settings("ask", "full")


def test_no_bypass_value_is_ever_returned() -> None:
    for setting in ("auto", "ask", "", "never", "full", "bypassPermissions", "yolo"):
        for security in ("full", "allowlist", "deny", "", "off"):
            mode, prompts = claude_flags(setting, security)
            assert mode in ("auto", "manual") and prompts in ("host", "none")
            got = codex_settings(setting, security) or {}
            assert got.get("approvalPolicy") in (None, "on-request", "untrusted")
            assert got.get("sandbox") in (None, "workspace-write")


def test_effective_setting_prefers_the_session_then_the_home() -> None:
    config = Config()
    assert effective_setting("", config) == "auto"
    assert effective_setting("ask", config) == "ask"
    config.tools.code_sessions.permission = "ask"
    assert effective_setting("", config) == "ask"
    assert effective_setting("auto", config) == "auto"
    assert effective_setting("weird", config) == "ask"


def test_current_security_fails_toward_asking(monkeypatch: pytest.MonkeyPatch) -> None:
    import flowly.exec.approvals as approvals

    class Broken:
        def load(self) -> None:
            raise OSError("unreadable")

    monkeypatch.setattr(approvals, "ExecApprovalStore", Broken)
    assert current_security() == ""
