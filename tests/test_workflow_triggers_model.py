"""Starts from an event: the config, the values it gives, the view and the save checks."""

from __future__ import annotations

import json
from typing import Any

import pytest

from flowly.workflows.edit import apply_ops
from flowly.workflows.models import (
    EVENT_KINDS,
    GITHUB_EVENTS,
    MESSAGE_CHANNELS,
    AnswerField,
    Graph,
    GraphError,
    Node,
    Workflow,
    answer_fields,
    event_fields,
    event_of,
    parse_graph,
    workflow_view,
)
from flowly.workflows.validate import (
    ERROR_CODES,
    WARNING_CODES,
    CheckEnv,
    Problem,
    can_turn_on,
    check,
    problems_json,
)

MESSAGE = {"kind": "message", "profile": "mira", "channel": "telegram"}
FROM_ME = {**MESSAGE, "from": "42"}  # with no one named, a check warns that anyone starts it
EMAIL = {"kind": "email"}
GITHUB = {"kind": "github", "repo": "nocetic/flowly", "on": ["issue_opened"]}
WEBHOOK = {"kind": "webhook", "fields": [{"name": "order", "type": "number"},
                                         {"name": "note", "type": "text", "optional": True}]}
EVENTS = {"message": MESSAGE, "email": EMAIL, "github": GITHUB, "webhook": WEBHOOK}


def node(id: str, ref: str, kind: str, name: str = "", /, **config: Any) -> dict[str, Any]:
    return {"id": id, "ref": ref, "kind": kind, "name": name, "config": config}


def edge(source: str, target: str, port: str = "out") -> dict[str, Any]:
    return {"id": f"e_{source}_{port}_{target}", "from": source, "port": port, "to": target}


def graph(nodes: list[dict[str, Any]], edges: list[dict[str, Any]] | None = None) -> Graph:
    return parse_graph({"formatVersion": 1, "nodes": nodes, "edges": edges or [], "marks": []})


def when(**config: Any) -> Node:
    return Node(id="w", ref="start", kind="when", name="", config=config)


def agent(id: str, ref: str, task: str = "Summarize it.") -> dict[str, Any]:
    return node(id, ref, "agent", profile="mira", task=task)


def code(id: str, ref: str, permission: Any = "auto") -> dict[str, Any]:
    return node(id, ref, "code", profile="mira", engine="claude_code", folder="/w",
                task="Fix it.", permission=permission)


def env(**changes: Any) -> CheckEnv:
    given: dict[str, Any] = {
        "profiles": frozenset({"mira"}),
        "code_ready": lambda profile: "",
        "folder_allowed": lambda profile, folder: "",
        "channel_connected": lambda profile, channel: True,
        "scan": lambda text: "",
    }
    return CheckEnv(**{**given, **changes})


def found(problems: list[Problem]) -> list[tuple[str, str, str]]:
    return [(p.level, p.node_id, p.code) for p in problems]


# ── the config ──────────────────────────────────────────────────────


def test_the_names_the_apps_read():
    assert EVENT_KINDS == ("message", "email", "webhook", "github")
    assert GITHUB_EVENTS == ("issue_opened", "issue_closed", "comment", "pr_opened", "pr_merged",
                             "pr_closed", "run_failed")
    assert MESSAGE_CHANNELS == ("telegram", "whatsapp", "imessage", "discord", "slack")


@pytest.mark.parametrize("node_", [
    when(), when(event=None), when(schedule={"kind": "every", "everyMs": 60_000}),
    when(schedule={"kind": "lunar"}, event=None),
    Node(id="a", ref="a", kind="agent", name="", config={"event": EMAIL}),
])
def test_a_step_without_an_event_has_none(node_):
    assert event_of(node_) is None
    assert event_fields(node_) == () and answer_fields(node_) == ()


