"""Save checks: whether a flow can run, and the ``{{ref.field}}`` references in it.

``check`` reads a parsed graph (``parse_graph`` already checked its shape and
limits) against what this host knows: its agents, whether each has code
sessions on and which folders they may use, which channels are connected,
whether Gmail and GitHub are, and the scheduler's prompt scan. It returns
problems, never raises. An ``error`` blocks turning the flow on
(``can_turn_on``); a ``warning`` is shown and allowed.

The config keys each kind is read with (the apps and the agent's tool write
these):

``when``
    At most one of ``schedule`` and ``event``; neither is a manual trigger.
    ``event`` is what ``models.event_of`` reads: a message, an e-mail, a web
    request or something on GitHub. ``schedule`` is ``{"kind": "cron", "expr",
    "tz"?}``, ``{"kind": "every", "everyMs"}`` (at least 60,000) or
    ``{"kind": "at", "at"}`` (milliseconds since the epoch, or ISO-8601 text);
    ``tz`` (an IANA zone) may go with any kind.
``agent``
    ``profile``, ``task``, ``answer`` (a list of ``{"name", "type",
    "optional"?, "options"?}``), ``retry`` (0 to 3).
``check``
    by a field: ``ref`` (an upstream step), ``field`` (one of its declared
    fields), ``is`` (the value that takes ``yes``); by an agent: ``profile``,
    ``question``. Both may carry ``retry``.
``ask``
    ``question``, ``choices`` (at most four, each ``{"id", "label"?}`` or a
    bare id; approve / reject when left out).
``send``
    ``target`` (``{"kind": "devices"}``, ``{"kind": "channel", "profile",
    "channel", "to"}`` or ``{"kind": "email", "to", "subject"?}``, each with an
    optional ``label``), ``text``. An e-mail's ``subject`` and a channel's ``to``
    may hold references.
``code``
    ``profile``, ``engine`` (``claude_code`` | ``codex``), ``folder``,
    ``task``, ``permission`` (``auto`` | ``ask``), optional ``model``,
    ``effort``, ``retry``.
``file``
    ``profile``, ``action`` (``read`` | ``write`` | ``append``), ``path`` (a
    full path, fixed text with no references), ``text`` (write and append
    only; may hold references), ``retry``.
``image``
    ``profile``, ``prompt``, optional ``size`` (one of ``IMAGE_SIZES``),
    ``count`` (1 to 4), ``from`` (an earlier picture or file step whose
    pictures it changes), ``model`` (an endpoint id), ``retry``.
``video``
    ``profile``, ``prompt``, optional ``from`` (an earlier picture or file
    step whose first picture it animates), ``model``, ``retry``.

A reference ``{{x}}`` or ``{{x.f}}`` in step N is good only when x lies on
every path from any ``when`` to N (x dominates N), and ``f`` is a field x
declares. For a step no trigger reaches, x must at least come before it. An
event start that leads to N, but not on every path, is allowed with a warning:
its value is there when that start fired, and the step fails when another did.
"""

from __future__ import annotations

import datetime as _dt
import math
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

from flowly.code_sessions import ENGINES, PERMISSIONS, settings_error
from flowly.cron.timezone import schedule_timezone
from flowly.workflows.file_rules import FILE_ACTIONS, clean_path
from flowly.workflows.media import GIVES_PICTURES, MediaReady, media_config
from flowly.workflows.models import (
    CHECK_JOINS,
    CHECK_OPS,
    CHECK_OPS_BY_TYPE,
    FIELD_NAME_PATTERN,
    ID_PATTERN,
    KINDS,
    MAX_ASK_CHOICES,
    MAX_CHECK_VALUES,
    MAX_MEDIA_PROMPT_CHARS,
    MAX_TASK_BYTES,
    SCHEDULE_KINDS,
    AnswerField,
    Graph,
    GraphError,
    Node,
    address_fields,
    answer_fields,
    ask_choices,
    check_values,
    event_of,
    is_check_by_field,
    parse_answer_field,
    ports_of,
)
from flowly.workflows.refs import refs_in
from flowly.workflows.runners.base import StepFailed
from flowly.workflows.runners.send import send_target

ERROR_CODES: tuple[str, ...] = (
    "KIND_UNKNOWN",
    "NO_TRIGGER",
    "CYCLE",
    "REF_UNKNOWN",
    "REF_NOT_UPSTREAM",
    "FIELD_UNKNOWN",
    "AGENT_MISSING",
    "TASK_EMPTY",
    "TASK_TOO_LONG",
    "TASK_UNSAFE",
    "FOLDER_REFUSED",
    "CODE_OFF",
    "CODE_SETTINGS_INVALID",
    "PORT_UNKNOWN",
    "TRIGGER_HAS_INPUT",
    "SCHEDULE_INVALID",
    "TRIGGER_INVALID",
    "ANSWER_INVALID",
    "CHECK_INVALID",
    "CHOICES_INVALID",
    "SEND_TARGET_INVALID",
    "RETRY_INVALID",
    "FILE_PATH_INVALID",
    "FILE_NOT_ALLOWED",
    "FILE_ACTION_INVALID",
    "MEDIA_SETTINGS_INVALID",
    "MEDIA_FROM_INVALID",
    "VIDEO_MODEL_MISSING",
    "EDIT_MODEL_MISSING",
)
WARNING_CODES: tuple[str, ...] = (
    "CHANNEL_NOT_CONNECTED",
    "EMAIL_NOT_CONNECTED",
    "GITHUB_NOT_CONNECTED",
    "CODE_ASKS",
    "EVENT_REACHES_CODE",
    "TRIGGER_VALUE_MAY_BE_MISSING",
    "UNREACHABLE",
    "MEDIA_NOT_READY",
    "DEVICES_NO_PHONE",
    "SCHEDULE_PAST",
    "MESSAGE_FROM_ANYONE",
)

