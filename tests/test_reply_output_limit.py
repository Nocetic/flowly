"""A reply that uses up its output limit is not asked for again the same way.

The main agent asks every model for the reply room its request was sized for
(automatic, or ``agents.defaults.maxOutputTokens``, within the model's window), not a provider's
built-in 4,096. A reply that still ends at the limit with nothing kept — the
room went to thinking, or to a tool-call batch the provider had to drop — gets
more room once, then a smaller step without thinking. A turn that cannot be
answered that way says so in the person's language instead of listing tools.

A reply that ends with a tool call it did not finish (the arguments stopped
mid-way, with or without a "length" stop) is the same case: the call is never
run, what the model wrote before it stays, and the call is asked for again.

A provider that refuses the limit itself (the model gives less output than was
asked for) is asked once more within the ceiling it named, and that ceiling is
kept for the model. It is never mistaken for a request too large to send.
"""

from __future__ import annotations

from typing import Any

import pytest

from flowly.agent.error_classifier import extract_output_limit_tokens, is_output_limit_rejection
from flowly.agent.loop import OUTPUT_LIMIT_REPLIES, AgentLoop
from flowly.agent.reply_budget import escalated_output_budget, reply_output_budget
from flowly.agent.tools.base import Tool
from flowly.bus.queue import MessageBus
from flowly.config.schema import Config
from flowly.providers.base import LLMErrorInfo, LLMProvider, LLMResponse, ToolCallRequest


def _cut(prompt_tokens: int = 1_000) -> LLMResponse:
    """A reply that ended at the output limit with no text and no tool call."""
    return LLMResponse(
        content=None,
        finish_reason="length",
        usage={"prompt_tokens": prompt_tokens, "completion_tokens": 4_096},
    )


class _ProbeTool(Tool):
    def __init__(self) -> None:
        self.calls = 0

    @property
    def name(self) -> str:
        return "probe"

    @property
    def description(self) -> str:
        return "Reads the article."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        self.calls += 1
        return "the article"


class _ScriptedProvider(LLMProvider):
    """Answers each call with the next scripted reply; the last one repeats.

    The reply call (``tool_choice="none"``) gets ``summary`` when one is set.
    """

    def __init__(self, replies: list[LLMResponse], summary: LLMResponse | None = None) -> None:
        super().__init__(api_key="test")
        self.replies = list(replies)
        self.summary = summary
        self.calls: list[dict[str, Any]] = []

    def get_default_model(self) -> str:
        return "test/model"

    async def chat(self, *args: Any, **kwargs: Any) -> LLMResponse:
        # The loop goes on appending to its list: keep what this call was sent.
        self.calls.append({**kwargs, "messages": list(kwargs.get("messages") or [])})
        if kwargs.get("tool_choice") == "none" and self.summary is not None:
            return self.summary
        index = sum(1 for call in self.calls if call.get("tool_choice") != "none") - 1
        return self.replies[min(index, len(self.replies) - 1)]

    @property
    def turn_calls(self) -> list[dict[str, Any]]:
        return [call for call in self.calls if call.get("tool_choice") != "none"]


class _StreamedProvider(_ScriptedProvider):
    """Streams each reply as a provider does: its text as a delta, then one
    final chunk with the finish reason (and the error text on an error)."""

    async def chat_stream(self, *args: Any, **kwargs: Any):
        reply = await self.chat(*args, **kwargs)
        text = getattr(reply, "streamed_text", None)
        if text:
            yield LLMResponse(content=text, finish_reason="")
        yield reply


def _unfinished_call(text: str | None, *, reason: str = "error") -> LLMResponse:
    """What a provider's stream ends with when the model stopped inside a tool
    call's arguments: ``text`` was streamed first, the call is dropped."""
    reply = LLMResponse(
        content="Error calling LLM: Stream returned incomplete tool arguments" if reason == "error" else None,
        finish_reason=reason,
        usage={"prompt_tokens": 1_000, "completion_tokens": 900},
        dropped_tool_calls=1,
    )
    reply.streamed_text = text  # type: ignore[attr-defined]
    return reply


def _probe_call() -> LLMResponse:
    return LLMResponse(
        content=None,
        tool_calls=[ToolCallRequest(id="call-1", name="probe", arguments={})],
        finish_reason="tool_calls",
    )


