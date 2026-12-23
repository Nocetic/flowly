"""A step's reply is what the steps after it get; one of them may send it.

Live, 2026-12-23: a flow that a Telegram message starts sums up the day and
sends the summary. The agent was never told that a later step sends its reply,
sent it itself with ``message``, and the owner read it twice.
"""

from __future__ import annotations

import pytest

from flowly.agent.tools.message import MessageTool
from flowly.workflows.models import Node
from flowly.workflows.prompts import step_prompt
from flowly.workflows.runners.agent import AgentRunner
from flowly.workflows.step_binding import WORKFLOW_STEP, StepFacts, facts_from_wire, facts_to_wire
from flowly.workflows.step_tools import sends_later
from tests.test_workflow_runner_agent import Ctx, FakeTurns, turn
from tests.test_workflow_step_cost import BY_FIELD, SAYS, _graph

NODE = Node(id="n1", ref="sum", kind="agent", name="", config={"profile": "default", "task": "Sum up my day."})


def _prompt(**changes) -> str:
    return step_prompt(NODE, {}, trial=False, flow_name="Day", **changes)


def test_the_agent_is_told_that_a_later_step_sends_its_reply():
    said = _prompt(reply_to="send")
    assert "A later step sends" in said and "Do not send it yourself" in said


def test_a_reply_that_later_steps_use_is_the_result_alone():
    said = _prompt(reply_to="steps")
    assert "only the result" in said and "send" not in said.split("Sum up my day.")[1]


def test_the_last_step_is_told_nothing_of_the_kind():
    assert "later step" not in _prompt() and "only the result" not in _prompt()


@pytest.mark.parametrize("later, sends", [
    ([SAYS], True), ([BY_FIELD, SAYS], True), ([("agent", {"profile": "x", "task": "Go on."})], False), ([], False),
])
def test_whether_a_later_step_sends(later, sends):
    assert sends_later(*_graph(*later)) is sends


async def test_the_runner_says_it_in_the_prompt_and_in_the_facts(tmp_path):
    from dataclasses import replace

    graph, node = _graph(("send", {"target": {"kind": "devices"}, "text": "{{read}}"}))
    turns = FakeTurns(turn("Five.", {"total": 5}))
    ctx = Ctx(node).ctx
    ctx.run = replace(ctx.run, graph=graph)
    await AgentRunner(turns, spill_dir=tmp_path).run(ctx)
    assert "Do not send it yourself" in turns.runs[0]["message"] and turns.runs[0]["facts"].sends_later is True


# ── the message tool ────────────────────────────────────────────────────────


async def _send(facts: StepFacts | None, *calls: tuple[str, str]) -> tuple[list[str], list[tuple[str, str]]]:
    sent: list[tuple[str, str]] = []

    async def deliver(message) -> None:
        sent.append((message.chat_id, message.content))

    tool = MessageTool(send_callback=deliver, default_channel="telegram", default_chat_id="1")
    token = WORKFLOW_STEP.set(facts)
    try:
        return [await tool.execute(content=content, chat_id=to) for to, content in calls], sent
    finally:
        WORKFLOW_STEP.reset(token)


STEP = StepFacts(run_id="r1", node_id="n1", sends_later=True)


async def test_the_first_try_to_send_is_held_and_says_why():
    said, sent = await _send(STEP, ("1", "Your day."))
    assert sent == [] and said[0].startswith("Not sent") and "later step" in said[0]


async def test_asked_for_by_the_task_it_goes_on_the_second_try():
    said, sent = await _send(STEP, ("1", "I am starting."), ("1", "I am starting."))
    assert sent == [("1", "I am starting.")] and said[1].startswith("Message sent")


async def test_each_recipient_is_held_on_its_own():
    _said, sent = await _send(STEP, ("1", "Hi."), ("2", "Hi."))
    assert sent == []


@pytest.mark.parametrize("facts", [None, StepFacts(run_id="r1", node_id="n1")])
async def test_anywhere_else_it_sends_at_once(facts):
    _said, sent = await _send(facts, ("1", "Hi."))
    assert sent == [("1", "Hi.")]


def test_the_fact_travels():
    assert facts_from_wire(facts_to_wire(STEP)) == STEP
    old = facts_to_wire(STEP)
    del old["sendsLater"]
    assert facts_from_wire(old) == StepFacts(run_id="r1", node_id="n1")
    assert facts_from_wire({**facts_to_wire(STEP), "sendsLater": 1}) is None
