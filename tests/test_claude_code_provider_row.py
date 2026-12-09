"""Claude Code as a provider: its row in the list, when it can be used, and
where an agent on it sends Flowly's own background work."""

from __future__ import annotations

import asyncio
import json

import pytest

import flowly.profile as profiles
from flowly.channels import feature_rpc
from flowly.claude_code import availability
from flowly.claude_code.cli import ClaudeAuthStatus
from flowly.config.schema import Config
from flowly.integrations import model_catalog as catalog
from flowly.integrations.active_provider import (
    _build_for,
    model_fits_provider,
    resolve_active_provider,
    set_active_provider,
)
from flowly.providers.anthropic_provider import AnthropicProvider
from flowly.providers.base import LLMProvider, LLMResponse
from flowly.providers.claude_code_provider import NO_BACKGROUND_REPLY, ClaudeCodeProvider
from flowly.providers.factory import build_provider

SIGNED_IN = ClaudeAuthStatus(logged_in=True, auth_method="claude.ai", subscription_type="max")
SIGNED_OUT = ClaudeAuthStatus(logged_in=False, auth_method="none", subscription_type="")


@pytest.fixture
def claude(monkeypatch):
    """Claude Code installed at a fixed path, on a Mac, not a cloud computer.
    ``claude.status`` is what ``claude auth status`` answers; ``claude.reads``
    counts how often it was asked."""

    class Claude:
        status: ClaudeAuthStatus | None = SIGNED_IN
        installed = True
        reads = 0

    async def fake_auth_status(_bin, **_kw):
        Claude.reads += 1
        return Claude.status

    monkeypatch.delenv(availability.CLOUD_ENV, raising=False)
    monkeypatch.delenv("FLOWLY_SANDBOX_WRAPPED", raising=False)
    monkeypatch.setattr(availability.sys, "platform", "darwin")
    monkeypatch.setattr(
        availability, "resolve_claude_bin",
        lambda _name: "/opt/claude/bin/claude" if Claude.installed else None,
    )
    monkeypatch.setattr(availability, "auth_status", fake_auth_status)
    return Claude


@pytest.fixture
def cfg(monkeypatch):
    config = Config()
    monkeypatch.setattr("flowly.config.loader.load_config", lambda: config)
    return config


def _row(key: str = "claude_code") -> dict:
    result = asyncio.run(feature_rpc.provider_list_rpc())
    return {row["key"]: row for row in result["providers"]}[key]


# ── the row ───────────────────────────────────────────────────────────────


def test_row_is_subscription_with_cli_login_on_mac(claude, cfg):
    row = _row()
    assert row["kind"] == "subscription"
    assert row["login"] == "cli"
    assert row["hasKey"] is True
    assert row["installed"] is True
    assert row["keyable"] is False
    assert row["name"] == "Claude Code (your Claude plan)"


def test_signed_out_row_offers_sign_in(claude, cfg):
    claude.status = SIGNED_OUT
    row = _row()
    assert row["hasKey"] is False
    assert row["login"] == "cli"
    assert row["installed"] is True


def test_unreadable_status_reads_as_signed_out(claude, cfg):
    claude.status = None
    assert _row()["hasKey"] is False


def test_row_reports_not_installed(claude, cfg):
    claude.installed = False
    row = _row()
    assert row["installed"] is False
    assert row["hasKey"] is False
    assert claude.reads == 0


def test_row_unavailable_on_cloud_computer(claude, cfg, monkeypatch):
    monkeypatch.setenv(availability.CLOUD_ENV, "flowly-cloud-x")
    row = _row()
    assert row["login"] is None
    assert row["hasKey"] is False
    assert row["installed"] is False
    assert claude.reads == 0


def test_row_has_no_app_sign_in_on_linux(claude, cfg, monkeypatch):
    monkeypatch.setattr(availability.sys, "platform", "linux")
    row = _row()
    assert row["login"] is None
    assert row["hasKey"] is True  # signed in over the owner's own shell
    assert row["shared"] is True  # Claude Code's sign-in is the computer's


def test_row_inside_the_sandbox_offers_no_sign_in(claude, cfg, monkeypatch):
    # Inside Flowly's sandbox Claude Code cannot read its sign-in (it would
    # answer "signed out") and a sign-in started there could not save one.
    monkeypatch.setenv("FLOWLY_SANDBOX_WRAPPED", "1")
    row = _row()
    assert row["login"] is None and row["hasKey"] is False and row["installed"] is True
    assert claude.reads == 0


def test_only_the_claude_code_row_carries_installed(claude, cfg):
    result = asyncio.run(feature_rpc.provider_list_rpc())
    carrying = [row["key"] for row in result["providers"] if "installed" in row]
    assert carrying == ["claude_code"]


def test_list_reads_status_once_within_its_age(claude, cfg):
    _row()
    _row()
    assert claude.reads == 1
    availability.forget_status()
    _row()
    assert claude.reads == 2


def test_sync_list_never_starts_claude(claude, cfg):
    """``provider_list`` runs on the event loop: it only reads the kept state."""
    feature_rpc.provider_list()
    assert claude.reads == 0


# ── when it can be used ───────────────────────────────────────────────────


def test_usable_when_installed(claude, cfg):
    active = _build_for(cfg, "claude_code")
    assert active is not None
    assert active.key == "claude_code"
    assert active.api_key == ""


def test_factory_refuses_on_cloud_computer(claude, cfg, monkeypatch):
    monkeypatch.setenv(availability.CLOUD_ENV, "flowly-cloud-x")
    assert _build_for(cfg, "claude_code") is None


