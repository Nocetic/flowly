"""CLI commands — service_cmd."""

import asyncio
import os
import platform
import plistlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import textwrap
import time
import urllib.error
import urllib.request
from pathlib import Path

import typer
from rich.console import Console
from rich.table import Table

from flowly import __version__, __logo__, windows_service_files

console = Console()

# ============================================================================
# Service Commands
# ============================================================================

service_app = typer.Typer(help="Manage background gateway service")

SERVICE_HEALTH_TIMEOUT = 20.0
SERVICE_HEALTH_REQUEST_TIMEOUT = 2.0
SERVICE_HEALTH_POLL_INTERVAL = 0.25
WINDOWS_TASK_CREATE_TIMEOUT = 5.0
LAUNCHD_COMMAND_TIMEOUT = 2.0
SERVICE_START_TOTAL_BUDGET = 25.0

_LAUNCHD_UNLOADED_EXIT_CODES = frozenset({3, 113, 125})
_LAUNCHD_UNSUPPORTED_EXIT_CODES = frozenset({5, 125})
_LAUNCHD_BOOTSTRAP_EIO = 5
_LAUNCHD_MODE_MANAGED = "launchd"
_LAUNCHD_MODE_DETACHED = "detached"


def _is_windows_admin() -> bool:
    """Return True if the current process has Administrator rights on Windows.

    Returns False on any non-Windows platform or if the probe itself fails
    (e.g. Wine, stripped-down Windows SKU, ctypes missing). A False return
    means "do not assume admin", never "definitely not admin" — callers
    should fail closed.
    """
    if platform.system() != "Windows":
        return False
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False

DEFAULT_SERVICE_LABEL = "ai.flowly.gateway"


def _strip_control_chars(s: str) -> str:
    """Remove control characters that plistlib cannot serialize."""
    import re
    return re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f]", "", s)


def _resolve_flowly_exec_argv() -> list[str]:
    """Resolve the executable argv prefix used for service definitions.

    Resolution order (highest priority first):
      0. Running from a Flowly runtime (the folder Desktop ships, see
         `flowly/runtime_bundle.py`) → the launcher its manifest names (Desktop
         on macOS: `FlowlyAgent.app/Contents/MacOS/flowly-agent`, the path the
         service has always run), else this interpreter with `-s -P -B -m
         flowly`. A PATH lookup there could find a developer's own checkout;
         `-P` keeps the working folder off sys.path, so a checkout there can't
         shadow it, and `-B` keeps Python from writing into the signed app.
      1. argv[0] starts with "flowly" and points at an existing file → trust it
         (direct invocation of `flowly`).
      2. `flowly` on PATH (legacy pip/uv installs) — UNLESS it resolves to a
         `.cmd`/`.bat` shim (the git-checkout install's Windows launcher),
         which Windows can only execute via `cmd.exe /c`. The Windows service
         supervisor deliberately runs with no console in the chain (see
         test_windows_launcher_has_no_console) so a logon CTRL_CLOSE broadcast
         can't reap the gateway; a `.cmd` would reintroduce a console. Run the
         current interpreter with `-m flowly` instead — equally correct (this
         process IS that interpreter) and console-free.
      3. `~/.local/bin/flowly` fallback.
      4. `uv run flowly` as a last resort.
    """
    # (0) The Flowly runtime Desktop ships: run this interpreter, never PATH.
    from flowly.runtime_bundle import host_launcher, python_command, runtime_root

    if runtime_root() is not None:
        launcher = host_launcher()
        if launcher is not None:
            return [str(launcher)]
        return [*python_command(), "-m", "flowly"]

    # (1) argv[0] points at a flowly* binary
    argv0 = Path(sys.argv[0]).expanduser()
    if argv0.exists() and argv0.name.startswith("flowly"):
        return [str(argv0.resolve())]

    # (2) PATH lookup
    flowly_bin = shutil.which("flowly")
    if flowly_bin:
        flowly_path = Path(flowly_bin).expanduser()
        if flowly_path.suffix.lower() in (".cmd", ".bat"):
            return [str(Path(sys.executable).expanduser().resolve()), "-m", "flowly"]
        return [str(flowly_path)]

    # (3) Standard user-local path
    local_bin = (Path.home() / ".local" / "bin" / "flowly").expanduser()
    if local_bin.exists():
        return [str(local_bin)]

    # (4) uv fallback
    uv_bin = shutil.which("uv")
    if uv_bin:
        return [str(Path(uv_bin).expanduser()), "run", "flowly"]

    return ["flowly"]


def _service_paths(label: str) -> tuple[Path | None, Path | None, Path | None]:
    """Return service file paths for macOS/Linux/Windows."""
    system = platform.system().lower()
    if system == "darwin":
        return Path.home() / "Library" / "LaunchAgents" / f"{label}.plist", None, None
    if system == "linux":
        return None, Path.home() / ".config" / "systemd" / "user" / f"{label}.service", None
    if system == "windows":
        return None, None, Path.home() / "AppData" / "Local" / "flowly" / f"{label}.xml"
    return None, None, None


def _get_log_dir() -> Path:
    """Return platform-appropriate log directory for gateway."""
    system = platform.system().lower()
    if system == "windows":
        log_dir = Path.home() / "AppData" / "Local" / "flowly" / "logs"
    else:
        from flowly.profile import get_flowly_home
        log_dir = get_flowly_home() / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def _run_cmd(args: list[str], check: bool = True) -> subprocess.CompletedProcess[str]:
    """Run command and return completed process with text output."""
    timeout = LAUNCHD_COMMAND_TIMEOUT if args and args[0] == "launchctl" else None
    proc = subprocess.run(
        args,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        stderr = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"{' '.join(args)} failed: {stderr}")
    return proc


def _service_health(port: int) -> tuple[bool, str]:
    """Check local gateway health endpoint."""
    url = f"http://127.0.0.1:{port}/health"
    try:
        with urllib.request.urlopen(url, timeout=SERVICE_HEALTH_REQUEST_TIMEOUT) as resp:
            if 200 <= int(resp.status) < 300:
                return True, f"{url} OK"
            return False, f"{url} HTTP {resp.status}"
    except urllib.error.URLError as e:
        return False, f"{url} unavailable ({e.reason})"
    except Exception as e:
        return False, f"{url} unavailable ({e})"


def _wait_for_service_health(
    port: int,
    *,
    timeout: float = SERVICE_HEALTH_TIMEOUT,
    interval: float = SERVICE_HEALTH_POLL_INTERVAL,
) -> tuple[bool, str]:
    """Wait until the gateway's HTTP health endpoint reports success."""
    deadline = time.monotonic() + timeout
    last_detail = f"http://127.0.0.1:{port}/health not checked"
    while time.monotonic() < deadline:
        ok, last_detail = _service_health(port)
        if ok:
            return True, last_detail
        time.sleep(interval)
    return False, last_detail


def _require_service_health(
    port: int,
    *,
    manager: str,
    timeout: float = SERVICE_HEALTH_TIMEOUT,
) -> None:
    """Raise when a service manager accepted start but the gateway stayed down."""
    ok, detail = _wait_for_service_health(port, timeout=timeout)
    if ok:
        return
    raise RuntimeError(
        f"{manager} accepted the start request, but the gateway did not become "
        f"healthy on 127.0.0.1:{port} within {timeout:.0f}s ({detail}). "
        "Run 'flowly service status' and 'flowly service logs --no-follow'."
    )


def _port_listener_pids(port: int) -> list[int]:
    """PIDs listening on ``port`` — READ-ONLY, never kills. Cross-platform.

    Used for status/diagnostics. Empty list on any failure (best-effort).
    """
    system = platform.system().lower()
    pids: list[int] = []
    try:
        if system in ("darwin", "linux"):
            r = subprocess.run(
                ["lsof", "-ti", f":{port}", "-sTCP:LISTEN"],
                capture_output=True, text=True, timeout=5,
            )
            pids = [int(p) for p in r.stdout.split() if p.strip().isdigit()]
        elif system == "windows":
            r = subprocess.run(
                ["netstat", "-ano"], capture_output=True, text=True, timeout=5,
            )
            for line in r.stdout.splitlines():
                if f":{port}" in line and "LISTENING" in line.upper():
                    parts = line.split()
                    if parts and parts[-1].isdigit():
                        pids.append(int(parts[-1]))
    except Exception:
        pass
    return sorted(set(pids))


def _print_port_diagnostics(port: int, *, installed: bool, service_running: bool) -> None:
    """Show what holds the gateway port + warn on a process/service mismatch.

    READ-ONLY: never kills anything. Flowly Desktop and a manual ``flowly
    gateway`` legitimately hold the port WITHOUT the service, so we only warn
    and tell the user how to resolve it — we never act on their behalf.
    """
    pids = _port_listener_pids(port)
    if not pids:
        console.print(f"Port {port}: [dim]free — nothing listening[/dim]")
        return
    console.print(f"Port {port}: [green]in use[/green] by PID {', '.join(map(str, pids))}")
    if installed and not service_running:
        console.print(
            f"  [yellow]⚠ A gateway is running, but NOT via the installed service[/yellow] "
            f"[dim](a manual `flowly gateway`, or Flowly Desktop).[/dim]"
        )
        console.print(
            f"  [dim]To let the service manage it:[/dim] "
            f"[cyan]flowly service stop[/cyan] [dim]then[/dim] [cyan]flowly service start[/cyan]"
        )


