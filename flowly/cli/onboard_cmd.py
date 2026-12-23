"""CLI commands — onboard_cmd."""

import asyncio
import contextlib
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
# Onboard / Setup
# ============================================================================


def onboard():
    """Configure flowly — alias for ``flowly setup``.

    Runs the same unified first-run flow: seed the workspace, then choose a
    Flowly account or your own API key, and offer to start the gateway.
    """
    run_onboarding()




def _builtin_workspace_dir() -> Path:
    """Locate the package's bundled ``workspace/`` templates.

    Shipped INTO the wheel at ``flowly/workspace`` (pyproject force-include); in
    a source / editable checkout the same files live at the repo root. Return
    the first that exists so the seed works for pip/uv installs AND source.
    """
    here = Path(__file__).resolve()
    candidates = [
        here.parent.parent / "workspace",          # flowly/workspace (installed wheel)
        here.parent.parent.parent / "workspace",   # <repo>/workspace (source / editable)
    ]
    for c in candidates:
        if c.is_dir():
            return c
    return candidates[0]


def _create_workspace_templates(workspace: Path) -> int:
    """Seed the workspace with every template the package ships. Returns the count.

    Counts rather than prints: a first-run user meets Flowly through fourteen
    lines of "Created SOUL.md / personas/pirate.md …" before a single question
    is asked. The files matter; the roll call doesn't.

    Copies ALL top-level ``*.md`` files from the package's ``workspace/``
    directory (AGENTS, SOUL, USER, TOOLS, HEARTBEAT, …) plus ``memory/MEMORY.md``
    — a directory scan, not a hardcoded list, so a template added to the package
    is seeded automatically and nothing the agent reads as context goes missing
    (``context.py`` expects AGENTS/SOUL/USER/TOOLS/IDENTITY). Existing files are
    never overwritten, so this is safe to re-run.
    """
    builtin_workspace = _builtin_workspace_dir()

    # Minimal fallbacks — used ONLY when the package didn't ship that file.
    fallbacks: dict[str, str] = {
        "AGENTS.md": (
            "# Agent Instructions\n\n"
            "You are a helpful AI assistant. Be concise, accurate, and friendly.\n\n"
            "## Guidelines\n\n"
            "- Always explain what you're doing before taking actions\n"
            "- Ask for clarification when the request is ambiguous\n"
            "- Use tools to help accomplish tasks\n"
            "- Remember important information in your memory files\n"
        ),
        "SOUL.md": "",
        "USER.md": "",
    }

    seeded: set[str] = set()

    # 1. Copy every top-level template the package ships.
    created = 0
    if builtin_workspace.is_dir():
        for src in sorted(builtin_workspace.glob("*.md")):
            seeded.add(src.name)
            dst = workspace / src.name
            if dst.exists():
                continue
            dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            created += 1

    # 2. Ensure the core files exist even if the package shipped none of them.
    for filename, content in fallbacks.items():
        if filename in seeded:
            continue
        dst = workspace / filename
        if dst.exists():
            continue
        dst.write_text(content, encoding="utf-8")
        created += 1

    # 3. memory/MEMORY.md — prefer the package copy, fall back to a default.
    memory_dir = workspace / "memory"
    memory_dir.mkdir(exist_ok=True)
    memory_file = memory_dir / "MEMORY.md"
    if not memory_file.exists():
        src_mem = builtin_workspace / "memory" / "MEMORY.md"
        if src_mem.exists():
            memory_file.write_text(src_mem.read_text(encoding="utf-8"), encoding="utf-8")
        else:
            memory_file.write_text(
                "# Long-term Memory\n\n"
                "This file stores important information that should persist across sessions.\n\n"
                "## User Information\n\n(Important facts about the user)\n\n"
                "## Preferences\n\n(User preferences learned over time)\n\n"
                "## Important Notes\n\n(Things to remember)\n",
                encoding="utf-8",
            )
        created += 1
    return created


