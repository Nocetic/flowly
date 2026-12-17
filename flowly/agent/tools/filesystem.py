"""File system tools: read, write, edit, memory_append."""

from datetime import datetime
from pathlib import Path
from typing import Any

from flowly.agent.tools.base import Tool
from flowly.agent.tools.content_guard import is_memory_path, scan_content
from flowly.agent.tools._arg_coercion import coerce_int as _coerce_int
from flowly.agent.tools._lint import check_delta as _lint_check_delta, is_lintable as _lint_is_lintable
from flowly.protected_paths import is_protected_path, is_within

def _get_allowed_prefixes(flowly_home: Path | None = None, profile: str | None = None) -> tuple[Path, ...]:
    """Allowed paths outside workspace.

    Includes the agent's data dir plus the user's own export-style folders
    (Downloads / Desktop / Documents). The agent shouldn't be able to roam
    the entire home directory, but it does need a place to put exports
    (artifacts, summaries, generated files) that the user can find. Sensitive
    paths under ``~/.flowly`` are still blocked via ``_get_denied_paths``.

    ``flowly_home`` and ``profile`` name another agent (the profile host
    checks a workflow's file step for it); left out, this process's own.
    """
    from flowly.profile import current_profile_name, get_flowly_home
    from flowly.agent.tool_result_spill import get_spill_dir
    home = Path.home()
    private_prefixes = (
        flowly_home if flowly_home is not None else get_flowly_home(),
        # Oversized tool results spilled to temp — read_file must be able
        # to read them back. Only this one directory, not the whole temp.
        get_spill_dir(),
    )
    if (profile if profile is not None else current_profile_name()) != "default":
        return private_prefixes
    return (
        *private_prefixes,
        home / "Downloads",
        home / "Desktop",
        home / "Documents",
    )


def _get_denied_paths(flowly_home: Path | None = None) -> tuple[Path, ...]:
    """Sensitive paths that must never be readable by the agent."""
    from flowly.profile import get_flowly_home
    home = flowly_home if flowly_home is not None else get_flowly_home()
    return (
        home / "config.json",
        home / "credentials",
        home / "electron-api.json",
        # Saved secrets: the vault and, without a keychain, its key file.
        home / "secrets",
        home / "sessions",
        # Subagent conversations carry the owner's conversation they were
        # given, like the sessions above.
        home / "subagents" / "sessions",
    )


def _is_denied(resolved_path: Path, flowly_home: Path | None = None) -> bool:
    """Whether the path is one of the agent's private files, whatever the case of its name.

    Compared as a case-insensitive disk sees names (``Sessions`` is
    ``sessions`` on macOS); what is *allowed* stays compared exactly.
    """
    return any(_is_under(resolved_path, denied) for denied in _get_denied_paths(flowly_home))


def _is_path_allowed(
    resolved_path: Path,
    workspace: Path | None,
    *,
    flowly_home: Path | None = None,
    profile: str | None = None,
) -> bool:
    """Check if a resolved path is within workspace or allowed prefixes."""
    # Hardcoded protected paths — SSH keys, AWS creds, keychain, system
    # secrets. These come first and are not overridable by allowlists.
    # See ``flowly.protected_paths`` for the full list and rationale.
    if is_protected_path(resolved_path):
        return False

    # Deny sensitive files even within allowed prefixes
    if _is_denied(resolved_path, flowly_home):
        return False

    # Always allow flowly data directory
    for prefix in _get_allowed_prefixes(flowly_home, profile):
        try:
            resolved_path.relative_to(prefix.resolve())
            return True
        except ValueError:
            continue

    # Allow workspace and its children
    if workspace:
        try:
            resolved_path.relative_to(workspace.resolve())
            return True
        except ValueError:
            pass

    return False


