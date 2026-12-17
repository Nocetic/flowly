"""Edit ops and building a graph from the agent's ordered steps."""

from __future__ import annotations

import copy
from typing import Any

import pytest

from flowly.workflows.edit import (
    MAX_OPS,
    EditError,
    apply_ops,
    graph_from_steps,
    only_places_changed,
    with_choice_ids,
)
from flowly.workflows.models import (
    MARK_TONES,
    MAX_COORDINATE,
    MAX_MARK_TEXT,
    MAX_MARKS,
    MAX_NODES,
    MAX_STROKE_POINTS,
    MAX_TASK_BYTES,
    Graph,
    graph_json,
    parse_graph,
)


def node(node_id: str, ref: str, kind: str = "agent", **config: Any) -> dict[str, Any]:
    return {"id": node_id, "ref": ref, "kind": kind, "name": "", "config": config}


def edge(edge_id: str, source: str, target: str, port: str = "out") -> dict[str, Any]:
    return {"id": edge_id, "from": source, "port": port, "to": target}


def graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] = ()) -> Graph:
    return parse_graph({"formatVersion": 1, "nodes": list(nodes), "edges": list(edges), "marks": []})


def line() -> Graph:
    """start (when) -> read (agent) -> urgent (check)."""
    return graph(
        [
            node("n1", "start", "when"),
            node("n2", "read", "agent", profile="mira", task="Read the mail.",
                 answer=[{"name": "urgent", "type": "yes_no"}]),
            node("n3", "urgent", "check", question="Is it urgent?", profile="mira"),
        ],
        [edge("e1", "n1", "n2"), edge("e2", "n2", "n3")],
    )


def edges_of(result: Graph) -> set[tuple[str, str, str]]:
    return {(e.source, e.port, e.target) for e in result.edges}


def error_of(call: Any) -> EditError:
    with pytest.raises(EditError) as caught:
        call()
    return caught.value


# ── add ─────────────────────────────────────────────────────────────


def test_add_after_a_step_connects_from_it_with_the_next_free_ids():
    result = apply_ops(
        line(),
        [{"op": "add", "ref": "reply", "kind": "send", "config": {"text": "{{read}}"},
          "after": "urgent", "port": "yes"}],
        by="agent",
    )
    added = result.by_ref("reply")
    assert added is not None
    assert added.id == "n4"
    assert added.kind == "send"
    assert added.config == {"text": "{{read}}"}
    assert ("n3", "yes", "n4") in edges_of(result)
    assert result.outgoing("n3")[0].id == "e3"


def test_add_takes_after_as_a_list_too_as_create_does():
    # The agent writes edits the way it wrote the flow: after as a list of earlier steps.
    result = apply_ops(line(), [{"op": "add", "ref": "note", "kind": "send", "after": ["read"]}], by="agent")
    assert ("n2", "out", "n4") in edges_of(result)
    both = apply_ops(line(), [{"op": "add", "ref": "sum", "kind": "agent", "after": ["start", "read"]}], by="agent")
    assert {("n1", "out", "n4"), ("n2", "out", "n4")} <= edges_of(both)


@pytest.mark.parametrize("after", [[], ["read", "read"], ["read", 3], ""])
def test_add_refuses_an_empty_repeated_or_unreadable_after(after: Any):
    assert error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "note", "kind": "send", "after": after}],
                                      by="agent")).code in {"OP_INVALID", "STEP_INVALID"}


def test_add_after_a_one_port_step_uses_its_port():
    result = apply_ops(line(), [{"op": "add", "ref": "note", "kind": "send", "after": "read"}], by="agent")
    assert ("n2", "out", "n4") in edges_of(result)


def test_add_without_after_is_not_connected():
    result = apply_ops(line(), [{"op": "add", "ref": "loose", "kind": "agent"}], by="owner")
    assert result.incoming(result.by_ref("loose").id) == ()
    assert len(result.edges) == 2


def test_new_ids_follow_the_highest_numbered_one_and_skip_other_ids():
    start = graph(
        [node("n1", "a"), node("n7", "b"), node("custom", "c")],
        [edge("e4", "n1", "n7"), edge("wire", "n7", "custom")],
    )
    result = apply_ops(start, [{"op": "add", "ref": "d", "kind": "agent", "after": "c"}], by="owner")
    assert result.by_ref("d").id == "n8"
    assert {e.id for e in result.edges} == {"e4", "wire", "e5"}


def test_add_without_a_ref_derives_one_from_the_kind():
    first = apply_ops(graph([node("n1", "start", "when")]), [{"op": "add", "kind": "agent"}], by="agent")
    assert first.by_ref("agent") is not None
    second = apply_ops(first, [{"op": "add", "kind": "agent"}], by="agent")
    assert second.by_ref("agent_2") is not None
    third = apply_ops(second, [{"op": "add", "kind": "agent"}, {"op": "add", "kind": "agent"}], by="agent")
    assert third.by_ref("agent_3") is not None and third.by_ref("agent_4") is not None


def test_add_refuses_a_taken_or_malformed_ref():
    assert error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "read", "kind": "agent"}], by="agent")).code == "REF_TAKEN"
    assert error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "Read Mail", "kind": "agent"}], by="agent")).code == "REF_INVALID"


def test_add_refuses_an_unknown_kind():
    assert error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "x", "kind": "hologram"}], by="owner")).code == "KIND_UNKNOWN"


def test_add_after_a_check_needs_one_of_its_ports():
    needed = error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "x", "kind": "send", "after": "urgent"}], by="agent"))
    assert needed.code == "PORT_NEEDED"
    unknown = error_of(lambda: apply_ops(
        line(), [{"op": "add", "ref": "x", "kind": "send", "after": "urgent", "port": "maybe"}], by="agent"))
    assert unknown.code == "PORT_UNKNOWN"
    assert "yes" in unknown.message and "no" in unknown.message


def test_add_a_port_without_after_is_refused():
    assert error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "x", "kind": "send", "port": "yes"}], by="agent")).code == "OP_INVALID"


