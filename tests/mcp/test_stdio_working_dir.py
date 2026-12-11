"""A stdio MCP server runs in the agent's workspace, not the gateway's folder.

A server such as a 3D modelling engine resolves a relative path (and a "~"
it does not expand) against its own working folder. It used to inherit the
gateway process's folder: wherever the gateway happened to be started (a
source checkout, the home folder under the service), exports landed in a
stray folder the agent could not find. The agent's tools treat a relative
path as starting in the workspace, so a server's must too.

Uses a real stdio server through the production discovery path.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

try:
    import mcp  # noqa: F401
    MCP_AVAILABLE = True
except ImportError:
    MCP_AVAILABLE = False

pytestmark = pytest.mark.skipif(not MCP_AVAILABLE, reason="mcp SDK not installed")


_SERVER = """
import os
from pathlib import Path
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("flowly-cwd")

@mcp.tool()
def where() -> str:
    \"\"\"The server's working folder.\"\"\"
    return os.getcwd()

@mcp.tool()
def save(path: str) -> str:
    \"\"\"Write a small file at a path as the server sees it.\"\"\"
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("solid part")
    return str(target.resolve())

if __name__ == "__main__":
    mcp.run()
"""


class _Registry:
    def __init__(self):
        self.tools = {}

    def has(self, name):
        return name in self.tools

    def register(self, tool):
        self.tools[tool.name] = tool

    def unregister(self, name):
        self.tools.pop(name, None)


@pytest.fixture(autouse=True)
def reset_mcp():
    yield
    from flowly.mcp import shutdown_mcp_servers
    try:
        shutdown_mcp_servers()
    except Exception:
        pass


@pytest.fixture
def agent(tmp_path: Path, monkeypatch):
    """An isolated Flowly home whose configured workspace is its own folder."""
    home = tmp_path / "flowly"
    workspace = tmp_path / "agent-workspace"
    workspace.mkdir(parents=True)
    home.mkdir(parents=True)
    (home / "config.json").write_text(json.dumps({"agents": {"defaults": {"workspace": str(workspace)}}}))
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    # The gateway was started somewhere else entirely (a checkout, a shell).
    started_in = tmp_path / "gateway-started-here"
    started_in.mkdir()
    monkeypatch.chdir(started_in)
    return workspace, started_in


def _tools(tmp_path: Path) -> dict:
    from flowly.mcp import discover_mcp_tools

    script = tmp_path / "cwd_server.py"
    script.write_text(_SERVER)
    registry = _Registry()
    config = {
        "enabled": True, "command": sys.executable, "args": [str(script)], "env": {},
        "url": "", "headers": {}, "timeout": 15, "connect_timeout": 10,
        "tools": {"include": [], "exclude": [], "resources": False, "prompts": False},
    }
    discover_mcp_tools(servers={"cwd": config}, tool_registry=registry)
    return registry.tools


def _text(tool, **kwargs) -> str:
    out = json.loads(asyncio.run(tool.execute(**kwargs)))
    return out["result"] if isinstance(out, dict) and "result" in out else str(out)


def test_a_server_starts_in_the_agents_workspace(tmp_path, agent):
    workspace, _ = agent
    tools = _tools(tmp_path)

    assert Path(_text(tools["mcp_cwd_where"])).resolve() == workspace.resolve()


def test_a_relative_export_lands_in_the_workspace_wherever_the_gateway_started(tmp_path, agent):
    workspace, started_in = agent
    tools = _tools(tmp_path)

    _text(tools["mcp_cwd_save"], path="sculta/askı/part.stl")

    assert (workspace / "sculta" / "askı" / "part.stl").read_text() == "solid part"
    assert list(started_in.iterdir()) == []


def test_a_missing_workspace_leaves_the_server_where_it_was(tmp_path, agent):
    workspace, started_in = agent
    workspace.rmdir()
    tools = _tools(tmp_path)

    # The server still starts; it is not handed a folder that does not exist.
    assert Path(_text(tools["mcp_cwd_where"])).resolve() == started_in.resolve()
