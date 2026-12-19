"""Starting a flow from an event: the queue, its limits, restarts, and the sources' wiring."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path
from typing import Any

import pytest

from flowly.profile_host_contract import ProfileHostError
from flowly.workflows import service as service_module
from flowly.workflows.engine import EngineError
from flowly.workflows.models import Run, StepOutput, parse_graph
from flowly.workflows.runners.base import StepContext
from flowly.workflows.runners.send import SendRunner
from flowly.workflows.service import (
    MAX_EVENT_RUNS_AN_HOUR,
    MAX_ITEM_RUNS,
    MAX_ITEM_RUNS_A_DAY,
    MAX_WAITING_EVENTS,
    NO_EVENT_YET,
    SKIPPED_HOUR_FULL,
    SKIPPED_QUEUE_FULL,
    SKIPPED_SAME_ITEM,
    SKIPPED_SAME_ITEM_TODAY,
    SKIPPED_TOO_OLD,
    WorkflowService,
)
from flowly.workflows.sources.base import Source, Watched
from flowly.workflows.store import KEEP_EVENTS, EventGone, NotFoundError, StoreError, WorkflowStore
from flowly.workflows.validate import CheckEnv

GITHUB = {"kind": "github", "repo": "acme/shop", "on": ["issue_opened", "comment"]}
EMAIL = {"kind": "email"}
MESSAGE = {"kind": "message", "profile": "default", "channel": "telegram"}
WEBHOOK = {"kind": "webhook", "fields": [{"name": "total", "type": "number"}, {"name": "note", "type": "text"}]}
START = 1_800_000_000.0

VALUES: dict[str, dict[str, Any]] = {
    "github": {"text": "Broken\n\nIt fails.", "fields": {"event": "comment", "repo": "acme/shop", "number": 7,
                                                        "title": "Broken"}, "files": []},
    "email": {"text": "Hello", "fields": {"from_address": "a@b.c", "subject": "Hi", "message_id": "m1",
                                          "thread_id": "t1", "has_files": False}, "files": []},
    "message": {"text": "hey", "fields": {"sender_id": "1", "chat_id": "9", "channel": "telegram"}, "files": []},
    "webhook": {"text": '{"total": 3}', "fields": {"total": 3}, "files": []},
}


class Clock:
    def __init__(self) -> None:
        self.now = START

    def __call__(self) -> float:
        return self.now


class Runner:
    """Every agent step: waits at ``gate`` when it is closed, then runs ``then``."""

    def __init__(self) -> None:
        self.gate = asyncio.Event()
        self.gate.set()
        self.calls: list[StepContext] = []
        self.then: Any = None

    async def run(self, ctx: StepContext) -> StepOutput:
        self.calls.append(ctx)
        await self.gate.wait()
        if self.then is not None:
            await self.then(ctx)
        return StepOutput(text="ok")

    async def stop(self, step: Any) -> None:
        return None

    async def reattach(self, ctx: StepContext, step: Any) -> StepOutput | None:
        return StepOutput(text="ok")


class FakeSource:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.sets: list[list[Watched]] = []
        self.trouble = ""
        self.closed = False

    def watch(self, starts: list[Watched]) -> None:
        self.sets.append(list(starts))

    def problem(self, workflow_id: str, node_id: str) -> str:
        return self.trouble

    async def close(self) -> None:
        self.closed = True


class Host:
    def __init__(self, tmp_path: Path) -> None:
        self.path = tmp_path / "home" / "workflows" / "workflows.sqlite3"
        self.clock = Clock()
        self.runner = Runner()
        self.enabled = True
        self.events: list[dict[str, Any]] = []
        self.notices: list[tuple[str, str]] = []

    def service(self, **extra: Any) -> WorkflowService:
        async def rpc(*_args: Any) -> dict[str, Any]:
            return {}

        async def on_event(event: dict[str, Any]) -> None:
            self.events.append(event)

        async def deliver(*_args: Any) -> dict[str, Any]:
            return {"delivered": True, "where": "here"}

        async def notify(kind: str, run: Run, _wait: Any, _name: str) -> None:
            self.notices.append((kind, run.id))

        def set_enabled(value: bool) -> None:
            self.enabled = value

        return WorkflowService(
            target_rpc=rpc, profile_directory=lambda: ["default"], on_event=on_event, store_path=self.path,
            cron=None, deliver=deliver, notify=notify, is_enabled=lambda: self.enabled, set_enabled=set_enabled,
            check_env=lambda: CheckEnv(
                profiles=frozenset({"default"}), code_ready=lambda _p: "", folder_allowed=lambda _p, _f: "",
                channel_connected=lambda _p, _c: True, scan=lambda _t: "",
            ),
            runners={"agent": self.runner, "send": SendRunner(deliver)}, now=self.clock, **extra,
        )

    def store(self) -> WorkflowStore:
        return WorkflowStore(self.path)


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


def graph_of(*events: dict[str, Any] | None, task: str = "Read {{start}}") -> dict[str, Any]:
    """One start for each event (the first called ``start``), all wired to one agent step."""
    starts = [
        {"id": f"w{i}", "ref": "start" if i == 0 else f"start{i}", "kind": "when", "name": "",
         "config": {"event": event} if event is not None else {}}
        for i, event in enumerate(events)
    ]
    return {
        "formatVersion": 1,
        "nodes": [*starts, {"id": "a", "ref": "read", "kind": "agent", "name": "",
                            "config": {"profile": "default", "task": task}}],
        "edges": [{"id": f"e{i}", "from": start["id"], "port": "out", "to": "a"} for i, start in enumerate(starts)],
        "marks": [],
    }


async def flow(service: WorkflowService, *events: dict[str, Any] | None, state: str = "on", **graph: Any) -> str:
    made = await call(service, "create", name="Flow", graph=graph_of(*events, **graph), state=state)
    return made["workflow"]["id"]


async def call(service: WorkflowService, method: str, *, by: str = "owner", **params: Any) -> dict[str, Any]:
    return await service.dispatch(f"profiles.workflows.{method}", params, by=by)


async def refused(awaitable: Any) -> ProfileHostError:
    with pytest.raises(ProfileHostError) as caught:
        await awaitable
    return caught.value


async def set_state(service: WorkflowService, wf_id: str, state: str) -> dict[str, Any]:
    revision = (await call(service, "get", id=wf_id))["workflow"]["revision"]
    return (await call(service, "edit", id=wf_id, baseRevision=revision, state=state))["workflow"]


async def send(service: WorkflowService, wf_id: str, key: str, *, kind: str = "github", item: str = "") -> bool:
    return await service.event(wf_id, "w0", key=key, values=VALUES[kind], item=item)


async def settle(service: WorkflowService, wf_id: str = "") -> None:
    """Until nothing runs and no queue moves."""
    for _ in range(500):
        await service.drain()
        store = service._store
        assert store is not None
        if not any((run := store.get_run(i)) is not None and run[0].status == "running" for i in store.open_run_ids()):
            await service.drain()
            return
        await asyncio.sleep(0.005)
    raise AssertionError("the runs did not end")


def runs(host: Host, wf_id: str) -> list[Run]:
    return list(reversed(host.store().list_runs(wf_id, limit=200)))


def started(host: Host, wf_id: str) -> list[str]:
    return [run.trigger["key"] for run in runs(host, wf_id) if run.status != "skipped"]


def skipped(host: Host, wf_id: str) -> list[str]:
    return [run.error for run in runs(host, wf_id) if run.status == "skipped"]


# ── one event, one run ──────────────────────────────────────────────


async def test_an_event_starts_a_run_that_reads_what_arrived(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB, task="Read {{start.title}}")
    assert await send(service, wf_id, "c1", item="acme/shop#7") is True
    await settle(service)
    [run] = runs(host, wf_id)
    assert run.status == "done"
    assert run.trigger == {"kind": "github", "nodeId": "w0", "key": "c1"}
    given = host.runner.calls[0].inputs["start"]
    assert given.text == "Broken\n\nIt fails."
    assert given.fields["number"] == 7 and given.fields["title"] == "Broken"
    # The same event again starts nothing.
    assert await send(service, wf_id, "c1") is False
    await settle(service)
    assert len(runs(host, wf_id)) == 1
    await service.shutdown()


async def test_an_event_that_comes_while_the_flow_runs_waits_its_turn(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    host.runner.gate.clear()
    for key in ("1", "2", "3"):
        assert await send(service, wf_id, key, kind="message") is True
    await service.drain()
    assert started(host, wf_id) == ["1"]
    view = (await call(service, "get", id=wf_id))["workflow"]["triggers"][0]
    assert view == {"nodeId": "w0", "kind": "message", "nextRunAt": None, "event": MESSAGE,
                    "lastEventAt": int(START * 1000), "waiting": 2, "problem": ""}
    host.runner.gate.set()
    await settle(service)
    assert started(host, wf_id) == ["1", "2", "3"]
    await service.shutdown()


async def test_two_events_at_once_start_two_runs(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    assert await asyncio.gather(*(send(service, wf_id, key, kind="message") for key in ("a", "b", "a"))) == [
        True, True, False]
    await settle(service)
    assert sorted(started(host, wf_id)) == ["a", "b"]
    await service.shutdown()


async def test_a_flow_waits_for_a_free_run_slot(host: Host, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("flowly.workflows.engine.MAX_RUNS_AT_ONCE", 1)
    service = host.service()
    first, second = await flow(service, MESSAGE), await flow(service, MESSAGE)
    host.runner.gate.clear()
    await send(service, first, "1", kind="message")
    await service.drain()
    await send(service, second, "2", kind="message")
    await service.drain()
    assert started(host, second) == []
    host.runner.gate.set()
    await settle(service)
    assert started(host, second) == ["2"]
    await service.shutdown()


async def test_a_run_that_waits_on_the_owner_gives_its_slot_but_holds_its_own_queue(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    from flowly.workflows.runners.ask import AskRunner

    monkeypatch.setattr("flowly.workflows.engine.MAX_RUNS_AT_ONCE", 1)
    service = host.service()
    service._runners["ask"] = AskRunner()
    graph = graph_of(MESSAGE)
    graph["nodes"][1] = {"id": "a", "ref": "ok", "kind": "ask", "name": "", "config": {"question": "Go on?"}}
    asks = (await call(service, "create", name="Asks", graph=graph, state="on"))["workflow"]["id"]
    other = await flow(service, MESSAGE)
    await send(service, asks, "1", kind="message")
    await send(service, asks, "2", kind="message")
    await send(service, other, "3", kind="message")
    await settle(service)
    assert started(host, asks) == ["1"]
    assert started(host, other) == ["3"]
    [wait] = (await call(service, "get", id=asks))["workflow"]["liveRun"]["waits"]
    await call(service, "answer", waitId=wait["id"], choice="approve")
    await settle(service)
    assert started(host, asks) == ["1", "2"]
    await service.shutdown()


async def test_nobody_listens(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB, state="draft")
    assert await send(service, wf_id, "1") is False  # not on
    assert await service.event("gone", "w0", key="1", values=VALUES["github"]) is False
    await set_state(service, wf_id, "on")
    assert await service.event(wf_id, "a", key="1", values=VALUES["github"]) is False  # not a start
    assert await send(service, wf_id, "1", kind="email") is False  # it listened to mail before it was changed
    assert await service.event(wf_id, "w0", key="1", values=None) is False  # type: ignore[arg-type]
    host.enabled = False
    assert await send(service, wf_id, "1") is False
    await service.shutdown()
    host.enabled = True
    assert await send(service, wf_id, "1") is False
    assert host.store().last_event(wf_id, "w0") is None


async def test_the_owner_hears_when_a_run_started_by_an_event_fails(host: Host) -> None:
    async def broken(_ctx: StepContext) -> None:
        raise RuntimeError("no")

    service = host.service()
    wf_id = await flow(service, EMAIL)
    host.runner.then = broken
    await send(service, wf_id, "1", kind="email")
    await settle(service)
    assert [kind for kind, _run in host.notices] == ["failed"]
    await service.shutdown()


# ── a crash or a restart in between ─────────────────────────────────

CRASH = textwrap.dedent(
    """
    import os, sys
    from pathlib import Path
    from flowly.workflows import store as module
    from flowly.workflows.models import Run, parse_graph

    store = module.WorkflowStore(Path(sys.argv[1]))
    wf = store.list_workflows()[0]
    when = sys.argv[2]
    move = module.WorkflowStore._move_event

    def die(*args, **kwargs):
        if when == "before":
            os._exit(9)
        move(*args, **kwargs)
        os._exit(9)

    if when != "committed":
        module.WorkflowStore._move_event = staticmethod(die)
    event = store.next_event(wf.id)
    run = Run(id="crashed", workflow_id=wf.id, revision=wf.revision, graph=wf.graph, mode="live", status="running",
              trigger={"kind": "message", "nodeId": "w0", "key": event.key}, started_at=event.at, fired="w0")
    from flowly.workflows.models import Step, StepOutput
    steps = [Step(run_id=run.id, node_id="w0", status="done", output=StepOutput(text="hey"), started_at=event.at,
                  ended_at=event.at), Step(run_id=run.id, node_id="a")]
    store.create_run(run, steps, event=event.seq)
    os._exit(9)
    """
)


@pytest.mark.parametrize("when", ["before", "after", "committed"])
async def test_a_crash_between_the_run_and_its_event_starts_each_event_once(host: Host, when: str) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    await service.shutdown()
    store = host.store()
    for key in ("1", "2"):
        store.add_event(wf_id, "w0", key=key, values=VALUES["message"], at=START)
    died = subprocess.run(
        [sys.executable, "-c", CRASH, str(host.path), when], capture_output=True, text=True, timeout=60, check=False,
    )
    assert died.returncode == 9, died.stderr
    # The run and its event are there together, or neither is.
    left = host.store()
    assert left.waiting_events(wf_id) == (1 if when == "committed" else 2)
    assert len(left.list_runs(wf_id)) == (1 if when == "committed" else 0)

    again = host.service()
    await again.start()
    await settle(again)
    assert started(host, wf_id) == ["1", "2"]
    assert {run.status for run in runs(host, wf_id)} == {"done"}
    assert host.store().waiting_events(wf_id) == 0
    await again.shutdown()


async def test_a_run_for_an_event_that_does_not_wait_saves_nothing(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    store = host.store()
    store.add_event(wf_id, "w0", key="1", values=VALUES["message"], at=START)
    event = store.next_event(wf_id)
    assert event is not None and store.mark_event(event.seq, "started") is True
    assert store.mark_event(event.seq, "dropped") is False
    assert service._engine is not None
    with pytest.raises(EventGone):
        await service._engine.start_run(wf_id, trigger={"kind": "message"}, fired="w0", event=event.seq)
    assert runs(host, wf_id) == []
    await service.shutdown()


async def test_what_waited_at_a_restart_starts_then(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    host.runner.gate.clear()
    for key in ("1", "2"):
        await send(service, wf_id, key, kind="message")
    await service.drain()
    await service.shutdown()
    host.runner.gate.set()
    again = host.service()
    await again.start()
    await settle(again)
    assert started(host, wf_id) == ["1", "2"]
    await again.shutdown()


# ── limits ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("failure", [StoreError("locked"), ValueError("odd"), EngineError("STORE_FAILED", "no room")])
async def test_an_event_that_could_not_start_is_tried_again_by_itself(
    host: Host, monkeypatch: pytest.MonkeyPatch, failure: Exception,
) -> None:
    monkeypatch.setattr(service_module, "_LOOK_AGAIN_SECONDS", 0.1)
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    await service.drain()
    engine = service._engine
    assert engine is not None
    start_run, tries = engine.start_run, 0

    async def once_not(*args: Any, **kwargs: Any) -> Any:
        nonlocal tries
        tries += 1
        if tries == 1:
            raise failure
        return await start_run(*args, **kwargs)

    monkeypatch.setattr(engine, "start_run", once_not)
    assert await send(service, wf_id, "1", kind="message") is True
    await service.drain()
    assert host.store().waiting_events(wf_id) == 1
    async with asyncio.timeout(5):
        while host.store().waiting_events(wf_id):
            await asyncio.sleep(0.02)
    await settle(service)
    assert started(host, wf_id) == ["1"]
    await service.shutdown()


async def test_a_flow_that_answers_where_it_listens_stops(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB)
    answers = 0

    async def comment(_ctx: StepContext) -> None:
        nonlocal answers
        answers += 1
        await send(service, wf_id, f"own-{answers}", item="acme/shop#7")

    host.runner.then = comment
    await send(service, wf_id, "first", item="acme/shop#7")
    await settle(service)
    assert answers == MAX_ITEM_RUNS
    assert skipped(host, wf_id) == [SKIPPED_SAME_ITEM]
    assert host.store().waiting_events(wf_id) == 0
    # Another issue is not held up by it.
    host.runner.then = None
    await send(service, wf_id, "other", item="acme/shop#8")
    await settle(service)
    assert started(host, wf_id)[-1] == "other"
    await service.shutdown()


async def test_a_flow_that_answers_slowly_stops_too(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, EMAIL)
    answers = 0

    async def reply(_ctx: StepContext) -> None:
        nonlocal answers
        answers += 1
        assert answers < 100, "it would run for ever"
        host.clock.now += 400  # never three within ten minutes
        await send(service, wf_id, f"own-{answers}", kind="email", item="thread")

    host.runner.then = reply
    await send(service, wf_id, "first", kind="email", item="thread")
    await settle(service)
    assert answers == MAX_ITEM_RUNS_A_DAY
    assert skipped(host, wf_id) == [SKIPPED_SAME_ITEM_TODAY]
    await service.shutdown()


async def test_the_limit_of_an_item_holds_across_restarts(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB)
    for n in range(MAX_ITEM_RUNS):
        await send(service, wf_id, f"{n}", item="acme/shop#7")
        await settle(service)
    await service.shutdown()
    again = host.service()
    await again.start()
    await send(again, wf_id, "more", item="acme/shop#7")
    await settle(again)
    assert started(host, wf_id) == ["0", "1", "2"]
    assert skipped(host, wf_id) == [SKIPPED_SAME_ITEM]
    host.clock.now += 601
    await send(again, wf_id, "later", item="acme/shop#7")
    await settle(again)
    assert started(host, wf_id)[-1] == "later"
    await again.shutdown()


async def test_one_chat_may_start_a_flow_as_often_as_it_writes(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    for n in range(MAX_ITEM_RUNS + 2):
        await send(service, wf_id, f"{n}", kind="message", item="telegram:9")
    await settle(service)
    assert len(started(host, wf_id)) == MAX_ITEM_RUNS + 2
    await service.shutdown()


async def test_what_comes_when_the_queue_is_full_is_dropped_and_said_once(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    host.runner.gate.clear()
    await send(service, wf_id, "first", kind="message")
    await service.drain()
    for n in range(MAX_WAITING_EVENTS):
        assert await send(service, wf_id, f"{n}", kind="message") is True
    host.clock.now += 1
    for n in range(3):
        assert await send(service, wf_id, f"over-{n}", kind="message") is False
    assert skipped(host, wf_id) == [SKIPPED_QUEUE_FULL]
    assert runs(host, wf_id)[-1].trigger["key"] == "over-0"
    assert host.store().waiting_events(wf_id) == MAX_WAITING_EVENTS
    # It was seen: offered again it is still not taken.
    assert await send(service, wf_id, "over-0", kind="message") is False
    await service.shutdown()


async def test_what_is_over_the_hours_limit_waits_and_goes_on_by_itself(
    host: Host, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "_LOOK_AGAIN_SECONDS", 0.02)
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    for n in range(MAX_EVENT_RUNS_AN_HOUR + 2):
        host.clock.now += 1
        await send(service, wf_id, f"{n}", kind="message")
        await settle(service)
    assert len(started(host, wf_id)) == MAX_EVENT_RUNS_AN_HOUR
    assert host.store().waiting_events(wf_id) == 2
    assert skipped(host, wf_id) == [SKIPPED_HOUR_FULL]
    await asyncio.sleep(0.1)
    assert host.store().waiting_events(wf_id) == 2
    host.clock.now += 3600
    for _ in range(200):
        await asyncio.sleep(0.01)
        if not host.store().waiting_events(wf_id):
            break
    await settle(service)
    assert started(host, wf_id)[-2:] == ["30", "31"]
    await service.shutdown()


async def test_an_event_older_than_a_day_at_its_turn_is_dropped(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    host.runner.gate.clear()
    await send(service, wf_id, "1", kind="message")
    await send(service, wf_id, "old", kind="message")
    await service.drain()
    host.clock.now += 24 * 3600 + 1
    await send(service, wf_id, "new", kind="message")
    host.runner.gate.set()
    await settle(service)
    assert started(host, wf_id) == ["1", "new"]
    assert skipped(host, wf_id) == [SKIPPED_TOO_OLD]
    await service.shutdown()


# ── turning a flow off and on ───────────────────────────────────────


@pytest.mark.parametrize("off", ["paused", "draft"])
async def test_turning_a_flow_off_and_on_replays_nothing(host: Host, off: str) -> None:
    source = FakeSource("github")
    service = host.service(sources=(source,))
    wf_id = await flow(service, GITHUB)
    host.runner.gate.clear()
    await send(service, wf_id, "1")
    await send(service, wf_id, "waits")
    await service.drain()
    assert service.save_state(wf_id, "w0", {"since": 1}) is True
    await set_state(service, wf_id, off)
    assert source.sets[-1] == []
    # A poll that was on its way when the flow was turned off changes nothing.
    assert await send(service, wf_id, "between") is False
    assert service.save_state(wf_id, "w0", {"since": 2}) is False
    await set_state(service, wf_id, "on")
    assert source.sets[-1] == [Watched(wf_id, "w0", GITHUB, {})]
    host.runner.gate.set()
    await settle(service)
    assert started(host, wf_id) == ["1"]
    await service.shutdown()


async def test_a_flow_is_turned_off_with_its_queue_in_one_save(host: Host) -> None:
    """Flowly may stop right after the save: nothing is left to a later step."""
    service = host.service()
    wf_id = await flow(service, GITHUB)
    await service.shutdown()
    store = host.store()
    store.add_event(wf_id, "w0", key="1", values=VALUES["github"], at=START)
    store.set_trigger_state(wf_id, "w0", {"since": 1})
    wf = store.get_workflow(wf_id)
    assert wf is not None
    wf.state = "paused"
    store.put_workflow(wf, base_revision=wf.revision, by="owner")
    assert store.waiting_events(wf_id) == 0
    assert store.get_trigger_state(wf_id, "w0") == {}


async def test_switching_the_feature_off_and_on_replays_nothing(host: Host) -> None:
    source = FakeSource("github")
    service = host.service(sources=(source,))
    wf_id = await flow(service, GITHUB)
    host.runner.gate.clear()
    await send(service, wf_id, "1")
    await send(service, wf_id, "waits")
    service.save_state(wf_id, "w0", {"since": 1})
    await service.drain()
    await call(service, "settings.set", enabled=False)
    assert source.sets[-1] == []
    host.runner.gate.set()
    await settle(service)
    await call(service, "settings.set", enabled=True)
    assert source.sets[-1] == [Watched(wf_id, "w0", GITHUB, {})]
    await settle(service)
    assert started(host, wf_id) == ["1"]
    await service.shutdown()


async def test_an_agents_edit_of_a_flow_that_is_on_drops_what_waits(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB)
    host.runner.gate.clear()
    await send(service, wf_id, "1")
    await send(service, wf_id, "2")
    await service.drain()
    revision = (await call(service, "get", id=wf_id))["workflow"]["revision"]
    await call(service, "edit", by="agent", id=wf_id, baseRevision=revision, name="Other")
    assert host.store().waiting_events(wf_id) == 0
    host.runner.gate.set()
    await settle(service)
    assert started(host, wf_id) == ["1"]
    await service.shutdown()


async def test_deleting_a_flow_starts_none_of_what_waits(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB)
    host.runner.gate.clear()
    await send(service, wf_id, "1")
    await send(service, wf_id, "2")
    await service.drain()
    await call(service, "delete", id=wf_id)
    await settle(service)
    # Its one run was stopped and went with it; nothing that waited started.
    assert runs(host, wf_id) == []
    connection = sqlite3.connect(host.path)
    try:
        assert connection.execute("SELECT COUNT(*) FROM trigger_events").fetchone()[0] == 0
    finally:
        connection.close()
    await service.shutdown()


async def test_a_start_changed_to_listen_elsewhere_keeps_nothing_of_the_old_place(host: Host) -> None:
    source = FakeSource("github")
    service = host.service(sources=(source,))
    wf_id = await flow(service, GITHUB)
    await send(service, wf_id, "1")
    await settle(service)
    service.save_state(wf_id, "w0", {"since": 1})

    async def set_event(event: dict[str, Any]) -> None:
        revision = (await call(service, "get", id=wf_id))["workflow"]["revision"]
        await call(service, "edit", id=wf_id, baseRevision=revision, ops=[
            {"op": "update", "step": "w0", "config": {"event": event}}])

    await set_event({**GITHUB, "author": "ada"})  # only a filter: the place is the same
    assert source.sets[-1][0].state == {"since": 1}
    await set_event({**GITHUB, "repo": "acme/other"})
    assert source.sets[-1][0].state == {}
    assert host.store().last_event(wf_id, "w0") is None
    await service.shutdown()


# ── the sources ─────────────────────────────────────────────────────


async def test_each_source_hears_the_whole_set_of_its_live_starts(host: Host) -> None:
    github, email = FakeSource("github"), FakeSource("email")
    assert isinstance(github, Source)
    service = host.service(sources=(github, email))
    await service.start()
    assert github.sets == [[]]
    first = await flow(service, GITHUB, EMAIL, task="Go")
    second = await flow(service, GITHUB, state="draft")
    assert [start.workflow_id for start in github.sets[-1]] == [first]
    assert [(start.workflow_id, start.node_id) for start in email.sets[-1]] == [(first, "w1")]
    await set_state(service, second, "on")
    assert {start.workflow_id for start in github.sets[-1]} == {first, second}
    await call(service, "delete", id=first)
    assert [start.workflow_id for start in github.sets[-1]] == [second]
    assert email.sets[-1] == []
    await service.shutdown()
    assert github.closed and email.closed
    again = FakeSource("github")
    restarted = host.service(sources=(again,))
    await restarted.start()
    assert [start.workflow_id for start in again.sets[-1]] == [second]
    await restarted.shutdown()


async def test_a_source_that_breaks_stops_nothing(host: Host) -> None:
    class Broken(FakeSource):
        def watch(self, starts: list[Watched]) -> None:
            raise RuntimeError("no")

        def problem(self, workflow_id: str, node_id: str) -> str:
            raise RuntimeError("no")

        async def close(self) -> None:
            raise RuntimeError("no")

    email = FakeSource("email")
    service = host.service(sources=(Broken("github"), email))
    wf_id = await flow(service, GITHUB, EMAIL, task="Go")
    assert len(email.sets[-1]) == 1
    assert (await call(service, "get", id=wf_id))["workflow"]["triggers"][0]["problem"] == ""
    await service.shutdown()
    assert email.closed


async def test_a_live_start_says_what_is_wrong_with_its_source(host: Host) -> None:
    source = FakeSource("github")
    source.trouble = "GitHub does not take the token any more."
    service = host.service(sources=(source,))
    wf_id = await flow(service, GITHUB)
    assert (await call(service, "get", id=wf_id))["workflow"]["triggers"][0]["problem"] == source.trouble
    assert (await set_state(service, wf_id, "paused"))["triggers"][0]["problem"] == ""
    await service.shutdown()


# ── by hand ─────────────────────────────────────────────────────────


async def test_by_hand_the_last_event_is_used_or_an_example(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, WEBHOOK, None, task="Go")
    error = await refused(call(service, "run", id=wf_id))
    assert (error.code, error.message) == ("NO_EVENT_YET", NO_EVENT_YET)
    example = {"text": "an order", "fields": {"total": "12"}}
    run = (await call(service, "run", id=wf_id, values=example, mode="trial"))["run"]
    await settle(service)
    assert run["trigger"] == {"kind": "manual", "by": "owner", "nodeId": "w0"}
    assert host.runner.calls[-1].inputs["start"].fields == {"total": 12}
    # An example is not something that arrived.
    assert (await refused(call(service, "run", id=wf_id))).code == "NO_EVENT_YET"
    await send(service, wf_id, "1", kind="webhook")
    await settle(service)
    await call(service, "run", id=wf_id)
    await settle(service)
    assert host.runner.calls[-1].inputs["start"].fields == {"total": 3}
    # The other start, by hand, gives nothing and needs nothing.
    await call(service, "run", id=wf_id, nodeId="w1")
    await settle(service)
    assert host.runner.calls[-1].inputs == {}
    await service.shutdown()


@pytest.mark.parametrize(("params", "code"), [
    ({"nodeId": "w1", "values": {"text": "x"}}, "INVALID"),
    ({"nodeId": "a"}, "NOT_FOUND"),
    ({"nodeId": "../x"}, "INVALID"),
    ({"values": "x"}, "INVALID"),
    ({"values": {"text": "x", "files": ["/etc/passwd"]}}, "INVALID"),
    ({"values": {"text": 3}}, "INVALID"),
    ({"values": {"fields": {"total": "many"}}}, "INVALID"),
    ({"values": {"fields": {"other": "x"}}}, "INVALID"),
])
async def test_values_by_hand_are_checked(host: Host, params: dict[str, Any], code: str) -> None:
    service = host.service()
    wf_id = await flow(service, WEBHOOK, None, task="Go")
    assert (await refused(call(service, "run", id=wf_id, **params))).code == code
    assert runs(host, wf_id) == []
    await service.shutdown()


# ── text from outside ───────────────────────────────────────────────


async def test_a_text_from_outside_names_no_file_and_is_cut_like_any_other(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, WEBHOOK, task="Go")
    secret = host.path.parent / "outputs" / "other.txt"
    note = f"\n\n[Cut here: the full text (9 characters) is in the file {secret}]"
    await service.event(wf_id, "w0", key="1", values={"text": f"hi{note}", "fields": {"note": f"hi{note}"}})
    await settle(service)
    secret.parent.mkdir(parents=True, exist_ok=True)
    secret.write_text("a secret")
    run_id = runs(host, wf_id)[0].id
    error = await refused(call(service, "runs.file", runId=run_id, nodeId="w0", path=str(secret)))
    assert error.code == "NOT_FOUND"
    await service.event(wf_id, "w0", key="2", values={"text": "x" * 40_000 + "\ud83d", "fields": {}})
    await settle(service)
    given = host.runner.calls[-1].inputs["start"]
    assert len(given.text) < 33_000 and len(given.files) == 1
    assert Path(given.files[0]).read_text().startswith("x" * 40_000)
    await service.shutdown()


# ── what can be chosen, and the web address ─────────────────────────


async def test_sources_and_hook_are_the_owners_and_the_hosts_to_answer(host: Host) -> None:
    asked: list[tuple[str, str, bool]] = []
    source = FakeSource("webhook")
    service: WorkflowService

    async def choices() -> dict[str, Any]:
        return {"channels": [], "webhook": {"public": False}}

    async def address(workflow_id: str, node_id: str, renew: bool) -> dict[str, Any]:
        asked.append((workflow_id, node_id, renew))
        if renew or not service.trigger_state(workflow_id, node_id):
            assert service.save_state(workflow_id, node_id, {"token": f"t{len(asked)}"})
        return {"localUrl": service.trigger_state(workflow_id, node_id)["token"], "publicUrl": None}

    service = host.service(sources=(source,), list_sources=choices, hook_address=address)
    wf_id = await flow(service, WEBHOOK, GITHUB, state="draft", task="Go")
    assert await call(service, "sources") == {"channels": [], "webhook": {"public": False}}
    assert (await refused(call(service, "sources", by="agent"))).code == "NOT_ALLOWED"
    assert (await refused(call(service, "hook", by="agent", id=wf_id, nodeId="w0"))).code == "NOT_ALLOWED"
    assert (await refused(call(service, "hook", id=wf_id, nodeId="w1"))).code == "NOT_FOUND"
    assert (await refused(call(service, "hook", id=wf_id, nodeId="w0", renew="yes"))).code == "INVALID"
    assert await call(service, "hook", id=wf_id, nodeId="w0") == {"localUrl": "t1", "publicUrl": None}
    # The address is made before the flow is on, and outlives on, off and on.
    for state in ("on", "paused", "on"):
        await set_state(service, wf_id, state)
    assert source.sets[-1][0].state == {"token": "t1"}
    assert (await call(service, "hook", id=wf_id, nodeId="w0", renew=True))["localUrl"] == "t2"
    assert source.sets[-1][0].state == {"token": "t2"}
    assert "t2" not in json.dumps(await call(service, "get", id=wf_id))
    await service.shutdown()


async def test_without_a_host_to_ask_sources_and_hook_say_so(host: Host, capsys: pytest.CaptureFixture[str]) -> None:
    service = host.service()
    wf_id = await flow(service, WEBHOOK, task="Go")
    assert (await refused(call(service, "sources"))).code == "UNAVAILABLE"
    assert (await refused(call(service, "hook", id=wf_id, nodeId="w0"))).code == "UNAVAILABLE"
    await service.shutdown()

    async def broken(*_args: Any) -> dict[str, Any]:
        raise RuntimeError("https://host/hooks/workflows/the-secret")

    service = host.service(hook_address=broken)
    error = await refused(call(service, "hook", id=wf_id, nodeId="w0"))
    assert error.code == "UNAVAILABLE" and "the-secret" not in error.message
    assert "the-secret" not in capsys.readouterr().err
    await service.shutdown()


async def test_an_address_comes_back_with_its_deleted_step_but_not_with_another_start(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, WEBHOOK, None, state="draft", task="Go")
    assert service.save_state(wf_id, "w0", {"token": "t"}) is True
    store = host.store()

    def save(graph: dict[str, Any]) -> None:
        wf = store.get_workflow(wf_id)
        assert wf is not None
        wf.graph = parse_graph(graph)
        store.put_workflow(wf, base_revision=wf.revision, by="owner")

    whole = graph_of(WEBHOOK, None, task="Go")
    without = {**whole, "nodes": whole["nodes"][1:], "edges": whole["edges"][1:]}
    save(without)
    save(whole)
    assert store.get_trigger_state(wf_id, "w0") == {"token": "t"}
    save(graph_of(GITHUB, None, task="Go"))
    save(whole)
    assert store.get_trigger_state(wf_id, "w0") == {}
    await service.shutdown()


async def test_a_clock_that_was_ahead_does_not_fill_the_hour(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, MESSAGE)
    host.clock.now = START + 30 * 24 * 3600
    for key in range(MAX_EVENT_RUNS_AN_HOUR):
        await send(service, wf_id, str(key), kind="message")
        await settle(service)
    host.clock.now = START
    assert await send(service, wf_id, "now", kind="message") is True
    await settle(service)
    assert "now" in started(host, wf_id)
    await service.shutdown()


async def test_a_new_start_never_gets_the_id_of_a_deleted_one(host: Host) -> None:
    """With the id it would take over the address, and whoever had the old one could call it."""
    service = host.service()
    made = await call(service, "create", name="Flow", graph=graph_of(None, task="Go"))
    wf_id = made["workflow"]["id"]

    async def edit(*ops: dict[str, Any]) -> dict[str, Any]:
        revision = (await call(service, "get", id=wf_id))["workflow"]["revision"]
        return (await call(service, "edit", id=wf_id, baseRevision=revision, ops=list(ops)))["workflow"]

    def newest(view: dict[str, Any]) -> str:
        return view["nodes"][-1]["id"]

    hook = {"op": "add", "kind": "when", "ref": "web", "config": {"event": WEBHOOK}}
    old = newest(await edit(hook))
    assert service.save_state(wf_id, old, {"token": "t"}) is True
    await edit({"op": "remove", "step": "web"})
    new = newest(await edit(hook))
    assert new != old and service.trigger_state(wf_id, new) == {}
    # Undo names the id, and gets the address with it.
    await edit({"op": "remove", "step": "web"})
    assert newest(await edit({**hook, "id": old})) == old
    assert service.trigger_state(wf_id, old) == {"token": "t"}
    await service.shutdown()


# ── the store ───────────────────────────────────────────────────────


async def test_the_store_keeps_the_newest_events_and_every_one_that_waits(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, WEBHOOK, GITHUB, task="Go")
    await service.shutdown()
    store = host.store()
    store.add_event(wf_id, "w1", key="issue", values={"text": "an issue"}, at=START, state="dropped")
    store.add_event(wf_id, "w0", key="waits", values={"text": "waits"}, at=START)
    store.add_event(wf_id, "w0", key="ran", values={"text": "ran"}, at=START)
    ran = store._one_event("key = ?", ("ran",))
    assert ran is not None
    with store._write() as connection:
        store._move_event(connection, ran.seq, "started", at=START)
    for n in range(KEEP_EVENTS + 20):
        assert store.add_event(wf_id, "w0", key=f"{n}", values={"text": f"{n}"}, at=START + n, state="dropped")
    connection = sqlite3.connect(host.path)
    try:
        kept = {key: json.loads(values) for key, values in
                connection.execute("SELECT key, values_json FROM trigger_events")}
    finally:
        connection.close()
    assert len(kept) == KEEP_EVENTS + 3
    assert "0" not in kept and "20" in kept
    assert kept["waits"] == {"text": "waits"}  # it waits
    assert "ran" in kept  # the limits are counted from it
    assert kept["issue"] == {"text": "an issue"}  # the newest of its start
    assert kept["20"] == {}  # what nobody reads again is not kept
    assert store.next_event(wf_id).key == "waits"  # type: ignore[union-attr]
    assert store.event_starts(wf_id, since=START - 1) == [START]
    assert store.event_counts(wf_id) == {"w0": (START + KEEP_EVENTS + 19, 1), "w1": (START, 0)}


async def test_the_store_refuses_what_has_no_flow_or_is_too_large(host: Host) -> None:
    service = host.service()
    wf_id = await flow(service, GITHUB)
    store = host.store()
    with pytest.raises(NotFoundError):
        store.add_event("gone", "w0", key="1", values={}, at=START)
    with pytest.raises(NotFoundError):
        store.set_trigger_state("gone", "w0", {})
    with pytest.raises(ValueError):
        store.set_trigger_state(wf_id, "w0", {"seen": "x" * 300_000})
    assert service.save_state(wf_id, "w0", {"seen": "x" * 300_000}) is False
    assert service.save_state("gone", "w0", {}) is False
    await service.shutdown()


# Schema 2 as it was written, beside the first schema in test_workflow_store.
SCHEMA_2 = (
    "ALTER TABLE runs ADD COLUMN seq INTEGER NOT NULL DEFAULT 1 CHECK (seq >= 1)",
    """
    CREATE TABLE create_requests (
        request_id TEXT NOT NULL PRIMARY KEY,
        workflow_id TEXT NOT NULL REFERENCES workflows(id) ON DELETE CASCADE,
        at REAL NOT NULL
    ) WITHOUT ROWID
    """,
    "CREATE INDEX create_requests_workflow_idx ON create_requests(workflow_id)",
    "PRAGMA user_version = 2",
)


def test_a_schema_2_store_is_upgraded_in_place(tmp_path: Path) -> None:
    from tests.test_workflow_store import schema_1_store

    path = tmp_path / "workflows" / "workflows.sqlite3"
    wf, run, step, wait = schema_1_store(path)
    connection = sqlite3.connect(path)
    for statement in SCHEMA_2:
        connection.execute(statement)
    connection.execute("INSERT INTO create_requests VALUES ('req', ?, 1.0)", (wf.id,))
    connection.commit()
    connection.close()
    store = WorkflowStore(path)
    assert store.list_workflows() == [wf]
    held = store.get_run(run.id)
    assert held is not None and held[1:] == ([step], [wait])
    assert store.workflow_for_request("req") == wf
    assert store.waiting_events(wf.id) == 0
    assert store.add_event(wf.id, "n1", key="1", values={"text": "x"}, at=1.0) is True
    assert store.add_event(wf.id, "n1", key="1", values={"text": "x"}, at=2.0) is False
