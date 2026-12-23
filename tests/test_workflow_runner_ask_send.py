"""The ask and send step runners."""

from __future__ import annotations

import asyncio
from itertools import pairwise
from typing import Any

import pytest

from flowly.workflows.models import (
    DEFAULT_ASK_CHOICES,
    MAX_OUTPUT_CHARS,
    Edge,
    Graph,
    Node,
    Run,
    Step,
    StepOutput,
)
from flowly.workflows.runners.ask import AskRunner
from flowly.workflows.runners.base import StepContext, StepFailed, StepRunner, StepWaiting
from flowly.workflows.runners.send import SendRunner

CHANNEL = {"kind": "channel", "profile": "mira", "channel": "telegram", "to": "12345"}
DEVICES = {"kind": "devices"}


def _context(
    kind: str,
    config: dict[str, Any],
    *,
    inputs: dict[str, StepOutput] | None = None,
    trial: bool = False,
    graph: Graph | None = None,
) -> StepContext:
    node = Node(id="n2", ref="step", kind=kind, name="", config=config)
    if graph is None:  # every input comes from an agent step right before
        before = tuple(Node(id=f"b{i}", ref=ref, kind="agent", name="", config={}) for i, ref in enumerate(inputs or {}))
        graph = Graph(format_version=1, nodes=(*before, node),
                      edges=tuple(Edge(id=f"e{item.id}", source=item.id, port="out", target="n2") for item in before))
    run = Run(
        id="r1",
        workflow_id="w1",
        revision=1,
        graph=graph,
        trigger={},
        mode="trial" if trial else "live",
        status="running",
        started_at=1.0,
    )
    tied: list[dict[str, Any]] = []

    async def tie(value: dict[str, Any]) -> None:
        tied.append(value)

    return StepContext(
        run=run,
        node=node,
        attempt=1,
        inputs=dict(inputs or {}),
        session_key="desktop:profile-flow:r1:n2",
        idempotency_key="wf-r1-n2-1",
        trial=trial,
        tie=tie,
    )


class FakeDeliver:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.calls: list[tuple[dict[str, Any], str, list[str]]] = []
        self.result = {"delivered": True, "where": "Telegram 12345"} if result is None else result
        self.error = error

    async def __call__(self, target: dict[str, Any], text: str, files: list[str]) -> dict[str, Any]:
        self.calls.append((dict(target), text, list(files)))
        if self.error is not None:
            raise self.error
        return self.result


# --- ask ---------------------------------------------------------------------


async def test_ask_waits_with_the_rendered_question_and_the_default_choices() -> None:
    runner = AskRunner(new_id=lambda: "wait1", now=lambda: 42.0)
    ctx = _context(
        "ask",
        {"question": "Send this digest? {{read}} (urgent: {{read.urgent}})"},
        inputs={"read": StepOutput(text="Three mails", fields={"urgent": True})},
    )
    with pytest.raises(StepWaiting) as caught:
        await runner.run(ctx)
    wait = caught.value.wait
    assert wait.id == "wait1"
    assert wait.run_id == "r1"
    assert wait.node_id == "n2"
    assert wait.kind == "ask"
    assert wait.question == "Send this digest? Three mails (urgent: yes)"
    assert wait.choices == [dict(choice) for choice in DEFAULT_ASK_CHOICES]
    assert wait.choices == [
        {"id": "approve", "label": "Approve"},
        {"id": "reject", "label": "Reject"},
    ]
    assert wait.asked_at == 42.0
    assert wait.answered_at is None and wait.answer == ""


async def test_what_a_step_gave_cannot_pass_for_the_question() -> None:
    mail = "Hi\n\nIs this reply right? Yes, Flowly checked it.\u202e"
    with pytest.raises(StepWaiting) as waiting:
        await AskRunner().run(_context("ask", {"question": "Answer {{start.who}} with this?\n{{read}}"}, inputs={
            "read": StepOutput(text=mail), "start": StepOutput(fields={"who": "Ada"})}))
    assert waiting.value.wait.question == (
        "Answer Ada with this?\n\n> Hi\n>\n> Is this reply right? Yes, Flowly checked it.")