@pytest.mark.parametrize(("given", "cleaned"), [
    (MESSAGE, MESSAGE),
    ({**MESSAGE, "channel": " Telegram ", "profile": " mira ", "from": " Ada ", "chat": "",
      "contains": None, "where": "group"},
     {**MESSAGE, "from": "Ada", "where": "group"}),
    ({**EMAIL, "from": "  ", "subject": " Invoice ", "files": True},
     {"kind": "email", "subject": "Invoice", "files": True}),
    ({**EMAIL, "files": False}, {"kind": "email"}),
    ({**MESSAGE, "answers": True}, {**MESSAGE, "answers": True}),
    ({**MESSAGE, "answers": False}, MESSAGE),
    ({**GITHUB, "on": ["comment", "pr_opened", "comment"], "label": " bug ", "bots": False},
     {**GITHUB, "on": ["comment", "pr_opened"], "label": "bug"}),
    ({**GITHUB, "repo": " o_corp/a.b-c_d ", "bots": True}, {**GITHUB, "repo": "o_corp/a.b-c_d", "bots": True}),
    ({"kind": "webhook"}, {"kind": "webhook"}),
    ({"kind": "webhook", "fields": []}, {"kind": "webhook"}),
    (WEBHOOK, {"kind": "webhook", "fields": [
        {"name": "order", "type": "number", "optional": False, "options": []},
        {"name": "note", "type": "text", "optional": True, "options": []}]}),
])
def test_an_event_is_cleaned(given, cleaned):
    before = json.dumps(given)
    start = when(event=given)
    event = event_of(start)
    assert event == cleaned
    # Cleaning what is clean changes nothing, and nothing is shared with the step.
    assert event_of(when(event=event)) == event
    for value in event.values():
        if isinstance(value, list):
            value.clear()
    assert json.dumps(given) == before


@pytest.mark.parametrize(("event", "says"), [
    ("email", "object"),
    ([], "object"),
    ({}, "Choose what starts"),
    ({"kind": ["email"]}, "Update Flowly"),
    ({"kind": "fax"}, '"fax"'),
    ({"kind": "message", "channel": "telegram"}, "agent"),
    ({"kind": "message", "profile": "mira"}, "channel"),
    ({**MESSAGE, "channel": "email"}, "telegram"),
    ({**MESSAGE, "where": "everywhere"}, "where"),
    ({**MESSAGE, "from": 12}, '"from"'),
    ({**MESSAGE, "to": "x"}, "to"),
    ({**EMAIL, "files": "yes"}, '"files"'),
    ({**EMAIL, "repo": "a/b"}, "repo"),
    ({"kind": "github", "on": ["comment"]}, "owner/name"),
    ({"kind": "github", "repo": "nocetic/flowly"}, "at least one"),
    ({**GITHUB, "on": []}, "at least one"),
    ({**GITHUB, "on": "comment"}, "list"),
    ({**GITHUB, "on": ["comment", "star"]}, '"star"'),
    ({**GITHUB, "on": [["comment"]]}, "Choose from"),
    ({**GITHUB, "bots": 1}, '"bots"'),
    ({"kind": "webhook", "token": "s3cret"}, "token"),
    ({"kind": "webhook", "fields": {"a": "text"}}, "list"),
    ({"kind": "webhook", "fields": [{"name": "a b", "type": "text"}]}, '"a b"'),
    ({"kind": "webhook", "fields": [{"name": "a", "type": "choice"}]}, "options"),
    ({"kind": "webhook", "fields": [{"name": "a", "type": "text"}] * 2}, "twice"),
    ({"kind": "webhook", "fields": [{"name": f"f{i}", "type": "text"} for i in range(33)]}, "32"),
])
def test_an_event_that_cannot_be_used_says_why(event, says):
    with pytest.raises(GraphError) as caught:
        event_of(when(event=event))
    assert caught.value.code == "TRIGGER_INVALID"
    assert says in caught.value.message
    assert "s3cret" not in caught.value.message


