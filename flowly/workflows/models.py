"""Records, the graph, limits and wire views of workflows.

This module is the contract every other part of ``flowly.workflows`` and the
apps are written against. It holds no I/O: the store serialises the records
with their ``to_json`` / ``from_json`` helpers, the engine and the service
build views with ``workflow_view`` / ``run_view`` / ``step_view``.

The graph on the wire::

    {"formatVersion": 1,
     "nodes": [{"id", "ref", "kind", "name", "config", "layout"?}],
     "edges": [{"id", "from", "port", "to"}],
     "marks": [{"id", "kind", "x", "y", "w"?, "h"?, "text"?, "tone"?,
                "shape"?, "points"?, "arrow"?}]}

``layout`` is there only when the owner placed the step. A mark is something
drawn beside the steps (a note, a text, a shape, a pen stroke); it never runs.

``parse_graph`` checks shape and limits only. Whether a flow can run (known
kinds, no cycle, references that resolve, agents that exist) is the save
checks' job (``flowly.workflows.validate``), and a mark's own shape is checked
when it is put (``flowly.workflows.edit``). An unknown ``kind`` and every mark
are kept as they are, so later step kinds and marks arrive without a format
change.
"""

from __future__ import annotations

import copy
import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

FORMAT_VERSION = 1
MAX_NODES = 100
MAX_TASK_BYTES = 64 * 1024
MAX_GRAPH_BYTES = 1024 * 1024
MAX_STEPS_AT_ONCE = 4
MAX_RUNS_AT_ONCE = 4
OUTPUT_PREVIEW_CHARS = 600
MAX_OUTPUT_CHARS = 32_000
MAX_ANSWER_FIELDS = 32
MAX_ASK_CHOICES = 4
MAX_MARKS = 500
MAX_STROKE_POINTS = 2000
MAX_MARK_TEXT = 4000
# How far from the middle of the plane anything may be put. Sums and means of
# such numbers stay exact enough to place by, and never reach infinity.
MAX_COORDINATE = 1_000_000
SESSION_PREFIX = "desktop:profile-flow:"
# The conversation a flow is talked about in, with the main agent. Its key is an
# ordinary app chat's (``web:`` and one part of letters, digits, "-" and "_"),
# the form the Flowly server, a gateway and every app take for a first message.
CHAT_PREFIX = "web:flow-"

KINDS = ("when", "agent", "check", "ask", "send", "code", "image", "video", "file")
WORKFLOW_STATES = ("draft", "on", "paused")
# skipped: a trigger that fired while the flow's run was still going.
RUN_STATUSES = ("running", "waiting", "done", "failed", "stopped", "skipped")
STEP_STATUSES = ("pending", "running", "waiting", "done", "failed", "skipped", "interrupted", "stopped")
#: Every code a failed step may carry beside its sentence (``Step.error_code``,
#: ``errorCode`` on the wire). The apps translate by code and show the sentence
#: for a step without one.
STEP_ERROR_CODES: tuple[str, ...] = (
    "FILE_PATH_INVALID",
    "FILE_NOT_ALLOWED",
    "FILE_NOT_FOUND",
    "FILE_TOO_LARGE",
    "MEDIA_DAILY_LIMIT",
    "MEDIA_NOT_READY",
    "VIDEO_MODEL_MISSING",
    "EDIT_MODEL_MISSING",
    "WAIT_EXPIRED",
)
FIELD_TYPES = ("text", "number", "yes_no", "list", "choice")
RUN_MODES = ("live", "trial")
WAIT_KINDS = ("ask", "interrupted", "approval")
# A question nobody answers is told of once more, then closes and its run fails:
# an open one keeps its flow from ever running again. The close counts from the
# reminder, so a computer that was off for days does not close it on waking.
WAIT_REMIND_SECONDS = 12 * 3600.0
WAIT_CLOSE_SECONDS = 12 * 3600.0
SCHEDULE_KINDS = ("cron", "every", "at")
EVENT_KINDS = ("message", "email", "webhook", "github")
GITHUB_EVENTS = (
    "issue_opened", "issue_closed", "comment", "pr_opened", "pr_merged", "pr_closed", "run_failed",
)
MESSAGE_CHANNELS = ("telegram", "whatsapp", "imessage", "discord", "slack")
MESSAGE_PLACES = ("direct", "group")
MARK_KINDS = ("note", "text", "shape", "pen")
MARK_TONES = ("neutral", "accent", "warn", "success", "danger")
MARK_SHAPES = ("rect", "ellipse")

REF_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
FIELD_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
# ``owner/name``. It becomes part of an address, so nothing else may pass.
GITHUB_REPO_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,38}/(?!\.{1,2}\Z)[A-Za-z0-9._-]{1,100}")

DEFAULT_ASK_CHOICES: tuple[dict[str, str], ...] = (
    {"id": "approve", "label": "Approve"},
    {"id": "reject", "label": "Reject"},
)
CHECK_PORTS = ("yes", "no")
# How a check by values compares one with what it is set to (``op``; ``=`` when left out),
# and how its values join (``join``; ``and`` when left out).
CHECK_OPS = ("=", "!=", ">", ">=", "<", "<=", "contains")
CHECK_JOINS = ("and", "or")
# The comparisons each kind of value allows. A text compared with ``>`` and the
# like is read as a number when the check runs.
CHECK_OPS_BY_TYPE: dict[str, tuple[str, ...]] = {
    "yes_no": ("=", "!="),
    "number": ("=", "!=", ">", ">=", "<", "<="),
    "choice": ("=", "!="),
    "text": CHECK_OPS,
    "list": ("=", "!=", "contains"),
}
# The values one check compares: its own ``ref`` / ``field`` and those in ``also``.
MAX_CHECK_VALUES = 5
OUT_PORT = "out"

# Picture (``image``) and video (``video``) steps. What one flow may make in any
# 24 hours, counted from its live runs: a trial makes nothing.
MAX_IMAGES_PER_DAY = 20
MAX_VIDEOS_PER_DAY = 3
MEDIA_WINDOW_SECONDS = 24 * 3600.0
IMAGE_SIZES = ("square_hd", "square", "portrait_4_3", "portrait_16_9", "landscape_4_3", "landscape_16_9")
DEFAULT_IMAGE_SIZE = "landscape_4_3"
MAX_IMAGE_COUNT = 4
#: The longest description a picture or video model is sent, after its values are filled in.
MAX_MEDIA_PROMPT_CHARS = 4000
#: The length a video step asks for; the model snaps it to one it makes.
VIDEO_SECONDS = 5
#: A model as a step names it: a provider's endpoint id such as ``fal-ai/flux/dev``.
MODEL_ID_PATTERN = re.compile(r"(?!.*\.\.)[A-Za-z0-9][A-Za-z0-9._-]*(?:/[A-Za-z0-9._-]+)*")
MAX_MODEL_ID_CHARS = 200