MIN_EVERY_MS = 60_000
MAX_RETRIES = 3

# Which texts of each kind are read for references (in this order).
_TEXT_KEYS: dict[str, tuple[str, ...]] = {
    "agent": ("task",),
    "check": ("question",),
    "ask": ("question",),
    "send": ("text",),
    "code": ("task",),
    "file": ("text",),
    "image": ("prompt",),
    "video": ("prompt",),
}
_ROOT = ""  # the virtual start before every trigger; no node id is empty


@dataclass(frozen=True)
class Problem:
    level: str  # "error" | "warning"
    node_id: str  # "" for the flow as a whole
    code: str
    message: str


def _connected() -> bool:
    return True


def _protected_only(_profile: str, path: str, action: str) -> str:
    """Without the host's view of each agent, at least the protected places are refused."""
    from pathlib import Path

    from flowly.workflows.file_rules import protected

    if protected(Path(path).resolve(strict=False)):
        return "it is a protected place (keys, passwords or credentials), which no flow may read or change."
    return ""
def _media_unknown(_profile: str) -> MediaReady:
    return MediaReady()


@dataclass(frozen=True)
class CheckEnv:
    profiles: frozenset[str]
    code_ready: Callable[[str], str]  # profile -> "" or why not
    folder_allowed: Callable[[str, str], str]  # (profile, folder) -> "" or why not
    channel_connected: Callable[[str, str], bool]
    scan: Callable[[str], str]  # "" or the threat name (flowly.cron.guard)
    email_connected: Callable[[], bool] = _connected  # the main agent's Gmail
    github_connected: Callable[[], bool] = _connected
    # (profile, path, action) -> "" or why that agent's file step may not touch it
    file_allowed: Callable[[str, str, str], str] = _protected_only
    # What the host knows of an agent's media settings; unknown says nothing.
    media_ready: Callable[[str], MediaReady] = _media_unknown
    # Whether any phone gets this computer's notifications ("my devices").
    phone_ready: Callable[[], bool] = _connected


def can_turn_on(problems: list[Problem]) -> bool:
    """True when no problem is an error."""
    return not any(problem.level == "error" for problem in problems)


def problems_json(problems: Iterable[Problem]) -> list[dict[str, str]]:
    """The wire form: ``{level, nodeId, code, message}``."""
    return [
        {"level": p.level, "nodeId": p.node_id, "code": p.code, "message": p.message}
        for p in problems
    ]


# ── small helpers ───────────────────────────────────────────────────


def _label(node: Node) -> str:
    """How a message names a step: its name when it has one, else its ref."""
    name = node.name.strip()
    return f'"{name}"' if name else f'"{node.ref}"'


def _error(node: Node | None, code: str, message: str) -> Problem:
    return Problem("error", node.id if node is not None else "", code, message)


def _warning(node: Node, code: str, message: str) -> Problem:
    return Problem("warning", node.id, code, message)


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


# ── the graph's shape ───────────────────────────────────────────────


def _neighbours(graph: Graph) -> tuple[dict[str, list[str]], dict[str, list[str]]]:
    succs: dict[str, list[str]] = {item.id: [] for item in graph.nodes}
    preds: dict[str, list[str]] = {item.id: [] for item in graph.nodes}
    for item in graph.edges:
        if item.source not in succs or item.target not in succs:
            continue
        if item.target not in succs[item.source]:
            succs[item.source].append(item.target)
            preds[item.target].append(item.source)
    return succs, preds


def _loops(graph: Graph, succs: dict[str, list[str]]) -> list[list[str]]:
    """Every loop as the node ids of one strongly connected component (Tarjan's)."""
    index: dict[str, int] = {}
    low: dict[str, int] = {}
    stack: list[str] = []
    on_stack: set[str] = set()
    components: list[list[str]] = []
    counter = 0

    for root in (item.id for item in graph.nodes):
        if root in index:
            continue
        index[root] = low[root] = counter
        counter += 1
        stack.append(root)
        on_stack.add(root)
        work = [(root, iter(succs[root]))]
        while work:
            current, children = work[-1]
            descended = False
            for child in children:
                if child not in index:
                    index[child] = low[child] = counter
                    counter += 1
                    stack.append(child)
                    on_stack.add(child)
                    work.append((child, iter(succs[child])))
                    descended = True
                    break
                if child in on_stack:
                    low[current] = min(low[current], index[child])
            if descended:
                continue
            work.pop()
            if work:
                parent = work[-1][0]
                low[parent] = min(low[parent], low[current])
            if low[current] == index[current]:
                component: list[str] = []
                while True:
                    member = stack.pop()
                    on_stack.discard(member)
                    component.append(member)
                    if member == current:
                        break
                if len(component) > 1 or current in succs[current]:
                    components.append(component)
    return components


def _reachable(starts: Iterable[str], step: dict[str, list[str]]) -> set[str]:
    seen: set[str] = set()
    todo = list(starts)
    while todo:
        current = todo.pop()
        if current in seen:
            continue
        seen.add(current)
        todo.extend(step[current])
    return seen


