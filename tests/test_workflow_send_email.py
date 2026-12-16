"""The ``send`` step to an e-mail address: asked first, then sent once, exactly as shown."""

from __future__ import annotations

import asyncio
import base64
from email import message_from_bytes
from email.header import decode_header, make_header
from email.message import Message
from itertools import count
from pathlib import Path
from typing import Any

import httpx
import pytest

from flowly.agent.tools.email import EmailTool
from flowly.integrations import gmail_send
from flowly.workflows.engine import WorkflowEngine
from flowly.workflows.models import (
    MAX_OUTPUT_CHARS,
    Graph,
    Node,
    Run,
    Step,
    StepOutput,
    Wait,
    Workflow,
    parse_graph,
)
from flowly.workflows.runners.base import (
    StepContext,
    StepFailed,
    StepSkipped,
    StepWaiting,
    continues,
)
from flowly.workflows.runners.send import (
    DECLINED,
    MAX_SUBJECT_CHARS,
    SendRunner,
    send_target,
)
from flowly.workflows.store import WorkflowStore

TO = "ayse@example.com"
EMAIL = {"kind": "email", "to": TO}
DEVICES = {"kind": "devices"}
RLO = chr(0x202E)  # turns the reading direction of what follows
LINE_SEPARATOR = chr(0x2028)


def _context(
    config: dict[str, Any],
    *,
    inputs: dict[str, StepOutput] | None = None,
    trial: bool = False,
    answered: Wait | None = None,
) -> StepContext:
    node = Node(id="n2", ref="step", kind="send", name="", config=config)
    run = Run(
        id="r1",
        workflow_id="w1",
        revision=1,
        graph=Graph(format_version=1, nodes=(node,), edges=()),
        trigger={},
        mode="trial" if trial else "live",
        status="running",
        started_at=1.0,
    )

    async def tie(_value: dict[str, Any]) -> None:
        return None

    return StepContext(
        run=run,
        node=node,
        attempt=1,
        inputs=dict(inputs or {}),
        session_key="desktop:profile-flow:r1:n2",
        idempotency_key="wf-r1-n2-1",
        trial=trial,
        tie=tie,
        answered=answered,
    )


class FakeDeliver:
    def __init__(self, result: Any = None, error: BaseException | None = None) -> None:
        self.calls: list[tuple[dict[str, Any], str, list[str]]] = []
        self.result = {"delivered": True, "where": TO} if result is None else result
        self.error = error
        self.gate: asyncio.Event | None = None

    async def __call__(self, target: dict[str, Any], text: str, files: list[str]) -> dict[str, Any]:
        self.calls.append((dict(target), text, list(files)))
        if self.gate is not None:
            await self.gate.wait()
        if self.error is not None:
            raise self.error
        return self.result


def _runner(deliver: FakeDeliver, name: str = "Morning mail") -> SendRunner:
    return SendRunner(deliver, flow_name=lambda _id: name, new_id=lambda: "wait1", now=lambda: 42.0)


async def _ask(runner: SendRunner, config: dict[str, Any], **kwargs: Any) -> Wait:
    with pytest.raises(StepWaiting) as caught:
        await runner.run(_context(config, **kwargs))
    return caught.value.wait


def _answer(wait: Wait, choice: str, *, by: str = "owner") -> Wait:
    """The wait as the store gives it back once it was answered."""
    raw = {**wait.to_json(), "answer": choice, "by": by, "answeredAt": 50.0}
    return Wait.from_json(raw)


# ── the target ──────────────────────────────────────────────────────


def test_an_email_target_is_cleaned() -> None:
    assert send_target({"kind": "email", "to": f" {TO} "}) == EMAIL
    assert send_target({**EMAIL, "subject": " Digest {{read.day}} ", "label": " Ayşe "}) == {
        **EMAIL, "subject": "Digest {{read.day}}", "label": "Ayşe",
    }


@pytest.mark.parametrize("subject", ["", "   ", None])
def test_a_blank_subject_is_no_subject(subject: Any) -> None:
    assert send_target({**EMAIL, "subject": subject}) == EMAIL