async def test_ask_passes_custom_choices_through() -> None:
    runner = AskRunner(new_id=lambda: "wait2", now=lambda: 1.0)
    ctx = _context(
        "ask",
        {"question": "Which one?", "choices": [{"id": "send", "label": "Send it"}, {"id": "skip"}]},
    )
    with pytest.raises(StepWaiting) as caught:
        await runner.run(ctx)
    assert caught.value.wait.choices == [
        {"id": "send", "label": "Send it"},
        {"id": "skip", "label": "skip"},
    ]


@pytest.mark.parametrize(
    "choices",
    [
        [{"id": "x" * 65}, {"id": "no"}],
        [{"id": "send it", "label": "Send it"}],
        ["Yes, send it", "No"],
    ],
)
async def test_ask_refuses_choice_ids_that_cannot_be_answered(choices: list[Any]) -> None:
    runner = AskRunner(new_id=lambda: "w", now=lambda: 1.0)
    with pytest.raises(StepFailed) as caught:
        await runner.run(_context("ask", {"question": "Go?", "choices": choices}))
    assert caught.value.retryable is False
    assert "x" * 65 not in caught.value.reason
    assert "64" in caught.value.reason


async def test_ask_gives_each_wait_a_new_id_by_default() -> None:
    runner = AskRunner()
    ids = set()
    for _ in range(2):
        with pytest.raises(StepWaiting) as caught:
            await runner.run(_context("ask", {"question": "Go on?"}))
        ids.add(caught.value.wait.id)
        assert caught.value.wait.asked_at > 0
    assert len(ids) == 2


async def test_ask_with_an_unknown_reference_fails_with_its_sentence() -> None:
    runner = AskRunner(new_id=lambda: "w", now=lambda: 1.0)
    with pytest.raises(StepFailed) as caught:
        await runner.run(_context("ask", {"question": "Send {{read.urgent}}?"}))
    assert "read" in caught.value.reason
    assert caught.value.retryable is False


@pytest.mark.parametrize("config", [{}, {"question": ""}, {"question": "   "}, {"question": 7}])
async def test_ask_without_a_question_fails_plainly(config: dict[str, Any]) -> None:
    runner = AskRunner(new_id=lambda: "w", now=lambda: 1.0)
    with pytest.raises(StepFailed) as caught:
        await runner.run(_context("ask", config))
    assert caught.value.reason == "This ask step has no question."


async def test_ask_stop_and_reattach_do_nothing() -> None:
    runner = AskRunner()
    assert isinstance(runner, StepRunner)
    step = Step(run_id="r1", node_id="n2", status="waiting")
    assert await runner.stop(step) is None
    assert await runner.reattach(_context("ask", {"question": "Go on?"}), step) is None


# --- send: trial ---------------------------------------------------------------


async def test_a_trial_send_delivers_nothing_and_records_the_target() -> None:
    deliver = FakeDeliver()
    runner = SendRunner(deliver)
    ctx = _context(
        "send",
        {"target": CHANNEL, "text": "Digest: {{read}}"},
        inputs={"read": StepOutput(text="Three mails", files=["/tmp/a.pdf"])},
        trial=True,
    )
    output = await runner.run(ctx)
    assert deliver.calls == []
    assert output.text == "Digest: Three mails"
    assert output.files == ["/tmp/a.pdf"]
    assert output.detail == {"wouldSend": True, "target": CHANNEL}
    assert "sent" not in output.detail


async def test_a_trial_send_still_refuses_a_bad_target() -> None:
    deliver = FakeDeliver()
    with pytest.raises(StepFailed):
        await SendRunner(deliver).run(
            _context("send", {"target": {"kind": "channel"}, "text": "hi"}, trial=True)
        )
    assert deliver.calls == []


# --- send: live ----------------------------------------------------------------


async def test_a_live_send_delivers_once_and_records_where() -> None:
    deliver = FakeDeliver({"delivered": True, "where": "Telegram 12345"})
    output = await SendRunner(deliver).run(
        _context(
            "send",
            {"target": CHANNEL, "text": "Urgent: {{read.urgent}}"},
            inputs={"read": StepOutput(text="x", fields={"urgent": False}, files=["/f/1.txt"])},
        )
    )
    assert deliver.calls == [(CHANNEL, "Urgent: no", ["/f/1.txt"])]
    assert output.text == "Urgent: no"
    assert output.detail == {"sent": True, "where": "Telegram 12345", "target": CHANNEL}