def _is_read_allowed(
    resolved_path: Path,
    workspace: Path | None,
    *,
    flowly_home: Path | None = None,
    profile: str | None = None,
) -> bool:
    """Read-side policy: the write policy PLUS the user's home tree.

    Relaxation (2026-06): the agent may READ anything under
    the user's home directory — "inspect the project in ~/my-repo" used to
    fail with "Access denied — path outside workspace" and confuse the
    model into asking the user instead of just looking. Writes keep the
    strict workspace + export-folders policy (``_is_path_allowed``).

    The security floor is unchanged and checked FIRST: hardcoded protected
    paths (~/.ssh, ~/.aws, Keychain, browser credentials — see
    ``flowly.protected_paths``) and Flowly's own auth artifacts
    (``_get_denied_paths``) stay unreadable even though they live in home.
    """
    if is_protected_path(resolved_path):
        return False
    if _is_denied(resolved_path, flowly_home):
        return False

    # Desktop-managed named profiles are intentionally private agents. They
    # may read their own FLOWLY_HOME/workspace and spill files only; granting
    # the whole OS-user home here would let one profile inspect every sibling
    # profile even when its process sandbox was configured correctly.
    from flowly.profile import current_profile_name
    if (profile if profile is not None else current_profile_name()) != "default":
        return _is_path_allowed(resolved_path, workspace, flowly_home=flowly_home, profile=profile)

    try:
        resolved_path.relative_to(Path.home().resolve())
        return True
    except ValueError:
        pass

    # Outside home: fall back to the write-side allowlist (covers the
    # workspace and the spill dir, which live outside home on some setups).
    return _is_path_allowed(resolved_path, workspace, flowly_home=flowly_home, profile=profile)


def file_tools_allow(
    resolved_path: Path,
    workspace: Path | None,
    *,
    write: bool,
    flowly_home: Path | None = None,
    profile: str | None = None,
) -> bool:
    """Whether the file tools let an agent read ``resolved_path`` (or, with ``write``, change it).

    The same rules ``read_file`` and ``write_file`` apply, for other callers
    that act for an agent (a workflow's file step). ``flowly_home`` and
    ``profile`` name the agent when it is not this process's own.
    """
    check = _is_path_allowed if write else _is_read_allowed
    return check(resolved_path, workspace, flowly_home=flowly_home, profile=profile)


def _read_denied_error(path: str, resolved_path: Path) -> str:
    """Actionable denial message for read tools.

    Weak models lock up on a bare "Access denied" — they ask the user
    instead of recovering. Name the reason and the next step.
    """
    if is_protected_path(resolved_path) or _is_denied(resolved_path):
        return (
            f"Error: Access denied — {path} is a protected credentials/secrets "
            "path. Access is never granted; do not retry. If the user needs "
            "this content they must open it themselves."
        )
    return (
        f"Error: Access denied — {path} is outside the readable area "
        "(home directory, workspace). If you need this system path, try the "
        "exec tool instead (it has its own approval flow), e.g. "
        f"exec: cat {path}"
    )


def _skill_roots(workspace: Path | None) -> tuple[Path, ...]:
    """Folders whose files are skills: written only through ``skill_manage``."""
    from flowly.profile import get_flowly_home

    home = get_flowly_home()
    roots = [home / "skills", home / "skills_archive"]
    if workspace is not None:
        roots.append(workspace / "skills")
    return tuple(roots)


def _skill_write_error(path: str, resolved_path: Path, workspace: Path | None) -> str | None:
    """A skill is instructions the agent follows, so a write into a skills
    folder goes through ``skill_manage``: it scans the skill and asks the owner
    (``flowly.agent.tools.skill_manage``). A file tool would do neither."""
    if not any(_is_under(resolved_path, root) for root in _skill_roots(workspace)):
        return None
    return (
        f"Error: {path} is inside a skills folder. Skills are written only with "
        "skill_manage (create, patch, edit, write_file), which scans the skill and "
        "asks the owner first. Do not retry with another file tool or exec."
    )


def _write_denied_error(path: str, workspace: Path | None) -> str:
    """Actionable denial message for write/edit tools."""
    ws = str(workspace) if workspace else "~/.flowly/workspace"
    return (
        f"Error: write access denied — {path}. Writable locations: the "
        f"workspace ({ws}), ~/Downloads, ~/Desktop, ~/Documents. Re-run "
        "with a path under one of those, or ask the user where to save."
    )


def _is_under(resolved_path: Path, root: Path) -> bool:
    """Whether the path is ``root`` or inside it, in any letter case: for refusals only."""
    if is_within(resolved_path, root):
        return True
    try:
        return is_within(resolved_path, root.resolve())
    except (OSError, RuntimeError, ValueError):
        return False