def test_a_trigger_takes_no_input():
    added = error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "again", "kind": "when", "after": "read"}], by="agent"))
    assert added.code == "TRIGGER_HAS_INPUT"
    joined = error_of(lambda: apply_ops(line(), [{"op": "connect", "from": "read", "to": "start"}], by="owner"))
    assert joined.code == "TRIGGER_HAS_INPUT"


# ── update ──────────────────────────────────────────────────────────


def test_update_merges_config_and_null_deletes_a_key():
    result = apply_ops(
        line(),
        [{"op": "update", "step": "read", "config": {"task": "Read today's mail.", "answer": None, "extra": [1]},
          "name": "Read mail"}],
        by="agent",
    )
    read = result.by_ref("read")
    assert read.config == {"profile": "mira", "task": "Read today's mail.", "extra": [1]}
    assert read.name == "Read mail"


def test_update_of_the_kind_is_refused():
    assert error_of(lambda: apply_ops(line(), [{"op": "update", "step": "read", "kind": "code"}], by="owner")).code == "KIND_FIXED"


def test_an_update_that_changes_nothing_is_refused():
    assert error_of(lambda: apply_ops(line(), [{"op": "update", "step": "read"}], by="owner")).code == "OP_INVALID"


def test_a_rename_rewrites_references_everywhere_and_nothing_else():
    start = graph(
        [
            node("n1", "start", "when"),
            node("n2", "read", "agent", task="Read."),
            {**node("n3", "urgent", "check"), "config": {"ref": "read", "field": "urgent", "is": True}},
            node(
                "n4", "reply", "send",
                text="{{read}} and {{ read.urgent }}; keep {{reader}}, {{ owner }}, {{read.}} and {{Read}}",
                target={"lines": ["Re: {{read.subject}}", {"deep": "{{read}}"}], "count": 2},
            ),
        ],
        [edge("e1", "n1", "n2"), edge("e2", "n2", "n3"), edge("e3", "n3", "n4", "yes")],
    )
    result = apply_ops(start, [{"op": "update", "step": "read", "ref": "inbox"}], by="agent")
    assert result.by_ref("read") is None
    assert result.by_ref("inbox").id == "n2"
    reply = result.by_ref("reply").config
    assert reply["text"] == "{{inbox}} and {{ inbox.urgent }}; keep {{reader}}, {{ owner }}, {{read.}} and {{Read}}"
    assert reply["target"] == {"lines": ["Re: {{inbox.subject}}", {"deep": "{{inbox}}"}], "count": 2}
    assert result.by_ref("urgent").config == {"ref": "inbox", "field": "urgent", "is": True}


def test_a_rename_rewrites_the_steps_a_check_compares_too():
    start = graph(
        [
            node("n1", "start", "when"),
            node("n2", "read", "agent", task="Read."),
            node("n5", "other", "agent", task="Other."),
            {**node("n3", "big", "check"), "config": {
                "ref": "other", "field": "urgent", "is": True, "join": "or",
                "also": [{"ref": "read", "field": "total", "op": ">", "is": 10},
                         {"ref": "other", "field": "read", "is": "read"}, "read"],
            }},
        ],
        [edge("e1", "n1", "n2"), edge("e4", "n2", "n5"), edge("e2", "n5", "n3")],
    )
    result = apply_ops(start, [{"op": "update", "step": "read", "ref": "inbox"}], by="agent")
    assert result.by_ref("big").config["also"] == [
        {"ref": "inbox", "field": "total", "op": ">", "is": 10},
        {"ref": "other", "field": "read", "is": "read"}, "read",
    ]
    assert result.by_ref("big").config["ref"] == "other"


def test_a_rename_carries_a_picture_or_video_steps_from_along():
    start = graph(
        [
            node("n1", "start", "when"),
            node("n2", "pic", "image", profile="mira", prompt="A cover for {{pic}}"),
            node("n3", "edit", "image", profile="mira", prompt="Brighter", **{"from": "pic"}),
            node("n4", "clip", "video", profile="mira", prompt="Move", **{"from": "pic"}),
            node("n5", "note", "file", profile="mira", action="read", path="/tmp/pic", **{"from": "pic"}),
        ],
        [edge("e1", "n1", "n2"), edge("e2", "n2", "n3"), edge("e3", "n3", "n4"), edge("e4", "n4", "n5")],
    )
    result = apply_ops(start, [{"op": "update", "step": "pic", "ref": "cover"}], by="agent")
    assert result.by_ref("edit").config["from"] == "cover"
    assert result.by_ref("clip").config["from"] == "cover"
    assert result.by_ref("cover").config["prompt"] == "A cover for {{cover}}"
    # Only picture and video steps read "from" as a step's name.
    assert result.by_ref("note").config["from"] == "pic"
    assert result.by_ref("note").config["path"] == "/tmp/pic"


def test_later_ops_address_a_renamed_step_by_its_new_ref():
    result = apply_ops(
        line(),
        [{"op": "update", "step": "read", "ref": "inbox"},
         {"op": "update", "step": "inbox", "name": "Inbox"}],
        by="agent",
    )
    assert result.by_ref("inbox").name == "Inbox"
    assert error_of(lambda: apply_ops(
        line(), [{"op": "update", "step": "read", "ref": "inbox"}, {"op": "remove", "step": "read"}], by="agent",
    )).code == "STEP_UNKNOWN"


def test_a_rename_to_a_taken_ref_is_refused():
    assert error_of(lambda: apply_ops(line(), [{"op": "update", "step": "read", "ref": "urgent"}], by="agent")).code == "REF_TAKEN"
    assert error_of(lambda: apply_ops(line(), [{"op": "update", "step": "read", "ref": "9read"}], by="agent")).code == "REF_INVALID"


# ── remove, connect, disconnect, move ───────────────────────────────


def test_remove_drops_the_step_and_its_edges():
    result = apply_ops(line(), [{"op": "remove", "step": "read"}], by="agent")
    assert result.by_ref("read") is None
    assert result.edges == ()


def test_remove_of_a_trigger_is_allowed():
    result = apply_ops(line(), [{"op": "remove", "step": "start"}], by="agent")
    assert [n.ref for n in result.nodes] == ["read", "urgent"]
    assert edges_of(result) == {("n2", "out", "n3")}


