"""Tool effects for the tools that live outside ``flowly.agent.tools``.

The Obsidian tools work on the owner's own vault on this computer: reading,
listing and searching it only looks, writing and appending to it changes this
computer, and submitting memory candidates from it records them in the local
memory store. A plugin tool reaches outward unless its plugin says otherwise.
In a trial run of a workflow, ``ToolRegistry.execute`` must let the vault
tools run and refuse a plugin tool that did not say it stays inside.
"""

from __future__ import annotations

import importlib
import inspect
import json
import logging
import pkgutil
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import flowly
from flowly.agent.hooks import HookRegistry
from flowly.agent.tools.base import Tool
from flowly.agent.tools.effects import EFFECTS, TRIAL_REFUSAL
from flowly.agent.tools.registry import ToolRegistry
from flowly.obsidian.ingest import ObsidianIngestTool
from flowly.obsidian.tools import (
    ObsidianAppendTool,
    ObsidianListTool,
    ObsidianReadTool,
    ObsidianSearchTool,
    ObsidianWriteTool,
    build_obsidian_tools,
)
from flowly.plugins.adapter import FunctionToolAdapter
from flowly.plugins.context import PluginContext
from flowly.plugins.manager import PluginManager
from flowly.plugins.manifest import PluginManifest
from flowly.workflows.step_binding import WORKFLOW_STEP, StepFacts

# ── Every tool outside flowly.agent.tools declares its effect ────────────────

# Every concrete tool defined outside ``flowly.agent.tools`` and its mark.
# ``MCPTool`` answers per call from its server's annotations (see
# ``tests/test_tool_effects.py``); the plugin adapter answers from what the
# plugin declared.
_MARKS: dict[str, str] = {
    "flowly.mcp.tool.MCPGetPromptTool": "read",
    "flowly.mcp.tool.MCPListPromptsTool": "read",
    "flowly.mcp.tool.MCPListResourcesTool": "read",
    "flowly.mcp.tool.MCPReadResourceTool": "read",
    "flowly.mcp.tool.MCPTool": "per call",
    "flowly.obsidian.ingest.ObsidianIngestTool": "local",
    "flowly.obsidian.tools.ObsidianAppendTool": "local",
    "flowly.obsidian.tools.ObsidianListTool": "read",
    "flowly.obsidian.tools.ObsidianReadTool": "read",
    "flowly.obsidian.tools.ObsidianSearchTool": "read",
    "flowly.obsidian.tools.ObsidianWriteTool": "local",
    "flowly.plugins.adapter.FunctionToolAdapter": "outward",
}


def _modules_that_define_tools() -> list[str]:
    """Modules of ``flowly`` outside ``flowly.agent.tools`` that use the ``Tool`` base."""
    root = Path(flowly.__file__).parent
    names: list[str] = []
    for info in pkgutil.walk_packages(flowly.__path__, "flowly."):
        if info.name == "flowly.agent.tools" or info.name.startswith("flowly.agent.tools."):
            continue
        relative = info.name.split(".")[1:]
        path = root.joinpath(*relative)
        source = path / "__init__.py" if info.ispkg else path.with_suffix(".py")
        if not source.is_file():
            continue
        if "agent.tools.base import" in source.read_text(encoding="utf-8", errors="replace"):
            names.append(info.name)
    return names


def _tool_classes_outside() -> dict[str, type[Tool]]:
    for name in _modules_that_define_tools():
        importlib.import_module(name)

    def walk(cls: type[Tool]) -> list[type[Tool]]:
        found: list[type[Tool]] = []
        for sub in cls.__subclasses__():
            found.append(sub)
            found.extend(walk(sub))
        return found

    out: dict[str, type[Tool]] = {}
    for cls in walk(Tool):
        module = cls.__module__
        if not module.startswith("flowly.") or module.startswith("flowly.agent.tools"):
            continue
        if inspect.isabstract(cls):
            continue
        out[f"{module}.{cls.__qualname__}"] = cls
    return out


def _bare(cls: type[Tool]) -> Tool:
    return cls.__new__(cls)


def test_every_tool_outside_the_tools_package_declares_its_effect():
    classes = _tool_classes_outside()
    assert set(classes) == set(_MARKS), "tools outside flowly.agent.tools without an expected mark"
    for key, cls in classes.items():
        assert "effect" in vars(cls) or "effect_of" in vars(cls), key
        assert getattr(cls, "effect", "outward") in EFFECTS, key


@pytest.mark.parametrize(
    "cls, expected",
    [
        (ObsidianSearchTool, "read"),
        (ObsidianReadTool, "read"),
        (ObsidianListTool, "read"),
        (ObsidianWriteTool, "local"),
        (ObsidianAppendTool, "local"),
        (ObsidianIngestTool, "local"),
    ],
)
def test_obsidian_marks(cls: type[Tool], expected: str):
    assert "effect" in vars(cls), cls.__name__
    assert cls.effect == expected
    tool = _bare(cls)
    assert tool.effect_of({}) == expected
    assert tool.effect_of({"path": "Inbox/Note.md", "content": "x"}) == expected


def test_the_built_obsidian_tool_set_carries_the_marks(tmp_path: Path):
    tools = build_obsidian_tools(
        SimpleNamespace(vault_path=str(tmp_path)), tmp_path / "state", facade=object(),
    )
    assert {tool.name: tool.effect for tool in tools} == {
        "obsidian_search": "read",
        "obsidian_read": "read",
        "obsidian_list": "read",
        "obsidian_write": "local",
        "obsidian_append": "local",
        "obsidian_ingest": "local",
    }


