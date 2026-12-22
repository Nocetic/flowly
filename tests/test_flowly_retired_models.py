"""Claude Haiku 4.5 is retired on Flowly for Haiku 5.5 (Hakan, 2026-12-02).

4.5 costs $1 / $5 per million tokens, 5.5 $0.10 / $0.50. The Flowly backend
sends every 4.5 request to 5.5 (flowly-app ``lib/plans/retired-models.ts``);
Core moves an agent on Flowly off 4.5 in its config, and its own background
calls ask for 5.5, thinking off as 4.5 answered.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import flowly.integrations.model_catalog as catalog
from flowly.integrations.model_catalog import FlowlyModelPolicy, Model, flowly_retired_replacement
from flowly.providers.base import LLMResponse

HAIKU_45 = "anthropic/claude-haiku-4.5"
HAIKU_55 = "anthropic/claude-haiku-5.5"


def _write_config(home: Path, *, model: str, active: str = "flowly", remembered: dict[str, str] | None = None) -> Path:
    path = home / "config.json"
    defaults: dict[str, Any] = {"model": model}
    if remembered is not None:
        defaults["modelsByProvider"] = remembered
    path.write_text(json.dumps({
        "providers": {
            "active": active,
            "flowly": {"enabled": True, "accountKey": "flw_test"},
            "openrouter": {"apiKey": "sk-or-test"},
        },
        "agents": {"defaults": defaults},
    }), encoding="utf-8")
    return path


def _defaults(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))["agents"]["defaults"]


def _catalog(monkeypatch, listed: list[str], *, plan: str = "starter", default: str = HAIKU_55) -> None:
    monkeypatch.setattr(catalog, "_CACHE", {"flowly": [Model(id=m, name=m) for m in listed]})
    monkeypatch.setattr(catalog, "_FLOWLY_POLICY", FlowlyModelPolicy(plan=plan, default_model=default))


def test_every_spelling_of_haiku_4_5_goes_to_5_5() -> None:
    for spelling in (
        "anthropic/claude-haiku-4.5",
        "anthropic/claude-haiku-4-5",
        "openrouter/anthropic/claude-haiku-4.5",
        "claude-haiku-4-5",
        "claude-haiku-4-5-20251001",
        " Anthropic/Claude-Haiku-4.5 ",
    ):
        assert flowly_retired_replacement(spelling) == HAIKU_55, spelling


def test_other_models_are_not_retired() -> None:
    for model in (HAIKU_55, "anthropic/claude-sonnet-4.5", "claude-sonnet-4-20250514", "deepseek/deepseek-v4-flash", ""):
        assert flowly_retired_replacement(model) is None, model


def test_opus_and_sonnet_5_5_go_to_5_6(tmp_path: Path, monkeypatch) -> None:
    """Same prices, newer models (Hakan, 2026-12-22)."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    for family in ("opus", "sonnet"):
        new = f"anthropic/claude-{family}-5.6"
        for spelling in (f"anthropic/claude-{family}-5.5", f"anthropic/claude-{family}-5-5"):
            path = _write_config(tmp_path, model=spelling)
            _catalog(monkeypatch, [HAIKU_55, new], plan="business")
            assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) == new, spelling
            assert _defaults(path)["model"] == new
        assert flowly_retired_replacement(new) is None


def test_gpt_6_1_sol_and_hy3_move_on() -> None:
    assert flowly_retired_replacement("openai/gpt-6.1-sol") == "openai/gpt-6.2-sol"
    assert flowly_retired_replacement("tencent/hy3") == "tencent/hy4-flash"
    assert flowly_retired_replacement("openai/gpt-6.2-sol") is None
    assert flowly_retired_replacement("tencent/hy4-flash") is None


def test_a_default_nobody_chose_is_still_one_after_a_retirement(tmp_path: Path, monkeypatch) -> None:
    """Moved to the replacement, it goes on following the plan's default."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    path = _write_config(tmp_path, model=HAIKU_45)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["agents"]["defaults"]["autoModel"] = HAIKU_45
    path.write_text(json.dumps(raw), encoding="utf-8")
    _catalog(monkeypatch, [HAIKU_55, "x/free"], plan="free", default="x/free")

    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) == HAIKU_55
    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) == "x/free"


def test_an_agent_on_flowly_leaves_4_5_even_when_the_person_chose_it(tmp_path: Path, monkeypatch) -> None:
    """A chosen model is otherwise never rewritten; a retired one is no longer
    served, so the picker would show a model the agent does not run."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    path = _write_config(tmp_path, model="anthropic/claude-haiku-4-5")
    _catalog(monkeypatch, [HAIKU_55, "deepseek/deepseek-v4-flash"])

    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) == HAIKU_55
    assert _defaults(path)["model"] == HAIKU_55
    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) is None


