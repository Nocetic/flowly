"""Every file the agent sends reaches the chat, or the reply says why not.

2026-12-10: the person asked for a Sculta headphone hanger and its preview.
The model was saved outside the agent's folders (where the conversation
happened to be) and an STL was refused by type; both refusals went to a log
only, and the agent said the files were attached.
"""

from __future__ import annotations

import os
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

import flowly.profile as profiles
from flowly.agent.reply_media import (
    DeliveryScope,
    deliverable_media_path,
    delivery_scope,
    private_path_reason,
    refusal_note,
)


def _file(path: Path, data: bytes = b"solid part\n", *, old: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    if old:
        past = time.time() - 3600
        os.utime(path, (past, past))
    return path


@pytest.fixture
def outside_temp(tmp_path, monkeypatch):
    """pytest's folders sit in the system temp dir (on Linux /tmp itself), one of the agent's places."""
    systmp = tmp_path / "systmp"
    systmp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(systmp))
    monkeypatch.setattr("flowly.agent.reply_media.SHARED_TEMP", systmp)


@pytest.fixture
def agent_home(tmp_path, monkeypatch):
    default = tmp_path / "flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    home = profiles.create_profile("maker")
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    return home


# ── what may go ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("relative", [
    "config.json", "config.json.bak", "credentials/openai.json", "secrets/x", "sessions/web_1.jsonl",
    "mcp-tokens/sculta.json", "mcp-access.json", "audit/2026-12.jsonl", "desktop-client-id",
    "electron-api.json", "logs/gateway.log", "board.db", "media/.authority/x.json",
    "workspace/memory.sqlite", "workspace/.env",
])
def test_flowlys_own_bookkeeping_never_goes(agent_home, relative):
    path = _file(agent_home / relative)
    assert private_path_reason(path.resolve()) == "private file"
    scope = DeliveryScope(started_at=0, places=(agent_home.resolve(),), anywhere=True)
    assert scope.check(str(path)) == (None, "private file")


def test_another_agents_bookkeeping_never_goes_either(agent_home):
    other = _file(profiles._DEFAULT_HOME / "profiles" / "other" / "config.json")
    default = _file(profiles._DEFAULT_HOME / "credentials" / "key.json")
    for path in (other, default):
        assert private_path_reason(path.resolve()) == "private file"


@pytest.mark.parametrize("relative", ["media/render.png", "screenshots/shot.png", "workspace/sculta/hanger/hanger.stl",
                                      "profiles/maker/media/x.png"])
def test_flowlys_shown_folders_do_go(agent_home, relative):
    root = profiles._DEFAULT_HOME if relative.startswith("profiles/") else agent_home
    path = _file(root / relative)
    assert private_path_reason(path.resolve()) is None