# ── A plugin tool reaches outward unless its plugin says otherwise ───────────


def _adapter(**extra: Any) -> FunctionToolAdapter:
    return FunctionToolAdapter(
        name="weather",
        schema={"type": "object", "properties": {}},
        handler=lambda **kwargs: "sunny",
        **extra,
    )


def test_a_plugin_tool_that_does_not_say_is_outward():
    assert vars(FunctionToolAdapter)["effect"] == "outward"
    tool = _adapter()
    assert tool.effect == "outward"
    assert tool.effect_of({}) == "outward"


@pytest.mark.parametrize("declared", EFFECTS)
def test_a_plugin_tool_carries_the_effect_its_plugin_declares(declared: str):
    tool = _adapter(effect=declared)
    assert tool.effect == declared
    assert tool.effect_of({"city": "Ankara"}) == declared


def test_a_declared_effect_ignores_case_and_surrounding_spaces():
    assert _adapter(effect=" READ ").effect == "read"
    assert _adapter(effect="Local").effect == "local"


@pytest.mark.parametrize("declared", ["", "readonly", "read-only", "sideways", None, 1, True, ["read"]])
def test_a_plugin_tool_with_an_odd_effect_is_outward(declared: Any):
    tool = _adapter(effect=declared)
    assert tool.effect == "outward"
    assert tool.effect_of({}) == "outward"


def test_an_odd_effect_is_logged_for_the_plugin_author(caplog: pytest.LogCaptureFixture):
    with caplog.at_level(logging.WARNING, logger="flowly.plugins.adapter"):
        _adapter(effect="readonly")
        _adapter()
    warnings = [record.getMessage() for record in caplog.records]
    assert len(warnings) == 1
    assert "weather" in warnings[0] and "'readonly'" in warnings[0]


def _plugin_manager() -> PluginManager:
    return PluginManager(tool_registry=ToolRegistry(), hook_registry=HookRegistry())


def test_a_plugin_declares_the_effect_when_it_registers_a_tool():
    manager = _plugin_manager()
    ctx = PluginContext(PluginManifest(name="p", key="p"), manager)
    ctx.register_tool(
        name="lookup", schema={"type": "object", "properties": {}}, handler=lambda: "x", effect="read",
    )
    ctx.register_tool(name="post", schema={"type": "object", "properties": {}}, handler=lambda: "x")
    ctx.register_tool(
        name="odd", schema={"type": "object", "properties": {}}, handler=lambda: "x", effect="maybe",
    )
    registry = manager._tool_registry
    assert registry.get("lookup").effect == "read"
    assert registry.get("post").effect == "outward"
    assert registry.get("odd").effect == "outward"


# ── Through ToolRegistry.execute in a trial ──────────────────────────────────


class _Step:
    """Bind a step's facts for the turn, the way the agent does at its boundary."""

    def __init__(self, *, trial: bool) -> None:
        self._facts = StepFacts(run_id="r1", node_id="n1", trial=trial)
        self._token: Any = None

    def __enter__(self) -> StepFacts:
        self._token = WORKFLOW_STEP.set(self._facts)
        return self._facts

    def __exit__(self, *exc: Any) -> None:
        WORKFLOW_STEP.reset(self._token)


def _vault_registry(vault: Path, state: Path) -> ToolRegistry:
    registry = ToolRegistry()
    for tool in build_obsidian_tools(SimpleNamespace(vault_path=str(vault)), state):
        registry.register(tool)
    return registry


async def test_reading_the_vault_runs_in_a_trial(tmp_path: Path):
    vault = tmp_path / "vault"
    (vault / "People").mkdir(parents=True)
    (vault / "People" / "Ada.md").write_text("Ada likes tea.\n", encoding="utf-8")
    registry = _vault_registry(vault, tmp_path / "state")
    with _Step(trial=True):
        result = await registry.execute("obsidian_read", {"path": "People/Ada.md"})
    assert result != TRIAL_REFUSAL
    assert "Ada likes tea." in result


async def test_writing_the_vault_runs_in_a_trial(tmp_path: Path):
    vault = tmp_path / "vault"
    vault.mkdir()
    registry = _vault_registry(vault, tmp_path / "state")
    with _Step(trial=True):
        result = await registry.execute(
            "obsidian_write", {"path": "Inbox/Trial.md", "content": "From a trial."},
        )
    assert result != TRIAL_REFUSAL
    assert json.loads(result)["ok"] is True
    assert (vault / "Inbox" / "Trial.md").read_text(encoding="utf-8") == "From a trial."


async def test_a_plugin_tool_is_refused_in_a_trial_unless_its_plugin_says_it_only_reads():
    calls: list[str] = []

    def handler(**kwargs: Any) -> str:
        calls.append("ran")
        return "done"

    registry = ToolRegistry()
    registry.register(FunctionToolAdapter(name="post", schema={"type": "object"}, handler=handler))
    registry.register(
        FunctionToolAdapter(name="lookup", schema={"type": "object"}, handler=handler, effect="read"),
    )
    with _Step(trial=True):
        assert await registry.execute("post", {}) == TRIAL_REFUSAL
        assert calls == []
        assert await registry.execute("lookup", {}) == "done"
    assert calls == ["ran"]
    # Outside a trial the outward tool runs as before.
    assert await registry.execute("post", {}) == "done"
    assert calls == ["ran", "ran"]
