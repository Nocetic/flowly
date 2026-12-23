"""Which folders a code session may work in."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from flowly.code_sessions.folders import FolderRefused, folder_key, overlaps, resolve_folder


@pytest.fixture()
def homes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    user = tmp_path / "user"
    flowly = user / ".flowly"
    work = user / "work" / "app"
    for p in (flowly / "sessions", work / "src", user / ".ssh"):
        p.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(user))
    monkeypatch.setenv("FLOWLY_HOME", str(flowly))
    return {"user": user, "flowly": flowly, "work": work}


def _refused(raw: str, code: str, homes: dict[str, Path]) -> None:
    with pytest.raises(FolderRefused) as info:
        resolve_folder(raw, user_home=homes["user"])
    assert info.value.code == code
    assert info.value.reason  # a sentence for the owner


def test_a_project_folder_is_accepted(homes) -> None:
    assert resolve_folder(str(homes["work"]), user_home=homes["user"]) == homes["work"].resolve()


def test_tilde_and_a_trailing_slash(homes) -> None:
    raw = "~/work/app/"
    assert resolve_folder(raw, user_home=homes["user"]) == homes["work"].resolve()


def test_missing_relative_file_and_empty(homes, tmp_path) -> None:
    _refused(str(homes["user"] / "nope"), "missing", homes)
    _refused("work/app", "relative", homes)
    _refused("", "missing", homes)
    (tmp_path / "f.txt").write_text("x")
    _refused(str(tmp_path / "f.txt"), "not_a_folder", homes)


def test_too_broad_folders(homes) -> None:
    _refused("/", "too_broad", homes)
    _refused(str(homes["user"]), "too_broad", homes)
    _refused(str(homes["user"].parent), "too_broad", homes)


def test_inside_the_flowly_home(homes) -> None:
    _refused(str(homes["flowly"]), "flowly_home", homes)
    _refused(str(homes["flowly"] / "sessions"), "flowly_home", homes)


def test_a_protected_folder(homes) -> None:
    _refused(str(homes["user"] / ".ssh"), "protected", homes)


def test_a_symlink_resolves_to_its_target(homes) -> None:
    link = homes["user"] / "link"
    link.symlink_to(homes["work"])
    assert resolve_folder(str(link), user_home=homes["user"]) == homes["work"].resolve()
    bad = homes["user"] / "sneaky"
    bad.symlink_to(homes["flowly"])
    _refused(str(bad), "flowly_home", homes)


def test_overlaps() -> None:
    app = Path("/work/app")
    assert overlaps(app, Path("/work/app"))
    assert overlaps(app, Path("/work/app/src"))
    assert overlaps(Path("/work/app/src"), app)
    assert not overlaps(app, Path("/work/app2"))
    assert not overlaps(app, Path("/work/other"))


@pytest.mark.skipif(sys.platform not in ("darwin", "win32"), reason="case-insensitive file systems")
def test_overlaps_ignores_letter_case_where_the_file_system_does() -> None:
    assert overlaps(Path("/Work/App"), Path("/work/app/src"))
    assert folder_key(Path("/Work/App")) == folder_key(Path("/work/app"))


# ── Folders that are not projects ────────────────────────────────────────────
# The agent picks the folder itself, so the rule has to hold both ways: not
# only nothing inside a private place, but nothing that holds one either.

def _make(homes, *parts: str) -> Path:
    path = homes["user"].joinpath(*parts)
    path.mkdir(parents=True, exist_ok=True)
    return path


def test_the_tools_own_settings_are_never_a_project(homes) -> None:
    # Claude Code or Codex working there could rewrite its own permissions.
    for name in (".claude", ".codex"):
        _refused(str(_make(homes, name)), "tool_settings", homes)
        _refused(str(_make(homes, name, "projects")), "tool_settings", homes)


def test_app_data_in_the_home_folder(homes) -> None:
    _refused(str(_make(homes, "Library")), "app_data", homes)
    _refused(str(_make(homes, "Library", "Application Support")), "app_data", homes)
    _refused(str(_make(homes, "Library", "Application Support", "Code", "User")), "app_data", homes)
    _refused(str(_make(homes, ".local")), "app_data", homes)
    _refused(str(_make(homes, ".local", "share", "uv", "tools", "flowly-ai")), "app_data", homes)
    _refused(str(_make(homes, ".cache", "x")), "app_data", homes)
    _refused(str(_make(homes, "AppData", "Roaming", "x")), "app_data", homes)


def test_a_folder_that_holds_something_private_is_refused(homes) -> None:
    # Not inside a protected place, but holding one: ~/.docker holds its login.
    docker = _make(homes, ".docker")
    (docker / "config.json").write_text("{}")
    _refused(str(docker), "protected", homes)
    # A Flowly home kept inside a project's parent folder.
    agents = _make(homes, "work", "agents")
    flowly = agents / ".flowly"
    flowly.mkdir()
    os.environ["FLOWLY_HOME"] = str(flowly)
    _refused(str(agents), "flowly_home", homes)
    # A link inside a project is not the project.
    holder = _make(homes, "keys")
    (holder / ".ssh").symlink_to(homes["user"] / ".ssh")
    assert resolve_folder(str(holder), user_home=homes["user"]) == holder.resolve()


def test_containers_are_too_broad_but_projects_in_them_are_fine(homes) -> None:
    for parts in (("Documents",), ("Desktop",), ("Downloads",), (".config",),
                  ("Library", "Mobile Documents"),
                  ("Library", "Mobile Documents", "com~apple~CloudDocs"),
                  ("Library", "CloudStorage"), ("Library", "CloudStorage", "Dropbox")):
        _refused(str(_make(homes, *parts)), "too_broad", homes)
    for parts in (("Documents", "site"), (".config", "nvim"),
                  ("Library", "Mobile Documents", "com~apple~CloudDocs", "app"),
                  ("Library", "Mobile Documents", "iCloud~md~obsidian", "Documents"),
                  ("Library", "CloudStorage", "Dropbox", "work")):
        project = _make(homes, *parts)
        assert resolve_folder(str(project), user_home=homes["user"]) == project.resolve()


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX system folders")
@pytest.mark.parametrize("raw,code", [
    ("/etc", "system"), ("/usr", "system"), ("/usr/local", "system"), ("/bin", "system"),
    ("/tmp", "too_broad"), ("/var", "too_broad"),
])
def test_system_folders(homes, raw, code) -> None:
    if not Path(raw).exists():
        pytest.skip(f"{raw} is not on this computer")
    _refused(raw, code, homes)


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS folders")
@pytest.mark.parametrize("raw,code", [
    ("/System", "system"), ("/Library", "system"), ("/Applications", "system"),
    ("/private", "too_broad"), ("/private/etc", "system"), ("/Volumes", "too_broad"),
    ("/Users", "too_broad"), ("/Users/Shared", "too_broad"), ("/opt/homebrew", "system"),
])
def test_macos_system_folders(homes, raw, code) -> None:
    if not Path(raw).exists():
        pytest.skip(f"{raw} is not on this computer")
    _refused(raw, code, homes)


def test_a_project_in_the_temporary_folder_is_fine(homes, tmp_path) -> None:
    # Tests and quick experiments live under the system's temporary folder.
    project = tmp_path / "scratch" / "app"
    project.mkdir(parents=True)
    assert resolve_folder(str(project), user_home=homes["user"]) == project.resolve()
