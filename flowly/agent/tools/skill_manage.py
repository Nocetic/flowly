"""Skill management tool — create, patch, edit, delete, and list skills.

Skills are the agent's procedural memory: reusable approaches saved as
markdown files (SKILL.md) under ``~/.flowly/skills/{name}/``.

A skill is instructions the agent will follow, so every change passes the
same gate an install from the apps does (``flowly.hub.guard``):

  1. Validate the skill name (lowercase, hyphens/underscores, max 64 chars).
  2. Build the skill as it would be after the change in a staging folder
     outside the skills tree, and validate its frontmatter.
  3. Scan the whole staged skill under the ``agent`` trust: a dangerous
     finding refuses the change outright.
  4. Ask the owner on the conversation's approval card, naming the skill,
     the change and every finding. Their yes is what accepts a cautionary
     finding; a no, a timeout or a scheduled run without the owner changes
     nothing. The agent's own upkeep (``ask_owner=False``) never asks and so
     never gets past a caution.
  5. Swap the staged folder into place, record where the skill came from in
     ``.flowly-skill.json`` and write one line to the audit log.

Archive and restore only move a skill between ``skills/`` and
``skills_archive/``, so they are not asked about.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import tempfile
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from flowly.agent.tools.base import Tool
from flowly.agent.tools.effects import action_effect
from flowly.hub import guard

#: Asks the owner: ``(what will change, the scan's findings) -> yes``.
Approver = Callable[[str, list[str]], Awaitable[bool]]

#: How long the approval card waits, as the other tools that ask before writing.
APPROVAL_SECONDS = 120

_META_FILE = ".flowly-skill.json"

# Where agent-created skills live
def _skills_dir() -> Path:
    from flowly.profile import get_flowly_home
    return get_flowly_home() / "skills"


def _archive_dir() -> Path:
    # OUTSIDE skills/ so the skills scanner never sees archived skills.
    from flowly.profile import get_flowly_home
    return get_flowly_home() / "skills_archive"

_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def _normalize_whitespace(text: str) -> str:
    """Normalize whitespace for fuzzy matching: strip each line, collapse spaces."""
    return "\n".join(line.strip() for line in text.split("\n"))


# ── Helpers ────────────────────────────────────────────────────────


def _validate_name(name: str) -> str | None:
    """Return error string if name is invalid, else None."""
    if not name:
        return "Skill name is required."
    if not _NAME_RE.match(name):
        return (
            f"Invalid skill name '{name}'. "
            "Use lowercase letters, digits, hyphens, underscores (max 64 chars). "
            "Must start with a letter or digit."
        )
    return None


async def ask_owner_in_conversation(summary: str, reasons: list[str]) -> bool:
    """Put the change on the approval card of the conversation that asked for it."""
    from flowly.agent.tool_context import current_tool_origin
    from flowly.exec.approval_manager import get_approval_manager
    from flowly.exec.types import ExecRequest, PendingApproval

    origin = current_tool_origin()
    now = time.time()
    pending = PendingApproval(
        id=secrets.token_hex(8),
        request=ExecRequest(command=summary),
        created_at=now,
        expires_at=now + APPROVAL_SECONDS,
        session_key=origin.session_key if origin else None,
        risk_reasons=list(reasons),
        kind="action",
        # A skill change is approved one at a time; nothing is remembered.
        supports_always=False,
    )
    try:
        decision = await get_approval_manager().request_and_wait(pending)
    except Exception as exc:  # noqa: BLE001 - an unanswerable card is a no
        logger.warning(f"[skill_manage] approval failed: {type(exc).__name__}")
        return False
    return decision in ("allow-once", "allow-always")


def _validate_frontmatter(content: str) -> str | None:
    """Return error string if SKILL.md frontmatter is missing/broken."""
    if not content.startswith("---"):
        return "SKILL.md must start with YAML frontmatter (---). Example:\n---\ndescription: \"What the skill does\"\n---"
    match = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
    if not match:
        return "SKILL.md frontmatter is not closed (missing second ---)."
    fm = match.group(1)
    if "description" not in fm:
        return "SKILL.md frontmatter must include a 'description' field."
    return None


def _find_skill(name: str) -> Path | None:
    """Find an existing skill directory by name across all locations."""
    # Managed/agent-created skills
    candidate = _skills_dir() / name
    if candidate.is_dir() and (candidate / "SKILL.md").exists():
        return candidate
    # Workspace skills would be at workspace/skills/{name} but we don't
    # know workspace here — callers should check workspace separately.
    return None


async def ask_owner_in_conversation(summary: str, reasons: list[str]) -> bool:
    """Put the change on the approval card of the conversation that asked for it."""
    from flowly.agent.tool_context import current_tool_origin
    from flowly.exec.approval_manager import get_approval_manager
    from flowly.exec.types import ExecRequest, PendingApproval

    origin = current_tool_origin()
    now = time.time()
    pending = PendingApproval(
        id=secrets.token_hex(8),
        request=ExecRequest(command=summary),
        created_at=now,
        expires_at=now + APPROVAL_SECONDS,
        session_key=origin.session_key if origin else None,
        risk_reasons=list(reasons),
        kind="action",
        # A skill change is approved one at a time; nothing is remembered.
        supports_always=False,
    )
    try:
        decision = await get_approval_manager().request_and_wait(pending)
    except Exception as exc:  # noqa: BLE001 - an unanswerable card is a no
        logger.warning(f"[skill_manage] approval failed: {type(exc).__name__}")
        return False
    return decision in ("allow-once", "allow-always")


def _validate_frontmatter(content: str) -> str | None:
    """Return error string if SKILL.md frontmatter is missing/broken."""
    if not content.startswith("---"):
        return "SKILL.md must start with YAML frontmatter (---). Example:\n---\ndescription: \"What the skill does\"\n---"
    match = re.match(r"^---\n(.*?)\n---", content, re.DOTALL)
    if not match:
        return "SKILL.md frontmatter is not closed (missing second ---)."
    fm = match.group(1)
    if "description" not in fm:
        return "SKILL.md frontmatter must include a 'description' field."
    return None


def _find_skill(name: str) -> Path | None:
    """Find an existing skill directory by name across all locations."""
    # Managed/agent-created skills
    candidate = _skills_dir() / name
    if candidate.is_dir() and (candidate / "SKILL.md").exists():
        return candidate
    # Workspace skills would be at workspace/skills/{name} but we don't
    # know workspace here — callers should check workspace separately.
    return None


def _atomic_write(path: Path, content: str) -> None:
    """Write content atomically via temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.tmp.",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(tmp, str(path))
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# ── Tool class ─────────────────────────────────────────────────────