@pytest.mark.parametrize("repo", [
    "flowly", "a/b/c", "https://github.com/a/b", "a/..", "a/.", "../b", "a/b?x=1", "a/b#c", "a b/c",
    "-a/b", "a/b\nc", "/b", "a/", "a/%2e%2e", "ä/b",
])
def test_a_repository_is_only_ever_owner_and_name(repo):
    """It becomes part of the address GitHub is asked at."""
    with pytest.raises(GraphError, match="owner/name"):
        event_of(when(event={**GITHUB, "repo": repo}))


def test_a_message_repeats_only_a_short_piece_of_what_was_written():
    with pytest.raises(GraphError) as caught:
        event_of(when(event={"kind": "email", "x" * 5000: 1, "y\nz": 2}))
    assert len(caught.value.message) < 200 and "\n" not in caught.value.message


def test_a_schedule_and_an_event_together_are_refused():
    with pytest.raises(GraphError, match="not both"):
        event_of(when(event=EMAIL, schedule={"kind": "every", "everyMs": 60_000}))


# ── what it gives ───────────────────────────────────────────────────


@pytest.mark.parametrize(("kind", "names", "types"), [
    ("message", ["sender", "sender_id", "chat", "chat_id", "channel", "group"], {"group": "yes_no"}),
    ("email", ["from", "from_address", "subject", "date", "message_id", "thread_id", "has_files"],
     {"has_files": "yes_no"}),
    ("github", ["event", "repo", "number", "title", "author", "url", "labels", "branch"],
     {"number": "number", "labels": "list"}),
])
def test_what_each_kind_gives(kind, names, types):
    fields = event_fields(when(event=EVENTS[kind]))
    assert [f.name for f in fields] == names
    assert {f.name: f.type for f in fields} == {name: types.get(name, "text") for name in names}
    assert answer_fields(when(event=EVENTS[kind])) == fields


def test_a_webhook_gives_the_fields_it_declares():
    assert event_fields(when(event=WEBHOOK)) == (
        AnswerField("order", "number"), AnswerField("note", "text", optional=True))
    assert event_fields(when(event={"kind": "webhook"})) == ()


@pytest.mark.parametrize("event", [
    "email", {}, {"kind": "fax"}, {"kind": ["email"]}, {"kind": "webhook", "fields": "x"},
    {"kind": "webhook", "fields": [1, {"name": "a", "type": "choice"}]},
])
def test_the_fields_of_an_unusable_event_never_raise(event):
    assert event_fields(when(event=event)) == ()


# ── the view ────────────────────────────────────────────────────────


def triggers(nodes: list[dict[str, Any]], **given: Any) -> list[dict[str, Any]]:
    wf = Workflow("w1", "Mail", "on", graph(nodes), 1, 1.0, 1.0)
    return workflow_view(wf, places={}, problems=[], last_run=None, **given)["triggers"]


def test_an_event_start_is_shown_with_what_the_host_knows_of_it():
    nodes = [node("w1", "mail", "when", event=EMAIL), node("w2", "issue", "when", event=GITHUB),
             node("w3", "hand", "when", event=None)]
    assert triggers(nodes) == [
        {"nodeId": "w1", "kind": "email", "nextRunAt": None, "event": EMAIL,
         "lastEventAt": None, "waiting": 0, "problem": ""},
        {"nodeId": "w2", "kind": "github", "nextRunAt": None, "event": GITHUB,
         "lastEventAt": None, "waiting": 0, "problem": ""},
        {"nodeId": "w3", "kind": "manual", "nextRunAt": None},
    ]
    shown = triggers(
        nodes,
        next_runs={"w1": 5},
        trigger_facts={
            "w1": {"lastEventAt": 1_766_563_200_000, "waiting": 2, "problem": "Gmail did not answer."},
            "w2": {"lastEventAt": 1.5, "waiting": True, "problem": None},
            "w3": {"waiting": 3},
        },
    )
    assert shown[0] == {"nodeId": "w1", "kind": "email", "nextRunAt": None, "event": EMAIL,
                        "lastEventAt": 1_766_563_200_000, "waiting": 2, "problem": "Gmail did not answer."}
    assert (shown[1]["lastEventAt"], shown[1]["waiting"], shown[1]["problem"]) == (None, 0, "")
    assert shown[2] == {"nodeId": "w3", "kind": "manual", "nextRunAt": None}