# ============================================================================
# Unified first-run onboarding
# ============================================================================
#
# One interactive flow that does everything a fresh install needs: seed the
# workspace, then let the user pick how to power Flowly — sign in with a Flowly
# account (managed, recommended) or bring their own API key (BYOK) — modelled on
# a single picker where the managed option sits at the top of the same list as
# the BYOK providers. Then offer to start the gateway.
#
# Flowly Desktop safety: Desktop runs Core as a non-TTY subprocess. The interactive menu is gated on ``sys.stdin.isatty()`` so
# it NEVER prompts (and never hangs) there — it just seeds the workspace and
# returns. InquirerPy / prompt_toolkit are imported lazily INSIDE the TTY branch,
# so the non-interactive path never touches them either.

# BYOK providers offered in the picker: (slug, label, where-to-get-a-key hint).
_BYOK_PROVIDERS: list[tuple[str, str, str]] = [
    ("openrouter", "OpenRouter", "one key, many models · openrouter.ai/keys"),
    ("anthropic", "Anthropic (Claude)", "console.anthropic.com"),
    ("openai", "OpenAI", "platform.openai.com/api-keys"),
    ("gemini", "Google Gemini", "aistudio.google.com/apikey"),
    ("groq", "Groq", "console.groq.com/keys"),
    ("xai", "xAI (Grok) · API key", "console.x.ai"),
    ("zhipu", "Zhipu / GLM", "open.bigmodel.cn"),
    ("sakana", "Sakana Fugu", "console.sakana.ai"),
]


def seed_workspace() -> Path:
    """Create the workspace + template/persona files (idempotent, non-interactive).

    Pure file I/O — safe to call from any context (compiled binary included).
    Returns the workspace path.
    """
    from flowly.utils.helpers import get_workspace_path

    workspace = get_workspace_path()
    workspace.mkdir(parents=True, exist_ok=True)
    created = _create_workspace_templates(workspace)
    created += _install_persona_files(workspace)
    if created:
        console.print(f"  [dim]Workspace seeded ({created} files)[/dim]")
    return workspace


def _already_configured() -> bool:
    """True when Flowly can actually serve a request right now.

    This used to also return True for "a Flowly account is signed in", which
    is not the same thing: ``ensure_account_key`` is best-effort, so a
    sign-in whose mint failed leaves an account with nothing to bill
    against. Onboarding then declared victory while ``service install
    --start`` refused to run the gateway — and bare ``flowly``, finding no
    provider, reopened onboarding. One definition now, shared with the
    service manager (see :func:`provider_readiness`).
    """
    from flowly.integrations.active_provider import provider_readiness

    return provider_readiness().ready


def _warn_signed_in_but_unusable() -> None:
    """Explain the one state that looks configured but cannot serve a request."""
    from flowly.integrations.active_provider import provider_readiness

    state = provider_readiness()
    if state.ready or not state.has_account:
        return
    console.print(
        "\n  [yellow]![/yellow] You're signed in, but no usable credential "
        "reached this machine yet\n"
        "    [dim](the account key couldn't be issued — usually a network or "
        "backend hiccup).[/dim]\n"
        "    Retry with [cyan]flowly login[/cyan], or pick your own API key "
        "below."
    )


@contextlib.contextmanager
def _tty_friendly_event_loop():
    """Back asyncio's loops with ``select(2)`` on macOS for the prompt session.

    The installer runs ``flowly setup </dev/tty`` so a ``curl | bash`` install can
    still show the interactive picker. That leaves stdin (fd 0) pointing at the
    ``/dev/tty`` clone device — and on macOS **kqueue cannot register /dev/tty**
    for read events (a long-standing BSD limitation). InquirerPy drives each
    prompt on a fresh ``asyncio.run`` loop whose default selector on macOS is
    kqueue, so the first ``add_reader(0)`` blows up with a raw traceback the
    moment a menu tries to draw. Running ``flowly setup`` straight in a terminal
    dodges it (fd 0 is the pty slave, which kqueue handles) — but the installer
    path doesn't.

    ``select(2)`` has no such limitation, so here we install an event-loop policy
    that builds SelectorEventLoops backed by ``SelectSelector``. Onboarding only
    juggles a handful of fds and starts the gateway in a separate process, so
    select's scale ceiling is irrelevant. The previous policy is restored on exit
    so nothing else in the process inherits it. No-op off macOS, where epoll
    watches /dev/tty fine.
    """
    if sys.platform != "darwin":
        yield
        return

    import selectors

    class _SelectLoopPolicy(asyncio.DefaultEventLoopPolicy):
        def new_event_loop(self):
            return asyncio.SelectorEventLoop(selectors.SelectSelector())

    prev = asyncio.get_event_loop_policy()
    asyncio.set_event_loop_policy(_SelectLoopPolicy())
    try:
        yield
    finally:
        asyncio.set_event_loop_policy(prev)