def test_unusable_when_switched_off_or_missing(claude, cfg):
    cfg.providers.claude_code.enabled = False
    assert _build_for(cfg, "claude_code") is None
    cfg.providers.claude_code.enabled = True
    claude.installed = False
    assert _build_for(cfg, "claude_code") is None


def test_never_auto_selected(claude, cfg):
    assert resolve_active_provider(cfg) is None
    cfg.providers.active = "claude_code"
    resolved = resolve_active_provider(cfg)
    assert resolved is not None and resolved.key == "claude_code"


def test_model_fit():
    for model in ("default", "fable", "opus", "sonnet", "haiku", "claude-opus-5-5"):
        assert model_fits_provider(model, "claude_code"), model
    for model in ("anthropic/claude-haiku-5.5", "gpt-5.6-sol", ""):
        assert not model_fits_provider(model, "claude_code"), model


def test_catalog_lists_aliases_with_efforts():
    models = asyncio.run(catalog.fetch_models("claude_code", force_refresh=True))
    assert [m.id for m in models] == ["default", "fable", "opus", "sonnet", "haiku"]
    assert all(m.efforts == ["low", "medium", "high", "xhigh", "max"] for m in models)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A main agent on Flowly's Haiku, with an Anthropic key saved."""
    default = tmp_path / ".flowly"
    monkeypatch.setattr(profiles, "_DEFAULT_HOME", default)
    monkeypatch.setattr(profiles, "_PROFILES_ROOT", default / "profiles")
    monkeypatch.setenv("FLOWLY_HOME", str(default))
    default.mkdir(parents=True)
    (default / "workspace").mkdir()
    (default / "config.json").write_text(json.dumps({
        "agents": {"defaults": {"model": "anthropic/claude-haiku-5.5"}},
        "providers": {"anthropic": {"apiKey": "sk-ant-test"}},
    }))
    return default


def test_switching_to_claude_code_takes_its_default_model(claude, home):
    assert set_active_provider("claude_code") == "default"
    raw = json.loads((home / "config.json").read_text())
    assert raw["providers"]["active"] == "claude_code"
    assert raw["agents"]["defaults"]["model"] == "default"


# ── background work ───────────────────────────────────────────────────────


def test_background_work_goes_to_the_cascade_on_the_model_chosen_there(claude, cfg):
    cfg.providers.active = "claude_code"
    cfg.providers.anthropic.api_key = "sk-ant-test"
    cfg.agents.defaults.models_by_provider = {"anthropic": "claude-sonnet-5-5"}
    provider = build_provider(resolve_active_provider(cfg), default_model="sonnet", config=cfg)
    assert isinstance(provider, ClaudeCodeProvider)
    assert provider.claude_bin == "/opt/claude/bin/claude"
    assert isinstance(provider.background, AnthropicProvider)
    assert provider.background.default_model == "claude-sonnet-5-5"


def test_background_falls_back_to_the_curated_default(claude, cfg):
    cfg.providers.active = "claude_code"
    cfg.providers.anthropic.api_key = "sk-ant-test"
    provider = build_provider(resolve_active_provider(cfg), default_model="sonnet", config=cfg)
    assert provider.background.default_model == "claude-haiku-4-5"


class _Recording(LLMProvider):
    def __init__(self):
        super().__init__()
        self.calls: list[dict] = []

    async def chat(self, messages, tools=None, model=None, max_tokens=4096, temperature=0.7,
                   timeout=None, purpose=None, reasoning=None):
        self.calls.append({"model": model, "purpose": purpose, "max_tokens": max_tokens})
        return LLMResponse(content="A title")

    def get_default_model(self) -> str:
        return "bg-model"


def test_background_call_never_carries_the_claude_code_model():
    background = _Recording()
    provider = ClaudeCodeProvider(config=Config().providers.claude_code, claude_bin="claude",
                                  background=background)
    reply = asyncio.run(provider.chat([{"role": "user", "content": "hi"}], model="sonnet",
                                      max_tokens=64, purpose="title"))
    assert reply.content == "A title"
    assert background.calls == [{"model": None, "purpose": "title", "max_tokens": 64}]


def test_no_background_provider_answers_with_an_error_reply():
    provider = ClaudeCodeProvider(config=Config().providers.claude_code, claude_bin="claude")
    reply = asyncio.run(provider.chat([{"role": "user", "content": "hi"}]))
    assert reply.finish_reason == "error"
    assert reply.content == NO_BACKGROUND_REPLY
    assert reply.content.startswith("Error calling LLM:")

    async def streamed():
        return [part async for part in provider.chat_stream([{"role": "user", "content": "hi"}])]

    parts = asyncio.run(streamed())
    assert [p.finish_reason for p in parts] == ["error"]


def test_default_model_is_claude_codes_choice():
    cc = Config().providers.claude_code
    assert ClaudeCodeProvider(config=cc, claude_bin="claude").get_default_model() == "default"
    cc.model = "opus"
    assert ClaudeCodeProvider(config=cc, claude_bin="claude").get_default_model() == "opus"


# ── the setup card ────────────────────────────────────────────────────────


def test_card_takes_no_key_and_probes_sign_in(claude):
    from flowly.integrations.probes import probe_claude_code
    from flowly.integrations.registry import get_card

    card = get_card("claude_code")
    assert card is not None and card.category == "provider"
    assert all(field.key != "api_key" for field in card.fields)
    assert asyncio.run(probe_claude_code({"enabled": True})).status == "ok"
    claude.status = SIGNED_OUT
    result = asyncio.run(probe_claude_code({"enabled": True}))
    assert result.status == "not_configured"
    claude.installed = False
    assert asyncio.run(probe_claude_code({"enabled": True})).detail == "install Claude Code first"
