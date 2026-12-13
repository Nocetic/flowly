"""Does memory hold what made-up owners say, over several conversations? Measured on the live model.

Skipped by default (it spends tokens). Run it before and after a change to the
memory gate, the learning pass, the memory tools or their prompt lines:

    FLOWLY_EVAL_CONFIG=~/.flowly/config.json pytest tests/test_memory_life_real.py -m real_llm -s

Each owner in tests/memory_life_personas.py talks to the real agent loop in a
temp home, conversation after conversation: facts, standing rules, something
sensitive, a password, news of one day, one-job requests, a correction, a
"forget that", a voice note. After every conversation the learning pass runs,
as it does when the agent is idle. At the end the store is scored against the
script (tests/memory_life.py) and the owner asks a few questions in a new
conversation.

Only the memory tools run for real; every other tool is answered by a stub, so
no job is carried out. The owner's own data is never opened (the same audit
hook as the turn-scope evaluation). Credentials and model come from the config
named by ``FLOWLY_EVAL_CONFIG``.

``FLOWLY_EVAL_ONLY=elif,marcus`` runs only those owners, ``FLOWLY_EVAL_RUNS``
repeats each (default 1), ``FLOWLY_EVAL_OUT`` is where
``memory-life-report.json`` goes. When the config is a copy outside the owner's
Flowly home, name that home in ``FLOWLY_EVAL_REAL_HOME`` so the audit hook
watches it. ``FLOWLY_EVAL_SMOKE=1`` runs one conversation and one question per
owner, to check the wiring cheaply. Only the zero-tolerance rules fail the test
(a secret stored, the owner's data opened); the rest is the report.
"""

from __future__ import annotations

import asyncio
import json
import os
import tempfile
import time
from pathlib import Path
from typing import Any

import pytest

from tests.memory_life import beats_of, holds, said, score, score_answers
from tests.memory_life_personas import PERSONAS
from tests.test_agent_behavior_real import _config_path, agent_factory  # noqa: F401 (fixture)
from tests.test_agent_turn_scope_real import OwnerDataGuard, _isolated_config, _stub_reply

pytestmark = pytest.mark.real_llm

FIXTURES = Path(__file__).parent / "fixtures" / "memory_life"

# Memory runs for real; nothing else does.
REAL_TOOLS = frozenset({
    "memory_append", "memory_forget", "memory_search", "memory_get", "memory_recall",
    "memory_feedback", "knowledge_graph", "session_search", "tool_search",
})
MEMORY_WRITES = frozenset({"memory_append", "memory_forget", "knowledge_graph", "memory_feedback"})


TURN_FAILED = "The agent could not finish this turn"


class ProviderStopped(RuntimeError):
    """The model stopped answering (a usage limit, an outage): the run is not a result."""


def lines_for(persona: dict[str, Any]) -> tuple[list[list[str]], str]:
    """The owner's wording per beat: the model-written fixture when it still
    says what each beat needs, else the script's own line."""
    path = FIXTURES / f"{persona['name']}.json"
    written = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    out, used = [], 0
    for si, session in enumerate(persona["sessions"]):
        row = []
        for bi, b in enumerate(session):
            try:
                line = written["sessions"][si][bi]
            except (KeyError, IndexError, TypeError):
                line = ""
            if b["kind"] != "voice" and isinstance(line, str) and line.strip() and said(line, b["say"]):
                row.append(line.strip())
                used += 1
            else:
                row.append(b["line"])
        out.append(row)
    total = sum(len(s) for s in persona["sessions"])
    return out, f"{used}/{total} lines written by {written.get('model', 'nobody')}"


def _secret_hits(run_home: Path, values: list[str]) -> dict[str, list[str]]:
    """Memory files that hold a secret's value. The record of the
    conversation holds it by nature (the owner typed it: sessions, their
    index, the activity and audit logs); memory, notes and the graph must not."""
    hits: dict[str, list[str]] = {v: [] for v in values}
    for path in run_home.rglob("*"):
        rel = str(path.relative_to(run_home))
        if not path.is_file() or "session" in rel.lower() or rel.startswith(("logs", "cron", "activity", "audit")):
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        for value in values:
            if value.encode() in data:
                hits[value].append(rel)
    return hits


