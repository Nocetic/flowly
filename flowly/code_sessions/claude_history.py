"""What was said in one Claude Code session, read from its own record.

Claude Code keeps each session as ``<config>/projects/<folder>/<id>.jsonl``.
Its command line gives no past messages; Anthropic's Agent SDK does, by
reading this same file (``get_session_messages``, meant for "transcript
viewers"), but it carries a whole Claude Code with it (150 MB). So this
module reads the file the way the SDK does, within these limits (the owner's
decision, 2026-12-23):

* only the one session its owner opened, found by its exact id;
* read only: never written, moved, copied or indexed, nothing kept of it;
* nothing else under ``~/.claude`` is opened.

The format is Claude Code's own and may change with any release. Whatever is
not understood is left out, and a file that gives nothing reads as "not
readable": the session still goes on, as it did before this module.

The file is a tree of entries (``uuid`` → ``parentUuid``): editing an earlier
message leaves the old branch behind, and tools run together hang off
siblings. The conversation is the walk from the newest message to the root,
plus the calls and results of a reply the walk passed by. Unlike the SDK it
goes on past a summary (``compact_boundary``): the messages before one are
still in the file, and a reader wants them; the summary's own text (written
for the model) is left out and a line stands in its place.

Files reach hundreds of megabytes, so a page is read from the end back.
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO, Iterator

from flowly.claude_code.projector import _result_text, flowly_tool_name

_SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I)
_CURSOR = re.compile(r"(\d{1,15}):([0-9A-Za-z-]{0,64})")
_CHUNK = 1024 * 1024
#: One page stops at the next whole step past either, whatever turns it holds.
PAGE_BYTES = 96 * 1024 * 1024
PAGE_ENTRIES = 1_500
#: Nothing found in this much: the page ends there.
SCAN_BYTES = 256 * 1024 * 1024
#: Requests as Claude Code sent them: most of a file, never a message.
_NOT_A_MESSAGE = b'"type":"api-request'
_CHAIN = frozenset({"user", "assistant", "system", "attachment", "progress"})

#: What Claude Code itself puts in a user message: never the person's words.
_ITS_OWN = ("<system-reminder", "<local-command", "<task-notification", "<turn_time", "<command-message",
            "<bash-stdout", "<bash-stderr")
_INTERRUPTED = "[Request interrupted"
_COMMAND = re.compile(r"<command-name>(.*?)</command-name>", re.S)
_COMMAND_ARGS = re.compile(r"<command-args>(.*?)</command-args>", re.S)
_BASH_INPUT = re.compile(r"<bash-input>(.*?)</bash-input>", re.S)
_PASTED = re.compile(r"</?pasted_content\b[^>]*>")


def record_path(session_id: str) -> Path | None:
    """The session's own file, by its exact id; None when there is none."""
    if not _SESSION_ID.fullmatch(session_id or ""):
        return None
    config = os.environ.get("CLAUDE_CONFIG_DIR") or str(Path.home() / ".claude")
    found: list[tuple[float, Path]] = []
    try:
        for folder in (Path(config) / "projects").iterdir():
            path = folder / f"{session_id}.jsonl"
            try:
                if path.is_file():
                    found.append((path.stat().st_mtime, path))
            except OSError:
                continue
    except OSError:
        return None
    return max(found)[1] if found else None


def _lines_back(handle: BinaryIO, end: int) -> Iterator[tuple[int, bytes]]:
    """The file's lines before ``end``, last first, with where each begins."""
    tail: list[bytes] = []  # of the line being read, its last piece first
    position = end
    while position > 0:
        start = max(0, position - _CHUNK)
        handle.seek(start)
        data = handle.read(position - start)
        stop = len(data)
        while (cut := data.rfind(b"\n", 0, stop)) >= 0:
            line = data[cut + 1:stop] + b"".join(reversed(tail))
            tail = []
            if line:
                yield start + cut + 1, line
            stop = cut
        tail.append(data[:stop])
        position = start
    if line := b"".join(reversed(tail)):
        yield 0, line