def test_a_step_is_addressed_by_ref_or_by_id():
    by_id = apply_ops(line(), [{"op": "remove", "step": "n2"}], by="owner")
    assert by_id.by_ref("read") is None
    unknown = error_of(lambda: apply_ops(line(), [{"op": "remove", "step": "nobody"}], by="owner"))
    assert unknown.code == "STEP_UNKNOWN"
    assert "nobody" in unknown.message


def test_connect_checks_the_port_and_refuses_a_duplicate():
    result = apply_ops(line(), [{"op": "connect", "from": "urgent", "port": "no", "to": "read"}], by="owner")
    assert ("n3", "no", "n2") in edges_of(result)  # a cycle: drafts may be mid-edit
    assert error_of(lambda: apply_ops(line(), [{"op": "connect", "from": "urgent", "port": "later", "to": "read"}], by="owner")).code == "PORT_UNKNOWN"
    assert error_of(lambda: apply_ops(line(), [{"op": "connect", "from": "urgent", "to": "read"}], by="owner")).code == "PORT_NEEDED"
    assert error_of(lambda: apply_ops(line(), [{"op": "connect", "from": "start", "to": "read"}], by="owner")).code == "EDGE_EXISTS"


def test_connect_reads_an_asks_own_choices():
    start = graph([node("n1", "ask", "ask", question="Send?", choices=[{"id": "send"}, {"id": "skip"}]), node("n2", "reply", "send")])
    result = apply_ops(start, [{"op": "connect", "from": "ask", "port": "send", "to": "reply"}], by="owner")
    assert edges_of(result) == {("n1", "send", "n2")}
    assert error_of(lambda: apply_ops(start, [{"op": "connect", "from": "ask", "port": "approve", "to": "reply"}], by="owner")).code == "PORT_UNKNOWN"


def _ask_choices_of(result: Graph, ref: str) -> list[Any]:
    found = result.by_ref(ref)
    assert found is not None
    return found.config["choices"]


def test_bare_string_choices_get_stable_slug_ids_and_keep_their_labels():
    steps = [
        {"ref": "go", "kind": "when"},
        {"ref": "ok", "kind": "ask", "config": {
            "question": "Send it?",
            "choices": ["Yes, send it", "No", "Gönder şimdi ı", "Yes, send it!", "🙂", "x" * 90],
        }},
    ]
    result = graph_from_steps(steps)
    choices = _ask_choices_of(result, "ok")
    assert choices[0] == {"id": "yes-send-it", "label": "Yes, send it"}
    assert choices[1] == {"id": "No", "label": "No"}  # already a plain id: kept as it was
    assert choices[2] == {"id": "gonder-simdi-i", "label": "Gönder şimdi ı"}
    assert choices[3] == {"id": "yes-send-it-2", "label": "Yes, send it!"}
    assert choices[4] == {"id": "choice", "label": "🙂"}
    assert choices[5]["label"] == "x" * 90 and len(choices[5]["id"]) <= 64
    ids = [choice["id"] for choice in choices]
    assert len(set(ids)) == len(ids)
    # Stable: the same steps give the same ids.
    assert _ask_choices_of(graph_from_steps(steps), "ok") == choices


def test_a_bare_choice_slug_never_takes_an_id_given_beside_it():
    result = apply_ops(line(), [{"op": "add", "ref": "ok", "kind": "ask", "config": {
        "question": "Go?", "choices": ["Send it", {"id": "send-it", "label": "Other"}],
    }}], by="agent")
    ids = [choice["id"] for choice in _ask_choices_of(result, "ok")]
    assert ids == ["send-it-2", "send-it"]


def test_an_update_of_the_choices_gives_bare_strings_ids_too():
    start = graph([node("n1", "ok", "ask", question="Go?", choices=[{"id": "a"}])])
    result = apply_ops(start, [{"op": "update", "step": "ok", "config": {"choices": ["Send now", "Wait"]}}], by="owner")
    assert _ask_choices_of(result, "ok") == [
        {"id": "send-now", "label": "Send now"},
        {"id": "Wait", "label": "Wait"},
    ]


def test_a_choice_label_names_its_way_out():
    steps = [
        {"ref": "go", "kind": "when"},
        {"ref": "ok", "kind": "ask", "config": {"question": "Send?", "choices": ["Yes, send it", "No"]}},
        {"ref": "send", "kind": "send", "after": "ok", "port": "Yes, send it"},
    ]
    result = graph_from_steps(steps)
    assert ("n2", "yes-send-it", "n3") in edges_of(result)
    joined = apply_ops(result, [{"op": "connect", "from": "ok", "port": "No", "to": "send"}], by="agent")
    assert ("n2", "No", "n3") in edges_of(joined)
    cut = apply_ops(result, [{"op": "disconnect", "from": "ok", "port": "Yes, send it", "to": "send"}], by="agent")
    assert ("n2", "yes-send-it", "n3") not in edges_of(cut)


def test_a_choice_id_that_is_not_a_short_plain_id_is_refused():
    for bad in ("x" * 65, "send it", ""):
        add = {"op": "add", "ref": "ok", "kind": "ask", "config": {"question": "Go?", "choices": [{"id": bad}]}}
        caught = error_of(lambda add=add: apply_ops(line(), [add], by="agent"))
        assert caught.code == "CHOICES_INVALID"
        assert "x" * 65 not in caught.message
        steps = [{"ref": "go", "kind": "when"}, {"ref": "ok", "kind": "ask", "config": add["config"]}]
        assert error_of(lambda steps=steps: graph_from_steps(steps)).code == "CHOICES_INVALID"


def test_a_port_that_is_not_a_short_plain_id_is_refused_without_echoing_it():
    huge = "p" * 5000
    for op in (
        {"op": "connect", "from": "urgent", "port": huge, "to": "read"},
        {"op": "disconnect", "from": "urgent", "port": huge, "to": "read"},
        {"op": "add", "ref": "x", "kind": "send", "after": "urgent", "port": huge},
    ):
        caught = error_of(lambda op=op: apply_ops(line(), [op], by="owner"))
        assert caught.code == "OP_INVALID", op
        assert huge not in caught.message and "64" in caught.message
    steps = [{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "port": huge}]
    caught = error_of(lambda: graph_from_steps(steps))
    assert caught.code == "STEP_INVALID" and huge not in caught.message


