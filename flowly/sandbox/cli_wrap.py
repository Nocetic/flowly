"""CLI-side sandbox wrapping — re-exec under sandbox-exec on macOS.

Called at the very top of :func:`flowly.cli.entry.main`. Inspects
``FLOWLY_SANDBOX``, the config file at ``~/.flowly/config.json``, and
the host platform; when it decides the agent should run sandboxed,
writes an SBPL profile to ``/tmp`` and re-execs the current command
under ``sandbox-exec(1)``.

The recursion guard is the ``FLOWLY_SANDBOX_WRAPPED`` env var. The
outer process sets it before ``os.execve``; the inner process sees
it set and returns from :func:`maybe_reexec_sandboxed` immediately,
so the rest of ``main()`` runs once — inside the sandbox.

The deny/allow lists mirror the Desktop app's own sandbox policy. The two lists
are small enough to keep in sync by hand; a shared JSON manifest
would cost more in coordination than it would save in lines.

Linux support (bwrap) is intentionally absent in v1. CLI runs on
Linux without sandboxing, matching the desktop's posture. The
cross-platform plan lives in ``SECURITY.md`` §2.2.
"""

from __future__ import annotations

import json
import os
import platform
import sys
import tempfile
from pathlib import Path

# Set on the env passed to the re-execed child so the recursive call
# to maybe_reexec_sandboxed() returns immediately. The child wears
# the sandbox already; running it again inside itself would either
# error (sandbox-exec inside sandbox-exec) or, worse, succeed quietly
# and double the per-spawn cost.
_RECURSION_MARKER = "FLOWLY_SANDBOX_WRAPPED"

# Hard-coded path. sandbox-exec ships with every macOS version since
# 10.5; if it's missing the host is so non-standard that fail-open is
# the right call.
_SANDBOX_EXEC = "/usr/bin/sandbox-exec"

# Operator-facing env var. Same semantics as the TypeScript desktop's
# sandboxEnabledFromEnv(): "0"/"false"/"off"/"no" disables; anything
# else (including unset) leaves the config-driven default in charge.
_ENV_TOGGLE = "FLOWLY_SANDBOX"
_FALSE_VALUES = {"0", "false", "off", "no"}

# Set (inherited by the agent's own processes) when this home starts without
# the sandbox because one of its agents runs on Claude Code; the gateway says
# so in its log. Never read as permission for anything.
_SKIPPED_MARKER = "FLOWLY_SANDBOX_SKIPPED"
_SKIPPED_FOR_CLAUDE_CODE = "claude_code"
_SKIPPED_FOR_CODE_SESSIONS = "code_sessions"


def maybe_reexec_sandboxed() -> None:
    """Re-exec self under sandbox-exec if we should be sandboxed and
    aren't already.

    Returns normally in any of these cases:

      • ``FLOWLY_SANDBOX_WRAPPED=1`` (recursion guard, we're already
        inside the wrap).
      • ``FLOWLY_SANDBOX`` set to a falsy value (operator override).
      • Env var unset and ``config.security.sandbox`` is ``false``.
      • Env var unset and an agent of this home runs on Claude Code
        (:func:`_home_runs_claude_code`): Claude Code reads its sign-in
        from this computer's keychain and keeps its own files, which the
        profile denies, and a sandbox is inherited by every process the
        agent starts. The agent then runs as the one Flowly Desktop
        carries always has (never wrapped, step 0).
      • Env var unset and an agent of this home has code sessions on
        (``tools.codeSessions.enabled``): Claude Code and Codex read their
        sign-ins from this computer the same way, as the agent's processes.
      • Platform is Windows (native sandbox roadmap, not shipped).
      • The required primitive is missing on the host
        (``/usr/bin/sandbox-exec`` on macOS, ``bwrap`` on Linux).
      • Any I/O error writing the profile file or building the
        wrapper (fail open — running unsandboxed is no worse than
        the pre-sandbox baseline, refusing to start would be a
        regression).

    Otherwise this function does not return — :func:`os.execve`
    replaces the current process with the platform sandbox wrapper
    executing the same Python command line.
    """
    env = os.environ

    # 0. The runtime Flowly Desktop carries (its manifest names the host,
    #    see flowly/runtime_bundle.py) is never wrapped: the agent on a
    #    person's Mac runs as Desktop has always run it.
    from flowly.runtime_bundle import runtime_host

    if runtime_host() is not None:
        return

    # 1. Recursion guard. Must be first — saves work in the inner run.
    if env.get(_RECURSION_MARKER) == "1":
        return

    # 2. Explicit env opt-out wins over config.
    explicit = env.get(_ENV_TOGGLE, "").strip().lower()
    if explicit in _FALSE_VALUES:
        return

    # 3. Env unset → consult config. Default-on if config can't be
    #    read or doesn't say anything.
    if explicit == "" and not _config_sandbox_enabled():
        return

    # 3b. Env unset and an agent of this home runs on Claude Code: start
    #     without the sandbox (an explicit FLOWLY_SANDBOX=1 still wraps).
    if explicit == "" and _home_runs_claude_code():
        env[_SKIPPED_MARKER] = _SKIPPED_FOR_CLAUDE_CODE
        return

    # 3c. The same for a home where an agent has code sessions on.
    if explicit == "" and _home_has_code_sessions():
        env[_SKIPPED_MARKER] = _SKIPPED_FOR_CODE_SESSIONS
        return

    # 4. Platform dispatch.
    system = platform.system()
    if system == "Darwin":
        _reexec_macos(env)
    elif system == "Linux":
        _reexec_linux(env)
    # Windows / other platforms fall through to no-op (SECURITY.md
    # §2.2 documents Windows native sandboxing as roadmap).


