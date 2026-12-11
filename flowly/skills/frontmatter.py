"""Reading a SKILL.md's frontmatter: one reader for everything that asks.

The prompt's skill index, ``skill_view``, the apps' Skills page and the
installed list each used to read it on their own. The index split every line
on its first colon, so a description folded over several lines read as ``>``
and requirements written as nested YAML were never seen, while ``skill_view``
used YAML and saw both. Each also had its own names for the operating systems,
so a skill limited to ``darwin`` was offered by the index on a Mac and then
reported as unsupported when opened.

YAML first. A frontmatter YAML cannot read (most often a description with a
second colon in it, which many skills have) falls back to one ``key: value``
per line, which is what the index always did.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
from typing import Any

AVAILABLE = "available"
SETUP_NEEDED = "setup_needed"
UNSUPPORTED = "unsupported"

# What a skill may call a system, and the one name each is compared by.
_OS_NAMES = {
    "darwin": "macos", "macos": "macos", "mac": "macos", "osx": "macos",
    "linux": "linux",
    "windows": "windows", "win32": "windows", "win": "windows",
}


def parse(content: str) -> tuple[dict, str]:
    """A SKILL.md's frontmatter and its body. No frontmatter: ``({}, content)``.

    The values are plain data (text, numbers, lists, maps), safe to write as
    JSON: YAML's own types, a date for one, come back as text.
    """
    if not content.startswith("---"):
        return {}, content
    end = content.find("\n---", 3)
    if end == -1:
        return {}, content
    return _mapping(content[3:end].strip()), content[end + 4:].strip()


def text(value: Any) -> str:
    """A frontmatter value as one line of text ('' when it is not text or a number)."""
    if isinstance(value, str):
        return " ".join(value.split())
    if isinstance(value, bool) or value is None:
        return ""
    if isinstance(value, (int, float)):
        return str(value)
    return ""


def flowly_meta(frontmatter: dict) -> dict:
    """The ``metadata.flowly`` block, written as nested YAML or as one line of JSON."""
    raw = frontmatter.get("metadata")
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return {}
    if not isinstance(raw, dict):
        return {}
    inner = raw.get("flowly")
    return inner if isinstance(inner, dict) else {}


def current_os() -> str:
    """This computer's system, by the name skills are compared by."""
    name = platform.system().lower()
    return _OS_NAMES.get(name, name)


def os_supported(declared: Any) -> bool:
    """Whether a skill limited to *declared* systems runs here (no limit: everywhere)."""
    names = {_OS_NAMES.get(name.lower(), name.lower()) for name in _names(declared)}
    return not names or current_os() in names


def missing_requirements(meta: dict) -> list[str]:
    """The command line tools and environment variables a skill needs that are not here."""
    requires = meta.get("requires")
    if not isinstance(requires, dict):
        return []
    missing = [f"CLI: {name}" for name in _names(requires.get("bins")) if not shutil.which(name)]
    missing += [f"ENV: {name}" for name in _names(requires.get("env")) if not os.environ.get(name)]
    return missing


def readiness(meta: dict) -> tuple[str, list[str]]:
    """Whether a skill can run on this computer now, and what stops it."""
    declared = meta.get("os")
    if not os_supported(declared):
        return UNSUPPORTED, [f"OS: requires {declared}, current is {current_os()}"]
    missing = missing_requirements(meta)
    return (SETUP_NEEDED, missing) if missing else (AVAILABLE, [])


def _names(value: Any) -> list[str]:
    """A list of names from a value written as a list or as a single name."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)):
        return []
    return [item.strip() for item in value if isinstance(item, str) and item.strip()]


def _mapping(source: str) -> dict:
    try:
        import yaml

        loader = getattr(yaml, "CSafeLoader", None) or yaml.SafeLoader
        data = yaml.load(source, Loader=loader)
    except Exception:
        data = None
    if isinstance(data, dict):
        return _plain(data)
    return _line_by_line(source)


def _line_by_line(source: str) -> dict:
    out: dict = {}
    for line in source.split("\n"):
        if ":" in line:
            key, _, value = line.partition(":")
            out[key.strip()] = value.strip().strip("\"'")
    return out


def _plain(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(item) for item in value]
    if value is None or isinstance(value, (str, bool, int, float)):
        return value
    return str(value)