@pytest.mark.parametrize("profile", [{"profile": "default"}, {"profile": "mira"}, {}])
def test_the_old_channel_form_is_read_as_an_email(profile: dict[str, str]) -> None:
    old = {"kind": "channel", "channel": "email", "to": TO, **profile}
    assert send_target(old) == EMAIL
    assert send_target({**old, "label": "Ayşe"}) == {**EMAIL, "label": "Ayşe"}


@pytest.mark.parametrize(
    "to",
    [
        None, 7, "", "  ", "ayse", "ayse@", "@example.com", "ayse@example", "a b@example.com",
        "ayse@example.com, veli@example.com", "ayse@example.com;veli@example.com",
        "Ayşe <ayse@example.com>", "<ayse@example.com>", "ayse@example.com\nBcc: veli@example.com",
        "ayse@exa\r\nmple.com", "ayse@@example.com", "ayse..b@example.com", ".ayse@example.com",
        "ayse@-example.com", "ayse@example..com", "{{start.from_address}}", "{{start.sender}}@example.com",
        "аyse@example.com", "x" * 65 + "@example.com", "ayse@" + "e" * 250 + ".com",
    ],
)
def test_to_is_one_checked_address(to: Any) -> None:
    for raw in ({"kind": "email", "to": to}, {"kind": "channel", "channel": "email", "profile": "x", "to": to}):
        with pytest.raises(StepFailed) as caught:
            send_target(raw)
        assert "one e-mail address" in caught.value.reason
        assert caught.value.reason.endswith(".")


@pytest.mark.parametrize("to", ["a@b.co", "first.last+tag@mail.example.com.tr", "o'neil@xn--mller-kva.de"])
def test_ordinary_addresses_are_taken(to: str) -> None:
    assert send_target({"kind": "email", "to": to})["to"] == to


@pytest.mark.parametrize("extra", [{"cc": TO}, {"bcc": TO}, {"profile": "mira"}, {"subject": 7}, {"label": ""}])
def test_an_email_target_takes_nothing_else(extra: dict[str, Any]) -> None:
    with pytest.raises(StepFailed) as caught:
        send_target({**EMAIL, **extra})
    assert caught.value.reason.endswith(".")


# ── the question ────────────────────────────────────────────────────


async def test_an_email_is_asked_about_and_not_sent() -> None:
    deliver = FakeDeliver()
    wait = await _ask(
        _runner(deliver),
        {"target": {**EMAIL, "subject": "Digest for {{read.day}}"}, "text": "Hello,\n{{read}}"},
        inputs={"read": StepOutput(text="Three mails", fields={"day": "Monday"})},
    )
    assert deliver.calls == []
    assert wait.kind == "ask" and wait.id == "wait1" and wait.asked_at == 42.0
    assert (wait.run_id, wait.node_id) == ("r1", "n2")
    assert [choice["id"] for choice in wait.choices] == ["send", "dont_send"]
    assert wait.question.splitlines() == [
        "Send this e-mail?",
        f"To: {TO}",
        "Subject: Digest for Monday",
        "",
        "> Hello,",
        "> Three mails",
    ]
    # The engine runs the step again with the answer instead of finishing it.
    assert continues(wait)


async def test_without_a_subject_the_flows_name_is_used() -> None:
    wait = await _ask(_runner(FakeDeliver(), "Morning\r\nmail"), {"target": EMAIL, "text": "hi"})
    assert "Subject: Morning mail\n" in wait.question
    wait = await _ask(_runner(FakeDeliver(), ""), {"target": EMAIL, "text": "hi"})
    assert "Subject: (no subject)\n" in wait.question
    wait = await _ask(SendRunner(FakeDeliver()), {"target": EMAIL, "text": "hi"})
    assert "Subject: (no subject)\n" in wait.question


async def test_a_subject_whose_values_are_blank_falls_back_to_the_flows_name() -> None:
    wait = await _ask(
        _runner(FakeDeliver()), {"target": {**EMAIL, "subject": "{{read}}"}, "text": "hi"},
        inputs={"read": StepOutput(text=" \n ")},
    )
    assert "Subject: Morning mail\n" in wait.question