def test_a_start_still_being_set_up_is_shown_as_its_kind():
    half = {"kind": "github", "repo": ""}
    nodes = [node("w1", "a", "when", event=half),
             node("w2", "b", "when", event={"kind": "fax"}),
             node("w3", "c", "when", event=EMAIL, schedule={"kind": "every", "everyMs": 60_000})]
    shown = triggers(nodes)
    assert [(t["nodeId"], t["kind"], t["event"]) for t in shown] == [
        ("w1", "github", half), ("w3", "email", EMAIL)]
    shown[0]["event"]["repo"] = "changed"
    assert half["repo"] == ""


# ── the save checks ─────────────────────────────────────────────────


def test_the_codes_and_their_levels():
    assert "TRIGGER_INVALID" in ERROR_CODES
    for name in ("TRIGGER_VALUE_MAY_BE_MISSING", "EVENT_REACHES_CODE", "EMAIL_NOT_CONNECTED",
                 "GITHUB_NOT_CONNECTED"):
        assert name in WARNING_CODES
    assert not set(ERROR_CODES) & set(WARNING_CODES)


@pytest.mark.parametrize("kind", EVENT_KINDS)
def test_a_flow_started_by_an_event_can_turn_on(kind):
    field = {"message": "sender_id", "email": "subject", "github": "title", "webhook": "order"}[kind]
    flow = graph(
        [node("w", "start", "when", event=FROM_ME if kind == "message" else EVENTS[kind]),
         agent("a", "read", "Read {{start}} and {{start." + field + "}}.")],
        [edge("w", "a")],
    )
    assert check(flow, env()) == []


def test_an_unusable_event_is_an_error_on_its_step_alone():
    flow = graph(
        [node("w", "start", "when", "New issue", event={"kind": "github"}),
         agent("a", "read", "Read {{start.title}}.")],
        [edge("w", "a")],
    )
    problems = check(flow, env())
    assert found(problems) == [("error", "w", "TRIGGER_INVALID")]
    assert '"New issue"' in problems[0].message and "owner/name" in problems[0].message
    assert not can_turn_on(problems)


def test_both_a_schedule_and_an_event_is_one_problem():
    flow = graph([node("w", "start", "when", event=EMAIL, schedule={"kind": "lunar"})])
    assert found(check(flow, env())) == [("error", "w", "TRIGGER_INVALID")]


def test_a_field_the_event_does_not_give():
    flow = graph([node("w", "start", "when", event=EMAIL), agent("a", "read", "{{start.title}}")],
                 [edge("w", "a")])
    (problem,) = check(flow, env())
    assert (problem.level, problem.code) == ("error", "FIELD_UNKNOWN")
    assert "subject" in problem.message


def test_a_check_reads_a_field_of_the_event():
    def problems(field: str, value: Any) -> list[Problem]:
        return check(graph(
            [node("w", "start", "when", event=EMAIL),
             node("k", "files", "check", ref="start", field=field, **{"is": value})],
            [edge("w", "k")],
        ), env())

    assert problems("has_files", True) == []
    assert found(problems("has_files", "yes")) == [("error", "k", "CHECK_INVALID")]


def off(*_names: str) -> bool:
    return False


@pytest.mark.parametrize(("event", "closed", "code_"), [
    (FROM_ME, "channel_connected", "CHANNEL_NOT_CONNECTED"),
    (EMAIL, "email_connected", "EMAIL_NOT_CONNECTED"),
    (GITHUB, "github_connected", "GITHUB_NOT_CONNECTED"),
])
def test_what_is_not_connected_yet_only_warns(event, closed, code_):
    flow = graph([node("w", "start", "when", event=event)])
    problems = check(flow, env(**{closed: off}))
    assert found(problems) == [("warning", "w", code_)]
    assert can_turn_on(problems)
    others = {"channel_connected", "email_connected", "github_connected"} - {closed}
    assert check(flow, env(**dict.fromkeys(others, off))) == []