async def _run(
    tmp_path,
    monkeypatch,
    provider: _ScriptedProvider,
    *,
    config: Config | None = None,
    turn: str = "Read the article and set the day up.",
    stream: bool = False,
    error_out: dict[str, Any] | None = None,
):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    loop = AgentLoop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        main_config=config or Config(),
        soft_warn_at_iteration=0,
    )
    probe = _ProbeTool()
    loop.tools.register(probe, toolset="test")
    streamed: list[str] = []

    async def on_text(text: str) -> None:
        streamed.append(text)

    try:
        final_content, *_ = await loop._run_llm_tool_loop(
            messages=[
                {"role": "system", "content": "test"},
                {"role": "user", "content": turn},
            ],
            turn_content=turn,
            session_key="web:output-limit",
            tool_platform="web",
            stream_callback=on_text if stream else None,
            error_out=error_out,
        )
        budget = loop._reply_token_budget("test/model")
    finally:
        loop.stop()
    return final_content, probe, budget


# ── the budget itself ────────────────────────────────────────────────────────


def test_reply_budget_is_the_setting_within_the_window():
    # A big window: the setting decides.
    assert reply_output_budget(16_384, window=200_000, reserve=20_000) == 16_384
    assert reply_output_budget(6_000, window=200_000, reserve=20_000) == 6_000
    # A small window: a quarter of it, and never more than the reserved room.
    assert reply_output_budget(16_384, window=16_385, reserve=5_734) == 4_096
    assert reply_output_budget(16_384, window=200_000, reserve=9_000) == 9_000
    # Never a budget too small to answer with.
    assert reply_output_budget(16_384, window=2_000, reserve=512) == 512


def test_escalated_budget_doubles_within_the_room_the_window_has_left():
    assert escalated_output_budget(16_384, window=200_000, prompt_tokens=58_753, reserve=20_000) == 32_768
    # The window is nearly full: only what is left of it.
    assert escalated_output_budget(16_384, window=128_000, prompt_tokens=100_000, reserve=20_000) == 26_976
    # No more room than the reply already had: nothing to escalate to.
    assert escalated_output_budget(16_384, window=128_000, prompt_tokens=115_000, reserve=20_000) == 16_384
    # The provider reported no prompt size: the room the request reserved.
    assert escalated_output_budget(16_384, window=200_000, prompt_tokens=0, reserve=20_000) == 20_000


# ── what the main turn asks for ──────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_main_turn_asks_for_its_reply_budget(tmp_path, monkeypatch, stream):
    provider = _ScriptedProvider([LLMResponse(content="Done.")])

    final, _probe, budget = await _run(tmp_path, monkeypatch, provider, stream=stream)

    assert final == "Done."
    assert budget > 4_096
    assert provider.calls[0]["max_tokens"] == budget


@pytest.mark.asyncio
async def test_owner_limit_is_the_reply_budget(tmp_path, monkeypatch):
    config = Config()
    config.agents.defaults.max_output_tokens = 6_000
    provider = _ScriptedProvider([LLMResponse(content="Done.")])

    await _run(tmp_path, monkeypatch, provider, config=config)

    assert provider.calls[0]["max_tokens"] == 6_000


@pytest.mark.asyncio
async def test_old_saved_default_does_not_limit_the_reply(tmp_path, monkeypatch):
    """A config saved by an older version holds ``maxTokens: 8192`` that nobody
    chose. The reply is still sized automatically."""
    import json

    from flowly.config.loader import load_config

    config_file = tmp_path / "config.json"
    config_file.write_text(json.dumps({"agents": {"defaults": {"maxTokens": 8192}}}))
    provider = _ScriptedProvider([LLMResponse(content="Done.")])

    await _run(tmp_path, monkeypatch, provider, config=load_config(config_file))

    assert provider.calls[0]["max_tokens"] == 16_384


# ── a reply that used the whole budget and kept nothing ──────────────────────


@pytest.mark.asyncio
async def test_cut_reply_gets_more_room_instead_of_the_same_request(tmp_path, monkeypatch):
    provider = _ScriptedProvider([_cut(), LLMResponse(content="The day is set up.")])

    final, _probe, budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "The day is set up."
    first, second = provider.turn_calls
    assert first["max_tokens"] == budget
    assert second["max_tokens"] == 2 * budget
    # More room is the only change: the model is not told off for anything.
    assert second["messages"] == first["messages"]
    assert second.get("reasoning") is None