def _select_with_back(message: str, choices: list, default=None):
    """An InquirerPy select where Esc / ← (left) / Ctrl-C all mean "go back".

    Returns the chosen value, or ``None`` when the user backs out. ``skip`` is
    bound to Escape + Left so the left arrow walks back up the menu stack;
    ``mandatory=False`` makes a skipped prompt resolve to ``None`` instead of
    blocking. Lazy-imports InquirerPy so the non-interactive path never loads
    prompt_toolkit.
    """
    from InquirerPy import inquirer

    try:
        return inquirer.select(
            message=message,
            choices=choices,
            default=default,
            pointer="›",
            mandatory=False,
            keybindings={"skip": [{"key": "escape"}, {"key": "left"}]},
        ).execute()
    except KeyboardInterrupt:
        return None


def _onboarding_menu() -> str | None:
    """Provider picker — the full list inline.

    Returns ``"flowly"`` (managed sign-in), ``"xai_oauth"`` (Grok subscription
    browser flow), ``"zai_coding"`` (GLM Coding Plan), ``"ollama"`` / ``"vllm"``
    (local endpoints), a BYOK provider slug, or ``None`` (backed out /
    cancelled).
    """
    from InquirerPy.base.control import Choice
    from InquirerPy.separator import Separator

    choices = [
        Choice(value="flowly", name="Sign in with Flowly      (recommended — hosted, nothing to configure)"),
        Separator("  ── or bring your own ──"),
        Choice(
            value="ollama",
            name="Ollama local  ·  no key, uses http://127.0.0.1:11434/v1",
        ),
        Choice(
            value="vllm",
            name="Local OpenAI-compatible  ·  LM Studio / vLLM / llama.cpp (enter a URL)",
        ),
    ]
    for slug, label, hint in _BYOK_PROVIDERS:
        choices.append(Choice(value=slug, name=f"{label}  ·  {hint}"))
        # xAI Grok OAuth is the user's own xAI subscription, not a Flowly-hosted
        # provider — so it sits in the BYOK list, right under the xAI API key.
        if slug == "xai":
            choices.append(Choice(
                value="xai_oauth",
                name="xAI Grok subscription  ·  SuperGrok / X Premium+ (opens browser)",
            ))
        # ChatGPT subscription (OpenAI Codex OAuth) — the user's own ChatGPT
        # plan, so it sits in the BYOK list right under the OpenAI API key.
        if slug == "openai":
            choices.append(Choice(
                value="openai_codex",
                name="ChatGPT subscription  ·  Plus / Pro / Team, GPT-5.x (opens browser)",
            ))
        if slug == "zhipu":
            choices.append(Choice(
                value="zai_coding",
                name="Z.AI GLM Coding Plan  ·  reuses OpenCode or stores a plan key",
            ))
    choices.append(Separator())
    choices.append(Choice(value="back", name="← Back"))

    val = _select_with_back("How do you want to power Flowly?", choices, default="flowly")
    return None if val in (None, "back") else val


def _run_managed_login() -> None:
    """Run the standard Flowly account sign-in (OAuth) — reuses `flowly login`."""
    from flowly.cli.login_cmd import login

    # Call the command function with explicit values so Typer's OptionInfo
    # defaults are bypassed (calling it bare would pass OptionInfo objects).
    # ``login`` signals completion/abort with ``raise typer.Exit(...)`` — Typer's
    # own runner swallows that, but we're calling it as a plain function, so we
    # catch it here instead of letting it surface as an uncaught traceback.
    try:
        login(no_browser=False, repair=False, dry_run=False, key="", relay_opt=None)
    except (typer.Exit, SystemExit):
        pass
    except KeyboardInterrupt:
        console.print("  [dim]Sign-in cancelled.[/dim]")


