"""Tests for the MCP catalog + install (Faz 3b, M2/M3)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from flowly.cli.mcp_cmd import mcp_app
from flowly.config.loader import save_config
from flowly.config.schema import Config
from flowly.mcp.catalog import load_catalog, build_server_config, get_entry


# ── manifest parsing ────────────────────────────────────────────────


def test_all_shipped_manifests_parse():
    cat = load_catalog()
    # The curated set we ship — all must parse cleanly.
    assert {"context7", "fetch", "time", "filesystem", "github",
            "linear", "playwright", "notion", "notion-cloud", "canva", "higgsfield",
            "sculta"} <= set(cat)


def test_entry_fields():
    e = get_entry("context7")
    assert e is not None
    assert e.auth_type == "none"
    assert e.transport_type == "stdio"
    assert e.transport["command"] == "npx"


def test_build_config_stdio_no_auth():
    cfg = build_server_config(get_entry("context7"))
    assert cfg["command"] == "npx"
    assert "env" not in cfg  # no auth → no env block


def test_build_config_api_key_adds_env_reference():
    cfg = build_server_config(get_entry("github"))
    # Secret referenced via ${VAR}, never inlined.
    assert cfg["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"] == "${GITHUB_PERSONAL_ACCESS_TOKEN}"


def test_build_config_interpolated_arg_not_duplicated_in_env():
    # filesystem puts ${MCP_FILESYSTEM_ROOT} in args → must NOT also appear in env.
    cfg = build_server_config(get_entry("filesystem"))
    assert any("${MCP_FILESYSTEM_ROOT}" in str(a) for a in cfg["args"])
    assert "env" not in cfg or "MCP_FILESYSTEM_ROOT" not in cfg.get("env", {})


def test_build_config_http_oauth():
    cfg = build_server_config(get_entry("linear"))
    assert cfg["url"] == "https://mcp.linear.app/mcp"
    assert cfg["auth"] == "oauth"


@pytest.mark.parametrize("name,url", [
    ("higgsfield", "https://mcp.higgsfield.ai/mcp"),
    ("canva", "https://mcp.canva.com/mcp"),
    ("notion-cloud", "https://mcp.notion.com/mcp"),
])
def test_consumer_catalog_uses_official_oauth_endpoints(name, url):
    entry = get_entry(name)
    assert entry.auth_type == "oauth"
    assert entry.transport_type == "http"
    assert entry.source.startswith("https://")
    assert entry.env == []
    assert build_server_config(entry) == {"enabled": True, "url": url, "auth": "oauth"}


def test_notion_api_key_entry_is_not_silently_migrated():
    entry = get_entry("notion")
    assert entry.transport_type == "stdio"
    assert entry.auth_type == "api_key"
    assert build_server_config(entry)["env"]["NOTION_API_KEY"] == "${NOTION_API_KEY}"


def test_higgsfield_catalog_explains_credit_usage():
    entry = get_entry("higgsfield")
    assert "credits" in entry.description
    assert "Unlimited" in entry.description


def test_sculta_runs_a_pinned_package_as_its_own_process():
    entry = get_entry("sculta")
    assert entry is not None
    assert entry.auth_type == "none"
    assert entry.env == []
    cfg = build_server_config(entry)
    assert cfg["command"] == "npx"
    # A floating version would run whatever npm serves next on every start;
    # each bump is reviewed first.
    assert "sculta-3d@0.4.6" in cfg["args"]
    assert cfg["args"][-1] == "sculta-mcp"
    assert "env" not in cfg
    # GPL-3.0: fetched and run beside Flowly, never bundled into it.
    assert "GPL-3.0" in entry.post_install


# ── display: how the apps show an entry ─────────────────────────────


def test_featured_entries_carry_their_own_display_in_every_app_language():
    # The apps render what Core sends, so a new catalog entry needs no app release.
    featured = sorted(
        (e for e in load_catalog().values() if e.display and e.display["group"] == "featured"),
        key=lambda e: e.display["order"],
    )
    assert [e.name for e in featured] == ["higgsfield", "canva", "notion-cloud", "linear", "sculta"]
    for entry in featured:
        assert entry.display["title"]
        assert entry.display["icon"]
        assert set(entry.display["description"]) == {"en", "tr", "es"}
    sculta = get_entry("sculta").display
    assert sculta["title"] == "Sculta"
    assert sculta["description"]["tr"] == "3B yazıcıda basılacak parçalar tasarla."
    # A paid service says so in every language.
    assert all("Higgsfield" in text for text in get_entry("higgsfield").display["description"].values())


def test_an_entry_without_display_still_lists():
    assert get_entry("context7").display is None


def test_a_broken_display_keeps_only_its_valid_parts(tmp_path, caplog):
    from flowly.mcp.catalog import _parse_manifest

    manifest = tmp_path / "manifest.yaml"
    manifest.write_text(
        "manifest_version: 1\nname: demo\ndescription: d\ntransport: {type: stdio, command: demo}\n"
        "display:\n  title: Demo\n  group: everywhere\n  order: first\n  icon: '../../etc'\n"
        "  description: {en: Make things., tr: '', xx_bad: nope, es: 42}\n",
        encoding="utf-8",
    )
    entry = _parse_manifest(manifest)
    assert entry is not None
    assert entry.display == {"title": "Demo", "group": "technical", "order": 1000, "description": {"en": "Make things."}}


def test_a_display_without_an_english_description_or_title_is_dropped(tmp_path):
    from flowly.mcp.catalog import _parse_manifest

    for body in ("display: {title: Demo, description: {tr: Bir şey yap.}}\n", "display: {description: {en: Make.}}\n", "display: nope\n"):
        manifest = tmp_path / "manifest.yaml"
        manifest.write_text(
            "manifest_version: 1\nname: demo\ndescription: d\ntransport: {type: stdio, command: demo}\n" + body,
            encoding="utf-8",
        )
        assert _parse_manifest(manifest).display is None, body


_DISPLAY_VECTORS = json.loads((Path(__file__).parent / "fixtures" / "catalog_display_vectors.json").read_text(encoding="utf-8"))["vectors"]


@pytest.mark.parametrize("vector", _DISPLAY_VECTORS, ids=[vector["name"] for vector in _DISPLAY_VECTORS])
def test_display_follows_the_vectors_every_app_shares(vector):
    """Desktop, iOS and Android keep byte-equal copies of these vectors and must agree with Core."""
    from flowly.mcp.catalog import _parse_display

    display = _parse_display(vector["input"], Path("vectors.json"))
    if display is not None:
        display = {"icon": None, **display}
        assert type(display["order"]) is int
    assert display == vector["expected"]


# ── install ─────────────────────────────────────────────────────────


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch) -> Path:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path))
    save_config(Config())
    return tmp_path


def _config_json(home: Path) -> dict:
    return json.loads((home / "config.json").read_text())


def test_install_no_auth_no_probe(isolated_home: Path):
    runner = CliRunner()
    result = runner.invoke(mcp_app, ["install", "context7", "--no-probe"])
    assert result.exit_code == 0, result.stdout
    entry = _config_json(isolated_home)["mcpServers"]["context7"]
    assert entry["command"] == "npx"
    assert entry["enabled"] is True


def test_install_api_key_writes_env_and_config(isolated_home: Path):
    runner = CliRunner()
    # Provide the token at the prompt.
    result = runner.invoke(
        mcp_app, ["install", "github", "--no-probe"], input="ghp_testtoken123\n",
    )
    assert result.exit_code == 0, result.stdout
    # Config references the env var, not the raw token.
    entry = _config_json(isolated_home)["mcpServers"]["github"]
    assert entry["env"]["GITHUB_PERSONAL_ACCESS_TOKEN"] == "${GITHUB_PERSONAL_ACCESS_TOKEN}"
    # Secret landed in .env, NOT config.json.
    env_text = (isolated_home / ".env").read_text()
    assert "ghp_testtoken123" in env_text
    assert "ghp_testtoken123" not in (isolated_home / "config.json").read_text()


def test_install_oauth_entry_skips_probe(isolated_home: Path):
    runner = CliRunner()
    result = runner.invoke(mcp_app, ["install", "linear"])
    assert result.exit_code == 0, result.stdout
    entry = _config_json(isolated_home)["mcpServers"]["linear"]
    assert entry["auth"] == "oauth"
    assert "login linear" in result.stdout


def test_install_unknown_entry_fails(isolated_home: Path):
    runner = CliRunner()
    result = runner.invoke(mcp_app, ["install", "nope", "--no-probe"])
    assert result.exit_code != 0


def test_catalog_command_lists(isolated_home: Path):
    runner = CliRunner()
    result = runner.invoke(mcp_app, ["catalog"])
    assert result.exit_code == 0
    assert "context7" in result.stdout
    assert "linear" in result.stdout


def test_env_save_value_roundtrip(isolated_home: Path, monkeypatch):
    from flowly.mcp.env_loader import save_env_value
    import os
    monkeypatch.delenv("MY_TEST_KEY", raising=False)
    save_env_value("MY_TEST_KEY", "secret-val")
    assert os.environ["MY_TEST_KEY"] == "secret-val"
    assert "MY_TEST_KEY=secret-val" in (isolated_home / ".env").read_text()
    import stat
    mode = stat.S_IMODE((isolated_home / ".env").stat().st_mode)
    assert mode == 0o600
    # Update in place (no duplicate line).
    save_env_value("MY_TEST_KEY", "new-val")
    assert (isolated_home / ".env").read_text().count("MY_TEST_KEY=") == 1
