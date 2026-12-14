"""The walker: which steps of a run start, which are skipped, and when a run ends."""

from __future__ import annotations

import pytest

from flowly.workflows.models import (
    MAX_STEPS_AT_ONCE,
    Edge,
    Graph,
    GraphError,
    Node,
    Step,
    StepOutput,
)
from flowly.workflows.walk import Plan, downstream, plan


def g(*wires: str, **kinds: str) -> Graph:
    """A graph from wires like ``"a>b"`` or ``"b.yes>c"``; a bare ``"x"`` is a lone step.

    Nodes keep the order they first appear in. A node whose id starts with
    ``w`` is a ``when``; any other is an ``agent`` unless ``kinds`` names it.
    """
    order: list[str] = []
    edges: list[Edge] = []

    def see(node_id: str) -> None:
        if node_id not in order:
            order.append(node_id)

    for wire in wires:
        if ">" not in wire:
            see(wire)
            continue
        left, target = wire.split(">")
        source, _, port = left.partition(".")
        see(source)
        see(target)
        edges.append(
            Edge(id=f"e{len(edges) + 1}", source=source, port=port or "out", target=target)
        )
    nodes = tuple(
        Node(
            id=node_id,
            ref=node_id,
            kind=kinds.get(node_id, "when" if node_id.startswith("w") else "agent"),
            name=node_id.upper(),
            config={},
        )
        for node_id in order
    )
    return Graph(format_version=1, nodes=nodes, edges=tuple(edges))


def st(node_id: str, status: str, port: str | None = None) -> Step:
    output = StepOutput(text=f"{node_id} said", port=port) if port is not None else None
    if status == "done" and output is None:
        output = StepOutput(text=f"{node_id} said")
    return Step(run_id="r1", node_id=node_id, status=status, output=output)


def steps(*items: Step) -> dict[str, Step]:
    return {item.node_id: item for item in items}


# ── the rules ───────────────────────────────────────────────────────


def test_a_line_starts_one_step_at_a_time():
    graph = g("w>a", "a>b", "b>c")
    assert plan(graph, {}, fired="w") == Plan(start=("a",), skip=(), status=None)
    assert plan(graph, steps(st("a", "running")), fired="w") == Plan((), (), None)
    assert plan(graph, steps(st("a", "done")), fired="w") == Plan(("b",), (), None)
    assert plan(graph, steps(st("a", "done"), st("b", "done")), fired="w") == Plan(("c",), (), None)
    assert plan(graph, steps(st("a", "done"), st("b", "done"), st("c", "done")), fired="w") == Plan(
        (), (), "done"
    )


def test_a_pending_entry_counts_like_no_entry():
    graph = g("w>a", "a>b")
    assert plan(graph, steps(st("w", "pending"), st("a", "pending")), fired="w") == Plan(
        ("a",), (), None
    )


def test_the_branch_not_taken_is_skipped_all_the_way_down():
    # b is a check; d, and e that only d feeds, are dead. f is fed by c and e.
    graph = g("w>b", "b.yes>c", "b.no>d", "d>e", "c>f", "e>f", b="check")
    result = plan(graph, steps(st("b", "done", "yes")), fired="w")
    assert result == Plan(start=("c",), skip=("d", "e"), status=None)

    # Once the engine has written those skips, f still waits for c ...
    later = steps(
        st("b", "done", "yes"), st("c", "running"), st("d", "skipped"), st("e", "skipped")
    )
    assert plan(graph, later, fired="w") == Plan((), (), None)
    # ... and runs on c's side alone.
    later["c"] = st("c", "done")
    assert plan(graph, later, fired="w") == Plan(("f",), (), None)
    later["f"] = st("f", "done")
    assert plan(graph, later, fired="w") == Plan((), (), "done")


def test_the_whole_run_can_end_in_the_same_plan_that_skips():
    graph = g("w>b", "b.yes>c", "b.no>d", b="check")
    result = plan(graph, steps(st("b", "done", "yes"), st("c", "done")), fired="w")
    assert result == Plan(start=(), skip=("d",), status="done")


def test_a_diamond_waits_for_both_sides():
    graph = g("w>a", "a>b", "a>c", "b>j", "c>j")
    assert plan(graph, steps(st("a", "done")), fired="w") == Plan(("b", "c"), (), None)
    assert plan(
        graph, steps(st("a", "done"), st("b", "done"), st("c", "running")), fired="w"
    ) == Plan((), (), None)
    assert plan(graph, steps(st("a", "done"), st("b", "done"), st("c", "done")), fired="w") == Plan(
        ("j",), (), None
    )


def test_a_join_waits_for_both_and_runs_with_one_dead_side():
    # A join after a check: only one side is ever live.
    graph = g("w>k", "k.yes>y", "k.no>n", "y>j", "n>j", k="check")
    first = plan(graph, steps(st("k", "done", "no")), fired="w")
    assert first == Plan(start=("n",), skip=("y",), status=None)
    # j waits while n runs, even though y is already dead.
    assert plan(
        graph, steps(st("k", "done", "no"), st("n", "running"), st("y", "skipped")), fired="w"
    ) == Plan((), (), None)
    # Before the engine writes y's skip, j still sees y as dead and runs.
    assert plan(graph, steps(st("k", "done", "no"), st("n", "done")), fired="w") == Plan(
        ("j",), ("y",), None
    )