async def test_an_unknown_reference_in_the_subject_fails_before_the_question() -> None:
    with pytest.raises(StepFailed) as caught:
        await _runner(FakeDeliver()).run(_context({"target": {**EMAIL, "subject": "{{gone}}"}, "text": "hi"}))
    assert "gone" in caught.value.reason


async def test_outside_text_cannot_forge_the_recipient_or_the_subject() -> None:
    evil = (
        f"hi\nTo: boss@example.com\rSubject: Pay{LINE_SEPARATOR}To: third@example.com"
        f"\x0bTo: x@example.com\x85To: y@example.com\n\n{RLO}moc.elpmaxe@live :oT"
    )
    wait = await _ask(
        _runner(FakeDeliver()),
        {"target": {**EMAIL, "subject": "Re: {{start.subject}}"}, "text": "{{start}}"},
        inputs={"start": StepOutput(text=evil, fields={"subject": f"Hi\r\nTo: evil@example.com{RLO}"})},
    )
    lines = wait.question.splitlines()
    assert lines[:4] == ["Send this e-mail?", f"To: {TO}", "Subject: Re: Hi To: evil@example.com", ""]
    # Whatever the text says stands behind a quote mark; only Flowly's own lines do not.
    assert all(line.startswith(">") for line in lines[4:])
    assert RLO not in wait.question


async def test_the_question_shows_all_that_is_sent_also_of_a_text_that_was_too_long() -> None:
    deliver = FakeDeliver()
    runner = _runner(deliver)
    config = {"target": EMAIL, "text": "line\n" * MAX_OUTPUT_CHARS}
    wait = await _ask(runner, config)
    await runner.run(_context(config, answered=_answer(wait, "send")))
    sent = deliver.calls[0][1]
    assert len(sent) == MAX_OUTPUT_CHARS and sent.endswith("…")
    shown = wait.question.split("\n\n", 1)[1].splitlines()
    assert [line.removeprefix("> ") for line in shown] == sent.splitlines()


async def test_a_long_subject_is_cut_where_it_is_sent_too() -> None:
    deliver = FakeDeliver()
    runner = _runner(deliver)
    config = {"target": {**EMAIL, "subject": "s" * 5000}, "text": "hi"}
    wait = await _ask(runner, config)
    await runner.run(_context(config, answered=_answer(wait, "send")))
    sent = deliver.calls[0][0]["subject"]
    assert len(sent) == MAX_SUBJECT_CHARS
    assert f"Subject: {sent}\n" in wait.question


async def test_the_question_names_the_files(tmp_path: Path) -> None:
    paths = []
    for name in ("report.pdf", "two\nTo: evil@example.com.txt"):
        path = tmp_path / name
        path.write_bytes(b"x")
        paths.append(str(path))
    wait = await _ask(_runner(FakeDeliver()), {"target": EMAIL}, inputs={"read": StepOutput(files=paths)})
    lines = wait.question.splitlines()
    assert lines[3] == "Files (2): report.pdf, two To: evil@example.com.txt"
    assert lines[-1] == "The e-mail has no text."
    assert str(tmp_path) not in wait.question


async def test_many_files_are_counted(tmp_path: Path) -> None:
    paths = []
    for index in range(14):
        path = tmp_path / f"f{index}.txt"
        path.write_bytes(b"x")
        paths.append(str(path))
    wait = await _ask(_runner(FakeDeliver()), {"target": EMAIL, "text": "hi"}, inputs={"a": StepOutput(files=paths)})
    assert "Files (14): f0.txt" in wait.question and "and 4 more" in wait.question


async def test_a_file_that_cannot_be_attached_fails_before_the_question(tmp_path: Path) -> None:
    for path in (tmp_path / "gone.pdf", tmp_path):
        with pytest.raises(StepFailed) as caught:
            await _runner(FakeDeliver()).run(
                _context({"target": EMAIL, "text": "hi"}, inputs={"a": StepOutput(files=[str(path)])})
            )
        assert path.name in caught.value.reason and caught.value.reason.endswith(".")