def _run_xai_oauth_login() -> None:
    """Run the xAI Grok subscription OAuth (opens the browser) — reuses `flowly xai login`."""
    from flowly.cli.xai_cmd import login as xai_login

    # Same OptionInfo-bypass + Exit-catch pattern as the managed sign-in: we call
    # the Typer command as a plain function, so swallow its raise typer.Exit.
    try:
        xai_login(no_browser=False, manual_paste=False, set_active=True, timeout_seconds=300)
    except (typer.Exit, SystemExit):
        pass
    except KeyboardInterrupt:
        console.print("  [dim]xAI sign-in cancelled.[/dim]")


def _run_codex_oauth_login() -> None:
    """Run the ChatGPT subscription OAuth (opens the browser) — reuses `flowly codex login`."""
    from flowly.cli.codex_cmd import login as codex_login

    # Same OptionInfo-bypass + Exit-catch pattern as the managed sign-in.
    try:
        codex_login(
            device=False, no_browser=False, manual_paste=False,
            set_active=True, timeout_seconds=300,
        )
    except (typer.Exit, SystemExit):
        pass
    except KeyboardInterrupt:
        console.print("  [dim]ChatGPT sign-in cancelled.[/dim]")


def _run_zai_coding_login() -> None:
    """Run the Z.AI GLM Coding Plan connector — reuses `flowly glm login`."""
    from flowly.cli.glm_cmd import login as glm_login

    try:
        glm_login(api_key="", set_active=True)
    except (typer.Exit, SystemExit):
        pass
    except KeyboardInterrupt:
        console.print("  [dim]GLM Coding setup cancelled.[/dim]")


def _run_ollama_setup() -> bool:
    """Configure Ollama's local OpenAI-compatible endpoint."""
    from flowly.config.loader import load_config, save_config
    from flowly.integrations.active_provider import set_active_provider

    cfg = load_config()
    cfg.providers.ollama.api_base = (
        cfg.providers.ollama.api_base or "http://127.0.0.1:11434/v1"
    )
    save_config(cfg)
    set_active_provider("ollama")
    console.print(
        "  [green]✓[/green] Ollama endpoint → "
        f"[b]{cfg.providers.ollama.api_base}[/b] · active provider → [b]ollama[/b]"
    )
    return True


def _run_local_setup() -> bool:
    """Configure a generic local OpenAI-compatible endpoint (LM Studio, vLLM,
    llama.cpp server, ...). Unlike Ollama there's no default port across
    backends, so we prompt for the URL (defaulting to LM Studio's :1234, the
    most common first landing point). Returns False if the user backs out."""
    from rich.prompt import Prompt

    from flowly.config.loader import load_config, save_config
    from flowly.integrations.active_provider import set_active_provider

    api_base = Prompt.ask(
        "  Server base URL",
        default="http://127.0.0.1:1234/v1",
    ).strip().rstrip("/")
    if not api_base:
        console.print("  [yellow]No URL entered — skipped.[/yellow]")
        return False
    # Optional — most local servers ignore it; blank is fine (a dummy bearer
    # is used at runtime).
    api_key = Prompt.ask(
        "  API key [dim](optional — press Enter to skip)[/dim]",
        default="",
        password=True,
    ).strip()

    cfg = load_config()
    cfg.providers.vllm.api_base = api_base
    # Only write the key when one was entered — pressing Enter to skip must not
    # wipe a key set earlier (mirrors `flowly setup local`). Empty is the common
    # case; the resolver supplies a dummy bearer.
    if api_key:
        cfg.providers.vllm.api_key = api_key
    save_config(cfg)
    set_active_provider("vllm")
    console.print(
        "  [green]✓[/green] Local endpoint → "
        f"[b]{api_base}[/b] · active provider → [b]Local OpenAI-compatible[/b]"
    )
    return True


def _prompt_byok_key(slug: str) -> bool:
    """Prompt for a provider API key, persist it, make it active. True if saved."""
    from rich.prompt import Prompt

    from flowly.config.loader import load_config, save_config
    from flowly.integrations.active_provider import set_active_provider

    label = next((lbl for s, lbl, _ in _BYOK_PROVIDERS if s == slug), slug)
    key = Prompt.ask(f"  Paste your {label} API key", password=True).strip()
    if not key:
        console.print("  [yellow]No key entered — skipped.[/yellow]")
        return False
    cfg = load_config()
    provider_slot = getattr(cfg.providers, slug, None)
    if provider_slot is None:
        console.print(f"  [red]Provider slot '{slug}' missing from config.[/red]")
        return False
    provider_slot.api_key = key
    save_config(cfg)
    set_active_provider(slug)
    # Masked echo: a truncated paste is invisible behind a password prompt, and
    # the tail is what tells the user their clipboard survived intact.
    tail = key[-4:] if len(key) > 8 else "…"
    console.print(f"  [green]✓[/green] {label} key saved (…{tail}) · active provider → [b]{slug}[/b]")
    _verify_provider(label=label)
    return True


