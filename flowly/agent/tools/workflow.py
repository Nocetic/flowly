"""``workflow``: the agent reads, builds and runs the owner's workflows.

A workflow is a saved flow of steps that the profile host runs on its own
(flowly/workflows). The agent's one tool with actions:

- ``list``, ``read``, ``runs``: any turn.
- ``create``, ``edit``, ``run``, ``delete``: only in a turn the owner wrote
  just now, never in a goal's, a report's, another agent's, a scheduled, a
  workflow step's or an account's turn (``current_request_owner`` with a
  uid). The agent loop names who started each turn
  (``turn_source_scope``, bound beside its ``DelegationTurn``); a goal's turn
  carries the owner's objective as owner-written text, so the turn alone
  cannot tell. ``delete`` also needs the owner's own words asking for it
  (``confirmed_by_owner``, checked with ``owner_asked_recently``), or it asks
  the owner in the app.
- ``suggest``: a proposed flow for the chat's card, built and placed here;
  it saves nothing. The card's "set up" sends it to ``profiles.workflows.create``.

What the agent makes is a draft, and an agent's edit of a flow that is on
returns it to a draft (``WorkflowService``): the owner's press turns a flow on.

Where the calls go: the main agent calls the host's ``WorkflowService`` in
this process (``default_agent_tool``); a named agent's gateway carries them
to the host over the host's own connection to it (``named_agent_tool``,
``GatewayServer.send_workflow_request``, ``ProfileHost._handle_workflow_request``).
Either way the service hears ``by="agent"``, only ``AGENT_METHODS`` are
answered, and the call runs in a fresh context (``detached``): no turn, step,
run binding or account scope of the agent reaches the host's runs.

The tool's answer is JSON text in one shape a client card reads:
``{"status": "draft" | "ok" | "started" | "deleted" | "ask_owner" |
"suggested" | "refused", ...}``. A flow in it is the host's view without its
``marks``: a pen stroke is thousands of numbers that say nothing to the agent,
and no card draws them. What the owner wrote there, the notes and texts, comes
with ``read`` as plain lines (``owner_notes``).
"""

from __future__ import annotations

import asyncio
import contextvars
import json
import os
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, TypeVar

from loguru import logger

from flowly.agent.tools._arg_coercion import coerce_int
from flowly.agent.tools.base import Tool
from flowly.agent.tools.effects import action_effect

NAME = "workflow"

ACTIONS = ("list", "read", "runs", "create", "edit", "run", "delete", "suggest")
_READ_ACTIONS = frozenset({"list", "read", "runs", "suggest"})
# Saving a draft, changing one or deleting one stays on this computer; a run
# sends, asks and runs agents.
_LOCAL_ACTIONS = frozenset({"create", "edit", "delete"})
_OWNER_ACTIONS = frozenset({"create", "edit", "run", "delete"})

#: The host's methods the agent's tool uses: the host answers no other from an agent.
AGENT_METHODS: tuple[str, ...] = tuple("profiles.workflows." + m for m in (
    "list", "get", "create", "edit", "delete", "run", "runs.list", "runs.get", "runs.step"))

#: How long a named agent waits for the host to answer one call.
AGENT_CALL_TIMEOUT = 90.0
#: How much of the owner's notes ``read`` gives: lines, and characters of one.
MAX_NOTES = 30
MAX_NOTE_CHARS = 300
NOTES_LABEL = "The owner's own notes on this flow's canvas (no step reads them):"
DEFAULT_RUNS = 5
MAX_RUNS = 50

#: Who started the turn the agent is in, as the agent loop says: ``owner``
#: only for a turn the owner wrote just now.
OWNER = "owner"

NOT_THE_OWNERS_TURN = "A workflow is made, changed, run or deleted only in a turn the owner wrote."
DRAFT_NEXT = "The owner turns it on from the card."
ASK_OWNER = (
    "Not deleted. Ask the owner whether to delete this workflow. If they say so, call delete again "
    "with confirmed_by_owner set to their exact words."
)
NOT_SERVED = "Workflows are not served on this computer yet. Try again in a moment."
HOST_UNREACHABLE = "Flowly could not reach its workflows just now. Try again in a moment."

WorkflowCall = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
T = TypeVar("T")

_TURN_SOURCE: ContextVar[str] = ContextVar("flowly_workflow_turn_source", default="")
#: The flows this turn has changed. One set for the whole turn: a call that
#: runs in a copy of its context marks the same one.
_TURN_EDITED: ContextVar[set[str] | None] = ContextVar("flowly_workflow_turn_edited", default=None)


