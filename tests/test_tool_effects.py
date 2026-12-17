"""Tool effects, and refusing outward calls in a trial run.

A trial run of a workflow must not reach outside this computer: every tool
says whether it only looks (``read``), changes this computer (``local``) or
reaches a person or a service, or schedules something (``outward``), and
``ToolRegistry.execute`` refuses an outward call while the turn belongs to a
trial step.
"""

from __future__ import annotations

import importlib
import inspect
import pkgutil
from types import SimpleNamespace
from typing import Any

import pytest
from loguru import logger

import flowly.agent.tools as tools_package
from flowly.agent.tools.base import Tool
from flowly.agent.tools.effects import EFFECTS, TRIAL_REFUSAL, action_effect, mcp_effect
from flowly.agent.tools.registry import ToolRegistry
from flowly.workflows.step_binding import WORKFLOW_STEP, StepFacts

# No module is exempt: every tool of flowly.agent.tools carries a mark.
_FUTURE_MODULES: frozenset[str] = frozenset()


def all_tool_classes() -> list[type[Tool]]:
    """Every concrete ``Tool`` subclass defined in a module of ``flowly.agent.tools``."""
    found: dict[str, type[Tool]] = {}
    for info in pkgutil.walk_packages(tools_package.__path__, tools_package.__name__ + "."):
        if info.name in _FUTURE_MODULES:
            continue
        module = importlib.import_module(info.name)
        for _, obj in inspect.getmembers(module, inspect.isclass):
            if obj.__module__ != module.__name__:
                continue
            if not issubclass(obj, Tool) or obj is Tool or inspect.isabstract(obj):
                continue
            found[f"{obj.__module__}.{obj.__qualname__}"] = obj
    return [found[key] for key in sorted(found)]


def _bare(cls: type[Tool]) -> Tool:
    """An instance without running ``__init__``: marks never depend on wiring."""
    return cls.__new__(cls)


def _effect(cls: type[Tool], arguments: dict[str, Any]) -> str:
    return _bare(cls).effect_of(arguments)


# ── Every built-in tool declares its effect ──────────────────────────────────


def test_every_built_in_tool_declares_its_effect():
    classes = all_tool_classes()
    # A walk that finds nothing would pass vacuously.
    assert len(classes) >= 80, [c.__name__ for c in classes]
    for cls in classes:
        assert "effect" in vars(cls) or "effect_of" in vars(cls), cls.__name__
        assert getattr(cls, "effect", "outward") in EFFECTS, cls.__name__


def test_a_tool_that_does_not_say_is_outward():
    class Quiet(Tool):
        name = "quiet"
        description = "d"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, **kwargs: Any) -> str:
            return "ran"

    assert Quiet.effect == "outward"
    assert Quiet().effect_of({}) == "outward"


