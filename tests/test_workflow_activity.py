"""What a running step does right now (flowly/workflows/activity.py).

Read from a turn's own events, held in memory for the run views, and told to
the clients a few times a second, never after the step ended.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from flowly.workflows.activity import MAX_TEXT_CHARS, ActivityBoard, TurnReader, code_activity, tail
from flowly.workflows.engine import WorkflowEngine
from flowly.workflows.models import StepOutput, Workflow, parse_graph, run_view, session_key
from flowly.workflows.runners.base import StepContext, StepFailed
from flowly.workflows.runners.code import CodeRunner
from flowly.workflows.store import WorkflowStore
from flowly.workflows.turns import TurnRunner

THINKING = {"kind": "thinking"}


def writing(text: str) -> dict[str, Any]:
    return {"kind": "writing", "text": text}


def tool(name: str, detail: str = "") -> dict[str, Any]:
    return {"kind": "tool", "tool": name, **({"detail": detail} if detail else {})}


def delta(text: str, run_id: str = "t1", session: str = "s") -> tuple[str, dict[str, Any]]:
    return "agent", {"runId": run_id, "sessionKey": session, "stream": "assistant", "data": {"text": text}}


def call(call_id: str, name: str, state: str, **extra: Any) -> tuple[str, dict[str, Any]]:
    return "chat", {"state": "tool_progress", "runId": "t1", "sessionKey": "s", "iterationIdx": 0, "revision": 1,
                    "call": {"id": call_id, "index": 0, "name": name, "state": state,
                             "arguments": '{"command": "curl -H \\"Authorization: Bearer sk-secret\\""}', **extra}}


# ── reading a turn ──────────────────────────────────────────────────


def test_a_turn_thinks_uses_a_tool_and_writes() -> None:
    reader = TurnReader()
    assert reader.read("chat", {"state": "run_started"}) == THINKING
    assert reader.read(*delta("I will ")) == writing("I will ")
    assert reader.read(*delta("look.")) == writing("I will look.")
    assert reader.read(*call("c1", "web_search", "queued")) == tool("web_search")
    assert reader.read(*call("c1", "web_search", "running")) == tool("web_search")
    assert reader.read(*call("c1", "web_search", "completed", result="secret page")) == THINKING
    # What it writes after its tools starts anew.
    assert reader.read(*delta("Found it.")) == writing("Found it.")


def test_of_several_calls_the_newest_running_one_is_shown() -> None:
    reader = TurnReader()
    reader.read(*call("c1", "read_file", "queued"))
    reader.read(*call("c2", "web_fetch", "queued"))
    assert reader.read(*call("c1", "read_file", "running")) == tool("read_file")
    assert reader.read(*call("c2", "web_fetch", "running")) == tool("web_fetch")
    assert reader.read(*call("c2", "web_fetch", "failed")) == tool("read_file")
    assert reader.read(*call("c1", "read_file", "stopped")) == THINKING


def test_the_agents_own_bookkeeping_and_every_argument_stay_out() -> None:
    reader = TurnReader()
    assert reader.read(*call("c1", "memory_search", "running")) is None
    seen = reader.read(*call("c2", "exec", "running"))
    assert seen == tool("exec", "curl")
    assert "secret" not in json.dumps(seen)
    assert reader.read("tool.start", {"name": "exec", "args": {"command": "ls"}}) is None
    assert reader.read("agent", {"stream": "assistant", "data": "nonsense"}) is None
    assert reader.read("chat", {"state": "tool_progress", "call": None}) is None


def test_a_call_says_what_it_is_used_on_and_no_more() -> None:
    def shown(name: str, arguments: Any) -> dict[str, Any] | None:
        return TurnReader().read(*call("c1", name, "running", arguments=arguments))

    assert shown("web_search", '{"query": "invoice  dispute\\nrules"}') == tool("web_search", "invoice dispute rules")
    assert shown("read_file", '{"path": "/Users/me/private/report.md"}') == tool("read_file", "report.md")
    assert shown("web_fetch", '{"url": "https://www.example.com/a?token=abc"}') == tool("web_fetch", "example.com")
    assert shown("web_search", '{"query": "Bearer sk-abcdefgh12345"}') == tool("web_search")
    # Cut in the middle, not an object, missing: the tool alone.
    for arguments in ('{"query": "inv', '["x"]', None, 5):
        assert shown("web_search", arguments) == tool("web_search")
    assert shown("mcp_linear_search", '{"query": "x"}') == tool("mcp_linear_search")


def test_an_iteration_with_only_bookkeeping_is_thinking_again() -> None:
    reader = TurnReader()
    reader.read(*delta("Let me recall."))
    step = {"state": "iteration_step", "role": "assistant", "tool_calls": [{"id": "c1"}]}
    assert reader.read("chat", step) == THINKING
    assert reader.read(*delta("Right.")) == writing("Right.")
    # The last words of a turn stay: an iteration without calls is its reply.
    assert reader.read("chat", {"state": "iteration_step", "role": "assistant", "content": "Right."}) is None


def test_the_text_is_a_tail_that_never_starts_inside_a_character() -> None:
    reader = TurnReader()
    for _ in range(20):
        shown = reader.read(*delta("0123456789" * 10))
    assert shown is not None and len(shown["text"]) == MAX_TEXT_CHARS
    assert tail("short") == "short"
    assert tail("éabc", 4) == "abc"  # an accent of a letter that was cut
    family = "\U0001F469‍\U0001F467"
    assert tail(family + "ab", 4) == "ab"
    assert tail(family + "ab", 3) == "ab"
    assert tail("\U0001F44D\U0001F3FDab", 3) == "ab"  # a skin tone of a hand that was cut
    flags = "\U0001F1F9\U0001F1F7" * 2
    assert tail(flags, 3) == "\U0001F1F9\U0001F1F7"
    assert tail(flags, 2) == "\U0001F1F9\U0001F1F7"


def test_a_code_sessions_phases() -> None:
    assert code_activity({"phase": "thinking"}) == THINKING
    assert code_activity({"phase": "tool", "tool": "Bash"}) == tool("Bash")
    for quiet in ({"phase": "waiting_approval"}, {"phase": "queued"}, {"phase": "finished"}, {"phase": "tool"},
                  {}, None, "x"):
        assert code_activity(quiet) is None


# ── the board ───────────────────────────────────────────────────────


class Listener:
    def __init__(self) -> None:
        self.events: list[dict[str, Any]] = []
        self.times: list[float] = []

    async def __call__(self, event: dict[str, Any]) -> None:
        self.events.append(event)
        self.times.append(asyncio.get_running_loop().time())

    @property
    def said(self) -> list[dict[str, Any]]:
        return [event["activity"] for event in self.events]


async def test_the_event_names_the_step_and_carries_nothing_else() -> None:
    heard = Listener()
    board = ActivityBoard(heard, interval=0.01)
    board.begin("wf1", "r1", "n2", 3)(tool("web_search"))
    await asyncio.sleep(0.03)
    assert heard.events == [{
        "type": "activity", "workflowId": "wf1", "runId": "r1", "nodeId": "n2", "attempt": 3,
        "activity": {"kind": "tool", "tool": "web_search"},
    }]


async def test_a_burst_is_throttled_and_its_last_state_goes_out() -> None:
    heard = Listener()
    board = ActivityBoard(heard, interval=0.1)
    report = board.begin("wf1", "r1", "n2", 1)
    for index in range(200):
        report(writing("x" * index))
        if index % 10 == 0:
            await asyncio.sleep(0.005)
    assert board.current("r1", "n2", 1) == writing("x" * 199)
    await asyncio.sleep(0.25)
    assert heard.said[-1] == writing("x" * 199)
    assert len(heard.events) <= 4
    assert all(later - earlier >= 0.095 for earlier, later in zip(heard.times, heard.times[1:]))
    sent = len(heard.events)
    report(writing("x" * 199))
    await asyncio.sleep(0.15)
    assert len(heard.events) == sent


async def test_steps_are_throttled_each_on_its_own() -> None:
    heard = Listener()
    board = ActivityBoard(heard, interval=5)
    board.begin("wf1", "r1", "n1", 1)(THINKING)
    board.begin("wf1", "r1", "n2", 1)(THINKING)
    await asyncio.sleep(0.02)
    assert {event["nodeId"] for event in heard.events} == {"n1", "n2"}
    board.close()


async def test_nothing_follows_the_end_and_an_earlier_attempt_is_not_heard() -> None:
    heard = Listener()
    board = ActivityBoard(heard, interval=0.05)
    first = board.begin("wf1", "r1", "n2", 1)
    first(THINKING)
    await asyncio.sleep(0.01)
    first(tool("exec"))  # waits for its turn
    await board.end("r1", "n2", 1)
    first(tool("web_fetch"))
    assert board.current("r1", "n2", 1) is None
    second = board.begin("wf1", "r1", "n2", 2)
    first(writing("from the first attempt"))
    await board.end("r1", "n2", 1)  # the first one's end does not end the second
    second(writing("from the second"))
    await asyncio.sleep(0.12)
    assert heard.said == [THINKING, writing("from the second")]
    assert board.current("r1", "n2", 1) is None
    assert board.current("r1", "n2", 2) == writing("from the second")
    await board.end_run("r1")
    assert board.current("r1", "n2", 2) is None


async def test_the_end_lets_an_event_on_its_way_out_through_first() -> None:
    order: list[str] = []

    async def slow(event: dict[str, Any]) -> None:
        await asyncio.sleep(0.03)
        order.append("activity")

    board = ActivityBoard(slow, interval=0.01)
    board.begin("wf1", "r1", "n2", 1)(THINKING)
    await asyncio.sleep(0.005)
    await board.end("r1", "n2", 1)
    order.append("ended")
    await asyncio.sleep(0.05)
    assert order == ["activity", "ended"]


async def test_a_client_that_never_takes_its_event_does_not_hold_the_run_up(monkeypatch: Any) -> None:
    monkeypatch.setattr("flowly.workflows.activity.SETTLE_SECONDS", 0.02)
    stuck = asyncio.Event()

    async def never(event: dict[str, Any]) -> None:
        await stuck.wait()

    board = ActivityBoard(never, interval=0.01)
    board.begin("wf1", "r1", "n2", 1)(THINKING)
    await asyncio.sleep(0.005)
    await asyncio.wait_for(board.end("r1", "n2", 1), 1)
    stuck.set()


async def test_a_failing_listener_is_tried_again_with_the_next_state() -> None:
    tried: list[dict[str, Any]] = []

    async def broken(event: dict[str, Any]) -> None:
        tried.append(event["activity"])
        raise RuntimeError("the socket went away")

    board = ActivityBoard(broken, interval=0.01)
    report = board.begin("wf1", "r1", "n2", 1)
    report(THINKING)
    await asyncio.sleep(0.03)
    report(tool("exec"))
    await asyncio.sleep(0.03)
    assert tried == [THINKING, tool("exec")]


# ── one turn ────────────────────────────────────────────────────────

SESSION = session_key("r1", "n2")


async def start_turn(heard: list[dict[str, Any]], *, gate: asyncio.Event | None = None) -> tuple[TurnRunner, Any]:
    async def rpc(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "chat.send":
            if gate is not None:
                await gate.wait()
            return {"runId": params["idempotencyKey"], "status": "accepted"}
        return {"ok": True}

    runner = TurnRunner(rpc, profiles=lambda: ["mail"])
    task = asyncio.create_task(runner.run(
        "mail", session_key=SESSION, message="Read.", idempotency_key="wf-r1-n2-2", facts=None, report=heard.append,
    ))
    await asyncio.sleep(0.01)
    return runner, task


async def test_a_turn_reports_only_what_its_own_run_says() -> None:
    heard: list[dict[str, Any]] = []
    runner, task = await start_turn(heard)
    assert heard == [THINKING]  # taken by the agent, nothing said yet
    # The attempt before shares the conversation; its late frames, and frames that name no run, change nothing.
    assert runner.handle_event("mail", *delta("old", run_id="wf-r1-n2-1", session=SESSION)) is True
    assert runner.handle_event("mail", *delta("whose?", run_id="", session=SESSION)) is True
    assert heard == [THINKING]
    runner.handle_event("mail", *delta("Two mails", run_id="wf-r1-n2-2", session=SESSION))
    assert heard == [THINKING, writing("Two mails")]
    runner.handle_event("mail", "chat", {"state": "final", "runId": "wf-r1-n2-2", "sessionKey": SESSION,
                                         "message": {"role": "assistant", "content": "Two mails"}})
    runner.handle_event("mail", *delta(" late", run_id="wf-r1-n2-2", session=SESSION))
    await asyncio.wait_for(task, 1)
    runner.handle_event("mail", *delta(" later", run_id="wf-r1-n2-2", session=SESSION))
    assert heard == [THINKING, writing("Two mails")]


async def test_frames_that_beat_the_receipt_count_when_they_are_this_turns() -> None:
    heard: list[dict[str, Any]] = []
    gate = asyncio.Event()
    runner, task = await start_turn(heard, gate=gate)
    runner.handle_event("mail", *delta("old", run_id="wf-r1-n2-1", session=SESSION))
    assert heard == []
    runner.handle_event("mail", *delta("Hi", run_id="wf-r1-n2-2", session=SESSION))
    gate.set()
    await asyncio.sleep(0.01)
    assert heard == [writing("Hi")]
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


# ── a run ───────────────────────────────────────────────────────────


GRAPH = {
    "formatVersion": 1, "marks": [],
    "nodes": [
        {"id": "w", "ref": "w", "kind": "when", "name": "", "config": {}},
        {"id": "a", "ref": "a", "kind": "agent", "name": "", "config": {"profile": "mail", "task": "x", "retry": 1}},
    ],
    "edges": [{"id": "e1", "from": "w", "port": "out", "to": "a"}],
}


class Scripted:
    """An agent step that reports, waits for its gate, and then ends as told."""

    def __init__(self, *ends: Any) -> None:
        self.ends = list(ends)
        self.gate = asyncio.Event()
        self.contexts: list[StepContext] = []

    async def run(self, ctx: StepContext) -> StepOutput:
        self.contexts.append(ctx)
        ctx.report(tool("web_search"))
        await self.gate.wait()
        ctx.report(writing("almost"))
        end = self.ends.pop(0)
        if isinstance(end, BaseException):
            raise end
        return end

    async def stop(self, step: Any) -> None:
        return None

    async def reattach(self, ctx: StepContext, step: Any) -> StepOutput | None:
        self.contexts.append(ctx)
        ctx.report(THINKING)
        await self.gate.wait()
        return StepOutput(text="back")


async def started(tmp_path: Path, runner: Scripted) -> tuple[WorkflowEngine, WorkflowStore, list[dict[str, Any]], str]:
    store = WorkflowStore(tmp_path / "w.sqlite3")
    store.put_workflow(Workflow(id="wf1", name="Mail", state="on", graph=parse_graph(GRAPH), revision=0,
                                created_at=0.0, updated_at=0.0), base_revision=None, by="owner")
    events: list[dict[str, Any]] = []

    async def on_event(event: dict[str, Any]) -> None:
        events.append(event)

    board = ActivityBoard(on_event, interval=0.02)
    engine = WorkflowEngine(store, {"agent": runner}, on_event=on_event, backoff=(0.0,), activity=board)
    run = await engine.start_run("wf1", trigger={"kind": "manual"})
    await asyncio.sleep(0.05)
    return engine, store, events, run.id


async def test_the_activity_ends_with_the_step_and_a_retry_starts_its_own(tmp_path: Path) -> None:
    runner = Scripted(StepFailed("busy", retryable=True), StepOutput(text="ok"))
    engine, store, events, run_id = await started(tmp_path, runner)
    told = [event for event in events if event["type"] == "activity"]
    assert [(event["attempt"], event["activity"]) for event in told] == [(1, tool("web_search"))]
    assert "workflow" not in told[0] and "run" not in told[0]
    seq = store.get_run(run_id)[0].seq
    runner.gate.set()
    for _ in range(100):
        if store.get_run(run_id)[0].status == "done":
            break
        await asyncio.sleep(0.01)
    await asyncio.sleep(0.05)
    ends = [index for index, event in enumerate(events) if event["type"] == "run" and event["run"]["status"] == "done"]
    assert ends and all(event["type"] != "activity" for event in events[ends[0]:])
    failed = next(index for index, event in enumerate(events)
                  if event["type"] == "step" and event["run"]["steps"][1]["attempt"] == 2)
    assert all(event["attempt"] == 2 for event in events[failed:] if event["type"] == "activity")
    assert "activity" not in events[ends[0]]["run"]["steps"][1]
    # Saying what it does never wrote to the database: the seq moved by the step changes alone.
    assert store.get_run(run_id)[0].seq - seq <= 4
    assert len(runner.contexts) == 2
    await engine.shutdown()


async def test_a_stopped_run_says_nothing_more(tmp_path: Path) -> None:
    runner = Scripted()
    engine, _store, events, run_id = await started(tmp_path, runner)
    runner.contexts[0].report(writing("waiting its turn"))
    await engine.stop_run(run_id)
    runner.contexts[0].report(writing("too late"))
    await asyncio.sleep(0.05)
    stopped = next(index for index, event in enumerate(events) if event.get("run", {}).get("status") == "stopped")
    assert "activity" not in events[stopped]["run"]["steps"][1]
    assert all(event["type"] != "activity" for event in events[stopped:])
    await engine.shutdown()


async def test_a_restart_forgets_it_and_a_followed_step_says_it_anew(tmp_path: Path) -> None:
    runner = Scripted()
    engine, store, _events, run_id = await started(tmp_path, runner)
    await engine.shutdown()
    board = ActivityBoard()
    assert "activity" not in run_view(*store.get_run(run_id), activity=board.current)["steps"][1]
    again = Scripted()

    async def on_event(event: dict[str, Any]) -> None:
        return None

    second = WorkflowEngine(store, {"agent": again}, on_event=on_event, activity=board)
    await second.resume()
    await asyncio.sleep(0.03)
    assert run_view(*store.get_run(run_id), activity=board.current)["steps"][1]["activity"] == THINKING
    await second.shutdown()


# ── a code step ─────────────────────────────────────────────────────


async def test_a_code_step_reports_its_phases_and_tools(tmp_path: Path) -> None:
    run_id = "run-abc12345-0001"
    view: dict[str, Any] = {"runId": run_id, "threadId": "th", "status": "running", "revision": 4,
                            "activity": {"phase": "thinking"}, "parentSessionKey": SESSION}

    async def rpc(profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        if method == "code.sessions.start":
            return {"runId": run_id, "threadId": "th"}
        if method == "subagents.get":
            return {"task": dict(view)}
        return {"ok": True}

    graph = parse_graph({**GRAPH, "nodes": [GRAPH["nodes"][0], {
        "id": "a", "ref": "a", "kind": "code", "name": "", "config": {
            "profile": "mira", "engine": "codex", "folder": "/tmp/x", "task": "Build.", "permission": "auto"}}]})
    from flowly.workflows.models import Run

    async def tie(value: dict[str, Any]) -> None:
        return None

    heard: list[dict[str, Any]] = []
    runner = CodeRunner(rpc, spill_dir=tmp_path, poll_seconds=0.02)
    task = asyncio.create_task(runner.run(StepContext(
        run=Run(id="r1", workflow_id="w1", revision=1, graph=graph, trigger={}, mode="live", status="running",
                started_at=1.0),
        node=graph.node("a"), attempt=1, inputs={}, session_key=SESSION, idempotency_key="k", trial=False,
        tie=tie, report=heard.append,
    )))
    await asyncio.sleep(0.01)
    assert heard == [THINKING]
    event = {**view, "revision": 6, "activity": {"phase": "tool", "tool": "Bash", "input": {"command": "rm x"}}}
    assert runner.handle_event("mira", "subagent.progress", event) is True
    assert heard[-1] == tool("Bash")
    # The poll that was already under way answers with an older state: it does not take the tool back.
    await asyncio.sleep(0.05)
    assert heard == [THINKING, tool("Bash")]
    view.update(status="error", outcome="error", error="no", revision=9)
    with pytest.raises(StepFailed):
        await asyncio.wait_for(task, 2)
    runner.handle_event("mira", "subagent.progress", {**event, "revision": 10, "activity": {"phase": "thinking"}})
    assert heard == [THINKING, tool("Bash")]
