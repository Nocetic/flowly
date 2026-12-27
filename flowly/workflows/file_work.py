"""A workflow's file step, done on the agent's own gateway (``runtime.workflow.file``).

The profile host asks the agent the step names; this module answers in that
agent's process, so its own home, workspace and file rules apply
(``flowly.workflows.file_rules``). Nothing here trusts the path as written:
it is resolved (every link followed) and judged as the real place, then
opened without following a link again. Where the system has folder handles
(macOS, Linux), the folders are walked one by one from the top of the disk and
none may be a link, so a link put in between the check and the open is
refused rather than followed. Without them (Windows) the path is resolved
again right before it is opened and must not have changed.

A file with more than one name (a hard link) is not read or appended to: its
other name may be a protected place, and nothing can tell. A write replaces
the file through a temporary file in the same folder and a rename, so the old
file stays whole until the new one is complete; the replaced file's mode is
kept. ``dryRun`` (a trial) does every check and changes nothing.

The answer is ``{"ok": True, ...}`` or ``{"ok": False, "code", "error"}``
with one of the step codes (``FILE_*``) or ``""`` and a sentence the owner
can act on. A call that is not well formed raises ``ValueError``.
"""

from __future__ import annotations

import asyncio
import errno
import mimetypes
import os
import secrets
import stat
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from flowly.workflows.file_rules import (
    FILE_ACTIONS,
    MAX_FILE_BYTES,
    MAX_READ_BYTES,
    MAX_TEXT_BYTES,
    MAX_WRITE_BYTES,
    FileScope,
    clean_path,
    refusal,
)

_KEYS = frozenset({"action", "path", "text", "dryRun"})
_CLOEXEC = getattr(os, "O_CLOEXEC", 0)
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_NONBLOCK = getattr(os, "O_NONBLOCK", 0)
#: Windows opens a file as text without it: line ends change and a read stops at the first 0x1A.
_BINARY = getattr(os, "O_BINARY", 0)
_DIRECTORY = getattr(os, "O_DIRECTORY", 0)
#: Whether folders can be held open and walked without following a link.
_DIR_HANDLES = bool(_NOFOLLOW and _DIRECTORY and os.open in os.supports_dir_fd)
_VERBS = {"read": "read", "write": "write to", "append": "add to"}
_CHUNK = 1024 * 1024


class _Refused(Exception):  # noqa: N818 - a signal inside this module, never raised out of it
    def __init__(self, code: str, sentence: str) -> None:
        super().__init__(sentence)
        self.code = code
        self.sentence = sentence


def _size(count: int) -> str:
    if count >= 1024 * 1024 and count % (1024 * 1024) == 0:
        return f"{count // (1024 * 1024)} MB"
    if count >= 1024 * 1024:
        return f"{count / (1024 * 1024):.1f} MB"
    if count >= 1024:
        return f"{count / 1024:.1f} KB"
    return f"{count} bytes"


def _mime(name: str, is_text: bool) -> str:
    guessed, _ = mimetypes.guess_type(name)
    return guessed or ("text/plain" if is_text else "application/octet-stream")


def _params(raw: Any) -> tuple[str, str, str, bool]:
    if not isinstance(raw, Mapping) or set(raw) - _KEYS:
        raise ValueError("A file step's call takes action, path, text and dryRun.")
    action, path, text, dry = raw.get("action"), raw.get("path"), raw.get("text"), raw.get("dryRun")
    if action not in FILE_ACTIONS:
        raise ValueError("A file step's action is read, write or append.")
    if not isinstance(path, str) or not isinstance(dry, bool):
        raise ValueError("A file step's call needs its path and whether it is a trial.")
    if action == "read":
        if text is not None:
            raise ValueError("A read takes no text.")
        text = ""
    elif not isinstance(text, str):
        raise ValueError("A write or an append needs its text.")
    return action, path, text, dry


def file_work(params: Any, *, workspace: Path | None) -> dict[str, Any]:
    """Do one file step for this process's agent; see the module's docstring."""
    action, raw_path, text, dry = _params(params)
    path, problem = clean_path(raw_path)
    if problem:
        return {"ok": False, "code": "FILE_PATH_INVALID", "error": problem}
    try:
        real = Path(os.path.realpath(path))
        why = refusal(real, action, FileScope.here(workspace))
        if why:
            raise _Refused("FILE_NOT_ALLOWED", f"This step cannot {_VERBS[action]} {path}: {why}")
        if action == "read":
            return _read(real, path)
        data = (text + "\n" if action == "append" else text).encode("utf-8", "replace")
        if len(data) > MAX_WRITE_BYTES:
            raise _Refused(
                "FILE_TOO_LARGE",
                f"The text to {'add' if action == 'append' else 'write'} is {_size(len(data))}; a file step "
                f"writes at most {_size(MAX_WRITE_BYTES)} at a time.",
            )
        if action == "write":
            return _write(real, path, data, dry)
        return _append(real, path, data, dry)
    except _Refused as refused:
        return {"ok": False, "code": refused.code, "error": refused.sentence}
    except PermissionError:
        return {
            "ok": False,
            "code": "FILE_NOT_ALLOWED",
            "error": f"The system does not let this agent {_VERBS[action]} {path} (permission denied).",
        }
    except OSError as exc:
        said = exc.strerror or type(exc).__name__
        return {"ok": False, "code": "", "error": f"This step could not {_VERBS[action]} {path}: {said}."}