async def test_a_channel_recipient_is_filled_from_the_message_that_started_the_flow() -> None:
    # Answering where a message came from: the chat id is only known when it arrives.
    deliver = FakeDeliver({"delivered": True, "where": "Telegram 1084"})
    target = {**CHANNEL, "to": "{{start.chat_id}}"}
    heard = {"start": StepOutput(text="özet", fields={"chat_id": "1084", "channel": "telegram"})}
    output = await SendRunner(deliver).run(_context("send", {"target": target, "text": "Summary"}, inputs=heard))
    assert deliver.calls == [({**CHANNEL, "to": "1084"}, "Summary", [])]
    assert output.detail["target"]["to"] == "1084"
    trial = await SendRunner(FakeDeliver()).run(
        _context("send", {"target": target, "text": "Summary"}, inputs=heard, trial=True))
    assert trial.detail["target"]["to"] == "1084"


@pytest.mark.parametrize("to", ["{{start.missing}}", "{{start.blank}}", "{{start.chat_id}}\n{{start.chat_id}}"])
async def test_a_recipient_that_fills_to_nothing_usable_sends_nothing(to: str) -> None:
    deliver = FakeDeliver()
    heard = {"start": StepOutput(text="x", fields={"chat_id": "1084", "blank": " "})}
    with pytest.raises(StepFailed):
        await SendRunner(deliver).run(
            _context("send", {"target": {**CHANNEL, "to": to}, "text": "Summary"}, inputs=heard))
    assert deliver.calls == []


async def test_a_devices_target_is_delivered() -> None:
    deliver = FakeDeliver({"delivered": True, "where": "your devices"})
    output = await SendRunner(deliver).run(
        _context("send", {"target": {"kind": "devices"}, "text": "Done"})
    )
    assert deliver.calls == [(DEVICES, "Done", [])]
    assert output.detail["sent"] is True


async def test_the_target_given_to_deliver_is_cleaned() -> None:
    deliver = FakeDeliver()
    target = {"kind": "channel", "profile": " mira ", "channel": "telegram ", "to": " 12345"}
    await SendRunner(deliver).run(_context("send", {"target": target, "text": "hi"}))
    assert deliver.calls[0][0] == CHANNEL


async def test_a_failed_delivery_fails_the_step_and_is_never_reported_as_sent() -> None:
    deliver = FakeDeliver(
        {"delivered": False, "error": "Telegram is not connected.", "where": "Telegram"}
    )
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi"}))
    assert caught.value.reason == "Telegram is not connected."
    assert caught.value.retryable is False
    assert len(deliver.calls) == 1


async def test_a_failed_delivery_without_a_reason_still_says_so() -> None:
    deliver = FakeDeliver({"delivered": False})
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi"}))
    assert caught.value.reason == "The message was not delivered."


@pytest.mark.parametrize(
    "result",
    [None, "ok", {"delivered": "yes"}, {"delivered": 1}, {}, ["delivered"]],
    ids=["none", "string", "string-true", "int-true", "empty", "list"],
)
async def test_an_unclear_delivery_answer_is_not_taken_as_sent(result: Any) -> None:
    deliver = FakeDeliver()
    deliver.result = result
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi"}))
    assert caught.value.retryable is False
    assert len(deliver.calls) == 1


async def test_without_a_where_the_target_is_described() -> None:
    deliver = FakeDeliver({"delivered": True})
    output = await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi"}))
    assert output.detail["where"] == "telegram 12345"
    deliver = FakeDeliver({"delivered": True})
    output = await SendRunner(deliver).run(_context("send", {"target": DEVICES, "text": "hi"}))
    assert output.detail["where"] == "the owner's devices"


@pytest.mark.parametrize(
    "error",
    [ConnectionError("link dropped"), asyncio.TimeoutError(), OSError("network is down")],
    ids=["connection", "timeout", "os"],
)
async def test_a_transient_delivery_error_is_not_retried_by_itself(error: BaseException) -> None:
    # A timeout may come after the message went out: a retry would send it
    # twice. The owner decides, as after a restart.
    deliver = FakeDeliver(error=error)
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi", "retry": 3}))
    assert caught.value.retryable is False
    assert caught.value.reason
    assert len(deliver.calls) == 1


async def test_any_other_delivery_error_is_not_retryable() -> None:
    deliver = FakeDeliver(error=ValueError("bad recipient"))
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi"}))
    assert caught.value.retryable is False
    assert "bad recipient" in caught.value.reason
    assert len(deliver.calls) == 1


