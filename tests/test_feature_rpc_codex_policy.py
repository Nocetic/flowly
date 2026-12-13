"""The Codex half of an agent's access preset on the shared ``feature_rpc`` surface.

Codex runs as a code session now, with its own permission setting; the stored
approval policy and sandbox only let Desktop, iOS and Android read back which
access preset an agent is on. Setting them never restarts the agent.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from flowly.channels import feature_rpc


@pytest.fixture(autouse=True)
def isolated_home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    return tmp_path


def _dispatch(method: str, params: dict | None = None):
    return asyncio.run(feature_rpc.dispatch(method, params or {}))


def test_codex_policy_is_in_the_shared_surface():
    assert "codex.policy.get" in feature_rpc.FEATURE_METHODS
    assert "codex.policy.set" in feature_rpc.FEATURE_METHODS


def test_policy_get_returns_defaults():
    result, restart = _dispatch("codex.policy.get")
    assert restart is False
    # Schema defaults.
    assert result["approvalPolicy"] == "on-request"
    assert result["sandbox"] == "workspace-write"
    assert result["enabled"] is False


def test_policy_set_persists_and_never_restarts():
    # A restart would stop every code session running on the agent, for a
    # value nothing running reads.
    result, restart = _dispatch(
        "codex.policy.set", {"approvalPolicy": "never", "sandbox": "read-only"}
    )
    assert result == {"ok": True, "willRestart": False}
    assert restart is False
    got, _ = _dispatch("codex.policy.get")
    assert got["approvalPolicy"] == "never"
    assert got["sandbox"] == "read-only"


def test_every_access_preset_reads_back_the_same():
    # Desktop / iOS / Android presets (Ask, Auto, YOLO): what is set is what is read.
    for approval, sandbox in (("on-request", "workspace-write"), ("auto-review", "workspace-write"),
                              ("never", "full-access")):
        _dispatch("codex.policy.set", {"approvalPolicy": approval, "sandbox": sandbox})
        got, _ = _dispatch("codex.policy.get")
        assert (got["approvalPolicy"], got["sandbox"]) == (approval, sandbox)


def test_policy_set_rejects_invalid_approval():
    with pytest.raises(feature_rpc.FeatureRpcError) as exc:
        _dispatch("codex.policy.set", {"approvalPolicy": "yolo"})
    assert exc.value.code == "INVALID"


def test_policy_set_rejects_invalid_sandbox():
    with pytest.raises(feature_rpc.FeatureRpcError) as exc:
        _dispatch("codex.policy.set", {"sandbox": "root"})
    assert exc.value.code == "INVALID"


def test_policy_set_rejects_empty():
    with pytest.raises(feature_rpc.FeatureRpcError) as exc:
        _dispatch("codex.policy.set", {})
    assert exc.value.code == "INVALID"


def test_policy_set_partial_leaves_other_field():
    _dispatch("codex.policy.set", {"approvalPolicy": "never", "sandbox": "read-only"})
    _dispatch("codex.policy.set", {"sandbox": "full-access"})
    got, _ = _dispatch("codex.policy.get")
    assert got["approvalPolicy"] == "never"  # untouched
    assert got["sandbox"] == "full-access"