def _verify_provider(*, label: str = "") -> bool:
    """Send one real request and report the verdict. True when it answered.

    "Key saved" is a claim about a file; this is the claim that matters — that
    the provider will actually answer. Failing here is the cheapest possible
    moment to find out.
    """
    from flowly.integrations.provider_probe import probe_active_provider

    what = label or "provider"
    console.print(f"  [dim]Checking your {what}…[/dim]")
    result = probe_active_provider()
    if result.ok:
        model = f" · {result.model}" if result.model else ""
        console.print(f"  [green]✓[/green] {what.capitalize()} answered ({result.seconds:.1f}s){model}")
        return True
    console.print(f"  [yellow]![/yellow] Couldn't get an answer — {result.detail}")
    console.print("  [dim]Saved anyway; fix it with [cyan]flowly setup[/cyan] or [cyan]flowly doctor[/cyan].[/dim]")
    return False


def _prompt_model(slug: str) -> None:
    """Let the user pick a model for ``slug`` from its catalog (or keep default).

    Uses the models.dev-backed catalog (no key needed to list), shown as a
    type-to-filter list. Skippable: "Keep default" / Esc / Ctrl-C leaves the
    provider's default model in place.
    """
    import asyncio

    from flowly.integrations.model_catalog import fetch_models

    console.print(f"  [dim]Fetching {slug} models…[/dim]")
    try:
        models = asyncio.run(fetch_models(slug))
    except Exception:
        models = []
    if not models:
        console.print("  [dim]No model catalog for this provider — using its default.[/dim]")
        return

    from InquirerPy import inquirer
    from InquirerPy.base.control import Choice

    choices = [Choice(value=None, name="Keep default")]
    choices += [Choice(value=m.id, name=_model_label(m)) for m in models]
    try:
        picked = inquirer.fuzzy(
            message="Pick a model (type to filter):",
            choices=choices,
            default="",
        ).execute()
    except KeyboardInterrupt:
        return
    if not picked:
        return

    from flowly.config.loader import load_config, save_config

    cfg = load_config()
    cfg.agents.defaults.model = picked
    cfg.agents.defaults.auto_model = ""  # chosen (AgentDefaults.auto_model)
    save_config(cfg)
    console.print(f"  [green]✓[/green] Model → [b]{picked}[/b]")


def _model_label(m) -> str:
    """A compact one-line label for a catalog model row."""
    bits = [m.name or m.id]
    if getattr(m, "context_window", None):
        bits.append(f"{m.context_window // 1000}k ctx")
    tags = getattr(m, "tags", None) or []
    if tags:
        bits.append(" · ".join(tags[:2]))
    return "   ".join(bits)


def _offer_start_gateway() -> None:
    """Offer to keep Flowly running in the background, then guide next steps.

    Declining is now cheap: ``flowly`` starts the gateway on demand, so the
    question is really "keep it running across logins?" rather than "may I
    make the product work?". Only the failure path still spells out the
    manual command, because that is the one case where the user has to do
    something themselves.
    """
    from rich.prompt import Confirm

    try:
        start_now = Confirm.ask("\n  Keep Flowly running in the background?", default=True)
    except (EOFError, KeyboardInterrupt):
        start_now = False

    if not start_now:
        console.print(
            "\n  Next:\n"
            "    [cyan]flowly[/cyan]   [dim]— start chatting "
            "(it starts the gateway for you)[/dim]"
        )
        return

    if start_now:
        # Resolve the launcher properly instead of trusting sys.argv[0]: under
        # `python -m flowly` (the Windows git-checkout launcher) argv[0] is
        # __main__.py — not an executable.
        from flowly.cli.service_cmd import _resolve_flowly_exec_argv

        try:
            argv = _resolve_flowly_exec_argv() + ["service", "install", "--start"]
            result = subprocess.run(argv, check=False)
            if result.returncode == 0:
                console.print("\n  [green]✓[/green] Done — run [cyan]flowly[/cyan] to start chatting.")
                return
            console.print(
                f"  [yellow]Couldn't auto-start (exit {result.returncode}) — "
                "start it manually:[/yellow]"
            )
        except Exception as exc:
            console.print(f"  [yellow]Couldn't auto-start ({exc}) — start it manually:[/yellow]")
    console.print(
        "\n  Next:\n"
        "    [cyan]flowly service install --start[/cyan]   [dim]— run the gateway in the background[/dim]\n"
        "    [cyan]flowly[/cyan]                            [dim]— start chatting[/dim]"
    )


