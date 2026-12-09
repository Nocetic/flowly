"""Signing in to Claude Code from the app runs Claude Code's own sign-in.

A fake ``claude`` program stands in: ``auth status`` answers from a marker
file, ``auth login`` behaves as ``mode`` says.
"""

from __future__ import annotations

import asyncio
import os
import stat
import time

import pytest

from flowly.auth import provider_login
from flowly.claude_code import availability
from flowly.config.schema import Config

FAKE = r"""#!/bin/sh
D="{dir}"
if [ "$1" = "auth" ] && [ "$2" = "status" ]; then
  if [ -f "$D/signed_in" ]; then
    echo '{{"loggedIn": true, "authMethod": "claude.ai", "subscriptionType": "max", "email": "someone@example.com"}}'
  else
    echo '{{"loggedIn": false, "authMethod": "none"}}'
  fi
  exit 0
fi
echo "$@" > "$D/argv"
echo $$ > "$D/pid"
echo "If the browser didn't open, visit: https://claude.com/cai/oauth/authorize?code=abc"
echo "Paste code here if prompted >"
case "$(cat "$D/mode")" in
  succeed) sleep 0.2; touch "$D/signed_in"; exit 0 ;;
  fail) exit 1 ;;
  stubborn)
    trap '' INT
    sleep 30 &
    echo $! > "$D/child"
    wait ;;
  *) sleep 30 ;;
esac
"""


@pytest.fixture
def claude(tmp_path, monkeypatch):
    """A fake claude on a Mac; ``claude.mode(m)`` picks how its sign-in goes."""
    path = tmp_path / "claude"
    path.write_text(FAKE.format(dir=tmp_path))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    (tmp_path / "mode").write_text("wait")
    monkeypatch.delenv(availability.CLOUD_ENV, raising=False)
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)
    monkeypatch.setattr(availability.sys, "platform", "darwin")
    monkeypatch.setattr(availability, "resolve_claude_bin", lambda _name: str(path))
    config = Config()
    monkeypatch.setattr("flowly.config.loader.load_config", lambda: config)
    monkeypatch.setattr(provider_login, "CLI_STOP_GRACE_SECONDS", 0.5)
    provider_login._logins.clear()

    class Claude:
        dir = tmp_path

        @staticmethod
        def mode(value: str) -> None:
            (tmp_path / "mode").write_text(value)

        @staticmethod
        def read(name: str) -> str:
            return (tmp_path / name).read_text().strip()

    yield Claude
    provider_login._logins.clear()


async def _until(login_id: str, *, timeout: float = 5.0) -> dict:
    """Status once the sign-in is no longer pending."""
    deadline = time.monotonic() + timeout
    while True:
        body = provider_login.status(login_id)
        if body["state"] != "pending" or time.monotonic() > deadline:
            return body
        await asyncio.sleep(0.05)


