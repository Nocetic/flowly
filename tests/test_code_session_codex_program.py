"""A code session runs the newest Codex on the computer (the ChatGPT app has its own)."""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from flowly.code_sessions import codex_program as program
from flowly.code_sessions.availability import codex_bin
from flowly.config.schema import Config


@pytest.fixture
def computer(tmp_path, monkeypatch):
    monkeypatch.setattr(program, "_app_folders", lambda: (tmp_path / "Applications",))
    monkeypatch.setattr("flowly.codex.app_server._CODEX_FALLBACK_DIRS", ())
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))
    monkeypatch.setattr(program, "_versions", {})

    def put(path: Path, says: str = "") -> str:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"#!/bin/sh\necho 'codex-cli {says}'\n")
        path.chmod(0o755)
        return str(path)

    def command(version: str) -> str:
        return put(tmp_path / "bin" / "codex", version)

    def app(version: str) -> str:
        path = put(tmp_path / "Applications" / program._IN_APPS[0], "0.0.1")
        Path(path).parent.parent.joinpath("codex-package.json").write_text(json.dumps({"version": version}))
        return path

    return command, app


@pytest.mark.parametrize("command_version,app_version,winner", [
    ("0.156.0", "0.179.0", "app"), ("0.179.0", "0.156.0", "command"), ("0.179.0", "0.179.0", "command"),
    ("0.179.0", "0.179.0-alpha.5.1", "command"), ("0.9.0", "0.10.0", "app"), ("unreadable", "0.10.0", "app"),
    ("0.156.0", "unreadable", "command")])
def test_the_newer_one_runs(computer, command_version, app_version, winner):
    command, app = computer
    paths = {"command": command(command_version), "app": app(app_version)}
    assert codex_bin(Config()) == paths[winner]


def test_either_alone_is_enough_and_none_is_none(computer):
    command, app = computer
    assert codex_bin(Config()) is None
    only = app("0.179.0")
    assert codex_bin(Config()) == only
    os.remove(only)
    alone = command("0.156.0")
    assert codex_bin(Config()) == alone


def test_a_program_the_owner_named_is_used_as_it_is(computer):
    command, app = computer
    app("0.179.0")
    config = Config()
    config.tools.code_sessions.codex_bin = command("0.156.0")
    assert codex_bin(config) == config.tools.code_sessions.codex_bin


def test_an_update_is_seen_without_a_restart(computer):
    command, app = computer
    old = command("0.156.0")
    path = app("0.150.0")
    assert codex_bin(Config()) == old
    package = Path(path).parent.parent / "codex-package.json"
    package.write_text(json.dumps({"version": "0.180.0"}))
    os.utime(package, (2_000_000_000, 2_000_000_000))
    assert codex_bin(Config()) == path
