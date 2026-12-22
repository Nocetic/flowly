"""One turn of an agent, from the host (flowly/workflows/turns.py).

A fake ``target_rpc`` records every call; the turn's events are pushed
through ``TurnRunner.handle_event`` the way the host's event reader would.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from flowly.profile_host_contract import ProfileHostError
from flowly.workflows.models import AnswerField, session_key
from flowly.workflows.runners.base import StepFailed
from flowly.workflows.step_binding import StepFacts, facts_from_wire
from flowly.workflows.turns import STEP_DISABLED_TOOLS, TurnResult, TurnRunner

SESSION = session_key("r1", "n2")
KEY = "wf-r1-n2-1"
FACTS = StepFacts(
    run_id="r1", node_id="n2", trial=False,
    answer=(AnswerField(name="urgent", type="yes_no"),),
)

Handler = Callable[[dict[str, Any]], Awaitable[Any]]


class FakeHost:
    """A target_rpc that answers from per-method handlers and records calls."""

    def __init__(self, profiles: tuple[str, ...] = ("default", "mail")) -> None:
        self.profiles = list(profiles)
        self.calls: list[tuple[str, str, dict[str, Any], float]] = []
        self.handlers: dict[str, Handler] = {}
        self.prepared: list[str] = []

    async def rpc(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        self.calls.append((profile, method, dict(params), timeout))
        handler = self.handlers.get(method)
        if handler is None:
            if method == "chat.abort":
                return {"ok": True, "cancelled": True}
            raise AssertionError(f"unexpected call {method}")
        return await handler(params)

    async def prepare(self, profile: str) -> None:
        self.prepared.append(profile)

    def of(self, method: str) -> list[dict[str, Any]]:
        return [params for _, name, params, _ in self.calls if name == method]


def accept(run_id: str = KEY, status: str = "accepted") -> Handler:
    async def handler(params: dict[str, Any]) -> Any:
        return {"runId": run_id, "status": status}
    return handler


def final(text: str, run_id: str = KEY, **extra: Any) -> dict[str, Any]:
    return {
        "state": "final", "runId": run_id, "sessionKey": SESSION,
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
        **extra,
    }


def delta(text: str, run_id: str = KEY) -> dict[str, Any]:
    return {"runId": run_id, "sessionKey": SESSION, "stream": "assistant", "data": {"text": text}}


def runner_for(host: FakeHost, **kwargs: Any) -> TurnRunner:
    return TurnRunner(host.rpc, profiles=lambda: list(host.profiles), **kwargs)


async def start(runner: TurnRunner, profile: str = "mail", **kwargs: Any) -> asyncio.Task[TurnResult]:
    task = asyncio.create_task(runner.run(
        profile, session_key=SESSION, message="Read the mail.", idempotency_key=KEY,
        facts=FACTS, **kwargs,
    ))
    for _ in range(50):
        await asyncio.sleep(0)
        if task.done():
            break
    return task


async def test_a_turn_returns_the_final_text() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    started: list[str] = []

    async def on_started(run_id: str) -> None:
        started.append(run_id)

    task = await start(runner, on_started=on_started)
    assert runner.handle_event("mail", "agent", delta("Do")) is True
    assert runner.handle_event("mail", "chat", final("Done.")) is True
    result = await asyncio.wait_for(task, 1)
    assert result == TurnResult(run_id=KEY, text="Done.", state="final")
    assert started == [KEY]


async def test_the_step_facts_and_origin_travel_with_chat_send() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    task = await start(runner)
    runner.handle_event("mail", "chat", final("ok"))
    await asyncio.wait_for(task, 1)
    (params,) = host.of("chat.send")
    assert params["sessionKey"] == SESSION
    assert params["message"] == "Read the mail."
    assert params["thinking"] is False
    assert params["idempotencyKey"] == KEY
    assert params["turnOrigin"] == "workflow"
    assert params["disabledTools"] == list(STEP_DISABLED_TOOLS)
    assert params["workflowStep"]["runId"] == "r1"
    assert params["workflowStep"]["nodeId"] == "n2"
    assert facts_from_wire(params["workflowStep"]) == FACTS


def test_a_step_turn_can_leave_no_background_work_behind() -> None:
    # A step may not start work the engine cannot see or stop: delegated
    # agents, code sessions, schedules, nor a background process it would
    # leave running after the step ends.
    for tool in ("spawn", "code_session", "cron", "process", "message_profile", "agent_followup"):
        assert tool in STEP_DISABLED_TOOLS
    assert len(set(STEP_DISABLED_TOOLS)) == len(STEP_DISABLED_TOOLS)


async def test_disabled_tools_may_be_given_and_no_facts_send_no_step() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    task = asyncio.create_task(runner.run(
        "mail", session_key=SESSION, message="hi", idempotency_key=KEY,
        facts=None, disabled_tools=["spawn"],
    ))
    await asyncio.sleep(0.01)
    runner.handle_event("mail", "chat", final("ok"))
    await asyncio.wait_for(task, 1)
    (params,) = host.of("chat.send")
    assert params["disabledTools"] == ["spawn"]
    assert "workflowStep" not in params


async def test_events_that_arrive_before_the_receipt_are_not_lost() -> None:
    host = FakeHost()
    runner = runner_for(host)
    claimed: list[bool] = []

    async def send(params: dict[str, Any]) -> Any:
        # The whole turn streams and ends before chat.send's answer arrives.
        claimed.append(runner.handle_event("mail", "agent", delta("Al")))
        claimed.append(runner.handle_event("mail", "chat", final("All read.")))
        return {"runId": KEY, "status": "accepted"}

    host.handlers["chat.send"] = send
    result = await asyncio.wait_for(runner.run(
        "mail", session_key=SESSION, message="Read the mail.", idempotency_key=KEY, facts=FACTS,
    ), 1)
    assert claimed == [True, True]
    assert result == TurnResult(run_id=KEY, text="All read.", state="final")


async def test_an_early_terminal_of_another_run_in_the_conversation_is_not_taken() -> None:
    host = FakeHost()
    runner = runner_for(host)

    async def send(params: dict[str, Any]) -> Any:
        # A late frame of an earlier attempt, in the same step conversation.
        runner.handle_event("mail", "chat", final("old answer", run_id="wf-r1-n2-0"))
        return {"runId": KEY, "status": "accepted"}

    host.handlers["chat.send"] = send
    task = await start(runner)
    assert not task.done()
    runner.handle_event("mail", "chat", final("new answer"))
    assert (await asyncio.wait_for(task, 1)).text == "new answer"


async def test_silence_aborts_and_fails_as_retryable() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host, inactivity_seconds=0.05)
    with pytest.raises(StepFailed) as failed:
        await asyncio.wait_for(runner.run(
            "mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS,
        ), 2)
    assert failed.value.retryable is True
    assert failed.value.reason == "The agent showed no sign of life for 0.05 seconds."
    assert host.of("chat.abort") == [{"runId": KEY, "sessionKey": SESSION}]


async def test_activity_keeps_a_long_turn_alive() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host, inactivity_seconds=0.08)
    task = await start(runner)
    loop = asyncio.get_running_loop()
    ends = loop.time() + 0.3
    flip = False
    while loop.time() < ends:
        await asyncio.sleep(0.02)
        flip = not flip
        if flip:
            # A tool step carries the conversation but no run id.
            assert runner.handle_event("mail", "tool.start", {
                "toolCallId": "c1", "name": "gmail", "args": {}, "sessionKey": SESSION,
            }) is True
        else:
            assert runner.handle_event("mail", "chat", {
                "state": "iteration_step", "runId": KEY, "sessionKey": SESSION,
            }) is True
        assert not task.done()
    runner.handle_event("mail", "chat", final("Long work done."))
    result = await asyncio.wait_for(task, 1)
    assert result.text == "Long work done."
    assert host.of("chat.abort") == []


async def test_an_open_approval_holds_the_clock() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host, inactivity_seconds=0.05)
    task = await start(runner)
    runner.handle_event("mail", "exec.approval.requested", {"id": "a1", "sessionKey": SESSION})
    await asyncio.sleep(0.2)
    assert not task.done()
    runner.handle_event("mail", "exec.approval.closed", {"id": "a1", "sessionKey": SESSION})
    with pytest.raises(StepFailed):
        await asyncio.wait_for(task, 1)


@pytest.mark.parametrize("gone", [("mail", "a1"), ("mail", "")])
async def test_an_approval_its_agent_no_longer_waits_on_lets_the_clock_run(gone: tuple[str, str]) -> None:
    """The agent went away or restarted: no close ever comes, and the step must still end."""
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host, inactivity_seconds=0.1)
    task = await start(runner)
    runner.handle_event("mail", "exec.approval.requested", {"id": "a1", "sessionKey": SESSION})
    runner.requests_gone("other")
    runner.requests_gone("mail", "another")
    await asyncio.sleep(0.25)
    assert not task.done()
    runner.requests_gone(*gone)
    with pytest.raises(StepFailed, match="no sign of life"):
        await asyncio.wait_for(task, 1)


async def test_an_open_approval_holds_the_clock_only_so_long() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host, inactivity_seconds=0.05, owner_hold_seconds=0.2)
    task = await start(runner)
    runner.handle_event("mail", "exec.approval.requested", {"id": "a1", "sessionKey": SESSION})
    await asyncio.sleep(0.1)
    assert not task.done()
    with pytest.raises(StepFailed):
        await asyncio.wait_for(task, 1)


async def test_an_agent_that_is_gone_fails_with_a_plain_sentence() -> None:
    host = FakeHost(profiles=("default",))
    host.handlers["chat.send"] = accept()
    runner = runner_for(host, prepare=host.prepare)
    with pytest.raises(StepFailed) as failed:
        await runner.run("mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS)
    assert failed.value.reason == "This agent no longer exists."
    assert failed.value.retryable is False
    assert host.calls == [] and host.prepared == []


async def test_an_agent_removed_while_the_step_starts_fails_with_the_same_sentence() -> None:
    host = FakeHost()
    runner = runner_for(host)

    async def send(params: dict[str, Any]) -> Any:
        host.profiles.remove("mail")
        raise FileNotFoundError("Profile 'mail' does not exist.")

    host.handlers["chat.send"] = send
    with pytest.raises(StepFailed) as failed:
        await runner.run("mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS)
    assert failed.value.reason == "This agent no longer exists."


async def test_an_agent_that_is_asleep_is_started_or_fails_plainly() -> None:
    # Asleep once: the runner readies it again and sends the same step again.
    host = FakeHost()
    sends = 0

    async def send_once_asleep(params: dict[str, Any]) -> Any:
        nonlocal sends
        sends += 1
        if sends == 1:
            raise ProfileHostError("PROFILE_NOT_RUNNING", "The agent is not running.")
        return {"runId": KEY, "status": "accepted"}

    host.handlers["chat.send"] = send_once_asleep
    runner = runner_for(host, prepare=host.prepare)
    task = await start(runner)
    runner.handle_event("mail", "chat", final("Awake and done."))
    assert (await asyncio.wait_for(task, 1)).text == "Awake and done."
    assert host.prepared == ["mail", "mail"]
    sent = host.of("chat.send")
    assert len(sent) == 2 and sent[0]["idempotencyKey"] == sent[1]["idempotencyKey"] == KEY

    # Never wakes: a plain sentence, never a hang.
    host = FakeHost()

    async def always_asleep(params: dict[str, Any]) -> Any:
        raise ProfileHostError("PROFILE_NOT_RUNNING", "The agent is not running.")

    host.handlers["chat.send"] = always_asleep
    runner = runner_for(host, prepare=host.prepare)
    with pytest.raises(StepFailed) as failed:
        await asyncio.wait_for(runner.run(
            "mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS,
        ), 2)
    assert failed.value.reason == (
        "The agent is stopped or could not be started. Start it, then run the step again."
    )
    assert len(host.of("chat.send")) == 2 and host.prepared == ["mail", "mail"]

    # Its owner stopped it: readying it refuses, the step says so and sends nothing.
    host = FakeHost()
    host.handlers["chat.send"] = accept()

    async def refuse(profile: str) -> None:
        host.prepared.append(profile)
        raise ProfileHostError("PROFILE_STOPPED", "This agent is stopped. Start it to use it.")

    runner = runner_for(host, prepare=refuse)
    with pytest.raises(StepFailed) as failed:
        await asyncio.wait_for(runner.run(
            "mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS,
        ), 2)
    assert failed.value.reason.startswith("The agent is stopped")
    assert host.of("chat.send") == [] and host.prepared == ["mail", "mail"]
    assert runner.handle_event("mail", "chat", final("late")) is False


async def test_a_retryable_host_error_stays_retryable() -> None:
    host = FakeHost()

    async def send(params: dict[str, Any]) -> Any:
        raise ProfileHostError("PROFILE_RPC_TIMEOUT", "The profile operation timed out.", retryable=True)

    host.handlers["chat.send"] = send
    with pytest.raises(StepFailed) as failed:
        await runner_for(host).run("mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS)
    assert failed.value.retryable is True
    assert failed.value.reason == "The profile operation timed out."


async def test_an_unexpected_error_is_never_shown_raw() -> None:
    host = FakeHost()

    async def send(params: dict[str, Any]) -> Any:
        raise RuntimeError("errno 2 /Users/someone/.flowly/secret")

    host.handlers["chat.send"] = send
    with pytest.raises(StepFailed) as failed:
        await runner_for(host).run("mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS)
    assert "/Users" not in failed.value.reason
    assert failed.value.reason == "The agent could not take the step."


async def test_a_receipt_without_a_run_id_is_refused() -> None:
    host = FakeHost()

    async def send(params: dict[str, Any]) -> Any:
        return {"status": "accepted"}

    host.handlers["chat.send"] = send
    with pytest.raises(StepFailed) as failed:
        await runner_for(host).run("mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS)
    assert failed.value.reason == "The agent did not accept the step."
    assert failed.value.retryable is True


async def test_a_receipt_of_unknown_outcome_fails_without_retry() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept(status="status_unknown")
    started: list[str] = []

    async def on_started(run_id: str) -> None:
        started.append(run_id)

    with pytest.raises(StepFailed) as failed:
        await runner_for(host).run(
            "mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS,
            on_started=on_started,
        )
    assert failed.value.retryable is False
    assert "unknown" in failed.value.reason
    assert started == []


async def test_a_completed_receipt_reads_the_reply_from_history() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept(status="completed")

    async def history(params: dict[str, Any]) -> Any:
        assert params == {"sessionKey": SESSION}
        return {"messages": [
            {"role": "user", "content": [{"type": "text", "text": "Read the mail."}]},
            {"role": "assistant", "runId": KEY, "content": [], "tool_calls": []},
            {"role": "assistant", "runId": KEY, "content": [{"type": "text", "text": "Three new."}]},
        ]}

    host.handlers["chat.history"] = history
    result = await runner_for(host).run(
        "mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS,
    )
    assert result == TurnResult(run_id=KEY, text="Three new.", state="final")


async def test_a_completed_receipt_with_no_reply_in_history_fails_plainly() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept(status="completed")

    async def history(params: dict[str, Any]) -> Any:
        return {"messages": []}

    host.handlers["chat.history"] = history
    with pytest.raises(StepFailed) as failed:
        await runner_for(host).run("mail", session_key=SESSION, message="m", idempotency_key=KEY, facts=FACTS)
    assert failed.value.reason == "The step finished, but its reply could not be read back from the agent."


async def test_terminal_states_carry_their_text() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)

    task = await start(runner)
    runner.handle_event("mail", "chat", {
        "state": "error", "runId": KEY, "sessionKey": SESSION,
        "errorMessage": "The model couldn't respond.",
    })
    assert await asyncio.wait_for(task, 1) == TurnResult(KEY, "The model couldn't respond.", "error")

    task = await start(runner)
    runner.handle_event("mail", "chat", final("partial", aborted=True))
    assert await asyncio.wait_for(task, 1) == TurnResult(KEY, "partial", "aborted")

    host.handlers["chat.send"] = accept(status="error")
    task = await start(runner)
    result = await asyncio.wait_for(task, 1)
    assert result.state == "error" and result.text


async def test_handle_event_claims_only_its_own_turns() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    assert runner.handle_event("mail", "chat", final("x")) is False
    task = await start(runner)
    assert runner.handle_event("mail", "agent", {"runId": "other", "sessionKey": "desktop:abc"}) is False
    assert runner.handle_event("default", "chat", final("not this agent")) is False
    assert runner.handle_event("mail", "agent", {"stream": "assistant"}) is False
    assert runner.handle_event("mail", "chat", "not a dict") is False  # type: ignore[arg-type]
    assert not task.done()
    runner.handle_event("mail", "chat", final("mine"))
    assert (await asyncio.wait_for(task, 1)).text == "mine"
    # A late frame of a turn this runner ran is still claimed, and changes nothing.
    assert runner.handle_event("mail", "chat", final("late", aborted=True)) is True


async def test_a_cancelled_turn_is_aborted_and_cleaned_up() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    task = await start(runner)
    assert not task.done()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert host.of("chat.abort") == [{"runId": KEY, "sessionKey": SESSION}]
    assert runner.handle_event("mail", "tool.start", {"sessionKey": SESSION, "toolCallId": "c", "name": "x"}) is False
    # The same step conversation can take a new turn at once.
    task = await start(runner)
    runner.handle_event("mail", "chat", final("again"))
    assert (await asyncio.wait_for(task, 1)).text == "again"


async def test_a_send_cancelled_in_flight_stops_its_conversation() -> None:
    host = FakeHost()
    gate = asyncio.Event()

    async def send(params: dict[str, Any]) -> Any:
        await gate.wait()
        return {"runId": KEY, "status": "accepted"}

    host.handlers["chat.send"] = send
    runner = runner_for(host)
    task = await start(runner)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # The agent may have taken the turn already: whatever runs there is stopped.
    assert host.of("chat.abort") == [{"sessionKey": SESSION}]
    assert runner.handle_event("mail", "chat", final("late")) is False


async def test_abort_stops_a_live_turn() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    task = await start(runner)
    await runner.abort("mail", KEY)
    assert host.of("chat.abort") == [{"runId": KEY, "sessionKey": SESSION}]
    assert not task.done()  # the agent's own aborted frame ends it
    runner.handle_event("mail", "chat", {"state": "aborted", "runId": KEY, "sessionKey": SESSION})
    assert (await asyncio.wait_for(task, 1)).state == "aborted"


async def test_abort_of_a_turn_on_an_agent_that_is_not_running_ends_it_here() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()

    async def not_running(params: dict[str, Any]) -> Any:
        return {"aborted": False}

    host.handlers["chat.abort"] = not_running
    runner = runner_for(host)
    task = await start(runner)
    await runner.abort("mail", KEY)
    assert (await asyncio.wait_for(task, 1)).state == "aborted"


async def test_abort_never_raises() -> None:
    host = FakeHost()

    async def broken(params: dict[str, Any]) -> Any:
        raise ProfileHostError("PROFILE_OFFLINE", "The profile runtime is offline.", retryable=True)

    host.handlers["chat.abort"] = broken
    await runner_for(host).abort("mail", "some-run")
    assert host.of("chat.abort") == [{"runId": "some-run"}]


async def test_tool_calls_reads_the_last_turn_only() -> None:
    host = FakeHost()

    def call(name: str, arguments: Any) -> dict[str, Any]:
        return {"id": f"c-{name}", "type": "function", "function": {"name": name, "arguments": arguments}}

    async def history(params: dict[str, Any]) -> Any:
        assert params == {"sessionKey": SESSION}
        return {"messages": [
            {"role": "user", "content": [{"type": "text", "text": "first"}]},
            {"role": "assistant", "content": [], "tool_calls": [call("workflow_answer", '{"urgent": false}')]},
            {"role": "tool", "tool_call_id": "c-workflow_answer", "content": "ok"},
            {"role": "assistant", "content": [{"type": "text", "text": "first done"}]},
            {"role": "user", "content": [{"type": "text", "text": "repair"}]},
            {"role": "assistant", "content": [], "tool_calls": [
                call("gmail", '{"q": "in:inbox"}'),
                call("workflow_answer", '{"urgent": true}'),
            ]},
            {"role": "tool", "tool_call_id": "c-workflow_answer", "content": "ok"},
            {"role": "user", "turnSteer": True, "content": [{"type": "text", "text": "joined"}]},
            {"role": "assistant", "content": [], "tool_calls": [
                call("workflow_answer", {"urgent": True, "reason": "boss"}),
                call("workflow_answer", "not json"),
                call("workflow_answer", "[1, 2]"),
                "garbage",
            ]},
            {"role": "assistant", "content": [{"type": "text", "text": "done"}]},
        ]}

    host.handlers["chat.history"] = history
    calls = await runner_for(host).tool_calls("mail", SESSION, "workflow_answer")
    assert calls == [{"urgent": True}, {"urgent": True, "reason": "boss"}]
    assert json.dumps(calls)  # plain data


async def test_tool_calls_of_a_conversation_with_nothing_is_empty() -> None:
    host = FakeHost()

    async def history(params: dict[str, Any]) -> Any:
        return {"messages": "nope"}

    host.handlers["chat.history"] = history
    assert await runner_for(host).tool_calls("mail", SESSION, "workflow_answer") == []


async def test_tool_calls_of_an_agent_that_is_gone_fails_plainly() -> None:
    host = FakeHost(profiles=("default",))

    async def history(params: dict[str, Any]) -> Any:
        raise FileNotFoundError("gone")

    host.handlers["chat.history"] = history
    with pytest.raises(StepFailed) as failed:
        await runner_for(host).tool_calls("mail", SESSION, "workflow_answer")
    assert failed.value.reason == "This agent no longer exists."


async def test_a_second_turn_in_a_busy_conversation_is_refused() -> None:
    host = FakeHost()
    host.handlers["chat.send"] = accept()
    runner = runner_for(host)
    task = await start(runner)
    with pytest.raises(StepFailed):
        await runner.run("mail", session_key=SESSION, message="m", idempotency_key="other", facts=FACTS)
    runner.handle_event("mail", "chat", final("first"))
    assert (await asyncio.wait_for(task, 1)).text == "first"
