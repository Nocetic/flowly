"""Which folder a code session may work in, and when two sessions collide.

A code session runs Claude Code or Codex with write access to its folder,
so the folder is checked before every turn, not only at the start: a
folder may have been moved or replaced by a link since.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path


class FolderRefused(Exception):
    """A folder a code session may not use; ``reason`` is said to the owner."""

    def __init__(self, code: str, reason: str) -> None:
        super().__init__(reason)
        self.code = code
        self.reason = reason


_CASE_INSENSITIVE = sys.platform in ("darwin", "win32")


def folder_key(path: Path) -> str:
    """The folder as compared: resolved, case-folded where the file system is."""
    text = os.path.normpath(str(path))
    return text.casefold() if _CASE_INSENSITIVE else text


def _within(child: Path, parent: Path) -> bool:
    c, p = folder_key(child), folder_key(parent)
    if c == p:
        return True
    sep = os.sep
    return c.startswith(p.rstrip(sep) + sep)


def overlaps(a: Path, b: Path) -> bool:
    """The same folder, or one inside the other."""
    return _within(a, b) or _within(b, a)


def _flowly_roots() -> list[Path]:
    from flowly.profile import default_home, get_flowly_home

    roots = []
    for root in (get_flowly_home(), default_home()):
        try:
            roots.append(root.expanduser().resolve())
        except OSError:
            continue
    return roots


def resolve_folder(raw: str, *, user_home: Path | None = None) -> Path:
    """The folder a code session would work in, resolved; FolderRefused if it may not."""
    text = (raw or "").strip()
    if not text:
        raise FolderRefused("missing", "No folder was given.")
    home = (user_home or Path.home()).expanduser()
    if text == "~" or text.startswith("~/") or text.startswith("~\\"):
        text = str(home) + text[1:]
    path = Path(text)
    if not path.is_absolute():
        raise FolderRefused("relative", f"'{raw}' is not a full path. Give the folder's full path.")
    if not path.exists():
        raise FolderRefused("missing", f"There is no folder at {path}.")
    try:
        resolved = path.resolve(strict=True)
    except (OSError, RuntimeError):
        raise FolderRefused("missing", f"The folder {path} cannot be opened.") from None
    if not resolved.is_dir():
        raise FolderRefused("not_a_folder", f"{path} is a file, not a folder.")

    try:
        home_resolved = home.resolve()
    except OSError:
        home_resolved = home
    if _within(home_resolved, resolved) or resolved.parent == resolved:
        raise FolderRefused(
            "too_broad",
            f"{resolved} is too broad for a code session. Choose a project folder.",
        )
    for root in _flowly_roots():
        if _within(resolved, root) or _within(root, resolved):
            raise FolderRefused("flowly_home", "A code session cannot work in Flowly's own folder.")

    from flowly.agent.tools.filesystem import _get_denied_paths
    from flowly.protected_paths import is_protected_path

    if is_protected_path(resolved):
        raise FolderRefused("protected", f"{resolved} holds private keys or credentials.")
    for denied in _get_denied_paths():
        try:
            denied_resolved = denied.resolve()
        except OSError:
            continue
        if _within(resolved, denied_resolved):
            raise FolderRefused("flowly_home", "A code session cannot work in Flowly's own folder.")
    return resolved