def _resolve_tool_path(path: str, workspace: Path | None) -> Path:
    """Resolve a file-tool path without depending on the host process cwd.

    Flowly's file-tool contract treats relative paths as workspace-relative.
    The gateway process itself may run from the user's home directory, a source
    checkout, or a service-owned directory; none of those launch details should
    change which file ``read_file("HEARTBEAT.md")`` targets.  Absolute paths
    remain absolute, including paths produced by ``~`` expansion.

    Resolving before the allow/deny checks also collapses ``..`` components and
    follows symlinks, so a relative write cannot escape the workspace by path
    traversal or a symlink.
    """
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    base = workspace if workspace is not None else Path.cwd()
    return (base.expanduser() / candidate).resolve()


class ReadFileTool(Tool):
    """Tool to read file contents."""

    effect = "read"

    def __init__(self, workspace: Path | None = None):
        self.workspace = workspace

    @property
    def name(self) -> str:
        return "read_file"

    @property
    def description(self) -> str:
        return (
            "Read the contents of a file at the given path. Readable area: "
            "anywhere under the user's home directory (read-only) plus the "
            "workspace; relative paths start at the Flowly workspace and "
            "credentials paths (~/.ssh etc.) stay blocked. For "
            "large files, pass offset (1-based start line) and limit (number "
            "of lines) to read a specific section instead of the whole file."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The file path to read"
                },
                "offset": {
                    "type": "integer",
                    "description": "1-based line number to start reading from (default: 1)"
                },
                "limit": {
                    "type": "integer",
                    "description": "Maximum number of lines to return (default: whole file)"
                }
            },
            "required": ["path"]
        }

    async def execute(self, path: str, **kwargs: Any) -> str:
        try:
            file_path = _resolve_tool_path(path, self.workspace)

            if not _is_read_allowed(file_path, self.workspace):
                return _read_denied_error(path, file_path)

            if not file_path.exists():
                return f"Error: File not found: {path}"
            if not file_path.is_file():
                return f"Error: Not a file: {path}"

            content = file_path.read_text(encoding="utf-8")

            offset = _coerce_int(kwargs.get("offset"), default=1)
            limit = _coerce_int(kwargs.get("limit"), default=0)
            if offset > 1 or limit > 0:
                lines = content.splitlines(keepends=True)
                total = len(lines)
                start = max(offset, 1) - 1
                if start >= total:
                    return (
                        f"Error: offset {offset} is past the end of the file "
                        f"({total} lines total)."
                    )
                end = min(start + limit, total) if limit > 0 else total
                section = "".join(lines[start:end])
                if end < total:
                    section += (
                        f"\n[showing lines {start + 1}-{end} of {total} — "
                        f"continue with offset={end + 1}]"
                    )
                return section
            return content
        except PermissionError:
            return f"Error: Permission denied: {path}"
        except Exception as e:
            return f"Error reading file: {str(e)}"


class WriteFileTool(Tool):
    """Tool to write content to a file."""

    effect = "local"

    def __init__(self, workspace: Path | None = None):
        self.workspace = workspace

    @property
    def name(self) -> str:
        return "write_file"

    @property
    def description(self) -> str:
        return (
            "Write content to a file at the given path. Creates parent directories "
            "if needed. Allowed locations: the active workspace and the user's own "
            "folders (~/Downloads, ~/Desktop, ~/Documents). Relative paths start "
            "at the Flowly workspace. Use ~/Downloads when exporting files for "
            "the user to find."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The file path to write to"
                },
                "content": {
                    "type": "string",
                    "description": "The content to write"
                }
            },
            "required": ["path", "content"]
        }

    async def execute(self, path: str, content: str, **kwargs: Any) -> str:
        try:
            file_path = _resolve_tool_path(path, self.workspace)

            if not _is_path_allowed(file_path, self.workspace):
                return _write_denied_error(path, self.workspace)

            skill_error = _skill_write_error(path, file_path, self.workspace)
            if skill_error:
                return skill_error

            if is_memory_path(file_path, self.workspace):
                violation = scan_content(content)
                if violation:
                    return f"Error: {violation}"

            pre_content: str | None = None
            if _lint_is_lintable(str(file_path)) and file_path.exists():
                try:
                    pre_content = file_path.read_text(encoding="utf-8")
                except Exception:
                    pre_content = None

            file_path.parent.mkdir(parents=True, exist_ok=True)
            file_path.write_text(content, encoding="utf-8")

            result = f"Successfully wrote {len(content)} bytes to {path}"
            warning = _lint_check_delta(str(file_path), pre_content, content)
            if warning:
                result += f"\n⚠ {warning}"
            return result
        except PermissionError:
            return f"Error: Permission denied: {path}"
        except Exception as e:
            return f"Error writing file: {str(e)}"