# The full mark table. A tool with actions lists each action; for those,
# an unknown action and a missing one are checked separately below.
_SINGLE: dict[str, str] = {
    "workflow_answer.WorkflowAnswerTool": "read",
    "agent_setup.AgentSetupAskTool": "local",
    "agent_setup.AgentSetupFinishTool": "local",
    "agent_setup.AgentSetupProposeCardTool": "local",
    "agent_tools.AgentCloseTool": "local",
    "agent_tools.AgentFollowupTool": "outward",
    "agent_tools.AgentMessageTool": "outward",
    "agent_tools.AgentReadTool": "read",
    "agent_tools.AgentWaitTool": "read",
    "agent_tools.ChildAgentMessageTool": "local",
    "board.BoardAddTool": "local",
    "board.BoardGetTool": "read",
    "board.BoardListTool": "read",
    "board.BoardRunTool": "outward",
    "clarify.ClarifyTool": "outward",
    "code_session.CodeSessionTool": "outward",
    "filesystem.EditFileTool": "local",
    "filesystem.ListDirTool": "read",
    "filesystem.MemoryAppendTool": "local",
    "filesystem.ReadFileTool": "read",
    "filesystem.WriteFileTool": "local",
    "homeassistant.HACallServiceTool": "outward",
    "homeassistant.HAGetStateTool": "read",
    "homeassistant.HAListEntitiesTool": "read",
    "homeassistant.HAListServicesTool": "read",
    "image_analyze.ImageAnalyzeTool": "read",
    "image_generate.ImageGenerateTool": "outward",
    "media_find.MediaFindTool": "read",
    "memory_consolidate.MemoryConsolidateTool": "local",
    "memory_feedback.MemoryFeedbackTool": "local",
    "memory_forget.MemoryForgetTool": "local",
    "memory_import.MemoryImportTool": "local",
    "memory_recall.MemoryRecallTool": "read",
    "memory_search.MemoryGetTool": "read",
    "memory_search.MemorySearchTool": "read",
    "message.MessageTool": "outward",
    "message_profile.MessageProfileTool": "outward",
    "react.ReactTool": "outward",
    "screenshot.ScreenshotTool": "local",
    "secrets.ListSecretsTool": "read",
    "secrets.RequestSecretTool": "outward",
    "send_file.SendFileTool": "outward",
    "session_search.SessionSearchTool": "read",
    "shared_service.SharedBoardAddTool": "local",
    "shared_service.SharedBoardGetTool": "read",
    "shared_service.SharedBoardListTool": "read",
    "shared_service.SharedBoardRunTool": "outward",
    "shell.SecureExecTool": "local",
    "skill_improve.SkillImproveTool": "local",
    "skill_view.SkillViewTool": "read",
    "spawn.SpawnTool": "outward",
    "system.SystemTool": "read",
    "templates.DraftTemplateTool": "outward",
    "video_analyze.VideoAnalyzeTool": "read",
    "video_generate.VideoGenerateTool": "outward",
    "voice_generate.VoiceGenerateTool": "outward",
    "web.WebExtractTool": "read",
    "web.WebFetchTool": "read",
    "web.WebSearchTool": "read",
    "x_search.XSearchTool": "read",
}

