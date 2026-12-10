"""Files Flowly's tools make or send for Claude Code reach the person's reply.

Before, Claude Code got a generated picture back inline but the chat never
did, and it had no way to send a file at all (2026-12-10).
"""

from __future__ import annotations

import base64
import io
from pathlib import Path
from types import SimpleNamespace

import pytest

from flowly.agent.reply_media import delivery_scope, media_envelope
from flowly.agent.tools.base import Tool
from flowly.agent.tools.registry import ToolRegistry
from flowly.agent.tools.send_file import SendFileTool
from flowly.mcp.server.tool_runtime import RuntimeToolBridge, ToolBridgeError


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (8, 8), (10, 200, 30)).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
async def runtime(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    workspace = home / "workspace"
    workspace.mkdir(parents=True)
    registry = ToolRegistry(availability_cache_ttl=0)
    owner = SimpleNamespace(tools=registry, workspace=workspace, disabled=frozenset())
    owner._resolve_toolset_route = lambda platform: (None, owner.disabled)
    bridge = RuntimeToolBridge(owner)
    owner.bridge = bridge
    try:
        yield owner
    finally:
        await bridge.close()


def _grant(runtime, names, *, turn=True):
    return runtime.bridge.create_grant("web:1", allow_writes=True, names=names, include_memory=turn)["token"]


async def test_send_file_is_lent_only_to_an_engine_running_the_turn(runtime):
    runtime.tools.register(SendFileTool())
    with pytest.raises(ToolBridgeError):
        _grant(runtime, ["send_file"], turn=False)
    assert "send_file" in runtime.bridge.create_grant("web:1", allow_writes=True, include_memory=True)["tools"]


async def test_send_file_through_the_bridge_attaches_to_the_turns_reply(runtime, tmp_path):
    runtime.tools.register(SendFileTool())
    model = tmp_path / "out" / "hanger.stl"
    model.parent.mkdir()
    model.write_bytes(b"solid hanger")
    with delivery_scope(channel="web", workspace=runtime.workspace) as scope:
        token = _grant(runtime, ["send_file"])
    result = await runtime.bridge.call(token, "s1", "send_file", {"paths": [str(model), "/gone/x.png"]})
    assert result["isError"] is False
    assert [block["type"] for block in result["content"]] == ["text"]
    assert "Attached to your reply: hanger.stl." in result["content"][0]["text"]
    assert "/gone/x.png (not found)" in result["content"][0]["text"]
    published = (tmp_path / "home" / "media" / "hanger.stl").resolve()
    assert scope.attached == [str(published)] and published.samefile(model)


async def test_send_file_with_no_turn_running_says_nothing_went(runtime, tmp_path):
    runtime.tools.register(SendFileTool())
    model = tmp_path / "hanger.stl"
    model.write_bytes(b"solid hanger")
    token = _grant(runtime, ["send_file"])
    result = await runtime.bridge.call(token, "s1", "send_file", {"paths": [str(model)]})
    assert result["isError"] is True
    assert "no chat turn" in result["content"][0]["text"]


async def test_a_generated_picture_goes_back_inline_and_on_the_reply(runtime, tmp_path):
    picture = tmp_path / "home" / "media" / "image-1.png"
    picture.parent.mkdir(parents=True, exist_ok=True)
    picture.write_bytes(_png())

    class Generate(Tool):
        name = "image_generate"
        description = "test"
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            return media_envelope([str(picture)], "Generated 1 image.")

    runtime.tools.register(Generate())
    with delivery_scope(channel="web", workspace=runtime.workspace) as scope:
        token = _grant(runtime, ["image_generate"])
    result = await runtime.bridge.call(token, "g1", "image_generate", {})
    assert result["isError"] is False
    assert result["content"][1]["type"] == "image"
    assert base64.b64decode(result["content"][1]["data"]) == picture.read_bytes()
    assert scope.attached == [str(picture)]


async def test_a_screenshot_is_lent_and_reaches_the_reply(runtime, tmp_path):
    shot = tmp_path / "home" / "screenshots" / "screen-1.png"
    shot.parent.mkdir(parents=True)
    shot.write_bytes(_png())

    class Screenshot(Tool):
        name = "screenshot"
        description = "test"
        parameters = {"type": "object", "properties": {}}

        async def execute(self):
            return media_envelope([str(shot)], "Screenshot captured.")

    runtime.tools.register(Screenshot())
    with delivery_scope(channel="web", workspace=runtime.workspace) as scope:
        token = _grant(runtime, ["screenshot"])
    result = await runtime.bridge.call(token, "sh1", "screenshot", {})
    assert result["isError"] is False and result["content"][1]["type"] == "image"
    assert scope.attached == [str((tmp_path / "home" / "media" / "screen-1.png").resolve())]
    assert Path(scope.attached[0]).samefile(shot)