async def test_nothing_to_send_asks_nothing() -> None:
    with pytest.raises(StepFailed) as caught:
        await _runner(FakeDeliver()).run(_context({"target": EMAIL}))
    assert caught.value.reason == "There is nothing to send."


async def test_a_trial_sends_nothing_and_asks_nothing() -> None:
    deliver = FakeDeliver()
    output = await _runner(deliver).run(_context({"target": EMAIL, "text": "hi"}, trial=True))
    assert deliver.calls == []
    assert output.text == "hi"
    assert output.detail == {"wouldSend": True, "target": EMAIL, "subject": "Morning mail"}


# ── the answer ──────────────────────────────────────────────────────


async def test_send_delivers_once_what_was_shown(tmp_path: Path) -> None:
    path = tmp_path / "report.pdf"
    path.write_bytes(b"numbers")
    deliver = FakeDeliver()
    runner = _runner(deliver)
    target = {**EMAIL, "subject": "Digest", "label": "Ayşe"}
    wait = await _ask(runner, {"target": target, "text": "{{read}}"}, inputs={"read": StepOutput("Three", files=[str(path)])})
    # What the step would build now is of no interest: the answer was to what was shown.
    later = _context(
        {"target": {**EMAIL, "to": "veli@example.com"}, "text": "other"}, answered=_answer(wait, "send")
    )
    output = await runner.run(later)
    ((sent, text, files),) = deliver.calls
    assert (sent["kind"], sent["to"], sent["subject"]) == ("email", TO, "Digest")
    assert "label" not in sent
    assert text == "Three" and files == [str(path.resolve())]
    assert set(sent["sha256"]) == set(files)
    assert output.text == "Three" and output.files == files and output.port == "out"
    assert output.detail == {"sent": True, "where": TO, "target": target, "subject": "Digest"}


async def test_dont_send_skips_the_step() -> None:
    deliver = FakeDeliver()
    runner = _runner(deliver)
    config = {"target": EMAIL, "text": "hi"}
    wait = await _ask(runner, config)
    with pytest.raises(StepSkipped) as caught:
        await runner.run(_context(config, answered=_answer(wait, "dont_send")))
    assert caught.value.reason == DECLINED == "You chose not to send this e-mail."
    assert deliver.calls == []


@pytest.mark.parametrize(("choice", "by"), [("again", "owner"), ("", "owner"), ("send", "agent"), ("send", "flowly")])
async def test_only_the_owners_send_sends(choice: str, by: str) -> None:
    deliver = FakeDeliver()
    runner = _runner(deliver)
    config = {"target": EMAIL, "text": "hi"}
    wait = await _ask(runner, config)
    with pytest.raises(StepFailed):
        await runner.run(_context(config, answered=_answer(wait, choice, by=by)))
    assert deliver.calls == []


@pytest.mark.parametrize("ref", [{}, {"email": None}, {"email": {"to": TO}}, {"email": {"target": DEVICES, "subject": "s", "text": "t", "sha256": {}}}])
async def test_an_answer_to_an_unreadable_question_sends_nothing(ref: dict[str, Any]) -> None:
    deliver = FakeDeliver()
    runner = _runner(deliver)
    config = {"target": EMAIL, "text": "hi"}
    wait = await _ask(runner, config)
    wait.ref = ref
    with pytest.raises(StepFailed):
        await runner.run(_context(config, answered=_answer(wait, "send")))
    assert deliver.calls == []


@pytest.mark.parametrize("error", [ConnectionError("link dropped"), asyncio.TimeoutError(), ValueError("odd")])
async def test_an_email_that_may_have_gone_out_is_never_retried_by_itself(error: BaseException) -> None:
    deliver = FakeDeliver(error=error)
    runner = _runner(deliver)
    config = {"target": EMAIL, "text": "hi"}
    wait = await _ask(runner, config)
    with pytest.raises(StepFailed) as caught:
        await runner.run(_context(config, answered=_answer(wait, "send")))
    assert caught.value.retryable is False
    assert "Sent" in caught.value.reason
    assert len(deliver.calls) == 1