def _dominators(
    triggers: list[str], reached: set[str], preds: dict[str, list[str]], order: list[str]
) -> dict[str, frozenset[str]]:
    """For each reached node, the nodes on every path from any trigger to it (itself left out).

    The classic iterative data-flow form over a virtual root that leads to
    every trigger; it holds with loops too, which the save checks report
    separately.
    """
    trigger_set = set(triggers)
    everything = frozenset(reached) | {_ROOT}
    dom: dict[str, frozenset[str]] = {_ROOT: frozenset({_ROOT})}
    for item in reached:
        dom[item] = everything
    changed = True
    while changed:
        changed = False
        for item in order:
            sources = [p for p in preds[item] if p in reached]
            if item in trigger_set:
                sources.append(_ROOT)
            common: frozenset[str] | None = None
            for source in sources:
                common = dom[source] if common is None else common & dom[source]
            updated = (common or frozenset()) | {item}
            if updated != dom[item]:
                dom[item] = updated
                changed = True
    return {item: dom[item] - {item, _ROOT} for item in reached}


def _event_starts(graph: Graph) -> dict[str, frozenset[str]]:
    """For each node, the event starts that can lead to it, on any path."""
    succs, _preds = _neighbours(graph)
    found: dict[str, set[str]] = {item.id: set() for item in graph.nodes}
    for item in graph.nodes:
        if item.kind == "when" and item.config.get("event") is not None:
            for reached in _reachable(succs[item.id], succs):
                found[reached].add(item.id)
    return {node_id: frozenset(starts) for node_id, starts in found.items()}


def _with_forks(graph: Graph, on_every_path: dict[str, frozenset[str]]) -> dict[str, frozenset[str]]:
    """The steps that always ran before each one: those on every path to it, and what runs beside them.

    A step's way out starts everything wired to it, and a join waits for all
    of it (``walk``). So where one step leads to two others that meet again,
    both are done at the meeting, though each path passes only one of them.
    A way out counts as taken when the step has no other, or when every path
    goes through the step and only that way leads here. A ``send`` is not
    added: its owner may choose not to send, and it is skipped then. Nor is a
    ``when`` something is wired to by mistake: nothing but its event fires it.
    """
    succs, preds = _neighbours(graph)
    leaving: dict[str, list[tuple[str, str]]] = {item.id: [] for item in graph.nodes}
    for wire in graph.edges:
        if wire.source in leaving and wire.target in succs:
            leaving[wire.source].append((wire.port, wire.target))
    kinds = {item.id: item for item in graph.nodes}
    found: dict[str, frozenset[str]] = {}
    for node_id, passed in on_every_path.items():
        earlier = _reachable(preds[node_id], preds)
        sure = set(passed)
        work = list(passed)
        while work:
            source = work.pop()
            here = [(port, target) for port, target in leaving[source] if target == node_id or target in earlier]
            ways = {port for port, _target in here}
            if len(ways) != 1 or (len(ports_of(kinds[source])) > 1 and source not in passed):
                continue
            for _port, target in here:
                if target == node_id or target in sure or kinds[target].kind in ("send", "when"):
                    continue
                sure.add(target)
                work.append(target)
        found[node_id] = frozenset(sure)
    return found


def _upstream_sets(graph: Graph) -> tuple[dict[str, frozenset[str]], set[str]]:
    """What counts as upstream of each node, and the nodes a trigger reaches."""
    succs, preds = _neighbours(graph)
    triggers = [item.id for item in graph.nodes if item.kind == "when"]
    reached = _reachable(triggers, succs)
    order = [item.id for item in graph.nodes if item.id in reached]
    upstream = _with_forks(graph, _dominators(triggers, reached, preds, order))
    for item in graph.nodes:
        if item.id not in reached:
            # No trigger reaches it: anything that comes before it at all.
            upstream[item.id] = frozenset(_reachable(preds[item.id], preds) - {item.id})
    return upstream, reached


# ── references ──────────────────────────────────────────────────────


def _field_names(fields: tuple[AnswerField, ...]) -> str:
    return ", ".join(f.name for f in fields)


def _reference_problems(
    graph: Graph,
    node: Node,
    references: list[tuple[str, str]],
    upstream: frozenset[str],
    events: frozenset[str],
) -> list[Problem]:
    problems: list[Problem] = []
    seen: set[tuple[str, str]] = set()
    for ref, field in references:
        if (ref, field) in seen:
            continue
        seen.add((ref, field))
        written = "{{" + ref + (f".{field}" if field else "") + "}}"
        source = graph.by_ref(ref)
        if source is None:
            problems.append(_error(
                node, "REF_UNKNOWN",
                f'Step {_label(node)} uses "{written}", but no step in this flow is called '
                f'"{ref}". Use the name of a step that comes before it.',
            ))
            continue
        if source.id not in upstream and source.id in events:
            problems.append(_warning(
                node, "TRIGGER_VALUE_MAY_BE_MISSING",
                f'Step {_label(node)} uses "{written}", which is there only when {_label(source)} '
                "starts the flow. When it starts another way, this step fails. Give each start its "
                "own step, or leave this out.",
            ))
        elif source.id == node.id or source.id not in upstream:
            problems.append(_error(
                node, "REF_NOT_UPSTREAM",
                f'Step {_label(node)} uses "{written}", but step {_label(source)} does not run '
                "before it on every path. Use a step that always comes before it, or move this "
                "step after that one.",
            ))
            continue
        if field:
            fields = answer_fields(source)
            if field not in {f.name for f in fields}:
                listed = (
                    f"Its fields are: {_field_names(fields)}."
                    if fields
                    else f'It returns no fields; use "{{{{{ref}}}}}" for its text.'
                )
                problems.append(_error(
                    node, "FIELD_UNKNOWN",
                    f'Step {_label(node)} uses "{written}", but step {_label(source)} returns '
                    f'no field "{field}". {listed}',
                ))
    return problems


# ── texts ───────────────────────────────────────────────────────────


