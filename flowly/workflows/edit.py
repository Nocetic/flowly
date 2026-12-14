"""Edit ops on a flow's graph, and building a graph from the agent's ordered steps.

``apply_ops`` is the one way a graph changes, for the apps and the agent
alike. It is pure: it works on a copy of the graph's wire form, applies every
op in order and returns a new ``Graph``; when any op is refused nothing is
applied and the input is untouched. The result is read back through
``parse_graph``, so it always holds the graph's shape and limits. Whether the
flow can run (no cycle, references that resolve, ports that still exist after
an ``ask``'s choices change) is the save checks' job: a draft may be mid-edit.

Ops address a step by its ``ref`` or, failing that, by its ``id``::

    {"op": "add", "ref"?, "kind", "name"?, "config"?, "after"?, "port"?}
    {"op": "update", "step", "config"?, "name"?, "ref"?}   # config keys merge; null deletes
    {"op": "remove", "step"}                                 # its connections go too
    {"op": "connect", "from", "port"?, "to"}
    {"op": "disconnect", "from", "port"?, "to"}              # no port: every port between them
    {"op": "move", "step", "x", "y"}                         # the apps only, never the agent

``graph_from_steps`` builds a new flow from the agent's steps in order; a
step with no ``after`` follows the one before it.

Ports and choice ids are short plain ids (``ID_PATTERN``: letters, digits,
``-`` or ``_``, at most 64). An ``ask`` choice given as a bare string is
stored as ``{"id", "label"}``: the string is its label, and its id is the
string itself when that is already a plain id, else a slug of it
(``choice_id``), unique within the ask. A way out may be named by its
choice's label as well as by its id. ``with_choice_ids`` does the same for a
whole graph that did not come through these edits.
"""

from __future__ import annotations

import json
import math
import re
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any

from flowly.workflows.models import (
    FORMAT_VERSION,
    ID_PATTERN,
    KINDS,
    MAX_NODES,
    REF_PATTERN,
    Graph,
    GraphError,
    Node,
    ask_choices,
    graph_json,
    parse_graph,
    ports_of,
)
from flowly.workflows.refs import REFERENCE_PATTERN

MAX_OPS = 200
OPS = ("add", "update", "remove", "connect", "disconnect", "move")
BY_AGENT = "agent"
TRIGGER_KIND = "when"
START_REF = "start"

_OP_KEYS: dict[str, frozenset[str]] = {
    "add": frozenset({"op", "ref", "kind", "name", "config", "after", "port"}),
    "update": frozenset({"op", "step", "config", "name", "ref"}),
    "remove": frozenset({"op", "step"}),
    "connect": frozenset({"op", "from", "port", "to"}),
    "disconnect": frozenset({"op", "from", "port", "to"}),
    "move": frozenset({"op", "step", "x", "y"}),
}
_STEP_KEYS = frozenset({"ref", "kind", "config", "name", "after", "port"})
_NODE_ID = re.compile(r"^n(\d+)$")
_EDGE_ID = re.compile(r"^e(\d+)$")
ASK_KIND = "ask"
_MAX_ID_CHARS = 64
_SLUG_FALLBACK = "choice"
_NOT_SLUG = re.compile(r"[^a-z0-9]+")
# Letters NFKD does not take apart into a base letter and a mark.
_FOLD = str.maketrans({"ı": "i", "ß": "ss", "ø": "o", "Ø": "o", "æ": "ae", "Æ": "ae",
                       "œ": "oe", "Œ": "oe", "đ": "d", "Đ": "d", "ł": "l", "Ł": "l"})
_PLAIN_ID = "letters, digits, '-' or '_', at most 64 characters"


