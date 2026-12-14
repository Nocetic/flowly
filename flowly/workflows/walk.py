"""The walker: what a run does next, read from its graph copy and its steps.

Pure functions, no I/O. The engine calls ``plan`` after every change of a
run's state, writes the skips it names, starts the steps it names, and sets
the run's status when ``plan`` gives one.

Rules (design §D):

- The ``when`` that fired counts as done (it leaves on ``out`` unless its
  step's output says otherwise); every other ``when`` of the flow is skipped.
- An edge is dead when its source is skipped, or when its source is done
  and left on another port (``step.output.port``: a ``check`` gives ``yes``
  or ``no``, an ``ask`` the chosen choice's id, every other kind ``out``).
  An edge is live when its source is done and left on the edge's port.
  Any other source (pending, running, waiting, interrupted, failed, stopped)
  is not finished, so its edges are still open and block what they reach.
- A pending step whose incoming edges are all dead is skipped, and that
  carries on downstream. A step wired to nothing is skipped the same way.
- A pending step is ready when none of its incoming edges is open and at
  least one is live. Ready steps start in the graph's node order, at most
  ``limit`` minus the steps already running. Skips are never held back.
- A step of a kind this version does not know walks like any other step;
  its runner, not the walker, fails it with a reason.

``Plan.status`` describes the run once the engine has written ``skip``:

- ``done``: every step is done or skipped.
- ``None``: still moving: a step is running or ready to start.
- ``waiting``: nothing moves and a step waits for the owner (``waiting`` or
  ``interrupted``). A wait outranks a failure: its answer can still move
  the run.
- ``failed``: nothing moves and nothing waits. Normally a step failed; a
  stopped step, or a graph that cannot move at all (a cycle the save checks
  should have refused), is reported the same way so a run never hangs.

``plan`` never returns ``stopped``: stopping is the owner's act, and the
engine sets that status itself when it stops a run.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from flowly.workflows.models import (
    MAX_STEPS_AT_ONCE,
    OUT_PORT,
    Edge,
    Graph,
    GraphError,
    Step,
)

__all__ = ["Plan", "plan", "downstream"]

_WHEN = "when"
_DONE = "done"
_SKIPPED = "skipped"
_PENDING = "pending"
_RUNNING = "running"
_WAITS = frozenset({"waiting", "interrupted"})

_LIVE = "live"
_DEAD = "dead"
_OPEN = "open"


@dataclass(frozen=True)
class Plan:
    """What the engine does next.

    ``start``: steps to start now, in graph node order. ``skip``: steps to
    record as skipped now, in graph node order. ``status``: the run's status
    once ``skip`` is written, or ``None`` while it still moves.
    """

    start: tuple[str, ...]
    skip: tuple[str, ...]
    status: str | None


def _port(step: Step | None) -> str:
    if step is None or step.output is None:
        return OUT_PORT
    return step.output.port


def plan(
    graph: Graph,
    steps: Mapping[str, Step],
    *,
    fired: str,
    limit: int = MAX_STEPS_AT_ONCE,
) -> Plan:
    """The next move of a run.

    ``steps`` maps a node id to that node's latest attempt; a node with no
    entry is pending. ``fired`` is the id of the ``when`` that started the
    run; anything else raises ``GraphError("TRIGGER_UNKNOWN")``.
    """
    trigger = graph.node(fired)
    if trigger is None or trigger.kind != _WHEN:
        raise GraphError(
            "TRIGGER_UNKNOWN",
            f'The run was started by "{fired}", which is not a trigger of this flow.',
        )

    state: dict[str, str] = {}
    ports: dict[str, str] = {}
    skip: set[str] = set()
    for node in graph.nodes:
        step = steps.get(node.id)
        if node.kind == _WHEN:
            if node.id == fired:
                state[node.id] = _DONE
                ports[node.id] = (
                    _port(step) if step is not None and step.status == _DONE else OUT_PORT
                )
            else:
                state[node.id] = _SKIPPED
                if step is None or step.status != _SKIPPED:
                    skip.add(node.id)
            continue
        status = step.status if step is not None else _PENDING
        state[node.id] = status
        if status == _DONE:
            ports[node.id] = _port(step)

    incoming: dict[str, list[Edge]] = {node.id: [] for node in graph.nodes}
    for edge in graph.edges:
        if edge.target in incoming:
            incoming[edge.target].append(edge)

    def edge_state(edge: Edge) -> str:
        source = state.get(edge.source)
        if source == _SKIPPED:
            return _DEAD
        if source == _DONE:
            return _LIVE if edge.port == ports[edge.source] else _DEAD
        return _OPEN

    # Skips carry downstream: repeat until a pass skips nothing more. Each
    # pass only turns pending into skipped, so this ends within len(nodes) passes.
    changed = True
    while changed:
        changed = False
        for node in graph.nodes:
            if state[node.id] != _PENDING:
                continue
            if all(edge_state(edge) == _DEAD for edge in incoming[node.id]):
                state[node.id] = _SKIPPED
                skip.add(node.id)
                changed = True

    ready = [
        node.id
        for node in graph.nodes
        if state[node.id] == _PENDING
        and all(edge_state(edge) != _OPEN for edge in incoming[node.id])
    ]
    running = sum(1 for value in state.values() if value == _RUNNING)
    start = tuple(ready[: max(0, limit - running)])
    skipped = tuple(node.id for node in graph.nodes if node.id in skip)

    if all(value in (_DONE, _SKIPPED) for value in state.values()):
        status: str | None = "done"
    elif running or ready:
        status = None
    elif any(value in _WAITS for value in state.values()):
        status = "waiting"
    else:
        status = "failed"
    return Plan(start=start, skip=skipped, status=status)


def downstream(graph: Graph, node_id: str) -> tuple[str, ...]:
    """Every step reachable from ``node_id`` along any port, each once, in graph node order.

    ``node_id`` itself is never listed, even when a cycle leads back to it.
    An id that is not in the graph raises ``GraphError("NODE_UNKNOWN")``.
    """
    if graph.node(node_id) is None:
        raise GraphError("NODE_UNKNOWN", f'There is no step "{node_id}" in this flow.')
    outgoing: dict[str, list[str]] = {}
    for edge in graph.edges:
        outgoing.setdefault(edge.source, []).append(edge.target)
    seen: set[str] = set()
    frontier = [node_id]
    while frontier:
        current = frontier.pop()
        for target in outgoing.get(current, ()):
            if target != node_id and target not in seen:
                seen.add(target)
                frontier.append(target)
    return tuple(node.id for node in graph.nodes if node.id in seen)