def test_keys_and_system_stores_never_go(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    for relative in (".ssh/config", ".aws/credentials", ".config/gh/hosts.yml", "Library/Keychains/login.keychain-db",
                     "Library/Application Support/Google/Chrome/Default/Cookies", "project/id_ed25519"):
        path = _file(tmp_path / relative)
        assert private_path_reason(path.resolve()) == "private file", relative
    icloud = _file(tmp_path / "Library" / "Mobile Documents" / "notes" / "plan.pdf")
    assert private_path_reason(icloud.resolve()) is None
    assert private_path_reason(Path("/etc/hosts").resolve()) == "private file"


@pytest.mark.parametrize("name", ["hanger.stl", "hanger.3mf", "hanger.step", "page.html", "tool.py", "logo.svg",
                                  "archive.tar.gz", "noext"])
def test_any_type_goes(tmp_path, name):
    path = _file(tmp_path / name)
    assert deliverable_media_path(str(path), [tmp_path.resolve()]) == (path.resolve(), "")


def test_on_the_owners_apps_a_file_goes_from_anywhere(agent_home, tmp_path):
    """The Sculta case: the model sat in the folder the chat had mentioned."""
    model = _file(tmp_path / "flowly-desktop" / "tmp" / "sculta-deneme" / "hanger.stl", old=True)
    with delivery_scope(channel="web", workspace=agent_home / "workspace") as scope:
        assert scope.check(str(model)) == (model.resolve(), "")


def test_elsewhere_only_the_agents_files_or_this_turns_go(agent_home, tmp_path, outside_temp):
    old = _file(tmp_path / "Documents" / "passport.pdf", old=True)
    with delivery_scope(channel="telegram", workspace=agent_home / "workspace") as scope:
        assert scope.check(str(old)) == (None, "outside the agent's files")
        made = _file(tmp_path / "Desktop" / "hanger.stl")
        assert scope.check(str(made)) == (made.resolve(), "")
        own = _file(agent_home / "workspace" / "notes.md", old=True)
        assert scope.check(str(own)) == (own.resolve(), "")


def test_the_turns_working_folder_is_one_of_the_agents(agent_home, tmp_path, outside_temp):
    project = tmp_path / "project"
    old = _file(project / "out" / "part.stl", old=True)
    with delivery_scope(channel="slack", workspace=agent_home / "workspace", cwd=project) as scope:
        assert scope.check(str(old)) == (old.resolve(), "")
        assert scope.cwd == project


def test_the_refusal_note_speaks_the_replys_language():
    refused = [("/a/hanger.stl", "not found"), ("/b/config.json", "private file"), ("/a/hanger.stl", "not found")]
    tr = refusal_note(refused, "tr")
    assert tr.splitlines() == [
        "Gönderemediğim dosyalar:",
        "- `hanger.stl`: dosya bulunamadı",
        "- `config.json`: özel bir dosya (anahtar, parola ya da Flowly ayarı), hiçbir sohbete gönderilmez",
    ]
    assert refusal_note(refused, "en").startswith("Files I couldn't send:\n- `hanger.stl`: the file wasn't found")
    assert refusal_note([]) == ""


def test_served_types():
    from flowly.media.serving import served_mime

    assert served_mime("a.png") == "image/png"
    assert served_mime("a.pdf") == "application/pdf"
    assert served_mime("a.mp4") == "video/mp4"
    for name in ("a.stl", "a.3mf", "a.html", "a.svg", "a.js", "a.py", "a"):
        assert served_mime(name) == "application/octet-stream", name


def test_any_file_can_be_shared_for_a_client_to_fetch(agent_home, tmp_path):
    from flowly.media.serving import read_media_window, share_in_media_dir

    model = _file(tmp_path / "out" / "hanger.stl")
    media_id = share_in_media_dir(model)
    assert media_id == "hanger.stl"
    window = read_media_window(media_id, 0, 100)
    assert (window.ok, window.mime_type, window.data) == (True, "application/octet-stream", model.read_bytes())


# ── the turn ────────────────────────────────────────────────────────────────


class _Script:
    """A provider that runs a fixed list of responses."""

    def __new__(cls, *responses):
        from flowly.providers.base import LLMProvider, LLMResponse

        class Script(LLMProvider):
            def __init__(self) -> None:
                super().__init__(api_key="test")
                self.calls = 0
                self.seen: list[list[dict]] = []

            def get_default_model(self) -> str:
                return "test/model"

            async def chat(self, messages, *args: Any, **kwargs: Any) -> LLMResponse:
                self.seen.append([dict(m) for m in messages])
                response = responses[min(self.calls, len(responses) - 1)]
                self.calls += 1
                return response() if callable(response) else response

        return Script()


async def _turn(home: Path, provider, *, channel: str = "web", content: str = "make it", chat: str = "1"):
    from flowly.agent.loop import AgentLoop
    from flowly.bus.events import InboundMessage
    from flowly.bus.queue import MessageBus
    from flowly.config.schema import Config

    loop = AgentLoop(bus=MessageBus(), provider=provider, workspace=home / "workspace",
                     main_config=Config(), max_iterations=4, soft_warn_at_iteration=0)
    try:
        out = await loop._process_message(InboundMessage(channel=channel, sender_id="owner", chat_id=chat,
                                                         content=content))
    finally:
        loop.stop()
    return loop, out


@pytest.mark.asyncio
async def test_a_file_the_reply_could_not_send_is_named_in_the_reply(agent_home):
    from flowly.providers.base import LLMResponse

    secret = _file(agent_home / "config.json", b"{}")
    reply = f"Önizlemeyi ve dosyayı ekledim, bir bakar mısın lütfen?\nMEDIA:{secret}\nMEDIA:/nowhere/hanger.stl"
    _loop, out = await _turn(agent_home, _Script(LLMResponse(content=reply)),
                             content="kulaklık askısını yap ve önizlemesini göster")
    assert out is not None and out.media == []
    assert out.content.startswith("Önizlemeyi ve dosyayı ekledim, bir bakar mısın lütfen?")
    assert "Gönderemediğim dosyalar:" in out.content
    assert "`config.json`: özel bir dosya" in out.content
    assert "`hanger.stl`: dosya bulunamadı" in out.content
    assert "MEDIA:" not in out.content


@pytest.mark.asyncio
async def test_send_file_attaches_any_file_and_says_what_did_not_go(agent_home, tmp_path):
    from flowly.providers.base import LLMResponse, ToolCallRequest

    model = _file(tmp_path / "elsewhere" / "hanger.stl", old=True)
    preview = _file(tmp_path / "elsewhere" / "hanger.png", b"\x89PNG\r\n\x1a\n preview", old=True)
    provider = _Script(
        LLMResponse(content=None, tool_calls=[ToolCallRequest(
            id="s1", name="send_file",
            arguments={"paths": [str(model), str(preview), str(agent_home / "config.json"), "/gone/x.3mf"]})]),
        LLMResponse(content="Here they are."),
    )
    _file(agent_home / "config.json", b"{}")
    loop, out = await _turn(agent_home, provider)
    media_dir = agent_home.resolve() / "media"
    assert out is not None and out.media == [str(media_dir / "hanger.stl"), str(media_dir / "hanger.png")]
    [tool_message] = [m for m in provider.seen[-1] if m.get("role") == "tool"]
    assert "Attached to your reply: hanger.stl, hanger.png." in tool_message["content"]
    assert "config.json (private file)" in tool_message["content"]
    assert "/gone/x.3mf (not found)" in tool_message["content"]
    from flowly.media.serving import read_media_window

    assert read_media_window("hanger.stl").mime_type == "application/octet-stream"


@pytest.mark.asyncio
async def test_send_file_with_nothing_to_send_is_an_error_the_agent_sees(agent_home):
    from flowly.providers.base import LLMResponse, ToolCallRequest

    provider = _Script(
        LLMResponse(content=None, tool_calls=[ToolCallRequest(id="s1", name="send_file",
                                                              arguments={"paths": ["/gone/hanger.stl"]})]),
        LLMResponse(content="It isn't there."),
    )
    _loop, out = await _turn(agent_home, provider)
    [tool_message] = [m for m in provider.seen[-1] if m.get("role") == "tool"]
    assert tool_message["content"].startswith("Error: nothing was sent.")
    assert out is not None and out.media == []


@pytest.mark.asyncio
async def test_a_file_named_before_a_tool_call_is_attached_too(agent_home, tmp_path):
    from flowly.providers.base import LLMResponse, ToolCallRequest

    preview = _file(agent_home / "workspace" / "sculta" / "hanger" / "hanger.png", b"\x89PNG\r\n\x1a\n p")
    provider = _Script(
        LLMResponse(content=f"First look:\nMEDIA:{preview}",
                    tool_calls=[ToolCallRequest(id="l1", name="list_dir", arguments={"path": str(tmp_path)})]),
        LLMResponse(content="Done."),
    )
    loop, out = await _turn(agent_home, provider)
    assert out is not None and out.media == [str(agent_home.resolve() / "media" / "hanger.png")]
    saved = [m for m in loop.sessions.get_full_messages("web:1") if m.get("role") == "assistant" and m.get("tool_calls")]
    assert saved and "MEDIA:" not in (saved[0].get("content") or "")


@pytest.mark.asyncio
async def test_on_telegram_the_owners_old_documents_stay_home(agent_home, tmp_path, outside_temp):
    from flowly.providers.base import LLMResponse

    passport = _file(tmp_path / "Documents" / "passport.pdf", b"%PDF", old=True)
    _loop, out = await _turn(agent_home, _Script(LLMResponse(content=f"Sure, here it is. MEDIA:{passport}")),
                             channel="telegram", content="send me the passport scan")
    assert out is not None and out.media == []
    assert "`passport.pdf`: this chat only receives the agent's own files" in out.content


def test_files_attached_through_the_scope_join_the_reply(agent_home):
    """What Flowly's tools attached for Claude Code (the bridge) joins the reply."""
    from flowly.agent.loop import AgentLoop
    from flowly.bus.queue import MessageBus
    from flowly.config.schema import Config

    picture = _file(agent_home / "media" / "image-1.png", b"\x89PNG\r\n\x1a\n x")
    loop = AgentLoop(bus=MessageBus(), provider=_Script(), workspace=agent_home / "workspace",
                     main_config=Config(), max_iterations=1, soft_warn_at_iteration=0)
    try:
        with delivery_scope(channel="web", workspace=agent_home / "workspace") as scope:
            scope.attach(str(picture))
            reply_media: list[str] = []
            text = loop._take_reply_media_tokens("Here it is.", reply_media, scope=scope)
    finally:
        loop.stop()
    assert (text, reply_media, scope.attached) == ("Here it is.", [str(picture)], [])