# SkillManageTool: actions that only look (flowly.agent.tools.effects).
_READ_ACTIONS = frozenset({"list", "library"})
# Actions that change this computer only; every other action reaches outward.
_LOCAL_ACTIONS = frozenset({
    "create", "patch", "edit", "delete", "write_file", "remove_file", "archive", "restore",
    "install",
})


class SkillManageTool(Tool):
    """Tool for creating, updating, and deleting agent skills."""

    def effect_of(self, arguments: dict[str, Any]) -> str:
        return action_effect(arguments, read=_READ_ACTIONS, local=_LOCAL_ACTIONS)

    def __init__(
        self,
        workspace: Path | None = None,
        *,
        ask_owner: bool = True,
        approver: Approver | None = None,
    ):
        """``ask_owner=False`` is the agent's own upkeep (the skill curator and
        its command line), which has no owner to ask: it writes only what the
        scan finds safe. Everything a conversation reaches asks."""
        self._workspace = workspace
        self._ask_owner = ask_owner or approver is not None
        self._approver: Approver = approver or ask_owner_in_conversation

    @property
    def name(self) -> str:
        return "skill_manage"

    @property
    def description(self) -> str:
        return (
            "Manage skills (create, patch, edit, delete, list). "
            "Use this only when the user explicitly asks to create, update, "
            "delete, or inspect skills. Flowly's skill library holds specialist "
            "skills that are not installed (financial models, engineering and "
            "science, academic research, software development, creative tools, "
            "business documents): 'library' lists them, 'install' adds one by name "
            "when the owner asks or the task needs one."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["create", "patch", "edit", "delete", "list", "write_file", "remove_file", "archive", "restore", "library", "install"],
                    "description": "The action to perform.",
                },
                "name": {
                    "type": "string",
                    "description": (
                        "Skill name (lowercase, hyphens/underscores, max 64 chars). "
                        "Required for all actions except 'list' and 'library' "
                        "(for 'library' it narrows the list to names and descriptions containing it)."
                    ),
                },
                "content": {
                    "type": "string",
                    "description": (
                        "Full SKILL.md content (YAML frontmatter + markdown body). "
                        "Required for 'create' and 'edit'."
                    ),
                },
                "old_string": {
                    "type": "string",
                    "description": "Text to find in SKILL.md (required for 'patch').",
                },
                "new_string": {
                    "type": "string",
                    "description": "Replacement text (required for 'patch').",
                },
                "file_path": {
                    "type": "string",
                    "description": "Path under skill dir for write_file/remove_file (e.g. 'references/api.md').",
                },
                "file_content": {
                    "type": "string",
                    "description": "Content for write_file action.",
                },
                "replace_all": {
                    "type": "boolean",
                    "description": "Replace all occurrences in patch (default: false).",
                },
            },
            "required": ["action"],
        }

    async def execute(self, action: str, **kwargs: Any) -> str:
        if action == "list":
            return self._list()
        if action == "create":
            return await self._create(kwargs.get("name", ""), kwargs.get("content", ""))
        if action == "patch":
            return await self._patch(
                kwargs.get("name", ""),
                kwargs.get("old_string", ""),
                kwargs.get("new_string", ""),
                kwargs.get("replace_all", False),
            )
        if action == "edit":
            return await self._edit(kwargs.get("name", ""), kwargs.get("content", ""))
        if action == "delete":
            return await self._delete(kwargs.get("name", ""))
        if action == "write_file":
            return await self._write_supporting_file(
                kwargs.get("name", ""),
                kwargs.get("file_path", ""),
                kwargs.get("file_content", ""),
            )
        if action == "remove_file":
            return await self._remove_supporting_file(
                kwargs.get("name", ""),
                kwargs.get("file_path", ""),
            )
        if action == "archive":
            return self._archive(kwargs.get("name", ""))
        if action == "restore":
            return self._restore(kwargs.get("name", ""))
        if action == "library":
            return self._library(kwargs.get("name", ""))
        if action == "install":
            return await self._install(kwargs.get("name", ""))
        return f"Error: Unknown action '{action}'. Use: create, patch, edit, delete, list, write_file, remove_file, archive, restore, library, install."

    def _library(self, query: str) -> str:
        """Flowly's skill library: shipped with Core, not installed."""
        from flowly.skills.library import describe, library_skills

        needle = query.strip().lower()
        rows = []
        for name, path in library_skills().items():
            desc = describe(path)
            if needle and needle not in name.lower() and needle not in desc.lower():
                continue
            rows.append(f"- {name}: {desc[:140]}" if desc else f"- {name}")
        if not rows:
            return f"No library skill matches '{query}'." if needle else "The skill library is empty."
        return "Flowly's skill library (install one with action='install'):\n" + "\n".join(rows)

    async def _install(self, name: str) -> str:
        """Add one library skill to this agent's skills, once the owner says yes."""
        from flowly.hub.manager import SkillManager, audit_skill
        from flowly.skills.library import library_skill

        if library_skill(name) is None:
            return f"Error: '{name}' is not in Flowly's skill library. Use action='library' to see what is."
        try:
            with SkillManager(managed_dir=_skills_dir(), workspace_dir=self._workspace) as manager:
                preview = manager.preview(name)
                if preview is None:
                    return f"Error: could not read '{name}' from the library."
                scan = preview["scan"]
                if not scan["allowed"]:
                    return f"Error: '{name}' was refused: {scan['decision']}"
                if self._ask_owner:
                    findings = guard.ScanResult(name, scan["trust"], scan["verdict"], [
                        guard.Finding(**finding) for finding in scan["findings"]
                    ])
                    summary = _summary("install", name, preview.get("description") or "", scan["verdict"])
                    if not await self._approver(summary, guard.reasons(findings)):
                        audit_skill("declined", name, "library", {k: scan[k] for k in ("trust", "verdict", "findings")},
                                    "The owner did not approve installing it.")
                        return _DECLINED.format(name=name)
                skill = manager.install(name)
        except Exception as exc:  # noqa: BLE001
            return f"Error: could not install '{name}': {exc}"
        if skill is None:
            return f"Error: could not install '{name}'."
        return f"Installed '{name}'. Load it with skill_view('{name}')."

    # ── Actions ────────────────────────────────────────────────────

    def _list(self) -> str:
        """List all agent-created skills."""
        _skills_dir().mkdir(parents=True, exist_ok=True)
        skills = []
        for d in sorted(_skills_dir().iterdir()):
            if d.name.startswith("."):   # skip .usage.json, .archive, etc.
                continue
            if d.is_dir() and (d / "SKILL.md").exists():
                # Read first line of description from frontmatter
                desc = ""
                try:
                    text = (d / "SKILL.md").read_text(encoding="utf-8")
                    m = re.search(r"description:\s*[\"']?(.+?)[\"']?\s*$", text, re.MULTILINE)
                    if m:
                        desc = m.group(1)
                except Exception:
                    pass
                skills.append(f"- {d.name}: {desc}" if desc else f"- {d.name}")

        if not skills:
            return "No agent-created skills found. Use action='create' to make one."
        return "Agent-created skills:\n" + "\n".join(skills)

    def _archive(self, name: str) -> str:
        """Move a skill to ~/.flowly/skills_archive/ (never delete; restorable)."""
        import shutil
        err = _validate_name(name)
        if err:
            return f"Error: {err}"
        src = _skills_dir() / name
        if not (src.is_dir() and (src / "SKILL.md").exists()):
            return f"Error: skill '{name}' not found."
        dest_root = _archive_dir()
        dest_root.mkdir(parents=True, exist_ok=True)
        dest = dest_root / name
        if dest.exists():
            from datetime import datetime, timezone
            dest = dest_root / f"{name}.{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S')}"
        try:
            shutil.move(str(src), str(dest))
        except Exception as exc:
            return f"Error: archive failed: {exc}"
        return f"Archived skill '{name}' → {dest}"

    def _restore(self, name: str) -> str:
        """Move an archived skill back into ~/.flowly/skills/."""
        import shutil
        err = _validate_name(name)
        if err:
            return f"Error: {err}"
        src = _archive_dir() / name
        if not (src.is_dir() and (src / "SKILL.md").exists()):
            return f"Error: archived skill '{name}' not found."
        dest = _skills_dir() / name
        if dest.exists():
            return f"Error: a live skill '{name}' already exists; will not overwrite."
        dest.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.move(str(src), str(dest))
        except Exception as exc:
            return f"Error: restore failed: {exc}"
        return f"Restored skill '{name}' from archive."

    def _workspace_skill(self, name: str) -> Path | None:
        """A workspace skill of this name, which would hide a managed one."""
        if self._workspace is None:
            return None
        candidate = self._workspace / "skills" / name
        return candidate if (candidate / "SKILL.md").exists() else None

    async def _change(
        self,
        action: str,
        name: str,
        change: Callable[[Path], str | None],
        *,
        new: bool = False,
        detail: str = "",
    ) -> str:
        """Make ``change`` to a staged copy of the skill and put it in place
        only if the scan and the owner let it through (see the module doc)."""
        from flowly.hub.manager import audit_skill

        err = _validate_name(name)
        if err:
            return f"Error: {err}"
        existing = _find_skill(name)
        if new:
            if existing:
                return f"Error: Skill '{name}' already exists at {existing}. Use 'patch' or 'edit' to update."
            hidden_by = self._workspace_skill(name)
            if hidden_by:
                return f"Error: a workspace skill '{name}' already exists at {hidden_by} and would hide this one."
        elif not existing:
            return f"Error: Skill '{name}' not found. Use 'list' to see available skills."

        skills = _skills_dir()
        skills.mkdir(parents=True, exist_ok=True)
        # Outside the skills tree, so the agent never sees an unscanned skill,
        # and on the same disk, so the final move is a rename.
        staging = Path(tempfile.mkdtemp(prefix=".skill-staging-", dir=skills.parent))
        try:
            staged = staging / name
            if existing:
                shutil.copytree(existing, staged, symlinks=True)
            else:
                staged.mkdir()
            problem = change(staged)
            if problem:
                return f"Error: {problem}"
            problem = _validate_frontmatter(_read(staged / "SKILL.md"))
            if problem:
                return f"Error: the change would leave SKILL.md broken: {problem}"

            result = guard.scan(staged, guard.TRUST_AGENT)
            source = "chat" if self._ask_owner else "upkeep"
            if result.verdict == guard.DANGEROUS:
                _, reason = guard.decide(result)
                audit_skill("blocked", name, source, result.summary(), reason)
                return _refused(name, result, reason)
            if self._ask_owner:
                summary = _summary(action, name, _description(staged), result.verdict, detail)
                if not await self._approver(summary, guard.reasons(result)):
                    audit_skill("declined", name, source, result.summary(), "The owner did not approve it.")
                    return _DECLINED.format(name=name)
                allowed, reason = guard.decide(result, accept_caution=True)
            else:
                allowed, reason = guard.decide(result)
            if not allowed:
                audit_skill("blocked", name, source, result.summary(), reason)
                return _refused(name, result, reason)

            _record(staged, source, result, reason, by="owner" if self._ask_owner else "upkeep")
            _swap(staged, skills / name, existing)
            audit_skill(action, name, source, result.summary(), reason)
        finally:
            shutil.rmtree(staging, ignore_errors=True)
        return _DONE[action].format(name=name, detail=detail, where=skills / name)

    async def _create(self, name: str, content: str) -> str:
        """Create a new skill."""
        if not content:
            return "Error: 'content' is required for create. Provide full SKILL.md content."
        err = _validate_frontmatter(content)
        if err:
            return f"Error: {err}"
        return await self._change("create", name, lambda staged: _write(staged / "SKILL.md", content), new=True)

    async def _patch(self, name: str, old_string: str, new_string: str, replace_all: bool = False) -> str:
        """Patch a skill with fuzzy find-replace — indentation-flexible."""
        if not old_string:
            return "Error: 'old_string' is required for patch."
        if new_string is None:
            return "Error: 'new_string' is required for patch (use empty string to delete text)."

        def change(staged: Path) -> str | None:
            text, problem = _patched(_read(staged / "SKILL.md"), old_string, new_string, replace_all)
            return problem or _write(staged / "SKILL.md", text)

        return await self._change("patch", name, change)

    async def _edit(self, name: str, content: str) -> str:
        """Full rewrite of a skill's SKILL.md."""
        if not content:
            return "Error: 'content' is required for edit. Provide full SKILL.md content."
        err = _validate_frontmatter(content)
        if err:
            return f"Error: {err}"
        return await self._change("edit", name, lambda staged: _write(staged / "SKILL.md", content))

    async def _delete(self, name: str) -> str:
        """Delete a skill directory, once the owner says yes."""
        from flowly.hub.manager import audit_skill

        err = _validate_name(name)
        if err:
            return f"Error: {err}"
        existing = _find_skill(name)
        if not existing:
            return f"Error: Skill '{name}' not found."
        source = "chat" if self._ask_owner else "upkeep"
        if self._ask_owner:
            summary = _summary("delete", name, _description(existing), "", "")
            if not await self._approver(summary, []):
                audit_skill("declined", name, source, None, "The owner did not approve deleting it.")
                return _DECLINED.format(name=name)
        aside = existing.parent / f".{name}.deleted-{secrets.token_hex(4)}"
        os.rename(existing, aside)
        shutil.rmtree(aside, ignore_errors=True)
        audit_skill("delete", name, source, None, "Deleted.")
        return f"Skill '{name}' deleted."

    # ── Supporting files (references/templates/scripts/assets) ────

    _ALLOWED_SUBDIRS = {"references", "templates", "scripts", "assets"}
    _MAX_FILE_BYTES = 1_048_576  # 1MB

    async def _write_supporting_file(self, name: str, file_path: str, file_content: str) -> str:
        """Write a supporting file under a skill directory."""
        if not file_path or not file_content:
            return "Error: 'file_path' and 'file_content' required for write_file."
        problem = _bad_relative_path(file_path)
        if problem:
            return f"Error: {problem}"
        parts = file_path.split("/")
        if len(parts) < 2 or parts[0] not in self._ALLOWED_SUBDIRS:
            return f"Error: File must be under: {', '.join(sorted(self._ALLOWED_SUBDIRS))}"
        if len(file_content.encode("utf-8")) > self._MAX_FILE_BYTES:
            return f"Error: File exceeds {self._MAX_FILE_BYTES // 1024}KB limit."
        return await self._change(
            "write_file", name, lambda staged: _write(staged / file_path, file_content), detail=file_path,
        )

    async def _remove_supporting_file(self, name: str, file_path: str) -> str:
        """Remove a supporting file from a skill directory."""
        if not file_path:
            return "Error: 'file_path' required for remove_file."
        problem = _bad_relative_path(file_path)
        if problem:
            return f"Error: {problem}"
        if file_path in ("SKILL.md", _META_FILE):
            return f"Error: '{file_path}' is part of the skill itself. Use 'edit' to change it or 'delete' to remove the skill."

        def change(staged: Path) -> str | None:
            target = staged / file_path
            if not target.is_file() or target.is_symlink():
                return f"File '{file_path}' not found in skill '{name}'."
            target.unlink()
            parent = target.parent
            if parent != staged and not any(parent.iterdir()):
                parent.rmdir()
            return None

        return await self._change("remove_file", name, change, detail=file_path)


