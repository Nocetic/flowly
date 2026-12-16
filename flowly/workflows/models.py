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

KINDS = ("when", "agent", "check", "ask", "send", "code")
WORKFLOW_STATES = ("draft", "on", "paused")
# skipped: a trigger that fired while the flow's run was still going.
RUN_STATUSES = ("running", "waiting", "done", "failed", "stopped", "skipped")
STEP_STATUSES = ("pending", "running", "waiting", "done", "failed", "skipped", "interrupted", "stopped")
FIELD_TYPES = ("text", "number", "yes_no", "list", "choice")
RUN_MODES = ("live", "trial")
WAIT_KINDS = ("ask", "interrupted", "approval")
SCHEDULE_KINDS = ("cron", "every", "at")
MARK_KINDS = ("note", "text", "shape", "pen")
MARK_TONES = ("neutral", "accent", "warn", "success", "danger")
MARK_SHAPES = ("rect", "ellipse")

REF_PATTERN = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
FIELD_NAME_PATTERN = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
ID_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,64}$")

DEFAULT_ASK_CHOICES: tuple[dict[str, str], ...] = (
    {"id": "approve", "label": "Approve"},
    {"id": "reject", "label": "Reject"},
)
CHECK_PORTS = ("yes", "no")
OUT_PORT = "out"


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


def answer_fields(node: Node) -> tuple[AnswerField, ...]:
    """The typed values a node's turn must return.

    ``agent``: its declared ``answer`` list (unusable entries and repeated
    names left out, at most 32). A ``check`` judged by an agent: ``answer``
    (yes / no) and an optional ``reason``. Anything else: none.
    """
    if node.kind == "check":
        if is_check_by_field(node):
            return ()
        return (AnswerField("answer", "yes_no"), AnswerField("reason", "text", optional=True))
    if node.kind != "agent":
        return ()
    raw = node.config.get("answer")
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

    def to_json(self) -> dict[str, Any]:
        return {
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
        )


# ── wire views ──────────────────────────────────────────────────────


def _trigger_view(item: Node, next_at: Any) -> dict[str, Any] | None:
    """A ``when`` node's trigger in parts the client puts into words.

    No ``schedule`` in the config is a manual trigger. A schedule of an
    unknown kind is left out here; the save checks report it. ``nextRunAt``
    is ``next_at`` when it is whole epoch milliseconds, else ``None``, and
    always ``None`` for a manual trigger.
    """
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
    whole = isinstance(next_at, int) and not isinstance(next_at, bool) and next_at >= 0
    view["nextRunAt"] = next_at if whole else None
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
) -> dict:
    """A workflow as the apps read it.

    ``places`` is the layout's ``(col, row)`` per node id; ``problems`` the
    save checks as ``{level, nodeId, code, message}``; ``last_run`` any dict
    with the run's ``id``, ``status``, ``startedAt``, ``endedAt`` (a run view
    will do), cut to those four. ``live_run`` is the run view of the flow's
    newest run that is running or waiting (``liveRun``, independent of
    ``lastRun``, which may be a newer skipped run). ``next_runs`` maps a
    trigger's node id to the epoch milliseconds its schedule fires next
    (each trigger's ``nextRunAt``; ``None`` when not given).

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
    triggers = [
        trigger
        for item in wf.graph.nodes
        if item.kind == "when" and (trigger := _trigger_view(item, upcoming.get(item.id))) is not None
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
            }
            for wait in waits
            if wait.answered_at is None
        ],
    }