class GraphError(ValueError):
    """A graph, or a reference into one, that cannot be used.

    ``code`` is stable and read by the apps; ``message`` is a plain sentence a
    person can act on.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


# ── the graph ───────────────────────────────────────────────────────


@dataclass(frozen=True)
class AnswerField:
    """One typed value a step returns besides its text."""

    name: str
    type: str
    optional: bool = False
    options: tuple[str, ...] = ()


@dataclass(frozen=True)
class Node:
    id: str
    ref: str
    kind: str
    name: str
    config: dict[str, Any]
    layout: dict[str, float] | None = None


@dataclass(frozen=True)
class Edge:
    """A wire from ``source``'s ``port`` to ``target`` (wire: ``from``, ``port``, ``to``)."""

    id: str
    source: str
    port: str
    target: str


@dataclass(frozen=True)
class Graph:
    format_version: int
    nodes: tuple[Node, ...]
    edges: tuple[Edge, ...]
    marks: tuple[dict, ...] = ()

    def node(self, node_id: str) -> Node | None:
        for item in self.nodes:
            if item.id == node_id:
                return item
        return None

    def by_ref(self, ref: str) -> Node | None:
        for item in self.nodes:
            if item.ref == ref:
                return item
        return None

    def incoming(self, node_id: str) -> tuple[Edge, ...]:
        return tuple(e for e in self.edges if e.target == node_id)

    def outgoing(self, node_id: str) -> tuple[Edge, ...]:
        return tuple(e for e in self.edges if e.source == node_id)


def is_number(value: Any) -> bool:
    """A finite number; ``True`` / ``False`` and an integer no float can hold are not."""
    if not isinstance(value, (int, float)) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:
        return False


def _graph_size(raw: Any) -> int:
    # Half an emoji (a lone surrogate, from text cut in the middle) is a
    # ValueError too, raised by the encoding.
    try:
        text = json.dumps(raw, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return len(text.encode("utf-8"))
    except (TypeError, ValueError) as exc:
        raise GraphError("GRAPH_INVALID", "The flow holds a value that is not plain JSON.") from exc


def _longest_text(value: Any) -> int:
    """The size in bytes of the longest string anywhere in ``value``."""
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    if isinstance(value, dict):
        return max((_longest_text(v) for v in value.values()), default=0)
    if isinstance(value, list):
        return max((_longest_text(v) for v in value), default=0)
    return 0


def _parse_node(raw: Any, index: int) -> Node:
    where = f"Step {index + 1}"
    if not isinstance(raw, dict):
        raise GraphError("NODE_INVALID", f"{where} is not an object.")
    node_id = raw.get("id")
    if not isinstance(node_id, str) or not ID_PATTERN.match(node_id):
        raise GraphError(
            "NODE_INVALID",
            f"{where} needs an id of 1 to 64 letters, digits, '-' or '_'.",
        )
    ref = raw.get("ref")
    if not isinstance(ref, str) or not REF_PATTERN.match(ref):
        raise GraphError(
            "REF_INVALID",
            f"{where} needs a short name: a lowercase letter, then up to 39 lowercase "
            "letters, digits or '_'.",
        )
    kind = raw.get("kind")
    if not isinstance(kind, str) or not kind:
        raise GraphError("NODE_INVALID", f'Step "{ref}" needs a kind.')
    name = raw.get("name", "")
    if name is None:
        name = ""
    if not isinstance(name, str):
        raise GraphError("NODE_INVALID", f'The name of step "{ref}" must be text.')
    config = raw.get("config", {})
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise GraphError("NODE_INVALID", f'The settings of step "{ref}" must be an object.')
    if _longest_text(config) > MAX_TASK_BYTES:
        raise GraphError(
            "TASK_TOO_LONG",
            f'Step "{ref}" has a text longer than {MAX_TASK_BYTES // 1024} KiB; shorten it.',
        )
    layout = raw.get("layout")
    if layout is not None:
        if not isinstance(layout, dict) or not all(
            isinstance(k, str) and is_number(v) for k, v in layout.items()
        ):
            raise GraphError("NODE_INVALID", f'The position of step "{ref}" must hold numbers.')
        layout = dict(layout)
    return Node(
        id=node_id,
        ref=ref,
        kind=kind,
        name=name,
        config=copy.deepcopy(config),
        layout=layout,
    )


def _parse_edge(raw: Any, index: int) -> Edge:
    where = f"Connection {index + 1}"
    if not isinstance(raw, dict):
        raise GraphError("EDGE_INVALID", f"{where} is not an object.")
    edge_id = raw.get("id")
    if not isinstance(edge_id, str) or not ID_PATTERN.match(edge_id):
        raise GraphError(
            "EDGE_INVALID",
            f"{where} needs an id of 1 to 64 letters, digits, '-' or '_'.",
        )
    source = raw.get("from")
    target = raw.get("to")
    if not isinstance(source, str) or not source or not isinstance(target, str) or not target:
        raise GraphError("EDGE_INVALID", f"{where} needs the step it leaves and the step it reaches.")
    port = raw.get("port", OUT_PORT)
    if not isinstance(port, str) or not port:
        raise GraphError("EDGE_INVALID", f"{where} needs the name of the port it leaves from.")
    return Edge(id=edge_id, source=source, port=port, target=target)


def parse_graph(raw: Any) -> Graph:
    """Read a wire graph (an object, or its JSON text). Shape and limits only.

    Raises ``GraphError`` with one of ``GRAPH_INVALID``, ``GRAPH_TOO_LARGE``,
    ``FORMAT_INVALID``, ``FORMAT_NEWER``, ``TOO_MANY_NODES``, ``NODE_INVALID``,
    ``REF_INVALID``, ``TASK_TOO_LONG``, ``DUPLICATE_ID``, ``DUPLICATE_REF``,
    ``EDGE_INVALID``, ``EDGE_UNKNOWN_NODE``, ``MARK_INVALID``.
    """
    if isinstance(raw, (bytes, bytearray)):
        if len(raw) > MAX_GRAPH_BYTES:
            raise GraphError("GRAPH_TOO_LARGE", "The flow is larger than 1 MiB.")
        try:
            raw = bytes(raw).decode("utf-8")
        except UnicodeDecodeError as exc:
            raise GraphError("GRAPH_INVALID", "The flow is not readable text.") from exc
    if isinstance(raw, str):
        try:
            size = len(raw.encode("utf-8"))
        except UnicodeEncodeError as exc:
            raise GraphError("GRAPH_INVALID", "The flow is not readable text.") from exc
        if size > MAX_GRAPH_BYTES:
            raise GraphError("GRAPH_TOO_LARGE", "The flow is larger than 1 MiB.")
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise GraphError("GRAPH_INVALID", "The flow is not valid JSON.") from exc
    if not isinstance(raw, dict):
        raise GraphError("GRAPH_INVALID", "A flow must be an object with nodes and edges.")
    if _graph_size(raw) > MAX_GRAPH_BYTES:
        raise GraphError("GRAPH_TOO_LARGE", "The flow is larger than 1 MiB.")

    version = raw.get("formatVersion")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise GraphError("FORMAT_INVALID", "The flow does not say which format it is in.")
    if version > FORMAT_VERSION:
        raise GraphError(
            "FORMAT_NEWER",
            "This flow was saved by a newer version of Flowly. Update Flowly to run or edit it.",
        )

    raw_nodes = raw.get("nodes", [])
    raw_edges = raw.get("edges", [])
    raw_marks = raw.get("marks", [])
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise GraphError("GRAPH_INVALID", "A flow's nodes and edges must be lists.")
    if not isinstance(raw_marks, list):
        raise GraphError("GRAPH_INVALID", "A flow's marks must be a list.")
    if len(raw_nodes) > MAX_NODES:
        raise GraphError("TOO_MANY_NODES", f"A flow holds at most {MAX_NODES} steps.")

    nodes = tuple(_parse_node(item, i) for i, item in enumerate(raw_nodes))
    ids: set[str] = set()
    refs: set[str] = set()
    for item in nodes:
        if item.id in ids:
            raise GraphError("DUPLICATE_ID", f'Two steps share the id "{item.id}".')
        if item.ref in refs:
            raise GraphError("DUPLICATE_REF", f'Two steps are called "{item.ref}"; rename one.')
        ids.add(item.id)
        refs.add(item.ref)

    edges = tuple(_parse_edge(item, i) for i, item in enumerate(raw_edges))
    edge_ids: set[str] = set()
    for item in edges:
        if item.id in edge_ids:
            raise GraphError("DUPLICATE_ID", f'Two connections share the id "{item.id}".')
        edge_ids.add(item.id)
        for end in (item.source, item.target):
            if end not in ids:
                raise GraphError(
                    "EDGE_UNKNOWN_NODE",
                    f'Connection "{item.id}" reaches a step that is not in the flow ("{end}").',
                )

    marks: list[dict] = []
    for i, mark in enumerate(raw_marks):
        if not isinstance(mark, dict):
            raise GraphError("MARK_INVALID", f"Mark {i + 1} is not an object.")
        marks.append(copy.deepcopy(mark))

    return Graph(format_version=version, nodes=nodes, edges=edges, marks=tuple(marks))


def _node_json(item: Node) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": item.id,
        "ref": item.ref,
        "kind": item.kind,
        "name": item.name,
        "config": copy.deepcopy(item.config),
    }
    if item.layout is not None:
        out["layout"] = dict(item.layout)
    return out