def _kill_gateway_on_port(port: int, wait: float = 2.0) -> bool:
    """Kill any process listening on the gateway port. Returns True if killed."""
    system = platform.system().lower()
    try:
        if system == "darwin" or system == "linux":
            result = subprocess.run(
                ["lsof", "-ti", f":{port}", "-sTCP:LISTEN"],
                capture_output=True, text=True, timeout=5,
            )
            pids = [int(p) for p in result.stdout.strip().split("\n") if p.strip()]
            for pid in pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            if pids:
                import time
                time.sleep(wait)
                # SIGKILL any survivors
                for pid in pids:
                    try:
                        os.kill(pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                return True
        elif system == "windows":
            result = subprocess.run(
                ["netstat", "-ano"], capture_output=True, text=True, timeout=5,
            )
            for line in result.stdout.splitlines():
                if f":{port}" in line and "LISTENING" in line:
                    pid = int(line.strip().split()[-1])
                    subprocess.run(
                        ["taskkill", "/pid", str(pid), "/T", "/F"],
                        capture_output=True, timeout=5,
                    )
                    return True
    except Exception:
        pass
    return False


def _configured_gateway_port() -> int:
    """``config.gateway.port``: what a service without ``--port`` binds."""
    try:
        from flowly.config.loader import load_config

        return int(load_config().gateway.port or 18790)
    except Exception:
        return 18790


def _extract_port_from_plist(plist_path: Path) -> int:
    if not plist_path.exists():
        return _configured_gateway_port()
    try:
        raw = plist_path.read_bytes()
        data = plistlib.loads(raw)
        args = data.get("ProgramArguments", [])
        if "--port" in args:
            idx = args.index("--port")
            if idx + 1 < len(args):
                return int(args[idx + 1])
    except Exception:
        pass
    return _configured_gateway_port()


def _extract_port_from_unit(unit_path: Path) -> int:
    if not unit_path.exists():
        return _configured_gateway_port()
    try:
        content = unit_path.read_text(encoding="utf-8")
    except Exception:
        return _configured_gateway_port()
    marker = "--port"
    if marker not in content:
        return _configured_gateway_port()
    try:
        after = content.split(marker, 1)[1].strip()
        return int(after.split()[0])
    except Exception:
        return _configured_gateway_port()


def _extract_port_from_win_xml(xml_path: Path) -> int:
    """Extract --port from the Windows task's companion supervisor script.

    The Task Scheduler XML launches only ``wscript.exe <supervisor.vbs>``;
    the actual gateway argv (and therefore ``--port``) lives in that VBS file.
    Fall back to the XML for compatibility with older generated artifacts.
    """
    candidates = (xml_path.with_suffix(".vbs"), xml_path)
    content = ""
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            if candidate.suffix.lower() == ".vbs":
                content = windows_service_files.read_script(candidate)
            else:
                content = candidate.read_text(encoding="utf-16")
        except Exception:
            continue
        if "--port" in content:
            break
    match = re.search(r"--port\s+[\"']?(\d+)", content)
    return int(match.group(1)) if match else _configured_gateway_port()


class _LaunchctlCommandError(RuntimeError):
    """A launchctl failure whose numeric exit code callers must classify."""

    def __init__(self, args: list[str], proc: subprocess.CompletedProcess[str]):
        self.returncode = proc.returncode
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        super().__init__(f"{' '.join(args)} failed: {detail}")


def _raise_launchctl_error(
    args: list[str], proc: subprocess.CompletedProcess[str],
) -> None:
    if proc.returncode != 0:
        raise _LaunchctlCommandError(args, proc)


def _launchd_domain(label: str = DEFAULT_SERVICE_LABEL) -> str:
    """Resolve the launchd domain that owns (or should own) this user agent.

    Aqua sessions normally use ``gui/<uid>`` while SSH/background sessions
    may only expose ``user/<uid>``. Probe both for an existing registration,
    then use ``launchctl managername`` to choose the fresh-install domain.
    """
    uid = os.getuid()
    gui_domain = f"gui/{uid}"
    user_domain = f"user/{uid}"
    for domain in (gui_domain, user_domain):
        try:
            if _run_cmd(
                ["launchctl", "print", f"{domain}/{label}"],
                check=False,
            ).returncode == 0:
                return domain
        except (OSError, subprocess.TimeoutExpired):
            pass

    try:
        manager = _run_cmd(["launchctl", "managername"], check=False)
        if manager.returncode == 0 and "Aqua" in (manager.stdout or ""):
            return gui_domain
    except (OSError, subprocess.TimeoutExpired):
        pass
    return user_domain


def _launchd_target(label: str, domain: str | None = None) -> str:
    return f"{domain or _launchd_domain(label)}/{label}"


def _launchd_loaded(label: str, domain: str | None = None) -> bool:
    """Return whether the job is registered in the selected user domain."""
    return _run_cmd(
        ["launchctl", "print", _launchd_target(label, domain)],
        check=False,
    ).returncode == 0


def _launchctl_bootstrap(domain: str, label: str, plist_path: Path) -> None:
    """Bootstrap once, recovering an EIO caused by a stale registration."""
    args = ["launchctl", "bootstrap", domain, str(plist_path)]
    proc = _run_cmd(args, check=False)
    if proc.returncode == 0:
        return
    if proc.returncode != _LAUNCHD_BOOTSTRAP_EIO:
        _raise_launchctl_error(args, proc)
        return

    # launchctl uses exit 5 both for a stale label and for a genuinely
    # unavailable domain. A best-effort bootout disambiguates the two.
    _run_cmd(
        ["launchctl", "bootout", _launchd_target(label, domain)],
        check=False,
    )
    retry = _run_cmd(args, check=False)
    _raise_launchctl_error(args, retry)


def _launchd_fallback_marker_path(label: str) -> Path:
    from flowly.profile import get_flowly_home

    safe_label = re.sub(r"[^A-Za-z0-9_.-]", "_", label)
    return get_flowly_home() / f".{safe_label}.launchd-fallback"


def _read_launchd_fallback_pid(label: str) -> int | None:
    try:
        value = _launchd_fallback_marker_path(label).read_text(encoding="utf-8").strip()
        pid = int(value)
        return pid if pid > 0 else None
    except (OSError, TypeError, ValueError):
        return None


def _launchd_fallback_process_running(label: str) -> tuple[bool, int | None]:
    pid = _read_launchd_fallback_pid(label)
    if pid is None:
        return False, None
    from flowly.pid_alive import pid_alive

    return pid_alive(pid), pid


def _clear_launchd_fallback_marker(label: str) -> None:
    try:
        _launchd_fallback_marker_path(label).unlink(missing_ok=True)
    except OSError:
        pass


def _spawn_detached_launchd_fallback(label: str, plist_path: Path) -> int:
    """Run the plist command detached when launchd cannot supervise it."""
    try:
        plist_obj = plistlib.loads(plist_path.read_bytes())
        argv = [str(part) for part in (plist_obj.get("ProgramArguments") or [])]
        if not argv:
            raise RuntimeError(f"launchd plist has no ProgramArguments: {plist_path}")

        environment = os.environ.copy()
        environment.update({
            str(key): str(value)
            for key, value in (plist_obj.get("EnvironmentVariables") or {}).items()
        })
        working_dir = Path(plist_obj.get("WorkingDirectory") or Path.home())
        if not working_dir.is_dir():
            working_dir = Path.home()

        stdout_path = Path(
            plist_obj.get("StandardOutPath")
            or (_get_log_dir() / "flowly-gateway.out.log")
        )
        stderr_path = Path(
            plist_obj.get("StandardErrorPath")
            or (_get_log_dir() / "flowly-gateway.err.log")
        )
        stdout_path.parent.mkdir(parents=True, exist_ok=True)
        stderr_path.parent.mkdir(parents=True, exist_ok=True)

        with stdout_path.open("ab") as stdout_file, stderr_path.open("ab") as stderr_file:
            proc = subprocess.Popen(
                argv,
                cwd=str(working_dir),
                env=environment,
                stdin=subprocess.DEVNULL,
                stdout=stdout_file,
                stderr=stderr_file,
                start_new_session=True,
            )
    except (OSError, plistlib.InvalidFileException) as exc:
        raise RuntimeError(
            f"launchd failed and the detached gateway fallback could not start: {exc}"
        ) from exc

    marker = _launchd_fallback_marker_path(label)
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(f"{proc.pid}\n", encoding="utf-8")
    except OSError:
        pass
    return proc.pid


def _launchd_fallback_to_detached(
    label: str, plist_path: Path, reason: str,
) -> str:
    pid = _spawn_detached_launchd_fallback(label, plist_path)
    console.print(
        f"[yellow]⚠ launchd could not supervise {label} ({reason}).[/yellow]"
    )
    console.print(
        f"[green]✓[/green] Started gateway as a detached background fallback "
        f"(PID {pid})."
    )
    console.print(
        "[yellow]It will NOT auto-start at login or auto-restart after a crash.[/yellow]"
    )
    return _LAUNCHD_MODE_DETACHED


def _start_launchd_service(
    label: str,
    plist_path: Path,
    *,
    domain: str | None = None,
) -> str:
    """Start a launch agent, recovering from launchctl EIO with a detached fallback."""
    resolved_domain = domain or _launchd_domain(label)
    target = _launchd_target(label, resolved_domain)

    enable_args = ["launchctl", "enable", target]
    enable = _run_cmd(enable_args, check=False)
    if (
        enable.returncode != 0
        and enable.returncode not in _LAUNCHD_UNSUPPORTED_EXIT_CODES
    ):
        _raise_launchctl_error(enable_args, enable)

    if _launchd_loaded(label, resolved_domain):
        kickstart_args = ["launchctl", "kickstart", "-k", target]
        kickstart = _run_cmd(kickstart_args, check=False)
        if kickstart.returncode == 0:
            _clear_launchd_fallback_marker(label)
            return _LAUNCHD_MODE_MANAGED
        if kickstart.returncode not in _LAUNCHD_UNLOADED_EXIT_CODES:
            if kickstart.returncode in _LAUNCHD_UNSUPPORTED_EXIT_CODES:
                return _launchd_fallback_to_detached(
                    label, plist_path, f"launchctl exit {kickstart.returncode}",
                )
            _raise_launchctl_error(kickstart_args, kickstart)

    try:
        _launchctl_bootstrap(resolved_domain, label, plist_path)
    except _LaunchctlCommandError as exc:
        if exc.returncode not in _LAUNCHD_UNSUPPORTED_EXIT_CODES:
            raise
        return _launchd_fallback_to_detached(
            label, plist_path, f"launchctl bootstrap exit {exc.returncode}",
        )

    # A zero bootstrap exit is not enough: verify the label is registered.
    if not _launchd_loaded(label, resolved_domain):
        return _launchd_fallback_to_detached(
            label, plist_path, "bootstrap returned success but the job was not registered",
        )

    _clear_launchd_fallback_marker(label)
    return _LAUNCHD_MODE_MANAGED


def _remaining_service_health_timeout(started_at: float) -> float:
    """Keep CLI startup verification inside Desktop's 30-second kill window."""
    remaining = SERVICE_START_TOTAL_BUDGET - (time.monotonic() - started_at)
    return max(1.0, min(SERVICE_HEALTH_TIMEOUT, remaining))


def _windows_startup_launcher(label: str) -> Path:
    startup_dir = (
        Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup"
    )
    return startup_dir / f"{label}.cmd"


def _start_windows_fallback(label: str, win_xml: Path) -> None:
    """Start the no-admin Startup-folder supervisor immediately."""
    vbs_path = win_xml.parent / f"{label}.vbs"
    startup_cmd = _windows_startup_launcher(label)
    if not startup_cmd.exists() or not vbs_path.exists():
        raise RuntimeError(
            "Task Scheduler task was not found and the Startup-folder fallback "
            "is incomplete. Run 'flowly service install --start' first."
        )
    subprocess.Popen(
        ["wscript.exe", str(vbs_path)],
        creationflags=0x00000008 | 0x00000200,  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    )


def _service_env_base(flowly_home: str, runtime_cwd: str) -> dict[str, str]:
    """Env vars common to every platform's service definition.

    ``FLOWLY_HOME`` is written explicitly so the service resolves the
    right profile regardless of its WorkingDirectory (which is now a
    stable home, not the install-time cwd). ``FLOWLY_CWD`` is added only
    when the operator passed ``--cwd``.
    """
    env = {"FLOWLY_HOME": flowly_home}
    if runtime_cwd:
        env["FLOWLY_CWD"] = runtime_cwd
    return env


def _build_mac_plist_obj(
    *, label: str, argv: list[str], flowly_home: str, runtime_cwd: str,
) -> dict:
    """Build the launchd plist dict. Pure — no filesystem/launchctl."""
    env = {
        "PATH": _strip_control_chars(os.environ.get("PATH", "")),
        "PYTHONUNBUFFERED": "1",
        # Force UTF-8 stdio so Rich/Typer can write unicode (e.g. the
        # checkmark character) to the launchd-owned log files, which
        # are non-TTY and default to ASCII on macOS.
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUTF8": "1",
        "LC_ALL": "en_US.UTF-8",
        "LANG": "en_US.UTF-8",
    }
    env.update(_service_env_base(flowly_home, runtime_cwd))
    return {
        "Label": label,
        "ProgramArguments": argv,
        "RunAtLoad": True,
        "KeepAlive": True,
        "LimitLoadToSessionType": "Aqua",
        "ProcessType": "Interactive",
        # Stable home, NOT Path.cwd(): never capture the install-time
        # directory — subprocess cwd is owned by runtime_cwd resolution.
        "WorkingDirectory": str(Path.home()),
        "StandardOutPath": str(_get_log_dir() / "flowly-gateway.out.log"),
        "StandardErrorPath": str(_get_log_dir() / "flowly-gateway.err.log"),
        "EnvironmentVariables": env,
    }


def _build_linux_unit(
    *, exec_line: str, flowly_home: str, runtime_cwd: str,
) -> str:
    """Build the systemd user unit text. Pure."""
    env_lines = ["Environment=PYTHONUNBUFFERED=1"]
    for key, val in _service_env_base(flowly_home, runtime_cwd).items():
        env_lines.append(f"Environment={key}={val}")
    env_block = "\n".join(env_lines)
    return textwrap.dedent(
        f"""\
        [Unit]
        Description=Flowly Gateway Service
        After=network.target
        # Never give up restarting: systemd's default start-rate limiter
        # (5 starts / 10s) would push the unit into a permanent `failed`
        # state on a quick early crash-loop, and Restart=always then stops
        # helping. 0 disables that limiter so the gateway always comes back.
        StartLimitIntervalSec=0

        [Service]
        Type=simple
        ExecStart={exec_line}
        Restart=always
        RestartSec=3
        WorkingDirectory={Path.home()}
        {env_block}
        StandardOutput=append:{_get_log_dir() / "flowly-gateway.out.log"}
        StandardError=append:{_get_log_dir() / "flowly-gateway.err.log"}

        [Install]
        WantedBy=default.target
        """
    )


def _provider_configured() -> bool:
    """True if an LLM provider is usable right now.

    The gateway exits non-zero at boot when no provider is configured
    (see ``flowly gateway``). Under launchd/systemd that turns into a
    crash-restart loop. We preflight the same check so service commands
    can refuse to *start* an unconfigured gateway — the unit still gets
    installed so it's ready the moment ``flowly setup`` is done.

    Shares :func:`provider_readiness` with onboarding so the screen that
    says "you're set up" and this preflight can never disagree.
    """
    from flowly.integrations.active_provider import provider_readiness

    return provider_readiness().ready


#: Every service's gateway runs with it (``flowly gateway --wait-for-provider``).
WAIT_FOR_PROVIDER_FLAG = "--wait-for-provider"


def _note_waiting_for_provider() -> None:
    console.print(
        "[yellow]No model provider yet:[/yellow] the agent starts and waits for one.\n"
        "  [cyan]flowly login[/]   [dim]— sign in to Flowly[/]\n"
        "  [cyan]flowly setup[/]   [dim]— or connect your own provider[/]"
    )


def _service_waits_for_provider(label: str) -> bool:
    """Whether the installed service's gateway starts with no provider (installed by
    a Core that passes ``--wait-for-provider``); one installed before would crash-loop."""
    mac_plist, linux_unit, win_xml = _service_paths(label)
    candidates = [mac_plist, linux_unit, win_xml]
    if win_xml is not None:
        candidates.append(win_xml.with_suffix(".vbs"))
    for path in candidates:
        try:
            if path is None or not path.exists():
                continue
            if path.suffix.lower() == ".vbs":
                text = windows_service_files.read_script(path, errors="ignore")
            else:
                text = path.read_text(encoding="utf-8", errors="ignore")
            if WAIT_FOR_PROVIDER_FLAG in text:
                return True
        except OSError:
            continue
    return False


def _warn_no_provider(action: str) -> None:
    from flowly.integrations.active_provider import provider_readiness

    if provider_readiness().has_account:
        # Signed in, but no credential landed — sending this user to
        # `flowly setup` to "pick a provider" reads as though the sign-in
        # they just completed didn't count. Point at the actual repair.
        console.print(
            f"[yellow]Signed in, but no usable credential yet — not {action}.[/yellow]\n"
            "The account key hasn't reached this machine, so the gateway has "
            "nothing to call. Retry it, then start the service:"
        )
        console.print(
            "  [cyan]flowly login[/]            [dim]— reissue the account key[/]"
        )
        console.print(
            "  [cyan]flowly service start[/]    [dim]— start once it lands[/]"
        )
        return
    console.print(
        f"[yellow]No LLM provider configured — not {action}.[/yellow]\n"
        "The gateway would crash-loop without one. Configure a provider, "
        "then start the service:"
    )
    console.print(
        "  [cyan]flowly setup[/]            [dim]— pick a provider[/]"
    )
    console.print(
        "  [cyan]flowly service start[/]    [dim]— start once configured[/]"
    )


def _detect_public_ip() -> str:
    """Best-effort public IP of this host, for the post-install hint.

    When the gateway binds 0.0.0.0 we can't know the reachable address from
    the socket alone (a VPS sits behind cloud NAT), so we ask a couple of
    well-known echo endpoints. Short timeout; returns "" on any failure so the
    install never blocks or errors on a missing/filtered network.
    """
    for url in ("https://api.ipify.org", "https://ifconfig.me/ip", "https://icanhazip.com"):
        try:
            with urllib.request.urlopen(url, timeout=3) as resp:  # noqa: S310 — fixed https hosts
                ip = (resp.read().decode("utf-8") or "").strip()
            # Reject anything that isn't a plausible bare IPv4/IPv6 literal.
            if ip and len(ip) <= 45 and all(c in "0123456789abcdefABCDEF.:" for c in ip):
                return ip
        except Exception:
            continue
    return ""


def _print_connect_info(host: str, port: int, token: str, tls_mode: str) -> None:
    """The values (and the gateway's key) an app pairs with: a local terminal only."""
    from flowly.gateway.remote_info import connect_block, detect_lan_ip
    from flowly.gateway.tls import pairing_pin

    bind_all = host in ("0.0.0.0", "::")
    console.print("\n[bold yellow]Remote access[/bold yellow] — pair an app with this gateway:")
    lines, _ = connect_block({
        "host": host, "port": port, "token": token,
        "pin": pairing_pin(tls_mode, host),
        "lan_ip": detect_lan_ip() if bind_all else "",
        "public_ip": _detect_public_ip() if bind_all else "",
    })
    for line in lines:
        console.print(line)
    console.print(
        f"\n[dim]Keep the token secret (a new one: `flowly service rotate-token`). "
        f"Allow inbound TCP {port} in the firewall.[/dim]\n"
    )


_VBS_RUN = re.compile(r'(sh\.Run\s+")((?:""|[^"])*)("\s*,)', re.IGNORECASE)
# A Windows command line's `--token <value>` (list2cmdline quotes a value with spaces or quotes).
_WINDOWS_TOKEN_ARG = re.compile(r'\s--token(?:=|\s+)(?:"(?:\\.|[^"])*"|\S+)')


def _without_token_argv(argv: list[str]) -> list[str]:
    out: list[str] = []
    skip = False
    for arg in argv:
        if skip:
            skip = False
            continue
        if arg == "--token":
            skip = True
            continue
        if arg.startswith("--token="):
            continue
        out.append(arg)
    return out


def _drop_baked_token(label: str) -> bool:
    """Take a ``--token`` an older ``service install`` put on the service's
    command line off it (the gateway then reads config.json). True when the
    definition changed: the service must be loaded again for it to count."""
    mac_plist, linux_unit, win_xml = _service_paths(label)
    system = platform.system().lower()
    if system == "darwin" and mac_plist and mac_plist.exists():
        payload = plistlib.loads(mac_plist.read_bytes())
        argv = [str(item) for item in payload.get("ProgramArguments", [])]
        kept = _without_token_argv(argv)
        if kept == argv:
            return False
        payload["ProgramArguments"] = kept
        mac_plist.write_bytes(plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=False))
        return True
    if system == "linux" and linux_unit and linux_unit.exists():
        lines = linux_unit.read_text(encoding="utf-8").splitlines(keepends=True)
        changed = False
        for index, line in enumerate(lines):
            if not line.startswith("ExecStart="):
                continue
            argv = shlex.split(line.split("=", 1)[1])
            kept = _without_token_argv(argv)
            if kept != argv:
                ending = "\n" if line.endswith("\n") else ""
                lines[index] = f"ExecStart={shlex.join(kept)}{ending}"
                changed = True
        if changed:
            linux_unit.write_text("".join(lines), encoding="utf-8")
        return changed
    if system == "windows" and win_xml:
        vbs = win_xml.parent / f"{label}.vbs"
        if not vbs.exists():
            return False
        # Read as bytes, so the launcher's CRLF line ends stay as they are.
        text = windows_service_files.read_script(vbs)

        def _strip(match: re.Match) -> str:
            command = match.group(2).replace('""', '"')
            command = _WINDOWS_TOKEN_ARG.sub("", command)
            return match.group(1) + command.replace('"', '""') + match.group(3)

        updated = _VBS_RUN.sub(_strip, text)
        if updated == text:
            return False
        # Written back in the encoding Windows Script Host reads Unicode in (a UTF-8
        # supervisor from before Core 4.1 is converted on the way).
        windows_service_files.write_script(vbs, updated)
        return True
    return False