def _print_banner() -> None:
    """Render the FLOWLY wordmark + tagline, matching the TUI welcome screen."""
    from rich.align import Align
    from rich.console import Group
    from rich.text import Text

    from flowly import __version__
    from flowly.tui.panes.welcome import LOGO_ART, LOGO_GRADIENT, LOGO_SMALL

    # Turquoise brand gradient (the wordmark's 3 colour bands).
    grad = ["#19d3e6", "#00a6c8", "#0b7c97"]
    console.print()
    if console.width < 56:
        console.print(Align.center(Text(LOGO_SMALL, style="bold #00a6c8")))
    else:
        rows = [Text(art, style=f"bold {grad[LOGO_GRADIENT[i]]}") for i, art in enumerate(LOGO_ART)]
        console.print(Align.center(Group(*rows)))
    console.print(
        Align.center(
            Text("Your personal AI agent — terminal · desktop · phone, in sync.", style="dim")
        )
    )
    console.print(Align.center(Text(f"v{__version__}", style="dim #0b7c97")))
    console.print()


def _run_provider_step(*, ask_model: bool = True) -> bool:
    """Show the provider picker and handle the choice. True if now configured.

    Returns False when the user backs out (← / Esc) so callers can return to the
    setup home instead of leaving onboarding.

    ``ask_model=False`` keeps the provider's curated default. A first-run user
    has no basis to choose a model — they haven't sent a message yet — and
    ``/model`` is one keystroke away once they have. The step belongs to the
    "configure everything" path, not to getting started.
    """
    choice = _onboarding_menu()
    if choice is None:
        return False  # backed out — caller returns to the home
    if choice == "flowly":
        _run_managed_login()
    elif choice == "xai_oauth":
        _run_xai_oauth_login()
    elif choice == "openai_codex":
        _run_codex_oauth_login()
    elif choice == "zai_coding":
        _run_zai_coding_login()
    elif choice == "ollama":
        if not _run_ollama_setup():
            return False
    elif choice == "vllm":
        if not _run_local_setup():
            return False
    else:
        if not _prompt_byok_key(choice):
            return False
    # ``choice`` is already the provider key ("flowly" / "xai_oauth" / a BYOK
    # slug) — offer a model from its catalog once the provider is usable. Flowly
    # hosted serves a plan-filtered list via the proxy; xAI / BYOK via /v1/models
    # or the models.dev catalogue.
    if _already_configured():
        if ask_model:
            _prompt_model(choice)
        return True
    # Sign-in can succeed while the credential behind it doesn't arrive. Say
    # so here rather than dropping the user back on the picker in silence.
    _warn_signed_in_but_unusable()
    return False


def _configure_channels() -> None:
    """Set up messaging channels inline (no Textual)."""
    from flowly.cli.inline_cards import configure_section_inline

    configure_section_inline("channel", "Channels", console)


def _configure_tools() -> None:
    """Set up service integrations inline (no Textual)."""
    from flowly.cli.inline_cards import configure_section_inline

    configure_section_inline("tool", "Integrations", console)


def _configure_media() -> None:
    """Set up media-generation providers (image gen) inline."""
    from flowly.cli.inline_cards import configure_section_inline

    configure_section_inline("media", "Media generation", console)


def _show_summary() -> None:
    """Print the read-only setup recap panel."""
    from flowly.cli.setup_summary import collect_summary, render_summary
    from flowly.config.loader import load_config

    render_summary(collect_summary(load_config()))