@pytest.mark.asyncio
async def test_second_cut_asks_for_a_smaller_step_without_thinking(tmp_path, monkeypatch):
    provider = _ScriptedProvider([_cut(), _cut(), LLMResponse(content="First step done.")])

    final, _probe, budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "First step done."
    third = provider.turn_calls[2]
    assert third["reasoning"] is False
    assert third["max_tokens"] == 2 * budget
    nudge = third["messages"][-1]
    assert nudge["role"] == "user"
    assert "output limit" in nudge["content"]


@pytest.mark.asyncio
async def test_no_room_left_in_the_window_goes_straight_to_the_smaller_step(tmp_path, monkeypatch):
    # 128,000-token window with 120,000 already in the request.
    provider = _ScriptedProvider([_cut(prompt_tokens=120_000), LLMResponse(content="Short answer.")])

    final, _probe, budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "Short answer."
    second = provider.turn_calls[1]
    assert second["max_tokens"] == budget
    assert second["reasoning"] is False


@pytest.mark.asyncio
async def test_turn_that_never_fits_says_so_after_the_tools_it_ran(tmp_path, monkeypatch):
    """The 2026-12-08 turn: tools ran, then every reply ended at the limit."""
    provider = _ScriptedProvider(
        [
            LLMResponse(content=None, tool_calls=[ToolCallRequest(id="c1", name="probe", arguments={})]),
            _cut(),
        ],
        summary=_cut(),
    )

    final, probe, _budget = await _run(tmp_path, monkeypatch, provider)

    assert probe.calls == 1
    assert final == OUTPUT_LIMIT_REPLIES["en"]
    assert "Actions completed" not in final
    # One tool call, three attempts at the reply, one reply call: no more.
    assert len(provider.turn_calls) == 4
    assert len(provider.calls) == 5


@pytest.mark.asyncio
async def test_turn_that_never_fits_speaks_the_persons_language(tmp_path, monkeypatch):
    provider = _ScriptedProvider([_cut()], summary=_cut())

    final, _probe, _budget = await _run(
        tmp_path, monkeypatch, provider,
        turn="Bu makaleyi oku ve yarınki günü benim için baştan sona planla lütfen.",
    )

    assert final == OUTPUT_LIMIT_REPLIES["tr"]