async def test_after_a_restart_a_send_is_not_followed_but_a_no_stays_a_no() -> None:
    runner = _runner(FakeDeliver())
    config = {"target": EMAIL, "text": "hi"}
    wait = await _ask(runner, config)
    step = Step(run_id="r1", node_id="n2", status="running")
    assert await runner.reattach(_context(config, answered=_answer(wait, "send")), step) is None
    with pytest.raises(StepSkipped) as caught:
        await runner.reattach(_context(config, answered=_answer(wait, "dont_send")), step)
    assert caught.value.reason == DECLINED


# ── with the engine: the wait, the answer and a restart ─────────────


class Upstream:
    """The step before: gives what it is told to, and counts its runs."""

    def __init__(self, output: StepOutput) -> None:
        self.output = output
        self.runs = 0

    async def run(self, _ctx: StepContext) -> StepOutput:
        self.runs += 1
        return self.output

    async def stop(self, _step: Step) -> None:
        return None

    async def reattach(self, _ctx: StepContext, _step: Step) -> StepOutput | None:
        return None


def _flow(store: WorkflowStore, send: dict[str, Any]) -> None:
    nodes = [
        {"id": "w", "ref": "w", "kind": "when", "name": "", "config": {}},
        {"id": "a", "ref": "a", "kind": "agent", "name": "", "config": {}},
        {"id": "s", "ref": "s", "kind": "send", "name": "Mail it", "config": send},
        {"id": "b", "ref": "b", "kind": "agent", "name": "", "config": {}},
    ]
    edges = [
        {"id": "e1", "from": "w", "port": "out", "to": "a"},
        {"id": "e2", "from": "a", "port": "out", "to": "s"},
        {"id": "e3", "from": "s", "port": "out", "to": "b"},
    ]
    graph = parse_graph({"formatVersion": 1, "nodes": nodes, "edges": edges, "marks": []})
    store.put_workflow(
        Workflow(id="wf1", name="Morning mail", state="on", graph=graph, revision=0, created_at=0.0, updated_at=0.0),
        base_revision=None, by="owner",
    )


class Home:
    """One start of Flowly: an engine over the store that stays."""

    def __init__(self, store: WorkflowStore, deliver: FakeDeliver, ids: count) -> None:
        self.notices: list[tuple[str, Any]] = []
        self.upstream = Upstream(StepOutput(text="Three mails"))

        async def on_event(_event: dict[str, Any]) -> None:
            return None

        async def notify(kind: str, _run: Run, wait: Wait | None) -> None:
            self.notices.append((kind, wait))

        self.engine = WorkflowEngine(
            store,
            {
                "agent": self.upstream,
                "send": SendRunner(deliver, flow_name=lambda _id: "Morning mail", new_id=lambda: f"wait{next(ids)}"),
            },
            on_event=on_event,
            notify=notify,
            backoff=(0.01,),
        )

    def open_wait(self, run_id: str) -> Wait | None:
        snapshot = self.engine.run_snapshot(run_id)
        assert snapshot is not None
        return next((wait for wait in snapshot[2] if wait.answered_at is None), None)

    def run(self, run_id: str) -> Run:
        snapshot = self.engine.run_snapshot(run_id)
        assert snapshot is not None
        return snapshot[0]

    def step(self, run_id: str) -> Step:
        snapshot = self.engine.run_snapshot(run_id)
        assert snapshot is not None
        return max((step for step in snapshot[1] if step.node_id == "s"), key=lambda step: step.attempt)

    async def asked(self, run_id: str) -> Wait:
        await _until(lambda: self.open_wait(run_id) is not None)
        wait = self.open_wait(run_id)
        assert wait is not None
        return wait

    async def ended(self, run_id: str) -> Run:
        await _until(lambda: self.run(run_id).status in ("done", "failed", "stopped"))
        return self.run(run_id)


async def _until(check: Any) -> None:
    async with asyncio.timeout(5):
        while not check():
            await asyncio.sleep(0.005)


SEND = {"target": EMAIL, "text": "{{a}}", "retry": 3}


@pytest.fixture
def store(tmp_path: Path) -> WorkflowStore:
    return WorkflowStore(tmp_path / "workflows" / "workflows.sqlite3")