def _edge_json(item: Edge) -> dict[str, Any]:
    return {"id": item.id, "from": item.source, "port": item.port, "to": item.target}


def graph_json(graph: Graph) -> dict[str, Any]:
    """The wire form of a graph; ``parse_graph`` reads it back unchanged."""
    return {
        "formatVersion": graph.format_version,
        "nodes": [_node_json(item) for item in graph.nodes],
        "edges": [_edge_json(item) for item in graph.edges],
        "marks": [copy.deepcopy(mark) for mark in graph.marks],
    }


# ── what a node offers ──────────────────────────────────────────────


def ask_choices(node: Node) -> tuple[dict[str, str], ...]:
    """An ``ask`` step's choices as ``{"id", "label"}``; approve / reject by default.

    Entries without a usable id and repeated ids are left out; at most four
    are kept. A choice may be given as a bare string (its id and label).
    """
    raw = node.config.get("choices")
    choices: list[dict[str, str]] = []
    seen: set[str] = set()
    if isinstance(raw, list):
        for entry in raw:
            if isinstance(entry, str):
                choice_id, label = entry.strip(), entry.strip()
            elif isinstance(entry, dict) and isinstance(entry.get("id"), str):
                choice_id = entry["id"].strip()
                given = entry.get("label")
                label = given.strip() if isinstance(given, str) and given.strip() else choice_id
            else:
                continue
            if not choice_id or choice_id in seen:
                continue
            seen.add(choice_id)
            choices.append({"id": choice_id, "label": label})
            if len(choices) == MAX_ASK_CHOICES:
                break
    if not choices:
        return tuple(dict(choice) for choice in DEFAULT_ASK_CHOICES)
    return tuple(choices)


def ports_of(node: Node) -> tuple[str, ...]:
    """The ports a node's outgoing edges may leave from."""
    if node.kind == "check":
        return CHECK_PORTS
    if node.kind == "ask":
        return tuple(choice["id"] for choice in ask_choices(node))
    return (OUT_PORT,)


def parse_answer_field(raw: Any) -> AnswerField | None:
    """One declared field, or ``None`` when it is not a usable declaration."""
    if not isinstance(raw, dict):
        return None
    name = raw.get("name")
    kind = raw.get("type")
    optional = raw.get("optional", False)
    options = raw.get("options", [])
    if options is None:
        options = []
    if not isinstance(name, str) or not FIELD_NAME_PATTERN.match(name):
        return None
    if kind not in FIELD_TYPES:
        return None
    if not isinstance(optional, bool):
        return None
    if not isinstance(options, (list, tuple)) or not all(
        isinstance(option, str) and option for option in options
    ):
        return None
    if kind == "choice" and not options:
        return None
    return AnswerField(name=name, type=kind, optional=optional, options=tuple(options))


