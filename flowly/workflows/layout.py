"""Places a flow's steps: ``place`` on a grid, ``points`` on the plane the apps draw.

The agent never sends coordinates, and phones have no layout engine of their
own: they draw the places Core returns with every workflow view. So both
results are deterministic and compact.

``place`` gives ``(col, row)`` for every node.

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

``points`` gives the top left of every step's card, for a card of
``STEP_WIDTH`` by ``STEP_HEIGHT`` (an app's card is as tall as what it says).

- A step the owner placed stands where it was put.
- A step that follows none of those stands in its column, level with its
  parents: at their mean, with the steps that leave one parent by different
  ports fanned around it in port order. Steps of one column keep the grid's
  row order and stay ``PITCH_Y`` apart; those that press each other spread
  evenly around where they wanted to be, the others do not move. The steps
  of column 0 have no parent and stand one ``PITCH_Y`` below the other, the
  first at the origin, so a flow does not jump when something is added
  beside it.
- A step that follows a placed one, directly or through others, stands
  ``PITCH_X`` right of its rightmost parent and level with its parents: a
  branch goes on from where the owner put its head, never back in its column.
- A step the owner did not place never comes nearer than ``CLEARANCE`` to
  another step: it moves down until it does not.

Both are also called on drafts, which the save checks have not seen. A
draft may hold a cycle: wires that close one (back edges of a depth-first
walk that starts from the triggers, then the nodes nobody reaches, then the
rest, each in node order) are ignored, so they always terminate and place
every node. Columns are capped below the node count.
"""

from __future__ import annotations

from bisect import insort
from dataclasses import dataclass

from flowly.workflows.models import MAX_COORDINATE, Graph, Node, is_number, ports_of

STEP_WIDTH = 232
STEP_HEIGHT = 176
PITCH_X = 292
PITCH_Y = 236
CLEARANCE = 24

_WHITE, _GREY, _BLACK = 0, 1, 2
# Sums of places may fall short of an exact distance by a rounding error.
_EPSILON = 1e-6

# A wire by node position: (its order in the flow, source, port, target).
_Wire = tuple[int, int, str, int]


@dataclass(frozen=True)
class _Grid:
    """``place``'s answer by node position, with what it was read from."""

    columns: list[list[int]]  # the nodes of each column, in row order
    col: list[int]
    row: list[int]
    incoming: list[list[_Wire]]  # no wire that closes a cycle or enters a trigger
    outgoing: list[list[_Wire]]


def _port_rank(node: Node) -> dict[str, int]:
    return {port: rank for rank, port in enumerate(ports_of(node))}


def _grid(graph: Graph) -> _Grid:
    nodes = graph.nodes
    count = len(nodes)
    if count == 0:
        return _Grid([], [], [], [], [])
    index = {item.id: position for position, item in enumerate(nodes)}
    trigger = [item.kind == "when" for item in nodes]

    # Wires the layout follows: both ends known, not into a trigger.
    outgoing: list[list[_Wire]] = [[] for _ in range(count)]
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
    kept: list[list[_Wire]] = [[] for _ in range(count)]
    incoming: list[list[_Wire]] = [[] for _ in range(count)]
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

    def wire_key(wire: _Wire) -> tuple[int, int, int]:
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

    return _Grid(columns=columns, col=col, row=row, incoming=incoming, outgoing=kept)


def place(graph: Graph) -> dict[str, tuple[int, int]]:
    """``(col, row)`` for every node of ``graph``, keyed by node id."""
    grid = _grid(graph)
    return {item.id: (grid.col[i], grid.row[i]) for i, item in enumerate(graph.nodes)}


def _own_place(node: Node) -> tuple[float, float] | None:
    """Where the owner put a step; ``None`` for half a place, or one off the plane."""
    layout = node.layout or {}
    x, y = layout.get("x"), layout.get("y")
    if not is_number(x) or not is_number(y) or abs(x) > MAX_COORDINATE or abs(y) > MAX_COORDINATE:
        return None
    return float(x), float(y)