def _text_problems(node: Node, key: str, env: CheckEnv, *, required: bool, scan: bool) -> list[Problem]:
    value = node.config.get(key)
    if _blank(value):
        if required:
            return [_error(node, "TASK_EMPTY", f"Step {_label(node)} needs a {key}; write it.")]
        return []
    if not isinstance(value, str):
        return [_error(node, "TASK_EMPTY", f"The {key} of step {_label(node)} must be text.")]
    if len(value.encode("utf-8")) > MAX_TASK_BYTES:
        return [_error(
            node, "TASK_TOO_LONG",
            f"The {key} of step {_label(node)} is longer than {MAX_TASK_BYTES // 1024} KiB; "
            "shorten it.",
        )]
    if scan:
        threat = env.scan(value)
        if threat:
            return [_error(
                node, "TASK_UNSAFE",
                f"The {key} of step {_label(node)} reads like an attempt to steer the agent "
                f"({threat}). Rewrite it in plain words.",
            )]
    return []


def _profile_problems(node: Node, profile: Any, env: CheckEnv) -> tuple[list[Problem], bool]:
    """Problems with the step's agent, and whether it is one this host has."""
    if _blank(profile):
        return [_error(node, "AGENT_MISSING", f"Choose the agent that runs step {_label(node)}.")], False
    if not isinstance(profile, str) or profile not in env.profiles:
        return [_error(
            node, "AGENT_MISSING",
            f'Step {_label(node)} names an agent that no longer exists ("{profile}"). '
            "Choose another agent.",
        )], False
    return [], True


# ── each kind ───────────────────────────────────────────────────────


def _schedule_error(schedule: Any) -> str:
    """Why a ``when`` node's schedule cannot be used, or ``""``."""
    if not isinstance(schedule, dict):
        return "its schedule must be an object with a kind (cron, every or at)"
    kind = schedule.get("kind")
    if kind not in SCHEDULE_KINDS:
        return "its schedule kind must be cron, every or at"
    tz = schedule.get("tz")
    if tz is not None:
        if not isinstance(tz, str) or not tz.strip():
            return "its time zone must be a name such as Europe/Istanbul"
        try:
            schedule_timezone(tz)
        except ValueError:
            return f'"{tz}" is not a time zone this computer knows'
    if kind == "cron":
        expr = schedule.get("expr")
        if not isinstance(expr, str) or not expr.strip():
            return "a cron schedule needs an expression such as 0 9 * * *"
        try:
            from croniter import croniter

            croniter(expr, _dt.datetime.now()).get_next(_dt.datetime)
        except Exception:
            return f'"{expr}" is not a cron expression the scheduler can run'
        return ""
    if kind == "every":
        every = schedule.get("everyMs")
        if not _is_number(every) or every < MIN_EVERY_MS:
            return "a repeating schedule needs everyMs of at least 60000 (one minute)"
        return ""
    at = schedule.get("at")
    if _is_number(at):
        return "" if at > 0 else "a one-time schedule needs a time after 1970"
    if isinstance(at, str) and at.strip():
        try:
            _dt.datetime.fromisoformat(at.strip())
        except ValueError:
            return f'"{at}" is not a date and time such as 2027-01-05T09:00:00+03:00'
        return ""
    return "a one-time schedule needs its time in at"


def _event_problems(node: Node, env: CheckEnv) -> list[Problem]:
    try:
        event = event_of(node)
    except GraphError as refused:
        return [_error(node, "TRIGGER_INVALID", f"Step {_label(node)}: {refused.message}")]
    if event is None:
        return []
    if event["kind"] == "message":
        problems, known = _profile_problems(node, event["profile"], env)
        if known and not env.channel_connected(event["profile"], event["channel"]):
            problems.append(_warning(
                node, "CHANNEL_NOT_CONNECTED",
                f'Step {_label(node)} waits for messages in {event["channel"]}, which agent '
                f'"{event["profile"]}" has not connected. Until it does, nothing starts this flow '
                "from there.",
            ))
        if not any(isinstance(event.get(key), str) and event[key].strip() for key in ("from", "chat")):
            problems.append(_warning(
                node, "MESSAGE_FROM_ANYONE",
                f"Step {_label(node)} starts this flow for everyone your agent answers in "
                f"{event['channel']}. If what it does is only for you, name yourself in From whom.",
            ))
        return problems
    if event["kind"] == "email" and not env.email_connected():
        return [_warning(
            node, "EMAIL_NOT_CONNECTED",
            f"Step {_label(node)} waits for new e-mail, but Gmail is not connected. Connect it, or "
            "no e-mail starts this flow.",
        )]
    if event["kind"] == "github" and not env.github_connected():
        return [_warning(
            node, "GITHUB_NOT_CONNECTED",
            f"Step {_label(node)} watches GitHub, but GitHub is not connected. Add a GitHub token, or "
            "nothing there starts this flow.",
        )]
    return []


def _past_problems(node: Node, schedule: dict[str, Any]) -> list[Problem]:
    """A one-time start whose time is over: turned on, the flow would wait for nothing."""
    if schedule.get("kind") != "at":
        return []
    at = schedule["at"]
    if isinstance(at, str):
        moment = _dt.datetime.fromisoformat(at.strip())
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=schedule_timezone(schedule.get("tz")))
        at = moment.timestamp() * 1000
    if at > time.time() * 1000:
        return []
    return [_warning(
        node, "SCHEDULE_PAST",
        f"The time of {_label(node)} has passed, so it starts nothing any more. Choose a later time to run it again.",
    )]


