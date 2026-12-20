"""``flowly codex`` — the ChatGPT subscription sign-in, and the codex CLI's health.

Codex used to run inside the agent's turn (the retired ``codex_session``
tool, switched with ``enable`` / ``disable``); it runs as a code session now
(flowly.code_sessions). ``enable`` / ``disable`` only say so. Flowly no
longer writes ``~/.codex/config.toml``.
"""

from __future__ import annotations

import shutil
import subprocess

import typer
from rich.console import Console

from flowly.config.loader import load_config

codex_app = typer.Typer(help="ChatGPT subscription sign-in and the codex CLI.")
console = Console()

_MIN_CODEX = (0, 125, 0)


def _check_codex_binary(codex_bin: str = "codex") -> tuple[bool, str]:
    """Return (ok, version_or_message) for the codex CLI."""
    path = shutil.which(codex_bin)
    if path is None:
        return False, f"{codex_bin!r} not found on PATH"
    try:
        proc = subprocess.run(
            [codex_bin, "--version"], capture_output=True, text=True, timeout=10,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"could not run `{codex_bin} --version`: {exc}"
    import re
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout or "")
    if not m:
        return False, f"could not parse version from {proc.stdout!r}"
    ver = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
    dotted = ".".join(map(str, ver))
    if ver < _MIN_CODEX:
        return False, f"codex {dotted} < required {'.'.join(map(str, _MIN_CODEX))}"
    return True, dotted


_RETIRED = (
    "Codex no longer runs inside the agent's turn: it runs as a code session "
    "(Codex or Claude Code working in a folder, in the background). Turn code "
    "sessions on with tools.codeSessions.enabled, then ask your agent or use the "
    "Code sessions list."
)


@codex_app.command("enable")
def enable() -> None:
    """Retired: Codex runs as a code session now."""
    console.print(_RETIRED)
    raise typer.Exit(1)


@codex_app.command("disable")
def disable() -> None:
    """Retired: Codex runs as a code session now."""
    console.print(_RETIRED)


@codex_app.command("status")
def status() -> None:
    """Show the codex CLI's health, code sessions and the ChatGPT subscription."""
    from flowly.code_sessions import enabled

    cfg = load_config()
    ok, info = _check_codex_binary(cfg.tools.code_sessions.codex_bin or "codex")
    console.print(f"code sessions         : {'on' if enabled(cfg) else 'off'}")
    console.print(f"codex CLI             : {'OK ' + info if ok else 'NOT available — ' + info}")
    if not ok:
        console.print("  Install: [cyan]npm i -g @openai/codex[/]  then  [cyan]codex login[/]")

    # ChatGPT subscription (provider auth) — separate from the tool above.
    from flowly.auth import openai_codex
    payload = openai_codex.load_token_payload()
    if payload is None:
        console.print("ChatGPT subscription  : not connected — run `flowly codex login`")
    else:
        who = payload.email or "connected"
        plan = f" · {payload.plan}" if payload.plan else ""
        console.print(f"ChatGPT subscription  : {who}{plan}")


@codex_app.command("login")
def login(
    device: bool = typer.Option(
        False, "--device", help="Use the device-code flow (headless / no browser)."
    ),
    no_browser: bool = typer.Option(
        False, "--no-browser", help="Print the URL instead of opening a browser."
    ),
    manual_paste: bool = typer.Option(
        False, "--manual-paste", help="Paste the callback URL/code manually."
    ),
    set_active: bool = typer.Option(
        True, "--set-active/--no-set-active",
        help="Use the ChatGPT subscription as the active provider after login.",
    ),
    timeout_seconds: int = typer.Option(
        300, "--timeout", help="Seconds to wait for the loopback callback."
    ),
) -> None:
    """Sign in with ChatGPT (OpenAI Codex OAuth) to use your plan's GPT-5.x."""
    import time

    from flowly.auth import openai_codex

    client_id = openai_codex.require_client_id()
    try:
        if device:
            console.print("\nStarting device login…")
            payload = openai_codex.login_with_device_code(
                client_id=client_id,
                on_user_code=lambda code, url: console.print(
                    f"\nOpen [cyan]{url}[/] and enter code: [bold]{code}[/]\n"
                ),
            )
        else:
            console.print(
                f"\nWaiting for ChatGPT OAuth callback on "
                f"[cyan]{openai_codex.CODEX_OAUTH_REDIRECT_URI}[/]…"
            )
            if no_browser:
                console.print(
                    "[dim]On headless machines use --device (recommended) or --manual-paste.[/]"
                )
            payload = openai_codex.login_with_loopback(
                client_id=client_id,
                no_browser=no_browser,
                manual_paste=(
                    typer.prompt("Paste the final callback URL or code") if manual_paste else ""
                ),
                timeout_seconds=timeout_seconds,
                on_authorize_url=(
                    lambda url: console.print(f"\n[cyan]{url}[/cyan]\n") if no_browser else None
                ),
            )
        if set_active:
            from flowly.integrations.active_provider import set_active_provider

            changed = set_active_provider("openai_codex")
            if changed:
                console.print(f"  model → [cyan]{changed}[/]")
        console.print("\n[green]✓[/] ChatGPT subscription connected")
        if payload.email:
            console.print(f"  Account: [cyan]{payload.email}[/]")
        if payload.plan:
            console.print(f"  Plan: [cyan]{payload.plan}[/]")
        if payload.expires_at:
            mins = max(0, payload.expires_at - int(time.time())) // 60
            console.print(f"  Token expires in: [cyan]{mins} min[/]")
        if set_active:
            console.print("  Provider: [green]openai_codex active[/]")
    except KeyboardInterrupt:
        console.print("\n[dim]cancelled[/]")
        raise typer.Exit(code=130)
    except openai_codex.CodexEntitlementError as exc:
        console.print(f"[yellow]Authenticated, but this plan can't use Codex:[/] {exc}")
        raise typer.Exit(code=3)
    except Exception as exc:  # noqa: BLE001
        console.print(f"[red]✗ ChatGPT login failed:[/] {exc}")
        raise typer.Exit(code=1)


@codex_app.command("logout")
def logout() -> None:
    """Remove the stored ChatGPT subscription tokens (Flowly's own store)."""
    from flowly.auth import openai_codex

    openai_codex.clear_token_payload()
    try:
        from flowly.integrations.active_provider import clear_active_if_matches

        clear_active_if_matches("openai_codex")
    except Exception:
        pass
    console.print("[green]✓[/] ChatGPT subscription tokens removed")
    console.print(
        "  [dim](A `codex login` session in ~/.codex/auth.json, if any, is left untouched.)[/]"
    )