def test_a_message_start_asks_for_its_own_agents_channel():
    asked: list[tuple[str, str]] = []

    def connected(profile: str, channel: str) -> bool:
        asked.append((profile, channel))
        return True

    assert check(graph([node("w", "start", "when", event=FROM_ME)]), env(channel_connected=connected)) == []
    assert asked == [("mira", "telegram")]


def test_a_message_start_of_an_agent_that_is_gone():
    problems = check(graph([node("w", "start", "when", event={**FROM_ME, "profile": "gone"})]),
                     env(channel_connected=off))
    assert found(problems) == [("error", "w", "AGENT_MISSING")]
    assert '"gone"' in problems[0].message


# ── a value only one start gives ────────────────────────────────────


def two_starts(second: dict[str, Any], task: str, *, joined: bool = True) -> Graph:
    """Two starts; ``middle`` runs after both, ``last`` after ``middle``."""
    edges = [edge("w1", "m"), edge("m", "n")] + ([edge("w2", "m")] if joined else [])
    return graph(
        [node("w1", "mail", "when", event=EMAIL), node("w2", "other", "when", **second),
         agent("m", "middle"), agent("n", "last", task)],
        edges,
    )


@pytest.mark.parametrize("second", [{}, {"event": GITHUB}, {"schedule": {"kind": "every", "everyMs": 60_000}}])
@pytest.mark.parametrize("written", ["{{mail}}", "{{mail.subject}}"])
def test_a_value_only_one_start_gives_warns(second, written):
    problems = check(two_starts(second, f"Read {written} twice: {written}."), env())
    assert found(problems) == [("warning", "n", "TRIGGER_VALUE_MAY_BE_MISSING")]
    assert written in problems[0].message and '"mail"' in problems[0].message
    assert can_turn_on(problems)


def test_the_warning_does_not_hide_a_wrong_field_or_a_wrong_value():
    assert found(check(two_starts({}, "{{mail.title}}"), env())) == [
        ("warning", "n", "TRIGGER_VALUE_MAY_BE_MISSING"), ("error", "n", "FIELD_UNKNOWN")]
    flow = two_starts({}, "x")
    by_field = apply_ops(flow, [
        {"op": "add", "id": "k", "ref": "k", "kind": "check",
         "config": {"ref": "mail", "field": "has_files", "is": "yes"}},
        {"op": "connect", "from": "m", "to": "k"},
    ], by="owner")
    assert found(check(by_field, env())) == [
        ("warning", "k", "TRIGGER_VALUE_MAY_BE_MISSING"), ("error", "k", "CHECK_INVALID")]


def test_a_start_that_does_not_lead_there_stays_an_error():
    problems = check(two_starts({"event": GITHUB}, "{{other.title}}", joined=False), env())
    assert found(problems) == [("error", "n", "REF_NOT_UPSTREAM")]


def test_a_start_by_hand_named_after_two_starts_stays_an_error():
    problems = check(two_starts({}, "{{other}}"), env())
    assert found(problems) == [("error", "n", "REF_NOT_UPSTREAM")]


# ── what came from outside reaches a code step ──────────────────────


@pytest.mark.parametrize("permission", ["auto", "ask"])
def test_a_code_step_after_an_event_is_warned_unless_it_asks(permission):
    flow = graph(
        [node("w", "mail", "when", "New mail", event=EMAIL), agent("a", "read"), code("c", "fix", permission)],
        [edge("w", "a"), edge("a", "c")],
    )
    problems = check(flow, env())
    if permission == "ask":
        assert problems == []
        return
    assert found(problems) == [("warning", "c", "EVENT_REACHES_CODE")]
    assert '"fix"' in problems[0].message and '"New mail"' in problems[0].message
    assert can_turn_on(problems)