def test_the_model_remembered_for_flowly_moves_too(tmp_path: Path, monkeypatch) -> None:
    """Otherwise switching back to Flowly would bring 4.5 back."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    path = _write_config(tmp_path, model=HAIKU_45, remembered={"flowly": HAIKU_45, "openrouter": HAIKU_45})
    _catalog(monkeypatch, [HAIKU_55])

    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) == HAIKU_55
    memory = _defaults(path)["modelsByProvider"]
    assert memory["flowly"] == HAIKU_55
    assert memory["openrouter"] == HAIKU_45  # the person's own key: still served there


def test_an_agent_on_its_own_key_keeps_4_5(tmp_path: Path, monkeypatch) -> None:
    """On OpenRouter with the person's key, 4.5 is still served and theirs to pay."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    path = _write_config(tmp_path, model=HAIKU_45, active="openrouter", remembered={"flowly": HAIKU_45})
    _catalog(monkeypatch, [HAIKU_55])

    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) is None
    assert _defaults(path)["model"] == HAIKU_45
    assert _defaults(path)["modelsByProvider"] == {"flowly": HAIKU_45}


def test_a_backend_from_before_the_retirement_keeps_4_5_where_5_5_is_not_offered(tmp_path: Path, monkeypatch) -> None:
    """Free on a backend not yet updated: 4.5 is its default and 5.5 is
    refused. Moving would send the next message to a 403, and the plan default
    would move it back on the next start."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    path = _write_config(tmp_path, model=HAIKU_45)
    _catalog(monkeypatch, [HAIKU_45, "deepseek/deepseek-v4-flash"], plan="free", default=HAIKU_45)

    for _ in range(2):
        assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) is None
        assert _defaults(path)["model"] == HAIKU_45


def test_offline_nothing_moves(tmp_path: Path, monkeypatch) -> None:
    """No catalog: the backend still serves 4.5's requests as 5.5."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    path = _write_config(tmp_path, model=HAIKU_45)
    _catalog(monkeypatch, [])

    assert asyncio.run(catalog.reconcile_flowly_model(force_refresh=False)) is None
    assert _defaults(path)["model"] == HAIKU_45


class _RecordingProvider:
    def __init__(self, content: str) -> None:
        self.content = content
        self.calls: list[dict[str, Any]] = []

    async def chat(self, **kwargs: Any) -> LLMResponse:
        self.calls.append(kwargs)
        return LLMResponse(content=self.content)


def test_the_plan_validator_asks_haiku_5_5_without_thinking() -> None:
    """4.5 did not think; 5.5 does by default and would spend the validator's
    400 tokens and 12 seconds on it."""
    from flowly.agent.planner.models import Step
    from flowly.agent.planner.validator import validate_step

    provider = _RecordingProvider('{"matches": true, "reasoning": "ok"}')
    step = Step(id=1, content="Open settings", activeForm="Opening settings", successCriteria="Settings page shows")
    asyncio.run(validate_step(step, "screenshot shows the Settings page", provider))

    assert len(provider.calls) == 1
    assert provider.calls[0]["model"] == HAIKU_55
    assert provider.calls[0]["reasoning"] is False


def test_the_browsers_semantic_find_asks_haiku_5_5_without_thinking() -> None:
    from flowly.agent.tools.browser_tab import BrowserTabTool

    class _Gateway:
        async def send_browser_tool_request(self, _request_id: str, action: str, _params: dict) -> dict:
            assert action == "read_page"
            return {"elements": "ref_1 button \"Yayınla\"", "url": "https://x.example", "title": "X"}

    provider = _RecordingProvider('{"matches": [{"ref": "ref_1", "reason": "publish"}]}')
    tool = BrowserTabTool(gateway_server=_Gateway(), provider=provider)
    asyncio.run(tool._semantic_find({"query": "the Post button"}))

    assert len(provider.calls) == 1
    assert provider.calls[0]["model"] == HAIKU_55
    assert provider.calls[0]["reasoning"] is False


def test_no_flowly_default_names_a_retired_model() -> None:
    from flowly.agent.planner.validator import VALIDATOR_MODEL
    from flowly.agent.tools.browser_tab import BrowserTabTool
    from flowly.config.schema import Config
    from flowly.integrations.active_provider import DEFAULT_MODELS

    for model in (VALIDATOR_MODEL, BrowserTabTool.SEMANTIC_FIND_MODEL, Config().agents.defaults.model, DEFAULT_MODELS["flowly"]):
        assert flowly_retired_replacement(model) is None, model