def _status_line() -> None:
    """One dim line above the home menu: what's set up right now."""
    try:
        from flowly.cli.setup_summary import collect_summary
        from flowly.config.loader import load_config

        s = collect_summary(load_config())
    except Exception:
        return
    gw = "running" if s.gateway_running else ("installed" if s.gateway_installed else "off")
    console.print(
        f"  [dim]Provider[/dim] {s.provider_key or '—'}   "
        f"[dim]Gateway[/dim] {gw}   "
        f"[dim]Channels[/dim] {len(s.configured_channels)}   "
        f"[dim]Tools[/dim] {len(s.configured_tools)}\n"
    )


def _setup_home_menu() -> str | None:
    """The setup home: a guided mode or a jump to one section. None = quit."""
    from InquirerPy.base.control import Choice
    from InquirerPy.separator import Separator

    _status_line()
    choices = [
        Choice(value="quick", name="Quick   ·  sign in with a Flowly account — no API key, no model to pick"),
        Choice(value="full", name="Full    ·  bring your own key, then channels, integrations, media"),
        Choice(value="blank", name="Blank   ·  pick a provider and stop — configure the rest yourself"),
        Separator(),
        Choice(value="provider", name="Configure  ·  provider"),
        Choice(value="channels", name="Configure  ·  channels"),
        Choice(value="tools", name="Configure  ·  integrations"),
        Choice(value="media", name="Configure  ·  media generation"),
        Choice(value="summary", name="Show summary"),
        Choice(value="quit", name="Done / quit"),
    ]
    # Esc / ← / Ctrl-C at the home = quit (returns None).
    return _select_with_back("Set up Flowly — choose a path:", choices, default="quick")


def _flow_quick() -> bool:
    """Sign in with a Flowly account, then start — the shortest real path.

    Quick asks ONE question, and it isn't "which of these twelve providers?".
    A first-run user can't answer that; the account sign-in needs no key, no
    billing setup, and no model decision, so Quick commits to it. Anyone who
    wants their own key picks Full, which opens the full picker.

    Returns True when it ran to completion, False if sign-in didn't produce a
    usable provider (caller re-shows the home).
    """
    _run_managed_login()
    if not _already_configured():
        _warn_signed_in_but_unusable()
        return False
    _verify_provider(label="Flowly account")
    _show_summary()
    _offer_start_gateway()
    return True


def _flow_full() -> bool:
    """Provider → channels → integrations → media → summary, all inline."""
    if not _run_provider_step():
        return False
    _verify_provider()
    _configure_channels()
    _configure_tools()
    _configure_media()
    _show_summary()
    _offer_start_gateway()
    return True


def _flow_blank() -> bool:
    """Provider only, no channels/integrations — but still offer the gateway.

    "Blank" skips *configuration*, not the runtime: without the background
    gateway the user lands on "flowly → Gateway not reachable" and has to type
    `flowly service install --start` themselves (a real support case). One
    Enter on the default-Yes prompt covers it; decliners lose nothing.
    """
    if not _run_provider_step(ask_model=False):
        return False
    _verify_provider()
    _show_summary()
    _offer_start_gateway()
    return True


def _run_setup_home() -> None:
    """Drive the setup home. A completed mode exits; backing out of a mode
    returns to the home. Esc / ← / 'Done' quit. Stays fully inline — onboarding
    never launches the Textual setup screens."""
    modes = {"quick": _flow_quick, "full": _flow_full, "blank": _flow_blank}
    while True:
        action = _setup_home_menu()
        if action is None or action == "quit":
            if _already_configured():
                _show_summary()
            else:
                console.print("  [dim]Run [cyan]flowly setup[/cyan] when ready.[/dim]")
            return
        if action in modes:
            if modes[action]():
                return  # completed → leave onboarding
            continue  # backed out → re-show the home
        if action == "provider":
            _run_provider_step()
        elif action == "channels":
            _configure_channels()
        elif action == "tools":
            _configure_tools()
        elif action == "media":
            _configure_media()
        elif action == "summary":
            _show_summary()