def test_a_whole_graph_gets_choice_ids_and_its_edges_follow_them():
    given = graph(
        [node("n1", "ok", "ask", question="Send?", choices=["Yes, send it", "No"]), node("n2", "reply", "send"),
         node("n3", "other", "send")],
        [edge("e1", "n1", "n2", "Yes, send it"), edge("e2", "n1", "n3", "No")],
    )
    result = with_choice_ids(given)
    assert _ask_choices_of(result, "ok") == [
        {"id": "yes-send-it", "label": "Yes, send it"},
        {"id": "No", "label": "No"},
    ]
    assert edges_of(result) == {("n1", "yes-send-it", "n2"), ("n1", "No", "n3")}
    assert with_choice_ids(result) == result
    bad = graph([node("n1", "ok", "ask", question="Go?", choices=[{"id": "x" * 65}])])
    assert error_of(lambda: with_choice_ids(bad)).code == "CHOICES_INVALID"


def test_disconnect_removes_the_named_edge():
    start = graph(
        [node("n1", "c", "check"), node("n2", "d")],
        [edge("e1", "n1", "n2", "yes"), edge("e2", "n1", "n2", "no")],
    )
    one = apply_ops(start, [{"op": "disconnect", "from": "c", "port": "yes", "to": "d"}], by="owner")
    assert edges_of(one) == {("n1", "no", "n2")}
    every = apply_ops(start, [{"op": "disconnect", "from": "c", "to": "d"}], by="owner")
    assert every.edges == ()
    assert error_of(lambda: apply_ops(one, [{"op": "disconnect", "from": "c", "port": "yes", "to": "d"}], by="owner")).code == "EDGE_UNKNOWN"


def test_move_by_the_agent_is_refused():
    refused = error_of(lambda: apply_ops(line(), [{"op": "move", "step": "read", "x": 10, "y": 20}], by="agent"))
    assert refused.code == "MOVE_NOT_ALLOWED"


def test_move_by_the_owner_sets_the_place_and_keeps_other_layout_keys():
    start = parse_graph({"formatVersion": 1, "nodes": [{**node("n1", "a"), "layout": {"x": 1, "y": 2, "w": 300}}], "edges": []})
    result = apply_ops(start, [{"op": "move", "step": "a", "x": 40.5, "y": -3}], by="owner")
    assert result.node("n1").layout == {"x": 40.5, "y": -3, "w": 300}
    assert error_of(lambda: apply_ops(start, [{"op": "move", "step": "a", "x": True, "y": 1}], by="owner")).code == "OP_INVALID"
    assert error_of(lambda: apply_ops(start, [{"op": "move", "step": "a", "x": float("nan"), "y": 1}], by="owner")).code == "OP_INVALID"


def test_move_to_null_gives_the_step_back_to_the_layout():
    start = parse_graph({"formatVersion": 1, "edges": [], "nodes": [
        {**node("n1", "a"), "layout": {"x": 1, "y": 2, "w": 300}},
        {**node("n2", "b"), "layout": {"x": 1, "y": 2}},
        node("n3", "c"),
    ]})
    result = apply_ops(start, [{"op": "move", "step": s, "x": None, "y": None} for s in ("n1", "n2", "n3")], by="owner")
    assert [n.layout for n in result.nodes] == [{"w": 300}, None, None]
    for bad in ({"x": None, "y": 3}, {"x": 3, "y": None}, {"x": None}, {}):
        assert error_of(lambda bad=bad: apply_ops(start, [{"op": "move", "step": "n1", **bad}], by="owner")).code == "OP_INVALID"
    refused = error_of(lambda: apply_ops(start, [{"op": "move", "step": "n1", "x": None, "y": None}], by="agent"))
    assert refused.code == "MOVE_NOT_ALLOWED"


def test_arrange_removes_every_steps_own_place_and_nothing_else():
    start = parse_graph({"formatVersion": 1, "edges": [edge("e1", "n1", "n2")], "marks": [note("m1")], "nodes": [
        {**node("n1", "a"), "layout": {"x": 1, "y": 2, "w": 300}},
        {**node("n2", "b", task="Hi"), "layout": {"x": 1, "y": 2}},
    ]})
    result = apply_ops(start, [{"op": "arrange"}], by="owner")
    assert [n.layout for n in result.nodes] == [{"w": 300}, None]
    assert result.marks == start.marks
    assert only_places_changed(start, result)
    assert error_of(lambda: apply_ops(start, [{"op": "arrange"}], by="agent")).code == "MOVE_NOT_ALLOWED"


def test_a_place_outside_the_plane_is_refused():
    for bad in (MAX_COORDINATE + 1, -MAX_COORDINATE - 1, float("inf"), 10**400):
        assert error_of(lambda bad=bad: apply_ops(line(), [{"op": "move", "step": "n1", "x": bad, "y": 0}], by="owner")).code == "OP_INVALID"


# ── ids and places the apps give ────────────────────────────────────


def test_the_owner_names_and_places_a_new_step():
    result = apply_ops(
        line(),
        [{"op": "add", "id": "s-9Fk_2", "ref": "reply", "kind": "send", "after": "n3", "port": "yes", "x": 876, "y": -118.5},
         {"op": "update", "step": "s-9Fk_2", "name": "Reply"}],
        by="owner",
    )
    added = result.node("s-9Fk_2")
    assert (added.ref, added.name, added.layout) == ("reply", "Reply", {"x": 876, "y": -118.5})
    assert ("n3", "yes", "s-9Fk_2") in edges_of(result)


def test_null_id_and_place_mean_none_was_given():
    op = {"op": "add", "id": None, "ref": "reply", "kind": "send", "x": None, "y": None}
    for by in ("owner", "agent"):
        added = apply_ops(line(), [op], by=by).by_ref("reply")
        assert (added.id, added.layout) == ("n4", None)