def test_a_code_step_the_event_does_not_lead_to_is_not_warned():
    flow = graph(
        [node("w", "mail", "when", event=EMAIL), node("h", "hand", "when"), agent("a", "read"), code("c", "fix")],
        [edge("w", "a"), edge("h", "c")],
    )
    assert check(flow, env()) == []


def test_loops_and_long_flows_are_walked():
    count = 97
    steps = [agent(f"a{i}", f"a{i}") for i in range(count)]
    wires = [edge("w", "a0"), *(edge(f"a{i}", f"a{i + 1}") for i in range(count - 1)),
             edge(f"a{count - 1}", "c")]
    nodes = [node("w", "mail", "when", event=EMAIL), node("h", "hand", "when"), *steps, code("c", "fix")]
    assert found(check(graph(nodes, wires), env())) == [("warning", "c", "EVENT_REACHES_CODE")]

    nodes[-2]["config"]["task"] = "{{mail.subject}}"
    looped = check(graph(nodes, [*wires, edge("h", "a0"), edge("c", "a3"), edge("a5", "w")]), env())
    assert {p.code for p in looped} == {"CYCLE", "TRIGGER_HAS_INPUT", "TRIGGER_VALUE_MAY_BE_MISSING",
                                        "EVENT_REACHES_CODE"}


# ── sending an e-mail ───────────────────────────────────────────────


@pytest.mark.parametrize("target", [
    {"kind": "email", "to": "ada@example.com", "subject": "Hello"},
    {"kind": "channel", "channel": "email", "profile": "gone", "to": "ada@example.com"},
])
def test_a_send_step_to_an_address_needs_gmail_and_no_channel(target):
    """The channel form is what older flows hold; it names an agent that plays no part."""
    flow = graph([node("w", "start", "when"), node("s", "tell", "send", target=target, text="Hi")],
                 [edge("w", "s")])
    assert check(flow, env(channel_connected=off)) == []
    problems = check(flow, env(email_connected=off))
    assert found(problems) == [("warning", "s", "EMAIL_NOT_CONNECTED")]
    assert '"tell"' in problems[0].message and can_turn_on(problems)


def test_the_subject_of_an_email_is_read_for_references():
    def problems(subject: str) -> list[Problem]:
        return check(graph(
            [node("w", "mail", "when", event=EMAIL),
             node("s", "tell", "send", target={"kind": "email", "to": "ada@example.com", "subject": subject},
                  text="{{mail}}")],
            [edge("w", "s")],
        ), env())

    assert [p for p in problems("Re: {{mail.subject}}") if p.level == "error"] == []
    assert "REF_UNKNOWN" in {p.code for p in problems("Re: {{gone}}")}
    assert "FIELD_UNKNOWN" in {p.code for p in problems("Re: {{mail.title}}")}


# ── editing ─────────────────────────────────────────────────────────


def test_a_start_changes_between_a_schedule_and_an_event_in_one_edit():
    flow = graph([node("w", "start", "when", schedule={"kind": "every", "everyMs": 60_000})])
    by_event = apply_ops(flow, [
        {"op": "update", "step": "w", "config": {"schedule": None, "event": EMAIL}}], by="owner")
    assert event_of(by_event.nodes[0]) == EMAIL and check(by_event, env()) == []
    by_hand = apply_ops(by_event, [{"op": "update", "step": "w", "config": {"event": None}}], by="owner")
    assert by_hand.nodes[0].config == {}


# ── a flow from before events ───────────────────────────────────────


