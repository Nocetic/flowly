"""Global test isolation.

Unit tests must never download model assets, and must never read or write the
real Flowly home. Before anything imports ``flowly`` (pytest loads this file
first), the session gets a home of its own: ``HOME`` and ``FLOWLY_HOME`` point
into a temporary directory, so ``Path.home() / ".flowly"`` (the fallback every
path helper ends at) is that directory too. A test that forgets to isolate
itself then writes there, not into the owner's agents. ``test_test_isolation``
checks this holds.
"""

from __future__ import annotations

import atexit
import os
import shutil
import tempfile

os.environ.setdefault("FLOWLY_SEMANTIC_MODEL_DOWNLOAD", "0")

_SESSION_HOME = tempfile.mkdtemp(prefix="flowly-tests-home-")
os.environ["HOME"] = _SESSION_HOME
os.environ["FLOWLY_HOME"] = os.path.join(_SESSION_HOME, ".flowly")
atexit.register(shutil.rmtree, _SESSION_HOME, True)


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_push_notifications():
    """Each test starts with no pushed or scheduled notification events, and
    no computer reporting its owner present."""
    from flowly.push import notifications, presence

    notifications._reset_for_tests()
    presence._reset_for_tests()
    yield
    notifications._reset_for_tests()
    presence._reset_for_tests()


@pytest.fixture(autouse=True)
def _no_model_left_active(monkeypatch):
    """Token estimates depend on the model the last agent loop of the process
    set; a test that built one on a GPT model would shrink the next one's."""
    from flowly.compaction import estimator

    monkeypatch.setattr(estimator, "_active_model", "")


@pytest.fixture(autouse=True)
def _own_code_session_claims(tmp_path, monkeypatch):
    """Each test has its own computer-wide folder claims: the canonical home is
    shared by the whole test session, and a claim a test left behind would
    hold a folder in the next one."""
    from flowly.code_sessions import claims

    monkeypatch.setattr(claims, "claims_dir", lambda: tmp_path / "code-session-claims")


@pytest.fixture(autouse=True)
def _no_real_codex_model_list(monkeypatch):
    """A Codex turn reads Codex's model list first; a test never starts the
    real Codex for it (one that wants a list replaces ``codex_models``)."""
    from flowly.code_sessions import models

    async def unread(binary, *, timeout_s=models.MODELS_TIMEOUT_S):
        raise models.ModelsUnavailable("unreadable")

    monkeypatch.setattr(models, "codex_models", unread)
    models.forget_models()


@pytest.fixture(autouse=True)
def _no_real_claude_code(monkeypatch):
    """Unit tests never run the person's own ``claude`` program: a test that
    lists providers would otherwise start it on any machine that has Claude
    Code installed. A test that wants Claude Code found patches
    ``flowly.claude_code.availability.resolve_claude_bin`` itself."""
    from flowly.claude_code import availability

    monkeypatch.setattr(availability, "resolve_claude_bin", lambda _name: None)
    availability.forget_status()
    yield
    availability.forget_status()