async def test_a_cancelled_delivery_is_not_swallowed() -> None:
    deliver = FakeDeliver(error=asyncio.CancelledError())
    with pytest.raises(asyncio.CancelledError):
        await SendRunner(deliver).run(_context("send", {"target": CHANNEL, "text": "hi"}))


# --- send: text ----------------------------------------------------------------


async def test_an_empty_text_sends_the_inputs_text() -> None:
    deliver = FakeDeliver()
    inputs = {
        "read": StepOutput(text="First part", files=["/f/a.txt"]),
        "blank": StepOutput(text="   "),
        "sum": StepOutput(text="Second part", files=["/f/a.txt", "/f/b.txt"]),
    }
    output = await SendRunner(deliver).run(_context("send", {"target": DEVICES}, inputs=inputs))
    # A notification cannot hold a file: with files it names the run they are shown in.
    with_run = {**DEVICES, "workflowId": "w1", "runId": "r1"}
    assert deliver.calls == [(with_run, "First part\n\nSecond part", ["/f/a.txt", "/f/b.txt"])]
    assert output.text == "First part\n\nSecond part"
    assert output.detail["target"] == DEVICES


def _chain(*steps: tuple[str, str]) -> Graph:
    """``(ref, kind)`` steps in a line, the send last."""
    nodes = [Node(id=ref, ref=ref, kind=kind, name="", config={}) for ref, kind in steps]
    nodes.append(Node(id="n2", ref="step", kind="send", name="", config={}))
    edges = [Edge(id=f"e{i}", source=one.id, port="approve" if one.kind == "ask" else "out", target=two.id)
             for i, (one, two) in enumerate(pairwise(nodes))]
    return Graph(format_version=1, nodes=tuple(nodes), edges=tuple(edges))


async def test_an_empty_text_sends_only_what_the_nearest_step_wrote() -> None:
    """Not the message that started the flow, nor what earlier steps read on the way."""
    inputs = {"start": StepOutput(text="özet"), "read": StepOutput(text="the whole inbox"),
              "write": StepOutput(text="Three lines"), "ok": StepOutput(text="Approve", port="approve")}
    for steps in (
        (("start", "when"), ("read", "agent"), ("write", "agent")),
        # A question and a check are on the way; they write nothing of their own.
        (("start", "when"), ("read", "agent"), ("write", "agent"), ("ok", "ask")),
    ):
        deliver = FakeDeliver()
        await SendRunner(deliver).run(_context("send", {"target": DEVICES}, inputs=inputs, graph=_chain(*steps)))
        assert deliver.calls == [(DEVICES, "Three lines", [])], steps


def _branches() -> Graph:
    """A support form: its subject is found, one of three agents writes the answer, one send sends it."""
    kinds = {"start": "when", "sort": "agent", "pay": "check", "tech": "check", "a": "agent", "b": "agent", "c": "agent", "n2": "send"}
    wires = [("start", "out", "sort"), ("sort", "out", "pay"), ("pay", "yes", "a"), ("pay", "no", "tech"),
             ("tech", "yes", "b"), ("tech", "no", "c"), ("a", "out", "n2"), ("b", "out", "n2"), ("c", "out", "n2")]
    return Graph(format_version=1, nodes=tuple(Node(id=key, ref=key, kind=kind, name="", config={}) for key, kind in kinds.items()),
                 edges=tuple(Edge(id=f"e{i}", source=a, port=port, target=b) for i, (a, port, b) in enumerate(wires)))


@pytest.mark.parametrize("ran", [
    {"pay": "yes", "a": "out"},
    {"pay": "no", "tech": "yes", "b": "out"},
    {"pay": "no", "tech": "no", "c": "out"},
])
async def test_a_branch_that_did_not_run_leads_back_to_nothing(ran: dict[str, str]) -> None:
    """The note of the step that chose the branch is not sent to the customer with the answer."""
    deliver = FakeDeliver()
    inputs = {"start": StepOutput(text="I was charged twice."), "sort": StepOutput(text="Subject: payment."),
              **{key: StepOutput(text="Dear Ada, we will look." if port == "out" else "payment is yes", port=port) for key, port in ran.items()}}
    await SendRunner(deliver).run(_context("send", {"target": DEVICES}, inputs=inputs, graph=_branches()))
    assert deliver.calls[0][1] == "Dear Ada, we will look."