_BY_ACTION: dict[str, dict[str, str]] = {
    "artifact.ArtifactTool": {
        "get": "read", "list": "read", "get_versions": "read",
        "create": "local", "update": "local", "export": "local",
        "promote": "local", "delete": "local", "pin": "local",
    },
    "shared_service.SharedArtifactTool": {
        "get": "read", "list": "read", "get_versions": "read",
        "create": "local", "update": "local", "export": "local",
        "promote": "local", "delete": "local", "pin": "local",
    },
    "browser_plan.BrowserPlanTool": {
        "view": "read", "create": "local", "update_step": "local", "complete": "local",
    },
    "browser_tab.BrowserTabTool": {
        "read_page": "read", "find": "read", "get_page_text": "read", "screenshot": "read",
        "tabs_list": "read", "tabs_context": "read", "console_log": "read",
        "read_network_requests": "read", "wait": "read",
        "click": "outward", "type": "outward", "form_input": "outward",
        "upload_file": "outward", "upload_image": "outward", "hover": "outward",
        "evaluate": "outward", "dialog": "outward", "navigate": "outward",
        "scroll": "outward", "key": "outward", "tabs_create": "outward",
        "tabs_close": "outward", "batch": "outward", "handoff": "outward",
        "withdraw": "outward",
    },
    "computer.ComputerTool": {
        "screenshot": "read", "cursor_position": "read", "screen_size": "read",
        "clipboard_read": "read", "window_list": "read", "read_focused_text": "read",
        "wait": "read", "list_windows": "read", "frontmost_window_id": "read",
        "capture_window": "read", "list_apps": "read", "list_displays": "read",
        "read_window_text": "read", "read_window_state": "read", "find_element": "read",
        "activate_app": "outward", "click": "outward", "double_click": "outward",
        "move": "outward", "type": "outward", "paste": "outward", "key": "outward",
        "scroll": "outward", "drag": "outward", "clipboard_write": "outward",
        "clear_and_type": "outward", "set_value": "outward", "launch_app": "outward",
        "click_element_ax": "outward", "set_element_value": "outward", "press": "outward",
        "open": "outward", "show_menu": "outward", "pick": "outward", "confirm": "outward",
        "cancel": "outward", "press_by_title": "outward", "open_app": "outward",
    },
    "cron.CronTool": {
        "list": "read", "status": "read",
        "remove": "local", "purge": "local", "disable": "local",
        "add": "outward", "update": "outward", "run": "outward", "enable": "outward",
    },
    "docker.DockerTool": {
        "ps": "read", "logs": "read", "images": "read", "stats": "read", "inspect": "read",
        "compose_ps": "read", "compose_logs": "read", "volumes": "read", "networks": "read",
        "start": "local", "stop": "local", "restart": "local", "rm": "local", "exec": "local",
        "pull": "local", "compose_up": "local", "compose_down": "local", "prune": "local",
    },
    "email.EmailTool": {
        "inbox": "read", "read": "read", "search": "read", "labels_list": "read",
        "send": "outward", "reply": "outward", "trash": "outward", "untrash": "outward",
        "archive": "outward", "move_to_inbox": "outward", "mark_read": "outward",
        "mark_unread": "outward", "star": "outward", "unstar": "outward",
        "label": "outward", "unlabel": "outward",
    },
    "flowlet.FlowletTool": {
        "get": "read", "list": "read", "query": "read", "templates": "read",
        "template": "read", "guide": "read", "validate": "read",
        "create": "local", "update": "local", "delete": "local",
        "log": "outward", "set_state": "outward", "notify": "outward",
    },
    "follow_up.FollowUpTool": {"list": "read", "cancel": "local", "schedule": "outward"},
    "github.GitHubTool": {
        "list_issues": "read", "get_issue": "read", "list_pull_requests": "read",
        "get_pull_request": "read", "get_pull_request_files": "read",
        "create_issue": "outward", "add_comment": "outward",
        "close_issue": "outward", "reopen_issue": "outward",
    },
    "goal.GoalTool": {
        "status": "read", "pause": "local", "stop": "local",
        "set": "outward", "resume": "outward",
    },
    "google_calendar.GoogleCalendarTool": {
        "list": "read", "get": "read", "search": "read",
        "create": "outward", "update": "outward", "delete": "outward",
    },
    "google_connection.GoogleConnectionTool": {"status": "read", "request": "outward"},
    "google_contacts.GoogleContactsTool": {"search": "read", "list": "read"},
    "google_drive.GoogleDriveTool": {
        "list": "read", "search": "read", "read": "read", "info": "read", "create": "outward",
    },
    "google_tasks.GoogleTasksTool": {
        "lists": "read", "tasks": "read",
        "create": "outward", "complete": "outward", "delete": "outward",
    },
    "knowledge_graph.KnowledgeGraphTool": {
        "query": "read", "search": "read", "timeline": "read", "stats": "read",
        "add": "local", "invalidate": "local", "merge": "local",
    },
    "linear.LinearTool": {
        "list_issues": "read", "get_issue": "read", "search": "read",
        "list_projects": "read", "list_teams": "read",
        "create_issue": "outward", "update_issue": "outward", "add_comment": "outward",
    },
    "mcp_connection.MCPConnectionRequestTool": {"list": "read", "request": "outward"},
    "objective.ObjectiveTool": {
        "list": "read", "get": "read",
        "create": "local", "update": "local", "log": "local", "close": "local",
    },
    "plan.PlanTool": {
        "view": "read", "propose": "local", "update": "local", "update_step": "local",
        "complete": "local", "block": "local", "abort": "local",
    },
    "proactivity.ProactivityTool": {"get": "read", "set": "local"},
    "process.ProcessTool": {
        "list": "read", "poll": "read", "log": "read", "wait": "read",
        "start": "local", "kill": "local",
    },
    "sentry.SentryTool": {
        "list_projects": "read", "list_issues": "read", "get_issue": "read",
        "resolve_issue": "outward", "ignore_issue": "outward",
    },
    "sessions_list.SessionsListTool": {"list": "read", "cancel": "local"},
    "skill_manage.SkillManageTool": {
        "list": "read", "library": "read",
        "create": "local", "patch": "local", "edit": "local", "delete": "local",
        "write_file": "local", "remove_file": "local", "archive": "local",
        "restore": "local", "install": "local",
    },
    "trello.TrelloTool": {
        "list_boards": "read", "list_lists": "read", "list_cards": "read",
        "get_card": "read", "search": "read",
        "create_card": "outward", "update_card": "outward",
        "add_comment": "outward", "archive_card": "outward",
    },
    "voice.VoiceCallTool": {
        "list_calls": "read", "call": "outward", "speak": "outward", "end_call": "outward",
    },
    "workflow.WorkflowTool": {
        "list": "read", "read": "read", "runs": "read", "suggest": "read",
        "create": "local", "edit": "local", "delete": "local",
        "run": "outward",
    },
    "x.XTool": {
        "search_tweets": "read", "get_timeline": "read", "get_user": "read",
        "post_tweet": "outward", "delete_tweet": "outward",
    },
}