def _python_command() -> list[str]:
    """Preserve module execution, which has a different import path than a script.

    Re-executing ``python -m flowly`` as ``python flowly/__main__.py`` adds
    the package directory to sys.path and shadows third-party packages such
    as the MCP SDK with Flowly's internal modules of the same name.
    """
    specification = getattr(sys.modules.get("__main__"), "__spec__", None)
    original = getattr(sys, "orig_argv", [])
    if str(getattr(specification, "name", "")).startswith("flowly.") and "-m" in original:
        module_index = original.index("-m")
        if module_index + 1 < len(original):
            return [sys.executable, *original[1:module_index + 2], *sys.argv[1:]]
    # Preserve interpreter flags and the console-script path as launched.
    return [sys.executable, *original[1:]] if len(original) > 1 else [sys.executable, *sys.argv]


def _reexec_macos(env: "os._Environ[str]") -> None:
    """macOS re-exec under sandbox-exec(1) with a generated SBPL profile."""
    if not Path(_SANDBOX_EXEC).exists():
        return

    home = str(Path.home())
    try:
        profile_path = _write_profile(_build_sbpl_profile(home))
    except Exception:
        return

    new_env = dict(env)
    new_env[_RECURSION_MARKER] = "1"
    argv = [_SANDBOX_EXEC, "-f", profile_path, *_python_command()]

    try:
        os.execve(_SANDBOX_EXEC, argv, new_env)
    except OSError:
        # execve can fail (e.g. SIP weirdness, broken sandbox-exec).
        # Fall through to unsandboxed rather than crashing the CLI.
        return


def _reexec_linux(env: "os._Environ[str]") -> None:
    """Linux re-exec under bubblewrap (bwrap) with a namespace-based sandbox.

    The argv shape mirrors the Desktop app's Linux sandbox launcher so a single
    SandboxPolicy intent — deny these paths, allow writes to these,
    inherit network — produces the same isolation on both spawn
    paths (Electron-driven and CLI-direct).

    Failure modes (return without re-exec):
      • bwrap not installed (Alpine, minimal server images).
      • bwrap exec fails (kernel without user-namespace support).
    """
    bwrap = _find_bwrap()
    if not bwrap:
        return

    home = str(Path.home())
    try:
        bwrap_args = _build_bwrap_args(home)
    except Exception:
        return

    new_env = dict(env)
    new_env[_RECURSION_MARKER] = "1"
    argv = [bwrap, *bwrap_args, "--", *_python_command()]

    try:
        os.execve(bwrap, argv, new_env)
    except OSError:
        return


# Candidate bwrap install paths, probed in order. Distro packages
# land in /usr/bin; from-source / dev installs sometimes use
# /usr/local/bin; the Linuxbrew prefix /home/linuxbrew/.linuxbrew/bin
# matters for power users on minimal distros.
_BWRAP_CANDIDATES = (
    "/usr/bin/bwrap",
    "/usr/local/bin/bwrap",
    "/home/linuxbrew/.linuxbrew/bin/bwrap",
)


def _find_bwrap() -> str | None:
    """Locate a usable bwrap binary on the host, or ``None``."""
    for candidate in _BWRAP_CANDIDATES:
        try:
            if Path(candidate).is_file() and os.access(candidate, os.X_OK):
                return candidate
        except OSError:
            continue
    return None


