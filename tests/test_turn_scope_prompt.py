"""The prompt does not push a lookup the turn doesn't need.

"yarın reklam çekeceğiz!" took eight memory and past-conversation searches
for what the prompt already held. The words that pushed it: "MEMORY.md is
loaded above — read it before responding", memory_search's "ALWAYS call this
before answering…", session_search's "Use PROACTIVELY…", and a discipline
block that says to keep working until the task is complete with no word on
when a message is not a task. Live behaviour is measured by
tests/test_agent_turn_scope_real.py; this pins the wording.
"""

from __future__ import annotations

from flowly.agent.context import ContextBuilder
from flowly.agent.prompt_blocks import build_discipline_block
from flowly.agent.tools.memory_search import MemorySearchTool
from flowly.agent.tools.session_search import SessionSearchTool


def test_memory_search_does_not_demand_a_search_for_what_the_prompt_holds():
    description = MemorySearchTool.description.fget(None)  # type: ignore[attr-defined]
    assert "ALWAYS" not in description
    assert "already in your prompt" in description


def test_session_search_is_for_details_not_in_context():
    description = SessionSearchTool.description.fget(None)  # type: ignore[attr-defined]
    assert "PROACTIVELY" not in description
    assert "needs no search" in description


def test_the_discipline_block_says_when_a_message_needs_no_tool():
    block = build_discipline_block()
    assert "needs no tool: reply directly" in block
    assert "stop as soon as you can answer" in block
    assert "offer it in one line" in block
    assert "is not missing" in block


def test_the_memory_section_says_to_answer_from_memory_md(tmp_path):
    prompt = ContextBuilder(tmp_path).build_system_prompt(
        memory_search_enabled=True, available_tools={"memory_search"},
    )
    assert "read it before responding" not in prompt
    assert "search only for what it doesn't hold" in prompt


def test_a_lookup_that_misses_is_retried_once_at_most():
    """A remark about an idea nobody wrote down took three search rounds, and a
    decision MEMORY.md held was searched for again to confirm it."""
    block = build_discipline_block()
    assert "try once more at most" in block
    assert "don't search to confirm" in block
    assert "rephrase once at most" in MemorySearchTool.description.fget(None)  # type: ignore[attr-defined]
    assert "it likely isn't there" in SessionSearchTool.description.fget(None)  # type: ignore[attr-defined]


def test_coming_back_to_something_is_a_follow_up_not_a_reminder(tmp_path):
    """The goals section told the agent to plan ahead for "something they will
    try tomorrow", and on "yarın reklam çekeceğiz!" it did so with a cron
    reminder the owner sees. A follow-up is the agent's own note, kept within
    the owner's limits; a reminder is only for what the owner asked."""
    prompt = ContextBuilder(tmp_path).build_system_prompt(
        available_tools={"follow_up", "objective", "cron"},
    )
    assert "not a `cron` reminder" in prompt
    without_cron = ContextBuilder(tmp_path).build_system_prompt(
        available_tools={"follow_up", "objective"},
    )
    assert "not a `cron` reminder" not in without_cron


def test_looking_back_goes_through_the_search_tools(tmp_path):
    """One turn read the memory files with exec and cat after its searches."""
    prompt = ContextBuilder(tmp_path).build_system_prompt(
        memory_search_enabled=True, available_tools={"memory_search", "exec"},
    )
    assert "not with shell commands or file reads" in prompt


def test_news_and_plans_are_not_written_to_memory():
    """With lookups capped, "We're shooting the ad tomorrow!" was written to
    memory with memory_append in two of three Grok runs. A one-off piece of
    news or tomorrow's plan is not memory; memory_append is for a lasting fact
    or rule the owner gives."""
    block = build_discipline_block()
    assert "is not written to memory" in block
    assert "lasting fact or rule" in block
