"""Placing a flow's steps on a grid: ``(col, row)`` for every node."""

from __future__ import annotations

import random
import time
from typing import Any

from flowly.workflows.layout import place
from flowly.workflows.models import Graph, parse_graph

# ── helpers ─────────────────────────────────────────────────────────


def node(id: str, kind: str = "agent", **config: Any) -> dict[str, Any]:
    return {"id": id, "ref": id, "kind": kind, "name": "", "config": config}


def edge(source: str, target: str, port: str = "out", id: str | None = None) -> dict[str, Any]:
    return {"id": id or f"{source}-{port}-{target}", "from": source, "port": port, "to": target}


def graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> Graph:
    return parse_graph({"formatVersion": 1, "nodes": nodes, "edges": edges or [], "marks": []})


def line(count: int, *, kind: str = "agent") -> Graph:
    nodes = [node("n0", "when")] + [node(f"n{i}", kind) for i in range(1, count)]
    edges = [edge(f"n{i}", f"n{i + 1}") for i in range(count - 1)]
    return graph(nodes, edges)


def assert_well_formed(g: Graph, places: dict[str, tuple[int, int]]) -> None:
    """Every node placed once; no two share a cell; each column's rows are 0..k-1."""
    assert set(places) == {n.id for n in g.nodes}
    cells = list(places.values())
    assert len(set(cells)) == len(cells), "two nodes share a (col, row)"
    columns: dict[int, list[int]] = {}
    for col, row in cells:
        assert 0 <= col < len(g.nodes)
        columns.setdefault(col, []).append(row)
    for col, rows in columns.items():
        assert sorted(rows) == list(range(len(rows))), f"column {col} has a gap: {sorted(rows)}"


# ── the plan's cases ────────────────────────────────────────────────


def test_a_line_runs_left_to_right_on_row_zero():
    g = line(5)
    assert place(g) == {f"n{i}": (i, 0) for i in range(5)}


def test_a_checks_yes_sits_on_its_row_and_no_one_below():
    g = graph(
        [node("trig", "when"), node("chk", "check"), node("no_side"), node("yes_side")],
        [
            edge("trig", "chk"),
            # The "no" edge is listed first and its node comes later in node
            # order; port order still puts "yes" first.
            edge("chk", "no_side", "no"),
            edge("chk", "yes_side", "yes"),
        ],
    )
    places = place(g)
    assert places["chk"] == (1, 0)
    assert places["yes_side"] == (2, places["chk"][1])
    assert places["no_side"] == (2, places["chk"][1] + 1)


def test_an_asks_choices_follow_its_choice_order():
    g = graph(
        [node("t", "when"), node("ask", "ask", choices=[{"id": "send"}, {"id": "edit"}, {"id": "skip"}]),
         node("s"), node("k"), node("e")],
        [edge("t", "ask"), edge("ask", "k", "skip"), edge("ask", "s", "send"), edge("ask", "e", "edit")],
    )
    places = place(g)
    assert (places["s"], places["e"], places["k"]) == ((2, 0), (2, 1), (2, 2))


def test_shuffled_nodes_give_the_same_places_for_reachable_nodes():
    nodes = [
        node("t", "when"),
        node("read"),
        node("chk", "check"),
        node("draft"),
        node("ask", "ask", choices=[{"id": "send"}, {"id": "skip"}]),
        node("mail", "send"),
        node("log"),
        node("note"),
        node("fan_a"),
        node("fan_b"),
        node("join"),
    ]
    edges = [
        edge("t", "read"),
        edge("read", "chk"),
        edge("read", "fan_a"),
        edge("read", "fan_b"),
        edge("chk", "draft", "yes"),
        edge("chk", "log", "no"),
        edge("draft", "ask"),
        edge("ask", "mail", "send"),
        edge("ask", "note", "skip"),
        edge("fan_a", "join"),
        edge("fan_b", "join"),
    ]
    expected = place(graph(nodes, edges))
    rng = random.Random(7)
    for _ in range(25):
        shuffled = nodes[:]
        rng.shuffle(shuffled)
        assert place(graph(shuffled, edges)) == expected


def test_an_unknown_kind_is_placed_like_any_node():
    assert place(line(4, kind="hologram")) == place(line(4, kind="agent"))


# ── longest path, triggers, nodes nobody reaches ────────────────────


def test_the_column_is_the_longest_path_from_a_trigger():
    # t -> a -> b -> c and t -> c: c sits after b, not beside a.
    g = graph(
        [node("t", "when"), node("a"), node("b"), node("c")],
        [edge("t", "a"), edge("a", "b"), edge("b", "c"), edge("t", "c")],
    )
    assert place(g)["c"] == (3, 0)