def is_check_by_field(node: Node) -> bool:
    """A ``check`` that reads an upstream field instead of asking an agent."""
    value = node.config.get("field")
    return node.kind == "check" and isinstance(value, str) and bool(value.strip())


def check_values(node: Node) -> list[Any]:
    """What a check by values compares, as written: its own ``ref``, ``field``,
    ``op`` and ``is`` first, then every entry of ``also`` (each a dict of the
    same keys when it is usable). Nothing is cleaned here; ``validate`` says
    what is wrong and the runner refuses what it cannot use.
    """
    config = node.config
    first = {key: config.get(key) for key in ("ref", "field", "op", "is") if key in config}
    also = config.get("also")
    return [first, *(also if isinstance(also, list) else [])]


def answer_fields(node: Node) -> tuple[AnswerField, ...]:
    """The typed values a node gives besides its text.

    ``agent``: its declared ``answer`` list (unusable entries and repeated
    names left out, at most 32). A ``check`` judged by an agent: ``answer``
    (yes / no) and an optional ``reason``. A ``when`` started by an event:
    ``event_fields``. Anything else: none.
    """
    if node.kind == "when":
        return event_fields(node)
    if node.kind == "check":
        if is_check_by_field(node):
            return ()
        return (AnswerField("answer", "yes_no"), AnswerField("reason", "text", optional=True))
    if node.kind != "agent":
        return ()
    return _declared_fields(node.config.get("answer"))


def _declared_fields(raw: Any) -> tuple[AnswerField, ...]:
    """The usable declarations of a list: no name twice, at most ``MAX_ANSWER_FIELDS``."""
    if not isinstance(raw, list):
        return ()
    found: list[AnswerField] = []
    names: set[str] = set()
    for entry in raw:
        parsed = parse_answer_field(entry)
        if parsed is None or parsed.name in names:
            continue
        names.add(parsed.name)
        found.append(parsed)
        if len(found) == MAX_ANSWER_FIELDS:
            break
    return tuple(found)


def answer_field_json(item: AnswerField) -> dict[str, Any]:
    return {
        "name": item.name,
        "type": item.type,
        "optional": item.optional,
        "options": list(item.options),
    }


# ── what starts a flow ──────────────────────────────────────────────

# The optional text filters of each kind. Left out, null or blank means "any".
_EVENT_FILTERS: dict[str, tuple[str, ...]] = {
    "message": ("from", "chat", "contains"),
    "email": ("from", "subject", "contains"),
    "github": ("author", "label", "contains"),
    "webhook": (),
}
_EVENT_SETTINGS: dict[str, tuple[str, ...]] = {
    "message": ("profile", "channel", "where", "answers"),
    "email": ("files",),
    "github": ("repo", "on", "bots"),
    "webhook": ("fields",),
}
_MAX_SHOWN = 40

# What each kind gives. Optional is what the place it came from may not say.
_EVENT_FIELDS: dict[str, tuple[AnswerField, ...]] = {
    "message": (
        AnswerField("sender", "text", optional=True),
        # A WhatsApp group says only which group it is, not who wrote.
        AnswerField("sender_id", "text", optional=True),
        AnswerField("chat", "text", optional=True),
        AnswerField("chat_id", "text"),
        AnswerField("channel", "text"),
        AnswerField("group", "yes_no", optional=True),
    ),
    "email": (
        AnswerField("from", "text", optional=True),
        AnswerField("from_address", "text", optional=True),
        AnswerField("subject", "text", optional=True),
        AnswerField("date", "text", optional=True),
        AnswerField("message_id", "text"),
        AnswerField("thread_id", "text"),
        AnswerField("has_files", "yes_no", optional=True),
    ),
    "github": (
        AnswerField("event", "text"),
        AnswerField("repo", "text"),
        AnswerField("number", "number", optional=True),
        AnswerField("title", "text", optional=True),
        AnswerField("author", "text", optional=True),
        AnswerField("url", "text", optional=True),
        AnswerField("labels", "list", optional=True),
        AnswerField("branch", "text", optional=True),
    ),
}


def _trigger_invalid(message: str) -> GraphError:
    return GraphError("TRIGGER_INVALID", message)


def _shown(value: Any) -> str:
    """A value a message repeats, on one line and short: it may be anything."""
    text = " ".join(str(value).split())
    return text if len(text) <= _MAX_SHOWN else text[: _MAX_SHOWN - 1] + "…"


def _event_text(event: dict[str, Any], key: str) -> str:
    """A text setting without the space around it; ``""`` when it is not set."""
    value = event.get(key)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise _trigger_invalid(f'The start\'s "{key}" must be text, or left out.')
    return value.strip()


def _event_switch(event: dict[str, Any], key: str) -> bool:
    value = event.get(key)
    if value is None:
        return False
    if not isinstance(value, bool):
        raise _trigger_invalid(f'The start\'s "{key}" must be true, or left out.')
    return value


def _clean_message(event: dict[str, Any]) -> dict[str, Any]:
    profile = _event_text(event, "profile")
    if not profile:
        raise _trigger_invalid("Choose the agent whose messages start this flow.")
    channel = _event_text(event, "channel").lower()
    if channel not in MESSAGE_CHANNELS:
        raise _trigger_invalid(
            f"Choose the channel whose messages start this flow: {', '.join(MESSAGE_CHANNELS)}."
        )
    where = _event_text(event, "where").lower()
    if where and where not in MESSAGE_PLACES:
        raise _trigger_invalid(
            'A message start listens to "direct" messages or to "group" ones; leave "where" out for both.'
        )
    # By default a message that starts a flow is the flow's: the agent answers it too only when asked to.
    answers = {"answers": True} if _event_switch(event, "answers") else {}
    return {"profile": profile, "channel": channel, **({"where": where} if where else {}), **answers}


def _clean_email(event: dict[str, Any]) -> dict[str, Any]:
    return {"files": True} if _event_switch(event, "files") else {}