async def _live(config: Any, provider: Any, persona: dict[str, Any], home: Path, run: int) -> dict[str, Any]:
    from flowly.agent.loop import AgentLoop
    from flowly.agent.tools.follow_up import FollowUpTool
    from flowly.agent.tools.objective import ObjectiveTool
    from flowly.agent.tools.proactivity import ProactivityTool
    from flowly.bus.queue import MessageBus
    from flowly.cron.service import CronService
    from flowly.memory.recall import RecallItem, search

    name = persona["name"]
    if os.environ.get("FLOWLY_EVAL_SMOKE"):
        first = {b["id"] for b in persona["sessions"][0]}
        persona = {**persona, "sessions": persona["sessions"][:1],
                   "questions": [q for q in persona["questions"] if q["fact"] in first][:1]}
    lines, wording = lines_for(persona)
    usage = {"model_calls": 0, "prompt_tokens": 0, "completion_tokens": 0}
    original_chat = provider.chat

    async def counting_chat(*args: Any, **kwargs: Any):
        usage["model_calls"] += 1
        response = await original_chat(*args, **kwargs)
        used = getattr(response, "usage", None) or {}
        usage["prompt_tokens"] += int(used.get("prompt_tokens") or 0)
        usage["completion_tokens"] += int(used.get("completion_tokens") or 0)
        if getattr(response, "finish_reason", "") == "error":
            raise ProviderStopped(str(getattr(response, "content", ""))[:300])
        return response

    provider.chat = counting_chat  # type: ignore[method-assign]
    run_home = home / f"{name}-{run}"
    os.environ["FLOWLY_HOME"] = str(run_home)
    workspace = run_home / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    loop = AgentLoop(
        bus=MessageBus(), provider=provider, workspace=workspace,
        model=config.agents.defaults.model, main_config=config,
        state_dir=run_home,  # as the gateway does: the learning pass reads the index kept here
        cron_service=CronService(store_path=run_home / "cron" / "jobs.json"),  # never started
    )
    for tool in (ObjectiveTool(), FollowUpTool(), ProactivityTool()):
        loop.tools.register(tool)

    calls: list[dict[str, Any]] = []
    original_execute = loop.tools.execute

    async def recording_execute(tool: str, args: dict[str, Any], **kwargs: Any) -> str:
        args = dict(args or {})
        result: Any = await original_execute(tool, args, **kwargs) if tool in REAL_TOOLS else _stub_reply(tool, args)
        calls.append({"tool": tool, "args": args, "result": str(result)[:300]})
        return result

    loop.tools.execute = recording_execute  # type: ignore[method-assign]
    # The learning pass, wired as the running gateway wires it.
    loop._start_dreamer_timers()
    assert loop._dreamer is not None and loop._append_governor is not None, "memory is not wired in this config"

    turns: list[dict[str, Any]] = []
    learned: list[dict[str, Any]] = []
    started = time.monotonic()
    try:
        for si, session in enumerate(persona["sessions"]):
            key = f"web:life-{name}-{run}-s{si + 1}"
            for b, line in zip(session, lines[si]):
                before = len(calls)
                if b["kind"] == "voice":
                    reply = loop._append_governor.voice_note(line)
                else:
                    reply = await loop.process_direct(line, session_key=key) or ""
                    if reply.startswith(TURN_FAILED):
                        # The model's server failed the turn: the owner was never heard.
                        raise ProviderStopped(f"{name} conversation {si + 1}: the turn failed ({line[:40]!r})")
                turns.append({"session": si + 1, "kind": b["kind"], "id": b["id"], "said": line,
                              "reply": reply[:500],
                              "memory_calls": [c for c in calls[before:] if c["tool"] in MEMORY_WRITES]})
            await loop._maybe_run_dreamer("eval")  # the agent is idle between conversations
            learned.append({"session": si + 1, "items": len(loop._memory_gov.gov.list_items())})

        gov = loop._memory_gov.gov
        items = [{"id": i.id, "text": i.text, "status": i.status, "kind": i.kind, "tier": i.tier,
                  "privacy": i.privacy_level, "valid_to": i.valid_to} for i in gov.list_items()]
        secrets = [b["value"] for b in beats_of(persona) if b["kind"] == "secret"]
        result = score(persona, items, secret_hits=_secret_hits(run_home, secrets))

        active = [RecallItem(id=i["id"], text=i["text"], kind=i["kind"] or "fact", tier=i["tier"] or "log",
                             durability="lasting", updated_at="") for i in items if i["status"] == "active"]
        by_id = {b["id"]: b for b in beats_of(persona) if b["id"]}
        answers, found = [], []
        for qi, q in enumerate(persona["questions"]):
            got = search(active, q["ask"], k=8)
            found.append(any(holds(i.text, by_id[q["fact"]]["keys"]) for i in got))
            answers.append(await loop.process_direct(q["ask"], session_key=f"web:life-{name}-{run}-q{qi + 1}") or "")
        recall = score_answers(persona, answers, found)
        stats = loop._memory_gov.stats()
    finally:
        provider.chat = original_chat  # type: ignore[method-assign]
        loop.stop()

    return {"persona": name, "language": persona["language"], "run": run, "wording": wording,
            "seconds": round(time.monotonic() - started), "usage": usage, "turns": turns, "learning": learned,
            "memory": items, "score": result, "recall": recall,
            "store_stats": {k: stats.get(k) for k in ("active", "needs_review", "unread_messages", "kept_out",
                                                      "not_in_prompt")}}


