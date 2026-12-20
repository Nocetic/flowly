"""Files the owner gives a code session, the same for every engine.

The owner attaches files to a message they write into a code session (from
its pane or the new-session sheet). They are saved on this computer the way
a chat message's files are (:func:`flowly.media.inbound.save_attachments`),
kept on the turn's run (``SubagentRunRecord.media``) and its task row
(``media``, so history shows them), and reach the engine in two ways:

* **Natively**, what the engine takes in its own turn input. Each engine's
  runner says which files it shows itself (:data:`NATIVE_IMAGE_TYPES` for
  pictures, today Claude Code's image blocks and Codex's ``localImage``).
* **By path**, everything: the turn's text ends with a list of the files and
  where they are, so the engine opens them with its own tools (a PDF, a log,
  a zip, or a picture an engine does not take). A future engine that takes
  nothing natively still gets every file this way.
"""

from __future__ import annotations

import mimetypes
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: The most files one message to a code session carries (the chat's own limit).
MAX_TURN_FILES = 10
#: Picture types the engines show natively (Anthropic's and OpenAI's image inputs).
NATIVE_IMAGE_TYPES = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})


class OwnerFilesRefused(ValueError):
    """Why the files given with a message cannot be taken (said to the owner)."""


@dataclass(frozen=True)
class TurnFile:
    """One file a turn carries: where it is on this computer and what it is."""

    path: str
    name: str
    mime: str

    @property
    def picture(self) -> bool:
        """A picture an engine can be shown (not only told the path of)."""
        return self.mime in NATIVE_IMAGE_TYPES


def turn_files(paths: list[str] | None) -> list[TurnFile]:
    """The turn's files that are still on this computer, in order.

    A path that is gone (removed since the message was written) or is not a
    local file is left out: the engine is never told of a file it cannot open.
    """
    files: list[TurnFile] = []
    for raw in paths or []:
        if not isinstance(raw, str) or not raw or raw.startswith(("http://", "https://")):
            continue
        try:
            path = Path(raw)
            if not path.is_file():
                continue
        except (OSError, ValueError):
            continue
        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
        files.append(TurnFile(path=str(path), name=path.name, mime=mime))
    return files[:MAX_TURN_FILES]


def with_files_note(text: str, files: list[TurnFile], shown: set[str] | None = None) -> str:
    """The turn's text with the list of its files and where they are.

    ``shown``: the paths the engine also gets natively (marked so; it still
    learns the path, to edit or copy the file).
    """
    if not files:
        return text
    shown = shown or set()
    lines = ["Files the owner attached (on this computer; open them from these paths):"]
    for file in files:
        mark = " — the picture is attached above" if file.path in shown else ""
        lines.append(f"- {file.name} ({file.mime}): {file.path}{mark}")
    note = "\n".join(lines)
    return f"{text}\n\n{note}" if text.strip() else note


def save_owner_files(attachments: Any) -> list[str]:
    """The files sent with an owner's message, saved on this computer.

    ``attachments`` is ``chat.send``'s shape. A file the app uploaded to
    Flowly's storage first (``cdnUrl``) is refused: an engine reads files on
    this computer, and this computer never fetches an address an app gave it.
    """
    from flowly.media.inbound import InboundFileError, save_attachments
    from flowly.profile import get_flowly_home

    if attachments is None:
        return []
    if not isinstance(attachments, list):
        raise OwnerFilesRefused("attachments must be a list.")
    if len(attachments) > MAX_TURN_FILES:
        raise OwnerFilesRefused(f"A message to a code session carries at most {MAX_TURN_FILES} files.")
    for item in attachments:
        if not isinstance(item, dict):
            raise OwnerFilesRefused("Each attachment is an object.")
        if item.get("cdnUrl"):
            raise OwnerFilesRefused("A code session takes files sent with the message itself, not uploaded first.")
    try:
        return save_attachments(attachments, get_flowly_home() / "media")
    except InboundFileError as exc:
        raise OwnerFilesRefused(str(exc)) from exc