def test_nodes_nobody_reaches_go_to_column_zero_after_the_triggers():
    g = graph(
        [node("lonely"), node("t1", "when"), node("a"), node("t2", "when"), node("orphan"), node("tail")],
        [edge("t1", "a"), edge("t2", "a"), edge("orphan", "tail")],
    )
    places = place(g)
    assert places["t1"] == (0, 0)
    assert places["t2"] == (0, 1)
    assert places["lonely"] == (0, 2)
    assert places["orphan"] == (0, 3)
    assert places["a"] == (1, 0)
    assert places["tail"] == (1, 1)
    assert_well_formed(g, places)


def test_a_trigger_stays_in_column_zero_even_with_a_wire_into_it():
    g = graph([node("t", "when"), node("a")], [edge("t", "a"), edge("a", "t")])
    assert place(g) == {"t": (0, 0), "a": (1, 0)}


def test_a_child_follows_its_parents_row():
    # Two branches: the lower branch's child must not jump above the upper's.
    g = graph(
        [node("t", "when"), node("low_child"), node("chk", "check"), node("up"), node("low"), node("up_child")],
        [
            edge("t", "chk"),
            edge("chk", "up", "yes"),
            edge("chk", "low", "no"),
            edge("low", "low_child"),
            edge("up", "up_child"),
        ],
    )
    places = place(g)
    assert places["up"] == (2, 0) and places["low"] == (2, 1)
    assert places["up_child"] == (3, 0) and places["low_child"] == (3, 1)


def test_an_empty_graph_places_nothing():
    assert place(graph([])) == {}


# ── drafts the save checks would refuse ─────────────────────────────


def test_a_cycle_terminates_and_every_node_is_placed():
    g = graph(
        [node("t", "when"), node("a"), node("b"), node("c"), node("loop_x"), node("loop_y"), node("self")],
        [
            edge("t", "a"),
            edge("a", "b"),
            edge("b", "c"),
            edge("c", "a"),  # back to a
            edge("loop_x", "loop_y"),  # a cycle nobody reaches
            edge("loop_y", "loop_x"),
            edge("self", "self"),  # a wire to itself
        ],
    )
    places = place(g)
    assert_well_formed(g, places)
    assert (places["t"], places["a"], places["b"], places["c"]) == ((0, 0), (1, 0), (2, 0), (3, 0))
    # The cycle nobody reaches is cut at its first node in node order.
    assert places["loop_x"][0] == 0 and places["loop_y"][0] == 1
    assert places["self"][0] == 0


def test_edges_on_unknown_ports_still_place_their_targets():
    g = graph(
        [node("t", "when"), node("chk", "check"), node("odd"), node("yes")],
        [edge("t", "chk"), edge("chk", "odd", "maybe"), edge("chk", "yes", "yes")],
    )
    places = place(g)
    assert places["yes"] == (2, 0) and places["odd"] == (2, 1)


def test_a_hundred_node_line_is_fast():
    g = line(100)
    started = time.perf_counter()
    places = place(g)
    elapsed = time.perf_counter() - started
    assert places["n99"] == (99, 0)
    assert elapsed < 0.05, f"placing 100 nodes took {elapsed * 1000:.1f} ms"


# ── properties over random graphs ───────────────────────────────────

KINDS_FOR_RANDOM = ("when", "agent", "check", "ask", "send", "code", "hologram")


def random_graph(rng: random.Random, *, acyclic: bool) -> Graph:
    count = rng.randint(1, 40)
    nodes = []
    for i in range(count):
        kind = rng.choice(KINDS_FOR_RANDOM)
        config: dict[str, Any] = {}
        if kind == "ask":
            config["choices"] = [{"id": c} for c in rng.sample(["go", "stop", "wait", "later"], rng.randint(1, 4))]
        nodes.append(node(f"n{i}", kind, **config))
    ports = {"check": ["yes", "no"], "ask": ["go", "stop", "wait", "later"]}
    edges = []
    for k in range(rng.randint(0, count * 2)):
        a, b = rng.randrange(count), rng.randrange(count)
        if acyclic:
            if a == b:
                continue
            a, b = min(a, b), max(a, b)
        kind = nodes[a]["kind"]
        port = rng.choice(ports.get(kind, ["out"]))
        edges.append(edge(f"n{a}", f"n{b}", port, id=f"e{k}"))
    rng.shuffle(nodes)
    return graph(nodes, edges)


def test_no_two_nodes_share_a_cell_on_random_graphs():
    rng = random.Random(20261214)
    for _ in range(200):
        g = random_graph(rng, acyclic=rng.random() < 0.5)
        places = place(g)
        assert_well_formed(g, places)
        assert place(g) == places  # deterministic


def test_columns_are_longest_paths_on_random_acyclic_graphs():
    rng = random.Random(1214)
    for _ in range(200):
        g = random_graph(rng, acyclic=True)
        places = place(g)
        for n in g.nodes:
            parents = [e.source for e in g.incoming(n.id)]
            if n.kind == "when" or not parents:
                assert places[n.id][0] == 0
            else:
                assert places[n.id][0] == 1 + max(places[p][0] for p in parents)