def _service_installed(label: str) -> bool:
    mac_plist, linux_unit, win_xml = _service_paths(label)
    return any(path is not None and path.exists() for path in (mac_plist, linux_unit, win_xml))


def _ensure_linger_linux() -> None:
    """Enable systemd-user *linger* so the gateway keeps running after you log
    out — and starts on boot.

    A ``systemctl --user`` service lives under the user's systemd instance
    (``user@<uid>.service``). With linger OFF, that instance is torn down when
    the user's last login session ends, taking every --user service (the
    gateway) with it — so the bot dies a while after you close SSH, and
    ``Restart=always`` can't help because it's the whole manager going away, not
    the service crashing. ``loginctl enable-linger`` keeps the instance alive
    independently of logins. Best-effort: works without sudo when polkit
    permits it; otherwise we print the one-line manual fix and continue.
    """
    if platform.system().lower() != "linux" or not shutil.which("loginctl"):
        return
    import getpass

    username = getpass.getuser()
    try:
        probe = subprocess.run(
            ["loginctl", "show-user", username, "--property=Linger"],
            capture_output=True, text=True, timeout=10, check=False,
        )
        if "Linger=yes" in (probe.stdout or ""):
            return  # already persistent — nothing to do
    except Exception:
        pass  # fall through and try to enable

    try:
        r = subprocess.run(
            ["loginctl", "enable-linger", username],
            capture_output=True, text=True, timeout=30, check=False,
        )
    except Exception as exc:
        console.print(f"[yellow]Could not enable linger ({exc}).[/yellow]")
        console.print(f"[dim]Without it the service stops when you log out. Fix: sudo loginctl enable-linger {username}[/dim]")
        return

    if r.returncode == 0:
        console.print(f"[green]✓[/green] Enabled linger for [bold]{username}[/bold] — service survives logout and reboots")
    else:
        detail = (r.stderr or r.stdout or f"exit {r.returncode}").strip()
        console.print(f"[yellow]Could not enable linger: {detail}[/yellow]")
        console.print(f"[dim]Without it the service stops when you log out. Fix: sudo loginctl enable-linger {username}[/dim]")


