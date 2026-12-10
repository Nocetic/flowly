"""MCP catalog — curated, version-pinned servers shipped in-repo (Faz 3, M2/M3).

Each entry lives at ``flowly/mcp_catalog/<name>/manifest.yaml``. Users discover
them with ``flowly mcp catalog``, install with ``flowly mcp install <name>``,
or browse interactively with ``flowly mcp picker``.

Install flow: resolve manifest → prompt for any declared env vars → write
secrets to ``$FLOWLY_HOME/.env`` (the Faz 1 loader reads them) → write the
``mcpServers`` entry to config.json → (caller probes + enables).

Manifest schema (v1):
    manifest_version: 1
    name: <str>
    description: <str>
    source: <url>
    transport: {type: stdio, command, args} | {type: http, url}
    auth: {type: none|api_key|oauth, env: [{name, prompt, secret, default}]}
    post_install: <str>
    display:                      # optional: how the apps show the entry
      title: <str>                # required when display is present, <= 60
      group: featured|technical   # default technical
      order: <int>                # 0..100000, default 1000, lower first
      icon: <phosphor-name>       # kebab-case, <= 40; each app maps known names
      description: {en: <str>, tr: <str>, es: <str>}   # en required, <= 240 each

The apps render ``display`` as sent, so adding or rewording an entry needs
no app release. A display that breaks these rules keeps only its valid
parts, and is dropped entirely without a title or an English description.
Texts collapse whitespace runs (``str.isspace``) to one space and are
measured in code points; ``order`` takes any integral number. Desktop, iOS
and Android apply the same rules to what they receive, checked by the
shared vectors in ``tests/mcp/fixtures/catalog_display_vectors.json``.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml


logger = logging.getLogger(__name__)

MANIFEST_VERSION = 1


@dataclass
class EnvVarSpec:
    name: str
    prompt: str
    secret: bool = True
    default: str = ""


@dataclass
class CatalogEntry:
    name: str
    description: str
    source: str
    transport: dict[str, Any]
    auth_type: str  # none | api_key | oauth
    env: list[EnvVarSpec] = field(default_factory=list)
    post_install: str = ""
    display: dict[str, Any] | None = None

    @property
    def transport_type(self) -> str:
        return str(self.transport.get("type", "stdio"))

    def transport_summary(self) -> str:
        if self.transport_type == "http":
            return f"http: {self.transport.get('url', '?')}"
        cmd = self.transport.get("command", "?")
        args = " ".join(str(a) for a in (self.transport.get("args") or [])[:3])
        return f"stdio: {cmd} {args}".strip()


def _catalog_dir() -> Path:
    # Ships as package data next to the flowly package.
    return Path(__file__).resolve().parent.parent / "mcp_catalog"


_DISPLAY_GROUPS = {"featured", "technical"}
_ICON = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
_LANGUAGE = re.compile(r"[a-z]{2}")


def _bounded_text(value: Any, limit: int) -> str | None:
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    return text if 0 < len(text) <= limit else None


def _parse_display(raw: Any, path: Path) -> dict[str, Any] | None:
    """The validated ``display`` block, or None. Never fails the manifest."""
    if raw is None:
        return None
    if not isinstance(raw, dict):
        logger.warning("MCP catalog: %s display is not a mapping; ignored", path)
        return None
    title = _bounded_text(raw.get("title"), 60)
    descriptions = raw.get("description") if isinstance(raw.get("description"), dict) else {}
    description = {
        lang: text for lang, value in descriptions.items()
        if isinstance(lang, str) and _LANGUAGE.fullmatch(lang)
        and (text := _bounded_text(value, 240)) is not None
    }
    if title is None or "en" not in description:
        logger.warning("MCP catalog: %s display needs a title and an English description; ignored", path)
        return None
    display: dict[str, Any] = {"title": title}
    group = raw.get("group", "technical")
    display["group"] = group if isinstance(group, str) and group in _DISPLAY_GROUPS else "technical"
    order = raw.get("order", 1000)
    # An integral number, 50.0 included: JavaScript cannot tell 50.0 from 50,
    # and every app must read a display the way Core does.
    integral = isinstance(order, (int, float)) and not isinstance(order, bool) and float(order).is_integer()
    display["order"] = int(order) if integral and 0 <= order <= 100_000 else 1000
    icon = raw.get("icon")
    if isinstance(icon, str) and len(icon) <= 40 and _ICON.fullmatch(icon):
        display["icon"] = icon
    display["description"] = description
    if display["group"] != group or display["order"] != order or ("icon" in raw and "icon" not in display) or len(description) != len(descriptions):
        logger.warning("MCP catalog: %s display has invalid parts; kept the valid ones", path)
    return display


def display_for_configured(entry: CatalogEntry | None, config: Any) -> dict[str, Any] | None:
    """The catalog display for a configured server installed from ``entry``.

    A name alone is not identity: the owner's own server called ``canva`` is
    not Canva. Only a server that still reaches the catalog's own endpoint or
    command gets the catalog's title and words.
    """
    if entry is None or entry.display is None or not isinstance(config, dict):
        return None
    source = build_server_config(entry)
    if entry.transport_type == "http":
        same = bool(source.get("url")) and config.get("url") == source.get("url")
    else:
        same = config.get("command") == source.get("command") and list(config.get("args") or []) == list(source.get("args") or [])
    return entry.display if same else None


def _parse_manifest(path: Path) -> CatalogEntry | None:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("MCP catalog: failed to parse %s: %s", path, exc)
        return None
    if not isinstance(data, dict):
        return None
    if data.get("manifest_version") != MANIFEST_VERSION:
        logger.warning(
            "MCP catalog: %s has unsupported manifest_version %r",
            path, data.get("manifest_version"),
        )
        return None

    auth = data.get("auth") or {}
    env_specs = [
        EnvVarSpec(
            name=str(e.get("name", "")),
            prompt=str(e.get("prompt", e.get("name", ""))),
            secret=bool(e.get("secret", True)),
            default=str(e.get("default", "")),
        )
        for e in (auth.get("env") or [])
        if isinstance(e, dict) and e.get("name")
    ]
    try:
        return CatalogEntry(
            name=str(data["name"]),
            description=str(data.get("description", "")),
            source=str(data.get("source", "")),
            transport=dict(data.get("transport") or {}),
            auth_type=str(auth.get("type", "none")),
            env=env_specs,
            post_install=str(data.get("post_install", "")),
            display=_parse_display(data.get("display"), path),
        )
    except KeyError as exc:
        logger.warning("MCP catalog: %s missing required field %s", path, exc)
        return None


def load_catalog() -> dict[str, CatalogEntry]:
    """Return ``{name: CatalogEntry}`` for every valid manifest, sorted by name."""
    out: dict[str, CatalogEntry] = {}
    base = _catalog_dir()
    if not base.is_dir():
        return out
    for manifest in sorted(base.glob("*/manifest.yaml")):
        entry = _parse_manifest(manifest)
        if entry:
            out[entry.name] = entry
    return out


def get_entry(name: str) -> CatalogEntry | None:
    return load_catalog().get(name)


def build_server_config(entry: CatalogEntry) -> dict[str, Any]:
    """Translate a catalog entry into an ``mcpServers`` config dict.

    Secrets/env declared by the entry are referenced via ``${VAR}`` so the
    actual values live in ``$FLOWLY_HOME/.env`` (written separately at
    install time), never inline in config.json.
    """
    cfg: dict[str, Any] = {"enabled": True}
    t = entry.transport
    if entry.transport_type == "http":
        cfg["url"] = t.get("url", "")
        if entry.auth_type == "oauth":
            cfg["auth"] = "oauth"
    else:
        cfg["command"] = t.get("command", "")
        cfg["args"] = list(t.get("args") or [])
        # api_key env that ISN'T already substituted into args becomes a
        # subprocess env entry referencing the .env value.
        arg_blob = " ".join(str(a) for a in cfg["args"])
        env_map = {}
        for spec in entry.env:
            if f"${{{spec.name}}}" in arg_blob:
                continue  # already interpolated into args
            env_map[spec.name] = f"${{{spec.name}}}"
        if env_map:
            cfg["env"] = env_map
    return cfg
