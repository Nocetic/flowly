"""``flowly skills update`` replaces a marketplace skill its owner has not changed.

The registry serves a skill as a zip and records the zip's hash. "Changed by
the owner" compared that hash with the hash of the installed SKILL.md, which
can never match, so every marketplace skill read as changed and no update ran
without ``--force``.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import time
import zipfile
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from flowly.hub.manager import SkillManager

SITE = "https://useflowlyapp.com"


def _zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, text in files.items():
            archive.writestr(name, text)
    return buffer.getvalue()


def _skill_md(version: str) -> str:
    return f"---\nname: demo\ndescription: A demo, {version}.\n---\n\n# demo\n\nSay hello.\n"


class _Registry:
    """The marketplace: one skill, ``demo``, whose published version can change."""

    def __init__(self) -> None:
        self.publish("1.0.0")

    def publish(self, version: str) -> None:
        self.version = version
        self.archive = _zip({"SKILL.md": _skill_md(version), "scripts/hello.py": "print('hello')\n"})

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/skills/demo":
            return httpx.Response(200, json={"skill": {
                "slug": "demo", "name": "demo", "version": self.version,
                "hash": hashlib.sha256(self.archive).hexdigest(),
            }})
        if request.url.path == "/api/skills/demo/download":
            return httpx.Response(200, content=self.archive, headers={"content-type": "application/zip"})
        return httpx.Response(404)


@pytest.fixture
def registry() -> _Registry:
    return _Registry()


@pytest.fixture
def manager(tmp_path, monkeypatch, registry):
    home = tmp_path / "home"
    monkeypatch.setattr("flowly.hub.manager.get_flowly_home", lambda: home)
    with SkillManager(managed_dir=home / "skills", workspace_dir=tmp_path / "ws", registry_url=SITE) as manager:
        manager._client._client = httpx.Client(transport=httpx.MockTransport(registry))
        assert manager.install("demo") is not None
        yield manager


def _installed(manager: SkillManager) -> Path:
    return manager.managed_dir / "demo"


def test_a_skill_just_installed_is_not_read_as_changed(manager):
    assert manager.get_installed("demo").is_modified is False


def test_an_unchanged_skill_is_updated_to_the_published_version(manager, registry):
    registry.publish("2.0.0")

    updated = manager.update("demo")

    assert [skill.version for skill in updated] == ["2.0.0"]
    assert "A demo, 2.0.0." in (_installed(manager) / "SKILL.md").read_text()
    assert manager.get_installed("demo").is_modified is False


@pytest.mark.parametrize("edited", ["SKILL.md", "scripts/hello.py"])
def test_a_skill_its_owner_edited_is_kept_until_forced(manager, registry, edited):
    (_installed(manager) / edited).write_text("mine\n")
    registry.publish("2.0.0")

    assert manager.get_installed("demo").is_modified is True
    assert manager.update("demo") == []
    assert (_installed(manager) / edited).read_text() == "mine\n"

    assert [skill.version for skill in manager.update("demo", force=True)] == ["2.0.0"]


def test_files_the_computer_leaves_behind_are_not_an_edit(manager):
    cache = _installed(manager) / "scripts" / "__pycache__"
    cache.mkdir()
    (cache / "hello.cpython-311.pyc").write_bytes(b"\x00compiled")
    (_installed(manager) / ".DS_Store").write_bytes(b"\x00finder")

    assert manager.get_installed("demo").is_modified is False


def _as_installed_before_the_fix(manager: SkillManager) -> None:
    """Older installs recorded only the archive's hash, not what was unpacked."""
    meta_file = _installed(manager) / SkillManager.META_FILE
    meta = json.loads(meta_file.read_text())
    assert meta.pop("content_hash")
    an_hour_ago = time.time() - 3600
    meta["installed_at"] = datetime.fromtimestamp(an_hour_ago).isoformat()
    meta_file.write_text(json.dumps(meta))
    for path in _installed(manager).rglob("*"):
        if path.is_file() and path != meta_file:
            os.utime(path, (an_hour_ago - 5, an_hour_ago - 5))


def test_an_older_install_left_untouched_is_updated(manager, registry):
    _as_installed_before_the_fix(manager)
    registry.publish("2.0.0")

    assert manager.get_installed("demo").is_modified is False
    assert [skill.version for skill in manager.update("demo")] == ["2.0.0"]


def test_an_older_install_edited_since_is_kept(manager, registry):
    _as_installed_before_the_fix(manager)
    (_installed(manager) / "SKILL.md").write_text("mine\n")  # written now, after the install
    registry.publish("2.0.0")

    assert manager.get_installed("demo").is_modified is True
    assert manager.update("demo") == []
    assert (_installed(manager) / "SKILL.md").read_text() == "mine\n"
