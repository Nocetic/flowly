"""An e-mail to whoever started the flow: the address a form or a mail brought.

Only what started the flow may say who gets the mail, only as a whole value
that is an address, and the owner still sees it and says yes.
"""

from __future__ import annotations

from typing import Any

import pytest

from flowly.workflows.models import Node, Run, StepOutput, address_fields, parse_graph
from flowly.workflows.runners.base import StepContext, StepFailed, StepWaiting
from flowly.workflows.runners.send import SendRunner, send_target
from flowly.workflows.service import WorkflowService
from tests.test_workflow_validate import (  # noqa: F401
    agent,
    check,
    edge,
    env,
    graph,
    node,
    only,
    start,
)

FORM = {"kind": "webhook", "fields": [{"name": "eposta", "type": "text"}, {"name": "mesaj", "type": "text"}, {"name": "adet", "type": "number"}]}
MAIL = {"kind": "email"}


def _send(to: str, id: str = "n2") -> dict[str, Any]:
    return node(id, "reply", "send", target={"kind": "email", "to": to}, text="Thank you.")


# ── what may be written ─────────────────────────────────────────────────────


@pytest.mark.parametrize("event, to", [
    (FORM, "{{start.eposta}}"), (FORM, "{{ start.eposta }}"), (MAIL, "{{start.from_address}}"),
])
def test_the_starts_address_is_taken(env, event, to):  # noqa: F811
    problems = check(graph([start(event=event), _send(to)], [edge("w", "n2")]), env)
    assert [p for p in problems if p.level == "error"] == []
    assert send_target({"kind": "email", "to": to})["to"] == to.strip()


@pytest.mark.parametrize("to", [
    "{{start.eposta}}, ada@example.com", "x{{start.eposta}}", "{{start.eposta}}@example.com", "{{start.eposta}}{{start.mesaj}}",
    "{{start}}", "{{Start.eposta}}", "{start.eposta}", "{{start.eposta}}\nBcc: ada@example.com",
])
def test_nothing_may_stand_beside_it(env, to):  # noqa: F811
    with pytest.raises(StepFailed):
        send_target({"kind": "email", "to": to})
    bad = only(check(graph([start(event=FORM), _send(to)], [edge("w", "n2")]), env), "SEND_TARGET_INVALID")
    assert [p.level for p in bad] == ["error"]


def test_what_an_agent_writes_never_says_who_gets_the_mail(env):  # noqa: F811
    write = agent("n1", "write", answer=[{"name": "who", "type": "text"}])
    flow = graph([start(event=FORM), write, _send("{{write.who}}")], [edge("w", "n1"), edge("n1", "n2")])
    bad = only(check(flow, env), "SEND_TARGET_INVALID")
    assert [(p.level, p.node_id) for p in bad] == [("error", "n2")] and "started the flow" in bad[0].message


@pytest.mark.parametrize("event, field", [
    (MAIL, "from"), (MAIL, "subject"), (FORM, "adet"), ({"kind": "message", "profile": "mira", "channel": "telegram"}, "sender"),
    ({"kind": "github", "repo": "a/b", "on": ["issue_opened"]}, "author"),
])
def test_a_value_that_is_no_address_is_refused(env, event, field):  # noqa: F811
    bad = check(graph([start(event=event), _send("{{start." + field + "}}")], [edge("w", "n2")]), env)
    assert [p.code for p in bad if p.level == "error"] == ["SEND_TARGET_INVALID"]


def test_a_field_or_a_step_that_is_not_there_is_said_once(env):  # noqa: F811
    for to, code in (("{{start.nope}}", "FIELD_UNKNOWN"), ("{{nobody.eposta}}", "REF_UNKNOWN")):
        bad = check(graph([start(event=FORM), _send(to)], [edge("w", "n2")]), env)
        assert [p.code for p in bad if p.level == "error"] == [code]


def test_beside_another_start_the_owner_is_warned(env):  # noqa: F811
    flow = graph([start(event=FORM), start("w2", "daily", schedule={"kind": "cron", "expr": "0 9 * * *"}), _send("{{start.eposta}}")],
                 [edge("w", "n2"), edge("w2", "n2")])
    assert [p.level for p in only(check(flow, env), "TRIGGER_VALUE_MAY_BE_MISSING")] == ["warning"]


def test_which_values_are_addresses():
    def when(event: Any) -> Node:
        return parse_graph({"formatVersion": 1, "nodes": [start(event=event) if event else start()], "edges": [], "marks": []}).nodes[0]
    assert address_fields(when(FORM)) == ("eposta", "mesaj") and address_fields(when(MAIL)) == ("from_address",)
    assert address_fields(when(None)) == () and address_fields(when({"kind": "github", "repo": "a/b", "on": ["comment"]})) == ()


def test_the_host_says_it_can():
    assert WorkflowService.capabilities()["sendEmailToStart"] is True


# ── what is sent ────────────────────────────────────────────────────────────


async def _run(to: str, value: Any, *, trial: bool = False, source: str = "when") -> tuple[Any, list[Any]]:
    flow = graph([node("w", "start", source, event=FORM), _send(to)], [edge("w", "n2")])
    delivered: list[Any] = []

    async def deliver(target, text, files):
        delivered.append(target)
        return {"delivered": True, "where": target["to"]}

    async def tie(_value: dict[str, Any]) -> None:
        return None

    ctx = StepContext(
        run=Run(id="r1", workflow_id="w1", revision=1, graph=flow, trigger={}, mode="trial" if trial else "live", status="running", started_at=1.0),
        node=flow.node("n2"), attempt=1, inputs={"start": StepOutput(text="", fields={} if value is None else {"eposta": value})},
        session_key="desktop:profile-flow:r1:n2", idempotency_key="k", trial=trial, tie=tie,
    )
    try:
        return await SendRunner(deliver, new_id=lambda: "wait1", now=lambda: 1.0).run(ctx), delivered
    except StepWaiting as waiting:
        return waiting.wait, delivered


async def test_the_owner_is_asked_about_the_real_address_and_nothing_is_sent_yet():
    wait, delivered = await _run("{{start.eposta}}", " ada@example.com ")
    assert "To: ada@example.com" in wait.question.splitlines() and delivered == []
    assert wait.ref["email"]["target"]["to"] == "ada@example.com"


@pytest.mark.parametrize("value", [
    None, "", "ada", "ada@example.com, eve@example.com", "ada@example.com\nBcc: eve@example.com", "Ada <ada@example.com>", "{{start.mesaj}}",
])
async def test_a_value_that_is_not_one_address_sends_nothing(value):
    with pytest.raises(StepFailed) as failed:
        await _run("{{start.eposta}}", value)
    assert '"eposta"' in failed.value.reason and "\n" not in failed.value.reason


async def test_a_flow_that_was_never_checked_still_takes_it_only_from_a_start():
    with pytest.raises(StepFailed):
        await _run("{{start.eposta}}", "ada@example.com", source="agent")


async def test_a_trial_says_where_it_would_have_gone():
    output, delivered = await _run("{{start.eposta}}", "ada@example.com", trial=True)
    assert output.detail["target"]["to"] == "ada@example.com" and delivered == []