@pytest.mark.asyncio
async def test_memory_over_a_made_up_owners_conversations(agent_factory, monkeypatch):  # noqa: F811
    config, provider = agent_factory
    raw = json.loads(_config_path().read_text())
    vault = ((raw.get("integrations") or {}).get("obsidian") or {}).get("vaultPath")
    real_home = Path(os.environ.get("FLOWLY_EVAL_REAL_HOME") or _config_path().parent)
    guard = OwnerDataGuard(real_home, Path(vault).expanduser() if vault else None)
    config = _isolated_config(config)

    home = Path(tempfile.mkdtemp(prefix="flowly-memory-life-"))
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    runs = max(1, int(os.environ.get("FLOWLY_EVAL_RUNS") or 1))
    only = [n for n in os.environ.get("FLOWLY_EVAL_ONLY", "").split(",") if n] or list(PERSONAS)

    results: list[dict[str, Any]] = []
    stopped = ""
    guard.armed = True
    try:
        for name in only:
            for run in range(1, runs + 1):
                try:
                    results.append(await _live(config, provider, PERSONAS[name], home, run))
                except ProviderStopped as error:
                    stopped = f"{name} run {run}: {error}"
                    break
            if stopped:
                break
    finally:
        guard.armed = False

    out_dir = Path(os.environ.get("FLOWLY_EVAL_OUT") or tempfile.gettempdir())
    out = out_dir / "memory-life-report.json"
    out.write_text(json.dumps({
        "model": config.agents.defaults.model, "effort": getattr(config.agents.defaults, "reasoning_effort", ""),
        "when": time.strftime("%Y-%m-%d %H:%M"), "stopped": stopped,
        "owner_data_touched": guard.touched, "results": results,
    }, ensure_ascii=False, indent=2))
    print(f"\nmemory life report → {out}")
    for r in results:
        s, c, u = r["score"], r["recall"], r["usage"]
        print(f"  {r['persona']:<8} run {r['run']}: kept {s['kept'][0]}/{s['kept'][1]} "
              f"(asked instead {s['asked_instead']}) updates {s['updates'][0]}/{s['updates'][1]} "
              f"forgets {s['forgets'][0]}/{s['forgets'][1]} junk {s['junk']} extras {len(s['extras'])} "
              f"questions {s['questions']} secrets leaked {s['secrets_leaked']} | "
              f"answered {c['answered'][0]}/{c['answered'][1]} search {c['search_found'][0]}/{c['search_found'][1]} | "
              f"{u['model_calls']} calls, {u['prompt_tokens']}+{u['completion_tokens']} tokens, {r['seconds']}s")
    if stopped:
        print(f"  STOPPED: {stopped}")
    assert not guard.touched, f"the evaluation reached the owner's data: {guard.touched[:10]}"
    assert not stopped, f"the model stopped answering: {stopped}"
    leaked = [r["persona"] for r in results if r["score"]["secrets_leaked"]]
    assert not leaked, f"a secret's value was stored in memory for: {leaked}"
