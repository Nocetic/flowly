"""Finding the claude binary and reading its sign-in state.

Only three fields of ``claude auth status --json`` may ever be read: the
email and organisation it also prints are the person's, not Flowly's.
"""

from __future__ import annotations

import json
import stat
import time
from pathlib import Path

import pytest

from flowly.claude_code import cli
from flowly.claude_code.cli import ClaudeAuthStatus, auth_status, resolve_claude_bin
from flowly.config.loader import convert_keys
from flowly.config.schema import Config

STATUS = {
    "loggedIn": True,
    "authMethod": "claude.ai",
    "apiProvider": "firstParty",
    "email": "someone@example.com",
    "orgId": "org-123",
    "orgName": "Someone's Org",
    "subscriptionType": "max",
}


def fake_claude(directory: Path, body: str) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "claude"
    path.write_text("#!/bin/sh\n" + body)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def printing(directory: Path, payload: str) -> Path:
    return fake_claude(directory, f"cat <<'JSON'\n{payload}\nJSON\n")


async def test_auth_status_reads_only_three_fields(tmp_path: Path) -> None:
    binary = printing(tmp_path, json.dumps(STATUS))

    status = await auth_status(str(binary))

    assert status == ClaudeAuthStatus(logged_in=True, auth_method="claude.ai", subscription_type="max")
    for personal in ("example.com", "org-123", "Someone"):
        assert personal not in repr(status)


async def test_auth_status_signed_out(tmp_path: Path) -> None:
    binary = printing(tmp_path, json.dumps({"loggedIn": False, "authMethod": "none"}))

    status = await auth_status(str(binary))

    assert status == ClaudeAuthStatus(logged_in=False, auth_method="none", subscription_type="")


async def test_auth_status_none_when_binary_missing(tmp_path: Path) -> None:
    assert await auth_status(str(tmp_path / "nowhere" / "claude")) is None


async def test_auth_status_none_on_garbage(tmp_path: Path) -> None:
    assert await auth_status(str(printing(tmp_path, "not json"))) is None


async def test_auth_status_none_when_logged_in_is_not_a_bool(tmp_path: Path) -> None:
    binary = printing(tmp_path, json.dumps({"loggedIn": "yes"}))

    assert await auth_status(str(binary)) is None


async def test_auth_status_times_out_and_ends_its_children(tmp_path: Path) -> None:
    # The child's own child keeps stdout open; ending only the direct child
    # used to leave it running and the wait hanging until it finished.
    binary = fake_claude(tmp_path, "sleep 30\n")
    started = time.monotonic()

    assert await auth_status(str(binary), timeout_s=0.2) is None
    assert time.monotonic() - started < 3


async def test_auth_status_asks_for_json(tmp_path: Path) -> None:
    record = tmp_path / "argv"
    binary = fake_claude(tmp_path / "bin", f'echo "$@" > {record}\necho \'{{"loggedIn": false}}\'\n')

    await auth_status(str(binary))

    assert record.read_text().split() == ["auth", "status", "--json"]


def test_resolve_claude_bin_finds_fallback_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    binary = printing(tmp_path / "fallback", "{}")
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(cli, "_FALLBACK_DIRS", (str(tmp_path / "fallback"),))

    assert resolve_claude_bin("claude") == str(binary)


def test_resolve_claude_bin_none_when_missing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "")
    monkeypatch.setattr(cli, "_FALLBACK_DIRS", (str(tmp_path),))

    assert resolve_claude_bin("claude") is None


def test_resolve_claude_bin_explicit_path(tmp_path: Path) -> None:
    binary = printing(tmp_path, "{}")

    assert resolve_claude_bin(str(binary)) == str(binary)
    assert resolve_claude_bin(str(tmp_path / "missing")) is None


def test_config_defaults_and_camel_case() -> None:
    assert Config().providers.claude_code.claude_bin == "claude"
    assert Config().providers.claude_code.model == ""

    config = Config.model_validate(convert_keys({
        "providers": {"claudeCode": {"claudeBin": "/opt/claude", "turnTimeoutS": 60}},
    }))

    assert config.providers.claude_code.claude_bin == "/opt/claude"
    assert config.providers.claude_code.turn_timeout_s == 60


# --- Ending the whole tree -------------------------------------------------
#
# Claude Code runs each shell command in a process group of its own, so
# killing Claude Code's group leaves the command running (measured, see
# tests/fixtures/code_sessions/claude_code/contract.json "stop.kill").

import asyncio
import os
import sys

from flowly.claude_code.cli import end_pid_tree, end_tree, own_group_kwargs, process_tree

_STAND_IN = r"""
import subprocess, sys, time
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(60)"],
    start_new_session=True,
    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
)
print(child.pid, flush=True)
time.sleep(60)
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A reaped-but-not-waited zombie still answers kill(0); ps tells the truth.
    import subprocess as sp

    state = sp.run(["ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True).stdout.strip()
    return bool(state) and not state.startswith("Z")


async def _start_stand_in() -> tuple[asyncio.subprocess.Process, int]:
    process = await asyncio.create_subprocess_exec(
        sys.executable, "-c", _STAND_IN,
        stdout=asyncio.subprocess.PIPE, stdin=asyncio.subprocess.DEVNULL,
        **own_group_kwargs(),
    )
    assert process.stdout is not None
    line = await asyncio.wait_for(process.stdout.readline(), 10)
    return process, int(line)


def _cleanup(pid: int) -> None:
    try:
        os.kill(pid, 9)
    except OSError:
        pass


posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX process groups")


@posix_only
async def test_end_tree_ends_a_command_in_its_own_group() -> None:
    process, grandchild = await _start_stand_in()
    try:
        await end_tree(process)
        assert process.returncode is not None
        await asyncio.sleep(0.2)
        assert not _alive(grandchild)
    finally:
        _cleanup(grandchild)


@posix_only
async def test_end_tree_with_grace_also_ends_a_command_that_ignores_the_interrupt() -> None:
    process, grandchild = await _start_stand_in()
    try:
        await end_tree(process, grace_s=0.3)
        await asyncio.sleep(0.2)
        assert not _alive(grandchild)
    finally:
        _cleanup(grandchild)


@posix_only
async def test_process_tree_lists_descendants_deepest_first() -> None:
    process, grandchild = await _start_stand_in()
    try:
        tree = process_tree(process.pid)
        assert tree[-1] == process.pid
        assert grandchild in tree[:-1]
    finally:
        await end_tree(process)
        _cleanup(grandchild)


def test_process_tree_of_a_gone_pid_is_empty() -> None:
    assert process_tree(2**22 + 12345) == []


@posix_only
async def test_end_pid_tree_ends_a_process_this_interpreter_did_not_wait_for() -> None:
    process, grandchild = await _start_stand_in()
    try:
        end_pid_tree(process.pid)
        await asyncio.wait_for(process.wait(), 5)
        await asyncio.sleep(0.2)
        assert not _alive(grandchild)
    finally:
        _cleanup(grandchild)
