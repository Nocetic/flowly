"""What a workflow's ``file`` step may touch, and its limits.

One set of rules for both places that judge a path: the save checks on the
profile host (for the agent the step names) and the agent's own gateway when
the step runs (``flowly.workflows.file_work``). A path is refused when

- it is protected (``flowly.protected_paths``: keys, passwords, credentials);
- it lies inside a Flowly home (``~/.flowly`` and the agent's own home: every
  agent's settings, conversations, secrets, flows and schedules) and outside
  the agent's workspace;
- it is the shared folder of the agents' long tool results
  (``get_spill_dir()``), which holds what every agent has read;
- it is one of the files an agent reads as its own instructions or memory
  (``SOUL.md`` and the other bootstrap files, ``HEARTBEAT.md``, ``memory/``,
  ``skills/``, ``personas/`` in any agent's workspace, wherever it lives) and
  the step would change it: a flow's text may come from a stranger, and must
  not become what an agent believes;
- the agent's file tools may not read it (or, to change it, write it): the
  very rules ``read_file`` and ``write_file`` apply
  (``flowly.agent.tools.filesystem.file_tools_allow``).

The refusals are stricter than the file tools, never looser. Protected places
and Flowly's data are compared without regard to letter case or Unicode form,
since macOS and Windows disks treat ``~/.SSH`` as ``~/.ssh``; what the file
tools allow is compared exactly, so a case trick can only refuse more.
"""

from __future__ import annotations

import os
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

FILE_ACTIONS: tuple[str, ...] = ("read", "write", "append")
MIB = 1024 * 1024
#: The largest file a read step takes.
MAX_READ_BYTES = 10 * MIB
#: A read file up to this size that is UTF-8 text becomes the step's text.
MAX_TEXT_BYTES = 1 * MIB
#: The most one write or append puts in a file.
MAX_WRITE_BYTES = 1 * MIB
#: An append that would make the file larger than this is refused.
MAX_FILE_BYTES = 10 * MIB
MAX_PATH_CHARS = 4096
_WINDOWS = os.name == "nt"

# Files in the workspace the agent reads as its own instructions, and the
# folders of its memory, skills and personas (flowly/agent/context.py).
_INSTRUCTION_FILES = ("AGENTS.md", "SOUL.md", "USER.md", "TOOLS.md", "IDENTITY.md", "HEARTBEAT.md")
_INSTRUCTION_FOLDERS = ("memory", "skills", "personas")


def _example() -> str:
    """A full path as this computer writes them."""
    return "C:\\Users\\you\\Documents\\notes.txt" if _WINDOWS else "/Users/you/Documents/notes.txt"


def clean_path(raw: Any) -> tuple[str, str]:
    """``(path, "")`` for a usable step path, or ``("", why)`` in a plain sentence.

    A step's path is fixed text: absolute, no ``{{references}}``, one line.
    Surrounding spaces are dropped; nothing else is changed.
    """
    if not isinstance(raw, str) or not raw.strip():
        return "", f"Write the full path of the file, such as {_example()}."
    path = raw.strip()
    if "{{" in path or "}}" in path:
        return "", (
            "A file step's path is fixed text and cannot use {{references}}: a value from another "
            "step could point it anywhere. Write the full path."
        )
    if "\x00" in path or "\n" in path or "\r" in path:
        return "", "The path holds a character no file name can have."
    if len(path) > MAX_PATH_CHARS:
        return "", f"The path is longer than {MAX_PATH_CHARS} characters."
    if not os.path.isabs(path):
        return "", (
            f'"{path}" is not a full path. Write it from the top of the disk, such as '
            f"{_example()} (no ~ and no folder relative to another)."
        )
    return path, ""


@dataclass(frozen=True)
class FileScope:
    """Whose rules apply: the agent's workspace, its Flowly home and the account's Flowly root."""

    workspace: Path | None
    flowly_home: Path
    flowly_root: Path
    profile: str

    @classmethod
    def here(cls, workspace: Path | None) -> FileScope:
        """This process's agent (its gateway answers the step)."""
        from flowly.profile import current_profile_name, default_home, get_flowly_home

        return cls(
            workspace=workspace,
            flowly_home=get_flowly_home(),
            flowly_root=default_home(),
            profile=current_profile_name(),
        )


def _real(path: Path) -> Path | None:
    try:
        return Path(os.path.realpath(path))
    except (OSError, ValueError):
        return None


def _folded(path: Path) -> tuple[str, ...]:
    """The path's parts, with letter case and Unicode form set aside."""
    return tuple(unicodedata.normalize("NFC", part).casefold() for part in path.parts)


def _inside_folded(path: Path, root: Path | None) -> bool:
    """Whether ``path`` is ``root`` or under it, as a case-insensitive disk would see it."""
    if root is None:
        return False
    parts, top = _folded(path), _folded(root)
    return len(parts) >= len(top) and parts[: len(top)] == top