def _when_problems(node: Node, env: CheckEnv) -> list[Problem]:
    if node.config.get("event") is not None:
        return _event_problems(node, env)
    if "schedule" not in node.config or node.config["schedule"] is None:
        return []
    why = _schedule_error(node.config["schedule"])
    if not why:
        return _past_problems(node, node.config["schedule"])
    return [_error(node, "SCHEDULE_INVALID",
                   f"The trigger {_label(node)} cannot be scheduled: {why}.")]


def _answer_problems(node: Node) -> list[Problem]:
    raw = node.config.get("answer")
    if raw is None:
        return []
    if not isinstance(raw, list):
        return [_error(
            node, "ANSWER_INVALID",
            f"The answer of step {_label(node)} must be a list of fields, each with a name "
            "and a type.",
        )]
    kept = answer_fields(node)
    if len(kept) == len(raw):
        return []
    names: set[str] = set()
    for entry in raw:
        parsed = parse_answer_field(entry)
        shown = entry.get("name") if isinstance(entry, dict) else entry
        if parsed is None:
            return [_error(
                node, "ANSWER_INVALID",
                f'Step {_label(node)} declares a field it cannot use ("{shown}"). Each field '
                "needs a name of letters, digits or '_', a type of text, number, yes_no, list "
                "or choice, and options for a choice.",
            )]
        if parsed.name in names:
            return [_error(
                node, "ANSWER_INVALID",
                f'Step {_label(node)} declares the field "{parsed.name}" twice; keep one.',
            )]
        names.add(parsed.name)
    return [_error(
        node, "ANSWER_INVALID",
        f"Step {_label(node)} declares more fields than a step may return ({len(kept)}).",
    )]


def _retry_problems(node: Node) -> list[Problem]:
    value = node.config.get("retry")
    if value is None:
        return []
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= MAX_RETRIES:
        return [_error(
            node, "RETRY_INVALID",
            f"Step {_label(node)} may be tried again 0 to {MAX_RETRIES} times; set retry to a "
            "whole number in that range.",
        )]
    return []


def _is_matches(field: AnswerField, value: Any) -> str:
    """Why ``is`` cannot be compared with ``field``, or ``""``."""
    if field.type == "yes_no":
        return "" if isinstance(value, bool) else "a yes / no field is compared with true or false"
    if field.type == "number":
        return "" if _is_number(value) else "a number field is compared with a number"
    if field.type == "choice":
        if isinstance(value, str) and value in field.options:
            return ""
        return f"a choice field is compared with one of: {', '.join(field.options)}"
    return "" if isinstance(value, str) else "a text or list field is compared with a text"


def _shown(value: Any) -> str:
    text = repr(value) if not isinstance(value, str) else f'"{value}"'
    return text if len(text) <= 60 else text[:59] + "…"


def _value_problems(
    graph: Graph, node: Node, entry: Any, number: int,
    upstream: frozenset[str], events: frozenset[str],
) -> list[Problem]:
    """What is wrong with one value a check compares; ``number`` 1 is the check's own."""
    which = "" if number == 1 else f" (value {number})"
    if not isinstance(entry, dict):
        return [_error(
            node, "CHECK_INVALID",
            f"Step {_label(node)}{which} must name a step, its value and what it is compared "
            "with: {ref, field, op, is}.",
        )]
    field = entry.get("field")
    field = field.strip() if isinstance(field, str) else ""
    ref = entry.get("ref")
    if not FIELD_NAME_PATTERN.match(field) or _blank(ref) or not isinstance(ref, str):
        if "." in field:
            head, _, tail = field.partition(".")
            hint = f' Set ref to "{head}" and field to "{tail}".'
        else:
            hint = ' Set ref to the step and field to one of its fields.'
        return [_error(
            node, "CHECK_INVALID",
            f"Step {_label(node)}{which} reads a field, so it needs the step (ref) and the field "
            f"apart.{hint}",
        )]
    ref = ref.strip()
    op = entry.get("op")
    op = "=" if op is None else op
    value = entry.get("is")
    problems: list[Problem] = []
    if op not in CHECK_OPS:
        problems.append(_error(
            node, "CHECK_INVALID",
            f"Step {_label(node)}{which} compares with {_shown(op)}; use one of "
            f"{', '.join(CHECK_OPS)}.",
        ))
    elif value is None:
        problems.append(_error(
            node, "CHECK_INVALID",
            f'Step {_label(node)}{which} needs the value "{ref}.{field}" is compared with (is).',
        ))
    elif not isinstance(value, (str, bool)) and not _is_number(value):
        problems.append(_error(
            node, "CHECK_INVALID",
            f"The value step {_label(node)}{which} compares with must be a text, a number or "
            "true / false.",
        ))
    found = _reference_problems(graph, node, [(ref, field)], upstream, events)
    problems += found
    source = graph.by_ref(ref)
    if not can_turn_on(problems) or source is None:
        return problems
    declared = {f.name: f for f in answer_fields(source)}
    why = _compare_matches(declared[field], op, value)
    if why:
        problems.append(_error(
            node, "CHECK_INVALID",
            f'Step {_label(node)}{which} cannot compare "{ref}.{field}" with {value!r}: {why}.',
        ))
    return problems


def _compare_matches(field: AnswerField, op: str, value: Any) -> str:
    """Why ``field`` cannot be compared as ``op`` with ``value``, or ``""``."""
    allowed = CHECK_OPS_BY_TYPE.get(field.type, CHECK_OPS)
    if op not in allowed:
        return f"a {_TYPE_WORDS.get(field.type, field.type)} field is compared with {', '.join(allowed)}"
    if op == "contains":
        return "" if isinstance(value, str) and value.strip() else "contains looks for a text, so say one"
    if op in (">", ">=", "<", "<="):
        return "" if _is_number(value) else f"{op} compares with a number"
    return _is_matches(field, value)


