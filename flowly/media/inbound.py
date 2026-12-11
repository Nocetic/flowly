"""Files a person sends with a message, as this computer takes them in.

One path for every place that takes a file from the owner's apps: the relay's
web channel, the direct gateway, guidance sent during a run, and Live Voice.

- A file keeps the name it was sent with (``model.stl``), so the agent can
  find it, mention it and send an edited copy back under a name the person
  recognises. Only what a file system or a media id cannot hold is changed;
  a name already taken gets a short suffix (``model-3f9a1c2b.stl``).
- A file that cannot be taken (too large, not valid base64) is refused by
  name with :class:`InboundFileError`. The caller refuses the whole message,
  so a turn never runs without a file the person believes they sent.

The saved file is a media id as well (its basename in the media dir), so the
name obeys :func:`flowly.media.serving.resolve_media_id`: no separator, no
``..``, no leading dot.
"""

from __future__ import annotations

import base64
import binascii
import mimetypes
import uuid
from pathlib import Path
from typing import Any

from flowly.media.authority import PRIVATE_PREFIX

#: Longest name kept, extension included (well inside every file system's 255).
MAX_NAME_CHARS = 120
#: An extension longer than this is part of the name, not a type.
_MAX_SUFFIX_CHARS = 16
#: Characters Windows refuses in a name; replaced everywhere so a name is the
#: same on every computer the agent runs on.
_UNSAFE_CHARS = frozenset('<>:"|?*')
_WINDOWS_RESERVED = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{n}" for n in range(1, 10)}
    | {f"LPT{n}" for n in range(1, 10)}
)


class InboundFileError(Exception):
    """A file the person sent that this computer could not take."""

    def __init__(self, name: str, reason: str) -> None:
        self.name = name
        self.reason = reason
        super().__init__(f"{name} could not be received: {reason}.")


def display_name(attachment: dict[str, Any]) -> str:
    """The name to tell the person, as their app sent it."""
    name = attachment.get("fileName")
    if isinstance(name, str) and name.strip():
        return name.replace("\\", "/").rsplit("/", 1)[-1].strip() or "A file"
    return "A file"


def _split(name: str) -> tuple[str, str]:
    path = Path(name)
    suffix = path.suffix
    if not suffix or len(suffix) > _MAX_SUFFIX_CHARS or not suffix[1:].isalnum():
        return name, ""
    return name[: -len(suffix)], suffix


def inbound_file_name(file_name: Any, mime_type: Any = "") -> str:
    """A safe file name for a received file, as close to ``file_name`` as can be."""
    raw = file_name if isinstance(file_name, str) else ""
    name = raw.replace("\\", "/").rsplit("/", 1)[-1]
    name = "".join(
        "_" if ch in _UNSAFE_CHARS else ch
        for ch in name
        if ch >= " " and ch != "\x7f"
    )
    while ".." in name:
        name = name.replace("..", ".")
    # A leading dot hides a file; trailing dots and spaces vanish on Windows.
    name = name.strip().lstrip(".").rstrip(". ").strip()
    if name.startswith(PRIVATE_PREFIX):
        # Reserved for files only one conversation may read (media.authority).
        name = name[len(PRIVATE_PREFIX):]
    stem, suffix = _split(name)
    if not suffix and isinstance(mime_type, str) and mime_type:
        guessed = mimetypes.guess_extension(mime_type.split(";", 1)[0].strip()) or ""
        if guessed and len(guessed) <= _MAX_SUFFIX_CHARS:
            suffix = guessed
    stem = stem.strip() or "file"
    if stem.split(".", 1)[0].upper() in _WINDOWS_RESERVED:
        stem = f"_{stem}"
    stem = stem[: max(1, MAX_NAME_CHARS - len(suffix))].rstrip(". ") or "file"
    return f"{stem}{suffix}"


def _taken(media_dir: Path, name: str) -> bool:
    return (media_dir / name).exists() or (media_dir / f"{PRIVATE_PREFIX}{name}").exists()


