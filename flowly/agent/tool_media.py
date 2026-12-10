"""A tool's pictures, kept so every app shows them in the tool's row.

A tool that returns a picture (an MCP server's render, a browser screenshot,
a picture Claude Code read, a screenshot or generated image) used to reach the
apps as text: ``[image]`` or a raw ``MEDIA:`` path. The person saw it only if
the agent attached it to its reply.

Here the picture is captured when the tool returns, from sources Flowly wrote
itself, and stored content-addressed in the media dir as ``tool-<sha256>``.
The paths ride the tool message as ``media``: saved with the turn (a history
row turns ``media`` into ``attachments``) and sent on the live
``iteration_step`` as ``attachments``. The ``tool-`` prefix keeps these
working pictures out of the media library (``flowly.media.library``), which
is for what the agent made for the person.

What is never trusted: a ``MEDIA:`` path in a tool result that points outside
Flowly's media dir. A web page or a server's text can write one, and a tool row
must not become a way to read the owner's files.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
from pathlib import Path
from typing import Any, Iterable

from loguru import logger

#: The most pictures one tool row shows.
MAX_TOOL_MEDIA = 8
#: The largest picture kept for a row.
MAX_TOOL_MEDIA_BYTES = 25 * 1024 * 1024
#: Name prefix of a tool's pictures in the media dir; the library skips it.
TOOL_MEDIA_PREFIX = "tool-"
#: What a tool row shows: pictures, sound and video. Documents stay in replies.
_ROW_MIME_PREFIXES = ("image/", "audio/", "video/")

_MEDIA_TOKEN = re.compile(r"MEDIA:(/[^\s`\"'<>]+)")
_TRAILING = ".,;:!?)]}"


def sniff_image_mime(raw: bytes) -> str | None:
    """The picture type the bytes say they are: PNG, JPEG, GIF or WebP."""
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    return None


def _media_dir() -> Path:
    from flowly.profile import get_flowly_home

    path = get_flowly_home() / "media"
    path.mkdir(parents=True, exist_ok=True)
    return path


def store_image_bytes(raw: bytes) -> str | None:
    """Keep a picture's bytes for a tool row; the path, or None when they are no picture."""
    if not isinstance(raw, (bytes, bytearray)) or not raw or len(raw) > MAX_TOOL_MEDIA_BYTES:
        return None
    mime = sniff_image_mime(bytes(raw[:16]))
    if mime is None:
        return None
    from flowly.mcp.media_cache import cache_bytes

    cached = cache_bytes(bytes(raw), mime, max_bytes=MAX_TOOL_MEDIA_BYTES,
                         directory=_media_dir(), prefix=TOOL_MEDIA_PREFIX)
    return str(cached.path) if cached else None


def store_base64_image(data: Any) -> str | None:
    """Keep a base64 picture; the declared type is ignored, the bytes decide."""
    if not isinstance(data, str) or not data:
        return None
    if len(data) > ((MAX_TOOL_MEDIA_BYTES + 2) // 3) * 4 + 4:
        return None
    try:
        raw = base64.b64decode(data, validate=True)
    except (binascii.Error, ValueError):
        return None
    return store_image_bytes(raw)


def store_data_url(url: Any) -> str | None:
    """Keep a ``data:image/…;base64,`` picture."""
    if not isinstance(url, str) or not url.startswith("data:image/"):
        return None
    head, _, data = url.partition(",")
    if not head.endswith(";base64"):
        return None
    return store_base64_image(data)


def _row_mime(path: Path | str) -> bool:
    from flowly.media.assets import guess_mime

    return guess_mime(path).startswith(_ROW_MIME_PREFIXES)


def _publish(path: Path) -> str | None:
    """``path`` as a ``tool-`` file directly in the media dir, where clients fetch it."""
    media_dir = _media_dir().resolve()
    try:
        source = path.resolve(strict=True)
    except (OSError, RuntimeError):
        return None
    if source.parent == media_dir:
        return str(source)
    name = source.name if source.name.startswith(TOOL_MEDIA_PREFIX) else TOOL_MEDIA_PREFIX + source.name
    target = media_dir / name
    try:
        if target.exists():
            return str(target) if target.samefile(source) or target.read_bytes() == source.read_bytes() else None
        try:
            os.link(source, target)
        except OSError:
            import shutil

            shutil.copy2(source, target)
        return str(target)
    except OSError as exc:
        logger.debug("[tool-media] could not publish {}: {}", source, exc)
        return None


def flowly_media_in_text(text: Any) -> list[str]:
    """The files a tool result names with ``MEDIA:`` inside Flowly's own media dir.

    That is where Flowly caches an MCP server's image and audio blocks
    (:mod:`flowly.mcp.media_cache`). Any other path is ignored.
    """
    if not isinstance(text, str) or "MEDIA:" not in text:
        return []
    root = _media_dir().resolve()
    out: list[str] = []
    for match in _MEDIA_TOKEN.finditer(text):
        raw = match.group(1)
        while raw and raw[-1] in _TRAILING and not os.path.exists(raw):
            raw = raw[:-1]
        try:
            path = Path(raw).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if root in path.parents and path.is_file() and _row_mime(path):
            out.append(str(path))
    return out


def browser_picture(raw_result: Any) -> str | None:
    """The screenshot a ``browser_tab`` result shows the model, kept for its row."""
    if not isinstance(raw_result, str) or "_render_as_image" not in raw_result:
        return None
    try:
        parsed = json.loads(raw_result)
    except (TypeError, ValueError):
        return None
    if not isinstance(parsed, dict) or not parsed.get("_render_as_image"):
        return None
    return store_data_url(parsed.get("image_data_url"))


def tool_media(tool_name: str, raw_result: Any, *, attached: Iterable[str] = ()) -> list[str]:
    """The pictures, sound and video a tool's row shows, as media-dir paths.

    ``attached`` are the files the tool's reply-media envelope already put on
    the reply (a screenshot, a generated image): the row shows them too.
    """
    paths: list[str] = []

    def add(candidate: str | Path | None) -> None:
        if candidate is None or len(paths) >= MAX_TOOL_MEDIA:
            return
        published = _publish(Path(candidate))
        if published and published not in paths:
            paths.append(published)

    for path in attached:
        if isinstance(path, str) and path and not path.startswith(("http://", "https://")) \
                and Path(path).is_file() and _row_mime(path):
            add(path)
    for path in flowly_media_in_text(raw_result):
        add(path)
    if tool_name == "browser_tab":
        add(browser_picture(raw_result))
    return paths


def tool_media_attachments(paths: Iterable[str]) -> list[dict[str, Any]]:
    """Attachment V2 records for a tool row's media: media id plus a small preview.

    The same records a reply's attachments use (``chat.history``), so every
    client draws them with the code it already has.
    """
    wanted = [p for p in paths if isinstance(p, str) and p]
    if not wanted:
        return []
    from flowly.gateway.server import _reply_media_attachments

    return _reply_media_attachments(wanted[:MAX_TOOL_MEDIA])
