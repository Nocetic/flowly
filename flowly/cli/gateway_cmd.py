"""CLI commands — gateway_cmd."""

import asyncio
import json
import os
import platform
import signal
import shutil
import subprocess
import sys
import uuid
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path

from loguru import logger

import typer
from rich.console import Console
from rich.table import Table

from flowly import __version__, __logo__
from flowly.gateway.identity import GATEWAY_SERVICE_ID
from flowly.push.cron_push import should_push_cron_completion as _should_push_persisted_cron_completion

console = Console()

_GATEWAY_FILE_SINK_ID: int | None = None
_GATEWAY_LOG_MAX_BYTES = 10 * 1024 * 1024
_GATEWAY_LOG_KEEP = 7
_GATEWAY_LOG_DAY = None


def _rotate_gateway_log(message, file) -> bool:
    """Rotate at midnight or 10 MiB, whichever arrives first."""
    global _GATEWAY_LOG_DAY
    try:
        if _GATEWAY_LOG_DAY is None:
            _GATEWAY_LOG_DAY = datetime.fromtimestamp(Path(file.name).stat().st_mtime).date()
        written = file.tell()
        incoming = len(str(message).encode('utf-8'))
        today = message.record['time'].date()
        if written + incoming >= _GATEWAY_LOG_MAX_BYTES or _GATEWAY_LOG_DAY < today:
            _GATEWAY_LOG_DAY = today
            return True
        return False
    except (OSError, ValueError, TypeError):
        return False


def _retain_gateway_logs(paths: list[str]) -> None:
    """Bound compressed archives by age and count after each rotation."""
    now = datetime.now()
    candidates = []
    for path in paths:
        try:
            item = Path(path)
            candidates.append((item.stat().st_mtime, item))
        except OSError:
            continue
    candidates.sort(reverse=True)
    for index, (modified, item) in enumerate(candidates):
        if index >= _GATEWAY_LOG_KEEP or datetime.fromtimestamp(modified) < now - timedelta(days=30):
            try:
                item.unlink()
            except OSError:
                pass
_LOCAL_RUNTIME_CAPABILITIES = (
    "profile-rpc-v2",
    "allowed-tools-v1",
    "manager-lease-v2",
    "cooperative-stop-v1",
    "profile-cron-v1",
    "shared-services-v1",
    "voice-owner-hop-v1",
    "group-talk-v1",
    "voice-owner-events-v1",
    "session-attention-v1",
    # Answers the profile host's runtime.workflow.deliver (a workflow's send step).
    "workflow-deliver-v1",
    # Answers runtime.workflow.generate and its stop (a workflow's picture and video steps).
    "workflow-generate-v1",
)


def _local_runtime_ready_payload(
    *, profile: str, host: str, port: int, token: str, pid: int, instance_id: str
) -> dict:
    """Versioned Desktop/core boot handshake for a named local runtime."""
    return {
        "protocolVersion": 2,
        "runtimeVersion": __version__,
        "capabilities": list(_LOCAL_RUNTIME_CAPABILITIES),
        "profile": profile,
        "host": host,
        "port": port,
        "token": token,
        "pid": pid,
        "instanceId": instance_id,
    }


def _reload_coaching_runtime(
    gateway_server,
    provider,
    model: str,
) -> bool:
    """Move Meeting Coach to the same provider/model generation as chat.

    Returns whether a manager was wired. Reconfiguration errors intentionally
    propagate so the outer provider reload cannot report a partial success.
    """
    coaching_manager = getattr(gateway_server, "_coaching_manager", None)
    if coaching_manager is None:
        return False
    coaching_manager.reconfigure_llm(
        provider,
        gate_model=model,
        summary_model=model,
    )
    return True


async def _clarify_after_its_call(channels) -> None:
    """Hold a question until what the agent published before it (the call that
    asks it, as tool progress) has gone to every client: through the outbound
    queue to the relay, and mirrored from there to the local clients."""
    bus = getattr(channels, "bus", None)
    if bus is not None and not await bus.flush_outbound():
        logger.warning("[Clarify] the outbound queue is slow; the question goes out anyway")
    web = channels.get_channel("web") if channels is not None else None
    if web is not None and hasattr(web, "local_mirrors_settled"):
        await web.local_mirrors_settled()


# How long a workflow's message may take to be sent by its channel adapter.
# Below the host's own wait for runtime.workflow.deliver (60 s), so the host
# hears this agent's answer rather than its own timeout.
_WORKFLOW_DELIVER_SECONDS = 30.0
# Sends that outlived their wait: kept until they end, never cut off half way.
_late_workflow_sends: set[asyncio.Task] = set()


def _late_workflow_send_ended(label: str, task: asyncio.Task) -> None:
    _late_workflow_sends.discard(task)
    if task.cancelled():
        logger.warning("[workflow] a late {} send was cancelled", label)
    elif task.exception() is not None:
        logger.warning("[workflow] a late {} send failed: {}", label, task.exception())
    else:
        logger.info("[workflow] a late {} send went out", label)


_CHANNELS_WITHOUT_FILES = frozenset({"discord", "whatsapp"})


async def deliver_workflow_message(channels, channel: str, to: str, text: str, files: list[str]) -> dict:
    """A workflow ``send`` step, through this agent's own running channel.

    Answers ``runtime.workflow.deliver``. The channel adapter's own ``send``
    is awaited here, not the outbound queue: its dispatcher logs and drops
    a failed send, which must not read as sent. ``{"delivered": True,
    "where"}`` only once that ``send`` returned. A channel that is not
    connected, a missing file, a send that raised or that the message's
    authority refuses is ``{"delivered": False, "error": <sentence>}``,
    which fails the step. A send still running after
    ``_WORKFLOW_DELIVER_SECONDS`` is left to finish and answered as not
    confirmed: it may still arrive, so the step is not simply run again.
    """
    from flowly.bus.events import OutboundMessage
    from flowly.channels.manager import CHANNEL_LABELS
    from flowly.live_voice.bus_authority import bind_bus_message, bus_message_scope

    label = CHANNEL_LABELS.get(channel, channel.title() or "The channel")
    adapter = channels.get_channel(channel) if channels is not None else None
    if adapter is None or not getattr(adapter, "is_running", False):
        return {
            "delivered": False,
            "error": f"{label} is not connected on this agent. Connect it in the agent's channels, "
            "then run the step again.",
        }
    if files and channel in _CHANNELS_WITHOUT_FILES:
        # Their adapters send the text alone: a file would silently not arrive.
        return {"delivered": False, "error": f"{label} cannot send files from a workflow. Send the text alone, "
                "or send the files to your devices or another channel."}
    missing = [path for path in files if not Path(path).is_file()]
    if missing:
        return {"delivered": False, "error": f"{Path(missing[0]).name} is no longer there to send."}
    # The same authority the outbound queue gives a message, checked the same way.
    message = bind_bus_message(
        OutboundMessage(channel=channel, chat_id=to, content=text, media=list(files)), inbound=False,
    )
    with bus_message_scope(message) as allowed:
        if not allowed:
            return {
                "delivered": False,
                "error": f"{label} did not send the message: this request may not send through it.",
            }
        # Started inside the scope: the send runs under the message's own authority.
        sending = asyncio.create_task(adapter.send(message))
    try:
        done, _pending = await asyncio.wait({sending}, timeout=_WORKFLOW_DELIVER_SECONDS)
    except asyncio.CancelledError:
        # Nobody waits for the answer any more; the send still ends on its own.
        _late_workflow_sends.add(sending)
        sending.add_done_callback(partial(_late_workflow_send_ended, label))
        raise
    if not done:
        _late_workflow_sends.add(sending)
        sending.add_done_callback(partial(_late_workflow_send_ended, label))
        return {
            "delivered": False,
            "error": f"{label} did not confirm the message in time; it may still arrive, "
            "so check before running the step again.",
        }
    if sending.cancelled() or sending.exception() is not None:
        cause = "cancelled" if sending.cancelled() else sending.exception()
        logger.warning("[workflow] {} could not send a workflow message: {}", label, cause)
        return {
            "delivered": False,
            "error": f"{label} could not send the message to {to}. Check the channel and the recipient, "
            "then run the step again.",
        }
    return {"delivered": True, "where": f"{label} {to}"}


def workflow_media_jobs():
    """What makes a flow's pictures and videos on this agent: its own media settings, read at each call."""
    from flowly.config.loader import load_config
    from flowly.media.settings import resolve_media_settings
    from flowly.workflows.media_jobs import WorkflowMediaJobs

    return WorkflowMediaJobs(settings=lambda: resolve_media_settings(load_config().tools))


async def fire_workflow_job(host, job) -> str:
    """A flow's schedule trigger: start the flow's run and end the scheduler's own run at once.

    The run's own steps are the workflow engine's; the scheduler only says
    the trigger fired. A gateway that serves no workflows reports the job
    as failed (``__error__:``) instead of running its text through the agent.
    """
    service = getattr(host, "workflows", None) if host is not None else None
    if service is None:
        return "__error__:This schedule belongs to a workflow, and this agent does not run workflows."
    await service.fire(job.payload.workflow_id, job.payload.node_id)
    return "started"


async def tell_missed_workflow_job(host, job, due_ms: int) -> None:
    """A flow's schedule came due while the computer slept: the flow's runs list says so."""
    service = getattr(host, "workflows", None) if host is not None else None
    if service is not None:
        await service.missed(job.payload.workflow_id, job.payload.node_id, due=due_ms / 1000)


async def run_cron_job_now(cron, job_id: str, force: bool) -> bool:
    """The gateway's run-now (``POST /api/cron/run``); a flow's own schedule is refused (HTTP 403)."""
    from flowly.agent.tools.cron import WORKFLOW_JOB_SENTENCE, reaches_workflow_job
    from flowly.gateway.server import CronRunRefused

    if reaches_workflow_job(cron, job_id):
        raise CronRunRefused(WORKFLOW_JOB_SENTENCE[:1].upper() + WORKFLOW_JOB_SENTENCE[1:])
    return await cron.run_job(job_id, force=force)


def _should_register_cron_with_relay(job) -> bool:
    """Only executable schedules may be recreated by relay reconciliation."""
    return bool(
        getattr(job, "lifecycle", None) == "scheduled"
        and getattr(job, "enabled", False)
    )


async def _publish_cron_lifecycle(
    cron, gateway_server, event_name: str, data: dict, *, managed_profile: bool = False
) -> None:
    """Publish retained completion to mobile push and connected clients."""
    if event_name == "cron.completed" and not managed_profile:
        job = next(
            (
                candidate
                for candidate in cron.list_jobs(
                    include_disabled=True,
                    include_archived=True,
                )
                if candidate.id == data.get("jobId")
            ),
            None,
        )
        if job is not None and _should_push_persisted_cron_completion(job, data):
            origin_channel = (
                (job.origin.platform if job.origin else None)
                or job.payload.channel
                or ""
            )
            origin_chat_id = (
                (job.origin.chat_id if job.origin else None)
                or job.payload.to
                or ""
            )
            conversation_id = (
                f"{origin_channel}:{origin_chat_id}"
                if origin_channel and origin_chat_id else ""
            )
            # Schedule after persistence and before the WS broadcast so a
            # broken client connection cannot suppress a durable APNs/FCM
            # notification.
            _schedule_cron_push_notification(
                job,
                data.get("preview"),
                conversation_id=conversation_id,
                run_id=data.get("runId"),
            )
    await gateway_server.broadcast_cron_event(event_name, data)


def _schedule_cron_push_notification(
    job,
    response: str | None,
    *,
    conversation_id: str = "",
    run_id: str | None = None,
) -> None:
    """Best-effort APNs/FCM notification for a completed gateway cron run.

    Targeted cron deliveries pass ``conversation_id`` so a tap can open the
    chat. Jobs created from the remote gateway Schedule screen may have no chat
    target; they still need a banner, but with no deep-link conversation.
    """
    preview = next(
        (ln.strip() for ln in (response or "").splitlines() if ln.strip()),
        getattr(job, "name", None) or "Scheduled task",
    )[:140]
    title = getattr(job, "name", None) or "Flowly"
    data = {
        "type": "cron",
        "jobId": str(getattr(job, "id", "") or ""),
        "jobName": str(getattr(job, "name", "") or ""),
        "runId": str(run_id or ""),
    }
    data = {k: v for k, v in data.items() if v}

    async def _run() -> None:
        from flowly.push import notifications

        job_id = str(getattr(job, "id", "") or "")
        key = (notifications.event_key("cron", job_id, run_id) if job_id and run_id
               else notifications.unique_key("cron", job_id))
        await notifications.deliver(notifications.Notice(
            kind="cron", key=key, title=title, body=preview,
            data=data, conversation_id=conversation_id,
        ))

    asyncio.create_task(_run())


def _install_gateway_file_sink(level: str = "INFO") -> None:
    """Install a bot-side daily-rotating file sink for gateway logs.

    Additive — the default loguru stderr sink stays, so the service manager
    still captures stdout/stderr as before. This guarantees day-by-day local
    operational logs (``~/.flowly/logs/gateway.log`` + dated ``.gz`` archives,
    30-day/7-archive retention) regardless of service manager (launchd/systemd/Windows),
    and survives background mode where the inherited stdio pipes are ignored.

    ``enqueue=False`` is intentional: on Python 3.14 loguru's enqueue worker
    fork()s and inherits exotic high-numbered fds, tripping posix fd
    validation — the same reason the auth audit sink uses enqueue=False.
    Loguru stays thread-safe via an internal lock; the only cost is sink
    writes happen on the calling thread.
    """
    global _GATEWAY_FILE_SINK_ID
    if _GATEWAY_FILE_SINK_ID is not None:
        return
    try:
        from flowly.cli.service_cmd import _get_log_dir
        log_dir = _get_log_dir()
        _GATEWAY_FILE_SINK_ID = logger.add(
            str(log_dir / "gateway.log"),
            rotation=_rotate_gateway_log,
            retention=_retain_gateway_logs,
            compression="gz",
            enqueue=False,             # avoid multiprocessing fork on Python 3.14
            backtrace=False,
            diagnose=False,            # never dump locals (may hold secrets)
            level=level,
        )
    except Exception as exc:  # noqa: BLE001 — logging setup must never block boot
        logger.warning(f"[gateway] daily file log sink not installed: {exc}")


async def _warm_model_catalog(provider_key: str) -> None:
    """Populate the active provider's model catalogue for this process.

    Every context-window lookup here is synchronous and cache-only
    (:func:`flowly.integrations.model_catalog.get_context_window`), so a cache
    nobody fills is a cache that always misses. It used to be filled only by
    the TUI, which is why the terminal could size its context bar from a
    model's real window while the gateway — the process the desktop and iOS
    actually talk to — fell through to a model-family guess for its whole
    lifetime, reporting a flat 128K for anything that guess cannot place.

    Never raises: ``warm_cache`` already swallows network failures, and the
    callers all keep their own fallback.
    """
    from flowly.integrations.model_catalog import warm_cache

    await warm_cache(provider_key)


async def _reconcile_flowly_default(reload_provider) -> str | None:
    """Move a Flowly default the account's plan lacks to the plan's default.

    A new agent starts on Claude Haiku 5.5, which Free does not list, and an
    agent whose plan changed keeps the previous plan's default: its first
    message would be refused, or it would run a model its picker hides.
    Signing in reconciles once; this covers every start after, on the catalog
    just warmed. Only Flowly's own defaults move (``reconcile_flowly_model``),
    and the running provider is rebuilt when one did. Never raises.
    """
    try:
        from flowly.integrations.model_catalog import reconcile_flowly_model

        changed = await reconcile_flowly_model(force_refresh=False)
    except Exception as exc:  # noqa: BLE001 — a boot nicety, never a failure
        logger.warning(f"[provider] default model not reconciled: {exc}")
        return None
    if changed:
        logger.info(f"[provider] the plan's default model is {changed}; switching to it")
        try:
            await reload_provider()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[provider] reload after reconciling the model failed: {exc}")
    return changed


def _start_media_library_sync() -> None:
    """Reconcile the media library on a daemon thread. Never raises.

    ``gateway()`` is still synchronous here — the event loop does not exist
    yet — so this cannot be a task. A daemon thread is the right shape anyway:
    the work is pure disk I/O, it is worthless to wait for, and if the process
    exits mid-scan the next start simply picks up where this one left off.
    """
    import threading

    def _run() -> None:
        try:
            from flowly.media.library import get_library
            from flowly.profile import get_flowly_home

            library = get_library()
            reconciled = library.reconcile()
            backfilled = library.backfill_from_sessions(get_flowly_home() / "sessions")
            if reconciled["added"] or reconciled["expired"] or backfilled["enriched"]:
                logger.debug(
                    "[Gateway] Media library: +{} new, {} expired, {} recovered "
                    "from {} transcripts",
                    reconciled["added"],
                    reconciled["expired"],
                    backfilled["enriched"],
                    backfilled["sessions"],
                )
        except Exception as e:  # noqa: BLE001 - indexing never blocks a gateway
            logger.debug(f"[Gateway] Media library sync skipped: {e}")

    threading.Thread(
        target=_run, name="flowly-media-library-sync", daemon=True
    ).start()