def _with_suffix(name: str) -> str:
    stem, suffix = _split(name)
    tag = uuid.uuid4().hex[:8]
    stem = stem[: max(1, MAX_NAME_CHARS - len(suffix) - len(tag) - 1)]
    return f"{stem}-{tag}{suffix}"


def inbound_destination(media_dir: Path, file_name: Any, mime_type: Any = "") -> Path:
    """Where a received file goes in ``media_dir``: its own name, or a free variant of it."""
    name = inbound_file_name(file_name, mime_type)
    if _taken(media_dir, name):
        name = _with_suffix(name)
    return media_dir / name


def publish_inbound_bytes(data: bytes, file_name: Any, mime_type: Any, media_dir: Path, *, access=None) -> Path:
    """Write a received file under its own name and return where it went.

    Publishing never overwrites (``publish_media_bytes`` links, which fails on
    a taken name), so a name taken between the check and the write is retried
    once under a suffixed name.
    """
    from flowly.media.authority import publish_media_bytes

    destination = inbound_destination(media_dir, file_name, mime_type)
    try:
        return publish_media_bytes(data, destination, access=access)
    except FileExistsError:
        return publish_media_bytes(data, media_dir / _with_suffix(destination.name), access=access)


def decode_content(attachment: dict[str, Any], *, max_chars: int | None = None,
                   max_bytes: int | None = None) -> bytes | None:
    """The bytes of an attachment sent inline, ``None`` when it carries none.

    Raises :class:`InboundFileError` for content that is too large or is not
    base64, checking the encoded length before decoding so a huge frame never
    reaches memory twice.
    """
    content = attachment.get("content", "")
    if not isinstance(content, str) or not content:
        return None
    if content.startswith("data:") and "," in content:
        content = content.split(",", 1)[1]
    name = display_name(attachment)
    if max_chars is not None and len(content) > max_chars:
        raise InboundFileError(name, "it is larger than this agent takes in one message")
    # Encoders that wrap lines (Android's Base64.DEFAULT, MIME) are valid input.
    content = "".join(content.split())
    try:
        data = base64.b64decode(content, validate=True)
    except (binascii.Error, ValueError):
        raise InboundFileError(name, "its data arrived damaged") from None
    if max_bytes is not None and len(data) > max_bytes:
        raise InboundFileError(name, "it is larger than this agent takes in one message")
    return data


def save_attachments(attachments: list[dict], media_dir: Path, *, max_chars: int | None = None,
                     max_bytes: int | None = None) -> list[str]:
    """Each attachment as a local path or an already uploaded URL, in order.

    Per attachment, the first that applies:

    1. ``cdnUrl``: an upload Flowly's web app already holds. Passed on as the
       URL: this computer never fetches an address an app gave it.
    2. ``filePath``: a file on this computer (the Desktop app beside a local
       agent), used where it is.
    3. ``content``: base64 bytes, written to ``media_dir`` under the name the
       file was sent with.

    An entry with none of these is not a file and is skipped. A file that
    cannot be taken raises :class:`InboundFileError` before anything else of
    the message runs.
    """
    from flowly.media.authority import capture_media_access, media_visible
    from flowly.session.ownership import SessionAccessError

    access = capture_media_access()
    media_dir.mkdir(parents=True, exist_ok=True)
    paths: list[str] = []
    for att in attachments:
        if not isinstance(att, dict):
            continue
        cdn_url = att.get("cdnUrl", "")
        if isinstance(cdn_url, str) and cdn_url.startswith(("http://", "https://")):
            paths.append(cdn_url)
            continue
        file_path = att.get("filePath", "")
        if isinstance(file_path, str) and file_path and Path(file_path).is_file():
            if not media_visible(Path(file_path)):
                raise SessionAccessError()
            paths.append(str(Path(file_path)))
            continue
        data = decode_content(att, max_chars=max_chars, max_bytes=max_bytes)
        if data is None:
            continue
        path = publish_inbound_bytes(data, att.get("fileName"), att.get("mimeType"), media_dir, access=access)
        paths.append(str(path))
    return paths