def _clean_github(event: dict[str, Any]) -> dict[str, Any]:
    repo = _event_text(event, "repo")
    if not repo:
        raise _trigger_invalid("Write the GitHub repository this flow watches, as owner/name.")
    if not GITHUB_REPO_PATTERN.fullmatch(repo):
        raise _trigger_invalid(
            f'"{_shown(repo)}" is not a GitHub repository. Write it as owner/name.'
        )
    raw = event.get("on")
    if raw is not None and not isinstance(raw, list):
        raise _trigger_invalid('The start\'s "on" must be a list of what may happen on GitHub.')
    if not raw:
        raise _trigger_invalid("Choose at least one thing on GitHub that starts this flow.")
    happenings: list[str] = []
    for entry in raw:
        if entry not in GITHUB_EVENTS:
            raise _trigger_invalid(
                f'"{_shown(entry)}" is not something on GitHub a flow can start from. '
                f"Choose from: {', '.join(GITHUB_EVENTS)}."
            )
        if entry not in happenings:
            happenings.append(entry)
    return {"repo": repo, "on": happenings, **({"bots": True} if _event_switch(event, "bots") else {})}


def _clean_webhook(event: dict[str, Any]) -> dict[str, Any]:
    raw = event.get("fields")
    if raw is None:
        return {}
    if not isinstance(raw, list):
        raise _trigger_invalid("A web request's fields must be a list, each with a name and a type.")
    if len(raw) > MAX_ANSWER_FIELDS:
        raise _trigger_invalid(f"A web request may give at most {MAX_ANSWER_FIELDS} fields.")
    names: set[str] = set()
    fields: list[dict[str, Any]] = []
    for entry in raw:
        parsed = parse_answer_field(entry)
        if parsed is None:
            named = entry.get("name") if isinstance(entry, dict) else entry
            raise _trigger_invalid(
                f'The web request field "{_shown(named)}" cannot be used. Each field needs a name of '
                "letters, digits or '_', a type of text, number, yes_no, list or choice, and options "
                "for a choice."
            )
        if parsed.name in names:
            raise _trigger_invalid(f'The web request field "{parsed.name}" is there twice; keep one.')
        names.add(parsed.name)
        fields.append(answer_field_json(parsed))
    return {"fields": fields} if fields else {}


_CLEAN_EVENT: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "message": _clean_message,
    "email": _clean_email,
    "github": _clean_github,
    "webhook": _clean_webhook,
}


def event_of(node: Node) -> dict[str, Any] | None:
    """The event a ``when`` step starts from, cleaned; ``None`` for any other step or start.

    Texts are stripped, and what means "any" (a blank filter, a switch that is
    off, no fields) is left out, so a key that is there always says something.
    A webhook's ``fields`` come as ``answer_field_json`` writes them. Raises
    ``GraphError("TRIGGER_INVALID")`` when the event cannot be used, also when
    the step has a schedule beside it.
    """
    if node.kind != "when":
        return None
    event = node.config.get("event")
    if event is None:
        return None
    if node.config.get("schedule") is not None:
        raise _trigger_invalid("A start has a schedule or an event, not both. Keep one of them.")
    if not isinstance(event, dict):
        raise _trigger_invalid("The start's event must be an object with a kind.")
    kind = event.get("kind")
    if _event_kind(node) is None:
        raise _trigger_invalid(
            "Choose what starts this flow."
            if kind is None or kind == ""
            else f'This version of Flowly cannot start a flow from "{_shown(kind)}". '
                 "Update Flowly or choose another start."
        )
    known = ("kind", *_EVENT_SETTINGS[kind], *_EVENT_FILTERS[kind])
    extra = sorted(_shown(key) for key in event if key not in known)
    if extra:
        raise _trigger_invalid(
            f"The start has settings it does not know; remove: {', '.join(extra[:5])}."
        )
    cleaned = {"kind": kind, **_CLEAN_EVENT[kind](event)}
    for key in _EVENT_FILTERS[kind]:
        if text := _event_text(event, key):
            cleaned[key] = text
    return cleaned


def _event_kind(node: Node) -> str | None:
    """The kind of a ``when`` step's event when it is one known here, whatever its other settings."""
    event = node.config.get("event") if node.kind == "when" else None
    kind = event.get("kind") if isinstance(event, dict) else None
    return kind if isinstance(kind, str) and kind in EVENT_KINDS else None


def event_fields(node: Node) -> tuple[AnswerField, ...]:
    """The values a ``when`` step's event gives; none for any other step or start.

    Read from the kind alone, and never raises: while a start is still being
    set up, the steps that use its values are not wrong.
    """
    kind = _event_kind(node)
    if kind is None:
        return ()
    if kind == "webhook":
        return _declared_fields(node.config["event"].get("fields"))
    return _EVENT_FIELDS[kind]


def address_fields(node: Node) -> tuple[str, ...]:
    """The values of a ``when`` step an e-mail may be sent to, by name.

    A form's text values, any of which its owner may have named for the
    address, and the checked address of a mail's sender: never its shown
    ``from``, nor who wrote on a channel or on GitHub.
    """
    kind = _event_kind(node)
    if kind == "webhook":
        return tuple(item.name for item in event_fields(node) if item.type == "text")
    return ("from_address",) if kind == "email" else ()


# ── session keys ────────────────────────────────────────────────────


def session_key(run_id: str, node_id: str) -> str:
    """The internal conversation of one step: ``desktop:profile-flow:<runId>:<nodeId>``."""
    for label, value in (("run id", run_id), ("node id", node_id)):
        if not isinstance(value, str) or not ID_PATTERN.match(value):
            raise ValueError(f"A step's {label} must be 1 to 64 letters, digits, '-' or '_'.")
    return f"{SESSION_PREFIX}{run_id}:{node_id}"


def parse_session_key(value: Any) -> tuple[str, str] | None:
    """``(run_id, node_id)`` of a step's conversation, ``None`` for any other value."""
    if not isinstance(value, str) or not value.startswith(SESSION_PREFIX):
        return None
    parts = value[len(SESSION_PREFIX):].split(":")
    if len(parts) != 2 or not all(ID_PATTERN.match(part) for part in parts):
        return None
    return parts[0], parts[1]


def chat_key(workflow_id: str) -> str:
    """The flow's own conversation: ``web:flow-<id>``, read from the id, so it is the same everywhere."""
    if not isinstance(workflow_id, str) or not ID_PATTERN.match(workflow_id):
        raise ValueError("A flow's id must be 1 to 64 letters, digits, '-' or '_'.")
    return f"{CHAT_PREFIX}{workflow_id}"


