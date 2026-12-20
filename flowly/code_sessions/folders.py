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


def _resolved(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return path


def _resolved_all(paths) -> list[Path]:
    return [_resolved(Path(p)) for p in paths]


def _system_trees() -> list[Path]:
    """The operating system's own folders: never a project, nor anything in them."""
    if sys.platform == "win32":
        names = ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "ProgramData")
        return _resolved_all(os.environ[n] for n in names if os.environ.get(n))
    roots = ["/etc", "/usr", "/bin", "/sbin", "/boot", "/dev", "/proc", "/sys", "/lib", "/lib64",
             "/var/db", "/var/lib", "/var/log", "/var/root", "/root", "/snap"]
    if sys.platform == "darwin":
        roots += ["/System", "/Library", "/Applications", "/cores", "/private/etc", "/private/var/db",
                  "/private/var/log", "/private/var/root", "/opt/homebrew", "/opt/local"]
    return _resolved_all(r for r in roots if os.path.exists(r))


def _shared_containers() -> list[Path]:
    """Folders that hold many people's or programs' things: refused themselves, projects in them are fine."""
    if sys.platform == "win32":
        drive = os.environ.get("SystemDrive", "C:") + os.sep
        return _resolved_all([drive, os.path.join(drive, "Users"), os.environ.get("TEMP", "")])
    roots = ["/tmp", "/var", "/var/tmp", "/opt", "/home", "/mnt", "/media", "/srv"]
    if sys.platform == "darwin":
        roots += ["/private", "/private/tmp", "/private/var", "/private/var/folders",
                  "/Users", "/Users/Shared", "/Volumes"]
    return _resolved_all(r for r in roots if os.path.exists(r))


# The home folder's own app data: settings, caches and installed programs
# (Flowly's among them). A code session writes where it works.
_HOME_APP_DATA = ("Library", "AppData", ".local", ".cache", ".Trash", "Applications")
# Inside the home's app data, folders where people do keep projects (iCloud
# Drive, Obsidian vaults, Dropbox, Google Drive): two levels down is a project.
_HOME_SYNCED = (("Library", "Mobile Documents"), ("Library", "CloudStorage"))
# The home folder's broad containers: refused themselves.
_HOME_CONTAINERS = ("Desktop", "Documents", "Downloads", "Developer", "Projects", "Pictures", "Movies",
                    "Music", "Public", "Dropbox", "iCloud Drive (Archive)", "OneDrive")
# Claude Code's and Codex's own settings and sessions. Working there, the tool
# could rewrite its own permissions.
_TOOL_HOMES = (".claude", ".codex")


def _check_not_system_or_app_data(resolved: Path, home: Path) -> None:
    for name in _TOOL_HOMES:
        if _within(resolved, _resolved(home / name)):
            raise FolderRefused(
                "tool_settings",
                f"{resolved} holds Claude Code's or Codex's own settings; a code session cannot work there.",
            )
    for root in _system_trees():
        if _within(resolved, root):
            raise FolderRefused("system", f"{resolved} is part of the system. Choose a project folder.")
    if any(folder_key(resolved) == folder_key(c) for c in _shared_containers()):
        raise FolderRefused(
            "too_broad", f"{resolved} is too broad for a code session. Choose a project folder.",
        )
    for parts in _HOME_SYNCED:
        synced = _resolved(home.joinpath(*parts))
        if _within(resolved, synced):
            depth = len(resolved.parts) - len(synced.parts)
            if depth < 2:
                raise FolderRefused(
                    "too_broad", f"{resolved} is too broad for a code session. Choose a project folder.",
                )
            return
    for name in _HOME_APP_DATA:
        if _within(resolved, _resolved(home / name)):
            raise FolderRefused(
                "app_data", f"{resolved} holds apps' own files, not a project. Choose a project folder.",
            )


def _check_not_a_home_container(resolved: Path, home: Path) -> None:
    """~/Documents, ~/.config and the like hold many things: projects go inside them."""
    if resolved.parent == home and (resolved.name.startswith(".") or resolved.name in _HOME_CONTAINERS):
        raise FolderRefused(
            "too_broad", f"{resolved} is too broad for a code session. Choose a project folder.",
        )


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
        if overlaps(resolved, root):
            raise FolderRefused("flowly_home", "A code session cannot work in Flowly's own folder.")

    from flowly.agent.tools.filesystem import _get_denied_paths
    from flowly.protected_paths import _hardcoded_protected_roots, is_protected_path

    if is_protected_path(resolved):
        raise FolderRefused("protected", f"{resolved} holds private keys or credentials.")
    for denied in _get_denied_paths():
        try:
            denied_resolved = denied.resolve()
        except OSError:
            continue
        if _within(resolved, denied_resolved):
            raise FolderRefused("flowly_home", "A code session cannot work in Flowly's own folder.")
    _check_not_system_or_app_data(resolved, home_resolved)
    # Not inside a private place, but holding one (~/.docker holds its login).
    if any(_within(root, resolved) for root in _resolved_all(_hardcoded_protected_roots())):
        raise FolderRefused("protected", f"{resolved} holds private keys or credentials.")
    _check_not_a_home_container(resolved, home_resolved)
    return resolved