def test_a_given_id_must_be_plain_and_free_in_the_flow():
    def add(given: Any) -> EditError:
        return error_of(lambda: apply_ops(line(), [{"op": "add", "id": given, "ref": "x", "kind": "send"}], by="owner"))

    assert add("n2").code == "ID_TAKEN"
    for bad in ("", "a b", "x" * 65, "n9\n", 4):
        assert add(bad).code == "OP_INVALID"
    # An id the flow no longer has is free again, also one a run has seen: undo brings it back.
    ops = [{"op": "remove", "step": "n2"}, {"op": "add", "id": "n2", "ref": "x", "kind": "send"}]
    assert apply_ops(line(), ops, by="owner", used_ids=["n2"]).node("n2").ref == "x"


def test_a_given_place_needs_both_numbers():
    for bad in ({"x": 1}, {"y": 1}, {"x": 1, "y": None}, {"x": "1", "y": 2}, {"x": True, "y": 2},
                {"x": float("nan"), "y": 2}, {"x": 0, "y": MAX_COORDINATE * 2}):
        op = {"op": "add", "ref": "x", "kind": "send", **bad}
        assert error_of(lambda op=op: apply_ops(line(), [op], by="owner")).code == "OP_INVALID", bad


def test_the_agent_neither_names_ids_nor_places_steps():
    def add(**extra: Any) -> str:
        return error_of(lambda: apply_ops(line(), [{"op": "add", "ref": "x", "kind": "send", **extra}], by="agent")).code

    assert add(id="mine") == "ID_NOT_ALLOWED"
    assert add(x=1, y=2) == "MOVE_NOT_ALLOWED"
    assert add(x=1) == "MOVE_NOT_ALLOWED"


def test_an_id_core_picks_is_new_to_the_flow_and_to_its_newest_run():
    added = apply_ops(line(), [{"op": "add", "ref": "x", "kind": "send", "after": "n2"}], by="agent",
                      used_ids=(i for i in ("n4", "n7", "e9", "custom")))
    assert added.by_ref("x").id == "n8"
    assert added.outgoing("n2")[-1].id == "e10"
    # A step removed in the same edit keeps its id to itself, so undo can bring it back.
    swapped = apply_ops(line(), [{"op": "remove", "step": "n3"}, {"op": "add", "ref": "x", "kind": "send"}], by="agent")
    assert swapped.by_ref("x").id == "n4"


def test_a_given_id_with_a_huge_number_does_not_break_the_next_one():
    huge = "n" + "9" * 63
    result = apply_ops(line(), [{"op": "add", "id": huge, "ref": "x", "kind": "send"},
                                {"op": "add", "ref": "y", "kind": "send"}], by="owner")
    assert result.by_ref("y").id == "n4"


def test_an_id_that_is_another_steps_ref_reaches_the_step_each_side_means():
    # The apps address by id, the agent by short name.
    start = graph([node("n1", "n2"), node("n2", "other")])
    rename = [{"op": "update", "step": "n2", "name": "Here"}]
    assert [n.name for n in apply_ops(start, rename, by="owner").nodes] == ["", "Here"]
    assert [n.name for n in apply_ops(start, rename, by="agent").nodes] == ["Here", ""]
    joined = apply_ops(start, [{"op": "connect", "from": "n1", "to": "n2"}], by="owner")
    assert edges_of(joined) == {("n1", "out", "n2")}


def test_the_id_of_a_removed_step_never_falls_back_to_another_steps_ref():
    start = graph([node("n1", "n2"), node("n2", "other")])
    ops = [{"op": "remove", "step": "n2"}, {"op": "remove", "step": "n2"}]
    assert error_of(lambda: apply_ops(start, ops, by="owner")).code == "STEP_UNKNOWN"
    gone = graph([node("n1", "n7")])
    late = [{"op": "update", "step": "n7", "name": "Typed"}]
    assert error_of(lambda: apply_ops(gone, late, by="owner", used_ids={"n7"})).code == "STEP_UNKNOWN"


# ── undo ────────────────────────────────────────────────────────────


def by_id(result: Graph) -> dict[str, Any]:
    """A graph apart from its connections' ids and the order of its lists."""
    wire = graph_json(result)
    return {
        "nodes": {item["id"]: item for item in wire["nodes"]},
        "edges": edges_of(result),
        "marks": wire["marks"],
    }


@pytest.mark.parametrize("ref", ["start", "read", "urgent", "ok", "reply"])
def test_undoing_a_remove_gives_the_same_flow_back(ref):
    start = parse_graph({"formatVersion": 1, "marks": [note("m1")], "nodes": [
        node("n1", "start", "when"),
        {**node("n2", "read", "agent", task="Read.", answer=[{"name": "urgent", "type": "yes_no"}]),
         "name": "Read mail", "layout": {"x": 300.5, "y": -40}},
        {**node("n3", "urgent", "check"), "config": {"ref": "read", "field": "urgent", "is": True}},
        node("n4", "ok", "ask", question="Send {{read}}?", choices=[{"id": "send", "label": "Yes, send"}, {"id": "skip"}]),
        node("n5", "reply", "send", text="{{read}} {{read.urgent}}"),
    ], "edges": [
        edge("e1", "n1", "n2"), edge("e2", "n2", "n3"), edge("e3", "n3", "n4", "yes"),
        edge("e4", "n4", "n5", "send"), edge("e5", "n3", "n5", "no"),
    ]})
    item = start.by_ref(ref)
    removed = apply_ops(start, [{"op": "remove", "step": item.id}], by="owner")
    place = item.layout or {"x": None, "y": None}
    undo = [{"op": "add", "id": item.id, "ref": item.ref, "kind": item.kind, "name": item.name,
             "config": item.config, "x": place["x"], "y": place["y"]}]
    undo += [{"op": "connect", "from": e.source, "port": e.port, "to": e.target}
             for e in (*start.incoming(item.id), *start.outgoing(item.id))]
    assert by_id(apply_ops(removed, undo, by="owner", used_ids=[n.id for n in start.nodes])) == by_id(start)