def _should_drop_stderr_sink(stream) -> bool:
    """True when stderr is redirected (a service manager) rather than a terminal.

    Under launchd/systemd the gateway's stderr is ``flowly-gateway.err.log``,
    which the OS appends to forever (no rotation). loguru's default stderr sink
    would duplicate the ENTIRE INFO stream into that unrotated file → unbounded
    disk growth on an always-on bot. The rotated ``gateway.log`` already has the
    full log, so when stderr isn't a TTY we drop the default sink: ``.err.log``
    then only holds raw crash tracebacks (tiny). A foreground ``flowly gateway``
    keeps its console output.
    """
    try:
        return not (getattr(stream, "isatty", None) and stream.isatty())
    except Exception:
        return True


# ============================================================================


def resolve_gateway_port(cli_port: int, config) -> int:
    """Effective gateway port: explicit ``--port`` wins, else config.

    ``cli_port`` is 0 when the flag wasn't given (typer default). The
    configured ``gateway.port`` is the same value the desktop's local-bot
    health probe reads, so honouring it here keeps an externally-started
    gateway visible on the dashboard even when the configured port has
    drifted from the historical 18790 default.
    """
    return cli_port or config.gateway.port


def _installed_service_unit():
    """The machine's gateway-service unit file, if one is installed."""
    from flowly.cli.service_cmd import DEFAULT_SERVICE_LABEL, _service_paths

    mac_plist, linux_unit, win_xml = _service_paths(DEFAULT_SERVICE_LABEL)
    for unit in (mac_plist, linux_unit, win_xml):
        if unit is not None and unit.exists():
            return unit
    return None


def _gateway_identity(port: int) -> dict:
    """Ask whoever holds *port* who they are. Never raises, never hangs.

    The alternative is inference from the outside — look for a plist, scrape a
    process command line — and that is exactly the chain that fails on a
    healthy machine and leaves the CLI naming the wrong culprit. A gateway
    states this about itself on an endpoint that needs no token.

    Trusted only when the answer identifies itself as Flowly's gateway.
    Anything else on that port gets no say in what this command tells the
    reader about it.
    """
    import json
    import urllib.request

    try:
        with urllib.request.urlopen(
            f"http://127.0.0.1:{port}/health", timeout=1.5
        ) as response:
            payload = json.loads(response.read(64 * 1024).decode("utf-8"))
    except Exception:
        return {}
    if not isinstance(payload, dict):
        return {}
    if payload.get("service_id") != GATEWAY_SERVICE_ID:
        return {}
    return payload


def _port_in_use(port: int) -> bool:
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.settimeout(0.5)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def _run_cli(*args: str) -> int:
    """Run a flowly CLI command in a child process.

    The service commands are typer entry points; running them as a child
    keeps this caller decoupled from their signatures and streams their
    output unchanged. The child inherits FLOWLY_HOME.
    """
    return subprocess.run([sys.executable, "-m", "flowly", *args]).returncode


def persist_gateway_port(port: int) -> None:
    """Keep ``port`` as this agent's gateway port (``config.gateway.port``)."""
    from flowly.config.loader import load_config, save_config

    config = load_config()
    config.gateway.port = port
    save_config(config)


def _leave_another_users_port(port: int) -> int:
    """A free port, kept for next time, when another user of this computer holds ``port``.

    Ports are per computer: with two people signed in, the first agent holds
    18790 and the second could never start. Only another user's listener moves
    this agent; one of this user's own goes through ``take_over_port``.
    """
    from flowly.integrations.port_owner import move_off_another_users_port

    moved = move_off_another_users_port(port, persist_gateway_port)
    if moved != port:
        console.print(
            f"[yellow]Port {port} is used by another user of this computer;[/] "
            f"this agent uses port {moved} from now on."
        )
    return moved


def take_over_port(port: int) -> bool:
    """Offer to stop the installed gateway service that holds *port*.

    Developing on Flowly means serving the port everything already talks to
    — Desktop, the TUI, iOS via the relay — and on an installed machine the
    background service is what's holding it. Stopping that by hand is a
    two-command dance people get wrong in both directions: ``kill`` doesn't
    stick (launchd's KeepAlive and systemd's Restart=always bring it right
    back), and the service is easy to forget to restore afterwards, leaving
    the machine with no agent for channels or cron. So the gateway command
    handles the handover itself and puts the service back on exit.

    Only the machine's own service is ever touched: a busy port with no
    installed unit (another app, a gateway started by hand) is left alone
    and surfaces as the normal bind error.

    Returns True when the service was stopped and must be restored on exit.
    """
    if not _port_in_use(port):
        return False

    # Desktop's gateway is registered through SMAppService with KeepAlive, so
    # stopping it from here does not stick — launchd restarts it within
    # seconds — and unregistering it is something only the signed app can do.
    # Naming the one place that works beats offering a handover that cannot
    # complete, and beats the old advice of `flowly service stop`, which does
    # nothing at all when Desktop owns the port.
    if _gateway_identity(port).get("runtime_owner") == "desktop":
        console.print(
            f"[yellow]Port {port} is served by Flowly Desktop.[/]\n"
            "  Stop it there — Dashboard → [bold]Stop[/bold] — then run this again."
        )
        raise typer.Exit(code=1)

    if _installed_service_unit() is None:
        return False

    console.print(
        f"[yellow]Port {port} is held by your installed Flowly gateway service.[/]"
    )
    if not sys.stdin.isatty():
        console.print(
            "  Stop it first:  [bold]flowly service stop[/bold]\n"
            "  When finished:  [bold]flowly service install --start[/bold]"
        )
        raise typer.Exit(code=1)

    from rich.prompt import Confirm

    if not Confirm.ask("  Stop it and serve this port from this checkout?", default=True):
        console.print("  Left it running — nothing changed.")
        raise typer.Exit(code=0)

    if _run_cli("service", "stop") != 0:
        console.print(
            "[red]✗[/red] Couldn't stop the service — run "
            "[bold]flowly service stop[/bold] yourself, then retry."
        )
        raise typer.Exit(code=1)
    console.print(
        "[green]✓[/green] Service stopped — it will be restored when this gateway exits."
    )
    return True


def restore_service(port: int) -> None:
    """Reinstall + restart the service ``take_over_port`` stopped."""
    console.print("\nRestoring the background service…")
    if _run_cli("service", "install", "--port", str(port), "--start") == 0:
        console.print(f"[green]✓[/green] Background service is back on port {port}.")
    else:
        console.print(
            "[yellow]Couldn't restore it — run: flowly service install --start[/yellow]"
        )


def loopback_auth_required(config, local_runtime: bool) -> bool:
    """Whether a loopback-bound gateway still demands its token.

    Desktop-managed runtimes always do; so does a gateway configured with
    ``gateway.requireAuth`` because a same-host proxy carries remote clients.
    """
    return bool(local_runtime or config.gateway.require_auth)