def _entries_back(handle: BinaryIO, end: int) -> Iterator[tuple[int, dict[str, Any] | None]]:
    """The main conversation's entries, last first; None for a line that is not one."""
    for offset, line in _lines_back(handle, end):
        entry = None
        if _NOT_A_MESSAGE not in line[:400]:
            try:
                entry = json.loads(line)
            except ValueError:  # cut short: Claude Code is writing it now
                entry = None
        if (not isinstance(entry, dict) or entry.get("type") not in _CHAIN or not isinstance(entry.get("uuid"), str)
                or entry.get("isSidechain") or entry.get("teamName")):
            entry = None
        yield offset, entry


def _blocks(entry: dict[str, Any]) -> list[dict[str, Any]]:
    message = entry.get("message")
    content = message.get("content") if isinstance(message, dict) else None
    if isinstance(content, str):
        return [{"type": "text", "text": content}]
    return [block for block in content if isinstance(block, dict)] if isinstance(content, list) else []


def _is_boundary(entry: dict[str, Any]) -> bool:
    return entry.get("type") == "system" and entry.get("subtype") == "compact_boundary"


def _words(text: str) -> str:
    """A text block as the person wrote it; empty when it is not theirs."""
    text = text.strip()
    if text.startswith(_ITS_OWN) or text.startswith(_INTERRUPTED):
        return ""
    if command := _COMMAND.search(text) if text.startswith("<command-") else None:
        args = _COMMAND_ARGS.search(text)
        return f"{command.group(1).strip()} {args.group(1).strip() if args else ''}".strip()
    if text.startswith("<bash-input>") and (ran := _BASH_INPUT.search(text)):
        return f"! {ran.group(1).strip()}"
    return _PASTED.sub("", text).strip()


def _said(entry: dict[str, Any]) -> str | None:
    """The person's message in this entry, or None."""
    if entry.get("type") == "attachment":
        # Written while a turn worked: Claude Code keeps it as an attachment of the turn.
        queued = entry.get("attachment")
        if not isinstance(queued, dict) or queued.get("type") != "queued_command" or queued.get("commandMode") != "prompt":
            return None
        prompt = queued.get("prompt")
        parts = [prompt] if isinstance(prompt, str) else [
            str(block.get("text") or "") for block in prompt or [] if isinstance(block, dict) and block.get("type") == "text"]
        origin = queued.get("origin")
    elif entry.get("type") == "user":
        if entry.get("isMeta") or entry.get("isCompactSummary") or entry.get("isVisibleInTranscriptOnly"):
            return None
        blocks = _blocks(entry)
        parts = [str(block.get("text") or "") for block in blocks if block.get("type") == "text"]
        origin = entry.get("origin")
        if not any(_words(part) for part in parts) and any(block.get("type") == "image" for block in blocks):
            parts = ["[image]"]
    else:
        return None
    if isinstance(origin, dict) and origin.get("kind") not in (None, "human"):
        return None
    return "\n\n".join(words for part in parts if (words := _words(part))) or None