# ── The gate's pieces ──────────────────────────────────────────────

_DECLINED = "Declined by the owner: skill '{name}' was not changed. Do not retry unless they ask again."

_DONE = {
    "create": "Skill '{name}' created at {where}.",
    "patch": "Skill '{name}' patched successfully.",
    "edit": "Skill '{name}' updated.",
    "write_file": "File '{detail}' written to skill '{name}'.",
    "remove_file": "File '{detail}' removed from skill '{name}'.",
}

_VERBS = {
    "create": "Create the skill",
    "patch": "Change the skill",
    "edit": "Rewrite the skill",
    "write_file": "Add a file to the skill",
    "remove_file": "Remove a file from the skill",
    "delete": "Delete the skill",
    "install": "Install the library skill",
}


def _summary(action: str, name: str, description: str, verdict: str, detail: str = "") -> str:
    """The approval card's sentence: what changes, the scan, what the skill does."""
    parts = [f"{_VERBS[action]} '{name}'"]
    if detail:
        parts.append(f": {detail}")
    if verdict:
        parts.append(f" (scan: {verdict})")
    description = " ".join(description.split())
    if description:
        parts.append(f" — {description[:160]}")
    return "".join(parts)


def _refused(name: str, result: guard.ScanResult, reason: str) -> str:
    rules = ", ".join(sorted({finding.rule for finding in result.findings}))
    lines = "\n".join(f"- {line}" for line in guard.reasons(result)[:10])
    return f"Error: skill '{name}' was refused ({rules}). {reason}\n{lines}"


