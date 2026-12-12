"""Noticing a turn that keeps asking for what it already has.

A model can fall into calling the same tool again and again and getting the
same answer each time — re-reading three finished subagent results thirty
times in a row, polling something that has stopped changing. Nothing failed,
so error-based checks see a healthy turn and say "keep going".

The guard watches results, not arguments: a result that says the same as one
this turn has already received — identical once clock readings, dates and
elapsed times are set aside — is marked as such for the model, and once
several results in a row bring nothing new, the next model call is made
without tools so the turn ends with an answer instead of another lap.
"""

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path

# Results in a row that repeat an earlier one before the turn must answer.
STALL_AFTER = 4

# What changes on every call without the result saying anything new: clock
# readings, dates, elapsed times. Replaced before results are compared, so a
# poll that only reports "checked at 14:02:31 (1.2s)" again is a repeat.
_VOLATILE = [
    re.compile(r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:?\d{2})?"),
    re.compile(r"\b\d{4}-\d{2}-\d{2}\b"),
    re.compile(r"\b\d{1,2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:\s?[AP]M)?\b", re.IGNORECASE),
    re.compile(r"\b\d+(?:\.\d+)?\s?(?:ms|milliseconds?|s|secs?|seconds?|mins?|minutes?)\b", re.IGNORECASE),
    re.compile(r"\b1[6-9]\d{8}(?:\.\d+)?\b"),  # Unix time in seconds
    re.compile(r"\b1[6-9]\d{11}\b"),  # ... and in milliseconds
]


def _comparable(text: str) -> str:
    for pattern in _VOLATILE:
        text = pattern.sub("\u2027", text)
    return text


ANSWER_NOW = (
    "Your last {count} tool calls returned results you already had in this "
    "turn — nothing new is coming from repeating them. Tools are off for this "
    "reply: answer the owner now with what you have. If something is still "
    "missing or still running, say what and stop there."
)


class RepetitionGuard:
    """Per-turn record of tool results, by tool and exact content."""

    def __init__(self, stall_after: int = STALL_AFTER) -> None:
        self._stall_after = stall_after
        self._seen: set[tuple[str, str]] = set()
        self._in_a_row = 0

    def observe(self, tool_name: str, result: object) -> bool:
        """Record one result; True when this turn already received it."""
        if not isinstance(result, str):
            self._in_a_row = 0
            return False
        comparable = _comparable(result)
        key = (tool_name, hashlib.sha256(comparable.encode("utf-8", "replace")).hexdigest())
        if key in self._seen:
            self._in_a_row += 1
            return True
        self._seen.add(key)
        self._in_a_row = 0
        return False

    @property
    def stalled(self) -> bool:
        return self._in_a_row >= self._stall_after

    @property
    def repeats_in_a_row(self) -> int:
        return self._in_a_row


def mark_repeated(tool_name: str, content: str) -> str:
    """The result as the model sees it when it has already had it."""
    return (
        f"[Identical to an earlier {tool_name} result in this turn — nothing "
        "has changed. Don't call it again for the same thing; use what you "
        "have.]\n" + content
    )


# --- Looking back: memory and past conversations ------------------------------
#
# A one-line remark ("tek cümlelik reklam fikri bence çok iyi") once took 82
# past-conversation searches: each query was new, so nothing above saw a
# repeat. In a turn the owner is waiting on, looking back gets a few steps;
# after that the agent answers with what it found. Other tools stay usable, so
# a task that needs a lookup and then an action still gets to act.

# Steps of a turn that may search memory or past conversations: one look and
# one retry, as the prompt says. Every recall call in one step counts once:
# parallel searches are one look.
RECALL_STEPS = 2

RECALL_TOOLS = frozenset({"memory_search", "memory_get", "memory_recall", "session_search"})
_GRAPH_READS = frozenset({"query", "search", "timeline", "stats"})

RECALL_SPENT = (
    "Not run: you have already searched memory and past conversations in "
    "{steps} steps of this turn. Answer the owner now with what you found; if "
    "it isn't there, say so in one line or ask them."
)


# With the searches capped, the same look back can go round them: read_file on
# a dated note, list_dir over the memory folder, `cat MEMORY.md` or a grep over
# the session files through exec. Those count when they reach memory or past
# conversations; the same tools on anything else are work and stay unlimited.
_FILE_READS = frozenset({"read_file", "list_dir"})
_STORE_NAMES = ("MEMORY.md", "session_index.sqlite")