@contextmanager
def turn_source_scope(source: str) -> Iterator[None]:
    """Name who started the turn: ``owner``, ``goal``, ``profile``, ``agent``…"""
    token = _TURN_SOURCE.set(str(source or ""))
    edited = _TURN_EDITED.set(set())
    try:
        yield
    finally:
        _TURN_EDITED.reset(edited)
        _TURN_SOURCE.reset(token)


def owner_wrote_this_turn() -> bool:
    """True only in a turn the owner wrote just now: no step, no schedule, no goal, no report, no account.

    An account given chat or voice access through the relay writes turns the
    loop marks as the owner's (``owner_authored``, source ``owner``); only its
    request scope names the account. Read here, in the turn, before the call
    to the host is ``detached`` from it.
    """
    from flowly.agent.delegation import current_turn
    from flowly.cron.context import in_cron_context
    from flowly.live_voice.authority import current_request_owner
    from flowly.workflows.step_binding import current_step

    if current_step() is not None or in_cron_context():
        return False
    requester = current_request_owner()
    if requester is not None and requester.uid is not None:
        return False
    turn = current_turn()
    return turn is not None and turn.owner_authored and _TURN_SOURCE.get() == OWNER


async def detached(call: Callable[..., Awaitable[T]], *args: Any, **kwargs: Any) -> T:
    """Await ``call`` in a fresh context: nothing of the caller's turn, step, run binding or account.

    The host's runs start inside these calls and copy the context they start
    in; a run must belong to the host, never to the turn that asked for it.
    """
    return await asyncio.create_task(call(*args, **kwargs), context=contextvars.Context())


_switch_cache: dict[Path, tuple[float, int, bool]] = {}


def workflows_switch_on(path: Path) -> bool:
    """Whether the host's config at ``path`` has ``workflows.enabled`` set to true.

    Read raw (no self-healing, no rewriting: it may be the host's file read
    from a named agent's process), and again only when the file changes.
    Anything unreadable is off.
    """
    try:
        info = os.stat(path)
    except OSError:
        _switch_cache.pop(path, None)
        return False
    held = _switch_cache.get(path)
    if held is not None and held[0] == info.st_mtime and held[1] == info.st_size:
        return held[2]
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raw = None
    section = raw.get("workflows") if isinstance(raw, dict) else None
    on = isinstance(section, dict) and section.get("enabled") is True
    _switch_cache[path] = (info.st_mtime, info.st_size, on)
    return on


def _dumps(value: dict[str, Any]) -> str:
    return json.dumps(value, ensure_ascii=False)


def _refused(error: str, **extra: Any) -> str:
    return _dumps({"status": "refused", "error": error, **extra})


def _as_list(value: Any, what: str) -> list[Any]:
    """A list argument; a model sometimes sends one as JSON text."""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise ValueError(f"{what} must be a list.") from exc
    if not isinstance(value, list):
        raise ValueError(f"{what} must be a list.")
    return value


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _flow(view: Any) -> Any:
    """The host's view of a flow without what is drawn on its canvas."""
    return {key: value for key, value in view.items() if key != "marks"} if isinstance(view, dict) else view


def _owner_notes(view: Any) -> str:
    """What the owner wrote on the canvas (its ``note`` and ``text`` marks), one line each; empty when nothing."""
    marks = view.get("marks") if isinstance(view, dict) else None
    lines: list[str] = []
    for mark in marks if isinstance(marks, list) else []:
        if not isinstance(mark, dict) or mark.get("kind") not in ("note", "text"):
            continue
        said = " ".join(_text(mark.get("text")).split())
        if said:
            lines.append(said if len(said) <= MAX_NOTE_CHARS else said[: MAX_NOTE_CHARS - 1] + "…")
    if not lines:
        return ""
    shown = [f"- {line}" for line in lines[:MAX_NOTES]]
    if len(lines) > MAX_NOTES:
        shown.append(f"(and {len(lines) - MAX_NOTES} more)")
    return "\n".join([NOTES_LABEL, *shown])