def _confirm_external_credential() -> bool:
    """Surface a login Flowly would otherwise adopt in silence. True = adopted.

    ``openai_codex`` and ``zai_coding`` can read another tool's login file, so
    on a machine where the user ran ``codex login`` (or uses OpenCode) Flowly
    resolves a provider without anyone choosing one — and onboarding would skip
    itself entirely, leaving them on an account nobody mentioned. Ask once.
    Answering writes ``providers.active``, which makes the choice explicit, so
    this never asks again.
    """
    from flowly.integrations.active_provider import (
        external_credential_in_use,
        set_active_provider,
    )

    found = external_credential_in_use()
    if found is None:
        return False

    from InquirerPy.base.control import Choice

    console.print()
    console.print(f"  [dim]Found a {found.label} login from {found.origin}.[/dim]")
    console.print()
    # Flowly's own account leads, always. The found credential is a
    # convenience, not a recommendation: it bills someone else's plan, its
    # model list is theirs, and nothing about Flowly's hosted setup gets
    # configured by it. Offering it first would make the machine's leftovers
    # decide what this install is.
    choice = _select_with_back(
        "How do you want to power Flowly?",
        [
            Choice(value="flowly", name="Sign in with Flowly      (recommended — hosted, nothing to configure)"),
            Choice(value="use", name=f"Use the {found.label} found on this machine"),
            Choice(value="other", name="Something else  ·  bring your own API key"),
        ],
        default="flowly",
    )
    if choice == "flowly":
        _run_managed_login()
        if not _already_configured():
            _warn_signed_in_but_unusable()
            return False
        _verify_provider(label="Flowly account")
        return True
    if choice != "use":
        return False

    model_changed = set_active_provider(found.key)
    console.print(f"  [green]✓[/green] Using your {found.label}.")
    if model_changed:
        console.print(f"  [dim]Model → {model_changed}[/dim]")
    _verify_provider(label=found.label)
    return True


def run_onboarding() -> None:
    """Unified first-run onboarding. Safe in any context (see module note).

    Seeds the workspace always; only prompts when stdin is a real TTY.
    """
    workspace = seed_workspace()

    adoptable = None
    if sys.stdin.isatty():
        try:
            from flowly.integrations.active_provider import external_credential_in_use

            adoptable = external_credential_in_use()
        except Exception:  # noqa: BLE001 — never block first run on this
            adoptable = None

    if _already_configured() and adoptable is None:
        # Workspace refreshed; provider/account already set — nothing to ask.
        console.print(f"[green]✓[/green] Workspace ready at {workspace}")
        return

    if not sys.stdin.isatty():
        # Non-interactive (Electron subprocess / piped installer): never prompt.
        console.print(f"[green]✓[/green] Workspace ready at {workspace}")
        console.print(
            "Flowly isn't configured yet. In a terminal run "
            "[cyan]flowly setup[/cyan] to choose an account or API key."
        )
        return

    _print_banner()
    try:
        with _tty_friendly_event_loop():
            if adoptable is not None and _confirm_external_credential():
                _show_summary()
                return
            _run_setup_home()
    except OSError as exc:
        # Last-resort guard: if the terminal still can't be attached to an event
        # loop (an exotic stdin even select can't watch), don't dump a traceback
        # on a first-run user. Point them at a plain re-run — run straight in the
        # terminal, fd 0 is the pty slave and the picker works.
        console.print(
            f"[yellow]![/yellow] Couldn't open the interactive setup here "
            f"([dim]{exc}[/dim])."
        )
        console.print(
            "  Run [cyan]flowly setup[/cyan] directly in your terminal to finish."
        )


def _install_persona_files(workspace: Path) -> int:
    """Copy builtin persona files to workspace/personas/. Returns the count."""
    created = 0
    personas_dir = workspace / "personas"
    personas_dir.mkdir(exist_ok=True)

    # Builtin personas are shipped in the package's workspace/personas/ directory
    builtin_dir = _builtin_workspace_dir() / "personas"
    if builtin_dir.exists():
        for src in builtin_dir.glob("*.md"):
            dst = personas_dir / src.name
            if not dst.exists():
                dst.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
                created += 1
    else:
        # Fallback: create a minimal default persona
        default_file = personas_dir / "default.md"
        if not default_file.exists():
            default_file.write_text(
                "# Persona: Flowly\n\n"
                "You are Flowly, a helpful AI assistant.\n\n"
                "## Personality\n\n"
                "- Helpful and friendly\n"
                "- Concise and to the point\n"
                "- Curious and eager to learn\n",
                encoding="utf-8",
            )
            created += 1
    return created