# ── opening without following links ─────────────────────────────────


def _moved(path: str) -> _Refused:
    return _Refused(
        "FILE_NOT_ALLOWED",
        f"{path} changed into a link while it was being checked, so it was not touched. Run the step again.",
    )


def _no_folder(folder: Path, path: str) -> _Refused:
    return _Refused(
        "FILE_NOT_FOUND",
        f"The folder {folder} does not exist, so there is no {path}. Make the folder first, or choose another.",
    )


class _Folder:
    """The folder a step's file is in, held so its name cannot be swapped for a link."""

    def __init__(self, real: Path, path: str) -> None:
        self.real = real
        self.folder = real.parent
        self.name = real.name
        self.path = path
        self.fd: int | None = None

    def __enter__(self) -> _Folder:
        if not self.name:
            raise _Refused("FILE_NOT_FOUND", f"{self.path} is a folder, not a file. Name a file in it.")
        if not _DIR_HANDLES:
            if not self.folder.is_dir():
                raise _no_folder(self.folder, self.path)
            self.recheck()
            return self
        fd = os.open(self.folder.anchor, os.O_RDONLY | _DIRECTORY | _CLOEXEC)
        try:
            for index, part in enumerate(self.folder.parts[1:], start=2):
                try:
                    step = os.open(part, os.O_RDONLY | _DIRECTORY | _NOFOLLOW | _CLOEXEC, dir_fd=fd)
                except OSError as exc:
                    if exc.errno == errno.ELOOP or os.path.islink(Path(*self.folder.parts[:index])):
                        raise _moved(self.path) from exc
                    if exc.errno in (errno.ENOENT, errno.ENOTDIR):
                        raise _no_folder(self.folder, self.path) from exc
                    raise
                os.close(fd)
                fd = step
        except BaseException:
            os.close(fd)
            raise
        self.fd = fd
        return self

    def __exit__(self, *_exc: object) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None

    def where(self, name: str) -> str:
        """``name`` as ``os`` calls take it: bare beside a held folder, else whole."""
        return name if self.fd is not None else str(self.folder / name)

    def recheck(self) -> None:
        """Without folder handles: the path must still resolve to where it was judged."""
        if self.fd is None and os.path.realpath(self.folder / self.name) != str(self.real):
            raise _moved(self.path)

    def lstat(self) -> os.stat_result | None:
        try:
            return os.stat(self.where(self.name), dir_fd=self.fd, follow_symlinks=False)
        except FileNotFoundError:
            return None

    def open(self, flags: int, mode: int = 0o666) -> int:
        self.recheck()
        try:
            return os.open(self.where(self.name), flags | _BINARY | _NOFOLLOW | _CLOEXEC, mode, dir_fd=self.fd)
        except OSError as exc:
            if exc.errno == errno.ELOOP or (exc.errno == errno.EMLINK and _NOFOLLOW):
                raise _moved(self.path) from exc
            raise

    def sync(self) -> None:
        if self.fd is not None:
            try:
                os.fsync(self.fd)
            except OSError:
                pass  # not every system syncs a folder; the rename is done either way


def _check_file(info: os.stat_result, path: str, *, writing: bool) -> None:
    if stat.S_ISLNK(info.st_mode):
        raise _moved(path)
    if stat.S_ISDIR(info.st_mode):
        raise _Refused("FILE_NOT_FOUND", f"{path} is a folder, not a file. Name a file in it.")
    if not stat.S_ISREG(info.st_mode):
        raise _Refused(
            "FILE_NOT_FOUND",
            f"{path} is not an ordinary file (it is a device, a pipe or a socket), so a flow cannot use it.",
        )
    if info.st_nlink > 1:
        verb = "add to" if writing else "read"
        raise _Refused(
            "FILE_NOT_ALLOWED",
            f"{path} has more than one name (a hard link), so Flowly cannot tell where else it lives and "
            f"does not {verb} it. Copy it to a file of its own.",
        )


# ── the three actions ───────────────────────────────────────────────


def _read(real: Path, path: str) -> dict[str, Any]:
    with _Folder(real, path) as folder:
        try:
            fd = folder.open(os.O_RDONLY | _NONBLOCK)
        except FileNotFoundError as exc:
            raise _Refused("FILE_NOT_FOUND", f"There is no file at {path}.") from exc
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                raise _Refused("FILE_NOT_FOUND", f"{path} is not an ordinary file, so a flow cannot read it.") from exc
            raise
        try:
            info = os.fstat(fd)
            _check_file(info, path, writing=False)
            if info.st_size > MAX_READ_BYTES:
                raise _too_large_to_read(path, info.st_size)
            chunks: list[bytes] = []
            total = 0
            while total <= MAX_READ_BYTES:
                chunk = os.read(fd, min(_CHUNK, MAX_READ_BYTES + 1 - total))
                if not chunk:
                    break
                chunks.append(chunk)
                total += len(chunk)
            if total > MAX_READ_BYTES:
                raise _too_large_to_read(path, total)  # it grew while it was read
        finally:
            os.close(fd)
    data = b"".join(chunks)
    content = _as_text(data)
    return {
        "ok": True,
        "action": "read",
        "path": str(real),
        "bytes": len(data),
        "mime": _mime(real.name, content is not None),
        "text": content,
    }