@service_app.command("install")
def service_install(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
    port: int = typer.Option(0, "--port", "-p", help="Gateway port baked into the service. Omit to follow config.gateway.port (default 18790)."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Enable gateway verbose mode"),
    start: bool = typer.Option(True, "--start/--no-start", help="Start service after install"),
    force: bool = typer.Option(False, "--force", "-f", help="(No longer required — install is idempotent and reinstalls cleanly. Kept for back-compat.)"),
    persona: str = typer.Option("", "--persona", help="Bot persona (default, jarvis, pirate, samurai, casual, professor, butler, friday)"),
    cwd: str = typer.Option("", "--cwd", help="Pin the gateway's runtime working directory (absolute, existing). Writes FLOWLY_CWD; omit to use config/workspace."),
    host: str = typer.Option("", "--host", help="Bind address baked into the service. Use 0.0.0.0 (or the VPS IP) to accept remote desktop clients; omit for local-only (127.0.0.1)."),
    remote: bool = typer.Option(False, "--remote", help="Accept connections from your phone / other devices — plain-language alias for --host 0.0.0.0 (a token is ensured automatically)."),
    token: str = typer.Option("", "--token", help="Remote-access token to use (saved in config.json, never on the service's command line). Omit to keep the saved one, or get a new one for a first remote bind."),
):
    """Install background service for flowly gateway."""
    from flowly.profile import get_flowly_home
    from flowly.runtime_cwd import validate_cwd

    flowly_home = str(get_flowly_home())
    runtime_cwd = ""
    if cwd:
        validated = validate_cwd(cwd, require_absolute=True)
        if validated is None:
            console.print(f"[red]--cwd is not an existing absolute directory: {cwd}[/red]")
            raise typer.Exit(1)
        runtime_cwd = str(validated)

    start_requested = bool(start)
    skipped_start_no_provider = False

    # A service runs `flowly gateway --wait-for-provider`: with no provider yet
    # it starts anyway and takes one when its owner signs in, so it never
    # crash-loops and Flowly Desktop can install it before the sign-in.
    if start and not _provider_configured():
        _note_waiting_for_provider()

    mac_plist, linux_unit, win_xml = _service_paths(label)
    exec_argv = _resolve_flowly_exec_argv()
    system = platform.system().lower()

    # Build the `flowly gateway …` argv suffix ONCE so every platform's service
    # definition is identical. --host is baked into the unit's ExecStart so the
    # *running service* binds the right address, and persisted too, so a manual
    # restart matches. The token is NOT: a service's command line is readable
    # by anyone on the machine (ps, the plist in LaunchAgents), so it lives in
    # config.json (owner-only) alone and the gateway reads it from there.
    # Without --port the service follows config.gateway.port on every start,
    # so the port this agent settled on (another user of this computer may
    # hold the default) is one value that every reader agrees on.
    gateway_args = ["gateway", "--port", str(port)] if port else ["gateway"]
    gateway_args.append(WAIT_FOR_PROVIDER_FLAG)
    if not port:
        from flowly.cli.gateway_cmd import _leave_another_users_port

        port = _leave_another_users_port(_configured_gateway_port())

    # Resolve host + token the SAME way `flowly gateway` does. A background
    # service can't print an auto-generated token on first bind where you'd
    # see it (its stdout goes to the service log), so when you expose the
    # gateway remotely (--host 0.0.0.0 / a public IP) WITHOUT a token, we
    # generate one HERE, bake it into the unit, persist it, and print it below
    # — that's the credential you type into the desktop.
    from flowly.gateway.auth import generate_gateway_token, is_loopback_host
    from flowly.config.loader import load_config, save_config

    try:
        _cfg = load_config()
    except Exception:
        _cfg = None

    # --remote is the friendly alias for --host 0.0.0.0; explicit --host wins.
    if host.strip():
        effective_host = host.strip()
    elif remote:
        effective_host = "0.0.0.0"
    else:
        effective_host = _cfg.gateway.host if _cfg else "127.0.0.1"
    auth_token = token.strip() if token.strip() else ((_cfg.gateway.token or "").strip() if _cfg else "")
    remote_exposed = not is_loopback_host(effective_host)
    if remote_exposed and not auth_token:
        auth_token = generate_gateway_token()

    if host.strip():
        gateway_args += ["--host", effective_host]
    if verbose:
        gateway_args.append("--verbose")
    if persona:
        gateway_args += ["--persona", persona]

    if host.strip() or auth_token:
        if _cfg is None:
            # The token reaches the gateway through config.json only: without
            # it a remote service would start with a token nobody was shown.
            console.print("[red]Could not read config.json, so the gateway's address and token cannot be saved.[/red]")
            raise typer.Exit(1)
        try:
            if host.strip():
                _cfg.gateway.host = effective_host
            if auth_token:
                _cfg.gateway.token = auth_token
            save_config(_cfg)
        except Exception as e:
            console.print(f"[red]Could not save the gateway's address and token: {e}[/red]")
            raise typer.Exit(1)

    # Hand the user the exact values to pair an app with. Printed BEFORE the
    # platform install so it's never lost behind a long install trace.
    if remote_exposed and auth_token:
        _print_connect_info(effective_host, port, auth_token, _cfg.gateway.tls)

    if system == "darwin" and mac_plist:
        launchd_started_at = time.monotonic()
        mac_plist.parent.mkdir(parents=True, exist_ok=True)
        if mac_plist.exists():
            console.print(f"[dim]Reinstalling — service already present ({mac_plist}).[/dim]")

        argv = exec_argv + list(gateway_args)
        plist_obj = _build_mac_plist_obj(
            label=label, argv=argv, flowly_home=flowly_home, runtime_cwd=runtime_cwd,
        )
        mac_plist.write_bytes(plistlib.dumps(plist_obj, fmt=plistlib.FMT_XML, sort_keys=False))

        try:
            domain = _launchd_domain(label)
            # Remove any previous loaded definition before installing the
            # freshly written one. A clean machine has no job to boot out;
            # a real bootout failure on a reinstall must not be hidden.
            if _launchd_loaded(label, domain):
                _run_cmd(["launchctl", "bootout", _launchd_target(label, domain)])
            launch_mode = _LAUNCHD_MODE_MANAGED
            if start:
                launch_mode = _start_launchd_service(
                    label, mac_plist, domain=domain,
                )
                manager = (
                    "launchd"
                    if launch_mode == _LAUNCHD_MODE_MANAGED
                    else "detached launchd fallback"
                )
                _require_service_health(
                    port,
                    manager=manager,
                    timeout=_remaining_service_health_timeout(launchd_started_at),
                )
        except Exception as e:
            console.print(f"[red]Service install failed: {e}[/red]")
            raise typer.Exit(1)

        if start and launch_mode == _LAUNCHD_MODE_DETACHED:
            console.print(
                f"[yellow]Installed launchd definition, but macOS did not load "
                f"the service: {label}[/yellow]"
            )
            console.print(
                "[dim]The verified gateway process is running in degraded mode.[/dim]"
            )
        else:
            console.print(f"[green]✓[/green] Installed launchd service: {label}")
        console.print(f"[dim]File: {mac_plist}[/dim]")
        if start_requested and skipped_start_no_provider:
            raise typer.Exit(1)
        return

    if system == "linux" and linux_unit:
        linux_unit.parent.mkdir(parents=True, exist_ok=True)
        if linux_unit.exists():
            console.print(f"[dim]Reinstalling — service already present ({linux_unit}).[/dim]")

        argv = exec_argv + list(gateway_args)
        exec_line = shlex.join(argv)
        unit_content = _build_linux_unit(
            exec_line=exec_line, flowly_home=flowly_home, runtime_cwd=runtime_cwd,
        )
        linux_unit.write_text(unit_content, encoding="utf-8")

        try:
            # Persist the user systemd instance FIRST, so the service we enable
            # below isn't torn down when this login session ends.
            _ensure_linger_linux()
            _run_cmd(["systemctl", "--user", "daemon-reload"])
            _run_cmd(["systemctl", "--user", "enable", label])
            if start:
                _run_cmd(["systemctl", "--user", "restart", label])
                _require_service_health(port, manager="systemd")
        except Exception as e:
            console.print(f"[red]Service install failed: {e}[/red]")
            console.print("[dim]Tip: Ensure user systemd is available (login session).[/dim]")
            raise typer.Exit(1)

        console.print(f"[green]✓[/green] Installed systemd user service: {label}")
        console.print(f"[dim]File: {linux_unit}[/dim]")
        if start_requested and skipped_start_no_provider:
            raise typer.Exit(1)
        return

    if system == "windows" and win_xml:
        # Task Scheduler creation may need elevation, but we no longer refuse up
        # front: we try schtasks and, if it's denied / locked down / wedged,
        # fall back to a Startup-folder launcher (below) that needs no admin.
        if not _is_windows_admin():
            console.print(
                "[dim]Not elevated — will fall back to the Startup folder if "
                "Task Scheduler denies the task (no admin needed).[/dim]"
            )

        win_xml.parent.mkdir(parents=True, exist_ok=True)
        if win_xml.exists():
            console.print(f"[dim]Reinstalling — service already present ({win_xml}).[/dim]")

        log_dir = _get_log_dir()
        argv = exec_argv + list(gateway_args)

        # Full gateway command line with CreateProcess-correct quoting. The
        # supervisor below runs THIS directly — no cmd.exe in the chain.
        gateway_cmdline = subprocess.list2cmdline(argv)
        # Stable home, NOT Path.cwd(): never capture the install-time dir.
        working_dir = str(Path.home())
        stop_flag = win_xml.parent / f"{label}.stop"

        # Escape XML special characters in dynamic values (task XML below).
        def _xml_escape(s: str) -> str:
            return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")

        def _vbs_str(s: str) -> str:
            # VBScript string literal: an embedded double-quote is doubled.
            return '"' + str(s).replace('"', '""') + '"'

        # Console-less supervisor launcher (a .vbs run by wscript.exe).
        #
        # Why a supervisor LOOP instead of fire-and-forget:
        #  * `sh.Run(cmd, 0, False)` returns instantly, so Task Scheduler marks
        #    the task "finished OK" and stops watching — when the gateway later
        #    crashes, RestartOnFailure can't fire and it stays down for hours.
        #    The loop keeps wscript alive AS the task's action: when the gateway
        #    exits (a crash, OR a logon CTRL_CLOSE reap) it relaunches it.
        #  * No cmd.exe anywhere: cmd allocates a console, and on logon Windows
        #    broadcasts CTRL_CLOSE to console groups, reaping a console-bound
        #    gateway with 0xC000013A (which Task Scheduler reads as "cancelled",
        #    not a failure). wscript is GUI-subsystem (no console), so the
        #    supervisor itself is immune and brings the gateway back.
        #  * Logs: `flowly gateway` already writes a rotating
        #    ~/.flowly/logs/gateway.log, so we no longer need a cmd `>>` redirect.
        #  * A stop-flag file lets `flowly service stop` end the loop cleanly even
        #    on the Startup-folder fallback (which schtasks /end can't reach).
        vbs_lines = [
            "' Flowly Gateway supervisor — console-less, auto-restart on exit.",
            "Option Explicit",
            "Dim sh, fso, env, stopFlag, t0, dur, backoff",
            'Set sh = CreateObject("WScript.Shell")',
            'Set fso = CreateObject("Scripting.FileSystemObject")',
            'Set env = sh.Environment("PROCESS")',
            'env.Item("PYTHONUTF8") = "1"',
            f'env.Item("FLOWLY_HOME") = {_vbs_str(flowly_home)}',
        ]
        if runtime_cwd:
            vbs_lines.append(f'env.Item("FLOWLY_CWD") = {_vbs_str(runtime_cwd)}')
        vbs_lines += [
            f"sh.CurrentDirectory = {_vbs_str(working_dir)}",
            f"stopFlag = {_vbs_str(str(stop_flag))}",
            "backoff = 3",
            "Do",
            "  If fso.FileExists(stopFlag) Then Exit Do",
            "  t0 = Timer",
            f"  sh.Run {_vbs_str(gateway_cmdline)}, 0, True",
            "  If fso.FileExists(stopFlag) Then Exit Do",
            "  dur = Timer - t0",
            "  If dur < 0 Then dur = 99999",      # Timer wraps at midnight
            "  If dur > 60 Then",                  # healthy run → reset backoff
            "    backoff = 3",
            "  ElseIf backoff < 60 Then",          # fast crash → back off
            "    backoff = backoff * 2",
            "  End If",
            "  WScript.Sleep backoff * 1000",
            "Loop",
        ]
        vbs_path = win_xml.parent / f"{label}.vbs"
        # UTF-16LE with a BOM: Windows Script Host reads a file without one in the
        # ANSI code page, which breaks every path under a non-ASCII profile name.
        windows_service_files.write_script(vbs_path, "\r\n".join(vbs_lines) + "\r\n")
        task_command = "wscript.exe"
        task_arguments = f'"{vbs_path}"'

        task_xml = textwrap.dedent(
            f"""\
            <?xml version="1.0" encoding="UTF-16"?>
            <Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
              <RegistrationInfo>
                <Description>Flowly Gateway Service</Description>
              </RegistrationInfo>
              <Triggers>
                <LogonTrigger>
                  <Enabled>true</Enabled>
                  <Delay>PT30S</Delay>
                </LogonTrigger>
              </Triggers>
              <Principals>
                <Principal id="Author">
                  <LogonType>InteractiveToken</LogonType>
                  <RunLevel>LeastPrivilege</RunLevel>
                </Principal>
              </Principals>
              <Settings>
                <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
                <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
                <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
                <AllowHardTerminate>true</AllowHardTerminate>
                <StartWhenAvailable>true</StartWhenAvailable>
                <RunOnlyIfNetworkAvailable>false</RunOnlyIfNetworkAvailable>
                <IdleSettings>
                  <StopOnIdleEnd>false</StopOnIdleEnd>
                  <RestartOnIdle>false</RestartOnIdle>
                </IdleSettings>
                <AllowStartOnDemand>true</AllowStartOnDemand>
                <Enabled>true</Enabled>
                <Hidden>true</Hidden>
                <RestartOnFailure>
                  <Interval>PT1M</Interval>
                  <Count>999</Count>
                </RestartOnFailure>
                <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
              </Settings>
              <Actions Context="Author">
                <Exec>
                  <Command>{_xml_escape(task_command)}</Command>
                  <Arguments>{_xml_escape(task_arguments)}</Arguments>
                  <WorkingDirectory>{_xml_escape(working_dir)}</WorkingDirectory>
                </Exec>
              </Actions>
            </Task>
            """
        )
        win_xml.write_text(task_xml, encoding="utf-16")

        # Fresh start: clear any stop-flag a previous `service stop` left behind,
        # otherwise the supervisor would exit immediately on first launch.
        stop_flag.unlink(missing_ok=True)

        # Try Task Scheduler with a hard timeout (schtasks can wedge on locked-
        # down machines). On any failure, fall back to a Startup-folder .cmd.
        schtasks_ok = False
        try:
            r = subprocess.run(
                ["schtasks", "/create", "/tn", label, "/xml", str(win_xml), "/f"],
                capture_output=True, text=True, timeout=WINDOWS_TASK_CREATE_TIMEOUT,
            )
            schtasks_ok = r.returncode == 0
            if not schtasks_ok:
                detail = (r.stderr or r.stdout or "").strip().splitlines()
                console.print(
                    f"[yellow]Task Scheduler refused ({detail[0][:120] if detail else 'unknown'}) — "
                    f"using the Startup folder instead.[/yellow]"
                )
        except Exception as e:
            console.print(
                f"[yellow]Task Scheduler unavailable ({e}) — using the Startup folder instead.[/yellow]"
            )

        if schtasks_ok:
            # A prior no-admin install may have left this fallback behind.
            # Keeping both would start two supervisor loops at next logon.
            _windows_startup_launcher(label).unlink(missing_ok=True)
            if start:
                try:
                    _run_cmd(["schtasks", "/run", "/tn", label])
                    _require_service_health(port, manager="Task Scheduler")
                except Exception as e:
                    console.print(f"[red]Service install failed: {e}[/red]")
                    raise typer.Exit(1)
            console.print(f"[green]✓[/green] Installed Windows Task Scheduler service: {label}")
            console.print(f"[dim]File: {win_xml}[/dim]")
            console.print(f"[dim]Logs: {log_dir / 'gateway.log'}[/dim]")
            if start_requested and skipped_start_no_provider:
                raise typer.Exit(1)
            return

        # Fallback: a Startup-folder launcher that starts the SAME supervisor
        # .vbs via wscript — no admin, no Task Scheduler, still console-less and
        # auto-restarting. `flowly service stop` reaches it via the stop-flag.
        startup_cmd = _windows_startup_launcher(label)
        startup_cmd.parent.mkdir(parents=True, exist_ok=True)
        # ASCII, naming the supervisor through %USERPROFILE%: cmd.exe reads a batch
        # file in the OEM code page, not UTF-8.
        try:
            launcher = windows_service_files.startup_launcher_text(vbs_path, Path.home())
        except ValueError as e:
            console.print(f"[red]Service install failed: {e}[/red]")
            raise typer.Exit(1)
        startup_cmd.write_bytes(launcher.encode("ascii"))
        console.print(f"[green]✓[/green] Installed Startup-folder launcher (runs at logon): {startup_cmd}")

        if start:
            try:
                _start_windows_fallback(label, win_xml)
                _require_service_health(port, manager="Startup-folder launcher")
                console.print("[green]✓[/green] Gateway started.")
            except Exception as ee:
                console.print(f"[red]Couldn't auto-start: {ee}[/red]")
                raise typer.Exit(1)
        console.print(f"[dim]File: {startup_cmd}[/dim]")
        console.print(f"[dim]Logs: {log_dir / 'gateway.log'}[/dim]")
        if start_requested and skipped_start_no_provider:
            raise typer.Exit(1)
        return

    console.print(f"[red]Unsupported platform for service install: {platform.system()}[/red]")
    raise typer.Exit(1)


@service_app.command("start")
def service_start(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
):
    """Start installed background service."""
    if not _provider_configured():
        if not _service_waits_for_provider(label):
            _warn_no_provider("starting the service")
            raise typer.Exit(1)
        _note_waiting_for_provider()
    mac_plist, linux_unit, win_xml = _service_paths(label)
    system = platform.system().lower()

    if system == "darwin" and mac_plist:
        _port = _extract_port_from_plist(mac_plist)
    elif system == "linux" and linux_unit:
        _port = _extract_port_from_unit(linux_unit)
    elif system == "windows" and win_xml:
        _port = _extract_port_from_win_xml(win_xml)
    else:
        _port = _configured_gateway_port()

    # Don't launch a second gateway: if the port is already held, say so and
    # stop. This is exactly the "multiple gateways / port in use" trap.
    _existing = _port_listener_pids(_port)
    if _existing:
        _healthy, _health_detail = _service_health(_port)
        if not _healthy:
            console.print(
                f"[red]Port {_port} is occupied by PID "
                f"{', '.join(map(str, _existing))}, but the Flowly gateway is "
                f"not healthy ({_health_detail}).[/red]"
            )
            raise typer.Exit(1)
        console.print(
            f"[green]✓[/green] A gateway is already running on port {_port} "
            f"(PID {', '.join(map(str, _existing))})."
        )
        console.print(
            "  [dim]Run[/dim] [cyan]flowly service status[/cyan] [dim]for details, or[/dim] "
            "[cyan]flowly service stop[/cyan] [dim]first to restart cleanly.[/dim]"
        )
        return

    # A unit whose executable no longer exists (installed by a previous,
    # since-retired install) "starts" fine per the service manager but the
    # gateway never comes up — refuse with the fix instead of a false ✓.
    from flowly.integrations.service_control import _stale_exec_hint

    _stale = _stale_exec_hint(label)
    if _stale:
        console.print(f"[red]✗[/red] Can't start: {_stale.lstrip(' —')}")
        raise typer.Exit(1)

    try:
        if system == "darwin" and mac_plist:
            launchd_started_at = time.monotonic()
            if not mac_plist.exists():
                console.print(f"[red]Service not installed: {mac_plist}[/red]")
                raise typer.Exit(1)
            launch_mode = _start_launchd_service(label, mac_plist)
            manager = (
                "launchd"
                if launch_mode == _LAUNCHD_MODE_MANAGED
                else "detached launchd fallback"
            )
            _require_service_health(
                _port,
                manager=manager,
                timeout=_remaining_service_health_timeout(launchd_started_at),
            )
            if launch_mode == _LAUNCHD_MODE_MANAGED:
                console.print(f"[green]✓[/green] Started service {label}")
            else:
                console.print(
                    f"[green]✓[/green] Gateway is healthy via the detached "
                    f"fallback for {label}"
                )
            return
        if system == "linux" and linux_unit:
            if not linux_unit.exists():
                console.print(f"[red]Service not installed: {linux_unit}[/red]")
                raise typer.Exit(1)
            # Ensure linger so the service stays up after this session ends —
            # covers users who only ever run `service start` on an already
            # installed unit (no re-install).
            _ensure_linger_linux()
            # Stopped with --until-start it was disabled: on again, at login too.
            _run_cmd(["systemctl", "--user", "enable", label], check=False)
            _run_cmd(["systemctl", "--user", "start", label])
            _require_service_health(_port, manager="systemd")
            console.print(f"[green]✓[/green] Started service {label}")
            return
        if system == "windows":
            if win_xml and not win_xml.exists():
                console.print("[red]Service not installed. Run 'flowly service install' first.[/red]")
                raise typer.Exit(1)
            if win_xml:
                # Clear the stop-flag so the supervisor loop runs instead of
                # exiting on its first check.
                (win_xml.parent / f"{label}.stop").unlink(missing_ok=True)
            try:
                task = _run_cmd(
                    ["schtasks", "/query", "/tn", label],
                    check=False,
                )
            except Exception:
                task = None
            if task is not None and task.returncode == 0:
                _run_cmd(["schtasks", "/run", "/tn", label])
                manager = "Task Scheduler"
            elif win_xml:
                _start_windows_fallback(label, win_xml)
                manager = "Startup-folder launcher"
            else:
                raise RuntimeError("Windows service artifacts are missing")
            _require_service_health(_port, manager=manager)
            console.print(f"[green]✓[/green] Started service {label}")
            return
    except Exception as e:
        console.print(f"[red]Failed to start service: {e}[/red]")
        raise typer.Exit(1)
    console.print(f"[red]Unsupported platform: {platform.system()}[/red]")
    raise typer.Exit(1)


@service_app.command("stop")
def service_stop(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
    until_start: bool = typer.Option(
        False, "--until-start",
        help="Keep it off, at login too, until `flowly service start` (Flowly Desktop "
             "does this when its agent should run only while the app does).",
    ),
):
    """Stop background service.

    Plain ``stop`` leaves the service installed and enabled, so the service
    manager starts it again at the next login (macOS ``RunAtLoad``, a systemd
    user unit). ``--until-start`` also disables it there; ``service start``
    enables it again. A Windows task already stays off: its supervisor exits
    at logon while the stop flag is there, and ``start`` clears it.
    """
    until_start = until_start is True  # called as a plain function, the default is Typer's OptionInfo
    mac_plist, linux_unit, win_xml = _service_paths(label)
    system = platform.system().lower()

    # Determine the port so we can force-kill if needed
    port = _configured_gateway_port()
    if system == "darwin" and mac_plist:
        port = _extract_port_from_plist(mac_plist)
    elif system == "linux" and linux_unit:
        port = _extract_port_from_unit(linux_unit)
    elif system == "windows" and win_xml:
        port = _extract_port_from_win_xml(win_xml)

    try:
        if system == "darwin" and mac_plist:
            _run_cmd(["launchctl", "stop", label], check=False)
            _run_cmd(["launchctl", "unload", str(mac_plist)], check=False)
            if until_start:
                # Not loaded at the next login either; `service start` enables it.
                _run_cmd(["launchctl", "disable", _launchd_target(label, _launchd_domain(label))], check=False)
        elif system == "linux":
            _run_cmd(["systemctl", "--user", "stop", label], check=False)
            if until_start:
                _run_cmd(["systemctl", "--user", "disable", label], check=False)
        elif system == "windows":
            # Signal the supervisor loop to exit (covers the Startup-folder
            # fallback that schtasks /end can't reach), then end the task.
            if win_xml:
                try:
                    (win_xml.parent / f"{label}.stop").write_text("", encoding="utf-8")
                except OSError:
                    pass
            _run_cmd(["schtasks", "/end", "/tn", label], check=False)
        else:
            console.print(f"[red]Unsupported platform: {platform.system()}[/red]")
            raise typer.Exit(1)

        # Force-kill any remaining process on the port
        _kill_gateway_on_port(port)
        if system == "darwin":
            _clear_launchd_fallback_marker(label)
        console.print(f"[green]✓[/green] Stopped service {label}" + (" (off until `flowly service start`)" if until_start else ""))
    except typer.Exit:
        raise
    except Exception as e:
        console.print(f"[red]Failed to stop service: {e}[/red]")
        raise typer.Exit(1)


@service_app.command("restart")
def service_restart(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
):
    """Restart the gateway.

    Smart restart: detects how the gateway is running and uses the right
    mechanism for that mode. The three modes are mutually exclusive on a
    given host:

      1. ``launchd`` / ``systemd-user`` / Windows service — installed
         via ``flowly service install`` (or by Desktop's autostart
         flow). ``launchctl kickstart`` / ``systemctl restart`` /
         ``sc start`` bounces the process atomically and we wait for
         the gateway port to come back up before returning.
      2. Manual foreground (user ran ``flowly gateway`` in another
         terminal). No service manager owns the process; the only way
         to restart is from that terminal. We surface a clear hint
         instead of pretending we did something.
      3. Not running at all. Same hint: tell the user how to start
         the gateway.

    Before this change the command unconditionally did a launchd
    stop+start, which silently no-op'd in foreground mode — the user
    thought they'd restarted, but the same old process was still
    serving requests.
    """
    # Ensure linger too, in case the service was only ever `restart`ed (never
    # install/start) on this host — no-op on macOS/Windows and when it's already
    # enabled, so it's cheap to assert on every restart.
    _ensure_linger_linux()

    # A launchd fallback is deliberately not registered with launchd. Restart
    # it through the CLI lifecycle so we can retry launchd first, then degrade
    # again only if the domain is still unavailable.
    if platform.system().lower() == "darwin":
        fallback_running, fallback_pid = _launchd_fallback_process_running(label)
        if fallback_pid is not None:
            state = "running" if fallback_running else "stale"
            console.print(
                f"[yellow]Detached launchd fallback is {state}; retrying the "
                f"managed service path.[/yellow]"
            )
            service_stop(label=label)
            service_start(label=label)
            return

    # Avoid asyncio.run inside Typer when an event loop is already
    # active (e.g. called from a TUI worker). The helper is async so
    # we always need a loop — either pick up the existing one or
    # create a fresh one.
    import asyncio
    from flowly.integrations.service_control import restart_gateway

    try:
        result = asyncio.run(restart_gateway(label=label))
    except RuntimeError:
        # Existing event loop (rare path: ``flowly service restart``
        # invoked from inside an already-running async caller).
        loop = asyncio.new_event_loop()
        try:
            result = loop.run_until_complete(restart_gateway(label=label))
        finally:
            loop.close()

    if result.ok:
        console.print(f"[green]✓[/green] {result.detail}")
        return
    if result.method == "no_service":
        console.print(f"[yellow]{result.detail}[/yellow]")
        raise typer.Exit(2)
    console.print(f"[red]{result.detail}[/red]")
    raise typer.Exit(1)


@service_app.command("rotate-token")
def service_rotate_token(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
    new_key: bool = typer.Option(False, "--new-key", help="Also give the gateway a new encryption key (every app pairs again)."),
):
    """Give the gateway a new remote-access token: the old one stops working.

    An installed service is stopped, given the token and started again; a
    gateway you run yourself takes it when you restart it. Every app then
    pairs again, with the link or the code this prints.
    """
    from flowly.config.loader import load_config, save_config
    from flowly.gateway.auth import generate_gateway_token, is_loopback_host
    from flowly.gateway.tls import encrypts, rotate as rotate_key

    installed = _service_installed(label)
    port = _configured_gateway_port()
    mac_plist, linux_unit, win_xml = _service_paths(label)
    if mac_plist is not None and mac_plist.exists():
        port = _extract_port_from_plist(mac_plist)
    elif linux_unit is not None and linux_unit.exists():
        port = _extract_port_from_unit(linux_unit)
    elif win_xml is not None and win_xml.exists():
        port = _extract_port_from_win_xml(win_xml)

    # Stopped first: a running gateway that saves its config would write the
    # old token back over the new one. Started again only if it was running.
    was_running = installed and bool(_port_listener_pids(port))
    if was_running:
        service_stop(label=label)

    token = generate_gateway_token()
    config = load_config()
    config.gateway.token = token
    save_config(config)
    host = (config.gateway.host or "127.0.0.1").strip() or "127.0.0.1"
    remote_exposed = not is_loopback_host(host)
    if new_key:
        if encrypts(config.gateway.tls, remote_exposed):
            rotate_key([host])
        else:
            console.print("[dim]This gateway does not encrypt (it listens on this machine only, or gateway.tls is off): no key to replace.[/dim]")

    if installed:
        # An older install put the token on the service's command line, where
        # it would win over config.json: take it off.
        if _drop_baked_token(label) and platform.system().lower() == "linux":
            _run_cmd(["systemctl", "--user", "daemon-reload"])
        if not was_running:
            console.print("[green]✓[/green] New token saved: the service uses it when it starts.")
        else:
            service_start(label=label)
        if was_running and (load_config().gateway.token or "").strip() != token:
            console.print(
                "[red]The gateway started with another token: its service still carries an old one. "
                "Reinstall it (`flowly service install` with the options you installed it with), then run this again.[/red]"
            )
            raise typer.Exit(1)
        if was_running:
            console.print("[green]✓[/green] New token in use: the old one no longer connects.")
    else:
        console.print(
            "[green]✓[/green] New token saved. No service is installed: restart `flowly gateway` to use it "
            "(until then the old one still connects)."
        )

    if remote_exposed:
        _print_connect_info(host, port, token, config.gateway.tls)
    else:
        console.print("[dim]This gateway listens on this machine only.[/dim]")


@service_app.command("status")
def service_status(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
):
    """Show service state and local health."""
    mac_plist, linux_unit, win_xml = _service_paths(label)
    system = platform.system().lower()

    if system == "darwin" and mac_plist:
        installed = mac_plist.exists()
        loaded = False
        pid = ""
        try:
            proc = _run_cmd(["launchctl", "list", label], check=False)
            loaded = proc.returncode == 0
            output = proc.stdout or ""
            for line in output.splitlines():
                if "pid" in line.lower():
                    pid = line.strip()
                    break
        except Exception:
            loaded = False
        fallback_running, fallback_pid = _launchd_fallback_process_running(label)
        port = _extract_port_from_plist(mac_plist)
        ok, health = _service_health(port)
        console.print(f"Service: [cyan]{label}[/cyan]")
        console.print(f"Installed: {'[green]yes[/green]' if installed else '[red]no[/red]'}")
        console.print(f"Loaded: {'[green]yes[/green]' if loaded else '[red]no[/red]'}")
        if pid:
            console.print(f"PID info: [dim]{pid}[/dim]")
        if fallback_pid is not None:
            fallback_state = "running" if fallback_running else "stale"
            console.print(
                f"Mode: [yellow]detached fallback ({fallback_state}, PID "
                f"{fallback_pid})[/yellow]"
            )
            console.print(
                "[yellow]Auto-start at login and auto-restart after a crash "
                "are unavailable.[/yellow]"
            )
        console.print(f"Health: {'[green]ok[/green]' if ok else '[yellow]down[/yellow]'} - {health}")
        if installed:
            console.print(f"[dim]File: {mac_plist}[/dim]")
        _print_port_diagnostics(
            port,
            installed=installed,
            service_running=loaded or (fallback_running and ok),
        )
        return

    if system == "linux" and linux_unit:
        installed = linux_unit.exists()
        enabled = False
        active = False
        try:
            enabled = _run_cmd(["systemctl", "--user", "is-enabled", label], check=False).returncode == 0
            active = _run_cmd(["systemctl", "--user", "is-active", label], check=False).returncode == 0
        except Exception:
            pass
        port = _extract_port_from_unit(linux_unit)
        ok, health = _service_health(port)
        console.print(f"Service: [cyan]{label}[/cyan]")
        console.print(f"Installed: {'[green]yes[/green]' if installed else '[red]no[/red]'}")
        console.print(f"Enabled: {'[green]yes[/green]' if enabled else '[red]no[/red]'}")
        console.print(f"Active: {'[green]yes[/green]' if active else '[red]no[/red]'}")
        console.print(f"Health: {'[green]ok[/green]' if ok else '[yellow]down[/yellow]'} - {health}")
        if installed:
            console.print(f"[dim]File: {linux_unit}[/dim]")
        _print_port_diagnostics(port, installed=installed, service_running=active)
        return

    if system == "windows" and win_xml:
        installed = win_xml.exists()
        running = False
        status_text = "Unknown"
        try:
            proc = _run_cmd(
                ["schtasks", "/query", "/tn", label, "/fo", "CSV", "/nh"],
                check=False,
            )
            if proc.returncode == 0 and proc.stdout:
                # CSV format: "task_name","Next Run","Status"
                parts = proc.stdout.strip().split(",")
                if len(parts) >= 3:
                    status_text = parts[2].strip().strip('"')
                    running = status_text.lower() == "running"
        except Exception:
            pass
        port = _extract_port_from_win_xml(win_xml)
        ok, health = _service_health(port)
        console.print(f"Service: [cyan]{label}[/cyan]")
        console.print(f"Installed: {'[green]yes[/green]' if installed else '[red]no[/red]'}")
        console.print(f"Status: {'[green]Running[/green]' if running else f'[yellow]{status_text}[/yellow]'}")
        console.print(f"Health: {'[green]ok[/green]' if ok else '[yellow]down[/yellow]'} - {health}")
        if installed:
            console.print(f"[dim]File: {win_xml}[/dim]")
        _print_port_diagnostics(port, installed=installed, service_running=running)
        return

    console.print(f"[red]Unsupported platform: {platform.system()}[/red]")
    raise typer.Exit(1)


@service_app.command("logs")
def service_logs(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
    follow: bool = typer.Option(True, "--follow/--no-follow", "-f", help="Follow logs in real time"),
    lines: int = typer.Option(200, "--lines", "-n", min=1, help="Number of lines to show"),
    stream: str = typer.Option(
        "both",
        "--stream",
        help="Log stream (macOS launchd logs only): out|err|both",
    ),
):
    """Show background service logs (real-time by default)."""
    system = platform.system().lower()

    if system == "darwin":
        log_dir = _get_log_dir()
        # gateway.log is the full rotated log; flowly-gateway.err.log now only
        # holds raw crash output (the duplicate INFO stream is dropped under the
        # service). Show both, newest content from gateway.log.
        candidates = [log_dir / "gateway.log", log_dir / "flowly-gateway.err.log"]
        existing_files = [p for p in candidates if p.exists()]
        if not existing_files:
            console.print("[red]No log file available yet.[/red]")
            console.print(f"[dim]Expected: {log_dir / 'gateway.log'}[/dim]")
            raise typer.Exit(1)

        if follow:
            console.print(
                f"[dim]Following logs ({', '.join(str(p) for p in existing_files)}). "
                "Press Ctrl+C to stop.[/dim]"
            )
            try:
                subprocess.run(
                    ["tail", "-n", str(lines), "-F", *[str(p) for p in existing_files]],
                    check=False,
                )
            except KeyboardInterrupt:
                return
            return

        for file_path in existing_files:
            console.print(f"\n[bold]{file_path}[/bold]")
            proc = _run_cmd(["tail", "-n", str(lines), str(file_path)], check=False)
            if proc.stdout:
                console.print(proc.stdout.rstrip("\n"))
        return

    if system == "linux":
        # gateway.log is the full rotated log; .err.log holds raw crash output.
        # Fall back to journalctl when neither file exists.
        log_dir = _get_log_dir()
        candidates = [log_dir / "gateway.log", log_dir / "flowly-gateway.err.log"]
        existing_files = [p for p in candidates if p.exists()]

        if existing_files:
            if follow:
                console.print(
                    f"[dim]Following logs ({', '.join(str(p) for p in existing_files)}). "
                    "Press Ctrl+C to stop.[/dim]"
                )
                try:
                    subprocess.run(
                        ["tail", "-n", str(lines), "-F", *[str(p) for p in existing_files]],
                        check=False,
                    )
                except KeyboardInterrupt:
                    return
                return

            for file_path in existing_files:
                console.print(f"\n[bold]{file_path}[/bold]")
                proc = _run_cmd(["tail", "-n", str(lines), str(file_path)], check=False)
                if proc.stdout:
                    console.print(proc.stdout.rstrip("\n"))
            return

        # Fallback: journalctl (when using systemd without StandardOutput redirect)
        args = ["journalctl", "--user", "-u", label, "-n", str(lines), "--no-pager"]
        if follow:
            args.append("-f")
            console.print(f"[dim]Following journal logs for {label}. Press Ctrl+C to stop.[/dim]")
        proc = _run_cmd(args, check=False)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "").strip()
            console.print(f"[red]Failed to read logs: {err}[/red]")
            console.print(f"[dim]Tip: check {log_dir} for log files[/dim]")
            raise typer.Exit(1)
        if proc.stdout:
            console.print(proc.stdout.rstrip("\n"))
        return

    if system == "windows":
        log_dir = _get_log_dir()
        # The Windows service runs console-less (no cmd `>>` redirect), so the
        # single source of truth is the gateway's own rotating gateway.log.
        gateway_log = log_dir / "gateway.log"
        existing_files = [gateway_log] if gateway_log.exists() else []
        if not existing_files:
            console.print("[red]No log file available yet.[/red]")
            console.print(f"[dim]Expected: {gateway_log}[/dim]")
            raise typer.Exit(1)

        if follow:
            console.print(
                f"[dim]Following logs ({', '.join(str(p) for p in existing_files)}). "
                "Press Ctrl+C to stop.[/dim]"
            )
            # Use PowerShell Get-Content -Wait for tail -f equivalent on Windows
            ps_files = ", ".join(f'"{p}"' for p in existing_files)
            ps_cmd = f"Get-Content -Path {ps_files} -Tail {lines} -Wait"
            try:
                subprocess.run(
                    ["powershell", "-Command", ps_cmd],
                    check=False,
                )
            except KeyboardInterrupt:
                return
            return

        # Read last N lines using PowerShell
        for file_path in existing_files:
            console.print(f"\n[bold]{file_path}[/bold]")
            ps_cmd = f'Get-Content -Path "{file_path}" -Tail {lines}'
            proc = _run_cmd(["powershell", "-Command", ps_cmd], check=False)
            if proc.stdout:
                console.print(proc.stdout.rstrip("\n"))
        return

    console.print(f"[red]Unsupported platform: {platform.system()}[/red]")
    raise typer.Exit(1)


