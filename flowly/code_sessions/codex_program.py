"""Which Codex program a code session runs: the newest on this computer.

The ChatGPT app carries a Codex of its own and updates it with itself; the
``codex`` command is updated by hand and falls behind. An older Codex does
not offer newer models (seen 2026-12-23: the command was 0.156.0 and lacked
the model its owner had picked in the app, whose Codex was 0.179.0), so a
session would run on a model its owner never chose. Both share the same
sign-in, settings and sessions (``~/.codex``), so the newer one is used.

A program named in ``tools.codeSessions.codexBin`` is always used as it is.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from loguru import logger

#: Where the app keeps its Codex, inside an Applications folder.
_IN_APPS = ("ChatGPT.app/Contents/Resources/codex-cli/bin/codex", "Codex.app/Contents/Resources/codex")
_VERSION = re.compile(r"(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?")
_VERSION_TIMEOUT_S = 3.0

Version = tuple[int, int, int, int]
_versions: dict[tuple[str, int], Version | None] = {}


def _app_folders() -> tuple[Path, ...]:
    return (Path("/Applications"), Path.home() / "Applications") if sys.platform == "darwin" else ()


def _parsed(text: object) -> Version | None:
    found = _VERSION.search(str(text or ""))
    if not found:
        return None
    # A pre-release comes before its release.
    return int(found[1]), int(found[2]), int(found[3]), 0 if found[4] else 1


def _stated(program: Path) -> Version | None:
    """The version its package says, without running it."""
    for name in ("codex-package.json", "package.json"):
        try:
            package = json.loads((program.parent.parent / name).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(package, dict) and (name != "package.json" or package.get("name") == "@openai/codex"):
            return _parsed(package.get("version"))
    return None


def codex_version(program: str) -> Version | None:
    """The version of this Codex, kept until the program changes; None when unknown."""
    try:
        real = Path(program).resolve(strict=True)
        # The app's own file is a small script that stays the same: its package file changes.
        package = real.parent.parent / "codex-package.json"
        key = (str(real), (package if package.is_file() else real).stat().st_mtime_ns)
    except (OSError, RuntimeError):
        return None
    if key not in _versions:
        version = _stated(real)
        if version is None:
            try:
                version = _parsed(subprocess.run(
                    [program, "--version"], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                    timeout=_VERSION_TIMEOUT_S, check=False).stdout)
            except (OSError, subprocess.SubprocessError):
                version = None
        _versions[key] = version
    return _versions[key]


def newest_codex(command: str | None) -> str | None:
    """``command`` (the ``codex`` found on the PATH, if any), or the app's when that is newer."""
    best = command if command and os.path.exists(command) else None
    best_version = codex_version(best) if best else None
    for folder in _app_folders():
        for inside in _IN_APPS:
            program = str(folder / inside)
            if not os.access(program, os.X_OK):
                continue
            version = codex_version(program)
            if best is None or (version is not None and (best_version is None or version > best_version)):
                logger.debug("[code-sessions] using the ChatGPT app's Codex {}", version)
                best, best_version = program, version
    return best