def _description(skill_dir: Path) -> str:
    from flowly.skills import frontmatter

    try:
        data, _ = frontmatter.parse(_read(skill_dir / "SKILL.md"))
    except Exception:  # noqa: BLE001 - a card without a description is fine
        return ""
    return frontmatter.text(data.get("description")) or ""


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _write(path: Path, content: str) -> None:
    """Write into the staged copy. Returns ``None`` so a change can end on it."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return None


def _bad_relative_path(file_path: str) -> str | None:
    if file_path.startswith("/") or "\\" in file_path or any(part in ("", "..", ".") for part in file_path.split("/")):
        return "Invalid path — no traversal allowed."
    return None


def _patched(original: str, old_string: str, new_string: str, replace_all: bool) -> tuple[str, str | None]:
    """``original`` with the patch applied, or the reason it could not be."""
    count = original.count(old_string)
    if count > 1 and not replace_all:
        return original, f"old_string matched {count} times. Use replace_all=true or provide more context."
    if count:
        return (original.replace(old_string, new_string) if replace_all
                else original.replace(old_string, new_string, 1)), None
    # Fuzzy match: the same lines, whatever their indentation.
    if _normalize_whitespace(old_string) in _normalize_whitespace(original):
        old_lines = [line.strip() for line in old_string.strip().split("\n")]
        orig_lines = original.split("\n")
        for i in range(len(orig_lines)):
            if all(
                i + j < len(orig_lines) and orig_lines[i + j].strip() == old_lines[j]
                for j in range(len(old_lines))
            ):
                indent = len(orig_lines[i]) - len(orig_lines[i].lstrip())
                prefix = orig_lines[i][:indent]
                new_lines = new_string.split("\n")
                indented = [prefix + line if j > 0 else prefix + line.lstrip() for j, line in enumerate(new_lines)]
                orig_lines[i:i + len(old_lines)] = indented
                return "\n".join(orig_lines), None
    preview = original[:400] + ("..." if len(original) > 400 else "")
    return original, f"old_string not found in SKILL.md (tried exact and fuzzy match).\n\nFile preview:\n{preview}"


def _record(staged: Path, source: str, result: guard.ScanResult, reason: str, *, by: str) -> None:
    """Where the skill came from and what let it in, next to the skill."""
    meta_file = staged / _META_FILE
    try:
        meta = json.loads(meta_file.read_text(encoding="utf-8")) if meta_file.exists() else {}
    except (OSError, ValueError):
        meta = {}
    if not isinstance(meta, dict):
        meta = {}
    now = datetime.now().isoformat()
    meta.setdefault("slug", staged.name)
    meta.setdefault("source", source)
    meta.setdefault("installed_at", now)
    meta["changed_at"] = now
    meta["approved_by"] = by
    meta["scan"] = {**result.summary(), "decision": reason}
    meta_file.write_text(json.dumps(meta, indent=2, ensure_ascii=False), encoding="utf-8")


def _swap(staged: Path, final: Path, existing: Path | None) -> None:
    """Put the staged skill at ``final``; a failure leaves the old one there."""
    if existing is None:
        os.rename(staged, final)
        return
    aside = final.parent / f".{final.name}.replaced-{secrets.token_hex(4)}"
    os.rename(existing, aside)
    try:
        os.rename(staged, final)
    except BaseException:
        os.rename(aside, existing)
        raise
    shutil.rmtree(aside, ignore_errors=True)