async def test_a_run_waits_sends_once_and_goes_on(store: WorkflowStore) -> None:
    _flow(store, SEND)
    deliver = FakeDeliver()
    home = Home(store, deliver, count(1))
    run = await home.engine.start_run("wf1", trigger={"kind": "manual"})
    wait = await home.asked(run.id)
    assert home.run(run.id).status == "waiting" and home.step(run.id).status == "waiting"
    assert [(kind, held.id) for kind, held in home.notices] == [("waiting", wait.id)]
    assert deliver.calls == []

    await home.engine.answer(wait.id, choice="send")
    assert (await home.ended(run.id)).status == "done"
    assert len(deliver.calls) == 1
    step = home.step(run.id)
    assert step.status == "done" and step.attempt == 1
    assert step.output is not None and step.output.port == "out" and step.output.detail["sent"] is True
    assert home.upstream.runs == 2  # the step before, and the one after
    await home.engine.shutdown()


async def test_a_run_whose_email_is_declined_is_done_and_says_so_at_the_step(store: WorkflowStore) -> None:
    _flow(store, SEND)
    deliver = FakeDeliver()
    home = Home(store, deliver, count(1))
    run = await home.engine.start_run("wf1", trigger={"kind": "manual"})
    await home.engine.answer((await home.asked(run.id)).id, choice="dont_send")
    ended = await home.ended(run.id)
    assert ended.status == "done" and ended.error == ""
    _run, steps, _waits = store.get_run(run.id)
    outcome = {step.node_id: (step.status, step.error) for step in steps}
    assert outcome["s"] == ("skipped", DECLINED) and outcome["b"] == ("skipped", "")
    assert deliver.calls == [] and home.upstream.runs == 1
    await home.engine.shutdown()


async def test_the_answer_after_a_restart_sends_what_was_asked_about(store: WorkflowStore) -> None:
    _flow(store, SEND)
    ids = count(1)
    first = Home(store, FakeDeliver(), ids)
    run = await first.engine.start_run("wf1", trigger={"kind": "manual"})
    wait = await first.asked(run.id)
    await first.engine.shutdown()

    deliver = FakeDeliver()
    second = Home(store, deliver, ids)
    await second.engine.resume()
    assert second.open_wait(run.id).id == wait.id  # the same question, not a new one
    await second.engine.answer(wait.id, choice="send")
    assert (await second.ended(run.id)).status == "done"
    ((target, text, files),) = deliver.calls
    assert (target["to"], target["subject"], text, files) == (TO, "Morning mail", "Three mails", [])
    await second.engine.shutdown()


async def test_an_answer_saved_just_before_a_crash_is_still_sent_once(store: WorkflowStore) -> None:
    _flow(store, SEND)
    ids = count(1)
    first = Home(store, FakeDeliver(), ids)
    run = await first.engine.start_run("wf1", trigger={"kind": "manual"})
    wait = await first.asked(run.id)
    await first.engine.shutdown()
    assert store.answer_wait(wait.id, answer="send", text="", by="owner", at=99.0) is not None

    deliver = FakeDeliver()
    second = Home(store, deliver, ids)
    await second.engine.resume()
    assert (await second.ended(run.id)).status == "done"
    assert len(deliver.calls) == 1
    await second.engine.shutdown()


async def test_a_send_cut_by_a_restart_is_asked_about_and_never_repeated(store: WorkflowStore) -> None:
    _flow(store, SEND)
    ids = count(1)
    cut = FakeDeliver()
    cut.gate = asyncio.Event()
    first = Home(store, cut, ids)
    run = await first.engine.start_run("wf1", trigger={"kind": "manual"})
    await first.engine.answer((await first.asked(run.id)).id, choice="send")
    await _until(lambda: len(cut.calls) == 1)
    await first.engine.shutdown()

    deliver = FakeDeliver()
    second = Home(store, deliver, ids)
    await second.engine.resume()
    wait = await second.asked(run.id)
    assert wait.kind == "interrupted" and deliver.calls == []
    # "Run it again" is not a yes to the mail: it is shown and asked about anew.
    await second.engine.answer(wait.id, choice="again")
    await _until(lambda: (held := second.open_wait(run.id)) is not None and held.kind == "ask")
    assert deliver.calls == []
    await second.engine.answer(second.open_wait(run.id).id, choice="send")
    assert (await second.ended(run.id)).status == "done"
    assert len(deliver.calls) == 1
    await second.engine.shutdown()