def test_only_places_changed():
    start = parse_graph({**graph_json(line()), "marks": [note("m1")]})

    def after(*ops: dict[str, Any]) -> bool:
        return only_places_changed(start, apply_ops(start, list(ops), by="owner"))

    assert only_places_changed(start, start)
    assert after({"op": "move", "step": "n2", "x": 1, "y": 2})
    assert after({"op": "mark.put", "mark": note("m2")}, {"op": "mark.remove", "mark": "m1"})
    assert not after({"op": "update", "step": "n2", "name": "Other"})
    assert not after({"op": "update", "step": "n2", "config": {"task": "Other"}})
    assert not after({"op": "disconnect", "from": "n2", "to": "n3"})
    assert not after({"op": "add", "ref": "x", "kind": "send", "x": 1, "y": 2})
    assert not after({"op": "move", "step": "n2", "x": 1, "y": 2}, {"op": "remove", "step": "n3"})
    # Python calls these equal; a flow does not.
    one, true = (graph([node("n1", "c", "check", field="f", **{"is": value})]) for value in (1, True))
    assert not only_places_changed(one, true)


# ── marks ───────────────────────────────────────────────────────────


def note(mark_id: str, **extra: Any) -> dict[str, Any]:
    return {"id": mark_id, "kind": "note", "x": 0, "y": 0, "text": "Hi", **extra}


def with_marks(*marks: dict[str, Any]) -> Graph:
    return parse_graph({"formatVersion": 1, "nodes": [node("n1", "a")], "edges": [], "marks": list(marks)})


def put(start: Graph, mark: Any, by: str = "owner") -> Graph:
    return apply_ops(start, [{"op": "mark.put", "mark": mark}], by=by)


@pytest.mark.parametrize("mark", [
    note("m1"),
    note("m1", text="", w=200, h=120.5, tone="warn"),
    {"id": "m1", "kind": "text", "x": -4.5, "y": 3, "text": ""},
    {"id": "m1", "kind": "shape", "x": 0, "y": 0, "w": 10, "h": 20, "shape": "ellipse", "tone": "accent"},
    {"id": "m1", "kind": "shape", "x": 0, "y": 0, "w": 10, "h": 20, "shape": "rect", "text": "Mail"},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0, 0], [4.5, -2]], "arrow": True},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "w": 40, "h": 0, "points": [[0, 0]]},
    note("m1", text="x" * MAX_MARK_TEXT),
])
def test_a_mark_is_kept_as_it_was_put(mark):
    assert put(with_marks(), mark).marks == (mark,)


def test_a_replaced_mark_keeps_its_position():
    start = with_marks(note("m1"), note("m2"), note("m3"))
    result = put(start, note("m2", text="New"))
    assert [(m["id"], m["text"]) for m in result.marks] == [("m1", "Hi"), ("m2", "New"), ("m3", "Hi")]
    assert [m["id"] for m in put(result, note("m0")).marks] == ["m1", "m2", "m3", "m0"]
    removed = apply_ops(result, [{"op": "mark.remove", "mark": "m1"}], by="owner")
    assert [m["id"] for m in removed.marks] == ["m2", "m3"]


def test_the_graph_does_not_share_the_callers_mark():
    mark = {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0, 0]]}
    result = put(with_marks(), mark)
    mark["points"].append([1, 1])
    assert result.marks[0]["points"] == [[0, 0]]


@pytest.mark.parametrize("mark", [
    None, "m1", [],
    {},
    note("a b"), note("m1\n"), note(""), {"kind": "note", "x": 0, "y": 0, "text": ""},
    note("m1", kind="sticker"), note("m1", kind=["note"]),
    note("m1", x=None), note("m1", y="3"), note("m1", x=True), note("m1", x=float("nan")), note("m1", y=10**400),
    note("m1", x=MAX_COORDINATE + 1),
    {"id": "m1", "kind": "note", "y": 0, "text": ""},
    note("m1", w=-1), note("m1", h=float("inf")), note("m1", w=None),
    {"id": "m1", "kind": "note", "x": 0, "y": 0}, {"id": "m1", "kind": "text", "x": 0, "y": 0},
    note("m1", text=3), note("m1", text="x" * (MAX_MARK_TEXT + 1)),
    note("m1", tone="purple"), note("m1", tone=None), note("m1", tone=["warn"]),
    note("m1", color="red"), note("m1", points=[[0, 0]]),
    {"id": "m1", "kind": "shape", "x": 0, "y": 0, "w": 1, "h": 1},
    {"id": "m1", "kind": "shape", "x": 0, "y": 0, "w": 1, "h": 1, "shape": "star"},
    {"id": "m1", "kind": "shape", "x": 0, "y": 0, "shape": "rect"},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": []},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0]]},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0, "1"]]},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": {"0": 1}},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0, 0]] * (MAX_STROKE_POINTS + 1)},
    {"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0, 0]], "arrow": 1},
])
def test_a_mark_out_of_shape_is_refused(mark):
    assert error_of(lambda: put(with_marks(), mark)).code == "MARK_INVALID"


def test_the_tones():
    assert MARK_TONES == ("neutral", "accent", "warn", "success", "danger")
    for tone in MARK_TONES:
        assert put(with_marks(), note("m1", tone=tone)).marks[0]["tone"] == tone


def test_a_flow_holds_at_most_500_marks():
    full = with_marks(*(note(f"m{i}") for i in range(MAX_MARKS)))
    assert error_of(lambda: put(full, note("more"))).code == "TOO_MANY_MARKS"
    assert put(full, note("m3", text="New")).marks[3]["text"] == "New"
    swap = [{"op": "mark.remove", "mark": "m0"}, {"op": "mark.put", "mark": note("more")}]
    assert len(apply_ops(full, swap, by="owner").marks) == MAX_MARKS


def test_a_mark_of_an_unknown_kind_is_kept_may_go_and_is_never_replaced():
    later = {"id": "m1", "kind": "sticker", "glow": {"deep": [1]}}
    unnamed = {"type": "note"}
    start = with_marks(later, unnamed)
    assert error_of(lambda: put(start, note("m1"))).code == "MARK_INVALID"
    assert put(start, note("m2")).marks[:2] == (later, unnamed)
    assert apply_ops(start, [{"op": "mark.remove", "mark": "m1"}], by="owner").marks == (unnamed,)