OLD_NODES = [
    node("w1", "daily", "when", "Every morning",
         schedule={"kind": "cron", "expr": "0 9 * * *", "tz": "Europe/Istanbul"}),
    node("w2", "by_hand", "when"),
    node("w3", "tick", "when", schedule={"kind": "every", "everyMs": 60000}),
    node("w4", "once", "when", schedule={"kind": "at", "at": "2026-12-24T09:00:00+03:00"}),
    node("w5", "moon", "when", schedule={"kind": "lunar"}),
    node("w6", "nothing", "when", schedule=None),
    node("n1", "read", "agent", profile="mira", task="Read {{by_hand}} and {{daily.subject}}.",
         answer=[{"name": "count", "type": "number", "optional": True}]),
    node("n2", "fix", "code", profile="mira", engine="claude_code", folder="/w", task="Fix {{read}}",
         permission="auto"),
    node("n3", "look", "code", profile="mira", engine="codex", folder="/w", task="Look at {{read.mood}}",
         permission="ask"),
    node("n4", "tell", "send", target={"kind": "channel", "profile": "mira", "channel": "slack", "to": "C1"},
         text="{{read.count}} {{nobody}}"),
    node("n5", "alone", "send", target={"kind": "devices"}),
]
OLD_EDGES = [edge("w1", "n1"), edge("w2", "n1"), edge("w3", "n1"), edge("w4", "n1"), edge("n1", "n2"),
             edge("n2", "n3"), edge("n1", "n4")]