def _inside(path: Path, root: Path | None) -> bool:
    if root is None:
        return False
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def protected(path: Path) -> bool:
    """Whether ``path`` is in a protected place, whatever the letter case of its name."""
    from flowly.protected_paths import _hardcoded_protected_roots, is_protected_path

    if is_protected_path(path):
        return True
    roots = _hardcoded_protected_roots()
    return any(_inside_folded(path, root) or _inside_folded(path, _real(root)) for root in roots)


def agent_workspaces() -> tuple[Path, ...]:
    """Every agent's workspace on this computer: the folder its settings name, and its usual one.

    Read from each Flowly home's ``config.json`` as plain JSON, never through
    the settings loader (it may repair a file, and these are other agents'
    files). A home whose settings cannot be read still has its usual
    ``workspace`` folder counted.
    """
    import json

    from flowly import profile as profiles

    homes = [profiles._DEFAULT_HOME]
    try:
        homes += [
            entry for entry in sorted(profiles._PROFILES_ROOT.iterdir())
            if profiles._PROFILE_NAME_RE.match(entry.name) and entry.is_dir()
        ]
    except OSError:
        pass
    found: list[Path] = []
    for home in homes:
        found.append(home / "workspace")
        try:
            raw = json.loads((home / "config.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        agents = raw.get("agents") if isinstance(raw, dict) else None
        defaults = agents.get("defaults") if isinstance(agents, dict) else None
        named = defaults.get("workspace") if isinstance(defaults, dict) else None
        if isinstance(named, str) and named.strip():
            folder = Path(named.strip()).expanduser()
            if folder.is_absolute():
                found.append(folder)
    return tuple(found)


def _instruction(path: Path, workspace: Path) -> bool:
    """Whether ``path`` is one of the instruction or memory files of the agent ``workspace`` belongs to."""
    if not _inside_folded(path, workspace):
        return False
    rest = _folded(path)[len(_folded(workspace)):]
    if not rest:
        return False
    if rest[0] in {name.casefold() for name in _INSTRUCTION_FOLDERS}:
        return True
    return len(rest) == 1 and rest[0] in {name.casefold() for name in _INSTRUCTION_FILES}


def _changes_instructions(path: Path, workspace: Path | None) -> bool:
    """Whether ``path`` is an instruction or memory file of this agent or of any other one."""
    workspaces = [workspace] if workspace is not None else []
    for folder in agent_workspaces():
        workspaces += [folder, *([real] if (real := _real(folder)) is not None else [])]
    return any(_instruction(path, folder) for folder in workspaces)


def refusal(path: Path, action: str, scope: FileScope) -> str:
    """Why a step may not ``action`` the file at ``path`` (already resolved), or ``""``.

    The reason reads after "cannot read <path>: ", in one sentence.
    """
    write = action != "read"
    if protected(path):
        return "it is a protected place (keys, passwords or credentials), which no flow may read or change."
    from flowly.agent.tool_result_spill import get_spill_dir

    spill = get_spill_dir()
    if _inside_folded(path, spill) or _inside_folded(path, _real(spill)):
        # Every agent's long tool results land here, mail and pages included;
        # the agents read their own back, a flow has no business there.
        return (
            "it is where agents keep the full results of their tools, which hold what every agent has "
            "read, so flows may not read or change it."
        )
    workspace = _real(scope.workspace) if scope.workspace is not None else None
    flowly = [root for root in (_real(scope.flowly_home), _real(scope.flowly_root)) if root is not None]
    # The workspace is the one place in Flowly's data a flow may use, unless
    # it is set so wide that it holds a Flowly home itself.
    in_workspace = (
        workspace is not None
        and _inside(path, workspace)
        and not any(_inside_folded(root, workspace) for root in flowly)
    )
    if any(_inside_folded(path, root) for root in flowly) and not in_workspace:
        return (
            "it is inside Flowly's own data (settings, conversations, secrets and flows), which flows "
            "may not read or change. Use a file in the agent's workspace or in a folder of your own."
        )
    if write and _changes_instructions(path, workspace):
        return (
            "it holds an agent's own instructions or memories, which a flow may not change: a "
            "flow's text can come from anyone who starts it. Use an agent step to have the agent "
            "remember something."
        )
    from flowly.agent.tools.filesystem import file_tools_allow

    if not file_tools_allow(
        path, workspace, write=write, flowly_home=scope.flowly_home, profile=scope.profile,
    ):
        where = "its workspace" if scope.profile != "default" else "its workspace, Downloads, Desktop and Documents"
        if write:
            return f"this agent's file rules do not let it change files there. It may change files in {where}."
        reach = "its workspace" if scope.profile != "default" else "your home folder and its workspace"
        return f"this agent's file rules do not let it read files there. It may read files in {reach}."
    return ""