# Tools whose mark depends on more than the action, tested on their own below.
_BY_ARGUMENTS = frozenset({"board.BoardUpdateTool", "shared_service.SharedBoardUpdateTool"})

# Tools whose action has a default in ``execute``: a call without one runs that action.
_DEFAULT_ACTION = {
    "follow_up.FollowUpTool": "read",
    "objective.ObjectiveTool": "read",
    "proactivity.ProactivityTool": "read",
    "sessions_list.SessionsListTool": "read",
    "goal.GoalTool": "read",
}


def _short(cls: type[Tool]) -> str:
    return f"{cls.__module__.rsplit('.', 1)[-1]}.{cls.__qualname__}"


def test_the_mark_table_covers_every_tool():
    names = {_short(cls) for cls in all_tool_classes()}
    table = set(_SINGLE) | set(_BY_ACTION) | _BY_ARGUMENTS
    assert names - table == set(), "tools without an expected mark"
    assert table - names == set(), "marks for tools that no longer exist"


@pytest.mark.parametrize("key", sorted(_SINGLE))
def test_single_marks(key: str):
    cls = {_short(c): c for c in all_tool_classes()}[key]
    assert _effect(cls, {}) == _SINGLE[key]
    assert _effect(cls, {"action": "anything"}) == _SINGLE[key]


@pytest.mark.parametrize("key", sorted(_BY_ACTION))
def test_marks_by_action(key: str):
    cls = {_short(c): c for c in all_tool_classes()}[key]
    for action, expected in _BY_ACTION[key].items():
        assert _effect(cls, {"action": action}) == expected, (key, action)
    assert _effect(cls, {"action": "not_an_action"}) == "outward", key
    assert _effect(cls, {"action": 7}) == "outward", key
    assert _effect(cls, {}) == _DEFAULT_ACTION.get(key, "outward"), key


def test_a_tool_with_actions_answers_per_call():
    from flowly.agent.tools.knowledge_graph import KnowledgeGraphTool

    tool = _bare(KnowledgeGraphTool)
    assert tool.effect_of({"action": "query"}) == "read"
    assert tool.effect_of({"action": "add"}) == "local"
    assert tool.effect_of({"action": "drop_everything"}) == "outward"
    assert tool.effect_of({}) == "outward"


def test_action_matching_ignores_case_and_spaces_but_nothing_else():
    read, local = frozenset({"list"}), frozenset({"add"})
    assert action_effect({"action": " LIST "}, read=read, local=local) == "read"
    assert action_effect({"action": "Add"}, read=read, local=local) == "local"
    assert action_effect({"action": "list_all"}, read=read, local=local) == "outward"
    assert action_effect({"action": None}, read=read, local=local) == "outward"
    assert action_effect({"action": None}, read=read, local=local, default="list") == "read"
    assert action_effect("not a mapping", read=read, local=local) == "outward"


@pytest.mark.parametrize("key", sorted(_BY_ARGUMENTS))
def test_moving_a_board_card_can_start_work(key: str):
    cls = {_short(c): c for c in all_tool_classes()}[key]
    assert _effect(cls, {"card_id": "c1", "note": "seen"}) == "local"
    assert _effect(cls, {"card_id": "c1", "title": "New title", "assignee_profile": "ada"}) == "local"
    assert _effect(cls, {"card_id": "c1", "status": "ready"}) == "outward"
    assert _effect(cls, {"card_id": "c1", "status": "done"}) == "outward"