def parse_chat_key(value: Any) -> str | None:
    """The id of the flow a conversation belongs to, ``None`` for any other conversation."""
    if not isinstance(value, str) or not value.startswith(CHAT_PREFIX):
        return None
    workflow_id = value[len(CHAT_PREFIX):]
    return workflow_id if ID_PATTERN.match(workflow_id) else None


# ── records ─────────────────────────────────────────────────────────


def _need(raw: dict[str, Any], key: str, kind: type | tuple[type, ...], what: str) -> Any:
    value = raw.get(key)
    if not isinstance(value, kind) or (isinstance(value, bool) and bool not in _as_tuple(kind)):
        raise ValueError(f"{what}: {key} is missing or of the wrong type.")
    return value


def _as_tuple(kind: type | tuple[type, ...]) -> tuple[type, ...]:
    return kind if isinstance(kind, tuple) else (kind,)


def _opt(raw: dict[str, Any], key: str, kind: type | tuple[type, ...], what: str, default: Any) -> Any:
    if raw.get(key) is None:
        return default() if callable(default) else default
    return _need(raw, key, kind, what)


def _time(raw: dict[str, Any], key: str, what: str, *, optional: bool) -> float | None:
    value = raw.get(key)
    if value is None and optional:
        return None
    if not is_number(value):
        raise ValueError(f"{what}: {key} is missing or not a time.")
    return float(value)


def _record(raw: Any, what: str) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError(f"{what}: the record is not an object.")
    return raw


@dataclass
class StepOutput:
    text: str = ""
    fields: dict[str, Any] = field(default_factory=dict)
    files: list[str] = field(default_factory=list)
    port: str = OUT_PORT
    detail: dict[str, Any] = field(default_factory=dict)

    def to_json(self) -> dict[str, Any]:
        return {
            "text": self.text,
            "fields": copy.deepcopy(self.fields),
            "files": list(self.files),
            "port": self.port,
            "detail": copy.deepcopy(self.detail),
        }

    @classmethod
    def from_json(cls, raw: Any) -> StepOutput:
        what = "Step output"
        raw = _record(raw, what)
        files = _opt(raw, "files", list, what, list)
        if not all(isinstance(item, str) for item in files):
            raise ValueError(f"{what}: files must be paths.")
        port = _opt(raw, "port", str, what, OUT_PORT)
        if not port:
            raise ValueError(f"{what}: port is empty.")
        return cls(
            text=_opt(raw, "text", str, what, ""),
            fields=copy.deepcopy(_opt(raw, "fields", dict, what, dict)),
            files=list(files),
            port=port,
            detail=copy.deepcopy(_opt(raw, "detail", dict, what, dict)),
        )


@dataclass
class Workflow:
    """One flow as it stands.

    ``content_revision`` is the newest revision that changed more than places
    and marks: a run on an older revision than it ran a different flow. A
    record written before it was kept reads as changed at its own revision.
    """

    id: str
    name: str
    state: str
    graph: Graph
    revision: int
    created_at: float
    updated_at: float
    content_revision: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "state": self.state,
            "graph": graph_json(self.graph),
            "revision": self.revision,
            "contentRevision": self.content_revision,
            "createdAt": self.created_at,
            "updatedAt": self.updated_at,
        }

    @classmethod
    def from_json(cls, raw: Any) -> Workflow:
        what = "Workflow"
        raw = _record(raw, what)
        state = _need(raw, "state", str, what)
        if state not in WORKFLOW_STATES:
            raise ValueError(f"{what}: unknown state {state!r}.")
        revision = _need(raw, "revision", int, what)
        return cls(
            id=_need(raw, "id", str, what),
            name=_need(raw, "name", str, what),
            state=state,
            graph=parse_graph(raw.get("graph")),
            revision=revision,
            created_at=_time(raw, "createdAt", what, optional=False),
            updated_at=_time(raw, "updatedAt", what, optional=False),
            content_revision=_opt(raw, "contentRevision", int, what, revision),
        )


@dataclass
class Run:
    """One run of a flow, on its own copy of the graph.

    ``seq`` counts the saved changes of the run: the store sets it (1 when
    the run is created, one more on every later change) and keeps it beside
    the record, never in it, so ``to_json`` leaves it out and ``from_json``
    gives 0. A view with a higher ``seq`` is the newer one.
    """

    id: str
    workflow_id: str
    revision: int
    graph: Graph
    trigger: dict[str, Any]
    mode: str
    status: str
    started_at: float
    ended_at: float | None = None
    error: str = ""
    fired: str = ""
    seq: int = 0

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "workflowId": self.workflow_id,
            "revision": self.revision,
            "graph": graph_json(self.graph),
            "trigger": copy.deepcopy(self.trigger),
            "mode": self.mode,
            "status": self.status,
            "startedAt": self.started_at,
            "endedAt": self.ended_at,
            "error": self.error,
            "fired": self.fired,
        }

    @classmethod
    def from_json(cls, raw: Any) -> Run:
        what = "Run"
        raw = _record(raw, what)
        mode = _need(raw, "mode", str, what)
        if mode not in RUN_MODES:
            raise ValueError(f"{what}: unknown mode {mode!r}.")
        status = _need(raw, "status", str, what)
        if status not in RUN_STATUSES:
            raise ValueError(f"{what}: unknown status {status!r}.")
        return cls(
            id=_need(raw, "id", str, what),
            workflow_id=_need(raw, "workflowId", str, what),
            revision=_need(raw, "revision", int, what),
            graph=parse_graph(raw.get("graph")),
            trigger=copy.deepcopy(_opt(raw, "trigger", dict, what, dict)),
            mode=mode,
            status=status,
            started_at=_time(raw, "startedAt", what, optional=False),
            ended_at=_time(raw, "endedAt", what, optional=True),
            error=_opt(raw, "error", str, what, ""),
            fired=_opt(raw, "fired", str, what, ""),
        )