def test_a_join_whose_every_side_is_dead_is_skipped():
    graph = g("w>k", "k.yes>a", "k.yes>b", "a>j", "b>j", "k.no>z", k="check")
    assert plan(graph, steps(st("k", "done", "no")), fired="w") == Plan(
        ("z",), ("a", "b", "j"), None
    )


def test_two_edges_from_the_same_check_port_both_run():
    graph = g("w>k", "k.yes>c", "k.yes>d", "k.no>e", k="check")
    assert plan(graph, steps(st("k", "done", "yes")), fired="w") == Plan(("c", "d"), ("e",), None)


def test_an_ask_with_three_choices_takes_only_the_chosen_one():
    graph = g("w>q", "q.send>s", "q.edit>e", "q.drop>d", "e>s2", q="ask")
    assert plan(graph, steps(st("q", "waiting")), fired="w") == Plan((), (), "waiting")
    assert plan(graph, steps(st("q", "done", "edit")), fired="w") == Plan(("e",), ("s", "d"), None)
    assert plan(graph, steps(st("q", "done", "drop")), fired="w") == Plan(
        ("d",), ("s", "e", "s2"), None
    )


def test_two_ready_steps_start_together_and_respect_the_limit():
    graph = g("w>a", "w>b", "w>c", "w>d", "w>e")
    assert plan(graph, {}, fired="w") == Plan(("a", "b", "c", "d"), (), None)
    assert MAX_STEPS_AT_ONCE == 4
    assert plan(graph, steps(st("a", "running")), fired="w") == Plan(("b", "c", "d"), (), None)
    assert plan(graph, steps(st("a", "running")), fired="w", limit=2) == Plan(("b",), (), None)
    assert plan(graph, steps(st("a", "running"), st("b", "running")), fired="w", limit=2) == Plan(
        (), (), None
    )
    # A waiting step does not take a place: it runs nothing.
    assert plan(graph, steps(st("a", "waiting")), fired="w", limit=2) == Plan(("b", "c"), (), None)


def test_skips_are_not_held_back_by_the_limit():
    graph = g("w>k", "k.yes>a", "k.yes>b", "k.yes>c", "k.no>x", "k.no>y", "k.no>z", k="check")
    result = plan(graph, steps(st("k", "done", "yes")), fired="w", limit=1)
    assert result == Plan(("a",), ("x", "y", "z"), None)


def test_start_follows_the_graph_node_order_not_the_edge_order():
    graph = Graph(
        format_version=1,
        nodes=(
            Node("w", "w", "when", "W", {}),
            Node("c", "c", "agent", "C", {}),
            Node("a", "a", "agent", "A", {}),
            Node("b", "b", "agent", "B", {}),
        ),
        edges=(
            Edge("e1", "w", "out", "b"),
            Edge("e2", "w", "out", "a"),
            Edge("e3", "w", "out", "c"),
        ),
    )
    assert plan(graph, {}, fired="w").start == ("c", "a", "b")
    assert plan(graph, {}, fired="w", limit=2).start == ("c", "a")


def test_a_failed_step_lets_the_other_branch_finish_first():
    graph = g("w>a", "w>b", "a>c", "b>d")
    now = steps(st("a", "failed"), st("b", "running"))
    assert plan(graph, now, fired="w") == Plan((), (), None)
    now["b"] = st("b", "done")
    assert plan(graph, now, fired="w") == Plan(("d",), (), None)
    now["d"] = st("d", "running")
    assert plan(graph, now, fired="w") == Plan((), (), None)
    now["d"] = st("d", "done")
    # c depends on the failed step: it is neither started nor skipped.
    assert plan(graph, now, fired="w") == Plan((), (), "failed")


def test_a_waiting_step_makes_the_run_waiting_only_when_nothing_else_moves():
    graph = g("w>a", "w>b", "b>c")
    now = steps(st("a", "waiting"), st("b", "running"))
    assert plan(graph, now, fired="w") == Plan((), (), None)
    now["b"] = st("b", "done")
    assert plan(graph, now, fired="w") == Plan(("c",), (), None)
    now["c"] = st("c", "done")
    assert plan(graph, now, fired="w") == Plan((), (), "waiting")


def test_an_interrupted_step_waits_for_the_owner():
    graph = g("w>a", "a>b")
    assert plan(graph, steps(st("a", "interrupted")), fired="w") == Plan((), (), "waiting")


def test_a_wait_outranks_a_failure_because_the_answer_can_still_move_the_run():
    graph = g("w>a", "w>b", "a>c", "b>d")
    assert plan(graph, steps(st("a", "failed"), st("b", "waiting")), fired="w") == Plan(
        (), (), "waiting"
    )