class EditError(ValueError):
    """An edit or a list of steps that cannot be applied.

    ``code`` is stable and read by the apps and the agent; ``message`` is a
    plain sentence a person can act on.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _is_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
    )


def _kinds_text() -> str:
    return ", ".join(KINDS)


def _ports_text(ports: tuple[str, ...]) -> str:
    return ", ".join(f'"{port}"' for port in ports if ID_PATTERN.match(port)) or "none"


def choice_id(label: str, taken: Iterable[str]) -> str:
    """The id a bare-string ask choice gets: ``label`` itself when it is a free plain id,
    else a lowercase ASCII slug of it (``"Yes, send it"`` → ``yes-send-it``; ``choice``
    when nothing is left), with ``-2``, ``-3``… when that is taken. Always a plain id
    of at most 64 characters; the same label and ids taken give the same id."""
    used = set(taken)
    text = label.strip()
    if ID_PATTERN.match(text) and text not in used:
        return text
    folded = unicodedata.normalize("NFKD", text.translate(_FOLD))
    ascii_text = folded.encode("ascii", "ignore").decode("ascii").lower()
    base = _NOT_SLUG.sub("-", ascii_text).strip("-")[:_MAX_ID_CHARS].strip("-") or _SLUG_FALLBACK
    candidate, k = base, 2
    while candidate in used:
        suffix = f"-{k}"
        candidate = base[: _MAX_ID_CHARS - len(suffix)].rstrip("-") + suffix
        k += 1
    return candidate


def _choices_with_ids(choices: Any, where: str) -> Any:
    """An ask's ``choices`` with every bare string made ``{"id", "label"}``.

    A choice whose given id is not a plain id raises ``CHOICES_INVALID``.
    Anything else that cannot be a choice is left for the save checks.
    """
    if not isinstance(choices, list):
        return choices
    given: set[str] = set()
    for entry in choices:
        if isinstance(entry, dict) and isinstance(entry.get("id"), str):
            if not ID_PATTERN.match(entry["id"].strip()):
                raise EditError(
                    "CHOICES_INVALID",
                    f"{where}: a choice's id is {_PLAIN_ID}; put longer words in its label.",
                )
            given.add(entry["id"].strip())
    result: list[Any] = []
    for entry in choices:
        if isinstance(entry, str) and entry.strip():
            label = entry.strip()
            made = choice_id(label, given)
            given.add(made)
            result.append({"id": made, "label": label})
        else:
            result.append(entry)
    return result


def _with_choice_ids(kind: Any, config: dict[str, Any], where: str) -> dict[str, Any]:
    if kind != ASK_KIND or "choices" not in config:
        return config
    return {**config, "choices": _choices_with_ids(config["choices"], where)}


def _next_id(pattern: re.Pattern[str], prefix: str, taken: set[str]) -> str:
    """``<prefix><k>`` with ``k`` one past the highest number already used that way."""
    highest = 0
    for value in taken:
        match = pattern.match(value)
        if match:
            highest = max(highest, int(match.group(1)))
    k = highest + 1
    while f"{prefix}{k}" in taken:
        k += 1
    return f"{prefix}{k}"


def _free_ref(base: str, taken: set[str]) -> str:
    """``base`` when free, else ``base_2``, ``base_3``…"""
    if base not in taken:
        return base
    k = 2
    while f"{base}_{k}" in taken:
        k += 1
    return f"{base}_{k}"


def _rename_refs(value: Any, old: str, new: str) -> Any:
    """``value`` with every ``{{old}}`` / ``{{old.field}}`` in any string naming ``new``.

    Only references in the sense of ``flowly.workflows.refs`` are touched; the
    spacing inside the braces and every other ``{{…}}`` stay as they are.
    """
    if isinstance(value, str):

        def swap(match: re.Match[str]) -> str:
            if match["ref"] != old:
                return match[0]
            start = match.start("ref") - match.start(0)
            end = match.end("ref") - match.start(0)
            return match[0][:start] + new + match[0][end:]

        return REFERENCE_PATTERN.sub(swap, value)
    if isinstance(value, dict):
        return {key: _rename_refs(item, old, new) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_rename_refs(item, old, new) for item in value]
    return value


def _as_node(raw: dict[str, Any]) -> Node:
    return Node(
        id=raw["id"],
        ref=raw["ref"],
        kind=raw["kind"],
        name=raw.get("name", ""),
        config=raw.get("config", {}),
    )


def _finish(wire: dict[str, Any]) -> Graph:
    """Read a draft back as a graph: plain JSON, then ``parse_graph``'s shape and limits."""
    try:
        text = json.dumps(wire, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise EditError("GRAPH_INVALID", "The flow holds a value that is not plain JSON.") from exc
    try:
        return parse_graph(text)
    except GraphError as exc:
        raise EditError(exc.code, exc.message) from exc


class _Draft:
    """The wire form of a graph being edited. Every method raises ``EditError``.

    ``invalid`` is the code of a malformed request (``OP_INVALID`` for ops,
    ``STEP_INVALID`` for a list of steps).
    """

    def __init__(self, wire: dict[str, Any], *, invalid: str = "OP_INVALID") -> None:
        self.wire = wire
        self.nodes: list[dict[str, Any]] = wire["nodes"]
        self.edges: list[dict[str, Any]] = wire["edges"]
        self.invalid = invalid

    # ── lookups ──

    def find(self, address: Any, where: str, what: str = "step") -> dict[str, Any]:
        if not isinstance(address, str) or not address:
            raise EditError("OP_INVALID", f"{where}: {what} must name a step by its short name or id.")
        for item in self.nodes:
            if item["ref"] == address:
                return item
        for item in self.nodes:
            if item["id"] == address:
                return item
        raise EditError("STEP_UNKNOWN", f'{where}: there is no step "{address}" in the flow.')

    def refs(self) -> set[str]:
        return {item["ref"] for item in self.nodes}

    def check_new_ref(self, ref: Any, where: str) -> str:
        if not isinstance(ref, str) or not REF_PATTERN.match(ref):
            raise EditError(
                "REF_INVALID",
                f"{where}: a step's short name is a lowercase letter, then up to 39 lowercase "
                "letters, digits or '_'.",
            )
        if ref in self.refs():
            raise EditError("REF_TAKEN", f'{where}: another step is already called "{ref}".')
        return ref

    def port_named(self, source: dict[str, Any], port: Any, where: str) -> str:
        """``port`` as an id: an ask's choice may be named by its label. ``self.invalid``
        when it is neither a label nor a plain id (the port itself is never echoed)."""
        if not isinstance(port, str) or not port:
            raise EditError(self.invalid, f"{where}: the port must be the name of a way out.")
        if source["kind"] == ASK_KIND and port not in ports_of(_as_node(source)):
            named = [
                choice["id"]
                for choice in ask_choices(_as_node(source))
                if choice["label"] == port.strip()
            ]
            if len(named) == 1:
                return named[0]
        if not ID_PATTERN.match(port):
            raise EditError(
                self.invalid,
                f'{where}: a way out of step "{source["ref"]}" is named with {_PLAIN_ID}.',
            )
        return port

    def port_from(self, source: dict[str, Any], port: Any, where: str) -> str:
        """The port an edge leaves ``source`` from: ``port``, or its only port when none is named."""
        ports = ports_of(_as_node(source))
        if port is None:
            if len(ports) == 1:
                return ports[0]
            raise EditError(
                "PORT_NEEDED",
                f'{where}: step "{source["ref"]}" has several ways out ({_ports_text(ports)}); '
                "say which one.",
            )
        port = self.port_named(source, port, where)
        if port not in ports:
            raise EditError(
                "PORT_UNKNOWN",
                f'{where}: step "{source["ref"]}" has no way out called "{port}"; '
                f"it has {_ports_text(ports)}.",
            )
        return port

    # ── changes ──

    def add_node(
        self, *, ref: str, kind: str, name: str, config: dict[str, Any], where: str
    ) -> dict[str, Any]:
        item = {
            "id": _next_id(_NODE_ID, "n", {node["id"] for node in self.nodes}),
            "ref": ref,
            "kind": kind,
            "name": name,
            "config": _with_choice_ids(kind, _json_copy(config), where),
        }
        self.nodes.append(item)
        return item

    def connect(self, source: dict[str, Any], port: Any, target: dict[str, Any], where: str) -> None:
        resolved = self.port_from(source, port, where)
        if target["kind"] == TRIGGER_KIND:
            raise EditError(
                "TRIGGER_HAS_INPUT",
                f'{where}: step "{target["ref"]}" starts the flow; nothing leads into it.',
            )
        for item in self.edges:
            if item["from"] == source["id"] and item["port"] == resolved and item["to"] == target["id"]:
                raise EditError(
                    "EDGE_EXISTS",
                    f'{where}: "{source["ref"]}" already leads to "{target["ref"]}" that way.',
                )
        self.edges.append(
            {
                "id": _next_id(_EDGE_ID, "e", {edge["id"] for edge in self.edges}),
                "from": source["id"],
                "port": resolved,
                "to": target["id"],
            }
        )

    def rename(self, item: dict[str, Any], new: str) -> None:
        old = item["ref"]
        item["ref"] = new
        for node in self.nodes:
            config = _rename_refs(node.get("config") or {}, old, new)
            if node["kind"] == "check" and config.get("ref") == old:
                config["ref"] = new
            node["config"] = config


def _json_copy(value: Any) -> Any:
    """A deep copy of plain JSON (dicts, lists and scalars; tuples become lists)."""
    if isinstance(value, dict):
        return {key: _json_copy(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_copy(item) for item in value]
    return value


# ── ops ─────────────────────────────────────────────────────────────


def _op_add(draft: _Draft, op: dict[str, Any], where: str, by: str) -> None:
    kind = op.get("kind")
    if kind not in KINDS:
        raise EditError("KIND_UNKNOWN", f"{where}: a new step's kind is one of {_kinds_text()}.")
    if "ref" in op and op["ref"] is not None:
        ref = draft.check_new_ref(op["ref"], where)
    else:
        ref = _free_ref(kind, draft.refs())
    name = op.get("name", "")
    if name is None:
        name = ""
    if not isinstance(name, str):
        raise EditError("OP_INVALID", f"{where}: a step's name must be text.")
    config = op.get("config", {})
    if config is None:
        config = {}
    if not isinstance(config, dict):
        raise EditError("OP_INVALID", f"{where}: a step's settings must be an object.")
    after = op.get("after")
    port = op.get("port")
    if after is None:
        if port is not None:
            raise EditError("OP_INVALID", f"{where}: a port needs the step it leaves from (after).")
        draft.add_node(ref=ref, kind=kind, name=name, config=config, where=where)
        return
    source = draft.find(after, where, "after")
    if kind == TRIGGER_KIND:
        raise EditError(
            "TRIGGER_HAS_INPUT",
            f"{where}: a {TRIGGER_KIND} step starts the flow; it cannot come after another step.",
        )
    draft.port_from(source, port, where)
    target = draft.add_node(ref=ref, kind=kind, name=name, config=config, where=where)
    draft.connect(source, port, target, where)


def _op_update(draft: _Draft, op: dict[str, Any], where: str, by: str) -> None:
    item = draft.find(op.get("step"), where)
    if not any(key in op for key in ("config", "name", "ref")):
        raise EditError("OP_INVALID", f"{where}: say what to change: config, name or ref.")
    if "config" in op:
        changes = op["config"]
        if not isinstance(changes, dict):
            raise EditError("OP_INVALID", f"{where}: a step's settings must be an object.")
        config = dict(item.get("config") or {})
        for key, value in changes.items():
            if not isinstance(key, str):
                raise EditError("OP_INVALID", f"{where}: setting names must be text.")
            if value is None:
                config.pop(key, None)
            else:
                config[key] = _json_copy(value)
        if "choices" in changes:
            config = _with_choice_ids(item["kind"], config, where)
        item["config"] = config
    if "name" in op:
        name = op["name"]
        if name is None:
            name = ""
        if not isinstance(name, str):
            raise EditError("OP_INVALID", f"{where}: a step's name must be text.")
        item["name"] = name
    if "ref" in op and op["ref"] != item["ref"]:
        draft.rename(item, draft.check_new_ref(op["ref"], where))


def _op_remove(draft: _Draft, op: dict[str, Any], where: str, by: str) -> None:
    item = draft.find(op.get("step"), where)
    draft.nodes[:] = [node for node in draft.nodes if node is not item]
    draft.edges[:] = [
        edge for edge in draft.edges if edge["from"] != item["id"] and edge["to"] != item["id"]
    ]


def _op_connect(draft: _Draft, op: dict[str, Any], where: str, by: str) -> None:
    source = draft.find(op.get("from"), where, "from")
    target = draft.find(op.get("to"), where, "to")
    draft.connect(source, op.get("port"), target, where)


def _op_disconnect(draft: _Draft, op: dict[str, Any], where: str, by: str) -> None:
    source = draft.find(op.get("from"), where, "from")
    target = draft.find(op.get("to"), where, "to")
    port = op.get("port")
    if port is not None:
        port = draft.port_named(source, port, where)

    def matches(edge: dict[str, Any]) -> bool:
        return (
            edge["from"] == source["id"]
            and edge["to"] == target["id"]
            and (port is None or edge["port"] == port)
        )

    kept = [edge for edge in draft.edges if not matches(edge)]
    if len(kept) == len(draft.edges):
        how = f' from "{port}"' if port is not None else ""
        raise EditError(
            "EDGE_UNKNOWN",
            f'{where}: "{source["ref"]}" does not lead to "{target["ref"]}"{how}.',
        )
    draft.edges[:] = kept


def _op_move(draft: _Draft, op: dict[str, Any], where: str, by: str) -> None:
    if by == BY_AGENT:
        raise EditError(
            "MOVE_NOT_ALLOWED",
            f"{where}: the agent does not place steps; Flowly places them, and the owner may move them.",
        )
    item = draft.find(op.get("step"), where)
    x, y = op.get("x"), op.get("y")
    if not _is_number(x) or not _is_number(y):
        raise EditError("OP_INVALID", f"{where}: a place needs x and y as numbers.")
    layout = dict(item.get("layout") or {})
    layout["x"] = x
    layout["y"] = y
    item["layout"] = layout


_HANDLERS: dict[str, Callable[[_Draft, dict[str, Any], str, str], None]] = {
    "add": _op_add,
    "update": _op_update,
    "remove": _op_remove,
    "connect": _op_connect,
    "disconnect": _op_disconnect,
    "move": _op_move,
}


def apply_ops(graph: Graph, ops: list[dict[str, Any]], *, by: str) -> Graph:
    """``graph`` with ``ops`` applied in order, as a new graph; all or none.

    ``by`` is who edits (``"agent"`` or ``"owner"``); the agent may not
    ``move``. Raises ``EditError`` with ``OPS_INVALID``, ``TOO_MANY_OPS``,
    ``OP_INVALID``, ``OP_UNKNOWN``, ``STEP_UNKNOWN``, ``KIND_UNKNOWN``,
    ``KIND_FIXED``, ``REF_INVALID``, ``REF_TAKEN``, ``PORT_NEEDED``,
    ``PORT_UNKNOWN``, ``CHOICES_INVALID``, ``EDGE_EXISTS``, ``EDGE_UNKNOWN``, ``TRIGGER_HAS_INPUT``,
    ``MOVE_NOT_ALLOWED``, or a ``parse_graph`` code (``TOO_MANY_NODES``,
    ``TASK_TOO_LONG``, ``GRAPH_TOO_LARGE``, ``GRAPH_INVALID``…) when the
    result breaks the graph's limits.
    """
    if not isinstance(by, str) or not by:
        raise EditError("OPS_INVALID", "An edit must say who makes it.")
    if not isinstance(ops, list):
        raise EditError("OPS_INVALID", "The changes must be a list.")
    if len(ops) > MAX_OPS:
        raise EditError("TOO_MANY_OPS", f"One edit holds at most {MAX_OPS} changes; split it.")
    draft = _Draft(_json_copy(graph_json(graph)))
    for index, op in enumerate(ops):
        where = f"Change {index + 1}"
        if not isinstance(op, dict):
            raise EditError("OP_INVALID", f"{where} is not an object.")
        name = op.get("op")
        if name not in _HANDLERS:
            raise EditError("OP_UNKNOWN", f"{where}: op is one of {', '.join(OPS)}.")
        if name == "update" and "kind" in op:
            raise EditError(
                "KIND_FIXED",
                f"{where}: a step's kind cannot change; remove it and add a new step.",
            )
        for key in op:
            if key not in _OP_KEYS[name]:
                raise EditError("OP_INVALID", f'{where}: "{name}" does not take "{key}".')
        _HANDLERS[name](draft, op, where, by)
    return _finish(draft.wire)


# ── building from steps ─────────────────────────────────────────────


def _step_after(raw: dict[str, Any], where: str) -> list[str] | None:
    after = raw.get("after")
    if after is None:
        return None
    names = [after] if isinstance(after, str) else after
    if not isinstance(names, list) or not names or not all(
        isinstance(name, str) and name for name in names
    ):
        raise EditError(
            "STEP_INVALID",
            f"{where}: after names an earlier step, or a list of earlier steps.",
        )
    if len(set(names)) != len(names):
        raise EditError("STEP_INVALID", f"{where}: after names the same step twice.")
    return names


def graph_from_steps(steps: list[dict[str, Any]]) -> Graph:
    """A new flow from the agent's steps, in order.

    Each step is ``{"ref", "kind", "config"?, "name"?, "after"?, "port"?}``;
    ``after`` is one earlier step's ref or a list of them, and ``port`` the way
    out of each of those steps (needed after a step with several). A step with
    no ``after`` follows the one before it; a ``when`` with no ``after`` stands
    alone. When the first step is not a ``when``, a manual ``when`` called
    ``start`` is put before it. Ids are ``n1``… and ``e1``… in order.

    Raises ``EditError`` with ``STEPS_INVALID``, ``STEP_INVALID``,
    ``REF_INVALID``, ``REF_TAKEN``, ``KIND_UNKNOWN``, ``STEP_ORDER``,
    ``STEP_UNKNOWN``, ``PORT_NEEDED``, ``PORT_UNKNOWN``, ``CHOICES_INVALID``,
    ``TRIGGER_HAS_INPUT``, or a ``parse_graph`` code (``TOO_MANY_NODES``, ``TASK_TOO_LONG``…).
    """
    if not isinstance(steps, list) or not steps:
        raise EditError("STEPS_INVALID", "A flow needs a list of at least one step.")
    if len(steps) > MAX_NODES:
        raise EditError("TOO_MANY_NODES", f"A flow holds at most {MAX_NODES} steps.")

    all_refs: list[Any] = []
    for index, raw in enumerate(steps):
        where = f"Step {index + 1}"
        if not isinstance(raw, dict):
            raise EditError("STEP_INVALID", f"{where} is not an object.")
        for key in raw:
            if key not in _STEP_KEYS:
                raise EditError(
                    "STEP_INVALID",
                    f'{where}: a step does not take "{key}"; it takes '
                    "ref, kind, config, name, after and port.",
                )
        all_refs.append(raw.get("ref"))

    draft = _Draft(
        {"formatVersion": FORMAT_VERSION, "nodes": [], "edges": [], "marks": []}, invalid="STEP_INVALID"
    )
    first = steps[0]
    if first.get("kind") != TRIGGER_KIND and first.get("after") is None:
        planned = {ref for ref in all_refs if isinstance(ref, str)}
        start = draft.add_node(
            ref=_free_ref(START_REF, planned), kind=TRIGGER_KIND, name="", config={}, where="Start"
        )
        previous: dict[str, Any] | None = start
    else:
        previous = None

    defined: dict[str, dict[str, Any]] = {}
    for index, raw in enumerate(steps):
        where = f"Step {index + 1}"
        ref = draft.check_new_ref(raw.get("ref"), where)
        where = f'Step {index + 1} ("{ref}")'
        kind = raw.get("kind")
        if kind not in KINDS:
            raise EditError("KIND_UNKNOWN", f"{where}: a step's kind is one of {_kinds_text()}.")
        name = raw.get("name", "")
        if name is None:
            name = ""
        if not isinstance(name, str):
            raise EditError("STEP_INVALID", f"{where}: a step's name must be text.")
        config = raw.get("config", {})
        if config is None:
            config = {}
        if not isinstance(config, dict):
            raise EditError("STEP_INVALID", f"{where}: a step's settings must be an object.")
        port = raw.get("port")
        if port is not None and (not isinstance(port, str) or not port):
            raise EditError("STEP_INVALID", f"{where}: the port must be the name of a way out.")

        after = _step_after(raw, where)
        sources: list[dict[str, Any]] = []
        if after is not None:
            for name_after in after:
                if name_after in defined:
                    sources.append(defined[name_after])
                elif name_after in all_refs:
                    raise EditError(
                        "STEP_ORDER",
                        f'{where}: after names "{name_after}", which does not come before it; '
                        "list steps in the order they run.",
                    )
                else:
                    raise EditError("STEP_UNKNOWN", f'{where}: there is no step "{name_after}".')
        elif kind != TRIGGER_KIND and previous is not None:
            sources.append(previous)
        elif port is not None:
            raise EditError("STEP_INVALID", f"{where}: a port needs the step it leaves from (after).")

        if kind == TRIGGER_KIND and sources:
            raise EditError(
                "TRIGGER_HAS_INPUT",
                f"{where}: a {TRIGGER_KIND} step starts the flow; it cannot come after another step.",
            )
        for source in sources:
            draft.port_from(source, port, where)
        item = draft.add_node(ref=ref, kind=kind, name=name, config=config, where=where)
        for source in sources:
            draft.connect(source, port, item, where)
        defined[ref] = item
        previous = item

    return _finish(draft.wire)


def with_choice_ids(graph: Graph) -> Graph:
    """``graph`` with every ask's bare-string choices made ``{"id", "label"}`` as the
    edits make them, for a whole graph that did not come through them (a flow
    created from a graph). An edge that left an ask from a bare choice's text
    now leaves from that choice's id. Raises ``EditError("CHOICES_INVALID")``
    for a choice whose given id is not a plain id. A graph with no bare
    choice comes back equal.
    """
    wire = _json_copy(graph_json(graph))
    for index, item in enumerate(wire["nodes"]):
        config = item.get("config")
        if item.get("kind") != ASK_KIND or not isinstance(config, dict):
            continue
        before = config.get("choices")
        item["config"] = _with_choice_ids(ASK_KIND, config, f'Step {index + 1} ("{item["ref"]}")')
        after = item["config"].get("choices")
        if not isinstance(before, list) or before == after:
            continue
        renamed = {
            old.strip(): new["id"]
            for old, new in zip(before, after, strict=True)
            if isinstance(old, str) and isinstance(new, dict)
        }
        for wire_edge in wire["edges"]:
            if wire_edge["from"] == item["id"] and wire_edge["port"] in renamed:
                wire_edge["port"] = renamed[wire_edge["port"]]
    return _finish(wire)
