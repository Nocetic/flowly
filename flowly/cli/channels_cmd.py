"""CLI commands — channels_cmd."""

import asyncio
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from flowly import __version__, __logo__

console = Console()

# ============================================================================
# Channel Commands
# ============================================================================


channels_app = typer.Typer(help="Manage channels")


@channels_app.command("status")
def channels_status():
    """Show channel status."""
    from flowly.config.loader import load_config

    config = load_config()

    table = Table(title="Channel Status")
    table.add_column("Channel", style="cyan")
    table.add_column("Enabled", style="green")
    table.add_column("Bridge URL", style="yellow")

    wa = config.channels.whatsapp
    table.add_row(
        "WhatsApp",
        "✓" if wa.enabled else "✗",
        wa.bridge_url
    )

    console.print(table)


def _npm() -> str:
    """npm's full path (Windows runs its ``npm.cmd`` only by that)."""
    npm = shutil.which("npm")
    if not npm:
        console.print("[red]npm not found. Please install Node.js >= 18 from https://nodejs.org[/red]")
        raise typer.Exit(1)
    return npm


def _get_bridge_dir() -> Path:
    """Get the bridge directory, setting it up if needed."""
    # User's bridge location
    from flowly.profile import get_flowly_home
    user_bridge = get_flowly_home() / "bridge"

    # Check if already built
    if (user_bridge / "dist" / "index.js").exists():
        return user_bridge

    npm = _npm()

    # Find source bridge: first check package data, then source dir
    pkg_bridge = Path(__file__).parent.parent / "bridge"  # flowly/bridge (installed)
    src_bridge = Path(__file__).parent.parent.parent / "bridge"  # repo root/bridge (dev)

    source = None
    if (pkg_bridge / "package.json").exists():
        source = pkg_bridge
    elif (src_bridge / "package.json").exists():
        source = src_bridge

    if not source:
        console.print("[red]Bridge source not found.[/red]")
        console.print("Try reinstalling: pip install --force-reinstall flowly-ai")
        raise typer.Exit(1)

    console.print(f"{__logo__} Setting up bridge...")

    # Copy to user directory
    user_bridge.parent.mkdir(parents=True, exist_ok=True)
    if user_bridge.exists():
        shutil.rmtree(user_bridge)
    shutil.copytree(source, user_bridge, ignore=shutil.ignore_patterns("node_modules", "dist"))

    # Install and build
    try:
        use_shell = platform.system() == "Windows"
        console.print("  Installing dependencies...")
        subprocess.run(f'"{npm}" install' if use_shell else [npm, "install"], cwd=user_bridge, check=True, capture_output=True, shell=use_shell)

        console.print("  Building...")
        subprocess.run(f'"{npm}" run build' if use_shell else [npm, "run", "build"], cwd=user_bridge, check=True, capture_output=True, shell=use_shell)

        console.print("[green]✓[/green] Bridge ready\n")
    except subprocess.CalledProcessError as e:
        console.print(f"[red]Build failed: {e}[/red]")
        if e.stderr:
            console.print(f"[dim]{e.stderr.decode()[:500]}[/dim]")
        raise typer.Exit(1)
    except FileNotFoundError:
        console.print("[red]npm not found. Please install Node.js from https://nodejs.org[/red]")
        raise typer.Exit(1)

    return user_bridge


@channels_app.command("login")
def channels_login():
    """Link device via QR code."""
    bridge_dir = _get_bridge_dir()
    npm = _npm()

    console.print(f"{__logo__} Starting bridge...")
    console.print("Scan the QR code to connect.\n")

    try:
        use_shell = platform.system() == "Windows"
        subprocess.run(f'"{npm}" start' if use_shell else [npm, "start"], cwd=bridge_dir, check=True, shell=use_shell)
    except subprocess.CalledProcessError as e:
        console.print(f"[red]Bridge failed: {e}[/red]")
    except FileNotFoundError:
        console.print("[red]npm not found. Please install Node.js from https://nodejs.org[/red]")