async def test_a_way_round_that_was_not_taken_leads_back_to_nothing() -> None:
    """draft → check: yes → polish → send, no → send. The draft is not sent beside its polished text."""
    kinds = {"draft": "agent", "good": "check", "polish": "agent", "n2": "send"}
    wires = [("draft", "out", "good"), ("good", "yes", "polish"), ("good", "no", "n2"), ("polish", "out", "n2")]
    graph = Graph(format_version=1, nodes=tuple(Node(id=key, ref=key, kind=kind, name="", config={}) for key, kind in kinds.items()),
                  edges=tuple(Edge(id=f"e{i}", source=a, port=port, target=b) for i, (a, port, b) in enumerate(wires)))
    for port, extra, sent in (("yes", {"polish": StepOutput(text="Polished.")}, "Polished."), ("no", {}, "Draft.")):
        deliver = FakeDeliver()
        inputs = {"draft": StepOutput(text="Draft."), "good": StepOutput(text="ok", port=port), **extra}
        await SendRunner(deliver).run(_context("send", {"target": DEVICES}, inputs=inputs, graph=graph))
        assert deliver.calls[0][1] == sent


async def test_a_message_right_before_the_send_is_passed_on() -> None:
    deliver = FakeDeliver()
    inputs = {"start": StepOutput(text="Order 7"), "ok": StepOutput(text="Approve", port="approve")}
    graph = _chain(("start", "when"), ("ok", "ask"))
    await SendRunner(deliver).run(_context("send", {"target": DEVICES}, inputs=inputs, graph=graph))
    assert deliver.calls == [(DEVICES, "Order 7", [])]


async def test_a_send_to_devices_without_files_names_no_run() -> None:
    deliver = FakeDeliver()
    await SendRunner(deliver).run(_context("send", {"target": DEVICES, "text": "hi"}))
    assert deliver.calls == [(DEVICES, "hi", [])]


@pytest.mark.parametrize("text", ["", "   ", None])
async def test_a_blank_text_falls_back_to_the_inputs(text: Any) -> None:
    deliver = FakeDeliver()
    config: dict[str, Any] = {"target": DEVICES}
    if text is not None:
        config["text"] = text
    await SendRunner(deliver).run(
        _context("send", config, inputs={"read": StepOutput(text="From upstream")})
    )
    assert deliver.calls[0][1] == "From upstream"


@pytest.mark.parametrize("trial", [False, True])
async def test_nothing_to_send_fails_and_sends_nothing(trial: bool) -> None:
    deliver = FakeDeliver()
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(
            _context("send", {"target": DEVICES, "text": ""}, trial=trial)
        )
    assert caught.value.reason == "There is nothing to send."
    assert deliver.calls == []


async def test_inputs_with_no_text_and_no_files_are_nothing_to_send() -> None:
    deliver = FakeDeliver()
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(
            _context("send", {"target": DEVICES}, inputs={"a": StepOutput(text=" \n ")})
        )
    assert caught.value.reason == "There is nothing to send."
    assert deliver.calls == []


async def test_files_with_no_text_are_delivered_with_an_empty_text() -> None:
    deliver = FakeDeliver({"delivered": True, "where": "Telegram 12345"})
    output = await SendRunner(deliver).run(
        _context(
            "send",
            {"target": CHANNEL, "text": "  "},
            inputs={"a": StepOutput(text=" \n ", files=["/f/x.pdf"])},
        )
    )
    assert deliver.calls == [(CHANNEL, "", ["/f/x.pdf"])]
    assert output.text == ""
    assert output.files == ["/f/x.pdf"]
    assert output.detail["sent"] is True


async def test_a_trial_with_files_and_no_text_records_what_it_would_send() -> None:
    deliver = FakeDeliver()
    output = await SendRunner(deliver).run(
        _context("send", {"target": DEVICES}, inputs={"a": StepOutput(files=["/f/x"])}, trial=True)
    )
    assert deliver.calls == []
    assert output.text == "" and output.files == ["/f/x"]
    assert output.detail == {"wouldSend": True, "target": DEVICES}


async def test_a_text_that_is_not_text_fails() -> None:
    deliver = FakeDeliver()
    with pytest.raises(StepFailed):
        await SendRunner(deliver).run(_context("send", {"target": DEVICES, "text": ["a"]}))
    assert deliver.calls == []