_TYPE_WORDS = {"yes_no": "yes / no", "number": "number", "choice": "choice", "text": "text", "list": "list"}


def _check_problems(
    graph: Graph, node: Node, env: CheckEnv, upstream: frozenset[str], events: frozenset[str]
) -> list[Problem]:
    config = node.config
    problems: list[Problem] = []
    if is_check_by_field(node):
        problems += _text_problems(node, "question", env, required=False, scan=True)
        also = config.get("also")
        join = config.get("join")
        if also is not None and not isinstance(also, list):
            problems.append(_error(
                node, "CHECK_INVALID",
                f"Step {_label(node)} lists its other values in also, as a list of "
                "{ref, field, op, is}.",
            ))
            also = []
        if join is not None and join not in CHECK_JOINS:
            problems.append(_error(
                node, "CHECK_INVALID",
                f'Step {_label(node)} joins its values with and or or, not {_shown(join)}.',
            ))
        values = check_values(node)
        if len(values) > MAX_CHECK_VALUES:
            problems.append(_error(
                node, "CHECK_INVALID",
                f"Step {_label(node)} compares {len(values)} values; one check compares at most "
                f"{MAX_CHECK_VALUES}.",
            ))
            values = values[:MAX_CHECK_VALUES]
        for number, entry in enumerate(values, start=1):
            problems += _value_problems(graph, node, entry, number, upstream, events)
        return problems

    by_agent = config.get("profile") is not None or config.get("question") is not None
    if not by_agent:
        return [_error(
            node, "CHECK_INVALID",
            f"Step {_label(node)} must be judged by an agent (choose the agent and write the "
            "question) or read a field of an earlier step (ref, field and is).",
        )]
    found, _known = _profile_problems(node, config.get("profile"), env)
    problems += found
    problems += _text_problems(node, "question", env, required=True, scan=True)
    return problems


def _ask_problems(node: Node, env: CheckEnv) -> list[Problem]:
    problems = _text_problems(node, "question", env, required=True, scan=True)
    raw = node.config.get("choices")
    if raw is None:
        return problems
    usable = isinstance(raw, list) and len(raw) <= MAX_ASK_CHOICES
    if usable and raw:
        choices = ask_choices(node)
        usable = (
            len(choices) == len(raw)
            and all(
                isinstance(entry, str)
                or (
                    isinstance(entry, dict)
                    and isinstance(entry.get("id"), str)
                    and (entry.get("label") is None or isinstance(entry.get("label"), str))
                )
                for entry in raw
            )
            and all(ID_PATTERN.match(choice["id"]) for choice in choices)
        )
    if not usable:
        problems.append(_error(
            node, "CHOICES_INVALID",
            f"Step {_label(node)} offers choices it cannot use. Give 1 to {MAX_ASK_CHOICES} "
            "choices, each with its own id (letters, digits, '-' or '_', at most 64 "
            "characters; longer words go in its label), or leave them out for approve / reject.",
        ))
    return problems


def _send_problems(graph: Graph, node: Node, env: CheckEnv) -> list[Problem]:
    problems: list[Problem] = []
    try:
        target = send_target(node.config.get("target"))
    except StepFailed as failed:
        problems.append(_error(node, "SEND_TARGET_INVALID", f"Step {_label(node)}: {failed.reason}"))
        target = None
    if target is not None and target["kind"] == "channel":
        found, known = _profile_problems(node, target["profile"], env)
        problems += found
        if any(source is not None and (source.kind != "when" or not name)
               for source, name in ((graph.by_ref(ref), name) for ref, name in refs_in(target["to"]))):
            problems.append(_error(
                node, "SEND_TARGET_INVALID",
                f"Step {_label(node)}: only a value of what started the flow, such as {{{{start.chat_id}}}}, may "
                "say who gets the message. What a step writes may not.",
            ))
        if known and not env.channel_connected(target["profile"], target["channel"]):
            problems.append(_warning(
                node, "CHANNEL_NOT_CONNECTED",
                f'Step {_label(node)} sends through {target["channel"]}, which agent '
                f'"{target["profile"]}" has not connected. Connect it before the flow runs.',
            ))
    if target is not None and target["kind"] == "email":
        for ref, field in refs_in(target["to"]):
            source = graph.by_ref(ref)
            if source is None or (source.kind == "when" and field not in {item.name for item in answer_fields(source)}):
                continue  # said by the reference checks
            if field not in address_fields(source):
                offered = ", ".join(f"{{{{{ref}.{name}}}}}" for name in address_fields(source))
                problems.append(_error(
                    node, "SEND_TARGET_INVALID",
                    f"Step {_label(node)}: only an address that started the flow, from a form or a mail, may say who "
                    "gets an e-mail. What a step writes may not." + (f" Use one of: {offered}." if offered else ""),
                ))
    if target is not None and target["kind"] == "devices" and not env.phone_ready():
        problems.append(_warning(
            node, "DEVICES_NO_PHONE",
            f"Step {_label(node)} sends to your devices, but no phone gets Flowly's notifications yet. "
            "Sign in to Flowly on your phone, or send it to a channel.",
        ))
    if target is not None and target["kind"] == "email" and not env.email_connected():
        problems.append(_warning(
            node, "EMAIL_NOT_CONNECTED",
            f"Step {_label(node)} sends an e-mail, but Gmail is not connected. Connect it before the "
            "flow runs.",
        ))
    problems += _text_problems(node, "text", env, required=False, scan=False)
    return problems


