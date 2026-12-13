"""Codex runs as a code session; the in-turn ``codex_session`` tool is retired.

An old config that switched it on still loads (the section is ignored and
one line says so), no config registers the old tool, ``/codex`` and
``flowly codex enable`` say where Codex went, and the access presets' Codex
half is stored without ever restarting the agent (a restart would stop the
code sessions running on it).
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from loguru import logger
from typer.testing import CliRunner

from flowly.agent.loop import AgentLoop
from flowly.bus.queue import MessageBus
from flowly.config.schema import Config
from flowly.providers.base import LLMProvider, LLMResponse

ROOT = Path(__file__).resolve().parents[1]


class _Provider(LLMProvider):
    def __init__(self) -> None:
        super().__init__(api_key="unused")

    def get_default_model(self) -> str:
        return "m"

    async def chat(self, **kwargs) -> LLMResponse:
        return LLMResponse(content="ok")


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "home"
    monkeypatch.setenv("FLOWLY_HOME", str(path))
    return path


def _old_config(*, code_sessions: bool = False) -> Config:
    """A config.json written when the in-turn Codex tool was on, read by the real loader."""
    from flowly.config.loader import get_config_path, load_config

    path = get_config_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"tools": {
        "codexSession": {"enabled": True, "sandbox": "full-access", "approvalPolicy": "never",
                         "exposeFlowlyTools": True, "cwd": "/somewhere"},
        "codeSessions": {"enabled": code_sessions},
    }}))
    config = load_config()
    assert config.tools.codex_session.enabled is True
    assert config.tools.code_sessions.enabled is code_sessions
    return config


def _loop(tmp_path: Path, config: Config) -> AgentLoop:
    return AgentLoop(bus=MessageBus(), provider=_Provider(), workspace=tmp_path / "ws", main_config=config)


@pytest.fixture
def logged():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="INFO")
    yield lines
    logger.remove(sink)


def test_an_old_config_loads_registers_no_old_tool_and_says_so_once(tmp_path, logged):
    loop = _loop(tmp_path, _old_config())
    assert not loop.tools.has("codex_session")
    said = [line for line in logged if "tools.codexSession is no longer used" in line]
    assert len(said) == 1 and "Codex runs as a code session" in said[0]


def test_a_config_without_it_says_nothing(tmp_path, logged):
    loop = _loop(tmp_path, Config())
    assert not loop.tools.has("codex_session")
    assert not [line for line in logged if "tools.codexSession" in line]


@pytest.mark.asyncio
@pytest.mark.parametrize("code_sessions, says", [
    (False, "It comes back as **code sessions**"),
    (True, "open **Code sessions** in the sidebar"),
])
async def test_slash_codex_says_where_codex_went(tmp_path, code_sessions, says):
    loop = _loop(tmp_path, _old_config(code_sessions=code_sessions))
    for args in ("", "on", "sandbox full-access"):
        text = await loop._handle_codex_command(args)
        assert says in text and "Codex" in text


def test_flowly_codex_enable_and_disable_only_say_where_it_went(home):
    from flowly.cli.codex_cmd import codex_app
    from flowly.config.loader import get_config_path, load_config

    _old_config()
    before = get_config_path().read_text()
    runner = CliRunner()
    enabled = runner.invoke(codex_app, ["enable"])
    assert enabled.exit_code == 1 and "runs as a code session" in enabled.output
    disabled = runner.invoke(codex_app, ["disable"])
    assert disabled.exit_code == 0 and "runs as a code session" in disabled.output
    assert runner.invoke(codex_app, ["cwd", "/x"]).exit_code != 0  # gone
    assert get_config_path().read_text() == before and load_config().tools.codex_session.enabled is True


def test_no_code_registers_or_imports_the_old_tool():
    # The tool's name stays only where older chats' rows are labelled, and in
    # the config section kept for the access presets.
    found = subprocess.run(
        ["git", "grep", "-nw", "-e", "CodexSessionTool", "-e", "flowly.agent.tools.codex_session",
         "-e", "reload_codex_session_config", "-e", "set_codex_reload_callback", "--", "flowly"],
        cwd=ROOT, capture_output=True, text=True,
    )
    assert found.stdout == ""
    modules = subprocess.run([sys.executable, "-c", "import flowly.agent.tools.codex_session"],
                             cwd=ROOT, capture_output=True, text=True)
    assert modules.returncode != 0


@pytest.mark.asyncio
async def test_access_presets_never_restart_the_agent(home):
    from flowly.channels.feature_rpc import dispatch

    result, restart = await dispatch("codex.policy.set", {"approvalPolicy": "never", "sandbox": "full-access"})
    assert result == {"ok": True, "willRestart": False} and restart is False
    got, _ = await dispatch("codex.policy.get", {})
    assert json.loads(json.dumps(got))["approvalPolicy"] == "never"