def test_a_flowlet_with_reminders_is_outward():
    from flowly.agent.tools.flowlet import FlowletTool

    tool = _bare(FlowletTool)
    watch = {"id": "w", "trigger": "schedule", "at": "21:00"}
    assert tool.effect_of({"action": "create", "definition": {"name": "Water"}}) == "local"
    assert tool.effect_of({"action": "create", "template_id": "water"}) == "local"
    assert tool.effect_of({"action": "create", "template_id": "water", "watches": ["daily_summary"]}) == "outward"
    assert tool.effect_of({"action": "create", "definition": {"name": "W", "watches": [watch]}}) == "outward"
    assert tool.effect_of({"action": "update", "flowlet_id": "f", "pinned": True}) == "local"
    assert tool.effect_of({"action": "update", "flowlet_id": "f", "definition": {"watches": [watch]}}) == "outward"
    # A definition it cannot look into is not assumed safe.
    assert tool.effect_of({"action": "create", "definition": "{\"name\": \"W\"}"}) == "outward"


def test_a_goal_with_a_check_in_schedules_one():
    from flowly.agent.tools.objective import ObjectiveTool

    tool = _bare(ObjectiveTool)
    assert tool.effect_of({"action": "create", "title": "Run"}) == "local"
    assert tool.effect_of({"action": "create", "title": "Run", "next_check": "tomorrow 9:00"}) == "outward"
    assert tool.effect_of({"action": "update", "id": "g1", "stage": "two"}) == "local"
    assert tool.effect_of({"action": "update", "id": "g1", "next_check": "friday"}) == "outward"


# ── MCP tools ────────────────────────────────────────────────────────────────


def test_mcp_read_only_hint():
    assert mcp_effect({"readOnlyHint": True}) == "read"
    assert mcp_effect(None) == "outward"
    assert mcp_effect({"readOnlyHint": False}) == "outward"
    assert mcp_effect({"readOnlyHint": "true"}) == "outward"
    assert mcp_effect({"destructiveHint": False}) == "outward"
    assert mcp_effect(SimpleNamespace(readOnlyHint=True)) == "read"
    assert mcp_effect(SimpleNamespace(readOnlyHint=None)) == "outward"
    assert mcp_effect("readOnlyHint") == "outward"


def test_an_mcp_tool_answers_from_its_annotations():
    from flowly.mcp.tool import (
        MCPGetPromptTool,
        MCPListPromptsTool,
        MCPListResourcesTool,
        MCPReadResourceTool,
        MCPTool,
    )

    reader = _bare(MCPTool)
    reader.annotations = {"readOnlyHint": True, "title": "Search"}
    assert reader.effect_of({"q": "x"}) == "read"
    writer = _bare(MCPTool)
    writer.annotations = {"readOnlyHint": False}
    assert writer.effect_of({}) == "outward"
    silent = _bare(MCPTool)
    silent.annotations = None
    assert silent.effect_of({}) == "outward"
    # Listing and reading a server's resources and prompts changes nothing.
    for cls in (MCPListResourcesTool, MCPReadResourceTool, MCPListPromptsTool, MCPGetPromptTool):
        assert _effect(cls, {}) == "read", cls.__name__


# ── Refusing outward calls in a trial ────────────────────────────────────────


class _CountingTool(Tool):
    def __init__(self, name: str, effect: str = "outward") -> None:
        self._name = name
        self.effect = effect
        self.calls: list[dict[str, Any]] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return "A tool that counts its calls."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"text": {"type": "string"}}}

    async def execute(self, **kwargs: Any) -> str:
        self.calls.append(kwargs)
        return "ran"


class _ActionTool(_CountingTool):
    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {"action": {"type": "string", "enum": ["list", "send"]}},
            "required": ["action"],
        }

    def effect_of(self, arguments: dict[str, Any]) -> str:
        return action_effect(arguments, read=frozenset({"list"}))


class _BrokenEffectTool(_CountingTool):
    def effect_of(self, arguments: dict[str, Any]) -> str:
        raise RuntimeError("cannot tell")


class _RecordingHooks:
    def __init__(self) -> None:
        self.fired: list[str] = []

    async def fire_pre_tool(self, ctx: Any) -> None:
        self.fired.append(f"pre:{ctx.tool_name}")
        return None

    async def fire_post_tool(self, ctx: Any) -> None:
        self.fired.append(f"post:{ctx.tool_name}")

    async def fire_transform_tool_result(self, ctx: Any) -> None:
        return None