def _fan(node: Node, wires: list[_Wire]) -> dict[str, float]:
    """How far above or below ``node`` each of its ports in use leads, in port order."""
    rank = _port_rank(node)
    used = dict.fromkeys(wire[2] for wire in wires)
    ports = sorted(used, key=lambda port: rank.get(port, len(rank)))
    middle = (len(ports) - 1) / 2
    return {port: (slot - middle) * PITCH_Y for slot, port in enumerate(ports)}


def _spread(wanted: list[float]) -> list[float]:
    """The places nearest to ``wanted`` that keep its order, ``PITCH_Y`` apart or more.

    Steps that press each other form a block centred on what they wanted; a
    block grows only by the neighbours it runs into.
    """
    blocks: list[list[float]] = []  # [sum of what its steps want of the first one's place, steps]
    for index, value in enumerate(wanted):
        blocks.append([value - index * PITCH_Y, 1])
        while len(blocks) > 1 and blocks[-2][0] / blocks[-2][1] > blocks[-1][0] / blocks[-1][1]:
            total, size = blocks.pop()
            blocks[-1][0] += total
            blocks[-1][1] += size
    result: list[float] = []
    for total, size in blocks:
        for _ in range(int(size)):
            result.append(total / size + len(result) * PITCH_Y)
    return result


def _clear(x: float, y: float, taken: list[tuple[float, float]]) -> float:
    """The nearest ``y`` at or below the given one where a card at ``x`` is clear of ``taken``.

    ``taken`` holds ``(y, x)`` of the cards that stand, top first: past one of
    them, no card before it is in the way again.
    """
    for other_y, other_x in taken:
        if abs(other_x - x) < STEP_WIDTH + CLEARANCE - _EPSILON and (
            abs(other_y - y) < STEP_HEIGHT + CLEARANCE - _EPSILON
        ):
            y = other_y + STEP_HEIGHT + CLEARANCE
    return y


def points(graph: Graph) -> dict[str, tuple[float, float]]:
    """The top left of every step's card, keyed by node id."""
    grid = _grid(graph)
    nodes = graph.nodes
    where: dict[int, tuple[float, float]] = {}
    for i, item in enumerate(nodes):
        own = _own_place(item)
        if own is not None:
            where[i] = own
    taken = sorted((y, x) for x, y in where.values())

    # Steps that follow a placed one go last: the grid's steps do not make room for them.
    follows = [False] * len(nodes)
    following: list[int] = []
    fans = [_fan(item, wires) for item, wires in zip(nodes, grid.outgoing, strict=True)]
    placed = set(where)
    for value, members in enumerate(grid.columns):
        free: list[int] = []
        for i in members:
            if i in placed:
                continue
            if any(wire[1] in placed or follows[wire[1]] for wire in grid.incoming[i]):
                follows[i] = True
                following.append(i)
            else:
                free.append(i)
        if value == 0:
            wanted = [grid.row[i] * float(PITCH_Y) for i in free]
        else:
            wanted = [
                sum(where[source][1] + fans[source][port] for _, source, port, _ in grid.incoming[i])
                / len(grid.incoming[i])
                for i in free
            ]
        x = float(value * PITCH_X)
        lowest: float | None = None
        for i, y in zip(free, _spread(wanted), strict=True):
            if lowest is not None:
                y = max(y, lowest + PITCH_Y)
            y = _clear(x, y, taken)
            where[i] = (x, y)
            lowest = y
    # Columns stand clear of each other, so only now do the grid's steps count as in the way.
    taken = sorted((y, x) for x, y in where.values())
    for i in following:
        parents = [where[wire[1]] for wire in grid.incoming[i]]
        x = max(parent[0] for parent in parents) + PITCH_X
        y = _clear(x, sum(parent[1] for parent in parents) / len(parents), taken)
        where[i] = (x, y)
        insort(taken, (y, x))
    return {item.id: where[i] for i, item in enumerate(nodes)}