def test_removing_a_mark_that_is_not_there():
    assert error_of(lambda: apply_ops(with_marks(note("m1")), [{"op": "mark.remove", "mark": "m2"}], by="owner")).code == "MARK_UNKNOWN"
    for bad in (None, "", 3, {"id": "m1"}):
        op = {"op": "mark.remove", "mark": bad}
        assert error_of(lambda op=op: apply_ops(with_marks({"type": "note"}), [op], by="owner")).code == "MARK_INVALID"


def test_the_agent_does_not_touch_marks():
    start = with_marks(note("m1"))
    assert error_of(lambda: put(start, note("m2"), by="agent")).code == "MARK_NOT_ALLOWED"
    assert error_of(lambda: apply_ops(start, [{"op": "mark.remove", "mark": "m1"}], by="agent")).code == "MARK_NOT_ALLOWED"


def test_half_an_emoji_is_refused_not_a_crash():
    half = chr(0xD83D)
    assert error_of(lambda: put(with_marks(), note("m1", text=half))).code == "GRAPH_INVALID"
    op = {"op": "update", "step": "n2", "name": half}
    assert error_of(lambda: apply_ops(line(), [op], by="owner")).code == "GRAPH_INVALID"


# ── the call as a whole ─────────────────────────────────────────────


def test_ops_apply_all_or_none_and_never_touch_the_input():
    start = line()
    before = copy.deepcopy(graph_json(start))
    failed = error_of(lambda: apply_ops(
        start,
        [{"op": "add", "ref": "reply", "kind": "send", "after": "read"},
         {"op": "update", "step": "read", "config": {"task": "changed"}},
         {"op": "remove", "step": "missing"}],
        by="agent",
    ))
    assert failed.code == "STEP_UNKNOWN"
    assert "3" in failed.message  # names the change that failed
    assert graph_json(start) == before


def test_the_result_is_a_new_graph_that_shares_nothing_with_the_input():
    start = line()
    before = copy.deepcopy(graph_json(start))
    result = apply_ops(start, [{"op": "update", "step": "read", "config": {"task": "New."}}], by="agent")
    assert result is not start
    result.by_ref("read").config["answer"].append({"name": "x", "type": "text"})
    assert graph_json(start) == before
    assert parse_graph(graph_json(result)) == result


def test_marks_and_unknown_kinds_already_in_the_graph_are_kept():
    start = parse_graph({
        "formatVersion": 1,
        "nodes": [node("n1", "later", "hologram")],
        "edges": [],
        "marks": [{"type": "note", "text": "hi"}],
    })
    result = apply_ops(start, [{"op": "update", "step": "later", "name": "Later"}], by="owner")
    assert result.node("n1").kind == "hologram"
    assert result.marks == ({"type": "note", "text": "hi"},)


def test_an_empty_list_of_ops_returns_the_same_graph():
    start = line()
    assert apply_ops(start, [], by="owner") == start


def test_at_most_200_ops_a_call():
    assert MAX_OPS == 200
    ops = [{"op": "update", "step": "read", "name": str(i)} for i in range(MAX_OPS)]
    assert apply_ops(line(), ops, by="agent").by_ref("read").name == str(MAX_OPS - 1)
    assert error_of(lambda: apply_ops(line(), ops + [ops[0]], by="agent")).code == "TOO_MANY_OPS"


def test_malformed_ops_are_refused():
    assert error_of(lambda: apply_ops(line(), {"op": "add"}, by="agent")).code == "OPS_INVALID"  # type: ignore[arg-type]
    assert error_of(lambda: apply_ops(line(), ["add"], by="agent")).code == "OP_INVALID"
    assert error_of(lambda: apply_ops(line(), [{"op": "rename", "step": "read"}], by="agent")).code == "OP_UNKNOWN"
    extra = error_of(lambda: apply_ops(line(), [{"op": "remove", "step": "read", "force": True}], by="agent"))
    assert extra.code == "OP_INVALID" and "force" in extra.message
    assert error_of(lambda: apply_ops(line(), [{"op": "update", "step": "read", "config": "task"}], by="agent")).code == "OP_INVALID"
    assert error_of(lambda: apply_ops(line(), [{"op": "remove", "step": 2}], by="agent")).code == "OP_INVALID"
    assert error_of(lambda: apply_ops(line(), [], by="")).code == "OPS_INVALID"


def test_a_result_that_breaks_the_graph_limits_is_refused_with_their_code():
    too_long = error_of(lambda: apply_ops(
        line(), [{"op": "update", "step": "read", "config": {"task": "x" * (MAX_TASK_BYTES + 1)}}], by="agent"))
    assert too_long.code == "TASK_TOO_LONG"
    full = graph([node(f"n{i}", f"s{i}") for i in range(1, MAX_NODES + 1)])
    assert error_of(lambda: apply_ops(full, [{"op": "add", "ref": "more", "kind": "agent"}], by="owner")).code == "TOO_MANY_NODES"


def test_a_config_value_that_is_not_plain_json_is_refused():
    failed = error_of(lambda: apply_ops(line(), [{"op": "update", "step": "read", "config": {"when": object()}}], by="agent"))
    assert failed.code == "GRAPH_INVALID"


# ── graph_from_steps ────────────────────────────────────────────────


MAIL_STEPS: list[dict[str, Any]] = [
    {"ref": "when", "kind": "when", "config": {"schedule": {"kind": "cron", "expr": "0 8 * * *", "tz": "Europe/Istanbul"}}},
    {"ref": "read", "kind": "agent", "name": "Read the mail",
     "config": {"profile": "mira", "task": "Summarize yesterday's mail.", "answer": [{"name": "urgent", "type": "yes_no"}]}},
    {"ref": "urgent", "kind": "check", "config": {"ref": "read", "field": "urgent", "is": True}},
    {"ref": "ask", "kind": "ask", "port": "yes",
     "config": {"question": "Send the reply?", "choices": [{"id": "send", "label": "Send"}, {"id": "skip", "label": "Skip"}]}},
    {"ref": "reply", "kind": "send", "port": "send", "config": {"target": {"kind": "owner"}, "text": "{{read}}"}},
    {"ref": "digest", "kind": "send", "after": "urgent", "port": "no", "config": {"target": {"kind": "owner"}, "text": "{{read}}"}},
]