@pytest.mark.asyncio
async def test_reply_call_after_the_limit_is_short_and_without_thinking(tmp_path, monkeypatch):
    provider = _ScriptedProvider(
        [_cut()],
        summary=LLMResponse(content="I read the article; the plan is not written yet. Say continue."),
    )

    final, _probe, _budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "I read the article; the plan is not written yet. Say continue."
    reply_call = provider.calls[-1]
    assert reply_call["tool_choice"] == "none"
    assert reply_call["reasoning"] is False
    assert "output limit" in reply_call["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_empty_reply_that_did_not_hit_the_limit_is_still_just_asked_again(tmp_path, monkeypatch):
    provider = _ScriptedProvider([LLMResponse(content=None), LLMResponse(content="Here it is.")])

    final, _probe, budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "Here it is."
    first, second = provider.turn_calls
    assert second["max_tokens"] == budget
    assert second["messages"] == first["messages"]
    assert second.get("reasoning") is None


# ── a provider that refuses the limit itself ─────────────────────────────────


def _refused(text: str, status: int | None = 400) -> LLMResponse:
    return LLMResponse(
        content=f"Error calling LLM: {text}",
        finish_reason="error",
        error_info=LLMErrorInfo(status_code=status),
    )


@pytest.mark.parametrize(
    ("text", "ceiling"),
    [
        (
            "Error code: 400 - max_tokens is too large: 16384. This model supports at most "
            "4096 completion tokens, whereas you provided 16384.",
            4_096,
        ),
        (
            "max_tokens: 16384 > 8192, which is the maximum allowed number of output tokens "
            "for claude-3-5-haiku-20241022",
            8_192,
        ),
        ("Invalid max_tokens value, the valid range of max_tokens is [1, 8192]", 8_192),
        (
            "`max_tokens` must be less than or equal to `8192`, the maximum value for "
            "`max_tokens` is less than the `context_window` for this model",
            8_192,
        ),
        ("max_completion_tokens is too large: 16384. This model supports at most 16,000.", 16_000),
    ],
)
def test_output_limit_refusals_are_recognised_with_their_ceiling(text, ceiling):
    response = _refused(text)

    assert is_output_limit_rejection(response)
    assert extract_output_limit_tokens(response) == ceiling


def test_refusal_that_names_no_ceiling_is_still_an_output_limit_refusal():
    response = _refused("Invalid value for max_tokens: too large for this model.")

    assert is_output_limit_rejection(response)
    assert extract_output_limit_tokens(response) is None


@pytest.mark.parametrize(
    "response",
    [
        # The whole request does not fit: a context overflow, recovered as one.
        _refused(
            "This model's maximum context length is 16385 tokens. However, you requested "
            "20000 tokens (3616 in the messages, 16384 in the completion)."
        ),
        _refused(
            "'max_tokens' is too large: 16384. This model's maximum context length is 8192 "
            "tokens and your request has 5000 input tokens."
        ),
        _refused("Rate limit reached: max_tokens per minute exceeded", status=429),
        # The parameter is not taken at all: no other limit would be either.
        _refused(
            "Unsupported parameter: 'max_tokens' is not supported with this model. Use "
            "'max_completion_tokens' instead. (invalid_request_error)"
        ),
        _refused("Error code: 400 - invalid_request_error: max_tokens must be an integer"),
        _refused("Internal server error", status=500),
        LLMResponse(content="max_tokens is a parameter, at most 4096 for old models."),
    ],
)
def test_other_errors_are_not_output_limit_refusals(response):
    assert not is_output_limit_rejection(response)


@pytest.mark.asyncio
async def test_refused_limit_is_asked_again_within_the_ceiling_and_kept(tmp_path, monkeypatch):
    provider = _ScriptedProvider([
        _refused(
            "max_tokens is too large: 16384. This model supports at most 8192 completion "
            "tokens, whereas you provided 16384."
        ),
        LLMResponse(content="Done."),
    ])

    final, _probe, budget_after = await _run(tmp_path, monkeypatch, provider)

    assert final == "Done."
    first, second = provider.turn_calls
    assert first["max_tokens"] == 16_384
    assert second["max_tokens"] == 8_192
    assert second["messages"] == first["messages"]
    # Kept for this model: the next reply is asked for within it from the start.
    assert budget_after == 8_192


@pytest.mark.asyncio
async def test_refused_limit_is_not_learned_as_an_input_ceiling(tmp_path, monkeypatch):
    """"maximum … 8192 … tokens" in this error says nothing about the input."""
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    provider = _ScriptedProvider([
        _refused(
            "max_tokens: 16384 > 8192, which is the maximum allowed number of output tokens "
            "for this model"
        ),
        LLMResponse(content="Done."),
    ])
    loop = AgentLoop(
        bus=MessageBus(), provider=provider, workspace=tmp_path,
        main_config=Config(), soft_warn_at_iteration=0,
    )
    try:
        final_content, *_ = await loop._run_llm_tool_loop(
            messages=[{"role": "system", "content": "test"}, {"role": "user", "content": "Hi."}],
            turn_content="Hi.", session_key="web:output-limit", tool_platform="web",
        )
        observed_input_limit = loop.compaction.observed_input_limit_for("test/model")
    finally:
        loop.stop()

    assert final_content == "Done."
    assert observed_input_limit is None
    assert len(provider.calls) == 2


@pytest.mark.asyncio
async def test_refusal_without_a_ceiling_falls_back_to_the_old_limit(tmp_path, monkeypatch):
    provider = _ScriptedProvider([
        _refused("Invalid value for max_tokens: too large for this model."),
        LLMResponse(content="Done."),
    ])

    final, _probe, _budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "Done."
    assert provider.turn_calls[1]["max_tokens"] == 4_096


@pytest.mark.asyncio
async def test_cut_reply_is_not_given_more_room_than_the_models_ceiling(tmp_path, monkeypatch):
    provider = _ScriptedProvider([
        _refused("Invalid max_tokens value, the valid range of max_tokens is [1, 8192]"),
        _cut(),
        LLMResponse(content="Short answer."),
    ])

    final, _probe, _budget = await _run(tmp_path, monkeypatch, provider)

    assert final == "Short answer."
    refused, cut, smaller = provider.turn_calls
    assert cut["max_tokens"] == 8_192
    # No room above the ceiling: straight to the smaller step, no refused retry.
    assert smaller["max_tokens"] == 8_192
    assert smaller["reasoning"] is False


# ── a reply that ended inside a tool call ────────────────────────────────────


def test_streamed_reply_keeps_the_dropped_call_count():
    from flowly.providers.streamed_reply import StreamedReply

    reply = StreamedReply()
    reply.feed(LLMResponse(content="Setting up tomorrow's run.", finish_reason=""))
    reply.feed(_unfinished_call(None))

    response = reply.response()

    assert response.dropped_tool_calls == 1
    assert response.content == "Setting up tomorrow's run."
    assert response.partial_content_delivered is True


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["error", "length"])
async def test_unfinished_tool_call_after_streamed_text_is_asked_again(tmp_path, monkeypatch, reason):
    """The turn that ended in "The model couldn't respond": 174 characters of
    text reached the person, then the call's arguments stopped mid-way."""
    said = "Protocol is fully extracted. Setting up tomorrow's run."
    provider = _StreamedProvider([
        _unfinished_call(said, reason=reason),
        _probe_call(),
        LLMResponse(content="Tomorrow is set up."),
    ])
    error: dict[str, Any] = {}

    final, probe, budget = await _run(tmp_path, monkeypatch, provider, stream=True, error_out=error)

    assert final == "Tomorrow is set up."
    assert probe.calls == 1
    assert error == {}
    first, second, _third = provider.turn_calls
    # What the person already read stays in the conversation, and the model is
    # told its call did not arrive — it is not sent the same request again.
    assert second["messages"][len(first["messages"])]["role"] == "assistant"
    assert second["messages"][len(first["messages"])]["content"] == said
    nudge = second["messages"][-1]
    assert nudge["role"] == "user" and "tool call" in nudge["content"]
    assert second["max_tokens"] > budget
    assert not any("Error calling LLM" in str(m.get("content")) for m in second["messages"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", [False, True])
async def test_unfinished_tool_call_with_no_text_is_asked_again(tmp_path, monkeypatch, stream):
    provider = (_StreamedProvider if stream else _ScriptedProvider)([
        _unfinished_call(None),
        _probe_call(),
        LLMResponse(content="Done."),
    ])
    error: dict[str, Any] = {}

    final, probe, _budget = await _run(tmp_path, monkeypatch, provider, stream=stream, error_out=error)

    assert final == "Done."
    assert probe.calls == 1
    assert error == {}
    second = provider.turn_calls[1]
    assert not any("Error calling LLM" in str(m.get("content")) for m in second["messages"])
    assert "tool call" in second["messages"][-1]["content"]


@pytest.mark.asyncio
async def test_tool_call_that_never_finishes_ends_with_an_honest_reply(tmp_path, monkeypatch):
    said = "Writing the plan file now."
    provider = _StreamedProvider([_probe_call(), _unfinished_call(said)])
    error: dict[str, Any] = {}

    final, probe, _budget = await _run(tmp_path, monkeypatch, provider, stream=True, error_out=error)

    assert probe.calls == 1
    assert final == OUTPUT_LIMIT_REPLIES["en"]
    assert error == {}
    # More room, then a smaller step without thinking, then it stops asking.
    assert len(provider.turn_calls) == 4
    assert "reasoning" not in provider.turn_calls[2]
    assert provider.turn_calls[3]["reasoning"] is False
    # Each try keeps what was written and never sends two turns of one side in a row.
    roles = [m["role"] for m in provider.turn_calls[3]["messages"]]
    assert all(a != b for a, b in zip(roles, roles[1:]) if "tool" not in (a, b))
    assert [m["content"] for m in provider.turn_calls[3]["messages"]].count(said) == 2
    summary_call = provider.calls[-1]
    assert summary_call["tool_choice"] == "none"
    assert not any(
        m.get("role") == "user" and "tool call" in str(m.get("content")) and "did not" in str(m.get("content"))
        for m in summary_call["messages"][:-1]
    )


@pytest.mark.asyncio
async def test_provider_failure_without_a_dropped_call_still_ends_the_turn(tmp_path, monkeypatch):
    provider = _ScriptedProvider([
        LLMResponse(
            content="Error calling LLM: upstream connect error",
            finish_reason="error",
            error_info=LLMErrorInfo(status_code=400),
        ),
        LLMResponse(content="Done."),
    ])
    error: dict[str, Any] = {}

    final, _probe, _budget = await _run(tmp_path, monkeypatch, provider, error_out=error)

    assert final != "Done."
    assert error