def _real(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except (OSError, RuntimeError):
        return path.expanduser().absolute()


def lookback_roots(workspace: Path | str | None) -> tuple[Path, ...]:
    """Where memory and past conversations are kept for this agent."""
    from flowly.profile import get_flowly_home

    home = get_flowly_home()
    roots = [home / "sessions", home / "session_index.sqlite"]
    if workspace is not None:
        roots.append(Path(workspace) / "memory")
    return tuple(_real(r) for r in roots)


def _spellings(root: Path) -> tuple[str, ...]:
    """How a command line may name ``root``: absolute, or from ``~``/``$HOME``."""
    forms = [str(root)]
    try:
        rel = root.relative_to(_real(Path.home()))
    except ValueError:
        return tuple(forms)
    forms += [f"~/{rel}", f"$HOME/{rel}", f"${{HOME}}/{rel}"]
    return tuple(forms)


def _peeks_into(
    tool_name: str, args: dict, roots: tuple[Path, ...], workspace: Path | None,
) -> bool:
    if not roots:
        return False
    if tool_name in _FILE_READS:
        raw = str(args.get("path") or "").strip()
        if not raw:
            return False
        path = Path(raw).expanduser()
        if not path.is_absolute() and workspace is not None:
            path = Path(workspace) / path
        path = _real(path)
        return any(path == root or root in path.parents for root in roots)
    if tool_name == "exec":
        command = str(args.get("command") or "")
        if not command:
            return False
        if any(name in command for name in _STORE_NAMES):
            return True
        return any(form in command for root in roots for form in _spellings(root))
    return False


def is_recall(
    tool_name: str,
    args: dict | None = None,
    roots: tuple[Path, ...] = (),
    workspace: Path | None = None,
) -> bool:
    """A call that looks back through memory or past conversations."""
    if tool_name in RECALL_TOOLS:
        return True
    if tool_name == "knowledge_graph":
        return str((args or {}).get("action") or "") in _GRAPH_READS
    return _peeks_into(tool_name, args or {}, roots, workspace)


class RecallBudget:
    """Per-turn count of the steps that looked back."""

    def __init__(
        self,
        steps: int = RECALL_STEPS,
        roots: tuple[Path, ...] = (),
        workspace: Path | str | None = None,
    ) -> None:
        self._limit = steps
        self._steps: set[int] = set()
        self._roots = roots
        self._workspace = _real(Path(workspace)) if workspace is not None else None

    def allow(self, step: int, tool_name: str, args: dict | None = None) -> bool:
        """Record one call made in ``step``; False when its look-back is over budget."""
        if not is_recall(tool_name, args, self._roots, self._workspace):
            return True
        if step in self._steps:
            return True
        if len(self._steps) >= self._limit:
            return False
        self._steps.add(step)
        return True

    @property
    def steps_used(self) -> int:
        return len(self._steps)


# --- The same hits again -------------------------------------------------------
#
# A search for a decision MEMORY.md already held returned the same MEMORY.md
# chunk for every new query, each time with another score, so the results never
# matched byte for byte and the agent kept checking. What a search found is
# compared by its hits (which note and lines, which conversation and message),
# not by its text.

def _hit_keys(tool_name: str, result: str) -> frozenset[tuple[str, str]] | None:
    if tool_name not in ("memory_search", "session_search"):
        return None
    try:
        payload = json.loads(result)
    except (TypeError, ValueError):
        return None
    hits = payload.get("results") if isinstance(payload, dict) else None
    if not isinstance(hits, list):
        return None
    keys: set[tuple[str, str]] = set()
    for hit in hits:
        if not isinstance(hit, dict):
            continue
        if "path" in hit:
            keys.add((str(hit.get("path")), str(hit.get("lines") or hit.get("start_line") or "")))
        elif "session_key" in hit:
            keys.add((str(hit.get("session_key")), str(hit.get("anchor_id") or "")))
    return frozenset(keys)


class SearchHits:
    """Per-turn record of what memory and past-conversation searches found."""

    def __init__(self) -> None:
        self._seen: set[tuple[str, str]] = set()

    def all_seen(self, tool_name: str, result: object) -> bool:
        """Record a search's hits; True when every one was found earlier this turn."""
        if not isinstance(result, str):
            return False
        keys = _hit_keys(tool_name, result)
        if not keys:
            return False
        repeat = keys <= self._seen
        self._seen |= keys
        return repeat


def mark_same_hits(tool_name: str, content: str) -> str:
    """A search result as the model sees it when it found nothing new."""
    return (
        f"[{tool_name} found nothing new: every hit was already found earlier in "
        "this turn. Searching again with other words will not add to it; answer "
        "with what you have.]\n" + content
    )