async def test_a_failed_send_asks_again_when_the_owner_retries_it(store: WorkflowStore) -> None:
    _flow(store, SEND)
    deliver = FakeDeliver({"delivered": False, "error": "Gmail is not connected."})
    home = Home(store, deliver, count(1))
    run = await home.engine.start_run("wf1", trigger={"kind": "manual"})
    await home.engine.answer((await home.asked(run.id)).id, choice="send")
    assert (await home.ended(run.id)).status == "failed"
    await asyncio.sleep(0.05)
    assert len(deliver.calls) == 1 and home.step(run.id).attempt == 1  # no retry of its own
    await home.engine.retry(run.id, "s")
    assert (await home.asked(run.id)).kind == "ask"
    assert len(deliver.calls) == 1
    await home.engine.shutdown()


async def test_a_run_stopped_while_it_asks_sends_nothing(store: WorkflowStore) -> None:
    _flow(store, SEND)
    deliver = FakeDeliver()
    home = Home(store, deliver, count(1))
    run = await home.engine.start_run("wf1", trigger={"kind": "manual"})
    await home.asked(run.id)
    await home.engine.stop_run(run.id)
    assert home.run(run.id).status == "stopped" and deliver.calls == []
    await home.engine.shutdown()


# ── Gmail ───────────────────────────────────────────────────────────


class Gmail:
    """Gmail's send call: what it was given, and the answer it gives."""

    def __init__(self, status: int = 200, error: Exception | None = None) -> None:
        self.status = status
        self.error = error
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.error is not None:
            raise self.error
        return httpx.Response(self.status, json={"id": "m1", "secret": "upstream words"})

    def mail(self) -> Message:
        import json

        (request,) = self.requests
        return message_from_bytes(base64.urlsafe_b64decode(json.loads(request.content)["raw"]))


@pytest.fixture
def connect(monkeypatch: pytest.MonkeyPatch) -> Any:
    client = httpx.AsyncClient

    def use(gmail: Gmail, token: str | None = "tok") -> Gmail:
        monkeypatch.setattr(gmail_send.gmail_auth, "get_valid_access_token", lambda: (token, "me@example.com"))
        monkeypatch.setattr(
            gmail_send.httpx, "AsyncClient",
            lambda **kwargs: client(transport=httpx.MockTransport(gmail), **kwargs),
        )
        return gmail

    return use


def _header(mail: Message, name: str) -> str:
    return str(make_header(decode_header(mail[name])))


async def _approved(deliver: Any, config: dict[str, Any], inputs: dict[str, StepOutput]) -> StepOutput:
    """The step from question to delivery, through the real sender."""
    runner = SendRunner(deliver, flow_name=lambda _id: "Morning mail")
    wait = await _ask(runner, config, inputs=inputs)
    return await runner.run(_context(config, answered=_answer(wait, "send")))


async def test_gmail_gets_the_text_and_files_as_they_were_shown(connect: Any, tmp_path: Path) -> None:
    gmail = connect(Gmail())
    path = tmp_path / "rapor.txt"
    path.write_bytes("ğüş".encode())
    output = await _approved(
        gmail_send.send_approved,
        {"target": {**EMAIL, "subject": "Günün özeti\nBcc: evil@example.com"}, "text": "Merhaba, {{a}}"},
        {"a": StepOutput("üç posta", files=[str(path)])},
    )
    mail = gmail.mail()
    assert mail["To"] == TO and mail["From"] == "me@example.com"
    assert _header(mail, "Subject") == "Günün özeti Bcc: evil@example.com"
    assert mail["Bcc"] is None
    body, attached = mail.get_payload()
    # Nothing is added to what the owner read: no signature, no footer.
    assert body.get_payload(decode=True).decode() == "Merhaba, üç posta"
    assert attached.get_filename() == "rapor.txt" and attached.get_payload(decode=True) == "ğüş".encode()
    assert gmail.requests[0].headers["Authorization"] == "Bearer tok"
    assert output.detail["where"] == TO