def test_a_stopped_step_blocks_and_the_walker_never_says_stopped():
    # The engine sets a run's "stopped" itself; a run left with nothing that
    # can move is reported as failed so it never hangs.
    graph = g("w>a", "a>b")
    result = plan(graph, steps(st("a", "stopped")), fired="w")
    assert result == Plan((), (), "failed")


def test_the_second_trigger_is_skipped():
    graph = g("w1>a", "w2>a", "a>b")
    assert plan(graph, {}, fired="w1") == Plan(start=("a",), skip=("w2",), status=None)
    assert plan(graph, steps(st("w2", "skipped")), fired="w1") == Plan(("a",), (), None)
    assert plan(graph, {}, fired="w2") == Plan(("a",), ("w1",), None)


def test_a_second_trigger_skips_what_only_it_feeds():
    graph = g("w1>a", "w2>b", "a>c", "b>c")
    assert plan(graph, {}, fired="w1") == Plan(("a",), ("w2", "b"), None)


def test_the_fired_trigger_counts_as_done_whatever_its_entry_says():
    graph = g("w>a")
    assert plan(graph, steps(st("w", "pending")), fired="w") == Plan(("a",), (), None)
    assert plan(graph, steps(st("w", "done")), fired="w") == Plan(("a",), (), None)


def test_a_skipped_step_kills_every_edge_it_leaves():
    graph = g("w>k", "k.yes>a", "k.no>b", k="check")
    assert plan(graph, steps(st("k", "skipped")), fired="w") == Plan((), ("a", "b"), "done")


def test_a_done_step_without_an_output_leaves_on_out():
    graph = g("w>a", "a>b")
    bare = Step(run_id="r1", node_id="a", status="done", output=None)
    assert plan(graph, {"a": bare}, fired="w") == Plan(("b",), (), None)


def test_a_step_wired_to_nothing_is_skipped():
    graph = g("w>a", "lone")
    assert plan(graph, {}, fired="w") == Plan(("a",), ("lone",), None)


def test_an_unknown_kind_walks_like_any_step():
    graph = g("w>h", "h>a", h="hologram")
    assert plan(graph, {}, fired="w") == Plan(("h",), (), None)
    assert plan(graph, steps(st("h", "done")), fired="w") == Plan(("a",), (), None)
    assert plan(graph, steps(st("h", "failed")), fired="w") == Plan((), (), "failed")


def test_steps_for_nodes_not_in_the_graph_are_ignored():
    graph = g("w>a")
    assert plan(graph, steps(st("gone", "failed")), fired="w") == Plan(("a",), (), None)


def test_a_cycle_never_loops_and_never_hangs():
    graph = g("w>a", "a>b", "b>a")
    result = plan(graph, {}, fired="w")
    assert result == Plan((), (), "failed")


def test_a_fired_node_that_is_not_a_trigger_of_the_graph_is_refused():
    graph = g("w>a")
    with pytest.raises(GraphError) as missing:
        plan(graph, {}, fired="nope")
    assert missing.value.code == "TRIGGER_UNKNOWN"
    with pytest.raises(GraphError) as wrong_kind:
        plan(graph, {}, fired="a")
    assert wrong_kind.value.code == "TRIGGER_UNKNOWN"


def test_plan_does_not_change_its_inputs():
    graph = g("w>k", "k.yes>a", "k.no>b", k="check")
    now = steps(st("k", "done", "yes"))
    before = {
        key: (value.status, value.output.port if value.output else None)
        for key, value in now.items()
    }
    plan(graph, now, fired="w")
    assert {
        key: (value.status, value.output.port if value.output else None)
        for key, value in now.items()
    } == before
    assert list(now) == ["k"]


# ── downstream ──────────────────────────────────────────────────────


def test_downstream_lists_every_step_after_a_node_once():
    graph = g("w>a", "a>b", "a>c", "b>j", "c>j", "j>z", "w>other")
    assert downstream(graph, "a") == ("b", "c", "j", "z")
    assert downstream(graph, "j") == ("z",)
    assert downstream(graph, "z") == ()
    assert downstream(graph, "w") == ("a", "b", "c", "j", "z", "other")


def test_downstream_follows_the_graph_node_order():
    graph = Graph(
        format_version=1,
        nodes=(
            Node("z", "z", "agent", "Z", {}),
            Node("a", "a", "agent", "A", {}),
            Node("m", "m", "agent", "M", {}),
        ),
        edges=(Edge("e1", "a", "out", "m"), Edge("e2", "m", "out", "z")),
    )
    assert downstream(graph, "a") == ("z", "m")


def test_downstream_follows_every_port_and_never_lists_the_node_itself():
    graph = g("w>k", "k.yes>a", "k.no>b", "a>k", k="check")
    assert downstream(graph, "k") == ("a", "b")


def test_downstream_of_an_unknown_node_is_refused():
    with pytest.raises(GraphError) as e:
        downstream(g("w>a"), "nope")
    assert e.value.code == "NODE_UNKNOWN"