async def _wait_for_file(path, *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not path.exists() and time.monotonic() < deadline:
        await asyncio.sleep(0.02)


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


async def _gone(pid: int, *, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while _alive(pid) and time.monotonic() < deadline:
        await asyncio.sleep(0.05)
    return not _alive(pid)


@pytest.mark.asyncio
async def test_login_runs_claude_auth_login(claude):
    body = await provider_login.start("claude_code")
    await _wait_for_file(claude.dir / "argv")
    assert claude.read("argv") == "auth login --claudeai"
    assert body["state"] == "pending"
    assert body["key"] == "claude_code"
    provider_login.cancel(body["loginId"])


@pytest.mark.asyncio
async def test_login_relays_no_url_or_code(claude):
    body = await provider_login.start("claude_code")
    await _wait_for_file(claude.dir / "argv")
    await asyncio.sleep(0.1)
    for wire in (body, provider_login.status(body["loginId"])):
        assert wire["userCode"] is None
        assert wire["verificationUrl"] is None
        assert "abc" not in repr(wire)
    provider_login.cancel(body["loginId"])


@pytest.mark.asyncio
async def test_login_done_when_claude_signs_in(claude):
    claude.mode("succeed")
    signed_in = []

    async def on_signed_in():
        signed_in.append(True)

    body = await provider_login.start("claude_code", on_signed_in=on_signed_in)
    final = await _until(body["loginId"])
    assert final["state"] == "done"
    assert signed_in == [True]
    # The list reads the new state without starting claude again.
    status = availability.cached_status(str(claude.dir / "claude"))
    assert status is not None and status.logged_in is True


@pytest.mark.asyncio
async def test_login_failed_when_claude_ends_signed_out(claude):
    claude.mode("fail")
    body = await provider_login.start("claude_code")
    final = await _until(body["loginId"])
    assert final["state"] == "failed"


@pytest.mark.asyncio
async def test_login_cancel_ends_claude_and_its_children(claude):
    claude.mode("stubborn")  # ignores the interrupt; its child too
    body = await provider_login.start("claude_code")
    await _wait_for_file(claude.dir / "child")
    pid, child = int(claude.read("pid")), int(claude.read("child"))
    assert provider_login.cancel(body["loginId"])["state"] == "cancelled"
    assert await _gone(pid)
    assert await _gone(child)
    await asyncio.sleep(0.1)
    assert provider_login.status(body["loginId"])["state"] == "cancelled"


@pytest.mark.asyncio
async def test_login_expires_and_ends_claude(claude, monkeypatch):
    monkeypatch.setattr(provider_login, "CLI_LOGIN_TIMEOUT_SECONDS", 0.3)
    body = await provider_login.start("claude_code")
    await _wait_for_file(claude.dir / "pid")
    pid = int(claude.read("pid"))
    final = await _until(body["loginId"])
    assert final["state"] == "expired"
    assert await _gone(pid)


@pytest.mark.asyncio
async def test_a_new_login_cancels_the_waiting_one(claude):
    first = await provider_login.start("claude_code")
    await _wait_for_file(claude.dir / "pid")
    pid = int(claude.read("pid"))
    (claude.dir / "pid").unlink()
    second = await provider_login.start("claude_code")
    assert provider_login.status(first["loginId"])["state"] == "cancelled"
    assert provider_login.status(second["loginId"])["state"] == "pending"
    assert await _gone(pid)
    provider_login.cancel(second["loginId"])


@pytest.mark.asyncio
async def test_login_without_binary_fails_with_not_installed(claude, monkeypatch):
    monkeypatch.setattr(availability, "resolve_claude_bin", lambda _name: None)
    with pytest.raises(provider_login.ProviderLoginError) as refused:
        await provider_login.start("claude_code")
    assert refused.value.code == "NOT_INSTALLED"
    assert refused.value.message == "Claude Code is not installed on this computer."


@pytest.mark.asyncio
async def test_login_refused_on_cloud_computer(claude, monkeypatch):
    monkeypatch.setenv(availability.CLOUD_ENV, "flowly-cloud-x")
    with pytest.raises(provider_login.ProviderLoginError) as refused:
        await provider_login.start("claude_code")
    assert refused.value.code == "LOGIN_UNSUPPORTED"
    assert not (claude.dir / "argv").exists()


@pytest.mark.asyncio
async def test_login_refused_inside_the_sandbox(claude, monkeypatch):
    monkeypatch.setenv("FLOWLY_SANDBOX_WRAPPED", "1")
    with pytest.raises(provider_login.ProviderLoginError) as refused:
        await provider_login.start("claude_code")
    assert refused.value.code == "LOGIN_UNSUPPORTED"
    assert refused.value.message.startswith("Claude Code can't run inside Flowly's sandbox.")
    assert not (claude.dir / "argv").exists()


@pytest.mark.asyncio
async def test_login_not_started_from_the_app_on_linux(claude, monkeypatch):
    monkeypatch.setattr(availability.sys, "platform", "linux")
    with pytest.raises(provider_login.ProviderLoginError) as refused:
        await provider_login.start("claude_code")
    assert refused.value.code == "LOGIN_UNSUPPORTED"
    assert "claude auth login" in refused.value.message