def test_the_mail_example_builds_six_steps_and_five_connections():
    result = graph_from_steps(copy.deepcopy(MAIL_STEPS))
    assert [(n.id, n.ref, n.kind) for n in result.nodes] == [
        ("n1", "when", "when"), ("n2", "read", "agent"), ("n3", "urgent", "check"),
        ("n4", "ask", "ask"), ("n5", "reply", "send"), ("n6", "digest", "send"),
    ]
    assert [(e.id, e.source, e.port, e.target) for e in result.edges] == [
        ("e1", "n1", "out", "n2"), ("e2", "n2", "out", "n3"), ("e3", "n3", "yes", "n4"),
        ("e4", "n4", "send", "n5"), ("e5", "n3", "no", "n6"),
    ]
    assert result.by_ref("read").name == "Read the mail"
    assert parse_graph(graph_json(result)) == result


def test_a_flow_without_a_trigger_gets_a_manual_start():
    result = graph_from_steps([{"ref": "write", "kind": "agent", "config": {"profile": "mira", "task": "Write."}},
                               {"ref": "tell", "kind": "send", "config": {"text": "{{write}}"}}])
    start = result.node("n1")
    assert (start.ref, start.kind, start.config) == ("start", "when", {})
    assert edges_of(result) == {("n1", "out", "n2"), ("n2", "out", "n3")}


def test_the_manual_start_takes_the_next_free_ref_when_start_is_taken():
    result = graph_from_steps([{"ref": "write", "kind": "agent"}, {"ref": "start", "kind": "send"}])
    assert result.node("n1").ref == "start_2"


def test_after_may_name_several_earlier_steps():
    result = graph_from_steps([
        {"ref": "go", "kind": "when"},
        {"ref": "a", "kind": "agent", "after": "go"},
        {"ref": "b", "kind": "agent", "after": "go"},
        {"ref": "both", "kind": "agent", "after": ["a", "b"]},
    ])
    assert edges_of(result) == {("n1", "out", "n2"), ("n1", "out", "n3"), ("n2", "out", "n4"), ("n3", "out", "n4")}


def test_a_second_trigger_without_after_stands_alone():
    result = graph_from_steps([
        {"ref": "daily", "kind": "when", "config": {"schedule": {"kind": "every", "everyMs": 86_400_000}}},
        {"ref": "work", "kind": "agent"},
        {"ref": "by_hand", "kind": "when"},
    ])
    assert edges_of(result) == {("n1", "out", "n2")}


def test_a_step_with_an_unknown_key_is_refused_naming_the_key():
    failed = error_of(lambda: graph_from_steps([{"ref": "a", "kind": "agent", "prompt": "Hi"}]))
    assert failed.code == "STEP_INVALID"
    assert "prompt" in failed.message


def test_after_may_only_name_an_earlier_step():
    later = error_of(lambda: graph_from_steps([
        {"ref": "go", "kind": "when"},
        {"ref": "a", "kind": "agent", "after": "b"},
        {"ref": "b", "kind": "agent", "after": "go"},
    ]))
    assert later.code == "STEP_ORDER"
    itself = error_of(lambda: graph_from_steps([{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "after": "a"}]))
    assert itself.code == "STEP_ORDER"
    missing = error_of(lambda: graph_from_steps([{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "after": "zz"}]))
    assert missing.code == "STEP_UNKNOWN"


def test_steps_are_checked_strictly():
    cases: list[tuple[Any, str]] = [
        ([], "STEPS_INVALID"),
        ("steps", "STEPS_INVALID"),
        (["a"], "STEP_INVALID"),
        ([{"kind": "agent"}], "REF_INVALID"),
        ([{"ref": "Bad", "kind": "agent"}], "REF_INVALID"),
        ([{"ref": "a", "kind": "agent"}, {"ref": "a", "kind": "send"}], "REF_TAKEN"),
        ([{"ref": "a", "kind": "hologram"}], "KIND_UNKNOWN"),
        ([{"ref": "a"}], "KIND_UNKNOWN"),
        ([{"ref": "a", "kind": "agent", "config": ["x"]}], "STEP_INVALID"),
        ([{"ref": "a", "kind": "agent", "name": 3}], "STEP_INVALID"),
        ([{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "after": []}], "STEP_INVALID"),
        ([{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "after": ["go", "go"]}], "STEP_INVALID"),
        ([{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "port": 1}], "STEP_INVALID"),
        ([{"ref": "go", "kind": "when"}, {"ref": "c", "kind": "check"}, {"ref": "a", "kind": "agent"}], "PORT_NEEDED"),
        ([{"ref": "go", "kind": "when"}, {"ref": "a", "kind": "agent", "port": "yes"}], "PORT_UNKNOWN"),
        ([{"ref": "go", "kind": "when"}, {"ref": "late", "kind": "when", "after": "go"}], "TRIGGER_HAS_INPUT"),
        ([{"ref": f"s{i}", "kind": "agent"} for i in range(MAX_NODES + 1)], "TOO_MANY_NODES"),
        ([{"ref": "a", "kind": "agent", "config": {"task": "x" * (MAX_TASK_BYTES + 1)}}], "TASK_TOO_LONG"),
    ]
    for steps, code in cases:
        assert error_of(lambda steps=steps: graph_from_steps(steps)).code == code, steps


def test_a_hundred_steps_that_need_a_start_are_too_many():
    steps = [{"ref": f"s{i}", "kind": "agent"} for i in range(MAX_NODES)]
    assert error_of(lambda: graph_from_steps(steps)).code == "TOO_MANY_NODES"
    assert len(graph_from_steps([{"ref": "go", "kind": "when"}, *steps[1:]]).nodes) == MAX_NODES


def test_graph_from_steps_does_not_keep_the_callers_dicts():
    steps = copy.deepcopy(MAIL_STEPS)
    result = graph_from_steps(steps)
    steps[1]["config"]["answer"].append({"name": "x", "type": "text"})
    assert result.by_ref("read").config["answer"] == [{"name": "urgent", "type": "yes_no"}]