# Written by the checks and the view as they were before starts from events.
OLD_PROBLEMS = [
    {"level": "error", "nodeId": "w5", "code": "SCHEDULE_INVALID",
     "message": (
         'The trigger "moon" cannot be scheduled: its schedule kind must be cron, every or at.'
     )},
    {"level": "error", "nodeId": "n1", "code": "REF_NOT_UPSTREAM",
     "message": (
         'Step "read" uses "{{by_hand}}", but step "by_hand" does not run before it on every path.'
         ' Use a step that always comes before it, or move this step after that one.'
     )},
    {"level": "error", "nodeId": "n1", "code": "REF_NOT_UPSTREAM",
     "message": (
         'Step "read" uses "{{daily.subject}}", but step "Every morning" does not run before it on'
         ' every path. Use a step that always comes before it, or move this step after that one.'
     )},
    {"level": "warning", "nodeId": "n3", "code": "CODE_ASKS",
     "message": (
         'Step "look" waits for your approval while it codes, and this flow runs on a schedule '
         'when nobody may be watching. Set its permission to auto, or run the flow by hand.'
     )},
    {"level": "error", "nodeId": "n3", "code": "FIELD_UNKNOWN",
     "message": (
         'Step "look" uses "{{read.mood}}", but step "read" returns no field "mood". Its fields '
         'are: count.'
     )},
    {"level": "warning", "nodeId": "n4", "code": "CHANNEL_NOT_CONNECTED",
     "message": (
         'Step "tell" sends through slack, which agent "mira" has not connected. Connect it before'
         ' the flow runs.'
     )},
    {"level": "error", "nodeId": "n4", "code": "REF_UNKNOWN",
     "message": (
         'Step "tell" uses "{{nobody}}", but no step in this flow is called "nobody". Use the name'
         ' of a step that comes before it.'
     )},
    {"level": "warning", "nodeId": "n5", "code": "UNREACHABLE",
     "message": (
         'Step "alone" never runs: no trigger leads to it. Connect it or remove it.'
     )},
]
OLD_VIEW = (
    '{"id": "w", "name": "Mail", "state": "draft", "revision": 4, "nodes": [{"id": "w1", "ref": "dail'
    'y", "kind": "when", "name": "Every morning", "config": {"schedule": {"kind": "cron", "expr": "0 '
    '9 * * *", "tz": "Europe/Istanbul"}}, "col": 0, "row": 0}, {"id": "w2", "ref": "by_hand", "kind":'
    ' "when", "name": "", "config": {}, "col": 0, "row": 0}, {"id": "w3", "ref": "tick", "kind": "whe'
    'n", "name": "", "config": {"schedule": {"kind": "every", "everyMs": 60000}}, "col": 0, "row": 0}'
    ', {"id": "w4", "ref": "once", "kind": "when", "name": "", "config": {"schedule": {"kind": "at", '
    '"at": "2026-12-24T09:00:00+03:00"}}, "col": 0, "row": 0}, {"id": "w5", "ref": "moon", "kind": "w'
    'hen", "name": "", "config": {"schedule": {"kind": "lunar"}}, "col": 0, "row": 0}, {"id": "w6", "'
    'ref": "nothing", "kind": "when", "name": "", "config": {"schedule": null}, "col": 0, "row": 0}, '
    '{"id": "n1", "ref": "read", "kind": "agent", "name": "", "config": {"profile": "mira", "task": "'
    'Read {{by_hand}} and {{daily.subject}}.", "answer": [{"name": "count", "type": "number", "option'
    'al": true}]}, "col": 0, "row": 0}, {"id": "n2", "ref": "fix", "kind": "code", "name": "", "confi'
    'g": {"profile": "mira", "engine": "claude_code", "folder": "/w", "task": "Fix {{read}}", "permis'
    'sion": "auto"}, "col": 0, "row": 0}, {"id": "n3", "ref": "look", "kind": "code", "name": "", "co'
    'nfig": {"profile": "mira", "engine": "codex", "folder": "/w", "task": "Look at {{read.mood}}", "'
    'permission": "ask"}, "col": 0, "row": 0}, {"id": "n4", "ref": "tell", "kind": "send", "name": ""'
    ', "config": {"target": {"kind": "channel", "profile": "mira", "channel": "slack", "to": "C1"}, "'
    'text": "{{read.count}} {{nobody}}"}, "col": 0, "row": 0}, {"id": "n5", "ref": "alone", "kind": "'
    'send", "name": "", "config": {"target": {"kind": "devices"}}, "col": 0, "row": 0}], "edges": [{"'
    'id": "e_w1_out_n1", "from": "w1", "port": "out", "to": "n1"}, {"id": "e_w2_out_n1", "from": "w2"'
    ', "port": "out", "to": "n1"}, {"id": "e_w3_out_n1", "from": "w3", "port": "out", "to": "n1"}, {"'
    'id": "e_w4_out_n1", "from": "w4", "port": "out", "to": "n1"}, {"id": "e_n1_out_n2", "from": "n1"'
    ', "port": "out", "to": "n2"}, {"id": "e_n2_out_n3", "from": "n2", "port": "out", "to": "n3"}, {"'
    'id": "e_n1_out_n4", "from": "n1", "port": "out", "to": "n4"}], "marks": [], "triggers": [{"nodeI'
    'd": "w1", "kind": "cron", "expr": "0 9 * * *", "tz": "Europe/Istanbul", "nextRunAt": 17665632000'
    '00}, {"nodeId": "w2", "kind": "manual", "nextRunAt": null}, {"nodeId": "w3", "kind": "every", "e'
    'veryMs": 60000, "nextRunAt": null}, {"nodeId": "w4", "kind": "at", "at": "2026-12-24T09:00:00+03'
    ':00", "nextRunAt": null}, {"nodeId": "w6", "kind": "manual", "nextRunAt": null}], "problems": []'
    ', "lastRun": null, "liveRun": null}'
)


def test_a_flow_without_events_reads_exactly_as_before(monkeypatch):
    # The day the text below was written: its one-time start was still to come.
    monkeypatch.setattr("flowly.workflows.validate.time.time", lambda: 1_798_000_000.0)
    flow = graph(OLD_NODES, OLD_EDGES)
    # The constructor as older callers write it: nothing said of Gmail or GitHub.
    old_env = CheckEnv(
        profiles=frozenset({"mira"}),
        code_ready=lambda profile: "",
        folder_allowed=lambda profile, folder: "",
        channel_connected=lambda profile, channel: False,
        scan=lambda text: "",
    )
    problems = problems_json(check(flow, old_env))
    assert json.dumps(problems, ensure_ascii=False) == json.dumps(OLD_PROBLEMS, ensure_ascii=False)
    view = workflow_view(
        Workflow("w", "Mail", "draft", flow, 4, 1.0, 2.0), places={}, problems=[], last_run=None,
        next_runs={"w1": 1766563200000, "w2": 5},
    )
    assert json.dumps(view, ensure_ascii=False) == OLD_VIEW
