"""A knowledge-graph fact becomes memory only on the owner's word.

knowledge_graph add went straight to active memory, past the gate every
other write goes through: 19 of the owner's active memories came this way,
among them a one-off meeting and a brand line he had retired (Fable's
review, 2026-12-12). The graph stays the agent's working notes; what enters
the prompt and the owner's memory is what the owner said, as for
memory_append. A fact the owner says again later, with a quote, becomes
memory then."""
from __future__ import annotations

import pytest

from flowly.agent.hooks import HookRegistry
from flowly.agent.tools.knowledge_graph import KnowledgeGraphTool
from flowly.agent.tools.registry import ToolRegistry
from flowly.memory.coordinator import AppendGovernor, mirror_tool_write, open_memory_governance
from flowly.memory.gate import OwnerMessage
from flowly.memory.governance import STATUS_ACTIVE, STATUS_CANDIDATE, STATUS_NEEDS_REVIEW


@pytest.fixture
def agent(tmp_path):
    workspace, state = tmp_path / "workspace", tmp_path / "state"
    state.mkdir()
    facade = open_memory_governance(state, workspace)
    sessions = {"current": "telegram:owner", "owner_said": []}
    governor = AppendGovernor(facade, lambda key: [
        OwnerMessage(id=str(i), text=t) for i, t in enumerate(sessions["owner_said"])
    ])

    def hook(ctx):  # the body of AgentLoop._governance_post_tool
        from flowly.memory.dreamer import is_automation_session
        mirror_tool_write(facade, ctx.tool_name, ctx.params or {}, ctx.result or "",
                          source_session=sessions["current"],
                          auto_activate=not is_automation_session(sessions["current"]),
                          governor=governor)

    hooks = HookRegistry()
    hooks.register("post_tool_call", hook)
    tools = ToolRegistry(hooks=hooks)
    tools.register(KnowledgeGraphTool(state_dir=state))
    yield facade, tools, sessions
    facade.gov.close()


async def add(tools, subject="Hakan", predicate="founded", obj="Nocetic Limited", **extra):
    return await tools.execute("knowledge_graph", {"action": "add", "subject": subject, "predicate": predicate,
                                                  "object": obj, "subject_type": "person", **extra})


def _status(facade, text):
    [item] = [i for i in facade.gov.list_items() if i.text == text]
    return item.status


async def test_a_fact_the_owner_did_not_say_stays_in_the_graph_only(agent):
    facade, tools, _ = agent
    out = await add(tools, "Selman Kahya", "works_at", "Acme")
    assert "Fact added" in out  # the agent's working notes still work
    assert _status(facade, "Selman Kahya works at Acme") == STATUS_CANDIDATE
    assert "Acme" not in facade.kg_summary_fn()
    assert facade.review_queue() == []  # and nobody is asked about it


async def test_a_fact_the_owner_said_becomes_memory(agent):
    facade, tools, sessions = agent
    sessions["owner_said"].append("Nocetic Limited'i ben kurdum")
    await add(tools, owner_quote="Nocetic Limited'i ben kurdum")
    assert _status(facade, "Hakan founded Nocetic Limited") == STATUS_ACTIVE
    assert "Nocetic Limited" in facade.kg_summary_fn()


async def test_a_quote_the_owner_never_said_counts_for_nothing(agent):
    facade, tools, sessions = agent
    sessions["owner_said"].append("bugün hava güzel")
    await add(tools, owner_quote="Nocetic Limited'i ben kurdum")
    assert _status(facade, "Hakan founded Nocetic Limited") == STATUS_CANDIDATE


async def test_a_sensitive_fact_the_owner_stated_is_memory_at_once(agent):
    facade, tools, sessions = agent
    sessions["owner_said"].append("penisiline alerjim var")
    await add(tools, "Hakan", "allergic_to", "penicillin", owner_quote="penisiline alerjim var",
              privacy_level="sensitive")
    assert _status(facade, "Hakan allergic to penicillin") == STATUS_ACTIVE


async def test_a_one_day_fact_is_not_memory_even_when_said(agent):
    facade, tools, sessions = agent
    sessions["owner_said"].append("yarın Selman Kahya ile toplantım var")
    await add(tools, "Hakan", "meeting_tomorrow_with", "Selman Kahya",
              owner_quote="yarın Selman Kahya ile toplantım var",
              valid_until=__import__("datetime").date.today().isoformat())
    assert _status(facade, "Hakan meeting tomorrow with Selman Kahya") == STATUS_CANDIDATE


async def test_a_fact_said_again_later_becomes_memory_then(agent):
    facade, tools, sessions = agent
    await add(tools)
    assert _status(facade, "Hakan founded Nocetic Limited") == STATUS_CANDIDATE
    sessions["owner_said"].append("Nocetic Limited'i ben kurdum")
    await add(tools, owner_quote="Nocetic Limited'i ben kurdum")
    assert _status(facade, "Hakan founded Nocetic Limited") == STATUS_ACTIVE


async def test_a_background_run_cannot_make_a_fact_memory(agent):
    facade, tools, sessions = agent
    sessions["current"] = "cron:nightly"
    sessions["owner_said"].append("Nocetic Limited'i ben kurdum")
    await add(tools, owner_quote="Nocetic Limited'i ben kurdum")
    assert _status(facade, "Hakan founded Nocetic Limited") == STATUS_CANDIDATE


def test_the_tool_offers_a_quote_and_privacy():
    props = KnowledgeGraphTool.__new__(KnowledgeGraphTool).parameters["properties"]
    assert "owner_quote" in props
    assert props["privacy_level"]["enum"] == ["normal", "sensitive", "secret"]
