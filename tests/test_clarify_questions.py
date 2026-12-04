"""Several questions in one clarify call (2026-12-04).

The agent asks up to four related questions at once; each may take one
choice or several, and the person may skip any. One request carries them all
(``questions`` on the wire); surfaces with multi-question support answer them
together, and everything else still works: a surface that knows one question
answers the first as text, a surface may answer only some, and the agent
asks again what is left. Requests that are not the clarify tool's (an MCP
form field, a screen step) keep taking one text answer only.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

import flowly.clarify.manager as manager_module
from flowly.agent.tools.clarify import ClarifyTool
from flowly.clarify.answers import ClarifyAnswerError, normalize_wire_answers, parse_answers
from flowly.clarify.manager import ClarifyManager
from flowly.clarify.questions import (
    EXTRA_QUESTION_SECONDS,
    FIRST_QUESTION_SECONDS,
    ask_questions,
    questions_from_arguments,
)
from flowly.clarify.types import ClarifyQuestion, ClarifyRequest, QuestionAnswer
from flowly.clarify.wire import clarify_to_wire


@pytest.fixture(autouse=True)
def _fresh_manager(monkeypatch):
    manager = ClarifyManager()
    monkeypatch.setattr(manager_module, "_manager", manager)
    return manager


REPORT = ClarifyQuestion("q1", "Which report?", ("Sales", "Usage"))
FORMATS = ClarifyQuestion("q2", "Which formats?", ("PDF", "CSV", "Slides"), multiple=True)
DEADLINE = ClarifyQuestion("q3", "By when?")
QUESTIONS = (REPORT, FORMATS, DEADLINE)


def _request(questions=QUESTIONS, *, request_id="r1", expires_in=30.0) -> ClarifyRequest:
    now = time.time()
    return ClarifyRequest(
        id=request_id, question=questions[0].question,
        choices=list(questions[0].choices) if questions[0].choices else None,
        session_key="desktop:main", created_at=now, expires_at=now + expires_in,
        questions=tuple(questions), question_count=len(QUESTIONS),
    )


async def _asked(manager: ClarifyManager, count: int = 1) -> list[ClarifyRequest]:
    """The requests surfaces were told about, once ``count`` have gone out."""
    seen: list[ClarifyRequest] = []
    arrived = asyncio.Event()

    async def notify(pending: ClarifyRequest) -> None:
        seen.append(pending)
        if len(seen) >= count:
            arrived.set()

    manager.add_notify_callback(notify)
    return seen, arrived


async def _until(condition, attempts: int = 200) -> None:
    for _ in range(attempts):
        if condition():
            return
        await asyncio.sleep(0.005)
    raise AssertionError("condition did not settle")


# ── the answers a surface sends ─────────────────────────────────────────────


def test_answers_name_choices_as_offered_and_words_beside_a_multiple_one():
    answers = parse_answers(_request(), [
        {"id": "q2", "selected": ["PDF", "CSV"], "text": " and a summary "},
        {"id": "q1", "selected": ["Sales"]},
        {"id": "q3", "skipped": True},
    ])
    # In the order asked, whatever order they came in.
    assert answers == (
        QuestionAnswer("q1", ("Sales",)),
        QuestionAnswer("q2", ("PDF", "CSV"), "and a summary"),
        QuestionAnswer("q3"),
    )
    assert answers[2].skipped


@pytest.mark.parametrize(("entries", "why"), [
    ([{"id": "q1", "selected": ["Marketing"]}], "not one of its options"),
    ([{"id": "q1", "selected": ["Sales", "Usage"]}], "takes one answer"),
    ([{"id": "q1", "selected": ["Sales"], "text": "or usage"}], "takes one answer"),
    ([{"id": "q3", "selected": ["Tomorrow"]}], "not one of its options"),
    ([{"id": "q1", "skipped": True, "selected": ["Sales"]}], "carries no answer"),
    ([{"id": "q1"}], "answer it or mark it skipped"),
    ([{"id": "q1", "text": "   "}], "answer it or mark it skipped"),
    ([{"id": "q1", "text": "a"}, {"id": "q1", "text": "b"}], "answered twice"),
    ([{"id": "q4", "text": "x"}], "not asked here"),
    ([{"id": "q1", "text": "x" * 4001}], "longer than"),
    ([{"id": "q2", "selected": ["PDF", "PDF"]}], "chosen twice"),
    ([], "1 to 4"),
    ("Sales", "1 to 4"),
])
def test_an_answer_the_question_cannot_take_is_refused(entries, why):
    with pytest.raises(ClarifyAnswerError, match=why):
        parse_answers(_request(), entries)


def test_a_request_without_questions_takes_text_only():
    """An MCP form field or a screen step waits for a string; answers to
    questions it never asked must not reach it."""
    form_field = ClarifyRequest(id="mcp_form_1", question="Your name?")
    with pytest.raises(ClarifyAnswerError, match="one answer as text"):
        parse_answers(form_field, [{"id": "q1", "text": "Hakan"}])


def test_a_forwarding_hop_checks_shape_alone():
    assert normalize_wire_answers([{"id": "q2", "selected": ["PDF"], "text": "  x "}, {"id": "q1", "skipped": True}]) == [
        {"id": "q2", "selected": ["PDF"], "text": "x"}, {"id": "q1", "skipped": True},
    ]
    with pytest.raises(ClarifyAnswerError):
        normalize_wire_answers([{"id": "../q1", "text": "x"}])


# ── the manager ─────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_manager_hands_the_answers_to_the_waiting_agent(_fresh_manager):
    manager = _fresh_manager
    pending = _request()
    waiting = asyncio.create_task(manager.request_and_wait(pending))
    await asyncio.sleep(0)
    assert manager.resolve("r1", answers=[{"id": "q1", "selected": ["Usage"]}]) is True
    assert await waiting == (QuestionAnswer("q1", ("Usage",)),)


@pytest.mark.asyncio
async def test_a_refused_answer_leaves_the_question_waiting(_fresh_manager):
    manager = _fresh_manager
    waiting = asyncio.create_task(manager.request_and_wait(_request()))
    await asyncio.sleep(0)
    with pytest.raises(ClarifyAnswerError):
        manager.resolve("r1", answers=[{"id": "q1", "selected": ["Nope"]}])
    with pytest.raises(ClarifyAnswerError):
        manager.resolve("r1", "Sales", answers=[{"id": "q1", "selected": ["Sales"]}])
    assert not waiting.done()
    assert manager.resolve("r1", "Sales") is True
    assert await waiting == "Sales"


@pytest.mark.asyncio
async def test_answers_to_an_unknown_request_are_not_an_error(_fresh_manager):
    assert _fresh_manager.resolve("gone", answers=[{"id": "q1", "text": "x"}]) is False


# ── asking, and asking again what is left ───────────────────────────────────


@pytest.mark.asyncio
async def test_a_card_answers_every_question_in_one_request(_fresh_manager):
    manager = _fresh_manager
    seen, arrived = await _asked(manager)
    asking = asyncio.create_task(ask_questions(manager, QUESTIONS, session_key="desktop:main"))
    await asyncio.wait_for(arrived.wait(), 1)
    manager.resolve(seen[0].id, answers=[
        {"id": "q1", "selected": ["Sales"]},
        {"id": "q2", "selected": ["PDF", "Slides"]},
        {"id": "q3", "skipped": True},
    ])
    answers = await asking
    assert len(seen) == 1
    assert answers == {
        "q1": QuestionAnswer("q1", ("Sales",)),
        "q2": QuestionAnswer("q2", ("PDF", "Slides")),
        "q3": QuestionAnswer("q3"),
    }


@pytest.mark.asyncio
async def test_a_surface_that_knows_one_question_answers_them_one_by_one(_fresh_manager):
    """An app from before multi-question support shows ``question`` and sends
    text back. That answers the first; the rest are asked again, numbered as
    before and under the same deadline."""
    manager = _fresh_manager
    seen, _ = await _asked(manager)
    asking = asyncio.create_task(ask_questions(manager, QUESTIONS, session_key="desktop:main"))
    for index, text in enumerate(("Usage", "PDF", "Friday")):
        await _until(lambda: len(seen) > index)
        assert manager.resolve(seen[index].id, text) is True
    answers = await asyncio.wait_for(asking, 2)
    assert [pending.question for pending in seen] == ["Which report?", "Which formats?", "By when?"]
    assert [[q.id for q in pending.questions] for pending in seen] == [["q1", "q2", "q3"], ["q2", "q3"], ["q3"]]
    assert {pending.question_count for pending in seen} == {3}
    assert len({pending.expires_at for pending in seen}) == 1
    assert len({pending.id for pending in seen}) == 3
    # A picked option comes back as the choice; anything else as the person's words.
    assert answers == {
        "q1": QuestionAnswer("q1", ("Usage",)),
        "q2": QuestionAnswer("q2", ("PDF",)),
        "q3": QuestionAnswer("q3", text="Friday"),
    }


@pytest.mark.asyncio
async def test_a_surface_may_answer_some_and_the_rest_are_asked_again(_fresh_manager):
    manager = _fresh_manager
    seen, _ = await _asked(manager)
    asking = asyncio.create_task(ask_questions(manager, QUESTIONS, session_key="desktop:main"))
    await asyncio.sleep(0)
    manager.resolve(seen[0].id, answers=[{"id": "q1", "skipped": True}, {"id": "q3", "text": "Monday"}])
    await _until(lambda: len(seen) > 1)
    assert [q.id for q in seen[1].questions] == ["q2"]
    assert seen[1].question == "Which formats?" and seen[1].choices == ["PDF", "CSV", "Slides"]
    manager.resolve(seen[1].id, answers=[{"id": "q2", "selected": ["CSV"]}])
    assert await asyncio.wait_for(asking, 2) == {
        "q1": QuestionAnswer("q1"),
        "q3": QuestionAnswer("q3", text="Monday"),
        "q2": QuestionAnswer("q2", ("CSV",)),
    }


@pytest.mark.asyncio
async def test_all_the_questions_share_one_deadline(_fresh_manager):
    manager = _fresh_manager
    seen, _ = await _asked(manager)
    asking = asyncio.create_task(ask_questions(manager, QUESTIONS, session_key="s", clock=lambda: 1000.0))
    await _until(lambda: seen)
    # One question has five minutes; each further one adds its share.
    assert seen[0].expires_at == 1000.0 + FIRST_QUESTION_SECONDS + 2 * EXTRA_QUESTION_SECONDS
    asking.cancel()
    await asyncio.gather(asking, return_exceptions=True)


@pytest.mark.asyncio
async def test_time_running_out_keeps_what_was_answered(_fresh_manager, monkeypatch):
    import flowly.clarify.questions as questions_module

    monkeypatch.setattr(questions_module, "FIRST_QUESTION_SECONDS", 0.3)
    monkeypatch.setattr(questions_module, "EXTRA_QUESTION_SECONDS", 0)
    manager = _fresh_manager
    seen, _ = await _asked(manager)
    asking = asyncio.create_task(ask_questions(manager, QUESTIONS, session_key="s"))
    await _until(lambda: seen)
    manager.resolve(seen[0].id, "Sales")
    # The rest are asked again, under the first request's deadline, and nobody answers.
    assert await asyncio.wait_for(asking, 2) == {"q1": QuestionAnswer("q1", ("Sales",))}
    assert len(seen) == 2 and seen[1].expires_at == seen[0].expires_at


@pytest.mark.asyncio
async def test_a_scheduled_run_asks_nobody(_fresh_manager, monkeypatch):
    monkeypatch.setattr(ClarifyManager, "_in_cron_context", staticmethod(lambda: True))
    assert await ask_questions(_fresh_manager, QUESTIONS, session_key="cron:1") == {}


@pytest.mark.asyncio
async def test_an_outcome_that_answers_nothing_new_cannot_loop():
    calls = []

    class _Stuck:
        async def request_and_wait(self, pending):
            calls.append(pending)
            return ()

    assert await ask_questions(_Stuck(), QUESTIONS, session_key="s") == {}
    assert len(calls) == 1


# ── the wire ────────────────────────────────────────────────────────────────


def test_the_wire_carries_every_question_and_the_first_for_older_surfaces():
    wire = clarify_to_wire(_request(QUESTIONS[1:], request_id="r2"))
    assert wire["question"] == "Which formats?"
    assert wire["choices"] == ["PDF", "CSV", "Slides"]
    assert wire["questionCount"] == 3
    assert wire["questions"] == [
        {"id": "q2", "number": 2, "question": "Which formats?", "choices": ["PDF", "CSV", "Slides"], "multiple": True},
        {"id": "q3", "number": 3, "question": "By when?", "choices": None, "multiple": False},
    ]


def test_a_request_without_questions_has_the_wire_it_always_had():
    pending = ClarifyRequest(id="mcp_form_1", question="Your name?", session_key="s", created_at=1.0, expires_at=2.0)
    assert clarify_to_wire(pending) == {
        "id": "mcp_form_1", "question": "Your name?", "choices": None, "sessionKey": "s",
        "createdAt": 1.0, "expiresAt": 2.0, "riskReasons": [],
    }


# ── the tool ────────────────────────────────────────────────────────────────


class _Answering:
    """A manager whose surface answers each request with ``reply(pending)``."""

    def __init__(self, reply):
        self.reply = reply
        self.asked: list[ClarifyRequest] = []

    async def request_and_wait(self, pending):
        self.asked.append(pending)
        return self.reply(pending)


async def _run_tool(monkeypatch, reply, **arguments) -> tuple[dict, list[ClarifyRequest]]:
    import flowly.agent.tools.clarify as tool_module

    manager = _Answering(reply)
    monkeypatch.setattr(tool_module, "get_clarify_manager", lambda: manager)
    out = await ClarifyTool().execute(session_key="desktop:main", **arguments)
    return json.loads(out), manager.asked


ASKED = [
    {"question": "Which report?", "choices": ["Sales", "Usage"]},
    {"question": "Which formats?", "choices": ["PDF", "CSV", "Slides"], "multiple": True},
    {"question": "By when?"},
]


@pytest.mark.asyncio
async def test_the_agent_reads_each_answer_in_the_order_it_asked(monkeypatch):
    def card(pending):
        pending.questions = pending.questions  # one card, every question
        return parse_answers(pending, [
            {"id": "q1", "selected": ["Usage"]},
            {"id": "q2", "selected": ["PDF", "CSV"], "text": "and a summary"},
            {"id": "q3", "skipped": True},
        ])

    result, asked = await _run_tool(monkeypatch, card, questions=ASKED)
    assert len(asked) == 1 and asked[0].session_key == "desktop:main"
    assert result == {
        "answers": [
            {"question": "Which report?", "choices_offered": ["Sales", "Usage"], "status": "answered", "selected": ["Usage"]},
            {"question": "Which formats?", "choices_offered": ["PDF", "CSV", "Slides"], "multiple": True,
             "status": "answered", "selected": ["PDF", "CSV"], "typed": "and a summary"},
            {"question": "By when?", "choices_offered": None, "status": "skipped"},
        ],
        "note": "Proceed on your best judgement for the questions without an answer, and say what you assumed.",
    }


@pytest.mark.asyncio
async def test_unanswered_questions_say_so(monkeypatch):
    result, _ = await _run_tool(monkeypatch, lambda pending: None, questions=ASKED[:2])
    assert [entry["status"] for entry in result["answers"]] == ["no_answer", "no_answer"]
    assert "note" in result


@pytest.mark.asyncio
async def test_one_question_still_reads_back_as_it_always_has(monkeypatch):
    """Surfaces read an answered question from the call's ``question`` and the
    result's ``user_response``; a single question keeps that shape, and its
    request carries ``questions`` so a new surface can offer to skip it."""
    result, asked = await _run_tool(monkeypatch, lambda pending: "Usage", question="Which report?", choices=["Sales", "Usage"])
    assert result == {"question": "Which report?", "choices_offered": ["Sales", "Usage"], "user_response": "Usage"}
    assert [q.id for q in asked[0].questions] == ["q1"]

    skipped, _ = await _run_tool(
        monkeypatch, lambda pending: parse_answers(pending, [{"id": "q1", "skipped": True}]),
        question="Which report?", choices=["Sales", "Usage"],
    )
    assert skipped["user_response"] is None and skipped["skipped"] is True and "note" in skipped


@pytest.mark.parametrize(("arguments", "why"), [
    ({"question": "One?", "questions": ASKED}, "not both"),
    ({"questions": ASKED + ASKED[:2]}, "at most 4 questions"),
    ({"questions": []}, "at least one"),
    ({"questions": [{"question": "Pick", "choices": ["A"], "multiple": True}]}, "at least two choices"),
    ({"questions": [{"question": "Pick", "choices": ["A", "B", "C", "D", "E"]}]}, "at most 4 choices"),
    ({"questions": [{"choices": ["A", "B"]}]}, "has no question"),
    ({"questions": ["Which one?"]}, "must be an object"),
    ({}, "question is required"),
])
@pytest.mark.asyncio
async def test_questions_the_tool_cannot_ask_are_sent_back_to_the_agent(monkeypatch, arguments, why):
    import flowly.agent.tools.clarify as tool_module

    monkeypatch.setattr(tool_module, "get_clarify_manager", lambda: pytest.fail("nothing is asked"))
    out = await ClarifyTool().execute(**arguments)
    assert out.startswith("Error") and why in out


def test_questions_keep_their_order_and_a_choice_offered_twice_counts_once():
    questions = questions_from_arguments([
        {"question": " Which? ", "choices": ["A", " A ", "B", ""], "multiple": True},
        {"question": "Why?", "multiple": "yes"},
    ])
    assert questions == (
        ClarifyQuestion("q1", "Which?", ("A", "B"), multiple=True),
        ClarifyQuestion("q2", "Why?", None, multiple=False),
    )


# ── every place an answer comes in ──────────────────────────────────────────


def _fake_ws():
    ws = MagicMock()
    ws.closed = False
    ws.send_json = AsyncMock()
    return ws


@pytest.mark.asyncio
async def test_the_gateway_takes_answers_and_refuses_a_wrong_one(_fresh_manager, monkeypatch, tmp_path):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    from flowly.gateway.server import GatewayServer

    server = GatewayServer(host="127.0.0.1", port=0, on_chat_message=AsyncMock())
    waiting = asyncio.create_task(_fresh_manager.request_and_wait(_request()))
    await asyncio.sleep(0)

    ws = _fake_ws()
    await server._ws_rpc_clarify_resolve(ws, "rpc1", {"id": "r1", "answers": [{"id": "q1", "selected": ["Nope"]}]})
    refused = ws.send_json.await_args.args[0]
    assert refused["error"]["code"] == "INVALID_REQUEST" and "not one of its options" in refused["error"]["message"]
    assert not waiting.done()

    await server._ws_rpc_clarify_resolve(ws, "rpc2", {"id": "r1", "answers": [{"id": "q1", "selected": ["Sales"]}]})
    assert ws.send_json.await_args.args[0]["result"] == {"ok": True}
    assert await waiting == (QuestionAnswer("q1", ("Sales",)),)


@pytest.mark.asyncio
async def test_the_relay_takes_answers_and_refuses_a_wrong_one(_fresh_manager):
    from flowly.bus.queue import MessageBus
    from flowly.channels.web import WebChannel
    from flowly.config.schema import WebChannelConfig

    channel = WebChannel(config=WebChannelConfig(enabled=True), bus=MessageBus())
    sent: list[dict] = []
    ws = AsyncMock()

    async def send(payload):
        sent.append(json.loads(payload))

    ws.send = send
    waiting = asyncio.create_task(_fresh_manager.request_and_wait(_request()))
    await asyncio.sleep(0)

    async def resolve(answers):
        await channel._handle_rpc(ws, {
            "method": "agent.clarify.resolve", "id": "rpc", "sessionId": "relay-1",
            "params": {"id": "r1", "answers": answers},
        })
        return sent[-1]

    refused = await resolve([{"id": "q2", "selected": ["Word"]}])
    assert refused["error"]["code"] == "INVALID" and "not one of its options" in refused["error"]["message"]
    assert not waiting.done()
    assert (await resolve([{"id": "q2", "selected": ["PDF", "CSV"]}]))["result"] == {"ok": True}
    assert await waiting == (QuestionAnswer("q2", ("PDF", "CSV")),)


@pytest.mark.asyncio
async def test_voice_answers_or_skips_one_question(_fresh_manager, monkeypatch):
    import flowly.profile as profiles
    from flowly.agent.run_abort import RunAbortController
    from flowly.live_voice.requests import pending_requests, respond
    from flowly.live_voice.sessions import VoiceError

    monkeypatch.setattr(profiles, "ensure_profile_bot_id", lambda _: SimpleNamespace(bot_id="agent-1"))
    scope = {"sessionKey": "desktop:voice-work:c_report", "runId": "worker-1", "expectedBotId": "agent-1"}
    pending = _request()
    pending.session_key = scope["sessionKey"]
    seen, _ = await _asked(_fresh_manager)
    waiting = asyncio.create_task(
        RunAbortController().run_cancellable("worker-1", lambda: _fresh_manager.request_and_wait(pending)))
    await _until(lambda: seen)
    wire = pending_requests(scope)["requests"][0]
    assert [q["id"] for q in wire["questions"]] == ["q1", "q2", "q3"]
    params = {**scope, "requestId": "r1", "requestRevision": wire["requestRevision"], "requestType": "clarify"}

    with pytest.raises(VoiceError) as refused:
        respond({**params, "answers": [{"id": "q1", "text": "x", "skipped": True}]})
    assert refused.value.code == "INVALID_PARAMS"
    assert respond({**params, "answers": [{"id": "q1", "skipped": True}]})["status"] == "applied"
    assert await waiting == (QuestionAnswer("q1"),)


@pytest.mark.asyncio
async def test_a_group_room_shows_the_questions_and_forwards_the_answers(tmp_path: Path):
    from flowly.profile_host_contract import ProfileHostError
    from flowly.profile_rooms import ProfileRoomService

    calls: list[tuple[str, str, dict[str, Any]]] = []

    async def rpc(profile: str, method: str, params: dict[str, Any], _timeout: float):
        calls.append((profile, method, params))
        return {"runId": "run-1"} if method == "chat.send" else {"ok": True}

    service = ProfileRoomService(
        target_rpc=rpc, profile_directory=lambda: ["default", "writer"], on_event=None,
        store_path=tmp_path / "rooms.json",
    )
    room = await service.create("Council", ["default", "writer"])
    await service.send(room["id"], "@writer plan it")
    for _ in range(100):
        if service._runs.get(room["id"]):
            break
        await asyncio.sleep(0.01)
    wire = clarify_to_wire(_request(request_id="question-1"))
    await service.handle_profile_event("writer", "agent.clarify.requested", {
        **wire, "sessionKey": f"desktop:profile-room:{room['id']}", "runId": "run-1",
    })
    [attention] = [item["request"] for item in (await service.get(room["id"]))["attentions"]]
    assert attention["questionCount"] == 3
    assert attention["questions"] == wire["questions"]

    with pytest.raises(ProfileHostError) as refused:
        await service.resolve_clarify(room["id"], "question-1", None, [{"id": "q1"}])
    assert refused.value.code == "INVALID_PARAMS"
    await service.resolve_clarify(room["id"], "question-1", None, [{"id": "q1", "selected": ["Sales"]}])
    assert calls[-1] == ("writer", "agent.clarify.resolve", {"id": "question-1", "answers": [{"id": "q1", "selected": ["Sales"]}]})
    await service.stop(room["id"])
