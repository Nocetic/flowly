"""The system prompt describes file access as the tools enforce it.

Before, it said file tools work "within the workspace and ~/.flowly/ only"
and that shell commands start in the workspace, while the tools also wrote to
~/Downloads, ~/Desktop and ~/Documents, read the whole home folder, and a
shell `cd` carried over to later turns.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flowly.agent.context import ContextBuilder

TOOLS = {"read_file", "write_file", "edit_file", "list_dir", "exec"}


def _section(workspace: Path) -> str:
    prompt = ContextBuilder(workspace=workspace).build_system_prompt(
        skip_memory=True, skip_context_files=True, channel="web", available_tools=TOOLS,
    )
    start = prompt.index("## Filesystem Access")
    end = prompt.find("\n## ", start + 1)
    return prompt[start:end if end != -1 else None]


def test_the_main_agent_is_told_every_place_it_may_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    monkeypatch.setattr("flowly.profile.current_profile_name", lambda: "default")
    section = _section(tmp_path / "home" / "workspace")

    assert "only." not in section
    for place in ("~/Downloads", "~/Desktop", "~/Documents"):
        assert place in section
    assert "read anything in the owner's home folder" in section


def test_a_named_agent_is_told_it_stays_inside_its_own_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    home = tmp_path / "profiles" / "tsuki"
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    monkeypatch.setattr("flowly.profile.current_profile_name", lambda: "tsuki")
    section = _section(home / "workspace")

    assert "only inside your own home" in section
    assert "~/Downloads" not in section


def test_the_agent_knows_a_cd_carries_over_and_relative_paths_differ(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    section = _section(tmp_path / "home" / "workspace")

    assert "carries over" in section
    assert "A relative path in a file tool starts at your workspace" in section
    assert "absolute paths" in section
