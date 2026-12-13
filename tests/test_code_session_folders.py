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
