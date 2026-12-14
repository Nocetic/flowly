"""The owner's files in a code session (flowly.code_sessions.files).

The same for every engine: saved on this computer, kept on the turn's run and
its task row, every file's path in the engine's text. Each engine's runner
also passes the pictures in its own turn input: Claude Code's image blocks,
Codex's ``localImage``.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
from pathlib import Path

import pytest

from flowly.code_sessions.claude_runner import claude_content
from flowly.code_sessions.files import (
    MAX_TURN_FILES,
    OwnerFilesRefused,
    TurnFile,
    save_owner_files,
    turn_files,
    with_files_note,
)

from tests.test_code_session_runs import (  # noqa: F401 — fixtures
    FakeEngine,
    _ended,
    _folder,
    _idle,
    _manager,
    _rows,
    engines_here,
    home,
)
from tests.test_feature_rpc_code_sessions import _call, _start_params, wired  # noqa: F401


def _png(width: int = 4, height: int = 4) -> bytes:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (width, height), (200, 30, 30)).save(buf, format="PNG")
    return buf.getvalue()


def _attachment(name: str, data: bytes, mime: str) -> dict:
    return {"fileName": name, "mimeType": mime, "content": base64.b64encode(data).decode(), "size": len(data)}


# ── The shared layer ────────────────────────────────────────────────────────

def test_turn_files_keep_local_files_in_order_and_leave_out_what_is_gone(tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"x")
    log = tmp_path / "build.log"
    log.write_text("error")
    files = turn_files([str(shot), str(tmp_path / "gone.pdf"), "https://cdn.example/a.png", str(log), ""])
    assert files[0] == TurnFile(str(shot), "shot.png", "image/png")
    assert [f.name for f in files] == ["shot.png", "build.log"]
    assert files[0].picture is True and files[1].picture is False


def test_the_note_lists_every_file_with_its_path_and_marks_the_ones_shown(tmp_path):
    files = [TurnFile("/w/shot.png", "shot.png", "image/png"), TurnFile("/w/spec.pdf", "spec.pdf", "application/pdf")]
    note = with_files_note("Fix the header.", files, {"/w/shot.png"})
    assert note.startswith("Fix the header.\n\nFiles the owner attached")
    assert "- shot.png (image/png): /w/shot.png — the picture is attached above" in note
    assert "- spec.pdf (application/pdf): /w/spec.pdf" in note and "spec.pdf (application/pdf): /w/spec.pdf —" not in note
    # Files alone: the note is the whole text; no files: the text is untouched.
    assert with_files_note("", files).startswith("Files the owner attached")
    assert with_files_note("Fix it.", []) == "Fix it."


def test_owner_files_are_saved_in_the_media_folder(home):
    paths = save_owner_files([_attachment("shot.png", _png(), "image/png")])
    assert len(paths) == 1 and Path(paths[0]).is_file()
    assert Path(paths[0]).resolve().is_relative_to((home / "media").resolve())
    assert save_owner_files(None) == []


@pytest.mark.parametrize("attachments, message", [
    ("a.png", "attachments must be a list."),
    (["a.png"], "Each attachment is an object."),
    ([{"fileName": "a.png", "mimeType": "image/png", "cdnUrl": "https://cdn.example/a.png", "s3Key": "k"}],
     "A code session takes files sent with the message itself, not uploaded first."),
    ([{"fileName": f"{i}.txt", "mimeType": "text/plain", "content": "eA=="} for i in range(MAX_TURN_FILES + 1)],
     f"A message to a code session carries at most {MAX_TURN_FILES} files."),
    ([{"fileName": "a.txt", "mimeType": "text/plain", "content": "not base64!"}],
     "a.txt could not be received: its data arrived damaged."),
])
def test_owner_files_refused_say_why_and_save_nothing(home, attachments, message):
    with pytest.raises(OwnerFilesRefused) as error:
        save_owner_files(attachments)
    assert str(error.value) == message
    assert not any((home / "media").glob("*")) if (home / "media").exists() else True


# ── Each engine's own input ─────────────────────────────────────────────────

def test_claude_code_gets_pictures_as_image_blocks_and_every_path_in_the_text(tmp_path):
    shot = tmp_path / "shot.png"
    shot.write_bytes(_png(3000, 1000))
    spec = tmp_path / "spec.pdf"
    spec.write_bytes(b"%PDF-1.4")
    blocks = claude_content("Fix the header.", turn_files([str(shot), str(spec)]))
    assert [b["type"] for b in blocks] == ["image", "text"]
    source = blocks[0]["source"]
    assert source["type"] == "base64" and source["media_type"] == "image/jpeg"
    from PIL import Image

    # Sent at Anthropic's own limit, not the chat's small one, so text in a screenshot stays readable.
    assert 1560 <= max(Image.open(io.BytesIO(base64.b64decode(source["data"]))).size) <= 1568
    assert f"{shot} — the picture is attached above" in blocks[1]["text"]
    assert f"spec.pdf (application/pdf): {spec}" in blocks[1]["text"]


def test_claude_code_gets_a_picture_it_cannot_read_by_its_path_only(tmp_path):
    broken = tmp_path / "broken.png"
    broken.write_bytes(b"\x89PNG not really" * 50_000)  # unreadable and too large for the raw fallback
    blocks = claude_content("Look.", turn_files([str(broken)]))
    assert [b["type"] for b in blocks] == ["text"]
    assert f"broken.png (image/png): {broken}" in blocks[0]["text"]
    assert "attached above" not in blocks[0]["text"]


def test_codex_gets_pictures_as_local_images_after_the_text():
    from flowly.codex.session import CodexSession, CodexSessionConfig

    session = CodexSession(config=CodexSessionConfig(codex_bin="codex", cwd="/w"))
    session._turn_images = ["/w/shot.png"]
    items = session._build_input_items("Fix the header.")
    assert items[-2:] == [{"type": "text", "text": "Fix the header."}, {"type": "localImage", "path": "/w/shot.png"}]
    session._turn_images = []
    assert session._build_input_items("Hi.")[-1] == {"type": "text", "text": "Hi."}


@pytest.mark.asyncio
async def test_the_codex_runner_passes_pictures_natively_and_every_path_in_the_text(tmp_path):
    from flowly.code_sessions.codex_runner import run_codex_turn
    from flowly.codex.session import TurnResult

    seen: dict = {}

    class FakeSession:
        pid = 0

        def __init__(self, **kwargs):
            self.thread_id = "T1"

        def set_thread_id(self, thread_id):
            self.thread_id = thread_id

        async def ensure_client(self):
            return None

        async def run_turn(self, text, **kwargs):
            seen["text"], seen["images"] = text, kwargs.get("images")
            return TurnResult(final_text="Done.", thread_id="T1")

        async def close(self):
            return None

    async def nothing(*args, **kwargs):
        return None

    files = [TurnFile("/w/shot.png", "shot.png", "image/png"), TurnFile("/w/build.log", "build.log", "text/plain")]
    turn = await run_codex_turn(
        codex_bin="codex", text="Fix it.", cwd=str(tmp_path), session_id="", adopt="", title="t",
        setting="auto", security="full", model="", effort="", timeout_s=60, on_text=nothing,
        on_message=nothing, approval_callback=nothing, should_cancel=lambda: False,
        session_factory=FakeSession, files=files,
    )
    assert turn.final_text == "Done."
    assert seen["images"] == ["/w/shot.png"]
    assert "shot.png (image/png): /w/shot.png — the picture is attached above" in seen["text"]
    assert "build.log (text/plain): /w/build.log" in seen["text"] and "build.log —" not in seen["text"]


# ── Through the owner's calls ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_start_and_send_carry_files_to_the_engine_and_the_task_row(tmp_path, home, wired):
    engine = FakeEngine()
    manager = wired(_manager(home, tmp_path, engine=engine))
    out = await _call("code.sessions.start", _start_params(
        _folder(tmp_path), attachments=[_attachment("shot.png", _png(), "image/png")]))
    first = await _ended(manager, out["runId"])
    assert len(first.media) == 1 and Path(first.media[0]).is_file()
    assert [(f.name, f.picture) for f in engine.calls[0]["files"]] == [("shot.png", True)]
    task_row = _rows(manager, out["threadId"])[0]
    assert task_row["role"] == "user" and task_row["media"] == first.media

    # Files alone are a message too.
    sent = await _call("code.sessions.send", {"threadId": out["threadId"],
                                              "attachments": [_attachment("build.log", b"boom", "text/plain")]})
    second = await _ended(manager, sent["runId"])
    assert second.task == "" and [f.name for f in engine.calls[1]["files"]] == ["build.log"]

    # History shows them as a chat history does.
    page = await _call("subagents.history", {"threadId": out["threadId"]})
    users = [m for m in page["messages"] if m["role"] == "user"]
    assert [a.get("fileName") for a in users[0]["attachments"]] == ["shot.png"]
    assert [a.get("fileName") for a in users[1]["attachments"]] == ["build.log"]


@pytest.mark.asyncio
async def test_files_sent_during_a_turn_wait_with_their_message(tmp_path, home, wired):
    engine = FakeEngine()
    engine.gate = asyncio.Event()
    manager = wired(_manager(home, tmp_path, engine=engine))
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path)))
    await asyncio.sleep(0.05)
    queued = await _call("code.sessions.send", {"threadId": out["threadId"], "text": "And this one.",
                                                "attachments": [_attachment("shot.png", _png(), "image/png")]})
    assert queued == {"ok": True, "queued": True}
    kept = manager.registry.get_thread(out["threadId"]).pending_mail[0]
    assert len(kept["media"]) == 1

    engine.gate.set()
    await _ended(manager, out["runId"])
    await _idle(manager)
    second = manager.registry.get(manager.registry.get_thread(out["threadId"]).runs[1])
    assert second.media == kept["media"]
    assert [f.name for f in engine.calls[1]["files"]] == ["shot.png"]


@pytest.mark.asyncio
async def test_refused_files_start_nothing(tmp_path, home, wired):
    from flowly.channels.feature_rpc import FeatureRpcError

    manager = wired(_manager(home, tmp_path))
    uploaded = [{"fileName": "a.png", "mimeType": "image/png", "cdnUrl": "https://cdn.example/a.png", "s3Key": "k"}]
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.start", _start_params(_folder(tmp_path), attachments=uploaded))
    assert error.value.code == "INVALID"
    assert manager.registry.threads() == []
    # A message with neither words nor files is still empty.
    out = await _call("code.sessions.start", _start_params(_folder(tmp_path, "other")))
    await _ended(manager, out["runId"])
    with pytest.raises(FeatureRpcError) as error:
        await _call("code.sessions.send", {"threadId": out["threadId"], "attachments": []})
    assert error.value.code == "INVALID" and str(error.value) == "text is required"


def test_a_run_record_with_bad_media_is_refused_and_an_old_one_reads_none():
    from dataclasses import asdict

    from flowly.agent.subagent_registry import SubagentRegistry, SubagentRunRecord

    stored = asdict(SubagentRunRecord(run_id="r", child_session_key="c", parent_session_key="p",
                                      parent_channel="desktop", parent_chat_id="x", task="t", label="t",
                                      model="m", cleanup="keep", created_at=1.0))
    with pytest.raises(ValueError, match="invalid run media"):
        SubagentRegistry._decode(json.loads(json.dumps(stored | {"media": [1]})))
    old = {k: v for k, v in stored.items() if k != "media"}
    assert SubagentRegistry._decode(old).media == []
