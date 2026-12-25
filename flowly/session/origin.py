"""Who wrote a user row: the owner, or something else.

A conversation's user slot holds more than the owner's words: a voice
assistant's task note, a subagent's report, a process notice, a scheduled
task's prompt, a goal continuation, other people in a group chat. Memory
must take only the owner's own words as evidence, so every reader asks this
one rule.

New rows carry an ``origin`` the agent stamps when it stores them. Rows
written before that are recognised by how the runtime wrapped them."""
from __future__ import annotations

import re
from typing import Any, Optional

VOICE = "voice"    # the voice assistant's note to the agent in a call
SYSTEM = "system"  # the runtime: triggers, reports, notices, continuations
GROUP = "group"    # a group chat: the row may be anyone's
ROOM = "room"      # a group of the owner's agents: what every member said, as the host tells it
OWNER = "owner"    # said explicitly; the same as no origin

# How the runtime wrapped rows before they carried an origin.
_MACHINE_ROW = re.compile(
    r"^\s*(?:\[System[:\]]|\[Process \S+ |\[Scheduled Task[:\]]|"
    r"\[Continuing toward |↻ Continuing toward )",
    re.I,
)


def _text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, list):
        return " ".join(str(p.get("text", "")) for p in content if isinstance(p, dict))
    return content if isinstance(content, str) else ""


def row_origin(message: dict[str, Any]) -> Optional[str]:
    """None for a user row the owner wrote; otherwise who did. None for a
    row that is not a user row."""
    if (message.get("role") or "") != "user":
        return None
    origin = message.get("origin")
    if isinstance(origin, str) and origin and origin != OWNER:
        return origin
    if message.get("_display_hidden"):
        return SYSTEM
    if _MACHINE_ROW.match(_text(message)):
        return SYSTEM
    return None


def is_owner_row(message: dict[str, Any]) -> bool:
    """A user row with the owner's own words."""
    return (message.get("role") or "") == "user" and row_origin(message) is None