class _TrialStep:
    """Bind a step's facts for the turn, the way the agent does at its boundary."""

    def __init__(self, *, trial: bool) -> None:
        self._facts = StepFacts(run_id="r1", node_id="n1", trial=trial)
        self._token: Any = None

    def __enter__(self) -> StepFacts:
        self._token = WORKFLOW_STEP.set(self._facts)
        return self._facts

    def __exit__(self, *exc: Any) -> None:
        WORKFLOW_STEP.reset(self._token)


def _registry(*tools: Tool, hooks: Any = None) -> ToolRegistry:
    registry = ToolRegistry(hooks=hooks)
    for tool in tools:
        registry.register(tool)
    return registry


async def test_an_outward_call_in_a_trial_turn_is_refused_and_not_run():
    tool = _CountingTool("send_mail")
    hooks = _RecordingHooks()
    registry = _registry(tool, hooks=hooks)
    with _TrialStep(trial=True):
        result = await registry.execute("send_mail", {"text": "hi"})
    assert result == TRIAL_REFUSAL
    assert tool.calls == []
    # No hook saw a call that never ran.
    assert hooks.fired == []


async def test_the_refusal_is_logged_with_the_tool_name():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="INFO", format="{level}|{message}")
    try:
        registry = _registry(_CountingTool("send_mail"))
        with _TrialStep(trial=True):
            await registry.execute("send_mail", {})
    finally:
        logger.remove(sink)
    refusals = [line for line in lines if "send_mail" in line]
    assert refusals and refusals[0].startswith("INFO|")


async def test_the_same_call_outside_a_trial_runs():
    tool = _CountingTool("send_mail")
    registry = _registry(tool)
    assert await registry.execute("send_mail", {"text": "hi"}) == "ran"
    with _TrialStep(trial=False):
        assert await registry.execute("send_mail", {"text": "again"}) == "ran"
    assert [call["text"] for call in tool.calls] == ["hi", "again"]


async def test_read_and_local_calls_run_in_a_trial():
    reader = _CountingTool("look", effect="read")
    writer = _CountingTool("note", effect="local")
    registry = _registry(reader, writer)
    with _TrialStep(trial=True):
        assert await registry.execute("look", {}) == "ran"
        assert await registry.execute("note", {}) == "ran"
    assert len(reader.calls) == 1 and len(writer.calls) == 1


async def test_a_trial_answers_per_action():
    tool = _ActionTool("inbox")
    registry = _registry(tool)
    with _TrialStep(trial=True):
        assert await registry.execute("inbox", {"action": "list"}) == "ran"
        assert await registry.execute("inbox", {"action": "send"}) == TRIAL_REFUSAL
        # The action inside a raw-JSON envelope is the one that counts.
        assert await registry.execute("inbox", {"raw": "{\"action\": \"send\"}"}) == TRIAL_REFUSAL
        assert await registry.execute("inbox", {"raw": "{\"action\": \"list\"}"}) == "ran"
    assert [call["action"] for call in tool.calls] == ["list", "list"]


async def test_a_tool_that_cannot_say_is_refused_in_a_trial():
    broken = _BrokenEffectTool("odd")
    strange = _CountingTool("strange", effect="sideways")
    registry = _registry(broken, strange)
    with _TrialStep(trial=True):
        assert await registry.execute("odd", {}) == TRIAL_REFUSAL
        assert await registry.execute("strange", {}) == TRIAL_REFUSAL
    assert broken.calls == [] and strange.calls == []


async def test_an_mcp_tool_without_a_read_only_hint_is_refused_in_a_trial():
    from flowly.mcp.tool import MCPTool

    tool = _bare(MCPTool)
    tool.annotations = {"readOnlyHint": False}
    tool._tool_name = "mcp__mail__send"
    tool._server_name = "mail"
    tool._parameters = {"type": "object", "properties": {}}
    calls: list[dict[str, Any]] = []

    async def _execute(**kwargs: Any) -> str:
        calls.append(kwargs)
        return "sent"

    tool.execute = _execute  # type: ignore[method-assign]
    registry = _registry(tool)
    with _TrialStep(trial=True):
        assert await registry.execute("mcp__mail__send", {}) == TRIAL_REFUSAL
    assert calls == []


def test_trial_refusal_text():
    assert TRIAL_REFUSAL == (
        "Not done: this is a trial run, and this call would reach outside this computer. "
        "Say what you would have done instead."
    )
    assert EFFECTS == ("read", "local", "outward")