def gateway(
    port: int = typer.Option(0, "--port", "-p", help="Gateway port. Overrides config.gateway.port (default 18790)."),
    verbose: bool = typer.Option(False, "--verbose", "-v", help="Verbose output"),
    persona: str = typer.Option("", "--persona", help="Bot persona (default, jarvis, pirate, samurai, casual, professor, butler, friday)"),
    host: str = typer.Option("", "--host", help="Bind address. Use 0.0.0.0 (or the VPS IP) to accept remote desktop clients. Overrides config.gateway.host (default 127.0.0.1)."),
    remote: bool = typer.Option(False, "--remote", help="Accept connections from your phone / other devices — plain-language alias for --host 0.0.0.0 (a token is ensured automatically)."),
    token: str = typer.Option("", "--token", help="Set an explicit remote-access token (persisted). Otherwise one is auto-generated on first non-loopback bind."),
    rotate_token: bool = typer.Option(False, "--rotate-token", help="Generate a fresh remote-access token before starting (invalidates the old one), print it, and persist it."),
    rotate_cert: bool = typer.Option(False, "--rotate-cert", help="Make the gateway a new encryption key before starting. Every app must pair again (scan the new code)."),
    local_runtime: bool = typer.Option(
        False,
        "--local-runtime",
        hidden=True,
        help="Run a Desktop-managed, loopback-only profile backend.",
    ),
    wait_for_provider: bool = typer.Option(
        False,
        "--wait-for-provider",
        help="Start even with no model provider yet, and take one when you sign in "
             "(services run this way, so they never crash-loop).",
    ),
):
    """Start the flowly gateway."""
    # Windows: make stdout/stderr encode the Unicode glyphs we print (✓, →, the
    # banner) without crashing. Run headless or redirected to a log file (Task
    # Scheduler service), Python defaults to the legacy code page (cp1252) and
    # rich's console.print raises UnicodeEncodeError, aborting startup. Force
    # UTF-8 with replacement so output degrades to "?" instead of killing the
    # gateway. Belt-and-braces alongside PYTHONUTF8=1 in the service wrapper.
    if platform.system() == "Windows":
        for _stream in (sys.stdout, sys.stderr):
            try:
                _stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass

    from flowly.config.loader import load_config, get_data_dir
    from flowly.bus.queue import MessageBus
    from flowly.providers.factory import build_provider
    from flowly.agent.loop import AgentLoop
    from flowly.channels.manager import ChannelManager
    from flowly.cron.service import CronService, CronStoreLoadError, is_silent_response
    from flowly.cron.types import CronJob
    from flowly.cron import script_runner, skill_loader
    from flowly.cron.context import cron_context
    from flowly.activity.recorder import ROUTINE_METADATA_KEY
    from flowly.agent import inflight

    # Tools hidden from the agent during cron runs.
    #
    # `cron` / `message` are removed during cron runs — no recursive
    # job scheduling, no direct DMs (delivery is handled by the gateway).
    #
    # The rest are side-effect integrations (Drive, Gmail, Linear, etc.)
    # that the agent otherwise tends to reach for when producing a
    # "deliverable" — even when the job message just asks for a summary.
    # Users can still hit these manually from chat; a scheduled run just
    # shouldn't silently create Docs or send emails behind their back.
    # If a cron genuinely needs one of these, it should use a `script`
    # (which runs with full system privileges on the bot machine).
    CRON_DISABLED_TOOLS = [
        # cron/message are structural — a scheduled run must never recursively
        # schedule more jobs or DM the user directly (delivery is the
        # gateway's job). Keeping these blocked is non-negotiable.
        "cron",
        "message",
        # A scheduled run does its work itself. Background spawners report
        # back on a later turn, which a cron tick never has.
        "spawn",
        "agent_followup",
        "code_session",
        "message_profile",
        # NOTE: Side-effect integrations (google_drive, email, linear, etc.)
        # are NOT blocked here by default. If the user says "every morning
        # draft a Gmail reply" the cron must be able to call gmail. The
        # cron system prompt (built in on_cron_job below) steers the agent
        # AWAY from these unless the task explicitly asks — that's softer
        # and more user-respecting than a blanket blacklist.
    ]

    # Tools whose `path` argument names a file the run produced. Kept to the
    # tools that take an explicit path so the recorded list is exact — a shell
    # command's output redirection would only ever be a guess.
    CRON_FILE_WRITING_TOOLS = {"write_file", "edit_file"}

    # The argument worth showing next to a tool's name, most specific first.
    # "web_search" alone says a run searched; "web_search — flowly pricing"
    # says what it went looking for, which is the part worth reading later.
    CRON_ACTION_DETAIL_KEYS = (
        "query", "q", "search", "command", "cmd", "url", "path",
        "to", "title", "task", "prompt", "text", "name",
    )
    CRON_ACTION_DETAIL_MAX = 120

    def _tool_call_args(raw_arguments) -> dict | None:
        """Decode a tool call's arguments, however the provider sent them.

        Some hand over a JSON string, some a decoded mapping. Malformed JSON
        is normal enough mid-stream that it isn't worth logging — the call
        simply goes unsummarised.
        """
        args = raw_arguments
        if isinstance(args, str):
            try:
                args = json.loads(args)
            except (ValueError, TypeError):
                return None
        return args if isinstance(args, dict) else None

    def _tool_call_path(args: dict | None) -> str | None:
        """The file a write-style tool call targets."""
        path = (args or {}).get("path")
        return path.strip() if isinstance(path, str) and path.strip() else None

    def _tool_call_detail(args: dict | None) -> str:
        """A one-line summary of what a tool call was asked to do."""
        for key in CRON_ACTION_DETAIL_KEYS:
            value = (args or {}).get(key)
            if not isinstance(value, str):
                continue
            text = " ".join(value.split())
            if not text:
                continue
            if len(text) > CRON_ACTION_DETAIL_MAX:
                text = text[: CRON_ACTION_DETAIL_MAX - 1].rstrip() + "…"
            return text
        return ""

    from flowly.heartbeat.service import HeartbeatService
    from flowly.gateway.server import GatewayServer

    import logging

    from flowly.gateway_logs import bridge as _log_bridge

    # Library records join Flowly's own log (and so Settings → Logs), with the
    # known noise — scanner probes, channel reconnects — turned down.
    _log_bridge.install(logging.DEBUG if verbose else logging.WARNING)

    # Bot-side daily file sink (additive). Under a service manager we then drop
    # loguru's default stderr sink, because stderr is redirected to the
    # never-rotated flowly-gateway.err.log and would duplicate the whole log
    # there (unbounded disk growth). The rotated gateway.log keeps the full log;
    # .err.log is left to capture only raw crash output.
    _install_gateway_file_sink(level="DEBUG" if verbose else "INFO")
    if _GATEWAY_FILE_SINK_ID is not None and _should_drop_stderr_sink(sys.stderr):
        try:
            logger.remove(0)  # loguru's default stderr handler
        except (ValueError, OSError):
            pass
    else:
        # In a terminal, show what the file keeps: INFO unless --verbose.
        # Loguru's default sink prints DEBUG, which floods the terminal with
        # internals (store paths, per-connection chatter).
        try:
            logger.remove(0)
            logger.add(sys.stderr, level="DEBUG" if verbose else "INFO")
        except (ValueError, OSError):
            pass

    from flowly.sandbox.cli_wrap import skipped_reason

    skipped = skipped_reason()
    if skipped == "claude_code":
        logger.warning(
            "[sandbox] started without Flowly's sandbox: an agent of this home runs on Claude Code, "
            "which reads its sign-in from this computer's keychain and keeps its own files "
            "(FLOWLY_SANDBOX=1 keeps the sandbox, and Claude Code then cannot run)")
    elif skipped == "code_sessions":
        logger.warning(
            "[sandbox] started without Flowly's sandbox: an agent of this home has code sessions on, "
            "and Claude Code and Codex read their sign-ins from this computer and keep their own "
            "files (FLOWLY_SANDBOX=1 keeps the sandbox, and code sessions then cannot run)")

    from flowly import __banner__
    console.print(f"[cyan]{__banner__.format(version=__version__)}[/cyan]")

    # Load .env from data dir (contains MOLTBOT_PROXY_JWT_SECRET, API keys, etc.)
    data_dir = get_data_dir()
    env_file = data_dir / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key, value = key.strip(), value.strip()
            if key and key not in os.environ:
                os.environ[key] = value

    config = load_config()

    # Port resolution: an explicit --port wins; otherwise the configured
    # gateway.port. The CLI used to hardcode 18790 here while the desktop's
    # local-bot health probe reads gateway.port from config — the moment the
    # configured port drifted from the default, an externally-started
    # `flowly gateway` became invisible to the desktop dashboard even though
    # it was perfectly healthy. One source of truth ends that split.
    port = port if local_runtime else resolve_gateway_port(port, config)
    if not local_runtime:
        port = _leave_another_users_port(port)

    # If the installed background service holds this port, offer to take it
    # over for this session (and restore it on exit). This is the entire
    # "develop from a checkout" story: no separate script, no second config.
    from flowly import self_restart

    # A gateway restarted in place inherits the takeover of the one it replaced.
    inherited_takeover = os.environ.pop(self_restart.RESTORE_SERVICE_ENV, "") == str(port)
    service_taken_over = False if local_runtime else (inherited_takeover or take_over_port(port))

    console.print(f"Starting gateway on port {port}...")

    # ── Remote access: bind host + auth token resolution ──────────────────
    # --host overrides the configured bind address. Loopback (127.0.0.1) needs
    # no auth; binding to a non-loopback host exposes the gateway to the
    # network, so a token is required — we auto-generate + persist + print one
    # if none is set, mirroring how a self-hosted server hands you a key.
    from flowly.gateway.auth import generate_gateway_token, is_loopback_host
    from flowly.config.loader import save_config

    # --remote is the friendly alias for --host 0.0.0.0; an explicit --host
    # still wins, otherwise fall back to the configured bind address.
    if local_runtime:
        effective_host = "127.0.0.1"
    elif host.strip():
        effective_host = host.strip()
    elif remote:
        effective_host = "0.0.0.0"
    else:
        effective_host = config.gateway.host
    auth_token = (config.gateway.token or "").strip()
    remote_exposed = not is_loopback_host(effective_host)

    _token_changed = False
    if local_runtime:
        auth_token = token.strip() or generate_gateway_token()
    elif token.strip():
        auth_token = token.strip()
        _token_changed = True
    elif rotate_token:
        auth_token = generate_gateway_token()
        _token_changed = True
    elif (remote_exposed or config.gateway.require_auth) and not auth_token:
        auth_token = generate_gateway_token()
        _token_changed = True
    elif not auth_token and config.channels.web.enabled and config.channels.web.relay_url:
        # The relay screen bridge enters this gateway's display routes, which
        # always demand the token. Loopback stays exempt for other clients.
        auth_token = generate_gateway_token()
        _token_changed = True

    if not local_runtime and (_token_changed or (host.strip() and config.gateway.host != effective_host)):
        config.gateway.token = auth_token
        if host.strip():
            config.gateway.host = effective_host
        try:
            save_config(config)
        except Exception as e:  # pragma: no cover — never block startup
            logger.warning(f"[Gateway] Could not persist gateway config: {e}")

    # Its own key for other machines (flowly/gateway/tls.py): "auto" encrypts
    # when it listens beyond this machine. Its own callers keep plain HTTP.
    tls_mode = config.gateway.tls
    from flowly.gateway.tls import encrypts

    tls_on = not local_runtime and encrypts(tls_mode, remote_exposed)
    tls_identity = None
    if tls_on:
        from flowly.gateway.tls import ensure_identity, rotate as rotate_tls_identity

        try:
            tls_identity = (rotate_tls_identity if rotate_cert else ensure_identity)([effective_host])
        except Exception as e:  # never block startup: unencrypted, and said
            logger.warning(f"[Gateway] Could not make the gateway's encryption key: {e}")
            console.print(f"[bold red]Encryption is off:[/bold red] the gateway could not make its key ({e}).")
    allow_plain_remote = config.gateway.allow_plain_remote

    if remote_exposed and auth_token:
        _bind_all = effective_host in ("0.0.0.0", "::")
        console.print(
            "\n[bold yellow]Remote access enabled[/bold yellow] — from the desktop, "
            "Settings → Connection → Your server:"
        )
        if _bind_all:
            console.print(
                "  Host/IP : [bold]<this server's public IP>[/bold]   "
                "[dim](listening on all interfaces; find it with `curl -s ifconfig.me`)[/dim]"
            )
        else:
            console.print(f"  Host/IP : [bold]{effective_host}[/bold]")
        console.print(f"  Port    : [bold]{port}[/bold]")
        console.print(f"  Token   : [bold]{auth_token}[/bold]")
        if tls_identity is not None:
            console.print(f"  Key     : [bold]{tls_identity.fingerprint}[/bold]   [dim](the app shows the same when you pair)[/dim]")
            console.print(
                "[dim]Connections from your devices are encrypted with this gateway's own key. "
                "The token is secret (a new one: `flowly service rotate-token`; a new key too: add --new-key).[/dim]"
            )
            if allow_plain_remote:
                console.print(
                    "[dim]Apps too old to encrypt still connect unencrypted. Once yours are updated, refuse them: "
                    "set gateway.allowPlainRemote to false in config.json.[/dim]\n"
                )
            else:
                console.print("[dim]Unencrypted connections from other devices are refused.[/dim]\n")
        else:
            console.print(
                "[dim]The token is secret (a new one: `flowly service rotate-token`). "
                "Expose only over TLS (reverse proxy) or a private network (Tailscale/VPN).[/dim]\n"
            )

        # Same values as a scannable code. Use the LAN IP when bound to all
        # interfaces (instant, no network call — never slow gateway startup);
        # an explicit --host is encoded as-is.
        from flowly.gateway.remote_info import detect_lan_ip
        from flowly.gateway.remote_qr import remote_qr_markup

        qr_host = detect_lan_ip() if _bind_all else effective_host
        qr = remote_qr_markup(qr_host, port, auth_token, pin=tls_identity.pin if tls_identity else "") if qr_host else None
        if qr:
            console.print(f"  [bold]Scan with the Flowly app[/bold] [dim]({qr_host}:{port})[/dim]\n")
            console.print(qr)
            console.print()

    # Prune the audit log before anything else writes to it. Best-effort —
    # never blocks startup if the disk / filesystem is misbehaving.
    if config.audit.enabled:
        try:
            from flowly.audit.retention import prune_audit_logs
            from flowly.profile import get_flowly_home
            prune_audit_logs(
                audit_dir=get_flowly_home() / "audit",
                retention_days=config.audit.retention_days,
                max_size_mb=config.audit.max_size_mb,
            )
        except Exception as e:
            logger.debug(f"[Gateway] Audit retention skipped: {e}")

    # Prune generated media (~/.flowly/media) so generation can't fill the disk
    # over time — the disk-cleanup plugin deliberately protects this folder, so
    # nothing else reclaims it. Best-effort; never blocks startup. Settings live
    # in config (media.retention); the FLOWLY_MEDIA_* env vars still override
    # them for a one-off run.
    # Same settings and the same keepers as every other prune
    # (flowly/media/retention.py prune_configured).
    from flowly.media.retention import prune_configured

    prune_configured()

    # Bring the media library index in step with the directory we just pruned,
    # and — once, on the first run that has this feature — recover provenance
    # for everything generated before the index existed. Both are I/O in a
    # worker thread and neither may delay the gateway coming up, so this is
    # fire-and-forget: a library that is a few seconds stale is invisible; a
    # gateway that takes a few seconds longer to accept connections is not.
    _start_media_library_sync()

    # Resolve persona: CLI flag overrides config
    active_persona = persona if persona else config.agents.defaults.persona
    if active_persona:
        console.print(f"[dim]Persona: {active_persona}[/dim]")

    # Create components
    bus = MessageBus()

    # Pick the active LLM provider: Flowly hosted (signed-in account)
    # wins when enabled; otherwise the BYOK priority cascade. The choice
    # is centralised in resolve_active_provider() so the integrations
    # modal and the gateway agree on what's running.
    from flowly.integrations.active_provider import resolve_active_provider
    active = resolve_active_provider(config)
    # `is True`: called as a plain function, the default is Typer's OptionInfo.
    if active is None and wait_for_provider is True:
        # Installed before its owner signed in (Flowly Desktop's first launch,
        # a service set up before `flowly login`): it runs, answers "no model
        # yet", and signing in hot-reloads the real provider (on_provider_reload).
        from flowly.integrations.active_provider import ActiveProvider

        active = ActiveProvider(key="none", api_key="", api_base=None, source="none yet: waiting for sign-in")
    if active is None:
        console.print("[red]Error: No LLM provider available.[/red]")
        console.print(
            "Configure one first — the gateway can't start without a provider:"
        )
        console.print(
            "  [bold]flowly setup[/bold]                          "
            "[dim]— pick a provider (or sign in with `flowly login`)[/dim]"
        )
        console.print(
            "  [bold]flowly setup byok <provider> --key <KEY>[/bold]  "
            "[dim]— one-shot CLI (openrouter / anthropic / openai / …)[/dim]"
        )
        raise typer.Exit(1)

    console.print(f"[dim]LLM provider: {active.source}[/dim]")

    # Fallback keys only make sense for BYOK; Flowly's auth is a single
    # refreshable Firebase token, not a rotation pool.
    fallback_keys: list[str] = []
    if active.key != "flowly":
        provider_cfg = getattr(config.providers, active.key, None)
        if provider_cfg is not None:
            fallback_keys = getattr(provider_cfg, "fallback_keys", []) or []

    if active.key == "none":
        from flowly.providers.no_provider import NoProvider

        provider = NoProvider(config.agents.defaults.model)
    else:
        provider = build_provider(
            active,
            default_model=config.agents.defaults.model,
            fallback_keys=fallback_keys,
            config=config,
        )

    # Create cron service first (agent needs it)
    cron_store_path = get_data_dir() / "cron" / "jobs.json"
    cron = CronService(cron_store_path)

    # Build compaction config from settings
    from flowly.compaction.builder import build_compaction_config
    compaction_config = build_compaction_config(config.agents.defaults.compaction)

    # Build exec config
    from flowly.exec.types import ExecConfig
    exec_cfg = config.tools.exec
    # security/ask come from the approvals store, not config.json — see
    # ExecToolConfig docstring. Only the runtime knobs flow through here.
    exec_config = ExecConfig(
        enabled=exec_cfg.enabled,
        timeout_seconds=exec_cfg.timeout_seconds,
        max_output_chars=exec_cfg.max_output_chars,
        approval_timeout_seconds=exec_cfg.approval_timeout_seconds,
    )

    # Sync bundled skills — manifest-based, respects user edits
    from flowly.skills.sync import ensure_synced
    ensure_synced(quiet=True)

    # Create agent with cron service
    agent = AgentLoop(
        bus=bus,
        provider=provider,
        workspace=config.workspace_path,
        model=config.agents.defaults.model,
        action_temperature=config.agents.defaults.action_temperature,
        action_tool_retries=config.agents.defaults.action_tool_retries,
        max_iterations=config.agents.defaults.max_tool_iterations,
        soft_warn_at_iteration=config.agents.defaults.soft_warn_at_iteration,
        brave_api_key=config.tools.web.search.api_key or None,
        cron_service=cron,
        context_messages=config.agents.defaults.context_messages,
        compaction_config=compaction_config,
        exec_config=exec_config,
        trello_config=config.integrations.trello,
        voice_config=config.integrations.voice,
        x_config=config.integrations.x,
        persona=active_persona,
        memory_search_config=config.agents.defaults.memory_search,
        state_dir=get_data_dir(),
        main_config=config,
    )
    # The gateway continues subagents a restart stopped (their checkpoints
    # and suspend-on-shutdown); a CLI session leaves them to it.
    agent.subagents.resume_enabled = True

    # Set cron job callback (needs agent to be created first)
    async def on_cron_job(job: CronJob) -> str | None:
        """Execute a cron job through the agent, publishing its live output.

        The run identity comes from the CronService record registered just
        before this callback fires, so the partial output is filed under the
        same ``runId`` the ``cron.started`` event announced. Registering the
        run in the in-flight registry is what makes a scheduled job watchable
        WHILE it runs: every surface — desktop, iOS, TUI, over relay or direct
        gateway alike — reads it back through the ordinary
        ``cron.output`` / ``chat.inflight`` path, with no cron-specific
        streaming transport to keep in sync.
        """
        if job.payload.kind == "workflow":
            # A flow's schedule trigger starts the flow; it is never an agent turn.
            return await fire_workflow_job(gateway_server.profile_host, job)
        run = cron.current_run(job.id) or {}
        run_id = str(run.get("runId") or uuid.uuid4())
        session_key = str(run.get("sessionKey") or f"cron:{job.id}")

        # The job's prompt is the run's "user" turn — a watcher joining
        # mid-run sees WHAT was asked, not just a reply materialising.
        inflight.begin(session_key, run_id, job.payload.message or job.name)
        try:
            with cron_context():
                return await _on_cron_job_inner(
                    job, run_id=run_id, session_key=session_key
                )
        finally:
            # Every exit — success, agent error, timeout, cancellation — must
            # retire the entry, or a finished run keeps rendering as live.
            inflight.finish(session_key, run_id)

    async def _on_cron_job_inner(
        job: CronJob, *, run_id: str, session_key: str
    ) -> str | None:
        """Actual implementation, wrapped by cron_context() above so the
        executor's approval gate and any cron-aware downstream code can
        detect we're inside a scheduled run."""

        # Tools this run has called, in order. Reported to the scheduler as
        # they happen so the archived transcript records what the run DID,
        # not only what it concluded.
        run_actions: list[str] = []
        # Files the run wrote. A scheduled job's deliverable is often a file
        # ("write the report to ~/Desktop") that leaves nothing in the reply,
        # so the path is the only trace of what it produced.
        run_files: list[str] = []

        async def _record_delta(delta: str) -> None:
            """Accumulate streamed text for watchers of this run."""
            inflight.append(session_key, run_id, delta)

        async def _record_iteration(event: dict) -> None:
            """Accumulate one tool turn so watchers get the live tool panel,
            not just the text between tool calls."""
            inflight.append_iteration(session_key, run_id, {**event, "runId": run_id})

            if event.get("role") != "assistant":
                return

            called: list[str] = []
            wrote: list[str] = []
            for call in event.get("tool_calls") or []:
                fn = (call or {}).get("function") or {}
                name = fn.get("name")
                if not name:
                    continue

                args = _tool_call_args(fn.get("arguments"))
                detail = _tool_call_detail(args)
                # `name — detail` is the archive's line format; the detail is
                # what makes a past run's action list worth reading.
                called.append(f"{name} — {detail}" if detail else str(name))

                if name in CRON_FILE_WRITING_TOOLS:
                    path = _tool_call_path(args)
                    if path and path not in run_files and path not in wrote:
                        wrote.append(path)

            if called:
                run_actions.extend(called)
                cron.record_run_actions(job.id, run_actions)
            if wrote:
                run_files.extend(wrote)
                cron.record_run_files(job.id, run_files)

        async def _notify_error(error_text: str) -> None:
            """Send an error notification to the user if deliver is configured."""
            channel = job.payload.channel or "telegram"
            to = job.payload.to
            if job.payload.deliver and to:
                from flowly.bus.events import OutboundMessage
                await bus.publish_outbound(OutboundMessage(
                    channel=channel,
                    chat_id=to,
                    content=f"⚠️ Scheduled task '{job.name}' failed:\n{error_text}",
                ))

        def _inject_cron_result_to_session(
            job: CronJob, result: str, *, is_error: bool = False
        ) -> None:
            """Inject cron job result into the user's original session so the
            agent is aware of what happened when the user continues chatting."""
            channel = job.payload.channel or "telegram"
            chat_id = job.payload.to
            if not chat_id:
                return
            session_key = f"{channel}:{chat_id}"
            session = agent.sessions.get_or_create(session_key)
            status = "ERROR" if is_error else "COMPLETED"
            session.add_message(
                "system",
                f"[Cron Job {status}: {job.name}]\n{result}",
            )
            agent.sessions.save(session)

        if job.payload.kind == "tool_call":
            tool_name = job.payload.tool_name
            if not tool_name:
                raise ValueError(f"Cron job '{job.id}' is tool_call but tool_name is missing")

            delivery_channel = job.payload.channel or "telegram"
            delivery_to = job.payload.to

            # Rehydrate tool contexts for direct cron-triggered tool execution.
            if delivery_to:
                for context_tool_name in ("message", "spawn", "cron", "voice_call"):
                    context_tool = agent.tools.get(context_tool_name)
                    if context_tool and hasattr(context_tool, "set_context"):
                        context_tool.set_context(delivery_channel, delivery_to)

            try:
                enabled_toolsets, disabled_toolsets = agent._resolve_toolset_route("cron")
                result = await agent.tools.execute(
                    tool_name,
                    job.payload.tool_args or {},
                    platform="cron",
                    enabled_toolsets=enabled_toolsets,
                    disabled_toolsets=disabled_toolsets,
                )
            except Exception as e:
                err = f"Tool '{tool_name}' raised an exception: {e}"
                logger.error(f"Cron job '{job.name}' tool_call failed: {e}")
                _inject_cron_result_to_session(job, err, is_error=True)
                await _notify_error(err)
                return f"__error__:{err}"

            is_error = bool(result and result.startswith("Error"))

            # Inject result into user's session so agent knows what happened
            _inject_cron_result_to_session(job, result or "✓ Done.", is_error=is_error)

            if job.payload.deliver and delivery_to:
                from flowly.bus.events import OutboundMessage
                await bus.publish_outbound(OutboundMessage(
                    channel=delivery_channel,
                    chat_id=delivery_to,
                    content=result or "✓ Done.",
                ))

            return result

        # ─── Pre-run script ────────────────────────────────────────────
        # If the job has a `script` field, run it BEFORE the agent turn so
        # the agent sees fresh data. Script stdout is injected into the
        # prompt under a "## Script Output" header; errors become a
        # "## Script Error" section the agent is told to surface. If the
        # script signals `{"wakeAgent": false}` as its last JSON line, we
        # skip the agent turn entirely (no-op data-collection runs).
        script_preamble = ""
        if job.script:
            # Run the blocking subprocess off the event loop — `script_runner.run`
            # does a synchronous `subprocess.run(..., timeout=120)`, so calling it
            # inline would freeze the WHOLE gateway (all channels, WS, REST,
            # heartbeat, other cron) for the script's entire duration. to_thread
            # keeps the loop serving everyone else while the script runs.
            script_result = await asyncio.to_thread(script_runner.run, job.script)
            script_preamble = script_runner.format_for_prompt(script_result)
            if script_result.success and not script_result.wake_agent:
                logger.info(
                    f"Cron job '{job.name}': script returned wakeAgent=false — "
                    f"skipping agent turn"
                )
                return "[SILENT]"

        # ─── Skill preamble ────────────────────────────────────────────
        # Load skill bodies and inject them as [SYSTEM:]-banners ahead of
        # the user prompt. Missing skills are a soft fail — the job still
        # runs with a ⚠️ notice so the agent can surface the gap.
        skill_preamble = ""
        if job.skills:
            try:
                sp = await skill_loader.build_skill_preamble(
                    job.skills, agent.workspace
                )
                skill_preamble = sp.preamble
                if sp.skipped:
                    logger.warning(
                        f"Cron job '{job.name}': skills skipped — {sp.skipped}"
                    )
            except Exception as e:
                logger.error(f"Cron job '{job.name}' skill load failed: {e}")
                skill_preamble = (
                    f"[SYSTEM: Skill loading failed ({e}). "
                    "Start your response with a brief notice to the user.]"
                )

        def _augment(body: str) -> str:
            parts = [p for p in (script_preamble, skill_preamble, body) if p]
            return "\n\n".join(parts)

        # Per-job model override, with config hot-reload for the default.
        # If the job pins a specific model, use it; otherwise re-read the
        # current default from disk so config edits take effect without a
        # gateway restart. agent.model (set at startup) remains the final
        # fallback if the fresh config can't be loaded.
        if job.model:
            model_override = job.model
        else:
            try:
                from flowly.config.loader import load_config
                fresh_cfg = load_config()
                fresh_default = fresh_cfg.agents.defaults.model or None
                model_override = fresh_default if fresh_default != agent.model else None
            except Exception as e:
                logger.debug(f"Cron: config hot-reload failed (non-fatal): {e}")
                model_override = None

        # Build the prompt - if delivery is requested, tell agent to return plain text
        prompt = job.payload.message

        if job.payload.deliver:
            channel = job.payload.channel or "telegram"
            if job.payload.to:
                # Tell agent to return plain text — we handle delivery automatically
                cron_body = (
                    f"[Scheduled Task: {job.name}]\n"
                    f"{job.payload.message}\n\n"
                    "# Delivery contract\n"
                    "Your final response will be delivered automatically as plain text. "
                    "You don't need to use the `message` tool, create Google Docs/Drive "
                    "files, send emails, create calendar events, or open Linear issues "
                    "unless the task ABOVE explicitly asks for it. The user reads your "
                    "text reply — that's the whole deliverable.\n"
                    "\n"
                    "# How to work\n"
                    "Do the task yourself with the tools it needs, then reply. Stop "
                    "as soon as you have what the task asks for: if one `web_search` "
                    "or `web_fetch` answers it, that is enough.\n"
                    "\n"
                    "Don't add deliverables nobody asked for — no 'also saving to "
                    "Drive', no email, no looking up an artifact you just wrote. Your "
                    "final text reply is the deliverable.\n"
                    "\n"
                    "If any tool fails, include a one-sentence error note in your reply. "
                    "Then STOP."
                )
                cron_prompt = _augment(cron_body)
                try:
                    # Resolve the real (user-facing) delivery coordinates so
                    # tools that capture session context during the cron run
                    # never persist the literal "cron" channel. Origin is
                    # the strongest signal; payload.channel/to is a fallback
                    # for legacy jobs created before origin tracking.
                    origin_channel = (
                        (job.origin.platform if job.origin else None)
                        or job.payload.channel
                    )
                    origin_chat_id = (
                        (job.origin.chat_id if job.origin else None)
                        or job.payload.to
                    )

                    response = await agent.process_direct(
                        cron_prompt,
                        session_key=session_key,
                        model_override=model_override,
                        disabled_tools=CRON_DISABLED_TOOLS,
                        skip_memory=True,
                        skip_context_files=True,
                        origin_channel=origin_channel,
                        origin_chat_id=origin_chat_id,
                        stream_callback=_record_delta,
                        on_iteration=_record_iteration,
                        run_id=run_id,
                        # The activity journal names the task after its routine
                        # and keeps the owner's words, not this wrapper.
                        extra_metadata={ROUTINE_METADATA_KEY: {"name": job.name, "request": job.payload.message}},
                    )
                except Exception as e:
                    err = f"Agent execution failed: {e}"
                    logger.error(f"Cron job '{job.name}' agent_turn failed: {e}")
                    await _notify_error(err)
                    return f"__error__:{err}"

                delivery_error: str | None = None
                if response and not is_silent_response(response):
                    # Local surfaces (desktop / iOS / TUI reached over the
                    # gateway) have no outbound channel adapter, so
                    # publish_outbound silently drops the result — that's the
                    # "gateway cron never lands in chat" bug. Push those over the
                    # gateway WS instead (the same out-of-band path board results
                    # use). Relay ("web") and real channels (telegram/…) keep the
                    # adapter path below, so the working relay flow is untouched.
                    _local = origin_channel in ("cli", "tui", "desktop", "ios", "android")
                    _gw = getattr(agent, "_gateway_server", None)
                    if _local and _gw is not None and hasattr(_gw, "push_session_message"):
                        _sk = f"{origin_channel}:{origin_chat_id}"
                        # Persist into the origin chat session so the result
                        # SURVIVES A RELOAD. The cron turn ran in its own
                        # "cron:{id}" session, so chat.history for the user's chat
                        # wouldn't otherwise contain it — the live push alone
                        # shows it until you leave and come back. (The relay path
                        # gets this for free via its Firestore write.)
                        try:
                            _sess = agent.sessions.get_or_create(_sk)
                            _sess.add_message("assistant", response)
                            agent.sessions.save(_sess)
                        except Exception as pe:
                            logger.warning(
                                f"Cron '{job.name}' history persist failed: {pe}"
                            )
                        try:
                            await _gw.push_session_message(_sk, response)
                        except Exception as de:
                            delivery_error = f"{type(de).__name__}: {de}"
                            logger.error(
                                f"Cron '{job.name}' gateway push failed: {delivery_error}"
                            )
                        # APNs/FCM via the relay too — the WS push only reaches a
                        # FOREGROUNDED app; this wakes a closed/backgrounded one.
                        # Fire-and-forget; no-op if no device registered push.
                    else:
                        from flowly.bus.events import OutboundMessage
                        try:
                            await bus.publish_outbound(OutboundMessage(
                                channel=channel,
                                chat_id=job.payload.to,
                                content=response,
                            ))
                        except Exception as de:
                            # Delivery failures are tracked separately from
                            # agent failures — the agent succeeded, the outbound
                            # transport is what's broken. Don't fail the run.
                            delivery_error = f"{type(de).__name__}: {de}"
                            logger.error(
                                f"Cron '{job.name}' delivery failed: {delivery_error}"
                            )
                elif is_silent_response(response):
                    logger.info(
                        f"Cron job '{job.name}': agent returned [SILENT] — "
                        f"skipping delivery"
                    )

                cron.mark_delivery_error(job.id, delivery_error)

                return response
            else:
                # No specific target. This is the Schedule-screen path for a
                # remote gateway: the run is archived under cron.output and
                # should not be injected into a chat, but a closed iOS app still
                # needs a banner when the job finishes.
                prompt = (
                    f"[Scheduled Task: {job.name}]\n"
                    f"{job.payload.message}\n\n"
                    "Return the result as plain text. It will be saved to the "
                    "scheduled task output view automatically; do not use the "
                    "message tool. If any tool fails or returns an error, report "
                    "it clearly in your final response."
                )

        try:
            fallback_origin_channel = (
                (job.origin.platform if job.origin else None)
                or job.payload.channel
            )
            fallback_origin_chat_id = (
                (job.origin.chat_id if job.origin else None)
                or job.payload.to
            )
            response = await agent.process_direct(
                _augment(prompt),
                session_key=session_key,
                model_override=model_override,
                disabled_tools=CRON_DISABLED_TOOLS,
                skip_memory=True,
                skip_context_files=True,
                origin_channel=fallback_origin_channel,
                origin_chat_id=fallback_origin_chat_id,
                stream_callback=_record_delta,
                on_iteration=_record_iteration,
                run_id=run_id,
                extra_metadata={ROUTINE_METADATA_KEY: {"name": job.name, "request": job.payload.message}},
            )
        except Exception as e:
            err = f"Agent execution failed: {e}"
            logger.error(f"Cron job '{job.name}' agent_turn failed: {e}")
            await _notify_error(err)
            return f"__error__:{err}"

        return response

    cron.on_job = on_cron_job
    cron.on_missed = lambda job, due_ms: tell_missed_workflow_job(gateway_server.profile_host, job, due_ms)

    # Wire the inactivity watchdog so long-running cron jobs aren't
    # guillotined by a wall-clock timer. The poller reads the agent's
    # activity summary every 5s and only kills the run if NO progress
    # (no stream chunk, no tool call, no API response) has happened
    # for _JOB_TIMEOUT_S seconds — activity-driven inactivity kill.
    cron.activity_probe = agent.get_activity_summary
    cron.interrupt_fn = agent.interrupt

    # P1.1 — bridge subagent progress into parent's activity tracker.
    # Without this, a 10-min background subagent leaves the main agent's
    # `_last_activity_ts` frozen at the spawn moment, which the cron
    # inactivity poller reads as "idle" and interrupts the parent turn
    # before the child's result arrives.
    agent.subagents.parent_activity_touch = agent._touch_activity

    async def on_cron_alert(job: CronJob, alert_message: str) -> None:
        """Deliver a failure alert to the job's delivery target.

        Called by the service after `failure_alert_after` consecutive
        failures, subject to `failure_alert_cooldown_ms`. If the job has
        no delivery target configured, the alert is logged only.
        """
        channel = job.payload.channel or "telegram"
        chat_id = job.payload.to
        if job.payload.deliver and chat_id:
            from flowly.bus.events import OutboundMessage
            try:
                await bus.publish_outbound(OutboundMessage(
                    channel=channel,
                    chat_id=chat_id,
                    content=alert_message,
                ))
            except Exception as e:
                logger.warning(f"Cron alert delivery failed for '{job.name}': {e}")
        else:
            logger.warning(
                f"Cron alert for '{job.name}' not delivered "
                f"(no delivery target configured): {alert_message}"
            )

    cron.on_alert = on_cron_alert

    # Wire cron tool → web channel cronSessionId.
    # The relay provisions a stable cronSessionId on agent connect and sends
    # it in the `ready` message. Web-channel cron jobs must use this UUID as
    # `to` so they land in the "Scheduled Tasks" conversation (same behaviour
    # as desktop/web-created crons). Using a getter (not a cached value) so
    # the tool reads the latest value after reconnects.
    cron_tool_ref = agent.tools.get("cron")
    if cron_tool_ref and hasattr(cron_tool_ref, "set_web_cron_session_getter"):
        def _get_web_cron_session_id() -> str | None:
            web_ch = channels.get_channel("web")
            return getattr(web_ch, "cron_session_id", None) if web_ch else None
        cron_tool_ref.set_web_cron_session_getter(_get_web_cron_session_id)
        logger.info("[Gateway] Cron tool wired to web channel cronSessionId getter")

    # Firestore sync — bot-created tasks appear in iOS/web/desktop just like
    # user-created ones. Fire-and-forget via the relay WebSocket.
    if cron_tool_ref and hasattr(cron_tool_ref, "set_cron_sync_callbacks"):
        async def _on_cron_register(sync_payload: dict) -> None:
            web_ch = channels.get_channel("web")
            if web_ch and hasattr(web_ch, "send_cron_register"):
                try:
                    await web_ch.send_cron_register(sync_payload)
                except Exception as e:
                    logger.warning(f"[Gateway] cron.register relay push failed: {e}")

        async def _on_cron_unregister(name: str) -> None:
            web_ch = channels.get_channel("web")
            if web_ch and hasattr(web_ch, "send_cron_unregister"):
                try:
                    await web_ch.send_cron_unregister(name)
                except Exception as e:
                    logger.warning(f"[Gateway] cron.unregister relay push failed: {e}")

        cron_tool_ref.set_cron_sync_callbacks(on_register=_on_cron_register, on_unregister=_on_cron_unregister)
        logger.info("[Gateway] Cron tool wired to Firestore sync callbacks")

    # Reconciliation on every relay `ready` (handshake):
    #   - Fixes stale `to` fields on existing jobs (bot-created before this fix
    #     used random UUIDs that weren't registered in relay → delivery dropped).
    #   - Re-registers every web-delivery job with Firestore so tasks/{name}
    #     docs stay in sync after relay restarts or bot restarts.
    async def _reconcile_crons_on_ready() -> None:
        web_ch = channels.get_channel("web")
        if not web_ch:
            return
        current_sid = getattr(web_ch, "cron_session_id", None)
        if not current_sid:
            return
        try:
            jobs = cron.list_jobs(include_disabled=True)
            fixed = 0
            synced = 0
            for j in jobs:
                # Relay registration describes executable schedules. Paused,
                # completed, and archived history must never be re-registered
                # on reconnect, which could resurrect a terminal one-shot in
                # an older receiver.
                if not _should_register_cron_with_relay(j):
                    continue
                if not j.payload.deliver or j.payload.channel != "web":
                    continue

                # User-originated crons (the cron was created from a specific
                # chat — `to` points at the originating session/conversation)
                # must NOT be force-rewritten to cronSessionId. Doing so
                # reverts the chat-to-chat delivery fix and dumps every
                # cron reply into Scheduled Tasks again.
                #
                # Detection: the origin captured at creation matches the
                # stored delivery target. If they match we trust the user
                # intent and leave `to` alone; the relay is responsible
                # for keeping that sessionId routable (see Option B notes).
                is_user_originated = bool(
                    j.origin
                    and j.origin.chat_id
                    and j.payload.to
                    and j.payload.to == j.origin.chat_id
                )

                # 1. Repair stale `to` — only for jobs that SHOULD point at
                # Scheduled Tasks. User-originated jobs skip this branch.
                if not is_user_originated and j.payload.to != current_sid:
                    cron.update_delivery_target(j.id, "web", current_sid)
                    fixed += 1
                # 2. Re-sync to Firestore
                try:
                    await web_ch.send_cron_register({
                        "id": j.id,
                        "name": j.name,
                        "lifecycle": j.lifecycle,
                        "source": j.source,
                        "sourceId": j.source_id,
                        "message": j.payload.message or "",
                        "schedule": {
                            "type": "interval" if j.schedule.kind == "every"
                            else "at" if j.schedule.kind == "at"
                            else "cron",
                            "intervalMs": j.schedule.every_ms,
                            "atMs": j.schedule.at_ms,
                            "expr": j.schedule.expr,
                        },
                        "channel": "web",
                    })
                    synced += 1
                except Exception as sync_err:
                    logger.warning(f"[Gateway] Reconcile sync failed for '{j.name}': {sync_err}")
            if fixed or synced:
                logger.info(f"[Gateway] Cron reconciled — repaired_to={fixed} synced_firestore={synced}")
        except Exception as e:
            logger.warning(f"[Gateway] Cron reconciliation failed: {e}")

    # The actual set_on_ready wiring is deferred until after ChannelManager is created.
    # See the block after `channels = ChannelManager(config, bus)` below.

    # Create heartbeat service — reads config from agents.defaults.heartbeat
    hb_cfg = config.agents.defaults.heartbeat

    async def on_heartbeat(prompt: str) -> str:
        """Execute heartbeat through the agent with a fresh isolated session each tick."""
        # Clear previous heartbeat history so stale context doesn't bleed into this tick.
        hb_session = agent.sessions.get_or_create("heartbeat:tick")
        hb_session.clear()
        agent.sessions.save(hb_session)
        return await agent.process_direct(prompt, session_key="heartbeat:tick")

    active_hours_dict: dict[str, str] | None = None
    if hb_cfg.active_hours:
        active_hours_dict = {
            "start": hb_cfg.active_hours.start,
            "end": hb_cfg.active_hours.end,
            "timezone": hb_cfg.active_hours.timezone,
        }

    heartbeat = HeartbeatService(
        workspace=config.workspace_path,
        on_heartbeat=on_heartbeat,
        interval_s=hb_cfg.every_minutes * 60,
        enabled=hb_cfg.enabled,
        active_hours=active_hours_dict,
        deliver=hb_cfg.deliver,
    )

    # The agent's agenda (flowly/agenda): follow-ups it plans for itself, the
    # goals it tracks, and the limits on writing first. Every runtime runs its
    # own, named agents included; the daily budget is shared through the
    # canonical home.
    from flowly.agenda.service import AGENDA_GOAL_KEY, AGENDA_ITEM_KEY, AGENDA_SENDER, REVIEW_SESSION, AgendaService
    from flowly.agent.tools.follow_up import FollowUpTool
    from flowly.agent.tools.objective import ObjectiveTool
    from flowly.agent.tools.proactivity import ProactivityTool
    from flowly.bus.events import InboundMessage as _AgendaInbound
    from flowly.profile import current_profile_display_name, current_profile_name

    async def _publish_agenda_wake(item: dict, prompt: str) -> None:
        # Enters the conversation the follow-up is about as a hidden system
        # turn, like a finished background task reporting back.
        await bus.publish_inbound(_AgendaInbound(
            channel="system",
            sender_id=AGENDA_SENDER,
            chat_id=item["sessionKey"],
            content=prompt,
            metadata={
                AGENDA_ITEM_KEY: item["id"],
                **({AGENDA_GOAL_KEY: item["objectiveId"]} if item.get("objectiveId") else {}),
            },
        ))

    async def _run_agenda_review(prompt: str) -> None:
        # A fresh isolated session each day; its route ("agenda") cannot
        # message the owner, ask them anything or create scheduled tasks.
        # It is removed afterwards: what it planned lives in the agenda, and
        # no client should list it as a conversation.
        review = agent.sessions.get_or_create(REVIEW_SESSION)
        review.clear()
        agent.sessions.save(review)
        try:
            await agent.process_direct(prompt, session_key=REVIEW_SESSION)
        finally:
            try:
                agent.sessions.delete(REVIEW_SESSION)
            except Exception as exc:  # noqa: BLE001
                logger.debug(f"[agenda] review session cleanup skipped: {exc}")

    async def _announce_agenda_delivery(session_key: str, _text: str, item_id: str) -> None:
        # A named agent's runtime holds no device registrations: it says which
        # wake-up spoke, and the primary host (or Desktop, managing it) has
        # the phone ring from that agent's own record (profiles.agenda.notify).
        await gateway_server.broadcast_event("agenda.delivered", {"itemId": item_id, "sessionKey": session_key})

    agenda = AgendaService(
        profile=current_profile_name(),
        agent_name=current_profile_display_name(),
        publish_wake=_publish_agenda_wake,
        is_busy=agent.subagents.is_busy,
        run_review=_run_agenda_review,
        list_conversations=agent.sessions.list_sessions,
        notify=_announce_agenda_delivery if local_runtime else None,
    )
    agent.tools.register(ObjectiveTool())
    agent.tools.register(FollowUpTool())
    agent.tools.register(ProactivityTool())
    agent.agenda = agenda

    # A managed profile backend is a local RPC process, never a second copy of
    # the account's messaging gateway. Disable every channel in memory even if
    # an older or hand-edited profile config still contains transport secrets.
    # The on-disk config is left untouched; this is a runtime safety boundary.
    if local_runtime:
        for channel_name in (
            "whatsapp", "telegram", "discord", "slack", "web", "email",
            "teams", "imessage",
        ):
            channel = getattr(config.channels, channel_name, None)
            if channel is not None and hasattr(channel, "enabled"):
                channel.enabled = False

    # Create channel manager
    channels = ChannelManager(config, bus)

    # The agent builds its message tool before any channel is up, so hand it
    # the directory now — read live, since channels start and stop.
    agent.set_channel_directory(channels.known_channel_names)

    # Wire cron reconciliation to web channel's on_ready — runs after every
    # handshake with the relay to fix stale `to` fields and re-sync tasks to
    # Firestore. Deferred to here because `channels` only exists now.
    _web_channel_ref = channels.get_channel("web")
    if _web_channel_ref and hasattr(_web_channel_ref, "set_on_ready"):
        _web_channel_ref.set_on_ready(_reconcile_crons_on_ready)
        logger.info("[Gateway] Cron reconciliation wired to web channel on_ready")

    # Set up compact/clear callbacks for channels + gateway
    async def on_compact(session_key: str, instructions: str | None = None) -> dict:
        """Handle /compact command from channels or desktop."""
        return await agent.compact_session(session_key, instructions)

    async def on_clear(session_key: str) -> dict:
        """Handle /clear command — clear session history."""
        session = agent.sessions.get_or_create(session_key)
        msg_count = len(session.messages)
        session.clear()
        agent.sessions.save(session)
        return {"success": True, "message": f"Cleared {msg_count} messages"}

    async def on_retry(session_key: str) -> dict:
        """Strip trailing assistant/tool chain and return last user text.

        The TUI then re-submits that text via ``chat.send`` to get a
        fresh assistant reply. Returns ``{ok, text, removed}`` so the
        client can surface a meaningful no-op message when there's
        nothing to retry (empty session, session ends on user).
        """
        session = agent.sessions.get_or_create(session_key)
        before = len(session.messages)
        text = session.drop_last_assistant_chain()
        if text is None:
            return {"ok": False, "text": "", "removed": 0,
                    "reason": "no user message to retry"}
        agent.sessions.save(session)
        removed = before - len(session.messages)
        return {"ok": True, "text": text, "removed": removed}

    async def on_undo(session_key: str) -> dict:
        """Remove the last user+assistant turn; return the popped user text.

        Caller can pre-fill the composer with the returned text so the
        user can edit and resubmit. Returns the same
        ``{ok, text, removed}`` shape as ``on_retry`` for symmetry.
        """
        session = agent.sessions.get_or_create(session_key)
        before = len(session.messages)
        text = session.drop_last_turn()
        if text is None:
            return {"ok": False, "text": "", "removed": 0,
                    "reason": "no user turn to undo"}
        agent.sessions.save(session)
        removed = before - len(session.messages)
        return {"ok": True, "text": text, "removed": removed}

    channels.set_compact_callback(on_compact)

    # Wire the Stop-button path. The web channel's ``chat.abort``
    # RPC fires this with the run_id of the turn to interrupt; the
    # agent's streaming loop polls ``is_run_aborted(run_id)``
    # between every chunk and breaks out cooperatively, preserving
    # the partial accumulated text so the user still sees what the
    # bot had managed to say. Without this wire-up the abort RPC
    # silently no-ops and the bot finishes its turn anyway.
    channels.set_abort_callback(agent.mark_aborted)

    # Legacy bridge fallback (disabled by default; integrated Python plugin is official path)
    legacy_voice_bridge_enabled = bool(
        config.integrations.voice.legacy_bridge_enabled and not local_runtime
    )

    # Create gateway API callback for legacy voice bridge
    async def on_voice_message(call_sid: str, from_number: str, text: str) -> str:
        """Handle voice message from voice bridge."""
        # Use Telegram session if configured, otherwise use voice-specific session
        telegram_chat_id = config.integrations.voice.telegram_chat_id
        if telegram_chat_id:
            session_key = f"telegram:{telegram_chat_id}"
        else:
            session_key = f"voice:{call_sid}"

        # Format message with clear voice context
        prompt = f"""[ACTIVE PHONE CALL]
Call SID: {call_sid}
Caller: {from_number}

User said: "{text}"

IMPORTANT RULES:
1. This is a phone call — the user can only hear what you say.
2. Only use safe tools if needed (voice_call end/list, screenshot, message, system).
3. If you take a screenshot, it goes to Telegram automatically — tell the user "I sent the screenshot to Telegram".
4. To hang up: voice_call(action="end_call", call_sid="{call_sid}", message="Goodbye!")
5. Keep it short and clear — long sentences are hard to understand on the phone.

Respond to the user now:"""
        response = await agent.process_direct(prompt, session_key=session_key)
        return response or "Sorry, something went wrong. Could you say that again?"

    async def on_cron_run(job_id: str, force: bool) -> bool:
        return await run_cron_job_now(cron, job_id, force)

    async def on_chat_message(
        session_key: str,
        message: str,
        run_id: str,
        stream_callback=None,
        media: list[str] | None = None,
        voice_mode: bool = False,
        iteration_callback=None,
        render_capabilities: tuple[str, ...] = (),
        extra_metadata: dict | None = None,
    ) -> tuple[str, dict]:
        # Return ``(text, metadata)`` so the gateway can forward usage
        # tokens (prompt/completion/cache) to the TUI's context-window
        # indicator. Without metadata the bar would stay at 0/<budget>
        # forever even after long turns — the StatusBar only learns
        # token counts from the final chat event.
        text, metadata = await agent.process_direct(
            content=message,
            session_key=session_key,
            stream_callback=stream_callback,
            media=media,
            voice_mode=voice_mode,
            render_capabilities=render_capabilities,
            return_metadata=True,
            on_iteration=iteration_callback,
            on_tool_progress=iteration_callback,
            run_id=run_id,
            defer_goal_delivery=True,
            extra_metadata=extra_metadata,
        )
        return text, (metadata or {})

    # The runner can defer its in-flight ownership until AgentLoop acquires
    # the session turn lock; accepted instructions may be queued behind work.
    on_chat_message.supports_turn_start = True

    # Artifact store for gateway
    artifact_store = None
    if config.tools.artifact.enabled:
        from flowly.artifacts.store import get_store as get_artifact_store
        artifact_store = get_artifact_store(get_data_dir())

    # MCP write-plane control endpoint (Faz 3c): a localhost+token HTTP
    # API that `flowly mcp serve --allow-writes` calls to send messages and
    # resolve approvals. on_send parses 'channel:chat_id' and enqueues an
    # OutboundMessage on the same bus the channels dispatch from.
    import secrets as _secrets
    _mcp_control_token = _secrets.token_urlsafe(32)

    async def _mcp_control_send(target: str, message: str) -> bool:
        from flowly.bus.events import OutboundMessage
        if ":" not in target:
            return False
        channel, chat_id = target.split(":", 1)
        await bus.publish_outbound(OutboundMessage(
            channel=channel, chat_id=chat_id, content=message,
        ))
        return True

    # Hot-reload: re-read config from disk, re-resolve the active provider,
    # rebuild the OpenRouterProvider client, and swap it on the running
    # agent. Avoids the "I switched provider in the TUI but the gateway is
    # still using the old one" pitfall. Triggered by POST /api/provider/reload
    # from the integrations modal after Save.
    async def on_provider_reload() -> dict:
        from flowly.config.loader import load_config as _reload_cfg
        from flowly.integrations.active_provider import resolve_active_provider as _resolve
        try:
            fresh_cfg = _reload_cfg()
        except Exception as exc:
            return {"ok": False, "error": f"config read failed: {exc}"}
        new_active = _resolve(fresh_cfg)
        if new_active is None:
            return {"ok": False, "error": "no usable provider in current config"}
        fbk: list[str] = []
        if new_active.key != "flowly":
            pcfg = getattr(fresh_cfg.providers, new_active.key, None)
            if pcfg is not None:
                fbk = getattr(pcfg, "fallback_keys", []) or []
        # Build the new provider BEFORE swapping so a construction error
        # (e.g. OpenRouterProvider refusing an empty api_key) leaves the
        # old, working provider in place rather than wedging the agent.
        new_model = fresh_cfg.agents.defaults.model
        # Switching to a local endpoint? Make sure the model is one the server
        # actually serves — otherwise the first message 404s with a stale cloud
        # model id. Single chokepoint for every switch that reloads (TUI
        # /provider, the picker, desktop provider_set).
        if new_active.key in ("ollama", "vllm"):
            try:
                from flowly.integrations import model_catalog
                filled = await model_catalog.autofill_model_for_local(new_active.key)
                if filled:
                    new_model = filled
            except Exception as exc:
                logger.warning(f"[provider] local model autofill skipped: {exc}")
        try:
            new_provider = build_provider(
                new_active,
                default_model=new_model,
                fallback_keys=fbk,
                config=fresh_cfg,
            )
        except Exception as exc:
            return {
                "ok": False,
                "error": f"provider build failed: {type(exc).__name__}: {exc}",
            }
        # Meeting Coach owns an independent provider/model runtime. Apply the
        # same generation before advertising a successful hot reload; session
        # stop/start only replaces session data and cannot refresh the manager.
        try:
            _reload_coaching_runtime(gateway_server, new_provider, new_model)
        except Exception as exc:
            return {
                "ok": False,
                "error": (
                    "coaching runtime reload failed: "
                    f"{type(exc).__name__}: {exc}"
                ),
            }
        # Hot-swap BOTH the provider client AND the agent's selected
        # model. Previously we only swapped the provider, which left
        # ``agent.model`` pointing at the boot-time string — every chat
        # then went out with the OLD model id even after /model picked
        # a new one. The TUI saw "switched" but the response was from
        # the previous model.
        agent.provider = new_provider
        agent.model = new_model
        # Subagents are started on the agent's provider and model, and their
        # summaries already go through the compaction service below: a swap
        # that left the manager behind sent a new subagent's calls to the old
        # provider with the new model's id.
        subagents = getattr(agent, "subagents", None)
        if subagents is not None:
            subagents.provider = new_provider
            subagents.model = new_model
        # Keep the compaction service in lockstep: it holds its own
        # provider/model refs (summarization, the flowly-proxy window clamp
        # and the model's real context window all read them) — a hot-swap
        # must not leave them stale. The token estimator is global and
        # model-family aware, so it has to move too, or a Claude→GPT switch
        # keeps counting with the wrong per-message overheads.
        try:
            agent.compaction.provider = new_provider
            agent.compaction.model = new_model
            from flowly.compaction.estimator import set_active_model

            set_active_model(new_model)
            logger.info(
                f"[provider] compaction window now "
                f"{agent.compaction.effective_context_window} tokens for {new_model}"
            )
        except Exception:  # noqa: BLE001
            pass
        try:
            agent.reload_goal_configuration(
                fresh_cfg,
                main_provider=new_provider,
                main_model=new_model,
            )
        except Exception as exc:
            logger.warning(
                "[provider] standing-goal judge reload skipped: {}",
                type(exc).__name__,
            )
        # This reload is how the TUI/CLI applies an xAI Grok login — so
        # (de)register x_search to match the new credential state, otherwise
        # it wouldn't surface until a full gateway restart.
        try:
            agent.sync_xai_search_tool()
        except Exception as exc:
            logger.warning(f"[provider] x_search sync skipped: {exc}")
        logger.info(
            f"[provider] hot-reloaded → {new_active.source} · model={new_model}"
        )
        # A model on this computer reads the agent's prompt before its first
        # answer: have it cached before the owner writes.
        try:
            agent.schedule_prompt_warm("provider changed")
        except Exception as exc:  # noqa: BLE001 - an optimisation only
            logger.info(f"[warm] not scheduled: {type(exc).__name__}")
        return {
            "ok": True,
            "key": new_active.key,
            "source": new_active.source,
            "api_base": new_active.api_base,
            "model": new_model,
        }

    # Let the shared feature_rpc model.set apply a model change LIVE (swap the
    # running provider + model) instead of restarting — same path the model
    # picker + /provider reload use.
    def on_tool_access_reload() -> None:
        # Toolset deny rules are evaluated for every model turn and again at
        # execution. Refreshing the in-memory config is therefore enough to
        # apply an owner change without reconstructing the tool registry.
        from flowly.config.loader import load_config

        agent._main_config = load_config()
        # MCP setup is applied live. Keep provider precedence live too: a
        # newly connected Linear MCP withdraws the stale personal-key tool,
        # while disabling/removing it restores the retained legacy fallback.
        agent.sync_linear_tool()
        agent.tools.invalidate_availability()

    try:
        from flowly.channels import feature_rpc as _feature_rpc
        # chat.compact over the shared surface: relay clients (iOS, Desktop)
        # and the direct gateway now compact through one implementation.
        _feature_rpc.set_compact_callback(on_compact)
        _feature_rpc.set_provider_reload_callback(on_provider_reload)
        _feature_rpc.set_tool_access_provider(
            lambda: agent.tools,
            on_tool_access_reload,
        )
        _feature_rpc.set_mcp_connection_runtime(
            lambda: agent.tools, on_tool_access_reload,
            external_provider=lambda: getattr(getattr(agent, "_gateway_server", None), "_external_mcp_service", None),
        )
        # Board RPC (board.snapshot / board.action) over relay + gateway.
        _feature_rpc.set_board_provider(
            lambda: (getattr(agent, "_board_store", None), getattr(agent, "_board_orchestrator", None))
        )
        from flowly.live_voice.service import LiveVoiceService
        from flowly.live_voice.exec import VoiceExec
        from flowly.live_voice.sessions import VoiceSessions
        from flowly.profile import current_profile_name as _voice_exec_profile

        async def _voice_exec(params, session_key):
            # The same registry entry, policy, approvals and hooks as a chat
            # turn. "voice" honors global and wildcard toolset routing.
            enabled_toolsets, disabled_toolsets = agent._resolve_toolset_route("voice")
            return await agent.tools.execute(
                "exec", {**params, "session_key": session_key}, session_key=session_key,
                platform="voice", enabled_toolsets=enabled_toolsets, disabled_toolsets=disabled_toolsets,
            )

        voice_exec = VoiceExec(_voice_exec, _voice_exec_profile)
        from flowly.live_voice.language import VoiceLanguagePreferences

        live_voice = LiveVoiceService(
            # The language the owner speaks to each agent, kept on this host.
            VoiceSessions(agent.sessions, languages=VoiceLanguagePreferences(
                _feature_rpc.state_db("voice_language.json"))),
            lambda: (getattr(agent, "_board_store", None), getattr(agent, "_board_orchestrator", None)),
            worker=lambda: getattr(getattr(agent, '_gateway_server', None), 'profile_host', None),
            executor=lambda: voice_exec,
        )
        _feature_rpc.set_voice_provider(lambda: live_voice)
        from flowly.live_voice.context import VoiceContext
        from flowly.profile import current_profile_name, ensure_profile_bot_id

        def _voice_scope():
            profile_name = current_profile_name()
            return profile_name, ensure_profile_bot_id(profile_name).bot_id

        voice_context = VoiceContext(
            agent.workspace, state_db=_feature_rpc.state_db, profile=_voice_scope,
            index=lambda: getattr(agent, "_memory_manager", None),
            conversations=lambda: (_feature_rpc.get_flowly_home() / "session_index.sqlite",
                                   _feature_rpc.get_flowly_home() / "sessions"),
        )
        _feature_rpc.set_voice_context_provider(lambda: voice_context)
        from flowly.live_voice.memory_snapshot import VoiceMemorySnapshot

        # The same sources and rules as this agent's own chat prompt.
        voice_snapshot = VoiceMemorySnapshot(
            agent.workspace, state_db=_feature_rpc.state_db, profile=_voice_scope,
            persona=lambda: getattr(agent.context, "persona", "default"),
            search_enabled=lambda: getattr(agent, "_memory_manager", None) is not None,
            sessions_dir=lambda: _feature_rpc.get_flowly_home() / "sessions",
        )
        _feature_rpc.set_voice_snapshot_provider(lambda: voice_snapshot)
        from flowly.live_voice.memory import VoiceMemory

        async def _voice_memory_append(note):
            # The agent's own memory entry: content guard and "voice" toolset
            # routing as in a chat turn. Where memory is governed the note is
            # kept at once, through the gate's quote-free rules.
            from flowly.live_voice.memory import governed_voice_note

            enabled_toolsets, disabled_toolsets = agent._resolve_toolset_route("voice")
            return await governed_voice_note(
                agent.tools, getattr(agent, "_append_governor", None), note, platform="voice",
                enabled_toolsets=enabled_toolsets, disabled_toolsets=disabled_toolsets,
            )

        voice_memory = VoiceMemory(_voice_memory_append)
        _feature_rpc.set_voice_memory_provider(lambda: voice_memory)
        from flowly.live_voice.outputs import WorkOutputs

        work_outputs = WorkOutputs(agent.workspace, agent.sessions, _feature_rpc._artifact_store)
        _feature_rpc.set_work_output_provider(lambda: work_outputs)
        # Subagent registry — read-only, for board.card's run/tool-trace audit.
        _feature_rpc.set_registry_provider(
            lambda: getattr(getattr(agent, "subagents", None), "registry", None)
        )

        def _board_worker_audit(profile: str, run_id: str):
            server = getattr(agent, "_gateway_server", None)
            host = getattr(server, "profile_host", None)
            return host.task_audit(profile, run_id) if host is not None else None

        _feature_rpc.set_board_worker_audit_provider(_board_worker_audit)
        _feature_rpc.set_semantic_tool_metrics_provider(
            agent.semantic_tool_routing_metrics
        )
        _feature_rpc.set_goal_state_provider(
            lambda session_key: (
                agent.goal_manager.get(session_key)
                if agent.goal_manager is not None
                else None
            )
        )
        _feature_rpc.set_goal_generation_provider(
            lambda session_key, goal_id: (
                agent.goal_manager.store.get_generation(session_key, goal_id)
                if agent.goal_manager is not None else None
            )
        )
        # Chip pause/play buttons — the control must run through the agent so
        # the runtime is cancelled/woken and every client gets goal.updated.
        _feature_rpc.set_goal_control_callback(agent.goal_control)
        _feature_rpc.set_chat_steering_callback(agent.steer_chat, agent.steering_receipt)
        # Subagent manager — for subagents.spawn (manual background subagent).
        _feature_rpc.set_subagent_manager_provider(
            lambda: getattr(agent, "subagents", None)
        )
        # Cron RPC (cron.list / add / update / remove / run / output) over relay
        # + gateway. Same CronService the relay's Firestore/web path uses.
        _feature_rpc.set_cron_provider(lambda: cron)
    except Exception:
        pass

    from flowly.profile import current_profile_name, refresh_roster_index

    # Only the primary can read every profile, so it is the only one that can
    # publish what each bot is called. Do it on the way up as well as on every
    # change: an install that predates the index would otherwise have to wait
    # for somebody to create or rename a bot before its bots could address one
    # another by name.
    if current_profile_name() == "default":
        refresh_roster_index()

    gateway_server = GatewayServer(
        host=effective_host,
        port=port,
        auth_token=auth_token,
        tls_identity=tls_identity,
        allow_plain_remote=allow_plain_remote,
        require_loopback_auth=loopback_auth_required(config, local_runtime),
        advertise_control=not local_runtime,
        enable_profile_host=not local_runtime and current_profile_name() == "default",
        # The primary keeps its agents running unless Flowly Desktop claims
        # them (it runs them in its sandbox); see ProfileHost.claim_management.
        autostart_profiles=True,
        on_voice_message=on_voice_message if legacy_voice_bridge_enabled else None,
        on_cron_run=on_cron_run,
        on_cron_reload=cron.reload,
        on_cron_health=cron.health_report,
        on_chat_message=on_chat_message,
        on_chat_abort=agent.mark_aborted,
        on_chat_delivered=agent.goal_after_direct_delivery,
        on_session_delete=agent.delete_session,
        sessions=agent.sessions,
        subagent_registry=agent._subagent_registry,
        artifact_store=artifact_store,
        board_store=getattr(agent, "_board_store", None),
        board_orchestrator=getattr(agent, "_board_orchestrator", None),
        on_compact=on_compact,
        on_clear=on_clear,
        on_retry=on_retry,
        on_undo=on_undo,
        on_provider_reload=on_provider_reload,
        on_send=None if local_runtime else _mcp_control_send,
        control_token=None if local_runtime else _mcp_control_token,
    )

    # Wire browser_tab tool to gateway server
    agent.set_gateway_server(gateway_server)
    # A screen-installation restart is refused while accepted messages still
    # wait for a turn: they live only in this process's queue.
    gateway_server._maintenance_backlog = lambda: bus.inbound_size

    # Profiles collaborate through this host's ProfileHost
    # A direct run is bound to it by the
    # gateway; a turn that arrives over the bus (relay, Flowly server: the
    # ``web`` channel) gets the same authority from the host when the agent
    # loop starts it, after the session lock. Background turns (system, cron,
    # heartbeat, agenda) get none. Managed child runtimes keep the reverse-RPC
    # protocol to their controller.
    from flowly.agent.tools.message_profile import MessageProfileTool

    agent.tools.register(MessageProfileTool(gateway_server))
    agent.set_profile_collaboration_host(gateway_server.profile_host)

    # Named profiles keep private automatic context artifacts in their own
    # state directory, while their model-facing Board/Artifact tools operate
    # on the installation's primary stores through authenticated reverse RPC.
    # Registering under the same names preserves provider schemas and every
    # existing prompt/tool-routing path.
    if current_profile_name() != "default":
        # A named agent's workflow calls go to the profile host over the
        # host's own connection to this gateway (the main agent's tool calls
        # the host's service in its process).
        from flowly.agent.tools.workflow import named_agent_tool

        agent.tools.register(named_agent_tool(gateway_server))

        from flowly.agent.tools.shared_service import build_shared_service_tools

        for shared_tool in build_shared_service_tools(
            gateway_server,
            local_artifact_store=getattr(agent, "_artifact_store", None),
        ):
            if shared_tool.name == "artifact" and getattr(agent, "_artifact_store", None) is None:
                continue
            agent.tools.register(shared_tool)
        if getattr(agent, "_artifact_store", None) is not None:
            from flowly.agent.tools.shared_service import SharedArtifactTool

            # A subagent's saved work belongs in the same Library.
            agent.subagents.artifact_tool_factory = lambda: SharedArtifactTool(
                gateway_server, agent._artifact_store,
            )

    # A standing goal's turns re-enter through each surface's OWN chat entry,
    # so an autonomous turn is indistinguishable from a typed one: the direct
    # gateway reuses its chat runner, the relay reuses chat.send's machinery.
    # Anything unregistered falls back to the bus, which every channel adapter
    # already serves.
    agent.register_goal_turn_submitter("direct", gateway_server.run_autonomous_turn)
    # A named agent's first message streams through the same direct runner.
    from flowly.channels import feature_rpc as _intro_feature_rpc
    _intro_feature_rpc.set_agent_introduction_runner(gateway_server.run_agent_introduction)
    _web_channel = channels.get_channel("web")
    if _web_channel is not None and hasattr(_web_channel, "run_autonomous_turn"):
        _web_channel.supports_turn_start = True
        agent.register_goal_turn_submitter("web", _web_channel.run_autonomous_turn)
    # A finished subagent's report is its conversation's own turn and streams
    # through the same runners (flowly/agent/report_turn.py). A surface with
    # nobody watching declines, and the report goes over the bus as before.
    agent.register_report_turn_submitter("direct", gateway_server.run_report_turn)
    if _web_channel is not None and hasattr(_web_channel, "run_report_turn"):
        agent.register_report_turn_submitter("web", _web_channel.run_report_turn)

    # Mirror relay/web chat liveness to local desktop gateway clients. This
    # lets the desktop UI react when another client (iOS/web) talks to this
    # machine's bot without forcing the desktop to join that relay chat.
    web = channels.get_channel("web")
    if web and hasattr(web, "set_local_event_callback"):
        web.set_local_event_callback(gateway_server.broadcast_event)
    # A workflow's send step reaches this agent's channels through the
    # profile host's private runtime.workflow.deliver (every gateway answers
    # it; only the host may call it).
    gateway_server.on_workflow_deliver = partial(deliver_workflow_message, channels)
    # A workflow's file step reads and writes through runtime.workflow.file,
    # in this agent's own workspace and under its file rules.
    from flowly.workflows.file_work import answer_file_work

    gateway_server.on_workflow_file = partial(answer_file_work, workspace=agent.workspace)
    # A flow's picture and video steps are made here through the host's private
    # runtime.workflow.generate, with this agent's media settings read afresh.
    gateway_server.workflow_media = workflow_media_jobs()
    if gateway_server.profile_host is not None:
        # The host runs workflows with this gateway's scheduler; the main
        # agent's channels are its running adapters.
        gateway_server.profile_host.enable_workflows(
            cron=cron,
            channel_running=lambda name: getattr(channels.get_channel(name), "is_running", False) is True,
            local_hook_url=gateway_server.workflow_hook_url,
            public_hook_url=getattr(web, "public_hook_url", None),
            public_hooks=lambda: getattr(web, "serves_public_hooks", False) is True,
        )
        gateway_server.workflow_hooks = gateway_server.profile_host.workflow_hooks
        # A flow's conversation is the main agent's chat titled with the flow's name.
        if gateway_server.profile_host.workflows is not None:
            gateway_server.profile_host.workflows.on_renamed(agent.retitle_flow_chat)
        if web and hasattr(web, "set_workflow_hooks"):
            web.set_workflow_hooks(gateway_server.workflow_hooks)
        # A message in one of the main agent's channels may start a flow.
        bus.set_message_offer(partial(gateway_server.profile_host.offer_workflow_message, "default"))
    else:
        # A named agent's channels tell the host, over the host's connection,
        # while flows are switched on in the host's (the default home's) config.
        from flowly.agent.tools.workflow import workflows_switch_on
        from flowly.profile import default_home

        gateway_server.workflow_switch = lambda: workflows_switch_on(default_home() / "config.json")
        bus.set_message_offer(gateway_server.send_workflow_message)
    if web and hasattr(web, "set_profile_host"):
        web.set_profile_host(gateway_server.profile_host)
    if web and hasattr(web, "report_profile_home_message"):
        # A named agent's chat written to here (Desktop) reaches the server's log too.
        gateway_server.on_profile_home_message = web.report_profile_home_message
    if web and hasattr(web, "set_screen_gateway"):
        web.set_screen_gateway(gateway_server)
    if web and hasattr(web, "set_chat_commands"):
        web.set_chat_commands(gateway_server.chat_commands)
    if web and hasattr(web, "set_power_monitor"):
        # The Flowly server sleeps a cloud machine when it is idle and wakes it
        # for the next scheduled work (server/PROTOCOL.md B4, flowly/power).
        from flowly.power.monitor import PowerMonitor, add_gateway_probes, flush_to_disk
        from flowly.profile import get_flowly_home as _power_home

        _power_dirs = (agent._state_dir, _power_home())
        _power = PowerMonitor(
            agent=agent, cron=cron, heartbeat=heartbeat,
            flush=lambda: flush_to_disk(_power_dirs),
        )
        add_gateway_probes(_power, gateway_server)
        web.set_power_monitor(_power)

    # Freeze original authority once, then let each transport enforce its own
    # recipients. Relay mirrors must never write to the raw agent socket.
    from flowly.channels import feature_rpc as _artifact_rpc
    from flowly.live_voice.event_mirror import mirror_event

    async def _broadcast_artifact(event_name: str, data: dict) -> None:
        await mirror_event(gateway_server, channels.get_channel("web"), event_name, data)

    _artifact_rpc.set_artifact_change_callback(_broadcast_artifact if artifact_store else None)
    if artifact_store:
        gateway_server.set_shared_artifact_on_change(_broadcast_artifact)
        agent.subagents._artifact_on_change = _broadcast_artifact
        artifact_tool = agent.tools.get("artifact")
        if artifact_tool:
            artifact_tool.set_on_change(_broadcast_artifact)

    from flowly.media.library import set_on_change as _set_media_on_change

    async def _broadcast_media(event_name: str, data: dict) -> None:
        await mirror_event(gateway_server, channels.get_channel("web"), event_name, data)

    _set_media_on_change(_broadcast_media)

    # A voice call that belongs to its chat (chat-wire-protocol §7): its
    # record goes out as a shared chat event; its context reaches the chat
    # only between turns.
    from flowly.live_voice.chat_binding import VoiceChatBindings, set_active_bindings

    async def _voice_call_record(record: dict) -> None:
        await mirror_event(gateway_server, channels.get_channel("web"), "chat", record)

    try:
        _live_voice = live_voice
    except NameError:  # Live Voice did not set up on this host (the block above logs nothing)
        _live_voice = None
    voice_chats = VoiceChatBindings(agent.sessions, emit=_voice_call_record,
                                    between_turns=agent.mutate_between_turns) if _live_voice is not None else None
    if voice_chats is not None:
        _live_voice.chats = voice_chats
        agent._voice_chat_turn_hook = voice_chats.on_turn_start
    set_active_bindings(voice_chats)

    async def _voice_chat_sweeper() -> None:
        """Learn bound calls, then end abandoned ones and finish unwritten chat context."""
        if voice_chats is None:
            return
        try:
            await asyncio.to_thread(voice_chats.rebuild)
        except Exception:
            logger.exception("[voice] bound calls could not be read")
        while True:
            try:
                await voice_chats.sweep()
            except Exception:
                logger.exception("[voice] bound call sweep failed")
            await asyncio.sleep(120)

    async def _broadcast_flowlet(event_name: str, data: dict) -> None:
        await mirror_event(gateway_server, channels.get_channel("web"), event_name, data)

    async def _flowlet_agent_runner(flowlet: dict, message: str) -> None:
        """Run an agent turn for a flowlet `agent` action and deliver the reply
        back to the screen's origin chat. Best-effort: never raises into the
        action path."""
        origin = flowlet.get("origin_session") or ""
        channel, _, chat_id = origin.partition(":")
        name = flowlet.get("name") or "flowlet"
        prompt = (
            f"[Flowlet action — {name}]\n"
            f"The user tapped an action on their '{name}' mini-screen. "
            f"Their request:\n{message}\n\n"
            "Reply in plain text; it is delivered directly to the user. "
            "You can read the screen's live data with the flowlet tool "
            "(action=get). Keep it short and useful."
        )
        session_key = origin if origin else f"flowlet:{flowlet.get('id')}"
        try:
            response = await agent.process_direct(
                prompt,
                session_key=session_key,
                origin_channel=channel or None,
                origin_chat_id=chat_id or None,
                skip_memory=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Flowlet agent action failed: {}", exc)
            return
        if not response or is_silent_response(response):
            return
        _local = channel in ("cli", "tui", "desktop", "ios")
        if _local and hasattr(gateway_server, "push_session_message"):
            try:
                await gateway_server.push_session_message(session_key, response)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Flowlet push failed: {}", exc)
        elif chat_id:
            from flowly.bus.events import OutboundMessage
            try:
                await bus.publish_outbound(OutboundMessage(
                    channel=channel or "telegram", chat_id=chat_id, content=response,
                ))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Flowlet outbound failed: {}", exc)

    # The reactive watch engine (Wave 2 / "Jarvis"): evaluates each flowlet's
    # declarative `watches` LLM-free and pushes a reminder when one fires. Built
    # here so it shares the agent tool's exact store instance (single writer).
    _watch_engine = None
    _source_engine = None

    async def _watch_notify(flowlet_id: str, title: str, body: str) -> None:
        """A watch fired → APNs/FCM (mobile) + flowlet.reminder (desktop)."""
        from flowly.push.flowlet_push import notify_flowlet
        await notify_flowlet(flowlet_id, title, body, broadcast=_broadcast_flowlet)

    async def _watch_hook(flowlet_id: str) -> None:
        if _watch_engine is not None:
            await _watch_engine.evaluate_one(flowlet_id, reason="tap")

    async def _flowlet_source_runner(flowlet: dict, prompt: str) -> str | None:
        """Run an agent turn to FETCH data for a flowlet source and return its
        raw reply (JSON). Unlike the action runner, nothing lands in chat — a
        dedicated per-flowlet session keeps it isolated from the user's threads."""
        try:
            return await agent.process_direct(
                prompt,
                session_key=f"flowlet_source:{flowlet.get('id')}",
                skip_memory=True,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("Flowlet source agent run failed: {}", exc)
            return None

    async def _flowlet_refresh(flowlet_id: str, force: bool) -> int:
        if _source_engine is None:
            return 0
        return await _source_engine.refresh_flowlet(flowlet_id, force=force)

    async def _flowlet_vision_runner(flowlet: dict, prompt: str, image_path: str) -> str | None:
        """One isolated, TOOL-LESS model turn over a captured photo → its reply
        (JSON). The image arrives as a LOCAL FILE PATH (the media pipeline's
        contract — same as chat attachments); tools are disabled so the model
        just looks at the image and answers in one shot; never lands in chat
        (dedicated session)."""
        # Fail CLOSED: the image is attacker-supplied, so a turn must never run
        # with tools enabled. If we can't enumerate tools to disable, refuse the
        # turn rather than fall back to a tool-enabled one.
        # NOTE: `tool_names` is a PROPERTY (a list), not a method. Calling it
        # raised TypeError on every capture; the original fail-open try/except
        # silently swallowed that and ran the turn with tools ENABLED — the
        # exact hole the fail-closed hardening was for.
        no_tools = list(agent.tools.tool_names)
        return await agent.process_direct(
            prompt,
            session_key=f"flowlet_vision:{flowlet.get('id')}",
            media=[image_path],
            skip_memory=True,
            skip_context_files=True,
            disabled_tools=no_tools,
        )

    try:
        from flowly.channels import feature_rpc as _frpc_flowlet
        _flowlet_tool = agent.tools.get("flowlet")
        if _flowlet_tool is None:
            # Setter state is process-global. Clear it explicitly so tests and
            # embedded runtimes cannot inherit callbacks from an earlier
            # primary AgentLoop in the same interpreter.
            _frpc_flowlet.set_flowlet_broadcast(None)
            _frpc_flowlet.set_flowlet_agent_runner(None)
            _frpc_flowlet.set_flowlet_watch_hook(None)
            _frpc_flowlet.set_flowlet_refresh_hook(None)
            _frpc_flowlet.set_flowlet_vision_runner(None)
        else:
            _frpc_flowlet.set_flowlet_broadcast(_broadcast_flowlet)
            _frpc_flowlet.set_flowlet_agent_runner(_flowlet_agent_runner)
            if hasattr(_flowlet_tool, "set_on_change"):
                _flowlet_tool.set_on_change(_broadcast_flowlet)

            # Build the engines on the tool's primary-runtime store. Named
            # profile runtimes never import or open the shared Flowlet store.
            from flowly.flowlets.watches import WatchEngine
            _fl_store = getattr(_flowlet_tool, "_store")
            _watch_engine = WatchEngine(
                _fl_store, notify=_watch_notify, agent_runner=_flowlet_agent_runner,
            )
            _frpc_flowlet.set_flowlet_watch_hook(_watch_hook)
            if hasattr(_flowlet_tool, "set_watch_hook"):
                _flowlet_tool.set_watch_hook(_watch_hook)

            from flowly.flowlets.sources import SourceEngine
            _source_engine = SourceEngine(
                _fl_store,
                broadcast=_broadcast_flowlet,
                agent_runner=_flowlet_source_runner,
            )
            _frpc_flowlet.set_flowlet_refresh_hook(_flowlet_refresh)
            _frpc_flowlet.set_flowlet_vision_runner(_flowlet_vision_runner)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Flowlet wiring skipped: {}", exc)

    # Wire the general plan system — same desktop(gateway)+relay fan-out as
    # flowlets. plan.updated / plan.approval.requested carry the full plan
    # snapshot; the relay send is conversation-scoped (routes by sessionKey).
    try:
        from flowly.plans.manager import get_plan_manager

        _plan_mgr = get_plan_manager()

        async def _broadcast_plan(event_name: str, data: dict) -> None:
            # Desktop clients (direct WS).
            await gateway_server.broadcast_event(event_name, data)
            # Relay (web channel) — conversation-scoped so only the devices in
            # that chat get it.
            _web = channels.get_channel("web")
            if _web and hasattr(_web, "send_plan_event"):
                try:
                    await _web.send_plan_event(
                        str(data.get("sessionKey") or ""), event_name, data
                    )
                except Exception:
                    pass  # relay sync is best-effort

        _plan_mgr.set_on_change(_broadcast_plan)

        # Restart recovery: any plan left mid-execution when the bot stopped is
        # moved to `paused` (its coroutine is gone). Clients see it on plan.get
        # and can Resume.
        _plan_mgr.recover_on_start()

        # plan.resume: start a fresh agent turn seeded to continue the plan.
        async def _plan_resume_turn(session_key: str, plan_id: str) -> None:
            plan = _plan_mgr.get_plan(plan_id)
            if not plan:
                return
            done = [s.content for s in plan.steps if s.status in ("completed", "skipped")]
            remaining = [s.content for s in plan.steps if s.status in ("pending", "in_progress")]
            prompt = (
                "Resume the approved plan (it was interrupted). Already done: "
                + ("; ".join(done) or "nothing yet")
                + ". Remaining: "
                + ("; ".join(remaining) or "none")
                + ". Continue from where it left off. Report finished steps with "
                "plan(action='update') alongside your next real tool call; the plan "
                "completes itself when every step is done. The plan is already "
                "approved — do not re-propose."
            )
            try:
                await agent.process_direct(content=prompt, session_key=session_key)
            except Exception as e:
                logger.warning(f"[plan] resume turn failed: {e}")

        from flowly.channels import feature_rpc as _frpc_plan

        _frpc_plan.set_plan_resume_callback(_plan_resume_turn)
    except Exception as exc:  # noqa: BLE001
        logger.debug("Plan wiring skipped: {}", exc)

    # Wire auto-compaction notification — push to relay (web channel) + desktop (gateway)
    async def _on_auto_compaction(
        session_key: str, tokens_before: int, tokens_after: int, messages_removed: int,
        phase: str = "completed", compaction_id: str = "",
    ) -> None:
        data = {
            "phase": phase,
            "tokensBefore": tokens_before,
            "tokensAfter": tokens_after,
            "messagesRemoved": messages_removed,
            "sessionKey": session_key,
            # Ties this phase to its cycle. Also what the relay keys the
            # transcript boundary row off, so a retried event cannot write
            # the divider twice.
            **({"compactionId": compaction_id} if compaction_id else {}),
        }
        # Relay (web channel)
        web = channels.get_channel("web")
        if web and hasattr(web, "send_compaction_event"):
            await web.send_compaction_event(
                session_key, tokens_before, tokens_after, messages_removed, phase,
                compaction_id=compaction_id,
            )
        # Desktop clients (direct WS)
        await gateway_server._broadcast_compaction_event(data)

    agent._on_compaction = _on_auto_compaction

    # Wire auto-title → relay (encrypt + persist on the conversation doc).
    # Gateway sessions have no relay mapping, so send_title_event no-ops for
    # them — they already surface the title via sessions.list.
    async def _on_session_titled(session_key: str, title: str) -> None:
        web = channels.get_channel("web")
        if web and hasattr(web, "send_title_event"):
            await web.send_title_event(session_key, title)

    agent._on_session_titled = _on_session_titled

    # Wire subagent events → gateway broadcast
    async def _on_subagent_event(event_name: str, data: dict) -> None:
        from flowly.push.activity_push import get_activity_publisher

        # The phone's chat island lists the subagents of the run it shows.
        await get_activity_publisher().on_subagent_event(event_name, data)
        deliveries = [gateway_server._broadcast_subagent_event(event_name, data)]
        web = channels.get_channel("web")
        if web is not None:
            deliveries.append(web.send_subagent_event(event_name, data))
        await asyncio.gather(*deliveries, return_exceptions=True)

    agent.subagents._on_event = _on_subagent_event

    # A subagent's running turn streams live to whoever watches its thread
    # (subagents.watch): direct sockets here, relay sessions over the web
    # channel. A named agent's gateway does the same for its host's socket,
    # which forwards it as profile.event.
    from flowly.agent.subagent_stream import SubagentStreamHub

    agent.subagents.stream_sink = SubagentStreamHub(
        lambda: (gateway_server, channels.get_channel("web")),
    )

    # Board completion also wakes authenticated Desktop clients. Deliberately
    # broadcast no card content or identifiers: clients can refresh the Board
    # through its existing authorized RPC after receiving this signal.
    async def _on_board_finished(card, outcome: str) -> None:
        from flowly.push.board_push import should_notify_board_finished

        if should_notify_board_finished(card, outcome):
            event_name = "board.completed" if outcome == "done" else "board.failed"
            await gateway_server.broadcast_event(event_name, {})

    agent._on_board_finished = _on_board_finished

    # Wire tool lifecycle events (tool.start / tool.complete) → WS broadcast.
    # Lightweight: emitted from agent loop around tools.execute(); failure
    # in the callback never affects agent execution.
    async def _on_tool_event(event_name: str, data: dict) -> None:
        from flowly.push.activity_push import get_activity_publisher

        # The phone's chat island shows the running tool's kind.
        await get_activity_publisher().on_tool_event(event_name, data)
        await gateway_server.broadcast_tool_event(event_name, data)

    agent.tool_callback = _on_tool_event

    # Wire cron lifecycle (cron.started / cron.completed) → WS broadcast so
    # desktop clients can show a run as it happens and raise a native OS
    # notification when it finishes. The cron service was created before the
    # gateway server existed (it's needed by the agent), so the callbacks are
    # attached here once both are live.
    async def _on_cron_lifecycle(event_name: str, data: dict) -> None:
        await _publish_cron_lifecycle(
            cron, gateway_server, event_name, data,
            managed_profile=local_runtime and current_profile_name() != "default",
        )

    # Both ends of a run go out on the same broadcast: `cron.started` flips a
    # Schedule screen to "running" the instant a job fires instead of making
    # it wait out the next poll, and `cron.completed` retires it.
    cron.on_run_start = _on_cron_lifecycle
    cron.on_complete = _on_cron_lifecycle

    # P2.8 — expose the assistant registry so the desktop UI's "Your
    # agents" section can list / reload user-defined assistants.

    # Wire Meeting Coach (continuous listening + real-time coaching).
    # STT runs client-side (desktop → web-app /api/stt/transcribe); the
    # gateway only receives transcribed text, so we just need an LLM.
    try:
        from flowly.coaching import CoachingManager
        from flowly.memory.knowledge_graph import KnowledgeGraph

        coaching_kg = None
        try:
            state_dir = getattr(agent, "_state_dir", None) or Path(get_flowly_home())
            kg_path = Path(state_dir) / "knowledge_graph.sqlite3"
            kg_path.parent.mkdir(parents=True, exist_ok=True)
            coaching_kg = KnowledgeGraph(str(kg_path))
        except Exception as e:
            logger.warning(f"[Gateway] Meeting Coach KG unavailable: {e}")

        workspace = getattr(agent, "workspace", None) or Path(get_flowly_home())
        memory_path = Path(workspace) / "memory" / "MEMORY.md"

        coaching_mgr = CoachingManager(
            llm_provider=agent.provider,
            gate_model=agent.model,
            summary_model=agent.model,
            knowledge_graph=coaching_kg,
            memory_path=memory_path,
            artifact_store=getattr(agent, "_artifact_store", None) or gateway_server.artifact_store,
        )
        gateway_server._coaching_manager = coaching_mgr
        # The relay and the Flowly server carry it too (the new apps reach
        # even this Mac's agent that way).
        web_channel = channels.get_channel("web")
        if web_channel is not None and hasattr(web_channel, "set_coaching_manager"):
            web_channel.set_coaching_manager(coaching_mgr)
        console.print("[green]✓[/green] Meeting Coach: enabled")
    except Exception as e:
        logger.warning(f"[Gateway] Meeting Coach wiring failed: {e}")

    if channels.enabled_channels:
        console.print(f"[green]✓[/green] Channels enabled: {', '.join(channels.enabled_channels)}")
    else:
        # Not a warning: a gateway with no messaging channel is the normal
        # state for anyone using the terminal or the desktop app, which is
        # every developer running this from a checkout. Phrased as one it
        # reads like the setup failed — the first thing a new contributor
        # sees after `uv run flowly gateway`, with nothing telling them
        # whether to act. Say what it means and what the two options are.
        console.print(
            "[dim]Channels: none — chat with [cyan]flowly[/cyan] in another "
            "terminal, or add Telegram/Discord/Slack with "
            "[cyan]flowly setup channels[/cyan][/dim]"
        )

    # An unreadable schedule file turns the schedules off, never the agent
    # (it kept a Windows agent from ever starting, 2026-11-16). Its schedules
    # stay on disk, untouched, until someone fixes the file.
    try:
        cron_status = cron.status()
    except CronStoreLoadError as e:
        console.print(f"[yellow]⚠[/yellow] Cron: off, its store is unreadable: {e}")
    else:
        if cron_status["jobs"] > 0:
            console.print(f"[green]✓[/green] Cron: {cron_status['jobs']} scheduled jobs")

    console.print(f"[green]✓[/green] Heartbeat: every 30m")
    if legacy_voice_bridge_enabled:
        console.print("[yellow]⚠[/yellow] Legacy voice bridge fallback enabled")

    # Initialize voice plugin if enabled
    voice_plugin = None
    if config.integrations.voice.enabled:
        voice_cfg = config.integrations.voice
        if voice_cfg.twilio_account_sid and voice_cfg.twilio_auth_token:
            try:
                from flowly.voice.plugin import VoicePlugin
                voice_plugin = VoicePlugin(config, agent)
                # Connect voice plugin to agent's voice tool
                agent.set_voice_plugin(voice_plugin)
                console.print(f"[green]✓[/green] Voice calls: initializing...")
            except Exception as e:
                console.print(f"[yellow]Warning: Voice plugin failed to initialize: {e}[/yellow]")
        else:
            console.print(f"[yellow]Warning: Voice enabled but Twilio credentials not configured[/yellow]")

    console.print(f"[green]✓[/green] API: http://{effective_host}:{port}")

    async def run():
        shutdown_event = asyncio.Event()

        def signal_handler():
            console.print("\n[yellow]Shutting down...[/yellow]")
            shutdown_event.set()

        if platform.system() == "Windows":
            # Windows asyncio doesn't support loop.add_signal_handler
            signal.signal(signal.SIGINT, lambda s, f: signal_handler())
            signal.signal(signal.SIGTERM, lambda s, f: signal_handler())
        else:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGINT, signal.SIGTERM):
                loop.add_signal_handler(sig, signal_handler)
            # A settings change stops the gateway the way a signal does, then
            # starts it again in place (see flowly.self_restart).
            self_restart.install(shutdown_event.set, drop_flags=("--rotate-token", "--rotate-cert"))

        _watch_task: asyncio.Task | None = None
        _source_task: asyncio.Task | None = None
        _catalog_task: asyncio.Task | None = None
        _manager_task: asyncio.Task | None = None
        _secret_expiry_task: asyncio.Task | None = None
        _board_orchestrator = getattr(agent, "_board_orchestrator", None)

        async def _shutdown_subagents() -> None:
            try:
                await agent.subagents.shutdown(wait_seconds=1.5)
            except Exception:
                logger.exception("Subagent shutdown failed")

        try:
            if local_runtime:
                gateway_server.set_managed_runtime_control(
                    _local_runtime_instance,
                    shutdown_event.set,
                )
            await gateway_server.start()
            if _board_orchestrator is not None:
                _board_orchestrator.start_dispatcher()
            if local_runtime:
                from flowly.profile import (
                    _pid_is_alive,
                    _process_identity,
                    get_active_profile_name,
                    get_flowly_home,
                    read_runtime_lease,
                    update_runtime_lease,
                )

                update_runtime_lease(
                    _local_runtime_instance,
                    port=gateway_server.port,
                    auth_token=auth_token,
                    capabilities=_LOCAL_RUNTIME_CAPABILITIES,
                    voice_parent_key=gateway_server.voice_parent_key,
                )
                typer.echo(
                    "FLOWLY_LOCAL_RUNTIME_READY "
                    + json.dumps(
                        _local_runtime_ready_payload(
                            profile=get_active_profile_name(),
                            host=effective_host,
                            port=gateway_server.port,
                            token=auth_token,
                            pid=os.getpid(),
                            instance_id=_local_runtime_instance,
                        ),
                        separators=(",", ":"),
                    ),
                )
                sys.stdout.flush()

                manager_pid_raw = os.environ.get("FLOWLY_DESKTOP_MANAGER_PID", "").strip()
                try:
                    manager_pid = int(manager_pid_raw)
                except ValueError:
                    manager_pid = 0
                lease = read_runtime_lease(get_flowly_home()) or {}
                manager_identity = str(lease.get("managerIdentity") or "")
                if manager_pid > 0:
                    async def _watch_desktop_manager() -> None:
                        while not shutdown_event.is_set():
                            await asyncio.sleep(2)
                            alive = _pid_is_alive(manager_pid)
                            actual_identity = _process_identity(manager_pid)
                            same_process = (
                                not manager_identity
                                or actual_identity is None
                                or actual_identity == manager_identity
                            )
                            if not alive or not same_process:
                                logger.warning(
                                    "[Gateway] Desktop manager disappeared; "
                                    "stopping managed profile runtime"
                                )
                                shutdown_event.set()
                                return

                    _manager_task = asyncio.create_task(_watch_desktop_manager())
            try:
                await cron.start()
            except CronStoreLoadError as e:
                logger.error(f"[Gateway] Cron is off until its store is readable: {e}")
            # An agent that stays up prunes its media daily, not only at start
            # and after a generation (sharing files alone never pruned).
            from flowly.media.retention import prune_daily

            _media_prune_task = asyncio.create_task(prune_daily())

            # A change to the goals is announced, not polled for
            # (flowly/objectives/events.py): to this runtime's own clients
            # (a named agent's host observes them and carries it on as a
            # profile event), to the apps showing this host's agents when this
            # is the host, and to relay sessions reading the goals directly.
            from flowly.objectives import events as _objective_events

            async def _announce_objectives(data: dict) -> None:
                await gateway_server.broadcast_event(_objective_events.EVENT, data)
                if gateway_server.profile_host is not None:
                    await gateway_server.profile_host.announce_primary_objectives(data)
                _web = channels.get_channel("web")
                if _web is not None and hasattr(_web, "send_objectives_event"):
                    await _web.send_objectives_event(data)

            _objective_events.set_broadcaster(_announce_objectives)
            await agenda.start()
            if not local_runtime:
                # No provider yet: the first beat waits for its interval, by when
                # a sign-in has given the agent one.
                await heartbeat.start(run_on_start=active.key != "none")

            # Warm the active provider's model catalogue.
            #
            # Every context-window lookup in this process is synchronous and
            # cache-only (`get_context_window`), so with nothing warming the
            # cache here it stayed empty for the gateway's whole life and each
            # caller silently fell through to a model-family guess: the
            # desktop's context ring and the compaction budget both reported a
            # flat 128K for any model that table cannot place. Only the TUI
            # warmed it — which is why the terminal knew a model's real window
            # and the gateway never did.
            #
            # Fire-and-forget: it must not delay the gateway becoming
            # reachable, and a failure is survivable because the guess is
            # still there. `warm_cache` swallows its own errors.
            async def _warm_and_reconcile() -> None:
                if active.key == "none":
                    return
                await _warm_model_catalog(active.key)
                if active.key == "flowly":
                    await _reconcile_flowly_default(on_provider_reload)

            _catalog_task = asyncio.create_task(_warm_and_reconcile())

            # Flowlet reactive watches — a lightweight 60s heartbeat that fires
            # schedule/stale/condition reminders LLM-free (client taps trigger an
            # immediate eval via the watch hook; this catches time-of-day rules).
            if _watch_engine is not None:
                _watch_task = asyncio.create_task(_watch_engine.run_heartbeat(interval_s=60))
            # Flowlet live data sources — a slower 2-min heartbeat that refreshes
            # due sources (screen-open / pull-to-refresh trigger the rest).
            if _source_engine is not None:
                _source_task = asyncio.create_task(_source_engine.run_heartbeat(interval_s=120))
            _voice_chat_task = asyncio.create_task(_voice_chat_sweeper())

            # Start voice plugin if available
            if voice_plugin:
                await voice_plugin.start(host="0.0.0.0", port=8765)
                if voice_plugin._ngrok_tunnel:
                    console.print(f"[green]✓[/green] Voice calls: ngrok tunnel ({voice_plugin._webhook_base_url})")
                else:
                    console.print(f"[green]✓[/green] Voice calls: integrated ({voice_plugin._webhook_base_url})")

            # Connect exec approval manager to channels and gateway
            from flowly.exec.approval_manager import get_approval_manager
            _approval_mgr = get_approval_manager()

            async def _notify_approval(pending) -> None:
                """Notify all channels about a pending exec approval."""
                import time as _time
                timeout_s = max(1, int(pending.expires_at - _time.time()))

                # Telegram: send inline buttons
                tg = channels.get_channel("telegram")
                if tg and hasattr(tg, "send_approval_prompt"):
                    # Determine which chat_id to send to
                    session_key = pending.session_key or ""
                    if session_key.startswith("telegram:"):
                        try:
                            chat_id = int(session_key.split(":", 1)[1])
                            await tg.send_approval_prompt(chat_id, pending.id, pending.request.command, timeout_s, getattr(pending, "supports_always", True))
                        except (ValueError, IndexError):
                            pass

                # iMessage: plain-text notice — iMessage has no inline
                # buttons, so the approve/deny itself happens in the
                # desktop app / TUI (broadcast below reaches those).
                im = channels.get_channel("imessage")
                if im:
                    session_key = pending.session_key or ""
                    if session_key.startswith("imessage:"):
                        from flowly.bus.events import OutboundMessage as _IMOutbound
                        try:
                            await im.send(_IMOutbound(
                                channel="imessage",
                                chat_id=session_key.split(":", 1)[1],
                                content=(
                                    "🔒 Command approval required:\n"
                                    f"{pending.request.command}\n\n"
                                    f"Approve or deny from the Flowly app (expires in {timeout_s}s)."
                                ),
                            ))
                        except Exception as error:
                            # A failed notice must not stop the desktop, web and push notices below.
                            logger.warning(f"[approval] iMessage notice not sent: {error}")

                # Web channel (relay): push to iOS/browser clients
                web = channels.get_channel("web")
                if web and hasattr(web, "send_approval_event"):
                    session_key = pending.session_key or ""
                    if session_key.startswith("web:"):
                        await web.send_approval_event(session_key, pending)

                # Gateway: push event to all desktop clients (local WS)
                await gateway_server.broadcast_approval_request(pending)

                # Closed-app push: wake the phone with an APNs/FCM notification
                # so the request reaches the user even when the app is shut.
                # Same relay path the board uses; tapping opens the app where
                # the live event above drives approve/deny. Scheduled: it goes
                # out only if nobody has answered on a screen within a minute,
                # and phones never delay a decision made on another surface.
                from flowly.push.approval_push import schedule_approval_push
                schedule_approval_push(pending)

            _approval_mgr.add_notify_callback(_notify_approval)

            async def _close_approval(
                approval_id: str, reason: str, session_key: str
            ) -> None:
                """The approval is settled — retire the card everywhere.

                Same need clarify already had: without this a command decided on
                one device keeps its card on every other surface, and that stale
                card's countdown eventually fires a decision against an id the
                manager has already dropped.
                """
                # Settled before the phone was needed: it never hears of it.
                from flowly.push.approval_push import cancel_approval_push
                cancel_approval_push(approval_id)

                web = channels.get_channel("web")
                if web and hasattr(web, "send_approval_closed"):
                    if session_key.startswith("web:"):
                        await web.send_approval_closed(session_key, approval_id, reason)

                await gateway_server.broadcast_approval_closed(
                    approval_id, reason, session_key
                )

            _approval_mgr.add_close_callback(_close_approval)

            # Connect clarify manager to the gateway so agent-initiated
            # questions reach desktop/web clients. Same fan-out shape as
            # approvals; channels (Telegram, etc.) can be added later.
            from flowly.clarify.manager import get_clarify_manager
            _clarify_mgr = get_clarify_manager()

            async def _notify_clarify(pending) -> None:
                """Notify surfaces about a pending clarify question."""
                # The call that asks it went out as tool progress, through the
                # outbound queue; the question goes straight to the clients.
                # It waits for the call, or a surface draws the question before
                # its call and moves it when the call comes (2026-12-04).
                await _clarify_after_its_call(channels)
                # Web channel (relay): push to iOS/browser/cloud-connected
                # desktop clients.
                web = channels.get_channel("web")
                if web and hasattr(web, "send_clarify_event"):
                    session_key = pending.session_key or ""
                    if session_key.startswith("web:"):
                        await web.send_clarify_event(session_key, pending)

                # Gateway: push event to all desktop clients (local WS).
                await gateway_server.broadcast_clarify_request(pending)

            _clarify_mgr.add_notify_callback(_notify_clarify)

            # The agent's reactions (react tool) reach the chat they belong to:
            # the Flowly server / relay through the web channel, the local
            # clients (and a named agent's host) through the gateway.
            from flowly.agent.reactions import get_reaction_hub

            async def _carry_reaction(session_key: str, emoji: str) -> None:
                if session_key.startswith("web:"):
                    web = channels.get_channel("web")
                    if web and hasattr(web, "send_reaction_event"):
                        await web.send_reaction_event(session_key, emoji)
                    return
                await gateway_server.broadcast_reaction(session_key, emoji)

            get_reaction_hub().add_callback(_carry_reaction)

            # ...and the agent keeps it, on the person's newest message, for the
            # apps that read its chats from it (flowly/session/reactions.py).
            async def _keep_reaction(session_key: str, emoji: str) -> None:
                from flowly.session.reactions import note_agent_reaction

                sessions = gateway_server.sessions
                if sessions is not None:
                    await asyncio.to_thread(note_agent_reaction, sessions, session_key, emoji)

            get_reaction_hub().add_callback(_keep_reaction)

            async def _close_clarify(
                clarify_id: str, reason: str, session_key: str
            ) -> None:
                """The question stopped waiting — retire the prompt everywhere.

                Without this a surface keeps a dead question on screen: answered
                on another device, or timed out after five minutes, with the
                agent long since moved on.
                """
                web = channels.get_channel("web")
                if web and hasattr(web, "send_clarify_closed"):
                    if session_key.startswith("web:"):
                        await web.send_clarify_closed(session_key, clarify_id, reason)

                await gateway_server.broadcast_clarify_closed(
                    clarify_id, reason, session_key
                )

            _clarify_mgr.add_close_callback(_close_clarify)

            # Secret requests (flowly.secrets): a card in the conversation that
            # asked, on every surface showing it; their own events, never the
            # clarify wire (an old surface would take the typed value as an
            # answer). An answered request continues the conversation.
            from flowly.secrets.requests import closed_to_wire, get_secret_requests
            _secret_requests = get_secret_requests()

            async def _carry_secret_event(session_key: str, event_name: str, data: dict) -> None:
                web = channels.get_channel("web")
                if session_key.startswith("web:") and web and hasattr(web, "send_secret_event"):
                    await web.send_secret_event(session_key, event_name, data)
                await gateway_server.broadcast_secret_event(event_name, data)

            # A chat's cards as the agent keeps them (flowly/session/cards.py):
            # the request's card is kept beside its chat, so a chat the Flowly
            # server keeps no copy of shows it too, live and after a reload.
            from flowly.session.cards import add_card_callback, announce, keep_secret_closed, keep_secret_requested

            async def _carry_card(session_key: str, card: dict) -> None:
                data = {"sessionKey": session_key, "card": card}
                web = channels.get_channel("web")
                if session_key.startswith("web:") and web and hasattr(web, "send_secret_event"):
                    await web.send_secret_event(session_key, "chat.card", data)
                await gateway_server.broadcast_event("chat.card", data)

            add_card_callback(_carry_card)

            async def _keep_secret_card(keep, wire: dict) -> None:
                try:
                    card = await asyncio.to_thread(keep, agent.sessions, wire)
                except Exception:  # noqa: BLE001 - the request itself is carried regardless
                    logger.exception("Secret request card not kept")
                    return
                if card is not None:
                    await announce(wire["sessionKey"], card)

            async def _secret_requested(request) -> None:
                wire = request.to_wire()
                await _keep_secret_card(keep_secret_requested, wire)
                await _carry_secret_event(request.session_key, "secret.requested", wire)

            async def _secret_closed(request, reason: str) -> None:
                wire = closed_to_wire(request, reason)
                await _keep_secret_card(keep_secret_closed, wire)
                await _carry_secret_event(request.session_key, "secret.closed", wire)

            _secret_requests.add_requested_callback(_secret_requested)
            _secret_requests.add_closed_callback(_secret_closed)
            _secret_requests.set_continuation(agent._continue_screen_task)
            # Requests whose week is over end once, with the callbacks above in place.
            _secret_expiry_task = asyncio.create_task(_secret_requests.run_expiry())

            # A template the agent drafted of itself (flowly.templates): to the
            # Flowly server for the main agent, to the agent host for a named
            # one, which passes it on under the agent's profile.
            from flowly.templates.drafts import add_drafted_callback

            async def _carry_template_draft(session_key: str, data: dict) -> None:
                web = channels.get_channel("web")
                if session_key.startswith("web:") and web and hasattr(web, "send_template_event"):
                    await web.send_template_event(session_key, data)
                await gateway_server.broadcast_event("template.drafted", data)

            add_drafted_callback(_carry_template_draft)

            # Questions and plan reviews pause the agent like approvals do:
            # pushed to the phone only if still unanswered after a minute.
            from flowly.plans.approval import get_plan_approval_manager
            from flowly.push.approval_push import wire_waiting_pushes
            wire_waiting_pushes(_clarify_mgr, get_plan_approval_manager())

            # Who is at work, pushed to the phones' chat islands (iOS Live
            # Activities) while their app is suspended. Idle until a phone
            # hands over an island token.
            from flowly.push.activity_push import wire_activity_push
            wire_activity_push(
                profile_host=gateway_server.profile_host,
                approvals=_approval_mgr,
                questions=_clarify_mgr,
            )

            # Run until shutdown signal
            async def run_until_shutdown():
                # Standing goals are durable, their work queue is not: a
                # restart has to put the goals that were mid-flight back in
                # motion, or they wait for a message the user should not have
                # to send. Scheduled alongside the loop so a slow sweep never
                # delays the gateway coming up.
                async def _resume_goals() -> None:
                    try:
                        agent.resume_active_goals()
                    except Exception:
                        logger.exception("[goal] restart resume failed")

                # A model on this computer: cache the agent's prompt now so the
                # first message after a start does not wait for it.
                try:
                    agent.schedule_prompt_warm("gateway started")
                except Exception as exc:  # noqa: BLE001 - an optimisation only
                    logger.info(f"[warm] not scheduled: {type(exc).__name__}")

                await asyncio.gather(
                    agent.run(),
                    channels.start_all(),
                    _resume_goals(),
                )

            # Create main task
            main_task = asyncio.create_task(run_until_shutdown())

            # Wait for either shutdown signal or task completion
            done, pending = await asyncio.wait(
                [main_task, asyncio.create_task(shutdown_event.wait())],
                return_when=asyncio.FIRST_COMPLETED
            )
            # Subagents first: Desktop kills a foreground gateway 3 s after
            # SIGTERM (a named agent's runtime after 5 s), long before
            # channels, cron and the server have closed.
            await _shutdown_subagents()

            # Cancel pending tasks
            for task in pending:
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass

        finally:
            # Graceful shutdown
            console.print("[dim]Cleaning up...[/dim]")
            await _shutdown_subagents()  # no-op when already done above
            from flowly.channels import feature_rpc as _feature_rpc
            await _feature_rpc.close_mcp_connection_runtime()
            if voice_plugin:
                await voice_plugin.stop()
            if _watch_task is not None:
                _watch_task.cancel()
            if _source_task is not None:
                _source_task.cancel()
            if _catalog_task is not None:
                _catalog_task.cancel()
            if _manager_task is not None:
                _manager_task.cancel()
            if _secret_expiry_task is not None:
                _secret_expiry_task.cancel()
            if _board_orchestrator is not None:
                await _board_orchestrator.stop_dispatcher()
            # Disarm cron wake-ups and give an in-flight run a bounded chance
            # to persist.  If it cannot finish within the grace period,
            # CronService records one explicit cancelled result before the
            # event loop and agent are torn down.
            await cron.shutdown()
            agenda.stop()
            from flowly.objectives import events as _objective_events_done

            _objective_events_done.set_broadcaster(None)
            await gateway_server.stop()
            heartbeat.stop()
            agent.stop()
            await channels.stop_all()
            console.print("[green]✓[/green] Shutdown complete")

    _local_runtime_instance = ""
    if local_runtime:
        from flowly.profile import (
            claim_runtime_lease,
            get_active_profile_name,
        )

        runtime_profile = get_active_profile_name()
        if runtime_profile in ("default", "custom"):
            raise typer.BadParameter(
                "A managed local runtime requires a named profile selected with --profile."
            )
        _local_runtime_instance = str(uuid.uuid4())
        claim_runtime_lease(_local_runtime_instance)

    try:
        asyncio.run(run())
    finally:
        self_restart.uninstall()
        if _local_runtime_instance:
            from flowly.profile import release_runtime_lease

            release_runtime_lease(_local_runtime_instance)
        if service_taken_over:
            if self_restart.requested():
                # The service comes back when the restarted gateway exits.
                os.environ[self_restart.RESTORE_SERVICE_ENV] = str(port)
            else:
                restore_service(port)
    if self_restart.requested():
        self_restart.reexec()
