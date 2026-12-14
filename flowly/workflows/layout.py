"""Places a flow's steps on a grid: ``(col, row)`` for every node.

The agent never sends coordinates, and phones have no layout engine of their
own: they draw the places Core returns with every workflow view. So the
result is deterministic and compact.

- ``col`` is the longest path from a root: a trigger (``when``), or a node
  no wire reaches. Triggers always sit in column 0; a wire into one is not
  followed.
- Rows in column 0: the triggers in node order, then the nodes nobody
  reaches, in node order.
- Rows in any other column follow the parents: by the row of the parent
  that ranks highest, then the order of the port the wire leaves from
  (``ports_of``: a check's ``yes`` before its ``no``, an ask's choices in
  their order), then the order of the wire in the flow, then node order.
- A column's rows are always ``0 .. k-1``, with no empty row between nodes.

``place`` is also called on drafts, which the save checks have not seen. A
draft may hold a cycle: wires that close one (back edges of a depth-first
walk that starts from the triggers, then the nodes nobody reaches, then the
rest, each in node order) are ignored, so it always terminates and places
every node. Columns are capped below the node count.
"""

from __future__ import annotations

from flowly.workflows.models import Graph, Node, ports_of

_WHITE, _GREY, _BLACK = 0, 1, 2


def _port_rank(node: Node) -> dict[str, int]:
    return {port: rank for rank, port in enumerate(ports_of(node))}


def place(graph: Graph) -> dict[str, tuple[int, int]]:
    """``(col, row)`` for every node of ``graph``, keyed by node id."""
    nodes = graph.nodes
    count = len(nodes)
    if count == 0:
        return {}
    index = {item.id: position for position, item in enumerate(nodes)}
    trigger = [item.kind == "when" for item in nodes]

    # Wires the layout follows: both ends known, not into a trigger.
    # Each is (edge order, source, port, target).
    outgoing: list[list[tuple[int, int, str, int]]] = [[] for _ in range(count)]
    reached = [False] * count
    for order, item in enumerate(graph.edges):
        source = index.get(item.source)
        target = index.get(item.target)
        if source is None or target is None or trigger[target]:
            continue
        outgoing[source].append((order, source, item.port, target))
        reached[target] = True

    # Depth-first walk; wires into a node still on the walk close a cycle.
    starts = (
        [i for i in range(count) if trigger[i]]
        + [i for i in range(count) if not trigger[i] and not reached[i]]
        + [i for i in range(count) if not trigger[i] and reached[i]]
    )
    colour = [_WHITE] * count
    finished: list[int] = []
    kept: list[list[tuple[int, int, str, int]]] = [[] for _ in range(count)]
    incoming: list[list[tuple[int, int, str, int]]] = [[] for _ in range(count)]
    for start in starts:
        if colour[start] != _WHITE:
            continue
        colour[start] = _GREY
        stack: list[tuple[int, int]] = [(start, 0)]
        while stack:
            current, next_wire = stack[-1]
            wires = outgoing[current]
            if next_wire == len(wires):
                colour[current] = _BLACK
                finished.append(current)
                stack.pop()
                continue
            stack[-1] = (current, next_wire + 1)
            wire = wires[next_wire]
            target = wire[3]
            if colour[target] == _GREY:
                continue
            kept[current].append(wire)
            incoming[target].append(wire)
            if colour[target] == _WHITE:
                colour[target] = _GREY
                stack.append((target, 0))

    # Longest path over the kept wires, in topological order.
    col = [0] * count
    for current in reversed(finished):
        for _, _, _, target in kept[current]:
            col[target] = max(col[target], col[current] + 1)
    last = count - 1
    col = [min(value, last) for value in col]

    columns: list[list[int]] = [[] for _ in range(max(col) + 1)]
    for position, value in enumerate(col):
        columns[value].append(position)

    row = [0] * count
    ranks: dict[int, dict[str, int]] = {}

    def wire_key(wire: tuple[int, int, str, int]) -> tuple[int, int, int]:
        order, source, port, _ = wire
        rank = ranks.get(source)
        if rank is None:
            rank = ranks[source] = _port_rank(nodes[source])
        return (row[source], rank.get(port, len(rank)), order)

    for value, members in enumerate(columns):
        if value == 0:
            members.sort(key=lambda i: (0 if trigger[i] else 1, i))
        else:
            members.sort(key=lambda i: (min(wire_key(w) for w in incoming[i]), i))
        for position, member in enumerate(members):
            row[member] = position

    return {nodes[i].id: (col[i], row[i]) for i in range(count)}