@dataclass
class Step:
    run_id: str
    node_id: str
    attempt: int = 1
    status: str = "pending"
    input: dict[str, Any] = field(default_factory=dict)
    output: StepOutput | None = None
    error: str = ""
    started_at: float | None = None
    ended_at: float | None = None
    tie: dict[str, Any] = field(default_factory=dict)
    # One of STEP_ERROR_CODES for a failure that has one; "" otherwise.
    error_code: str = ""

    def to_json(self) -> dict[str, Any]:
        raw = {
            "runId": self.run_id,
            "nodeId": self.node_id,
            "attempt": self.attempt,
            "status": self.status,
            "input": copy.deepcopy(self.input),
            "output": self.output.to_json() if self.output is not None else None,
            "error": self.error,
            "startedAt": self.started_at,
            "endedAt": self.ended_at,
            "tie": copy.deepcopy(self.tie),
        }
        if self.error_code:
            # Only when there is one: a record written before codes reads the same.
            raw["errorCode"] = self.error_code
        return raw

    @classmethod
    def from_json(cls, raw: Any) -> Step:
        what = "Step"
        raw = _record(raw, what)
        attempt = _opt(raw, "attempt", int, what, 1)
        if attempt < 1:
            raise ValueError(f"{what}: attempt must be 1 or more.")
        status = _opt(raw, "status", str, what, "pending")
        if status not in STEP_STATUSES:
            raise ValueError(f"{what}: unknown status {status!r}.")
        output = raw.get("output")
        return cls(
            run_id=_need(raw, "runId", str, what),
            node_id=_need(raw, "nodeId", str, what),
            attempt=attempt,
            status=status,
            input=copy.deepcopy(_opt(raw, "input", dict, what, dict)),
            output=StepOutput.from_json(output) if output is not None else None,
            error=_opt(raw, "error", str, what, ""),
            started_at=_time(raw, "startedAt", what, optional=True),
            ended_at=_time(raw, "endedAt", what, optional=True),
            tie=copy.deepcopy(_opt(raw, "tie", dict, what, dict)),
            error_code=_opt(raw, "errorCode", str, what, ""),
        )


@dataclass
class Wait:
    """Something a run waits on the owner for. ``kind``: ``ask``, ``interrupted`` or ``approval``."""

    id: str
    run_id: str
    node_id: str
    kind: str
    question: str
    choices: list[dict[str, str]]
    asked_at: float
    answered_at: float | None = None
    answer: str = ""
    text: str = ""
    by: str = ""
    ref: dict[str, Any] = field(default_factory=dict)
    reminded_at: float | None = None  # when the owner was told of it once more

    def closes_at(self) -> float | None:
        """When it closes unanswered; ``None`` for an approval, which its agent closes."""
        if self.kind == "approval":
            return None
        if self.reminded_at is None:
            return self.asked_at + WAIT_REMIND_SECONDS + WAIT_CLOSE_SECONDS
        return self.reminded_at + WAIT_CLOSE_SECONDS

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "runId": self.run_id,
            "nodeId": self.node_id,
            "kind": self.kind,
            "question": self.question,
            "choices": [dict(choice) for choice in self.choices],
            "askedAt": self.asked_at,
            "answeredAt": self.answered_at,
            "answer": self.answer,
            "text": self.text,
            "by": self.by,
            "ref": copy.deepcopy(self.ref),
            **({"remindedAt": self.reminded_at} if self.reminded_at is not None else {}),
        }

    @classmethod
    def from_json(cls, raw: Any) -> Wait:
        what = "Wait"
        raw = _record(raw, what)
        kind = _need(raw, "kind", str, what)
        if kind not in WAIT_KINDS:
            raise ValueError(f"{what}: unknown kind {kind!r}.")
        choices = _need(raw, "choices", list, what)
        if not all(
            isinstance(choice, dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in choice.items())
            for choice in choices
        ):
            raise ValueError(f"{what}: choices must be objects of text.")
        return cls(
            id=_need(raw, "id", str, what),
            run_id=_need(raw, "runId", str, what),
            node_id=_need(raw, "nodeId", str, what),
            kind=kind,
            question=_need(raw, "question", str, what),
            choices=[dict(choice) for choice in choices],
            asked_at=_time(raw, "askedAt", what, optional=False),
            answered_at=_time(raw, "answeredAt", what, optional=True),
            answer=_opt(raw, "answer", str, what, ""),
            text=_opt(raw, "text", str, what, ""),
            by=_opt(raw, "by", str, what, ""),
            ref=copy.deepcopy(_opt(raw, "ref", dict, what, dict)),
            reminded_at=_time(raw, "remindedAt", what, optional=True),
        )


# ── wire views ──────────────────────────────────────────────────────