def _code_problems(
    graph: Graph, node: Node, env: CheckEnv, events: frozenset[str], *, scheduled: bool
) -> list[Problem]:
    config = node.config
    problems, known = _profile_problems(node, config.get("profile"), env)
    profile = config.get("profile")
    if known:
        why = env.code_ready(profile)
        if why:
            problems.append(_error(
                node, "CODE_OFF",
                f'Step {_label(node)} needs code sessions on for agent "{profile}": {why}',
            ))
    engine = config.get("engine")
    permission = config.get("permission")
    if not isinstance(engine, str) or engine not in ENGINES:
        problems.append(_error(
            node, "CODE_SETTINGS_INVALID",
            f"Step {_label(node)} needs an engine: claude_code or codex.",
        ))
    elif not isinstance(permission, str) or permission not in PERMISSIONS:
        problems.append(_error(
            node, "CODE_SETTINGS_INVALID",
            f"Step {_label(node)} needs a permission setting: auto (the engine decides) or ask "
            "(it waits for you).",
        ))
    else:
        model = config.get("model") or ""
        effort = config.get("effort") or ""
        why = (
            settings_error(engine, model=model, effort=effort, permission=permission)
            if isinstance(model, str) and isinstance(effort, str)
            else "model and effort must be text."
        )
        if why:
            problems.append(_error(
                node, "CODE_SETTINGS_INVALID",
                f"Step {_label(node)} has code session settings that cannot be used: {why}",
            ))
    folder = config.get("folder")
    if _blank(folder) or not isinstance(folder, str):
        problems.append(_error(
            node, "FOLDER_REFUSED", f"Choose the folder step {_label(node)} works in.",
        ))
    elif known:
        why = env.folder_allowed(profile, folder)
        if why:
            problems.append(_error(
                node, "FOLDER_REFUSED",
                f'Step {_label(node)} cannot work in "{folder}": {why}',
            ))
    problems += _text_problems(node, "task", env, required=True, scan=True)
    if scheduled and permission == "ask":
        problems.append(_warning(
            node, "CODE_ASKS",
            f"Step {_label(node)} waits for your approval while it codes, and this flow runs on "
            "a schedule when nobody may be watching. Set its permission to auto, or run the "
            "flow by hand.",
        ))
    if events and permission != "ask":
        starts = ", ".join(_label(item) for item in graph.nodes if item.id in events)
        problems.append(_warning(
            node, "EVENT_REACHES_CODE",
            f"What someone else wrote can reach step {_label(node)} through {starts}, and it may "
            "change files without asking you. Set its permission to ask, or make sure you trust whoever can "
            "start this flow.",
        ))
    return problems


_FILE_VERBS = {"read": "read", "write": "write to", "append": "add to"}


def _file_problems(node: Node, env: CheckEnv) -> list[Problem]:
    config = node.config
    problems, known = _profile_problems(node, config.get("profile"), env)
    action = config.get("action")
    if action not in FILE_ACTIONS:
        problems.append(_error(
            node, "FILE_ACTION_INVALID",
            f"Step {_label(node)} needs an action: read, write or append.",
        ))
    path, why = clean_path(config.get("path"))
    if why:
        problems.append(_error(node, "FILE_PATH_INVALID", f"Step {_label(node)}: {why}"))
    elif known and action in FILE_ACTIONS:
        why = env.file_allowed(config["profile"], path, action)
        if why:
            problems.append(_error(
                node, "FILE_NOT_ALLOWED",
                f'Step {_label(node)} cannot {_FILE_VERBS[action]} "{path}": {why}',
            ))
    if action in ("write", "append"):
        problems += _text_problems(node, "text", env, required=False, scan=True)
    return problems


def _from_problems(graph: Graph, node: Node, source: str, upstream: frozenset[str]) -> list[Problem]:
    """Whether ``from`` names a step that runs before this one on every path and gives pictures."""
    found = graph.by_ref(source)
    if found is None:
        return [_error(
            node, "REF_UNKNOWN",
            f'Step {_label(node)} takes its pictures from "{source}", but no step in this flow is called '
            "that. Name a picture or file step that comes before it.",
        )]
    if found.id == node.id or found.id not in upstream:
        return [_error(
            node, "REF_NOT_UPSTREAM",
            f"Step {_label(node)} takes its pictures from step {_label(found)}, which does not run before "
            "it on every path. Move this step after that one.",
        )]
    if found.kind not in GIVES_PICTURES or (found.kind == "file" and found.config.get("action") != "read"):
        return [_error(
            node, "MEDIA_FROM_INVALID",
            f"Step {_label(node)} takes its pictures from step {_label(found)}, which gives none. Name a "
            "picture step, or a file step that reads a picture.",
        )]
    return []


def _media_problems(graph: Graph, node: Node, env: CheckEnv, upstream: frozenset[str]) -> list[Problem]:
    config = node.config
    problems, known = _profile_problems(node, config.get("profile"), env)
    texts = _text_problems(node, "prompt", env, required=True, scan=True)
    prompt = config.get("prompt")
    if not texts and isinstance(prompt, str) and len(prompt) > MAX_MEDIA_PROMPT_CHARS:
        texts.append(_error(
            node, "TASK_TOO_LONG",
            f"The prompt of step {_label(node)} is {len(prompt):,} characters; a model takes at most "
            f"{MAX_MEDIA_PROMPT_CHARS}. Shorten it.",
        ))
    problems += texts
    try:
        settings = media_config(node)
    except GraphError as refused:
        problems.append(_error(node, refused.code, f"Step {_label(node)}: {refused.message}"))
        return problems
    if settings["from"]:
        problems += _from_problems(graph, node, settings["from"], upstream)
    ready = env.media_ready(config["profile"]) if known else MediaReady()
    if not ready.known:
        return problems
    if ready.why:
        problems.append(_warning(
            node, "MEDIA_NOT_READY",
            f'Step {_label(node)} makes media with agent "{config["profile"]}": {ready.why}',
        ))
    if settings["model"]:
        return problems
    if node.kind == "video":
        animates = bool(settings["from"])
        if not (ready.image_to_video if animates else ready.text_to_video):
            which = "image-to-video" if animates else "text-to-video"
            problems.append(_error(
                node, "VIDEO_MODEL_MISSING",
                f'Step {_label(node)} makes a video, but agent "{config["profile"]}" has no {which} model '
                "chosen. Choose one in its media settings or name it in the step; a video never runs on a "
                "model you did not choose.",
            ))
    elif settings["from"] and not ready.edit:
        problems.append(_error(
            node, "EDIT_MODEL_MISSING",
            f'Step {_label(node)} changes pictures, but agent "{config["profile"]}" has no model that edits '
            "them. Choose an image-to-image model in its media settings or name one in the step.",
        ))
    return problems


