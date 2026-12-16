"""Claude Code's permission prompts become the owner's approval cards."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest

from flowly.claude_code.approvals import (
    DECLINED_MESSAGE,
    build_permission_callback,
    describe,
    permission_flags,
)
from flowly.cron.context import cron_context
from flowly.exec.approval_manager import ApprovalManager

FIXTURES = Path(__file__).parent / "fixtures" / "claude_code"


def _recorded_request() -> dict:
    for line in (FIXTURES / "permission_turn.jsonl").read_text().splitlines():
        event = json.loads(line)
        if event.get("type") == "control_request":
            return event["request"]
    raise AssertionError("permission_turn.jsonl has no control_request")


def _bash(command="rm -rf build", suggestions=None) -> dict:
    return {"subtype": "can_use_tool", "tool_name": "Bash", "display_name": "Bash",
            "input": {"command": command, "description": "Remove the build folder"},
            "permission_suggestions": suggestions or [], "tool_use_id": "toolu_b"}


class Owner:
    """Stands in for the approval manager: records the card, answers ``decision``."""

    def __init__(self, decision):
        self.decision = decision
        self.cards = []

    async def request_and_wait(self, pending):
        self.cards.append(pending)
        if isinstance(self.decision, Exception):
            raise self.decision
        return self.decision


def _answer(owner, request, timeout_s=60.0):
    callback = build_permission_callback(approval_manager=owner, session_key="web:abc", timeout_s=timeout_s)
    return asyncio.run(callback(request))


# ── modes ─────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(("security", "ask", "flags"), [
    ("full", "always", ("manual", "host")),     # Ask
    ("allowlist", "on-miss", ("auto", "host")),  # Auto
    ("full", "off", ("auto", "host")),          # YOLO: Claude Code's reviewer, then the owner
    ("deny", "off", ("manual", "none")),
    ("full", "on-miss", ("manual", "host")),    # custom
])
def test_flags_table(security, ask, flags):
    assert permission_flags(security, ask) == flags


def test_no_mode_ever_bypasses():
    for security in ("deny", "allowlist", "full"):
        for ask in ("off", "on-miss", "always"):
            assert "bypassPermissions" not in permission_flags(security, ask)


# ── cards ─────────────────────────────────────────────────────────────────


def test_bash_prompt_shows_command():
    owner = Owner("deny")
    _answer(owner, _bash())
    (card,) = owner.cards
    assert card.kind == "exec"
    assert card.request.command == "rm -rf build"
    assert card.risk_reasons == ["Remove the build folder"]
    assert card.session_key == "web:abc"
    assert card.id.startswith("claude_code_")


def test_edit_prompt_is_a_sentence():
    assert describe(_recorded_request()) == ("action", "Write /private/work/probe.txt")
    assert describe({"tool_name": "MultiEdit", "input": {"file_path": "/a.py"}}) == ("action", "Edit /a.py")
    assert describe({"tool_name": "WebFetch", "input": {"url": "https://x.test"}}) == (
        "action", "Open https://x.test")


def test_unknown_tool_prompt_summarised_and_capped():
    kind, text = describe({"tool_name": "mcp__github__create_issue", "display_name": "GitHub: create issue",
                           "input": {"body": "x" * 1000}})
    assert kind == "action"
    assert text.startswith("Use GitHub: create issue: {")
    assert text.endswith("…")
    assert len(text) < 260


def test_flowlys_own_tool_is_asked_about_by_its_own_name():
    kind, text = describe({"tool_name": "mcp__flowly-agent__workflow", "display_name": "flowly-agent - workflow (MCP)",
                           "input": {"action": "read", "workflow_id": "wf1"}})
    assert kind == "action" and text == 'Use workflow: {"action":"read","workflow_id":"wf1"}'


# ── answers ───────────────────────────────────────────────────────────────


def test_allow_once_echoes_input():
    request = _recorded_request()
    assert _answer(Owner("allow-once"), request) == {"behavior": "allow", "updatedInput": request["input"]}


def test_allow_always_adds_a_session_rule_for_the_tool():
    request = _recorded_request()
    answer = _answer(Owner("allow-always"), request)
    assert answer["updatedPermissions"] == [{
        "type": "addRules", "rules": [{"toolName": "Write"}], "behavior": "allow", "destination": "session",
    }]


def test_allow_always_never_takes_a_mode_change():
    """The recorded Write prompt suggests switching to acceptEdits: not taken."""
    request = _recorded_request()
    assert request["permission_suggestions"][0]["type"] == "setMode"
    answer = _answer(Owner("allow-always"), request)
    assert all(update["type"] == "addRules" for update in answer["updatedPermissions"])


def test_bash_allow_always_uses_claude_codes_narrow_rule_only():
    suggestion = [{"type": "addRules", "behavior": "allow", "destination": "localSettings",
                   "rules": [{"toolName": "Bash", "ruleContent": "npm test:*"}]}]
    answer = _answer(Owner("allow-always"), _bash("npm test", suggestion))
    assert answer["updatedPermissions"] == [{
        "type": "addRules", "rules": [{"toolName": "Bash", "ruleContent": "npm test:*"}],
        "behavior": "allow", "destination": "session",
    }]


def test_bash_without_a_suggestion_cannot_be_allowed_always():
    owner = Owner("allow-always")
    answer = _answer(owner, _bash())
    assert owner.cards[0].supports_always is False
    assert answer == {"behavior": "allow", "updatedInput": _bash()["input"]}


@pytest.mark.parametrize("decision", ["deny", None, RuntimeError("store down")])
def test_deny_timeout_and_failure_decline(decision):
    assert _answer(Owner(decision), _bash()) == {"behavior": "deny", "message": DECLINED_MESSAGE}


def test_unanswered_prompt_is_denied_after_timeout():
    manager = ApprovalManager()
    started = asyncio.run(asyncio.wait_for(
        build_permission_callback(approval_manager=manager, session_key="web:abc", timeout_s=0.1)(_bash()),
        timeout=5,
    ))
    assert started == {"behavior": "deny", "message": DECLINED_MESSAGE}


def test_cron_turn_follows_cron_mode_without_asking():
    manager = ApprovalManager()
    asked = []

    async def notify(pending):
        asked.append(pending)

    manager.add_notify_callback(notify)

    async def in_cron():
        with cron_context():
            return await build_permission_callback(
                approval_manager=manager, session_key="cron:job", timeout_s=30)(_bash())

    answer = asyncio.run(asyncio.wait_for(in_cron(), timeout=5))
    assert answer["behavior"] == "deny"  # default cronMode: deny, at once
    assert asked == []
