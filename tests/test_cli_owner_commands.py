"""Commands an owner types that once stopped on a name nothing defined.

`flowly persona set` saved the persona and then failed; `flowly channels login`
failed before it could show the WhatsApp code; setup reported an error right
after it had connected Google Workspace.
"""
from __future__ import annotations

import ast
import importlib
import shutil
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import typer
from typer.testing import CliRunner

import flowly.cli
from flowly.cli import channels_cmd, persona_cmd, service_cmd


@pytest.fixture
def persona_config(tmp_path, monkeypatch):
    (tmp_path / "personas").mkdir()
    (tmp_path / "personas" / "pirate.md").write_text("Arr.")
    config = SimpleNamespace(
        workspace_path=tmp_path, gateway=SimpleNamespace(port=1),
        agents=SimpleNamespace(defaults=SimpleNamespace(persona="default")),
    )
    monkeypatch.setattr("flowly.config.loader.load_config", lambda *a, **k: config)
    monkeypatch.setattr("flowly.config.loader.save_config", lambda *a, **k: None)
    return config


@pytest.mark.parametrize("running", [True, False])
def test_setting_a_persona_restarts_only_a_running_gateway(persona_config, monkeypatch, running):
    restarted = []
    monkeypatch.setattr(service_cmd, "_service_health", lambda port: (running, ""))
    monkeypatch.setattr(service_cmd, "service_restart", lambda label: restarted.append(label))
    result = CliRunner().invoke(persona_cmd.persona_app, ["set", "pirate"])
    assert result.exit_code == 0, result.exception
    assert persona_config.agents.defaults.persona == "pirate"
    assert restarted == ([service_cmd.DEFAULT_SERVICE_LABEL] if running else [])


@pytest.fixture
def whatsapp(tmp_path, monkeypatch):
    """An installed package, its bridge beside it, and a home without one."""
    package, home, ran = tmp_path / "site" / "flowly", tmp_path / "home", []
    (package / "cli").mkdir(parents=True)
    (package / "bridge").mkdir()
    (package / "bridge" / "package.json").write_text("{}")
    monkeypatch.setattr(channels_cmd, "__file__", str(package / "cli" / "channels_cmd.py"))
    monkeypatch.setattr("flowly.profile.get_flowly_home", lambda: home)
    monkeypatch.setattr(shutil, "which", lambda name: f"/node/{name}")
    monkeypatch.setattr("platform.system", lambda: "Linux")
    monkeypatch.setattr(subprocess, "run", lambda args, **kw: ran.append((args, Path(kw["cwd"]))))
    return SimpleNamespace(home=home, ran=ran)


def test_linking_whatsapp_builds_the_packaged_bridge_and_starts_it(whatsapp):
    channels_cmd.channels_login()
    bridge = whatsapp.home / "bridge"
    assert whatsapp.ran == [(["/node/npm", *args], bridge) for args in (["install"], ["run", "build"], ["start"])]


def test_linking_whatsapp_without_node_says_so(whatsapp, monkeypatch):
    built = whatsapp.home / "bridge" / "dist"
    built.mkdir(parents=True)
    (built / "index.js").write_text("")
    monkeypatch.setattr(shutil, "which", lambda name: None)
    with pytest.raises(typer.Exit) as stopped:
        channels_cmd.channels_login()
    assert stopped.value.exit_code == 1 and whatsapp.ran == []


def test_what_the_commands_import_from_each_other_exists():
    """These imports sit inside functions, so only the owner who runs one would find out."""
    missing = []
    for path in sorted(Path(flowly.cli.__file__).parent.glob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("flowly.cli."):
                module = importlib.import_module(node.module)
                missing += [f"{path.name}:{node.lineno} {node.module}.{name.name}"
                            for name in node.names if not hasattr(module, name.name)]
    assert missing == []