def _epoch(entry: dict[str, Any]) -> float | None:
    try:
        return datetime.fromisoformat(str(entry.get("timestamp")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _ids(entry: dict[str, Any], kind: str, key: str) -> list[str]:
    return [str(block[key]) for block in _blocks(entry) if block.get("type") == kind and block.get(key)]


class _Walk:
    """The conversation, picked while its file is read from the end back."""

    def __init__(self, want: str) -> None:
        self.want = want  # the entry the walk goes to next; "": the nearest message
        self.ended = False
        self.picked: dict[str, tuple[int, dict[str, Any]]] = {}
        self._passed: dict[str, tuple[int, dict[str, Any]]] = {}
        self._replies: dict[str, list[str]] = {}  # model message id -> entries passed by
        self._results: dict[str, str] = {}        # tool call id -> its result's entry, passed by
        self._messages: set[str] = set()          # model message ids on the walk
        self.waiting: set[str] = set()            # results picked before their call

    def _pick(self, offset: int, entry: dict[str, Any]) -> None:
        if entry["uuid"] in self.picked:
            return
        self.picked[entry["uuid"]] = (offset, entry)
        self.waiting.update(_ids(entry, "tool_result", "tool_use_id") if entry["type"] == "user" else [])
        if entry["type"] != "assistant":
            return
        for call in _ids(entry, "tool_use", "id"):
            if (result := self._results.get(call)) and result not in self.picked:
                self._pick(*self._passed[result])
            self.waiting.discard(call)
        message_id = str((entry.get("message") or {}).get("id") or "")
        if message_id and message_id not in self._messages:
            # The rest of one reply: tools it ran together hang off siblings.
            self._messages.add(message_id)
            for sibling in self._replies.pop(message_id, []):
                self._pick(*self._passed[sibling])

    def meet(self, offset: int, entry: dict[str, Any]) -> bool:
        """One entry further back; True when it is on the walk."""
        if _is_boundary(entry):
            # Its link into the summarized part often names an entry that was
            # never saved: what came right before it is the way on.
            self.picked[entry["uuid"]] = (offset, entry)
            self.want = ""
            return True
        here = entry["uuid"] == self.want if self.want else (
            entry["type"] in ("user", "assistant") and not entry.get("isMeta"))
        if here:
            self._pick(offset, entry)
            self._follow(entry)
            return True
        self._passed[entry["uuid"]] = (offset, entry)
        if entry["type"] == "assistant":
            message_id = str((entry.get("message") or {}).get("id") or "")
            if message_id in self._messages:
                self._pick(offset, entry)
            elif message_id:
                self._replies.setdefault(message_id, []).append(entry["uuid"])
        elif entry["type"] == "user":
            for call in _ids(entry, "tool_result", "tool_use_id"):
                self._results[call] = entry["uuid"]
        return False

    def _follow(self, entry: dict[str, Any]) -> None:
        for _ in range(10_000):
            parent = entry.get("parentUuid")
            if not isinstance(parent, str) or not parent:
                self.ended = True
                return
            self.want = parent
            if parent in self.picked or parent not in self._passed:
                return
            offset, entry = self._passed[parent]  # saved after its child: rare
            self._pick(offset, entry)


def _rows(picked: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries, oldest first, as the rows Flowly's own sessions have."""
    from flowly.session.manager import COMPACTION_BOUNDARY_CONTENT

    rows: list[dict[str, Any]] = []
    run = ""
    text: list[str] = []
    calls: list[dict[str, Any]] = []
    names: dict[str, str] = {}
    last: dict[str, Any] = {}

    def add(entry: dict[str, Any], row: dict[str, Any], suffix: str = "") -> None:
        rows.append({**row, "id": f"claude:{entry['uuid']}{suffix}", "run_id": run, "timestamp": entry.get("timestamp")})

    def flush_calls() -> None:
        nonlocal text, calls
        if calls:
            add(last, {"role": "assistant", "content": "\n\n".join(text), "tool_calls": calls}, ":calls")
            text, calls = [], []

    def close() -> None:
        nonlocal text
        flush_calls()
        if text:
            add(last, {"role": "assistant", "content": "\n\n".join(text)})
            text = []

    for entry in picked:
        if _is_boundary(entry):
            close()
            add(entry, {"role": "assistant", "content": COMPACTION_BOUNDARY_CONTENT,
                        "kind": "context_boundary", "boundaryKind": "compaction"})
            continue
        if entry["type"] == "assistant":
            for block in _blocks(entry):
                if block.get("type") == "text" and str(block.get("text") or "").strip():
                    flush_calls()
                    text.append(str(block["text"]).strip())
                    last = entry
                elif block.get("type") == "tool_use" and block.get("id"):
                    name = names[str(block["id"])] = flowly_tool_name(str(block.get("name") or ""))
                    calls.append({"id": str(block["id"]), "type": "function", "function": {
                        "name": name, "arguments": json.dumps(block.get("input") or {}, ensure_ascii=False)}})
                    last = entry
            continue
        if (words := _said(entry)) is not None:
            close()
            run = f"claude:{entry['uuid']}"
            add(entry, {"role": "user", "content": words})
            continue
        if entry["type"] != "user":
            continue
        results = [block for block in _blocks(entry) if block.get("type") == "tool_result"]
        for index, block in enumerate(results):
            call = str(block.get("tool_use_id") or "")
            if call not in names:
                continue
            flush_calls()
            answer = _result_text(block.get("content"))
            if block.get("is_error"):
                answer = f"Error: {answer}" if answer else "Error"
            add(entry, {"role": "tool", "tool_call_id": call, "name": names[call], "content": answer}, f":{index}")
        if results or entry.get("isMeta"):
            continue
        close()
        if any(str(block.get("text") or "").lstrip().startswith(_INTERRUPTED) for block in _blocks(entry)):
            if rows and rows[-1]["role"] == "assistant" and not rows[-1].get("kind") and rows[-1]["run_id"] == run:
                rows[-1]["aborted"] = True
    close()
    return rows


def read_page(path: Path, *, cursor: str = "", turns: int, before: float | None = None,
              ) -> tuple[list[dict[str, Any]], str]:
    """One page of the session, oldest first, and the cursor of the page before it.

    ``turns``: how many of the person's messages it holds. ``before``: only
    what was said before this time. Raises ``OSError`` when the file cannot
    be read; a cursor that is not one of ours raises ``ValueError``.
    """
    size = path.stat().st_size
    end, want = size, ""
    if cursor:
        found = _CURSOR.fullmatch(cursor)
        if not found:
            raise ValueError("cursor")
        end, want = min(int(found.group(1)), size), found.group(2)
    walk = _Walk(want)
    asked = 0
    following = ""
    with open(path, "rb") as handle:
        for offset, entry in _entries_back(handle, end):
            if entry is not None and before is not None and not walk.picked and (_epoch(entry) or 0) >= before:
                continue
            on_walk = entry is not None and walk.meet(offset, entry)
            if walk.ended:
                break
            if on_walk and _said(entry) is not None:
                asked += 1
                if asked >= turns:
                    following = f"{offset}:{walk.want}"
                    break
            full = end - offset > PAGE_BYTES or len(walk.picked) >= PAGE_ENTRIES
            if (on_walk and full and not walk.waiting) or end - offset > SCAN_BYTES:
                following = f"{offset}:{walk.want}" if walk.picked and offset else ""
                break
    ordered = [entry for _, entry in sorted(walk.picked.values(), key=lambda item: item[0])]
    return _rows(ordered), following


def read_context(path: Path) -> tuple[int, str]:
    """The tokens the session's last model call held, and its model; (0, "") when unknown."""
    size = path.stat().st_size
    summarized = 0
    with open(path, "rb") as handle:
        for offset, entry in _entries_back(handle, size):
            if size - offset > SCAN_BYTES:
                break
            if entry is None:
                continue
            if _is_boundary(entry):
                after = (entry.get("compactMetadata") or {}).get("postTokens")
                summarized = summarized or (after if type(after) is int and after > 0 else 0)
                continue
            message = entry.get("message")
            if entry["type"] != "assistant" or entry.get("isApiErrorMessage") or not isinstance(message, dict):
                continue
            usage = message.get("usage")
            counts = [usage.get(key) for key in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                                                 "cache_creation_input_tokens")] if isinstance(usage, dict) else []
            used = sum(count for count in counts if type(count) is int and count > 0)
            if used:
                return summarized or used, str(message.get("model") or "")
    return 0, ""