class WorkflowTool(Tool):
    """The owner's workflows: read them, and on the owner's word make, change, run or delete them."""

    effect = "outward"

    def __init__(self, call: WorkflowCall, *, is_enabled: Callable[[], bool]):
        self._call = call
        self._is_enabled = is_enabled

    @property
    def name(self) -> str:
        return NAME

    @property
    def toolset(self) -> str:
        # Scheduled and agenda turns run with the scheduling tools off: a flow
        # is never made or run from one.
        return "scheduling"

    def is_available(self) -> bool:
        try:
            return bool(self._is_enabled())
        except Exception:  # noqa: BLE001 - a switch that cannot be read is off
            return False

    def effect_of(self, arguments: dict[str, Any]) -> str:
        return action_effect(arguments, read=_READ_ACTIONS, local=_LOCAL_ACTIONS)

    @property
    def description(self) -> str:
        return (
            "The owner's workflows. A workflow is a saved flow of steps that runs on its own, on a "
            "schedule or when the owner presses run, without a chat: an agent does a task, a check "
            "picks a way, the owner is asked, a message is sent, Claude Code or Codex works in a "
            "folder. Each agent step (and each check judged by an agent, each code step) is a full "
            "run of that agent every time the flow runs, so a flow costs what those runs cost.\n"
            "list, read and runs look at flows and their recent runs. create, edit, run and delete "
            "work only in a turn the owner wrote. What you create or edit is a draft; the owner "
            "turns it on from the card (an edit of a flow that is on makes it a draft again). "
            "delete asks the owner unless you pass their own words asking for it as "
            "confirmed_by_owner. You may run a draft only as a trial (mode trial); a live run "
            "needs the flow on.\n"
            "Offer a workflow only when the job will clearly repeat: the owner said \"every week\", "
            "\"every morning\", \"from now on\", or asked for the same job of several steps a second "
            "time. Then call suggest: it shows the owner the flow as a card they can set up, and "
            "saves nothing. Never offer one for a one-off job. Create one when the owner asks for a "
            "workflow or accepts your suggestion.\n"
            "To make a workflow from a job just finished in this conversation, build its steps from "
            "what you actually did here: the tools, sources, recipients and checks you used, in "
            "that order, not a generic version of the job. Read the problems that come back and "
            "fix them with edit."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        step = {
            "type": "object",
            "properties": {
                "ref": {"type": "string",
                        "description": "A short id for the step (letters, digits, _), used in {{ref}}."},
                "kind": {"type": "string", "enum": ["when", "agent", "check", "ask", "send", "code"]},
                "name": {"type": "string", "description": "A few words shown on the card."},
                "config": {"type": "object", "description": "The step's settings, by kind (see steps)."},
                "after": {"type": "array", "items": {"type": "string"},
                          "description": "Earlier steps' refs this one follows; default: the step before."},
                "port": {"type": "string",
                         "description": "The way out of the step(s) in after: yes / no after a check, "
                                        "a choice id after an ask."},
            },
            "required": ["ref", "kind"],
        }
        return {
            "type": "object",
            "properties": {
                "action": {"type": "string", "enum": list(ACTIONS)},
                "workflow_id": {"type": "string", "description": "The flow's id (read, runs, edit, run, delete)."},
                "name": {"type": "string", "description": "The flow's name (create, suggest; edit renames)."},
                "steps": {
                    "type": "array",
                    "items": step,
                    "description": (
                        "create and suggest: the steps in the order they run. config by kind — when: {} "
                        "to run on the owner's press, or {\"schedule\": {\"kind\": \"cron\", \"expr\": "
                        "\"0 9 * * 1\", \"tz\": \"Europe/Istanbul\"}} (or kind every with everyMs, kind at "
                        "with an ISO time); agent: {\"profile\": agent id, \"task\", \"answer\"?: [{\"name\", "
                        "\"type\": text|number|yes_no|list|choice, \"options\"?}]}; check: {\"ref\", "
                        "\"field\", \"is\"} to read an earlier step's field, or {\"profile\", \"question\"} "
                        "for an agent to judge (ways out yes / no); ask: {\"question\", \"choices\"?: "
                        "[{\"id\", \"label\"}]} (default approve / reject); send: {\"target\": "
                        "{\"kind\": \"devices\"} or {\"kind\": \"channel\", \"profile\", \"channel\", "
                        "\"to\"}, \"text\"?}; code: {\"profile\", \"engine\": claude_code|codex, "
                        "\"folder\", \"task\", \"permission\": auto|ask}. A task or text may use "
                        "{{ref}} (an earlier step's text) and {{ref.field}}."
                    ),
                },
                "ops": {
                    "type": "array",
                    "items": {"type": "object"},
                    "description": (
                        "edit: changes addressed by ref — {\"op\": \"add\", \"ref\", \"kind\", \"config\", "
                        "\"after\"?, \"port\"?}, {\"op\": \"update\", \"step\", \"config\"?, \"name\"?, "
                        "\"ref\"?} (config keys merge; null deletes one), {\"op\": \"remove\", \"step\"}, "
                        "{\"op\": \"connect\" | \"disconnect\", \"from\", \"port\"?, \"to\"}."
                    ),
                },
                "base_revision": {"type": "integer",
                                  "description": "edit: the revision you read (from read or create)."},
                "mode": {"type": "string", "enum": ["live", "trial"],
                         "description": "run: trial sends nothing outside this computer. Default live, which only a flow "
                                        "that is on allows you."},
                "run_id": {"type": "string", "description": "runs: one run instead of the list."},
                "step": {"type": "string", "description": "runs, with run_id: a step's id (nodeId) for its "
                                                          "whole output."},
                "limit": {"type": "integer", "description": f"runs: how many recent runs (default {DEFAULT_RUNS})."},
                "confirmed_by_owner": {
                    "type": "string",
                    "description": "delete: the owner's exact words asking to delete it, copied from their message.",
                },
            },
            "required": ["action"],
        }

    async def execute(self, action: str, **kwargs: Any) -> str:
        from flowly.profile_host_contract import ProfileHostError

        action = _text(action).lower()
        if action not in ACTIONS:
            return _refused(f"action is one of {', '.join(ACTIONS)}.")
        if action in _OWNER_ACTIONS and not owner_wrote_this_turn():
            return _refused(NOT_THE_OWNERS_TURN)
        try:
            return await getattr(self, f"_{action}")(**kwargs)
        except ValueError as exc:
            return _refused(str(exc))
        except ProfileHostError as exc:
            details = getattr(exc, "details", None)
            extra = {key: value for key, value in (details or {}).items() if key not in ("status", "error")}
            return _refused(exc.message, code=exc.code, **extra)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - the agent gets a sentence, the log the cause
            logger.exception("[workflow] {} failed", action)
            return _refused(HOST_UNREACHABLE, code="UNAVAILABLE")

    # ── reading ─────────────────────────────────────────────────────

    async def _list(self, **_: Any) -> str:
        found = await self._call("profiles.workflows.list", {})
        return _dumps({"status": "ok", "workflows": [_flow(view) for view in found.get("workflows", [])]})

    async def _read(self, workflow_id: str = "", **_: Any) -> str:
        found = await self._call("profiles.workflows.get", {"id": self._id(workflow_id)})
        view = found.get("workflow")
        notes = _owner_notes(view)
        return _dumps({"status": "ok", "workflow": _flow(view), **({"owner_notes": notes} if notes else {})})

    async def _runs(self, workflow_id: str = "", run_id: str = "", step: str = "", limit: Any = None,
                    **_: Any) -> str:
        run = _text(run_id)
        if run:
            node = _text(step)
            if node:
                found = await self._call("profiles.workflows.runs.step", {"runId": run, "nodeId": node})
                return _dumps({"status": "ok", "step": found.get("step")})
            found = await self._call("profiles.workflows.runs.get", {"runId": run})
            return _dumps({"status": "ok", "runs": [found.get("run")]})
        count = min(max(coerce_int(limit, default=DEFAULT_RUNS), 1), MAX_RUNS)
        found = await self._call("profiles.workflows.runs.list", {"id": self._id(workflow_id), "limit": count})
        return _dumps({"status": "ok", "runs": found.get("runs", [])})

    # ── on the owner's word ─────────────────────────────────────────

    async def _create(self, name: str = "", steps: Any = None, **_: Any) -> str:
        made = await self._call("profiles.workflows.create", {"name": _text(name), "steps": self._steps(steps)})
        return self._changed(made)

    async def _edit(self, workflow_id: str = "", base_revision: Any = None, ops: Any = None, name: Any = None,
                    **_: Any) -> str:
        from flowly.agent.delegation import current_turn

        base = coerce_int(base_revision, default=0)
        if base < 1:
            raise ValueError("base_revision must be the revision you read the flow at (read gives it).")
        flow = self._id(workflow_id)
        turn = current_turn()
        params: dict[str, Any] = {"id": flow, "baseRevision": base, "session": turn.session_key if turn else ""}
        edited = _TURN_EDITED.get()
        if edited is not None and flow not in edited:
            # What the owner asked for now starts here: they can come back to the flow as it was.
            params["keepPrevious"] = True
        if ops is not None:
            params["ops"] = _as_list(ops, "ops")
        if name is not None:
            params["name"] = _text(name)
        saved = await self._call("profiles.workflows.edit", params)
        if edited is not None:
            edited.add(flow)
        return self._changed(saved)

    async def _run(self, workflow_id: str = "", mode: Any = None, **_: Any) -> str:
        flow = self._id(workflow_id)
        params: dict[str, Any] = {"id": flow}
        if mode is not None:
            params["mode"] = _text(mode).lower()
        started = await self._call("profiles.workflows.run", params)
        shown = await self._call("profiles.workflows.get", {"id": flow})
        return _dumps({"status": "started", "workflow": _flow(shown.get("workflow")), "run": started.get("run")})

    async def _delete(self, workflow_id: str = "", confirmed_by_owner: Any = None, **_: Any) -> str:
        from flowly.agent.delegation import current_turn, owner_asked_recently

        flow = self._id(workflow_id)
        if not owner_asked_recently(_text(confirmed_by_owner) or None, current_turn()):
            return _dumps({"status": "ask_owner", "workflowId": flow, "note": ASK_OWNER})
        await self._call("profiles.workflows.delete", {"id": flow})
        return _dumps({"status": "deleted", "workflowId": flow})

    # ── a suggestion: built here, saved nowhere ─────────────────────

    async def _suggest(self, name: str = "", steps: Any = None, **_: Any) -> str:
        from flowly.workflows.edit import EditError, graph_from_steps
        from flowly.workflows.layout import place, points
        from flowly.workflows.models import GraphError, Workflow, graph_json, workflow_view

        title = _text(name)
        if not title:
            raise ValueError("A suggestion needs a name.")
        try:
            graph = graph_from_steps(self._steps(steps))
        except (EditError, GraphError) as exc:
            # The same answer create gets from the host for steps it cannot build.
            return _refused(exc.message, code="INVALID_FLOW", reason=exc.code)
        draft = Workflow(id="", name=title, state="draft", graph=graph, revision=0, created_at=0.0, updated_at=0.0)
        view = workflow_view(draft, places=place(graph), points=points(graph), problems=[], last_run=None)
        return _dumps({"status": "suggested", "name": title, "workflow": _flow(view), "graph": graph_json(graph)})

    # ── helpers ─────────────────────────────────────────────────────

    @staticmethod
    def _id(workflow_id: Any) -> str:
        flow = _text(workflow_id)
        if not flow:
            raise ValueError("workflow_id names the flow (list gives the ids).")
        return flow

    @staticmethod
    def _steps(steps: Any) -> list[Any]:
        if steps is None:
            raise ValueError("steps lists the flow's steps in the order they run.")
        return _as_list(steps, "steps")

    @staticmethod
    def _changed(answer: dict[str, Any]) -> str:
        view = answer.get("workflow") if isinstance(answer.get("workflow"), dict) else {}
        draft = view.get("state") == "draft"
        result: dict[str, Any] = {
            "status": "draft" if draft else "ok",
            "workflow": _flow(view),
            "problems": view.get("problems", []),
        }
        said = answer.get("next")
        if isinstance(said, str) and said:
            result["next"] = said
        elif draft:
            result["next"] = DRAFT_NEXT
        return _dumps(result)


# ── where the calls go ─────────────────────────────────────────────


def default_agent_tool(
    get_host: Callable[[], Any],
    *,
    config_path: Callable[[], Path] | None = None,
) -> WorkflowTool:
    """The main agent's tool: the host's ``WorkflowService`` in this process.

    ``get_host`` returns the agent's profile host (or None); the service is
    looked up on each call, since the gateway enables it after the agent is
    built. Offered while the host serves workflows and the switch in the
    host's config is on.
    """

    def config() -> Path:
        if config_path is not None:
            return config_path()
        from flowly.config.loader import get_config_path

        return get_config_path()

    def service() -> Any:
        host = get_host()
        return getattr(host, "workflows", None) if host is not None else None

    async def call(method: str, params: dict[str, Any]) -> dict[str, Any]:
        from flowly.profile_host_contract import ProfileHostError

        found = service()
        if found is None:
            raise ProfileHostError("UNAVAILABLE", NOT_SERVED, retryable=True)
        return await detached(found.dispatch, method, params, by="agent")

    return WorkflowTool(call, is_enabled=lambda: service() is not None and workflows_switch_on(config()))


def named_agent_tool(
    gateway: Any,
    *,
    config_path: Callable[[], Path] | None = None,
) -> WorkflowTool:
    """A named agent's tool: the host's service, over the host's own connection to this gateway.

    Offered while the switch in the host's config (the default home's) is on.
    """

    def config() -> Path:
        if config_path is not None:
            return config_path()
        from flowly.profile import default_home

        return default_home() / "config.json"

    return WorkflowTool(gateway.send_workflow_request, is_enabled=lambda: workflows_switch_on(config()))