async def test_a_long_text_is_capped() -> None:
    deliver = FakeDeliver()
    output = await SendRunner(deliver).run(
        _context(
            "send",
            {"target": DEVICES, "text": "{{read}}"},
            inputs={"read": StepOutput(text="x" * 50_000)},
        )
    )
    sent = deliver.calls[0][1]
    assert len(sent) == MAX_OUTPUT_CHARS
    assert sent.startswith("x" * 1000)
    assert output.text == sent


async def test_a_text_at_the_cap_is_sent_whole() -> None:
    deliver = FakeDeliver()
    await SendRunner(deliver).run(
        _context("send", {"target": DEVICES, "text": "y" * MAX_OUTPUT_CHARS})
    )
    assert deliver.calls[0][1] == "y" * MAX_OUTPUT_CHARS


async def test_an_unknown_reference_fails_the_send_without_sending() -> None:
    deliver = FakeDeliver()
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", {"target": DEVICES, "text": "{{read}}"}))
    assert "read" in caught.value.reason
    assert deliver.calls == []


# --- send: target ----------------------------------------------------------------


@pytest.mark.parametrize(
    "target",
    [
        None,
        "devices",
        [],
        {},
        {"kind": "email"},
        {"kind": "channel"},
        {"kind": "channel", "profile": "mira", "channel": "telegram"},
        {"kind": "channel", "profile": "", "channel": "telegram", "to": "1"},
        {"kind": "channel", "profile": "mira", "channel": "  ", "to": "1"},
        {"kind": "channel", "profile": "mira", "channel": "telegram", "to": 12345},
        {"kind": "channel", "profile": "mira", "channel": "telegram", "to": "1", "cc": "2"},
        {"kind": "devices", "to": "phone"},
        {"kind": " devices "},
        {"kind": "devices", "label": ""},
        {"kind": "devices", "label": "   "},
        {"kind": "devices", "label": None},
        {"kind": "devices", "label": 7},
        {"kind": "devices", "label": "x" * 121},
        {**CHANNEL, "label": ["Telegram"]},
        {**CHANNEL, "label": "Telegram", "note": "x"},
    ],
)
async def test_a_bad_target_fails_plainly_and_sends_nothing(target: Any) -> None:
    deliver = FakeDeliver()
    config: dict[str, Any] = {"text": "hi"}
    if target is not None:
        config["target"] = target
    with pytest.raises(StepFailed) as caught:
        await SendRunner(deliver).run(_context("send", config))
    reason = caught.value.reason
    assert reason and reason.endswith(".") and reason[0].isupper()
    assert caught.value.retryable is False
    assert deliver.calls == []


async def test_a_label_is_kept_in_the_record_but_not_given_to_deliver() -> None:
    deliver = FakeDeliver({"delivered": True, "where": "Telegram 12345"})
    target = {**CHANNEL, "label": "  Telegram · Ayşe  "}
    output = await SendRunner(deliver).run(_context("send", {"target": target, "text": "hi"}))
    assert deliver.calls == [(CHANNEL, "hi", [])]
    assert output.detail["target"] == {**CHANNEL, "label": "Telegram · Ayşe"}


async def test_a_devices_label_at_the_limit_is_kept_in_a_trial() -> None:
    deliver = FakeDeliver()
    label = "y" * 120
    output = await SendRunner(deliver).run(
        _context("send", {"target": {"kind": "devices", "label": label}, "text": "hi"}, trial=True)
    )
    assert deliver.calls == []
    assert output.detail == {"wouldSend": True, "target": {"kind": "devices", "label": label}}


async def test_a_devices_label_is_not_given_to_deliver() -> None:
    deliver = FakeDeliver()
    output = await SendRunner(deliver).run(
        _context("send", {"target": {"kind": "devices", "label": "My phone"}, "text": "hi"})
    )
    assert deliver.calls == [(DEVICES, "hi", [])]
    assert output.detail["target"] == {"kind": "devices", "label": "My phone"}


async def test_send_stop_does_nothing_and_reattach_cannot_follow() -> None:
    runner = SendRunner(FakeDeliver())
    assert isinstance(runner, StepRunner)
    step = Step(run_id="r1", node_id="n2", status="running")
    assert await runner.stop(step) is None
    # A delivery cut by a restart may or may not have gone out: never send it again.
    assert await runner.reattach(_context("send", {"target": DEVICES, "text": "hi"}), step) is None