def _build_bwrap_args(home: str) -> list[str]:
    """Generate the bwrap argv list for the Linux sandbox.

    Exposed at module level so tests can pin the output without
    actually re-execing.
    """
    args: list[str] = []

    # Filesystem layout: read-only root, fresh /proc + /dev + /tmp,
    # then read-only home (with read-write punches below).
    args += ["--ro-bind", "/", "/"]
    args += ["--proc", "/proc"]
    args += ["--dev", "/dev"]
    args += ["--tmpfs", "/tmp"]
    args += ["--ro-bind", home, home]

    # Read-write holes. /private/* paths from the policy are macOS-
    # specific; on Linux only /tmp is meaningful (already tmpfs'd
    # above, but bind-try is idempotent for an already-mounted path).
    allow_writes = [f"{home}/.flowly", home, "/tmp"]
    for p in allow_writes:
        args += ["--bind-try", p, p]

    # Mask sensitive paths with empty tmpfs mounts. Filter to entries
    # that actually exist — bwrap's --tmpfs errors on a missing
    # mount target, and the default deny list carries macOS-flavoured
    # paths (~/Library/Keychains, ~/Library/Cookies, …) that don't
    # exist on Linux.
    for rel in _DENY_READ_PATHS_REL:
        absolute = f"{home}/{rel}"
        try:
            if Path(absolute).exists():
                args += ["--tmpfs", absolute]
        except OSError:
            continue

    # Phase A/B: share host network. Egress filtering is operator's
    # firewall responsibility (SECURITY.md §4.1).
    args += ["--share-net"]

    # Other namespaces: own PID / UTS / IPC / cgroup view; die with
    # parent so a crashed CLI doesn't orphan a process; new session
    # for clean signal propagation.
    args += ["--unshare-pid", "--unshare-uts", "--unshare-ipc"]
    args += ["--unshare-cgroup-try"]
    args += ["--die-with-parent"]
    args += ["--new-session"]

    return args


# ── Config gate ─────────────────────────────────────────────────────


def _config_sandbox_enabled() -> bool:
    """Read ``security.sandbox`` from ``~/.flowly/config.json``.

    Returns ``True`` unless the field is explicitly ``false``. A
    missing field, missing config, or read error all resolve to
    ``True`` — the default-on stance documented in SECURITY.md §2.2.
    """
    try:
        cfg_path = Path.home() / ".flowly" / "config.json"
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return True

    sec = cfg.get("security") if isinstance(cfg, dict) else None
    if not isinstance(sec, dict):
        return True
    return sec.get("sandbox") is not False


def _home_runs_claude_code() -> bool:
    """Whether this home's agent or one of its named agents runs on Claude Code.

    Reads ``providers.active`` from ``~/.flowly/config.json`` and from each
    ``~/.flowly/profiles/<name>/config.json``: named agents run as processes of
    the home's gateway, so they share its sandbox. One switched off
    (``providers.claudeCode.enabled: false``) does not count, and a cloud
    computer never runs Claude Code. Unreadable files are skipped; any other
    failure answers ``False`` (the sandbox stays).
    """
    try:
        if (os.environ.get("FLY_APP_NAME") or "").strip():
            return False
        return any(_runs_claude_code(path) for path in _home_config_paths())
    except Exception:
        return False


def _runs_claude_code(path: Path) -> bool:
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    providers = cfg.get("providers") if isinstance(cfg, dict) else None
    if not isinstance(providers, dict):
        return False
    active = providers.get("active")
    if not isinstance(active, str) or active.strip() != _SKIPPED_FOR_CLAUDE_CODE:
        return False
    settings = providers.get("claudeCode", providers.get("claude_code"))
    return not (isinstance(settings, dict) and settings.get("enabled") is False)


def _home_has_code_sessions() -> bool:
    """Whether this home's agent or one of its named agents has code sessions
    on (``tools.codeSessions.enabled: true``). Same files, cloud rule and
    failure answer as :func:`_home_runs_claude_code`."""
    try:
        if (os.environ.get("FLY_APP_NAME") or "").strip():
            return False
        return any(_has_code_sessions(path) for path in _home_config_paths())
    except Exception:
        return False


def _home_config_paths() -> list[Path]:
    root = Path.home() / ".flowly"
    paths = [root / "config.json"]
    profiles = root / "profiles"
    if profiles.is_dir():
        paths += sorted(path / "config.json" for path in profiles.iterdir() if path.is_dir())
    return paths


