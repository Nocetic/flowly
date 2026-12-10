"""A tool's pictures reach its row on every app (flowly/agent/tool_media.py).

Before, a picture a tool returned reached the apps as text (``[image]`` or a
raw ``MEDIA:`` path): a Sculta render the person asked to see was never shown
unless the agent attached it (2026-12-10).
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from typing import Any

import pytest

from flowly.agent import tool_media as tm


def _png(size=(64, 48), colour=(30, 140, 220)) -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", size, colour).save(buffer, "PNG")
    return buffer.getvalue()


@pytest.fixture
def home(tmp_path, monkeypatch):
    path = tmp_path / "home"
    path.mkdir()
    monkeypatch.setenv("FLOWLY_HOME", str(path))
    return path


def test_the_bytes_decide_the_picture_type():
    assert tm.sniff_image_mime(_png()) == "image/png"
    assert tm.sniff_image_mime(b"\xff\xd8\xff\xe0rest") == "image/jpeg"
    assert tm.sniff_image_mime(b"GIF89a....") == "image/gif"
    assert tm.sniff_image_mime(b"RIFF\x00\x00\x00\x00WEBPVP8 ") == "image/webp"
    assert tm.sniff_image_mime(b"<svg xmlns='http://www.w3.org/2000/svg'/>") is None
    assert tm.sniff_image_mime(b"#!/bin/sh\n") is None


def test_a_picture_is_kept_once_by_its_content(home):
    raw = _png()
    first = tm.store_image_bytes(raw)
    assert first == str(home / "media" / f"tool-{hashlib.sha256(raw).hexdigest()}.png")
    assert Path(first).read_bytes() == raw
    assert tm.store_image_bytes(raw) == first
    assert tm.store_image_bytes(b"not a picture at all") is None


def test_a_data_url_is_kept_by_what_its_bytes_are(home):
    raw = _png()
    url = "data:image/jpeg;base64," + base64.b64encode(raw).decode()
    kept = tm.store_data_url(url)
    assert kept is not None and kept.endswith(".png")
    script = "data:image/png;base64," + base64.b64encode(b"<script>alert(1)</script>").decode()
    assert tm.store_data_url(script) is None
    assert tm.store_data_url("data:image/png,raw-not-base64") is None
    assert tm.store_data_url("https://example.com/x.png") is None


def test_only_media_flowly_wrote_is_taken_from_a_tool_result(home, tmp_path):
    from flowly.mcp.media_cache import cache_base64_payload

    cached = cache_base64_payload(base64.b64encode(_png()).decode(), "image/png")
    assert cached is not None
    owners_photo = tmp_path / "Pictures" / "family.png"
    owners_photo.parent.mkdir()
    owners_photo.write_bytes(_png(colour=(200, 10, 10)))
    text = f"OK rendered. MEDIA:{cached.path} and a page said MEDIA:{owners_photo}."
    assert tm.flowly_media_in_text(text) == [str(cached.path.resolve())]
    # A path that climbs out of the media dir is refused once resolved.
    climbing = f"MEDIA:{home}/media/../../Pictures/family.png"
    assert tm.flowly_media_in_text(climbing) == []


def test_an_mcp_render_is_published_for_its_row(home):
    from flowly.mcp.media_cache import cache_base64_payload

    cached = cache_base64_payload(base64.b64encode(_png()).decode(), "image/png")
    paths = tm.tool_media("mcp_sculta_render_preview", f"OK MEDIA:{cached.path}")
    assert len(paths) == 1
    published = Path(paths[0])
    assert published.parent == (home / "media").resolve()
    assert published.name.startswith(tm.TOOL_MEDIA_PREFIX)
    assert published.samefile(cached.path) or published.read_bytes() == cached.path.read_bytes()
    from flowly.media.serving import resolve_media_id

    assert resolve_media_id(published.name, home / "media")[0] == published


def test_a_browser_screenshot_is_kept_for_its_row(home):
    raw = _png()
    result = json.dumps({"_render_as_image": True, "image_data_url": "data:image/png;base64," + base64.b64encode(raw).decode()})
    paths = tm.tool_media("browser_tab", result)
    assert len(paths) == 1 and Path(paths[0]).read_bytes() == raw
    # The same JSON from any other tool is no browser picture.
    assert tm.tool_media("web_fetch", result) == []


def test_files_a_tool_attached_show_in_its_row_and_documents_do_not(home):
    shot = home / "media" / "screen-1.png"
    shot.parent.mkdir(parents=True, exist_ok=True)
    shot.write_bytes(_png())
    report = home / "media" / "report.pdf"
    report.write_bytes(b"%PDF-1.4")
    assert tm.tool_media("screenshot", "summary", attached=[str(shot), str(report)]) == [str(shot.resolve())]


def test_a_row_shows_at_most_eight_pictures(home):
    from flowly.mcp.media_cache import cache_base64_payload

    tokens = []
    for index in range(12):
        cached = cache_base64_payload(base64.b64encode(_png(colour=(index * 10, 0, 0))).decode(), "image/png")
        tokens.append(f"MEDIA:{cached.path}")
    assert len(tm.tool_media("mcp_x", " ".join(tokens))) == tm.MAX_TOOL_MEDIA


def test_the_library_leaves_a_tools_working_pictures_out(home):
    from flowly.media.library import scan_media_dir

    kept = Path(tm.store_image_bytes(_png()))
    made = home / "media" / "image-made-for-you.png"
    made.write_bytes(_png(colour=(1, 2, 3)))
    names = {entry.path.name for entry in scan_media_dir(home / "media")}
    assert made.name in names and kept.name not in names


def test_a_rows_pictures_are_described_like_a_replys(home):
    kept = tm.store_image_bytes(_png(size=(900, 900)))
    [attachment] = tm.tool_media_attachments([kept])
    assert attachment["mediaId"] == Path(kept).name
    assert attachment["mimeType"] == "image/png"
    assert attachment.get("thumbnail")


# ── the loop ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_a_tools_picture_reaches_the_live_step_the_saved_row_and_history(tmp_path, monkeypatch):
    import flowly.profile as profiles
    from flowly.agent.loop import AgentLoop
    from flowly.agent.tools.base import Tool
    from flowly.bus.queue import MessageBus
    from flowly.config.schema import Config
    from flowly.mcp.media_cache import cache_base64_payload
    from flowly.providers.base import LLMProvider, LLMResponse, ToolCallRequest
    from flowly.session.history_rows import history_row

    default = tmp_path / "flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    home = profiles.create_profile("sculptor")
    monkeypatch.setenv("FLOWLY_HOME", str(home))

    class Render(Tool):
        name = "mcp_sculta_render_preview"
        description = "test"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, **kwargs: Any) -> str:
            cached = cache_base64_payload(base64.b64encode(_png()).decode(), "image/png")
            return f"OK rendered 900x900 scene iso preview\nMEDIA:{cached.path}"

    class Script(LLMProvider):
        def __init__(self) -> None:
            super().__init__(api_key="test")
            self.seen: list[list[dict]] = []

        def get_default_model(self) -> str:
            return "test/model"

        async def chat(self, messages, *args: Any, **kwargs: Any) -> LLMResponse:
            self.seen.append(messages)
            if len(self.seen) == 1:
                return LLMResponse(content=None, tool_calls=[ToolCallRequest(id="r1", name=Render.name, arguments={})])
            return LLMResponse(content="Here is the hanger.")

    provider = Script()
    events: list[dict] = []

    async def on_iteration(event):
        events.append(event)

    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                     main_config=Config(), max_iterations=3, soft_warn_at_iteration=0)
    loop.tools.register(Render())
    try:
        await loop.process_direct("design a headphone hanger", session_key="web:hanger", run_id="hanger",
                                  skip_memory=True, skip_context_files=True, on_iteration=on_iteration)
    finally:
        loop.stop()

    [step] = [e for e in events if e.get("role") == "tool"]
    [attachment] = step["attachments"]
    assert attachment["mediaId"].startswith(tm.TOOL_MEDIA_PREFIX) and attachment.get("thumbnail")

    saved = [m for m in loop.sessions.get_full_messages("web:hanger") if m.get("role") == "tool"]
    assert len(saved) == 1 and len(saved[0]["media"]) == 1
    assert isinstance(saved[0]["content"], str)
    row = history_row(saved[0], attachments=lambda paths, assets: tm.tool_media_attachments(paths))
    assert row["attachments"][0]["mediaId"] == attachment["mediaId"]

    # The provider never sees the bookkeeping field.
    tool_messages = [m for m in provider.seen[-1] if m.get("role") == "tool"]
    assert tool_messages and all("media" not in m for m in tool_messages)


@pytest.mark.asyncio
async def test_a_model_that_sees_is_shown_the_picture_and_the_row_keeps_text(tmp_path, monkeypatch):
    import flowly.integrations.model_catalog as catalog
    import flowly.profile as profiles
    from flowly.agent.loop import AgentLoop
    from flowly.agent.tools.base import Tool
    from flowly.bus.queue import MessageBus
    from flowly.config.schema import Config
    from flowly.mcp.media_cache import cache_base64_payload
    from flowly.providers.base import LLMProvider, LLMResponse, ToolCallRequest

    default = tmp_path / "flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    home = profiles.create_profile("seer")
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    sees = {"value": True}
    monkeypatch.setattr(catalog, "get_vision_support", lambda model: sees["value"])

    class Render(Tool):
        name = "mcp_charts_plot"
        description = "test"
        parameters = {"type": "object", "properties": {}}

        async def execute(self, **kwargs: Any) -> str:
            cached = cache_base64_payload(base64.b64encode(_png()).decode(), "image/png")
            return f"Plotted.\nMEDIA:{cached.path}"

    class Script(LLMProvider):
        def __init__(self) -> None:
            super().__init__(api_key="test")
            self.seen: list[list[dict]] = []

        def get_default_model(self) -> str:
            return "test/model"

        async def chat(self, messages, *args: Any, **kwargs: Any) -> LLMResponse:
            self.seen.append([dict(m) for m in messages])
            if len(self.seen) % 2 == 1:
                return LLMResponse(content=None, tool_calls=[ToolCallRequest(id=f"p{len(self.seen)}", name=Render.name, arguments={})])
            return LLMResponse(content="Done.")

    async def run(provider, key):
        loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                         main_config=Config(), max_iterations=3, soft_warn_at_iteration=0)
        loop.tools.register(Render())
        try:
            await loop.process_direct("plot it", session_key=key, run_id=key,
                                      skip_memory=True, skip_context_files=True)
        finally:
            loop.stop()
        return loop

    provider = Script()
    loop = await run(provider, "web:seer")
    [tool_message] = [m for m in provider.seen[-1] if m.get("role") == "tool"]
    assert isinstance(tool_message["content"], list)
    assert tool_message["content"][0]["type"] == "text"
    assert tool_message["content"][1]["image_url"]["url"].startswith("data:image/")
    [saved] = [m for m in loop.sessions.get_full_messages("web:seer") if m.get("role") == "tool"]
    assert isinstance(saved["content"], str) and saved["media"]

    # A model the catalog does not know gets the text alone: a picture sent
    # to a model that cannot take one fails the whole request.
    sees["value"] = None
    blind = Script()
    await run(blind, "web:unknown")
    [tool_message] = [m for m in blind.seen[-1] if m.get("role") == "tool"]
    assert isinstance(tool_message["content"], str)


@pytest.mark.asyncio
async def test_the_relay_gets_a_tool_rows_pictures(tmp_path, monkeypatch):
    """The web channel forwards a step's fields by name; attachments were not among them."""
    from flowly.bus.events import OutboundMessage
    from flowly.bus.queue import MessageBus
    from flowly.channels.web import WebChannel
    from flowly.config.schema import WebChannelConfig

    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    channel = WebChannel(config=WebChannelConfig(enabled=True), bus=MessageBus())
    sent: list[dict] = []

    async def capture(payload: str) -> None:
        sent.append(json.loads(payload))

    channel._send_or_queue = capture  # type: ignore[method-assign]
    pictures = [{"version": 2, "kind": "image", "mediaId": "tool-abc.png", "thumbnail": "/9j/x"}]
    await channel.send(OutboundMessage(channel="web", chat_id="relay-1", content="", metadata={
        "session_key": "web:c",
        "iteration_event": {"runId": "r1", "iterationIdx": 1, "role": "tool", "tool_call_id": "t1",
                            "name": "mcp_sculta_render_preview", "content": "OK", "attachments": pictures},
    }))
    assert sent[0]["data"]["attachments"] == pictures
    await channel.send(OutboundMessage(channel="web", chat_id="relay-1", content="", metadata={
        "session_key": "web:c",
        "iteration_event": {"runId": "r1", "iterationIdx": 2, "role": "tool", "tool_call_id": "t2", "content": "OK"},
    }))
    assert "attachments" not in sent[1]["data"]