# ── the check ───────────────────────────────────────────────────────


def check(graph: Graph, env: CheckEnv) -> list[Problem]:
    """Every problem in ``graph``: the flow's first, then each step's in order, then the wires'."""
    problems: list[Problem] = []
    triggers = [item for item in graph.nodes if item.kind == "when"]
    if not triggers:
        problems.append(_error(
            None, "NO_TRIGGER",
            "This flow has no trigger. Add a step that starts it: by hand, on a schedule, "
            "or when something arrives.",
        ))

    succs, _preds = _neighbours(graph)
    order = {item.id: i for i, item in enumerate(graph.nodes)}
    for component in sorted(_loops(graph, succs), key=lambda c: min(order[m] for m in c)):
        members = sorted(component, key=order.__getitem__)
        first = graph.node(members[0])
        names = ", ".join(_label(n) for n in (graph.node(m) for m in members) if n is not None)
        problems.append(_error(
            first, "CYCLE",
            f"Step {_label(first)} leads back to itself (through {names}). A flow runs from start "
            "to end: remove one of these connections.",
        ))

    upstream, reached = _upstream_sets(graph)
    events = _event_starts(graph)
    scheduled = any(item.config.get("schedule") is not None for item in triggers)

    for item in graph.nodes:
        if item.kind not in KINDS:
            problems.append(_error(
                item, "KIND_UNKNOWN",
                f'Step {_label(item)} is of a kind this version of Flowly cannot run '
                f'("{item.kind}"). Update Flowly or remove the step.',
            ))
        else:
            problems += _node_problems(
                graph, item, env, upstream[item.id], events[item.id], scheduled=scheduled
            )
        if triggers and item.kind != "when" and item.id not in reached:
            problems.append(_warning(
                item, "UNREACHABLE",
                f"Step {_label(item)} never runs: no trigger leads to it. Connect it or remove it.",
            ))

    for wire in graph.edges:
        source = graph.node(wire.source)
        target = graph.node(wire.target)
        if target is not None and target.kind == "when":
            problems.append(_error(
                target, "TRIGGER_HAS_INPUT",
                f"Step {_label(target)} starts the flow, so nothing may lead into it. Remove the "
                f"connection from step {_label(source) if source is not None else wire.source}.",
            ))
        if source is None or source.kind not in KINDS:
            continue
        ports = ports_of(source)
        usable = ", ".join(port for port in ports if ID_PATTERN.match(port)) or "none"
        if not ID_PATTERN.match(wire.port):
            # Never echoed: it may be anything, of any length.
            problems.append(_error(
                source, "PORT_UNKNOWN",
                f"A connection leaves step {_label(source)} from a way out whose name is not "
                f"letters, digits, '-' or '_' (at most 64 characters). Use one of: {usable}.",
            ))
        elif wire.port not in ports:
            problems.append(_error(
                source, "PORT_UNKNOWN",
                f'A connection leaves step {_label(source)} from "{wire.port}", which it does '
                f"not have. Use one of: {usable}.",
            ))
    return problems


def _node_problems(
    graph: Graph,
    node: Node,
    env: CheckEnv,
    upstream: frozenset[str],
    events: frozenset[str],
    *,
    scheduled: bool,
) -> list[Problem]:
    kind = node.kind
    if kind == "when":
        return _when_problems(node, env)
    problems: list[Problem] = []
    if kind == "agent":
        found, _known = _profile_problems(node, node.config.get("profile"), env)
        problems += found
        problems += _text_problems(node, "task", env, required=True, scan=True)
        problems += _answer_problems(node)
    elif kind == "check":
        problems += _check_problems(graph, node, env, upstream, events)
    elif kind == "ask":
        problems += _ask_problems(node, env)
    elif kind == "send":
        problems += _send_problems(graph, node, env)
    elif kind == "code":
        problems += _code_problems(graph, node, env, events, scheduled=scheduled)
    elif kind == "file":
        problems += _file_problems(node, env)
    elif kind in ("image", "video"):
        problems += _media_problems(graph, node, env, upstream)
    texts = [node.config.get(key) for key in _TEXT_KEYS[kind]]
    if kind == "file" and node.config.get("action") == "read":
        texts = []  # a read uses no text
    target = node.config.get("target") if kind == "send" else None
    if isinstance(target, dict) and target.get("kind") == "email":
        texts += [target.get("subject"), target.get("to")]
    if isinstance(target, dict) and target.get("kind") == "channel":
        texts.append(target.get("to"))
    references = [found for text in texts if isinstance(text, str) for found in refs_in(text)]
    problems += _reference_problems(graph, node, references, upstream, events)
    problems += _retry_problems(node)
    return problems