def _has_code_sessions(path: Path) -> bool:
    try:
        cfg = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    tools = cfg.get("tools") if isinstance(cfg, dict) else None
    if not isinstance(tools, dict):
        return False
    settings = tools.get("codeSessions", tools.get("code_sessions"))
    return isinstance(settings, dict) and settings.get("enabled") is True


def skipped_reason() -> str:
    """Why this process started without the sandbox it would have worn:
    ``"claude_code"``, ``"code_sessions"``, or "" (it did not skip it)."""
    return os.environ.get(_SKIPPED_MARKER, "")


def skipped_for_claude_code() -> bool:
    """This process started without the sandbox because an agent of this
    home runs on Claude Code."""
    return os.environ.get(_SKIPPED_MARKER) == _SKIPPED_FOR_CLAUDE_CODE


def wrapped() -> bool:
    """This process runs inside Flowly's sandbox."""
    return os.environ.get(_RECURSION_MARKER) == "1"


# ── Profile generation ─────────────────────────────────────────────


# Relative to $HOME. Kept in sync by hand with the TypeScript desktop
# policy. The TS list is the source of truth for the description; we
# duplicate the values, not the comments.
_DENY_READ_PATHS_REL = (
    ".ssh",
    ".aws",
    ".config/gcloud",
    ".gcp",
    "Library/Keychains",
    "Library/Application Support/Google/Chrome",
    "Library/Application Support/Firefox",
    "Library/Application Support/BraveSoftware",
    "Library/Application Support/Microsoft/Edge",
    "Library/Cookies",
    ".mozilla",
    ".config/google-chrome",
    ".config/BraveSoftware",
)

_POSIX_TMP = ("/tmp", "/private/tmp", "/private/var/folders")


def _build_sbpl_profile(home: str) -> str:
    """Generate the SBPL profile string.

    Exposed at module level so tests can pin the output without
    going through ``os.execve``. Production callers should never
    need to invoke this directly.
    """
    deny_reads = [f"{home}/{rel}" for rel in _DENY_READ_PATHS_REL]
    allow_writes = [
        f"{home}/.flowly",
        # Workspace = $HOME until a Settings-level workspace picker
        # lands. Matches the unsandboxed baseline.
        home,
        *_POSIX_TMP,
    ]

    lines: list[str] = ["(version 1)", "(allow default)", ""]

    if deny_reads:
        lines.append(";; Sensitive paths the agent must not read.")
        lines.append("(deny file-read*")
        for p in deny_reads:
            lines.append(f"  (subpath {_sbpl_string(p)})")
        lines.append(")")
        lines.append("")

    lines.append(";; Writes default-deny outside the explicit allow list.")
    lines.append("(deny file-write*)")
    lines.append("(allow file-write*")
    for p in allow_writes:
        lines.append(f"  (subpath {_sbpl_string(p)})")
    lines.append('  (literal "/dev/null")')
    lines.append('  (literal "/dev/dtracehelper")')
    lines.append(")")
    lines.append("")

    # Phase A/B: outbound network unrestricted. Phase C will swap
    # this for a (remote-host ...) allowlist sourced from the
    # operator's configured providers.
    lines.append(";; Phase A/B: outbound network unrestricted.")
    lines.append("(allow network*)")
    lines.append("")

    # Subprocesses (git, npm, MCP servers, etc.) inherit this profile
    # because they're launched under sandbox-exec.
    lines.append(";; Subprocesses inherit this profile.")
    lines.append("(allow process-exec*)")
    lines.append("(allow process-fork)")

    return "\n".join(lines) + "\n"


def _sbpl_string(s: str) -> str:
    """Quote a path for SBPL.

    SBPL strings are Lisp-style double-quoted with backslash escapes
    for ``"`` and ``\\``. Newlines confuse the tokeniser and are
    illegal in macOS paths anyway, so we refuse them outright.
    """
    if "\n" in s or "\r" in s:
        raise ValueError(f"SBPL path contains a newline: {s!r}")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _write_profile(profile: str) -> str:
    """Drop the profile to ``/tmp`` and return the path.

    macOS prunes ``/tmp`` on reboot, so we don't explicitly clean up.
    Filename includes the PID so concurrent agent starts don't
    clobber each other.
    """
    fd, path = tempfile.mkstemp(
        prefix=f"flowly-agent-{os.getpid()}-",
        suffix=".sb",
    )
    with os.fdopen(fd, "w", encoding="utf-8") as fp:
        fp.write(profile)
    return path