class EditFileTool(Tool):
    """Tool to edit a file by replacing text."""

    effect = "local"

    def __init__(self, workspace: Path | None = None):
        self.workspace = workspace

    @property
    def name(self) -> str:
        return "edit_file"

    @property
    def description(self) -> str:
        return (
            "Edit a file by replacing old_text with new_text. The old_text must "
            "exist exactly in the file. Relative paths start at the Flowly workspace."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The file path to edit"
                },
                "old_text": {
                    "type": "string",
                    "description": "The exact text to find and replace"
                },
                "new_text": {
                    "type": "string",
                    "description": "The text to replace with"
                }
            },
            "required": ["path", "old_text", "new_text"]
        }

    async def execute(self, path: str, old_text: str, new_text: str, **kwargs: Any) -> str:
        try:
            file_path = _resolve_tool_path(path, self.workspace)

            if not _is_path_allowed(file_path, self.workspace):
                return _write_denied_error(path, self.workspace)

            skill_error = _skill_write_error(path, file_path, self.workspace)
            if skill_error:
                return skill_error

            if not file_path.exists():
                return f"Error: File not found: {path}"

            if is_memory_path(file_path, self.workspace):
                violation = scan_content(new_text)
                if violation:
                    return f"Error: {violation}"

            content = file_path.read_text(encoding="utf-8")

            if old_text not in content:
                return f"Error: old_text not found in file. Make sure it matches exactly."

            # Count occurrences
            count = content.count(old_text)
            if count > 1:
                return f"Warning: old_text appears {count} times. Please provide more context to make it unique."

            new_content = content.replace(old_text, new_text, 1)
            file_path.write_text(new_content, encoding="utf-8")

            result = f"Successfully edited {path}"
            warning = _lint_check_delta(str(file_path), content, new_content)
            if warning:
                result += f"\n⚠ {warning}"
            return result
        except PermissionError:
            return f"Error: Permission denied: {path}"
        except Exception as e:
            return f"Error editing file: {str(e)}"


class ListDirTool(Tool):
    """Tool to list directory contents."""

    effect = "read"

    def __init__(self, workspace: Path | None = None):
        self.workspace = workspace

    @property
    def name(self) -> str:
        return "list_dir"

    @property
    def description(self) -> str:
        return (
            "List the contents of a directory. Readable area: anywhere under "
            "the user's home directory (read-only) plus the workspace. Relative "
            "paths start at the Flowly workspace."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "The directory path to list"
                }
            },
            "required": ["path"]
        }

    async def execute(self, path: str, **kwargs: Any) -> str:
        try:
            dir_path = _resolve_tool_path(path, self.workspace)

            if not _is_read_allowed(dir_path, self.workspace):
                return _read_denied_error(path, dir_path)

            if not dir_path.exists():
                return f"Error: Directory not found: {path}"
            if not dir_path.is_dir():
                return f"Error: Not a directory: {path}"

            items = []
            for item in sorted(dir_path.iterdir()):
                # Per-entry stat can fail even when listing succeeds: the
                # agent's macOS sandbox denies file-read-metadata on
                # protected entries (~/.ssh, browser profiles, …), so
                # is_dir() raises PermissionError mid-listing. One blocked
                # entry must not kill the whole directory listing — mark
                # it inaccessible and keep going.
                try:
                    prefix = "d " if item.is_dir() else "f "
                except OSError:
                    prefix = "- "  # exists, but metadata is not accessible
                items.append(f"{prefix}{item.name}")

            if not items:
                return f"Directory {path} is empty"

            return "\n".join(items)
        except PermissionError:
            return (
                f"Error: Permission denied: {path} — the agent's OS sandbox "
                "blocks this directory. Try a more specific subdirectory, or "
                "use the exec tool (e.g. exec: ls <path>)."
            )
        except Exception as e:
            return f"Error listing directory: {str(e)}"