def _is_count(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _event_view(item: Node, facts: Mapping[str, Any]) -> dict[str, Any] | None:
    """An event start: its event, and what the host knows of it.

    ``event`` is the cleaned one, or as it is stored while it cannot be used
    yet; the save checks say what is missing.
    """
    kind = _event_kind(item)
    if kind is None:
        return None
    try:
        event = event_of(item)
    except GraphError:
        event = copy.deepcopy(item.config["event"])
    last, waiting, problem = facts.get("lastEventAt"), facts.get("waiting"), facts.get("problem")
    return {
        "nodeId": item.id,
        "kind": kind,
        "nextRunAt": None,
        "event": event,
        "lastEventAt": last if _is_count(last) else None,
        "waiting": waiting if _is_count(waiting) else 0,
        "problem": problem if isinstance(problem, str) else "",
    }


def _trigger_view(
    item: Node, next_at: Any, facts: Mapping[str, Any] | None = None
) -> dict[str, Any] | None:
    """A ``when`` node's trigger in parts the client puts into words.

    Neither ``schedule`` nor ``event`` in the config is a manual trigger. A
    schedule or an event of an unknown kind is left out here; the save checks
    report it. ``nextRunAt`` is ``next_at`` when it is whole epoch
    milliseconds, else ``None``, and always ``None`` for a manual trigger and
    an event. ``facts`` are an event's ``lastEventAt``, ``waiting`` and
    ``problem``.
    """
    if item.config.get("event") is not None:
        return _event_view(item, facts or {})
    schedule = item.config.get("schedule")
    if schedule is None:
        return {"nodeId": item.id, "kind": "manual", "nextRunAt": None}
    if not isinstance(schedule, dict) or schedule.get("kind") not in SCHEDULE_KINDS:
        return None
    kind = schedule["kind"]
    view: dict[str, Any] = {"nodeId": item.id, "kind": kind}
    if kind == "cron" and isinstance(schedule.get("expr"), str):
        view["expr"] = schedule["expr"]
    if kind == "every" and is_number(schedule.get("everyMs")):
        view["everyMs"] = schedule["everyMs"]
    if kind == "at" and (isinstance(schedule.get("at"), str) or is_number(schedule.get("at"))):
        view["at"] = schedule["at"]
    if isinstance(schedule.get("tz"), str) and schedule["tz"]:
        view["tz"] = schedule["tz"]
    view["nextRunAt"] = next_at if _is_count(next_at) else None
    return view


def _coordinate(value: float) -> int | float:
    """To a tenth of a point, as a plain integer when it is whole."""
    rounded = round(float(value), 1)
    return int(rounded) if rounded.is_integer() else rounded


def workflow_view(
    wf: Workflow,
    *,
    places: dict[str, tuple[int, int]],
    problems: list[dict],
    last_run: dict | None,
    live_run: dict | None = None,
    next_runs: Mapping[str, Any] | None = None,
    points: Mapping[str, tuple[float, float]] | None = None,
    content_revision: int | None = None,
    trigger_facts: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict:
    """A workflow as the apps read it.

    ``places`` is the layout's ``(col, row)`` per node id; ``problems`` the
    save checks as ``{level, nodeId, code, message}``; ``last_run`` any dict
    with the run's ``id``, ``status``, ``startedAt``, ``endedAt`` (a run view
    will do), cut to those four. ``live_run`` is the run view of the flow's
    newest run that is running or waiting (``liveRun``, independent of
    ``lastRun``, which may be a newer skipped run). ``next_runs`` maps a
    trigger's node id to the epoch milliseconds its schedule fires next
    (each trigger's ``nextRunAt``; ``None`` when not given). ``trigger_facts``
    maps an event start's node id to its ``lastEventAt`` (epoch milliseconds),
    ``waiting`` (events whose turn has not come) and ``problem`` (why nothing
    arrives now); left out, they read ``None``, 0 and ``""``.

    ``points`` is ``layout.points``: every node then carries ``at``, the top
    left of its card, wherever its place came from. A node's ``x`` / ``y`` are
    there only when the owner placed it. ``content_revision`` is sent as
    ``contentRevision`` when given. ``marks`` are always there, as stored.
    """
    nodes: list[dict[str, Any]] = []
    for item in wf.graph.nodes:
        col, row = places.get(item.id, (0, 0))
        view: dict[str, Any] = {
            "id": item.id,
            "ref": item.ref,
            "kind": item.kind,
            "name": item.name,
            "config": copy.deepcopy(item.config),
            "col": col,
            "row": row,
        }
        if item.layout is not None:
            for axis in ("x", "y"):
                if axis in item.layout:
                    view[axis] = item.layout[axis]
        if points is not None:
            x, y = points.get(item.id, (0.0, 0.0))
            view["at"] = {"x": _coordinate(x), "y": _coordinate(y)}
        nodes.append(view)
    upcoming = next_runs or {}
    facts = trigger_facts or {}
    triggers = [
        trigger
        for item in wf.graph.nodes
        if item.kind == "when"
        and (trigger := _trigger_view(item, upcoming.get(item.id), facts.get(item.id))) is not None
    ]
    result: dict[str, Any] = {
        "id": wf.id,
        "name": wf.name,
        "state": wf.state,
        "revision": wf.revision,
        "nodes": nodes,
        "edges": [_edge_json(item) for item in wf.graph.edges],
        "marks": [copy.deepcopy(mark) for mark in wf.graph.marks],
        "triggers": triggers,
        "problems": [dict(problem) for problem in problems],
        "lastRun": (
            {key: last_run.get(key) for key in ("id", "status", "startedAt", "endedAt")}
            if last_run is not None
            else None
        ),
        "liveRun": copy.deepcopy(live_run) if live_run is not None else None,
    }
    if content_revision is not None:
        result["contentRevision"] = content_revision
    return result


def step_view(step: Step, *, full: bool = False) -> dict:
    """One step's row; ``full`` adds its whole ``input`` and ``output``."""
    output = step.output
    view: dict[str, Any] = {
        "nodeId": step.node_id,
        "attempt": step.attempt,
        "status": step.status,
        "startedAt": step.started_at,
        "endedAt": step.ended_at,
        "preview": output.text[:OUTPUT_PREVIEW_CHARS] if output is not None else "",
        "error": step.error,
        "port": output.port if output is not None else "",
    }
    if step.error_code:
        view["errorCode"] = step.error_code
    if full:
        view["input"] = copy.deepcopy(step.input)
        view["output"] = (
            {
                "text": output.text,
                "fields": copy.deepcopy(output.fields),
                "files": list(output.files),
                "detail": copy.deepcopy(output.detail),
            }
            if output is not None
            else None
        )
    return view


def run_view(
    run: Run,
    steps: list[Step],
    waits: list[Wait],
    *,
    activity: Callable[[str, str, int], dict[str, Any] | None] | None = None,
) -> dict:
    """A run as the apps read it.

    ``steps`` may hold every attempt of every step (as the store returns
    them); the view carries one row a node, its newest attempt, in the
    order of the run's graph. ``waits`` carries only the open ones.
    ``activity`` (``ActivityBoard.current``) adds ``activity`` to the row of a
    running step that has said what it does now.
    """
    newest: dict[str, Step] = {}
    for step in steps:
        held = newest.get(step.node_id)
        if held is None or step.attempt > held.attempt:
            newest[step.node_id] = step
    order = {item.id: index for index, item in enumerate(run.graph.nodes)}
    rows = sorted(newest.values(), key=lambda s: (order.get(s.node_id, len(order)), s.node_id))
    views = [step_view(step) for step in rows]
    for view in views if activity is not None else ():
        now = activity(run.id, view["nodeId"], view["attempt"]) if view["status"] == "running" else None
        if now is not None:
            view["activity"] = now
    return {
        "id": run.id,
        "workflowId": run.workflow_id,
        "revision": run.revision,
        "seq": run.seq,
        "mode": run.mode,
        "status": run.status,
        "trigger": copy.deepcopy(run.trigger),
        "startedAt": run.started_at,
        "endedAt": run.ended_at,
        "error": run.error,
        "steps": views,
        "waits": [
            {
                "id": wait.id,
                "nodeId": wait.node_id,
                "kind": wait.kind,
                "question": wait.question,
                "choices": [dict(choice) for choice in wait.choices],
                "askedAt": wait.asked_at,
                **({"closesAt": closes} if (closes := wait.closes_at()) is not None else {}),
            }
            for wait in waits
            if wait.answered_at is None
        ],
    }