def _too_large_to_read(path: str, size: int) -> _Refused:
    return _Refused(
        "FILE_TOO_LARGE",
        f"{path} is {_size(size)}; a file step reads files up to {_size(MAX_READ_BYTES)}.",
    )


def _as_text(data: bytes) -> str | None:
    """The file's text when it is UTF-8 text small enough to pass on as text, else ``None``."""
    if len(data) > MAX_TEXT_BYTES or b"\x00" in data:
        return None
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return None
    return text.removeprefix("﻿")


def _write(real: Path, path: str, data: bytes, dry: bool) -> dict[str, Any]:
    with _Folder(real, path) as folder:
        existing = folder.lstat()
        if existing is not None:
            if stat.S_ISLNK(existing.st_mode):
                raise _moved(path)
            if stat.S_ISDIR(existing.st_mode):
                raise _Refused("FILE_NOT_FOUND", f"There is a folder at {path}, not a file; a write replaces only files.")
            if not stat.S_ISREG(existing.st_mode):
                raise _Refused("FILE_NOT_FOUND", f"{path} is not an ordinary file, so a flow cannot replace it.")
        result = {"ok": True, "action": "write", "path": str(real), "bytes": len(data)}
        if dry:
            size = existing.st_size if existing is not None else 0
            return {**result, "dryRun": True, "size": size, "created": existing is None}
        mode = stat.S_IMODE(existing.st_mode) if existing is not None else None
        temp = f".flowly-{secrets.token_hex(6)}.tmp"
        folder.recheck()
        fd = os.open(
            folder.where(temp),
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _BINARY | _NOFOLLOW | _CLOEXEC,
            0o600 if mode is not None else 0o666,
            dir_fd=folder.fd,
        )
        try:
            try:
                _write_all(fd, data)
                if mode is not None:
                    _keep_mode(fd, folder, temp, mode)
                os.fsync(fd)
            finally:
                os.close(fd)
            folder.recheck()
            os.replace(folder.where(temp), folder.where(folder.name), src_dir_fd=folder.fd, dst_dir_fd=folder.fd)
        except BaseException:
            try:
                os.unlink(folder.where(temp), dir_fd=folder.fd)
            except OSError:
                pass
            raise
        folder.sync()
    return {**result, "dryRun": False, "size": len(data), "created": existing is None,
            "mime": _mime(real.name, True)}


def _keep_mode(fd: int, folder: _Folder, temp: str, mode: int) -> None:
    if os.chmod in os.supports_fd:
        os.fchmod(fd, mode)
    else:
        os.chmod(folder.where(temp), mode, dir_fd=folder.fd)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _append(real: Path, path: str, data: bytes, dry: bool) -> dict[str, Any]:
    with _Folder(real, path) as folder:
        existing = folder.lstat()
        if existing is not None:
            _check_file(existing, path, writing=True)
        result = {"ok": True, "action": "append", "path": str(real), "bytes": len(data)}
        before = existing.st_size if existing is not None else 0
        if before + len(data) > MAX_FILE_BYTES:
            raise _too_large_to_add(path, before)
        if dry:
            return {**result, "dryRun": True, "size": before, "created": existing is None}
        try:
            fd = folder.open(os.O_WRONLY | os.O_APPEND | os.O_CREAT | _NONBLOCK)
        except OSError as exc:
            if exc.errno == errno.ENXIO:
                raise _Refused("FILE_NOT_FOUND", f"{path} is not an ordinary file, so a flow cannot add to it.") from exc
            raise
        try:
            info = os.fstat(fd)
            _check_file(info, path, writing=True)
            if info.st_size + len(data) > MAX_FILE_BYTES:
                raise _too_large_to_add(path, info.st_size)
            _write_all(fd, data)
            os.fsync(fd)
            size = os.fstat(fd).st_size
        finally:
            os.close(fd)
    return {**result, "dryRun": False, "size": size, "created": existing is None,
            "mime": _mime(real.name, True)}


def _too_large_to_add(path: str, size: int) -> _Refused:
    return _Refused(
        "FILE_TOO_LARGE",
        f"{path} is {_size(size)} already, and a file step lets a file grow to {_size(MAX_FILE_BYTES)} at most. "
        "Start a new file, or clear this one.",
    )


async def answer_file_work(params: Any, *, workspace: Path | None) -> dict[str, Any]:
    """``file_work`` off the event loop: the gateway's answer to ``runtime.workflow.file``."""
    return await asyncio.to_thread(file_work, params, workspace=workspace)