@service_app.command("uninstall")
def service_uninstall(
    label: str = typer.Option(DEFAULT_SERVICE_LABEL, "--label", help="Service label"),
):
    """Uninstall background service definition."""
    mac_plist, linux_unit, win_xml = _service_paths(label)
    system = platform.system().lower()

    try:
        if system == "darwin" and mac_plist:
            port = _extract_port_from_plist(mac_plist)
            fallback_running, fallback_pid = _launchd_fallback_process_running(label)
            _run_cmd(["launchctl", "stop", label], check=False)
            _run_cmd(["launchctl", "unload", str(mac_plist)], check=False)
            if fallback_running or fallback_pid is not None:
                _kill_gateway_on_port(port)
            _clear_launchd_fallback_marker(label)
            if mac_plist.exists():
                mac_plist.unlink()
            console.print(f"[green]✓[/green] Uninstalled service {label}")
            return
        if system == "linux" and linux_unit:
            _run_cmd(["systemctl", "--user", "stop", label], check=False)
            _run_cmd(["systemctl", "--user", "disable", label], check=False)
            if linux_unit.exists():
                linux_unit.unlink()
            _run_cmd(["systemctl", "--user", "daemon-reload"], check=False)
            console.print(f"[green]✓[/green] Uninstalled service {label}")
            return
        if system == "windows" and win_xml:
            # Tell the supervisor loop to exit first (reaches the Startup-folder
            # fallback), then tear down the task and its launchers.
            try:
                (win_xml.parent / f"{label}.stop").write_text("", encoding="utf-8")
            except OSError:
                pass
            _run_cmd(["schtasks", "/end", "/tn", label], check=False)
            _run_cmd(["schtasks", "/delete", "/tn", label, "/f"], check=False)
            if win_xml.exists():
                win_xml.unlink()
            # Remove the hidden-launch VBScript + stop-flag next to the task XML.
            (win_xml.parent / f"{label}.vbs").unlink(missing_ok=True)
            (win_xml.parent / f"{label}.stop").unlink(missing_ok=True)
            # Also remove the Startup-folder fallback launcher, if present.
            startup_cmd = (
                Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
                / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{label}.cmd"
            )
            startup_cmd.unlink(missing_ok=True)
            console.print(f"[green]✓[/green] Uninstalled service {label}")
            return
    except Exception as e:
        console.print(f"[red]Failed to uninstall service: {e}[/red]")
        raise typer.Exit(1)

    console.print(f"[red]Unsupported platform: {platform.system()}[/red]")
    raise typer.Exit(1)