class MemoryAppendTool(Tool):
    """
    Safely append a note to memory/MEMORY.md with duplicate protection.

    Checks for exact hash match AND near-duplicate similarity before appending.
    Enforces a size cap — oldest entries evicted when limit reached.
    """

    effect = "local"

    # Max total MEMORY.md size in chars. Oldest entries removed when exceeded.
    MAX_MEMORY_CHARS = 12000

    # Similarity threshold (0-1). Above this = duplicate, rejected.
    SIMILARITY_THRESHOLD = 0.75

    def __init__(self, workspace: Path, governor_fn: Any = None):
        self.workspace = workspace
        # Returns the AppendGovernor (flowly/memory/coordinator.py) when memory
        # is governed, else None: the plain file note, as before.
        self.governor_fn = governor_fn

    @property
    def name(self) -> str:
        return "memory_append"

    @property
    def description(self) -> str:
        return (
            "Remember what the OWNER told you about themselves, their life, their setup "
            "or how they want you to work. Quote their words in owner_quote (no quote, "
            "nothing saved); write the memory in their language. A statement (stated: "
            "standing) is kept at once, your inference waits for their yes. Label it "
            "honestly: one job, one day's news, your own workings and your own suggestions "
            "are not memory. Write a day as its date. On a correction save the new "
            "statement with replaces; to forget, use memory_forget. People and "
            "relationships go in knowledge_graph."
        )

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "content": {
                    "type": "string",
                    "description": (
                        "One short sentence in the owner's language, people named by who "
                        "they are to the owner; numbers as written."
                    ),
                },
                "owner_quote": {
                    "type": "string",
                    "description": "The owner's exact words this rests on, copied character for character.",
                },
                "kind": {
                    "type": "string",
                    "enum": ["profile", "preference", "project", "environment",
                             "relationship", "procedure", "correction", "fact"],
                },
                "stated": {
                    "type": "string",
                    "enum": ["standing", "inferred"],
                    "description": (
                        "standing: they stated it as a fact, preference or rule. "
                        "inferred: your conclusion."
                    ),
                },
                "durability": {
                    "type": "string",
                    "enum": ["lasting", "season", "day", "never"],
                    "description": (
                        "lasting: months or more. season: weeks. day: today's or "
                        "tomorrow's news. never: do not keep."
                    ),
                },
                "about": {
                    "type": "string",
                    "enum": ["owner", "agent", "task"],
                    "description": (
                        "owner: them, their people and world, or a rule for you. agent: "
                        "your tools, connections, setup, errors, workarounds. task: one "
                        "job's files, sizes, options, results."
                    ),
                },
                "from_agent": {
                    "type": "boolean",
                    "description": (
                        "true when it is your suggestion the owner went along with."
                    ),
                },
                "valid_until": {
                    "type": "string",
                    "description": (
                        "YYYY-MM-DD: the last day of a dated plan or event."
                    ),
                },
                "asked": {
                    "type": "boolean",
                    "description": "true when the owner asked you to remember it.",
                },
                "tier": {
                    "type": "string",
                    "enum": ["profile", "log"],
                    "description": (
                        "profile: a rule for you, who the owner is, their main project "
                        "(in every conversation). log: the rest."
                    ),
                },
                "replaces": {
                    "type": "string",
                    "description": "The id (m_…) of a memory this corrects.",
                },
                "privacy_level": {
                    "type": "string",
                    "enum": ["normal", "sensitive", "secret"],
                    "description": (
                        "sensitive: health, money, relationships, beliefs. "
                        "secret: passwords, keys; never the value."
                    ),
                },
            },
            # The quote is required where memory is governed; a plain file
            # note (no governor) keeps working with content alone.
            "required": (["content", "owner_quote", "stated"] if self._governor() is not None
                         else ["content"]),
        }

    def _governor(self) -> Any:
        try:
            return self.governor_fn() if self.governor_fn is not None else None
        except Exception:  # noqa: BLE001 — no governor is the plain note
            return None

    @staticmethod
    def _parse_entries(text: str) -> list[str]:
        """Split MEMORY.md into timestamped entries."""
        import re
        blocks = re.split(r'(?=\n*<!-- \d{4}-\d{2}-\d{2})', text)
        return [b.strip() for b in blocks if b.strip()]

    @staticmethod
    def _entry_text(entry: str) -> str:
        """Extract text content from entry (strip timestamp comment)."""
        import re
        return re.sub(r'<!--.*?-->\s*', '', entry).strip()

    @staticmethod
    def _text_hash(text: str) -> str:
        """SHA256 hash of normalized text."""
        import hashlib
        normalized = ' '.join(text.lower().split())
        return hashlib.sha256(normalized.encode('utf-8')).hexdigest()

    @staticmethod
    def _similarity(a: str, b: str) -> float:
        """Fast trigram-based similarity (Jaccard index on character trigrams)."""
        if not a or not b:
            return 0.0
        a_norm = ' '.join(a.lower().split())
        b_norm = ' '.join(b.lower().split())
        if a_norm == b_norm:
            return 1.0
        a_trigrams = {a_norm[i:i+3] for i in range(max(len(a_norm) - 2, 1))}
        b_trigrams = {b_norm[i:i+3] for i in range(max(len(b_norm) - 2, 1))}
        if not a_trigrams or not b_trigrams:
            return 0.0
        intersection = len(a_trigrams & b_trigrams)
        union = len(a_trigrams | b_trigrams)
        return intersection / union if union else 0.0

    def _check_duplicate(self, new_content: str, existing_text: str) -> str | None:
        """Check if new_content is duplicate of any existing entry.

        Returns rejection reason or None if OK.
        """
        new_text = new_content.strip()
        new_hash = self._text_hash(new_text)
        entries = self._parse_entries(existing_text)

        for entry in entries:
            entry_text = self._entry_text(entry)
            if not entry_text:
                continue

            # Exact hash match
            if self._text_hash(entry_text) == new_hash:
                return "Exact duplicate — this entry already exists in memory."

            # Near-duplicate similarity check
            sim = self._similarity(new_text, entry_text)
            if sim >= self.SIMILARITY_THRESHOLD:
                preview = entry_text[:80] + ("..." if len(entry_text) > 80 else "")
                return f"Near-duplicate (similarity {sim:.0%}) of existing entry: \"{preview}\""

        return None

    def _enforce_size_cap(self, text: str) -> str:
        """Remove oldest entries until text is under MAX_MEMORY_CHARS."""
        if len(text) <= self.MAX_MEMORY_CHARS:
            return text

        entries = self._parse_entries(text)
        # Remove from the front (oldest) until under limit
        while entries and sum(len(e) for e in entries) > self.MAX_MEMORY_CHARS:
            entries.pop(0)

        return "\n\n".join(entries)

    _DROP_REASONS = {
        "no_owner_evidence": (
            "owner_quote is not the owner's words in this conversation. Save only what "
            "the owner said, quoting them exactly"
        ),
        "about_the_agent": (
            "this is about you (your tools, files or rules), not the owner. Put "
            "know-how for a job in a skill instead; if the owner asked you to remember "
            "it, asked: true keeps it a week"
        ),
        "not_lasting": (
            "it does not last; task status, finished work and one day's plans are not "
            "memory unless the owner asked you to remember them (then set asked: true "
            "and it stays until its day is over). A lasting fact that happened on a day: "
            "write that day as its date"
        ),
        "quote_does_not_support": (
            "owner_quote does not say this. Quote the owner's words this memory rests "
            "on, and write the memory in the owner's language"
        ),
        "work_detail": ("this belongs to the task at hand (its files, sizes, options, results), not to "
                        "memory, unless the owner asked you to remember it (asked: true keeps it a week)"),
        "from_agent": ("this came from your own suggestion; the owner going along with it is a choice for "
                       "this job, not memory, unless they asked you to remember it (asked: true)"),
        "rejected_before": "the owner already turned this down",
        "secret_not_kept": (
            "a password or key is never kept in memory. If the owner wants it kept, ask "
            "for it with request_secret: they type it into a secure card and the vault "
            "keeps it"
        ),
        "empty": "the note is empty",
    }

    async def execute(self, content: str, owner_quote: str = "", kind: str = "fact",
                      stated: str = "inferred", durability: str = "lasting",
                      privacy_level: str = "normal", replaces: str = "", about: str = "owner",
                      from_agent: bool = False, valid_until: str = "", tier: str = "log",
                      asked: bool = False, **kwargs: Any) -> str:
        try:
            from flowly.agent.tools.content_guard import strip_invisible
            content = strip_invisible(content or "")
            owner_quote = strip_invisible(owner_quote or "")
            violation = scan_content(content) or scan_content(owner_quote)
            if violation:
                return f"Error: {violation}"

            governor = self._governor()
            verdict = None
            session_key = ""
            if governor is not None:
                from flowly.agent.tool_context import current_tool_origin
                from flowly.memory import gate

                origin = current_tool_origin()
                session_key = origin.session_key if origin is not None else ""
                verdict = governor.admit(content.strip(), owner_quote, session_key, stated=stated,
                                         durability=durability, privacy_level=privacy_level,
                                         about=about, from_agent=from_agent is True or str(from_agent).lower() == "true",
                                         valid_until=valid_until, tier=tier,
                                         asked=asked is True or str(asked).lower() == "true")
                if verdict.decision == gate.DROP:
                    why = self._DROP_REASONS.get(verdict.reason, "it was not saved")
                    return f"Not saved: {why}."
                # The gate may keep other words than yours: the owner's own
                # line, or the day written as its date.
                kept = (verdict.text or content).strip()
                if governor.already_known(kept, owner_quote):
                    return "Already remembered: memory says this already. Do not save it again."
                item = governor.record(kept, verdict, session_key=session_key, kind=kind,
                                       privacy_level=privacy_level)
                if verdict.decision == gate.REVIEW or item is None or item.status != "active":
                    return ("Saved for the owner's review: it becomes memory once they "
                            "accept it. Do not save it again.")
                # Governance is the record; MEMORY.md is written from it.
                said = (f'Remembered as: "{kept}" [{item.id}].' if verdict.text
                        else f"Remembered ({len(kept)} chars) [{item.id}].")
                if verdict.valid_to:
                    said += f" It stays until {verdict.valid_to[:10]}, then drops by itself."
                replaced = governor.replace((replaces or "").strip(), item.id) if replaces else ""
                if replaced:
                    return f'{said} It replaces: "{replaced}".'
                # The owner may have just corrected something: show what speaks
                # of the same thing, so the old version does not stay beside it.
                near = governor.related(kept, exclude=[item.id])
                if near:
                    listing = "; ".join(f'[{i.id}] "{i.text}"' for i in near)
                    return (f"{said} Memory also holds: {listing}. If the owner's statement makes one "
                            f"of these wrong, call memory_forget with its memory_id and "
                            f'replaced_by="{item.id}"; otherwise leave them.')
                return f"{said} The owner can remove it from memory."

            memory_dir = self.workspace / "memory"
            memory_dir.mkdir(parents=True, exist_ok=True)
            memory_file = memory_dir / "MEMORY.md"

            from flowly.config.transaction import config_write_lock
            from flowly.memory.editor import atomic_write
            # Coordinate with the owner editor and summary regeneration.
            with config_write_lock(memory_file):
                existing = memory_file.read_text(encoding="utf-8") if memory_file.exists() else ""
                dup_reason = self._check_duplicate(content, existing)
                if dup_reason:
                    return f"Rejected: {dup_reason}"
                timestamp = datetime.now().strftime("%Y-%m-%d %H:%M")
                note = f"\n\n<!-- {timestamp} -->\n{content.strip()}"
                new_text = self._enforce_size_cap(existing + note)
                atomic_write(memory_file, new_text)

            if verdict is not None:
                governor.record(content.strip(), verdict, session_key=session_key, kind=kind)
                return f"Remembered ({len(content)} chars). The owner can undo it."
            return f"Appended to MEMORY.md ({len(content)} chars)"
        except Exception as e:
            return f"Error writing memory: {str(e)}"