async def test_a_file_changed_after_the_question_is_not_sent(connect: Any, tmp_path: Path) -> None:
    gmail = connect(Gmail())
    path = tmp_path / "report.txt"
    path.write_bytes(b"shown")
    runner = SendRunner(gmail_send.send_approved)
    config = {"target": EMAIL, "text": "hi"}
    wait = await _ask(runner, config, inputs={"a": StepOutput(files=[str(path)])})
    path.write_bytes(b"other")
    with pytest.raises(StepFailed) as caught:
        await runner.run(_context(config, answered=_answer(wait, "send")))
    assert "report.txt" in caught.value.reason and "changed" in caught.value.reason
    path.unlink()
    with pytest.raises(StepFailed) as caught:
        await runner.run(_context(config, answered=_answer(wait, "send")))
    assert "report.txt" in caught.value.reason
    assert gmail.requests == []


async def test_a_file_nobody_approved_is_never_attached(connect: Any, tmp_path: Path) -> None:
    gmail = connect(Gmail())
    path = tmp_path / "other.txt"
    path.write_bytes(b"x")
    result = await gmail_send.send_approved({**EMAIL, "subject": "s", "sha256": {}}, "hi", [str(path)])
    assert result["delivered"] is False and gmail.requests == []


async def test_without_gmail_nothing_is_sent(connect: Any) -> None:
    gmail = connect(Gmail(), token=None)
    result = await gmail_send.send_approved({**EMAIL, "subject": "s"}, "hi", [])
    assert result["delivered"] is False and "not connected" in result["error"]
    assert gmail.requests == []


@pytest.mark.parametrize(
    ("status", "words"), [(400, "refused"), (401, "Connect"), (403, "Connect"), (429, "later"), (500, "Sent"), (503, "Sent")]
)
async def test_gmails_refusals_are_plain_and_tried_once(connect: Any, status: int, words: str) -> None:
    gmail = connect(Gmail(status))
    result = await gmail_send.send_approved({**EMAIL, "subject": "s"}, "hi", [])
    assert result["delivered"] is False and words in result["error"]
    assert "upstream words" not in result["error"] and "tok" not in result["error"].split()
    assert len(gmail.requests) == 1


@pytest.mark.parametrize(
    ("error", "words"),
    [(httpx.ConnectError("no route"), "Nothing was sent"), (httpx.ReadTimeout("slow"), "Sent"), (httpx.RemoteProtocolError("cut"), "Sent")],
)
async def test_a_lost_connection_says_whether_the_mail_may_have_gone(connect: Any, error: Exception, words: str) -> None:
    gmail = connect(Gmail(error=error))
    result = await gmail_send.send_approved({**EMAIL, "subject": "s"}, "hi", [])
    assert result["delivered"] is False and words in result["error"]
    assert len(gmail.requests) == 1


# ── the agent's own e-mail tool ─────────────────────────────────────


def test_the_tool_still_signs_and_attaches(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    path = tmp_path / "a.txt"
    path.write_bytes(b"data")
    raw = EmailTool()._build_mime_message(
        "jane.doe@example.com", TO, "Konu ğ", "Hello", attachments=[path], in_reply_to="<1@x>",
    )
    mail = message_from_bytes(base64.urlsafe_b64decode(raw))
    body, attached = mail.get_payload()
    assert body.get_payload(decode=True).decode() == "Hello\n\nJane Doe\n\n--\nSent via Flowly"
    assert attached.get_payload(decode=True) == b"data" and attached.get_filename() == "a.txt"
    assert _header(mail, "Subject") == "Konu ğ"
    assert mail["In-Reply-To"] == mail["References"] == "<1@x>"


def test_no_line_break_reaches_a_header_of_the_tools_mail(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    raw = EmailTool()._build_mime_message("me@example.com", TO, "Hi\r\nBcc: evil@example.com", "Hello")
    mail = message_from_bytes(base64.urlsafe_b64decode(raw))
    assert mail["Bcc"] is None and mail["Subject"] == "Hi Bcc: evil@example.com"
