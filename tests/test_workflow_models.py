"""The workflows contract: the graph, records, references, step facts and views."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from flowly.config.loader import load_config, save_config
from flowly.config.schema import Config, WorkflowsConfig
from flowly.workflows import enabled
from flowly.workflows.models import (
    FIELD_TYPES,
    FORMAT_VERSION,
    KINDS,
    MARK_KINDS,
    MAX_GRAPH_BYTES,
    MAX_IMAGES_PER_DAY,
    MAX_MARK_TEXT,
    MAX_MARKS,
    MAX_NODES,
    MAX_OUTPUT_CHARS,
    MAX_RUNS_AT_ONCE,
    MAX_STEPS_AT_ONCE,
    MAX_STROKE_POINTS,
    MAX_TASK_BYTES,
    MAX_VIDEOS_PER_DAY,
    MEDIA_WINDOW_SECONDS,
    OUTPUT_PREVIEW_CHARS,
    RUN_STATUSES,
    SESSION_PREFIX,
    STEP_STATUSES,
    WORKFLOW_STATES,
    AnswerField,
    Edge,
    Graph,
    GraphError,
    Node,
    Run,
    Step,
    StepOutput,
    Wait,
    Workflow,
    answer_fields,
    ask_choices,
    graph_json,
    parse_graph,
    parse_session_key,
    ports_of,
    run_view,
    session_key,
    step_view,
    workflow_view,
)
from flowly.workflows.refs import refs_in, render
from flowly.workflows.runners.base import (
    StepContext,
    StepFailed,
    StepRunner,
    StepWaiting,
)
from flowly.workflows.step_binding import (
    WORKFLOW_STEP,
    StepFacts,
    current_step,
    facts_from_wire,
    facts_to_wire,
)

# ── helpers ─────────────────────────────────────────────────────────


def node(id: str, ref: str, kind: str = "agent", **config: Any) -> dict[str, Any]:
    return {"id": id, "ref": ref, "kind": kind, "name": "", "config": config}


def edge(id: str, source: str, target: str, port: str = "out") -> dict[str, Any]:
    return {"id": id, "from": source, "port": port, "to": target}


def raw_graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> dict:
    return {"formatVersion": 1, "nodes": nodes, "edges": edges or [], "marks": []}


def mail_graph() -> Graph:
    return parse_graph(raw_graph(
        [
            node("n1", "start", "when", schedule={"kind": "cron", "expr": "0 9 * * *",
                                                  "tz": "Europe/Istanbul"}),
            node("n2", "read", "agent", profile="mira", task="Summarize mail",
                 answer=[{"name": "urgent", "type": "yes_no"}]),
            {"id": "n3", "ref": "urgent", "kind": "check", "name": "",
             "config": {"ref": "read", "field": "urgent", "is": True}},
            node("n4", "ok", "ask", question="Send {{read}}?"),
            node("n5", "by_hand", "when"),
        ],
        [edge("e1", "n1", "n2"), edge("e2", "n2", "n3"), edge("e3", "n3", "n4", "yes"),
         edge("e4", "n5", "n2")],
    ))


def graph_error(raw: Any) -> GraphError:
    with pytest.raises(GraphError) as caught:
        parse_graph(raw)
    return caught.value


# ── constants ───────────────────────────────────────────────────────


def test_the_contract_constants():
    assert FORMAT_VERSION == 1
    assert (MAX_NODES, MAX_TASK_BYTES, MAX_GRAPH_BYTES) == (100, 64 * 1024, 1024 * 1024)
    assert (MAX_STEPS_AT_ONCE, MAX_RUNS_AT_ONCE) == (4, 4)
    assert (OUTPUT_PREVIEW_CHARS, MAX_OUTPUT_CHARS) == (600, 32_000)
    assert SESSION_PREFIX == "desktop:profile-flow:"
    assert KINDS == ("when", "agent", "check", "ask", "send", "code", "image", "video", "file")
    assert (MAX_IMAGES_PER_DAY, MAX_VIDEOS_PER_DAY, MEDIA_WINDOW_SECONDS) == (20, 3, 24 * 3600.0)
    assert WORKFLOW_STATES == ("draft", "on", "paused")
    assert RUN_STATUSES == ("running", "waiting", "done", "failed", "stopped", "skipped")
    assert STEP_STATUSES == ("pending", "running", "waiting", "done", "failed", "skipped",
                             "interrupted", "stopped")
    assert FIELD_TYPES == ("text", "number", "yes_no", "list", "choice")
    assert MARK_KINDS == ("note", "text", "shape", "pen")
    assert (MAX_MARKS, MAX_STROKE_POINTS, MAX_MARK_TEXT) == (500, 2000, 4000)


# ── the graph ───────────────────────────────────────────────────────


def test_graph_round_trips_with_an_unknown_kind_and_marks():
    raw = {"formatVersion": 1, "nodes": [{"id": "n1", "ref": "a", "kind": "hologram", "config": {"x": 1}}],
           "edges": [], "marks": [{"type": "note", "text": "hi"}]}
    assert graph_json(parse_graph(raw)) == {**raw, "nodes": [{**raw["nodes"][0], "name": ""}]}


def test_a_full_graph_round_trips_with_layout_and_ports():
    raw = raw_graph(
        [{**node("n1", "start", "when"), "layout": {"x": 10.5, "y": 20}},
         node("n2", "judge", "check", profile="mira", question="Urgent?"),
         node("n3", "tell", "send", text="{{judge}}")],
        [edge("e1", "n1", "n2"), edge("e2", "n2", "n3", "yes")],
    )
    graph = parse_graph(raw)
    assert graph_json(graph) == raw
    assert parse_graph(graph_json(graph)) == graph
    assert graph.nodes[0].layout == {"x": 10.5, "y": 20}
    assert graph.edges[1] == Edge(id="e2", source="n2", port="yes", target="n3")


def test_a_graph_given_as_json_text_parses():
    raw = raw_graph([node("n1", "a")])
    assert parse_graph(json.dumps(raw)) == parse_graph(raw)
    assert parse_graph(json.dumps(raw).encode()) == parse_graph(raw)


def test_the_parsed_graph_does_not_share_the_callers_dicts():
    raw = raw_graph([node("n1", "a", task="x")])
    raw["marks"] = [{"type": "note"}]
    graph = parse_graph(raw)
    raw["nodes"][0]["config"]["task"] = "changed"
    raw["marks"][0]["type"] = "changed"
    assert graph.nodes[0].config == {"task": "x"}
    assert graph.marks == ({"type": "note"},)
    out = graph_json(graph)
    out["nodes"][0]["config"]["task"] = "changed again"
    assert graph.nodes[0].config == {"task": "x"}


def test_a_newer_format_version_is_refused():
    with pytest.raises(GraphError) as e:
        parse_graph({"formatVersion": 2, "nodes": [], "edges": []})
    assert e.value.code == "FORMAT_NEWER"
    assert e.value.message


@pytest.mark.parametrize("version", [None, 0, -1, "1", 1.0, True])
def test_a_missing_or_bad_format_version_is_refused(version):
    raw: dict[str, Any] = {"nodes": [], "edges": []}
    if version is not None:
        raw["formatVersion"] = version
    assert graph_error(raw).code == "FORMAT_INVALID"


@pytest.mark.parametrize("raw", [None, [], "not json", b"\xff", 3, '["a list"]'])
def test_something_that_is_not_a_graph_is_refused(raw):
    assert graph_error(raw).code == "GRAPH_INVALID"


def test_nodes_edges_and_marks_must_be_lists():
    assert graph_error({"formatVersion": 1, "nodes": {}, "edges": []}).code == "GRAPH_INVALID"
    assert graph_error({"formatVersion": 1, "nodes": [], "edges": {}}).code == "GRAPH_INVALID"
    assert graph_error({"formatVersion": 1, "nodes": [], "edges": [], "marks": "x"}).code == "GRAPH_INVALID"
    assert graph_error({"formatVersion": 1, "nodes": [], "edges": [], "marks": [1]}).code == "MARK_INVALID"
    assert parse_graph({"formatVersion": 1}) == Graph(format_version=1, nodes=(), edges=())


def test_limits():
    many = [node(f"n{i}", f"s{i}") for i in range(MAX_NODES + 1)]
    assert graph_error(raw_graph(many)).code == "TOO_MANY_NODES"
    assert len(parse_graph(raw_graph(many[:MAX_NODES])).nodes) == MAX_NODES

    assert graph_error(raw_graph([node("n1", "a"), node("n2", "a")])).code == "DUPLICATE_REF"
    assert graph_error(raw_graph([node("n1", "a"), node("n1", "b")])).code == "DUPLICATE_ID"
    assert graph_error(raw_graph(
        [node("n1", "a"), node("n2", "b")], [edge("e1", "n1", "n2"), edge("e1", "n2", "n1")],
    )).code == "DUPLICATE_ID"

    assert graph_error(raw_graph([node("n1", "a")], [edge("e1", "n1", "n9")])).code == "EDGE_UNKNOWN_NODE"
    assert graph_error(raw_graph([node("n1", "a")], [edge("e1", "n9", "n1")])).code == "EDGE_UNKNOWN_NODE"


def test_a_long_text_anywhere_in_a_config_is_refused():
    long_text = "x" * (MAX_TASK_BYTES + 1)
    assert graph_error(raw_graph([node("n1", "a", task=long_text)])).code == "TASK_TOO_LONG"
    nested = node("n1", "a", answer=[{"name": "f", "type": "choice", "options": [long_text]}])
    assert graph_error(raw_graph([nested])).code == "TASK_TOO_LONG"
    # The limit is in bytes: 2-byte characters reach it at half the length.
    assert graph_error(raw_graph([node("n1", "a", task="ç" * (MAX_TASK_BYTES // 2 + 1))])).code == "TASK_TOO_LONG"
    assert parse_graph(raw_graph([node("n1", "a", task="x" * MAX_TASK_BYTES)]))


def test_a_graph_past_one_mebibyte_is_refused():
    text = "x" * (60 * 1024)
    nodes = [node(f"n{i}", f"s{i}", task=text) for i in range(18)]
    assert len(json.dumps(raw_graph(nodes))) > MAX_GRAPH_BYTES
    assert graph_error(raw_graph(nodes)).code == "GRAPH_TOO_LARGE"
    assert graph_error(json.dumps(raw_graph(nodes))).code == "GRAPH_TOO_LARGE"


def test_a_graph_that_is_not_plain_json_is_refused():
    assert graph_error(raw_graph([node("n1", "a", value=float("nan"))])).code == "GRAPH_INVALID"
    assert graph_error(raw_graph([node("n1", "a", value={1, 2})])).code == "GRAPH_INVALID"


@pytest.mark.parametrize("bad", [
    {"id": "n1", "ref": "a"},                                          # no kind
    {"id": "n1", "ref": "a", "kind": ""},
    {"id": "n1", "ref": "a", "kind": 3},
    {"id": "", "ref": "a", "kind": "agent"},
    {"id": "n:1", "ref": "a", "kind": "agent"},                        # ':' would break session keys
    {"id": "n" * 65, "ref": "a", "kind": "agent"},
    {"id": "n1", "ref": "a", "kind": "agent", "name": 3},
    {"id": "n1", "ref": "a", "kind": "agent", "config": []},
    {"id": "n1", "ref": "a", "kind": "agent", "layout": {"x": "1"}},
    {"id": "n1", "ref": "a", "kind": "agent", "layout": {"x": True}},
    {"id": "n1", "ref": "a", "kind": "agent", "layout": {"x": 10**400}},
    {"id": "n1", "ref": "a", "kind": "agent", "layout": [1, 2]},
    "n1",
])
def test_a_malformed_node_is_refused(bad):
    assert graph_error(raw_graph([bad])).code == "NODE_INVALID"


@pytest.mark.parametrize("ref", ["", "A", "1a", "_a", "a-b", "a.b", "a" * 41, None, 3])
def test_a_ref_must_be_a_short_lowercase_name(ref):
    assert graph_error(raw_graph([{"id": "n1", "ref": ref, "kind": "agent"}])).code == "REF_INVALID"


def test_good_refs_parse():
    for ref in ("a", "read", "read_mail_2", "a" * 40):
        assert parse_graph(raw_graph([node("n1", ref)])).nodes[0].ref == ref


@pytest.mark.parametrize("bad", [
    {"id": "e1", "from": "n1", "to": "n2", "port": ""},
    {"id": "e1", "from": "n1", "to": "n2", "port": 1},
    {"id": "e1", "from": 1, "to": "n2"},
    {"id": "e1", "from": "n1"},
    {"id": "e:1", "from": "n1", "to": "n2"},
    {"from": "n1", "to": "n2"},
    ["n1", "n2"],
])
def test_a_malformed_edge_is_refused(bad):
    assert graph_error(raw_graph([node("n1", "a"), node("n2", "b")], [bad])).code == "EDGE_INVALID"


def test_an_edge_without_a_port_leaves_the_out_port():
    graph = parse_graph(raw_graph([node("n1", "a"), node("n2", "b")],
                                  [{"id": "e1", "from": "n1", "to": "n2"}]))
    assert graph.edges[0].port == "out"


def test_graph_lookups():
    graph = mail_graph()
    assert graph.node("n2").ref == "read"
    assert graph.node("nope") is None
    assert graph.by_ref("urgent").id == "n3"
    assert graph.by_ref("nope") is None
    assert [e.id for e in graph.incoming("n2")] == ["e1", "e4"]
    assert [e.id for e in graph.outgoing("n2")] == ["e2"]
    assert graph.incoming("n1") == ()
    assert isinstance(graph.incoming("n2"), tuple)


def test_ports():
    check = Node(id="n1", ref="c", kind="check", name="", config={})
    ask = Node(id="n2", ref="q", kind="ask", name="", config={"choices": [{"id": "send"}, {"id": "skip"}]})
    agent = Node(id="n3", ref="a", kind="agent", name="", config={})
    plain_ask = Node(id="n4", ref="p", kind="ask", name="", config={})
    unknown = Node(id="n5", ref="h", kind="hologram", name="", config={})
    assert ports_of(check) == ("yes", "no")
    assert ports_of(ask) == ("send", "skip")
    assert ports_of(agent) == ("out",)
    assert ports_of(plain_ask) == ("approve", "reject")
    assert ports_of(unknown) == ("out",)


def test_ask_choices_default_label_and_limit():
    assert ask_choices(Node("n1", "q", "ask", "", {})) == (
        {"id": "approve", "label": "Approve"}, {"id": "reject", "label": "Reject"})
    given = Node("n1", "q", "ask", "", {"choices": [
        {"id": "send", "label": "Send it"}, {"id": "skip"}, "later", {"label": "no id"},
        {"id": "send", "label": "twice"}, {"id": "e"}, {"id": "f"}]})
    assert ask_choices(given) == (
        {"id": "send", "label": "Send it"}, {"id": "skip", "label": "skip"},
        {"id": "later", "label": "later"}, {"id": "e", "label": "e"})
    assert ask_choices(Node("n1", "q", "ask", "", {"choices": "nope"}))[0]["id"] == "approve"
    assert ask_choices(Node("n1", "q", "ask", "", {"choices": [{"id": ""}]}))[0]["id"] == "approve"


def test_answer_fields():
    agent = Node("n1", "read", "agent", "", {"answer": [
        {"name": "urgent", "type": "yes_no"},
        {"name": "count", "type": "number", "optional": True},
        {"name": "mood", "type": "choice", "options": ["calm", "busy"]},
        {"name": "bad", "type": "colour"},                          # unknown type
        {"name": "urgent", "type": "text"},                         # duplicate name
        {"name": "empty_choice", "type": "choice"},                 # choice with no options
        "junk",
    ]})
    assert answer_fields(agent) == (
        AnswerField("urgent", "yes_no"),
        AnswerField("count", "number", optional=True),
        AnswerField("mood", "choice", options=("calm", "busy")),
    )
    judged = Node("n2", "j", "check", "", {"profile": "mira", "question": "Urgent?"})
    assert answer_fields(judged) == (
        AnswerField("answer", "yes_no"), AnswerField("reason", "text", optional=True))
    by_field = Node("n3", "f", "check", "", {"field": "read.urgent", "is": True})
    assert answer_fields(by_field) == ()
    assert answer_fields(Node("n4", "s", "send", "", {"answer": [{"name": "x", "type": "text"}]})) == ()
    assert answer_fields(Node("n5", "a", "agent", "", {})) == ()


def test_answer_fields_stop_at_thirty_two():
    many = [{"name": f"f{i}", "type": "text"} for i in range(40)]
    assert len(answer_fields(Node("n1", "a", "agent", "", {"answer": many}))) == 32


def test_graph_error_carries_code_and_message():
    err = GraphError("REF_UNKNOWN", "No step is called read.")
    assert isinstance(err, ValueError)
    assert (err.code, err.message, str(err)) == ("REF_UNKNOWN", "No step is called read.",
                                                 "No step is called read.")


# ── session keys ────────────────────────────────────────────────────


def test_session_key_round_trip():
    assert parse_session_key(session_key("r1", "n2")) == ("r1", "n2")
    assert session_key("r1", "n2") == "desktop:profile-flow:r1:n2"
    assert parse_session_key(session_key("A-b_9" * 12, "n" * 64)) == ("A-b_9" * 12, "n" * 64)


@pytest.mark.parametrize("run_id,node_id", [("", "n"), ("r", ""), ("r:1", "n"), ("r", "n 1"),
                                            ("r" * 65, "n"), ("r", "n/1")])
def test_session_key_refuses_ids_it_cannot_read_back(run_id, node_id):
    with pytest.raises(ValueError):
        session_key(run_id, node_id)


@pytest.mark.parametrize("value", [None, 3, "", "desktop:profile-flow:", "desktop:profile-flow:r1",
                                   "desktop:profile-flow:r1:", "desktop:profile-flow::n1",
                                   "desktop:profile-flow:r1:n1:x", "desktop:profile-room:r1:n1",
                                   "Desktop:profile-flow:r1:n1", "desktop:profile-flow:r 1:n1"])
def test_parse_session_key_returns_none_for_anything_else(value):
    assert parse_session_key(value) is None


# ── references ──────────────────────────────────────────────────────


def test_refs_in():
    assert refs_in("a {{read.urgent}} b {{read}}") == [("read", "urgent"), ("read", "")]


def test_refs_in_allows_spaces_and_ignores_what_is_not_a_reference():
    assert refs_in("{{ read.urgent }} {{Read}} {{a.b.c}} {read} {{}} {{ 9x }}") == [("read", "urgent")]
    assert refs_in("") == []


def test_render():
    inputs = {
        "read": StepOutput(text="Three mails.", fields={"urgent": True, "late": False,
                                                       "names": ["Ada", "Bo"], "count": 3,
                                                       "ratio": 2.0, "score": 2.5}),
    }
    assert render("{{read.urgent}}", inputs) == "yes"
    assert render("{{ read.late }}", inputs) == "no"
    assert render("Got: {{read}}", inputs) == "Got: Three mails."
    assert render("{{read.names}}", inputs) == "Ada, Bo"
    assert render("{{read.count}} {{read.ratio}} {{read.score}}", inputs) == "3 2 2.5"
    assert render("no references", inputs) == "no references"
    with pytest.raises(GraphError) as e:
        render("{{read.missing}}", inputs)
    assert e.value.code == "REF_UNKNOWN"
    with pytest.raises(GraphError) as e:
        render("{{other}}", inputs)
    assert e.value.code == "REF_UNKNOWN"


def test_render_never_turns_a_missing_value_into_empty_text():
    inputs = {"read": StepOutput(text="", fields={"note": None})}
    with pytest.raises(GraphError) as e:
        render("{{read.note}}", inputs)
    assert e.value.code == "REF_UNKNOWN"
    # An empty text is a value the step really gave, not a missing one.
    assert render("[{{read}}]", inputs) == "[]"


def test_render_does_not_read_references_inside_a_filled_value():
    inputs = {"read": StepOutput(text="{{secret}}"), "secret": StepOutput(text="leak")}
    assert render("{{read}}", inputs) == "{{secret}}"


def test_render_lists_mix_types_and_dicts_read_as_json():
    inputs = {"r": StepOutput(fields={"xs": [True, 2, "c"], "obj": {"a": 1}})}
    assert render("{{r.xs}}", inputs) == "yes, 2, c"
    assert render("{{r.obj}}", inputs) == '{"a": 1}'


# ── records ─────────────────────────────────────────────────────────


def test_step_output_defaults_are_not_shared():
    a, b = StepOutput(), StepOutput()
    a.fields["x"] = 1
    a.files.append("f")
    assert b.fields == {} and b.files == [] and b.port == "out" and b.detail == {}


def test_records_round_trip_through_json():
    graph = mail_graph()
    output = StepOutput(text="t", fields={"urgent": True}, files=["/tmp/a"], port="yes",
                        detail={"sent": True})
    wf = Workflow(id="w1", name="Mail", state="on", graph=graph, revision=3,
                  created_at=1.0, updated_at=2.0, content_revision=2)
    run = Run(id="r1", workflow_id="w1", revision=3, graph=graph,
              trigger={"kind": "schedule", "by": "cron"}, mode="trial", status="waiting",
              started_at=5.0, ended_at=None, error="", fired="n1")
    step = Step(run_id="r1", node_id="n2", attempt=2, status="done", input={"task": "x"},
                output=output, error="", started_at=6.0, ended_at=7.0,
                tie={"profile": "mira", "turnRunId": "t1"})
    pending = Step(run_id="r1", node_id="n3")
    wait = Wait(id="w9", run_id="r1", node_id="n4", kind="ask", question="Send?",
                choices=[{"id": "approve", "label": "Approve"}], asked_at=8.0,
                answered_at=9.0, answer="approve", text="ok", by="owner",
                ref={"profile": "mira", "approvalId": "a1"})
    # The change counter is the store's, kept beside the record, never in it.
    assert "seq" not in replace(run, seq=4).to_json()
    assert Run.from_json(replace(run, seq=4).to_json()).seq == 0
    for record in (output, wf, run, step, pending, wait):
        raw = record.to_json()
        assert json.loads(json.dumps(raw)) == raw          # plain JSON
        assert type(record).from_json(raw) == record
        assert type(record).from_json(json.loads(json.dumps(raw))) == record


def test_a_flow_from_before_content_revisions_changed_at_its_own_revision():
    raw = Workflow("w1", "Mail", "on", mail_graph(), 7, 1.0, 2.0, content_revision=5).to_json()
    assert raw["contentRevision"] == 5
    assert Workflow.from_json({k: v for k, v in raw.items() if k != "contentRevision"}).content_revision == 7
    with pytest.raises(ValueError):
        Workflow.from_json({**raw, "contentRevision": "5"})


@pytest.mark.parametrize("cls,raw", [
    (StepOutput, {"text": 3}),
    (StepOutput, {"files": "a"}),
    (StepOutput, {"fields": []}),
    (StepOutput, None),
    (Step, {"runId": "r1", "nodeId": "n1", "status": "dancing"}),
    (Step, {"runId": "r1", "nodeId": "n1", "attempt": 0}),
    (Step, {"runId": "r1"}),
    (Wait, {"id": "w", "runId": "r", "nodeId": "n", "kind": "poll", "question": "",
            "choices": [], "askedAt": 1.0}),
    (Run, {"id": "r", "workflowId": "w", "revision": 1, "graph": {"formatVersion": 9},
           "trigger": {}, "mode": "live", "status": "running", "startedAt": 1.0}),
    (Run, {"id": "r", "workflowId": "w", "revision": 1,
           "graph": {"formatVersion": 1, "nodes": [], "edges": []},
           "trigger": {}, "mode": "dry", "status": "running", "startedAt": 1.0}),
    (Workflow, {"id": "w", "name": "x", "state": "maybe", "revision": 1,
                "graph": {"formatVersion": 1}, "createdAt": 1.0, "updatedAt": 1.0}),
])
def test_from_json_refuses_a_malformed_record(cls, raw):
    with pytest.raises(ValueError):
        cls.from_json(raw)


# ── views ───────────────────────────────────────────────────────────


def test_views_keep_previews_short():
    step = Step(run_id="r1", node_id="n2", status="done",
                output=StepOutput(text="x" * 5000, fields={"a": 1}, files=["/f"], detail={"d": 1}),
                input={"task": "t"}, started_at=1.0, ended_at=2.0)
    brief = step_view(step)
    assert brief == {"nodeId": "n2", "attempt": 1, "status": "done", "startedAt": 1.0,
                     "endedAt": 2.0, "preview": "x" * OUTPUT_PREVIEW_CHARS, "error": "",
                     "port": "out"}
    full = step_view(step, full=True)
    assert full["output"] == {"text": "x" * 5000, "fields": {"a": 1}, "files": ["/f"],
                              "detail": {"d": 1}}
    assert full["input"] == {"task": "t"}
    assert full["preview"] == "x" * OUTPUT_PREVIEW_CHARS


def test_a_step_without_output_has_an_empty_preview():
    step = Step(run_id="r1", node_id="n2", status="failed", error="boom")
    assert step_view(step)["preview"] == "" and step_view(step)["port"] == ""
    assert step_view(step, full=True)["output"] is None
    assert step_view(step)["error"] == "boom"


def test_the_run_view():
    graph = mail_graph()
    run = Run(id="r1", workflow_id="w1", revision=2, graph=graph, trigger={"kind": "manual"},
              mode="live", status="waiting", started_at=1.0, fired="n5")
    steps = [
        Step("r1", "n2", attempt=1, status="failed", error="first", started_at=1.0, ended_at=2.0),
        Step("r1", "n1", attempt=1, status="skipped"),
        Step("r1", "n2", attempt=2, status="done", output=StepOutput(text="ok"),
             started_at=3.0, ended_at=4.0),
        Step("r1", "n4", attempt=1, status="waiting"),
    ]
    waits = [
        Wait("w1", "r1", "n4", "ask", "Send?", [{"id": "approve", "label": "Approve"}], 5.0),
        Wait("w0", "r1", "n2", "interrupted", "Again?", [], 2.5, answered_at=3.0, answer="again"),
    ]
    view = run_view(run, steps, waits)
    assert set(view) == {"id", "workflowId", "revision", "seq", "mode", "status", "trigger",
                         "startedAt", "endedAt", "error", "steps", "waits"}
    assert view["seq"] == 0  # never saved; the store numbers each saved change
    assert run_view(replace(run, seq=7), steps, waits)["seq"] == 7
    assert view["workflowId"] == "w1" and view["revision"] == 2 and view["status"] == "waiting"
    assert view["endedAt"] is None and view["trigger"] == {"kind": "manual"}
    # One row a node (its newest attempt), in the graph's order.
    assert [(s["nodeId"], s["attempt"], s["status"]) for s in view["steps"]] == [
        ("n1", 1, "skipped"), ("n2", 2, "done"), ("n4", 1, "waiting")]
    # Open waits only.
    assert view["waits"] == [{"id": "w1", "nodeId": "n4", "kind": "ask", "question": "Send?",
                              "choices": [{"id": "approve", "label": "Approve"}], "askedAt": 5.0,
                              "closesAt": 5.0 + 24 * 3600}]
    json.dumps(view)


def test_the_workflow_view():
    graph = parse_graph(raw_graph(
        [{**node("n1", "start", "when", schedule={"kind": "cron", "expr": "0 9 * * *",
                                                  "tz": "Europe/Istanbul"}), "layout": {"x": 5, "y": 6}},
         node("n2", "hand", "when"),
         node("n3", "tick", "when", schedule={"kind": "every", "everyMs": 60_000}),
         node("n4", "once", "when", schedule={"kind": "at", "at": "2026-12-24T09:00:00+03:00"}),
         node("n5", "broken", "when", schedule={"kind": "lunar"}),
         node("n6", "read", "agent", profile="mira", task="t")],
        [edge("e1", "n1", "n6")],
    ))
    wf = Workflow(id="w1", name="Mail", state="draft", graph=graph, revision=4,
                  created_at=1.0, updated_at=2.0)
    places = {"n1": (0, 0), "n2": (0, 1), "n3": (0, 2), "n4": (0, 3), "n5": (0, 4), "n6": (1, 0)}
    problems = [{"level": "error", "nodeId": "n5", "code": "SCHEDULE_INVALID", "message": "Bad."}]
    last_run = {"id": "r1", "status": "done", "startedAt": 1.0, "endedAt": 2.0,
                "steps": [], "mode": "live"}
    view = workflow_view(wf, places=places, problems=problems, last_run=last_run)
    assert set(view) == {"id", "name", "state", "revision", "nodes", "edges", "triggers",
                         "problems", "lastRun", "liveRun", "marks"}
    assert view["marks"] == []
    assert view["liveRun"] is None
    assert (view["id"], view["name"], view["state"], view["revision"]) == ("w1", "Mail", "draft", 4)
    assert view["nodes"][0] == {"id": "n1", "ref": "start", "kind": "when", "name": "",
                                "config": graph.nodes[0].config, "col": 0, "row": 0, "x": 5, "y": 6}
    assert view["nodes"][5] == {"id": "n6", "ref": "read", "kind": "agent", "name": "",
                                "config": {"profile": "mira", "task": "t"}, "col": 1, "row": 0}
    assert view["edges"] == [{"id": "e1", "from": "n1", "port": "out", "to": "n6"}]
    assert view["triggers"] == [
        {"nodeId": "n1", "kind": "cron", "expr": "0 9 * * *", "tz": "Europe/Istanbul", "nextRunAt": None},
        {"nodeId": "n2", "kind": "manual", "nextRunAt": None},
        {"nodeId": "n3", "kind": "every", "everyMs": 60_000, "nextRunAt": None},
        {"nodeId": "n4", "kind": "at", "at": "2026-12-24T09:00:00+03:00", "nextRunAt": None},
    ]
    assert view["problems"] == problems
    assert view["lastRun"] == {"id": "r1", "status": "done", "startedAt": 1.0, "endedAt": 2.0}
    assert workflow_view(wf, places=places, problems=[], last_run=None)["lastRun"] is None
    view["nodes"][5]["config"]["task"] = "changed"
    assert graph.nodes[5].config["task"] == "t"
    json.dumps(view)


def test_the_workflow_view_carries_the_live_run_and_the_next_fire_of_each_trigger():
    graph = parse_graph(raw_graph([
        node("n1", "start", "when", schedule={"kind": "cron", "expr": "0 9 * * *"}),
        node("n2", "hand", "when"),
        node("n3", "tick", "when", schedule={"kind": "every", "everyMs": 60_000}),
        node("n4", "read", "agent", profile="mira", task="t"),
    ]))
    wf = Workflow("w1", "Mail", "on", graph, 2, 1.0, 2.0)
    live = {"id": "r2", "workflowId": "w1", "seq": 3, "status": "waiting", "steps": [{"nodeId": "n4"}],
            "waits": []}
    view = workflow_view(
        wf, places={}, problems=[], last_run={"id": "r3", "status": "skipped", "startedAt": 9.0, "endedAt": 9.0},
        live_run=live,
        # A manual trigger never has a next time, even if one is given; a value that is not
        # whole milliseconds is no time at all.
        next_runs={"n1": 1_766_563_200_000, "n2": 5, "n3": True, "n4": 7},
    )
    assert view["liveRun"] == live and view["liveRun"] is not live
    assert view["lastRun"]["id"] == "r3"
    assert [(t["nodeId"], t["nextRunAt"]) for t in view["triggers"]] == [
        ("n1", 1_766_563_200_000), ("n2", None), ("n3", None)]
    view["liveRun"]["steps"][0]["nodeId"] = "changed"
    assert live["steps"][0]["nodeId"] == "n4"
    json.dumps(view)


def test_a_node_the_layout_did_not_place_still_gets_a_place():
    graph = parse_graph(raw_graph([node("n1", "a")]))
    wf = Workflow("w1", "x", "draft", graph, 1, 1.0, 1.0)
    view = workflow_view(wf, places={}, problems=[], last_run=None)
    assert (view["nodes"][0]["col"], view["nodes"][0]["row"]) == (0, 0)


def test_the_view_carries_points_marks_and_the_content_revision():
    marks = [{"id": "m1", "kind": "pen", "x": 0, "y": 0, "points": [[0, 0]]}, {"type": "later"}]
    graph = parse_graph({**raw_graph([{**node("n1", "a"), "layout": {"x": 5.25, "y": 6}}, node("n2", "b"), node("n3", "c")]),
                         "marks": marks})
    wf = Workflow("w1", "x", "draft", graph, 4, 1.0, 1.0)
    view = workflow_view(wf, places={}, problems=[], last_run=None,
                         points={"n1": (5.25, 6.0), "n2": (292.0, -78.6666), "n3": (-0.01, 10.0)}, content_revision=3)
    assert [n["at"] for n in view["nodes"]] == [{"x": 5.2, "y": 6}, {"x": 292, "y": -78.7}, {"x": 0, "y": 10}]
    assert json.dumps(view["nodes"][1]["at"]) == '{"x": 292, "y": -78.7}'
    assert json.dumps(view["nodes"][2]["at"]) == '{"x": 0, "y": 10}'
    assert (view["nodes"][0]["x"], view["nodes"][0]["y"]) == (5.25, 6)
    assert "x" not in view["nodes"][1]
    assert view["contentRevision"] == 3
    assert view["marks"] == marks
    view["marks"][0]["points"].append([1, 1])
    assert graph.marks[0]["points"] == [[0, 0]]
    plain = workflow_view(wf, places={}, problems=[], last_run=None)
    assert "contentRevision" not in plain and "at" not in plain["nodes"][0]
    assert plain["marks"] == marks


# ── step facts ──────────────────────────────────────────────────────


def test_facts_wire_round_trip_and_malformed_is_none():
    facts = StepFacts(run_id="r1", node_id="n2", trial=True, answer=(
        AnswerField("urgent", "yes_no"), AnswerField("mood", "choice", options=("calm", "busy")),
        AnswerField("note", "text", optional=True)))
    wire = facts_to_wire(facts)
    assert wire == {"runId": "r1", "nodeId": "n2", "trial": True, "answer": [
        {"name": "urgent", "type": "yes_no", "optional": False, "options": []},
        {"name": "mood", "type": "choice", "optional": False, "options": ["calm", "busy"]},
        {"name": "note", "type": "text", "optional": True, "options": []}],
        "task": "", "endsOnAnswer": False, "sendsLater": False}
    assert facts_from_wire(json.loads(json.dumps(wire))) == facts
    assert facts_from_wire({"runId": "r1", "nodeId": "n2"}) == StepFacts("r1", "n2")

    good_field = {"name": "a", "type": "text", "optional": False, "options": []}
    for bad in (
        None, "x", [], {},
        {"runId": 1, "nodeId": "n2"},
        {"runId": "r1", "nodeId": None},
        {"runId": "r:1", "nodeId": "n2"},
        {"runId": "r1", "nodeId": "n2", "trial": "yes"},
        {"runId": "r1", "nodeId": "n2", "answer": "a"},
        {"runId": "r1", "nodeId": "n2", "answer": ["a"]},
        {"runId": "r1", "nodeId": "n2", "answer": [{**good_field, "type": "colour"}]},
        {"runId": "r1", "nodeId": "n2", "answer": [{**good_field, "name": 3}]},
        {"runId": "r1", "nodeId": "n2", "answer": [{**good_field, "optional": "no"}]},
        {"runId": "r1", "nodeId": "n2", "answer": [{**good_field, "options": "abc"}]},
        {"runId": "r1", "nodeId": "n2", "answer": [{**good_field, "type": "choice"}]},
        {"runId": "r1", "nodeId": "n2", "answer": [good_field, good_field]},
        {"runId": "r1", "nodeId": "n2",
         "answer": [{**good_field, "name": f"f{i}"} for i in range(33)]},
    ):
        assert facts_from_wire(bad) is None, bad
    assert facts_from_wire({"runId": "r1", "nodeId": "n2",
                            "answer": [{**good_field, "name": f"f{i}"} for i in range(32)]})


async def test_the_current_step_lives_in_a_context_var():
    assert current_step() is None
    facts = StepFacts("r1", "n2")
    token = WORKFLOW_STEP.set(facts)
    try:
        assert current_step() is facts
        seen: list[StepFacts | None] = []

        async def ordinary_turn() -> None:
            WORKFLOW_STEP.set(None)
            seen.append(current_step())

        await asyncio.create_task(ordinary_turn())
        assert seen == [None]
        assert current_step() is facts
    finally:
        WORKFLOW_STEP.reset(token)
    assert current_step() is None


# ── runners ─────────────────────────────────────────────────────────


def test_runner_exceptions_and_context():
    failed = StepFailed("no sign of life", retryable=True)
    assert (failed.reason, failed.retryable, str(failed)) == ("no sign of life", True,
                                                              "no sign of life")
    assert StepFailed("x").retryable is False
    wait = Wait("w1", "r1", "n2", "ask", "?", [], 1.0)
    assert StepWaiting(wait).wait is wait

    graph = mail_graph()
    run = Run("r1", "w1", 1, graph, {"kind": "manual"}, "live", "running", 1.0)
    tied: list[dict[str, Any]] = []

    async def tie(value: dict[str, Any]) -> None:
        tied.append(value)

    ctx = StepContext(run=run, node=graph.node("n2"), attempt=1, inputs={},
                      session_key=session_key("r1", "n2"), idempotency_key="wf-r1-n2-1",
                      trial=False, tie=tie)
    asyncio.run(ctx.tie({"profile": "mira"}))
    assert tied == [{"profile": "mira"}]


def test_a_runner_class_satisfies_the_protocol():
    class Fake:
        async def run(self, ctx: StepContext) -> StepOutput:
            return StepOutput()

        async def stop(self, step: Step) -> None:
            return None

        async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
            return None

    assert isinstance(Fake(), StepRunner)
    assert not isinstance(object(), StepRunner)


# ── the switch ──────────────────────────────────────────────────────


def test_enabled_reads_the_config():
    assert enabled(Config()) is False
    assert enabled(Config(workflows=WorkflowsConfig(enabled=True))) is True
    assert enabled(None) is False
    assert enabled(SimpleNamespace()) is False
    assert enabled(SimpleNamespace(workflows=SimpleNamespace(enabled="yes"))) is False

    class Broken:
        @property
        def workflows(self) -> Any:
            raise RuntimeError("boom")

    assert enabled(Broken()) is False


def test_the_switch_loads_and_saves_with_the_config_file(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"workflows": {"enabled": True}}))
    config = load_config(path)
    assert config.workflows.enabled is True
    config.workflows.enabled = False
    save_config(config, path)
    assert json.loads(path.read_text())["workflows"] == {"enabled": False}
    assert load_config(path).workflows.enabled is False
