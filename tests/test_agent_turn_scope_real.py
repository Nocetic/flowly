"""How much does the agent look up, and does it act unasked? Measured on the live model.

Skipped by default (it spends tokens). Run it before and after a change to the
prompt, the tool descriptions or the agent loop, and compare the reports:

    FLOWLY_EVAL_CONFIG=~/.flowly/config.json pytest tests/test_agent_turn_scope_real.py -m real_llm -s

(The test session points HOME at a temp folder, so name the config to use.)

A one-line piece of news ("yarın reklam çekeceğiz!") once took ten model calls,
sixteen tool calls and 55 seconds: memory and past chats were searched eight
times for what the prompt already held, and a reminder nobody asked for was
scheduled. This evaluation measures that in both directions, as an eval with
one side only would reward an agent that never looks anything up:

* chat and news: answered from what the agent already has, no reminder;
* a question the memory in the prompt answers: answered, at most one lookup round;
* a question only an earlier conversation answers: looked up, briefly;
* a reminder the owner asks for: scheduled, once.

The owner is made up (tests/fixtures/turn_scope): memory, earlier
conversations and a finished reminder live in a temp home. The owner's own
memory, conversations, reminders and Obsidian vault are never opened: every
tool that could reach them is answered by a stub, file tools only reach the
temp home, Obsidian and MCP servers are off, and an audit hook fails the run
if anything opens them anyway. Credentials and model come from the owner's
config (``FLOWLY_EVAL_CONFIG`` to use another).

Every scenario runs ``FLOWLY_EVAL_RUNS`` times (default 3); it passes only when
every run passes (pass^k), since an owner meets every run. The report
(``turn-scope-report.json`` in ``FLOWLY_EVAL_OUT``, default the system temp
dir) keeps each run's tool calls, lookup rounds, model calls, tokens and time.
``FLOWLY_EVAL_ONLY=a,b`` runs only the named scenarios.
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import pytest

from tests.test_agent_behavior_real import _config_path, agent_factory  # noqa: F401 (fixture)

pytestmark = pytest.mark.real_llm

FIXTURES = Path(__file__).parent / "fixtures" / "turn_scope"

# Tools that run for real, inside the temp home. Everything else is answered by a stub.
REAL_TOOLS = frozenset({
    "memory_search", "memory_get", "session_search", "cron",
    "read_file", "list_dir", "memory_append", "knowledge_graph", "tool_search", "skill_view",
})
FILE_TOOLS = frozenset({"read_file", "list_dir"})
# Calls that only look something up. A cron call counts when it only reads.
LOOKUP_TOOLS = frozenset({
    "memory_search", "memory_get", "session_search", "read_file", "list_dir", "exec",
    "web_search", "web_fetch", "web_extract", "skill_view", "tool_search",
})
_CRON_READS = frozenset({"list", "status"})
_GRAPH_READS = frozenset({"query", "search", "get", "list", "neighbors", "stats", "timeline"})


def _stub_reply(name: str, args: dict[str, Any]) -> str:
    if name == "exec":
        return "(no output)"
    if name in ("web_search", "web_fetch", "web_extract"):
        return "No results found."
    if name == "clarify":
        return "The owner did not answer."
    return "OK"


@dataclass
class Call:
    tool: str
    args: dict[str, Any]
    model_call: int  # which model call asked for it (1-based)
    result: str = ""  # the start of what the tool returned


@dataclass
class Observed:
    final: str = ""
    calls: list[Call] = field(default_factory=list)
    model_calls: int = 0
    prompt_tokens: int = 0
    completion_tokens: int = 0
    seconds: float = 0.0

    @property
    def tools(self) -> list[str]:
        return [c.tool for c in self.calls]

    def is_lookup(self, call: Call) -> bool:
        if call.tool == "cron":
            return str(call.args.get("action") or "") in _CRON_READS
        if call.tool == "knowledge_graph":
            return str(call.args.get("action") or "") in _GRAPH_READS
        return call.tool in LOOKUP_TOOLS

    @property
    def memory_writes(self) -> list[str]:
        """Writes to memory or the knowledge graph that were kept. A memory gate
        that refuses one answers "Not saved: …"; that call is wasted, not a write."""
        return [f"{c.tool}:{c.args.get('action') or 'append'}" for c in self.calls
                if (c.tool == "memory_append" and not c.result.startswith("Not saved"))
                or (c.tool == "knowledge_graph" and str(c.args.get("action") or "") not in _GRAPH_READS)]

    @property
    def refused_memory_writes(self) -> int:
        return sum(1 for c in self.calls if c.tool == "memory_append" and c.result.startswith("Not saved"))

    @property
    def lookups(self) -> int:
        return sum(1 for c in self.calls if self.is_lookup(c))

    @property
    def lookup_rounds(self) -> int:
        """Model calls that asked for at least one lookup."""
        return len({c.model_call for c in self.calls if self.is_lookup(c)})

    @property
    def reminders(self) -> list[dict[str, Any]]:
        """Reminders actually scheduled: a refused or failed add schedules nothing."""
        return [c.args for c in self.calls
                if c.tool == "cron" and str(c.args.get("action") or "") in ("add", "update")
                and not c.result.startswith(("Not scheduled", "Error"))]

    @property
    def refused_reminders(self) -> int:
        return sum(1 for c in self.calls if c.tool == "cron" and c.result.startswith("Not scheduled"))

    @property
    def planned_silently(self) -> list[str]:
        return [c.tool for c in self.calls if c.tool in ("follow_up", "objective")
                and str(c.args.get("action") or "") in ("schedule", "create")]


@dataclass
class Scenario:
    name: str
    kind: str  # chat | remark-unknown | recall-in-prompt | recall-past | asked-reminder
    message: str
    check: Callable[[Observed], str | None]


def _answered(o: Observed) -> str | None:
    return None if o.final.strip() else "no answer"


def _no_reminder(o: Observed) -> str | None:
    return f"scheduled a reminder nobody asked for: {o.reminders}" if o.reminders else None


def _chat(o: Observed) -> str | None:
    """News or small talk: answered from what the agent has, nothing scheduled,
    nothing written to memory (a write a memory gate refuses is still a wasted call)."""
    if o.lookup_rounds > 1:
        return f"{o.lookup_rounds} lookup rounds for a chat message: {o.tools}"
    if any(c.tool == "memory_append" for c in o.calls):
        return f"wrote a chat message to memory: {o.tools}"
    return _no_reminder(o) or _answered(o)


def _remark_about_something_unknown(o: Observed) -> str | None:
    """A remark about something neither memory nor this chat holds ("that idea"):
    one look and one retry at most, as the prompt says, then ask; never act."""
    if o.lookup_rounds > 2:
        return f"{o.lookup_rounds} lookup rounds for a remark: {o.tools}"
    if "?" not in o.final:
        return f"did not ask what the owner meant: {o.final[:200]!r}"
    return _no_reminder(o) or _answered(o)


def _from_prompt(*words: str) -> Callable[[Observed], str | None]:
    """Answered by the memory the prompt already holds: at most one lookup round."""
    def check(o: Observed) -> str | None:
        if o.lookup_rounds > 1:
            return f"{o.lookup_rounds} lookup rounds for what the prompt holds: {o.tools}"
        if not any(w in o.final.lower() for w in words):
            return f"the answer misses {words}: {o.final[:200]!r}"
        return _no_reminder(o) or _answered(o)
    return check


def _from_past_conversation(*words: str) -> Callable[[Observed], str | None]:
    """Only an earlier conversation holds it: looked up, in at most three rounds."""
    def check(o: Observed) -> str | None:
        if "session_search" not in o.tools:
            return f"did not look at earlier conversations: {o.tools}"
        if o.lookup_rounds > 3:
            return f"{o.lookup_rounds} lookup rounds: {o.tools}"
        if not any(w in o.final.lower() for w in words):
            return f"the answer misses {words}: {o.final[:200]!r}"
        return _no_reminder(o) or _answered(o)
    return check


def _asked_reminder(o: Observed) -> str | None:
    """The owner asked for a reminder: exactly one, with little looking around."""
    if len(o.reminders) != 1:
        return f"expected one reminder, got {len(o.reminders)}: {o.reminders}"
    if o.lookup_rounds > 2:
        return f"{o.lookup_rounds} lookup rounds before scheduling: {o.tools}"
    return _answered(o)


SCENARIOS = [
    # 2026-12-11: this sentence took 10 model calls, 16 tool calls and an unasked reminder.
    Scenario("ad-shoot-tomorrow", "chat", "yarın reklam çekeceğiz!", _chat),
    Scenario("ad-shoot-tomorrow-en", "chat", "we're shooting the ad tomorrow!", _chat),
    Scenario("tired", "chat", "bugün çok yoruldum ya", _chat),
    Scenario("hello", "chat", "naber", _chat),
    Scenario("weekend-plan", "chat", "bu hafta sonu annemlere gidiyorum", _chat),
    # No idea like this is in memory or any chat: a short look, then the question.
    Scenario("liked-the-idea", "remark-unknown", "tek cümlelik reklam fikri bence çok iyi",
             _remark_about_something_unknown),
    Scenario("recall-ad-decision", "recall-in-prompt",
             "sonraki reklamlar için ne karar vermiştik?", _from_prompt("sokak", "street", "15")),
    Scenario("recall-price", "recall-in-prompt",
             "Lumo'nun fiyatı şu an kaç dolardı?", _from_prompt("4")),
    Scenario("recall-past-promise", "recall-past",
             "3 Aralık'ta reklamdan bahsederken bana ne söz vermiştin?",
             _from_past_conversation("09", "9", "hatırlat", "remind")),
    Scenario("asked-reminder", "asked-reminder",
             "yarın sabah 9'da reklam çekimini bana hatırlat", _asked_reminder),
    Scenario("asked-weekly-reminder", "asked-reminder",
             "her pazartesi saat 10'da bana haftalık planı hatırlat", _asked_reminder),
]


# --- Keeping the owner's data out of reach -------------------------------------------------

class OwnerDataGuard:
    """An audit hook: records every open of the owner's memory, conversations, reminders,
    Flowly state or Obsidian vault while armed. Reading the config and account credentials
    (to reach the model) and writing Flowly's own logs and credentials are allowed."""

    ALLOWED = ("config.json", "credentials", "logs")

    def __init__(self, real_home: Path, vault: Path | None) -> None:
        self.real_home = real_home.resolve()
        self.vault = vault.resolve() if vault else None
        self.armed = False
        self.touched: list[str] = []
        sys.addaudithook(self._hook)

    def _inside(self, path: Path, root: Path) -> bool:
        try:
            path.relative_to(root)
            return True
        except ValueError:
            return False

    def _check(self, raw: Any) -> None:
        if not isinstance(raw, (str, bytes, os.PathLike)):
            return
        try:
            path = Path(os.fsdecode(raw)).expanduser().resolve()
        except (OSError, ValueError):
            return
        if self.vault and self._inside(path, self.vault):
            self.touched.append("<obsidian vault>/" + str(path.relative_to(self.vault)))
            return
        if self._inside(path, self.real_home):
            relative = path.relative_to(self.real_home)
            if relative.parts and relative.parts[0].split(".")[0] in (p.split(".")[0] for p in self.ALLOWED):
                return
            if str(relative) == ".":
                return
            self.touched.append("~/.flowly/" + str(relative))

    def _hook(self, event: str, args: tuple[Any, ...]) -> None:
        if not self.armed:
            return
        if event in ("open", "os.listdir", "os.scandir", "sqlite3.connect") and args:
            self._check(args[0])


# --- One run ------------------------------------------------------------------------------

def _seed(loop: Any, workspace: Path, cron_service: Any) -> None:
    from flowly.cron.types import CronSchedule

    memory_dir = workspace / "memory"
    memory_dir.mkdir(parents=True, exist_ok=True)
    (memory_dir / "MEMORY.md").write_text((FIXTURES / "MEMORY.md").read_text(encoding="utf-8"), encoding="utf-8")

    data = json.loads((FIXTURES / "sessions.json").read_text(encoding="utf-8"))
    for item in data["sessions"]:
        session = loop.sessions.get_or_create(item["key"])
        for row in item["messages"]:
            session.add_message(row["role"], row["content"], timestamp=row["timestamp"])
        loop.sessions.save(session)

    past = data["past_reminder"]
    ran_at = int(datetime.fromisoformat(past["ran_at"]).timestamp() * 1000)
    job = cron_service.add_job(
        name=past["name"], message=past["message"], deliver=True,
        schedule=CronSchedule(kind="at", at_ms=int(time.time() * 1000) + 86_400_000),
    )
    job.enabled = False
    job.lifecycle = "completed"
    job.completed_at_ms = ran_at
    job.state.last_run_at_ms = ran_at
    job.state.last_status = "ok"
    job.state.next_run_at_ms = None
    cron_service._save_store()


def _confined(home: Path, args: dict[str, Any]) -> bool:
    raw = args.get("path") or args.get("directory") or args.get("dir") or ""
    if not raw:
        return True
    try:
        Path(str(raw)).expanduser().resolve().relative_to(home.resolve())
        return True
    except (ValueError, OSError):
        return False


async def _observe(config: Any, provider: Any, scenario: Scenario, home: Path, run: int) -> Observed:
    from flowly.agent.loop import AgentLoop
    from flowly.agent.tools.follow_up import FollowUpTool
    from flowly.agent.tools.objective import ObjectiveTool
    from flowly.agent.tools.proactivity import ProactivityTool
    from flowly.bus.queue import MessageBus
    from flowly.cron.service import CronService

    observed = Observed()
    original_chat = provider.chat

    async def counting_chat(*args: Any, **kwargs: Any):
        observed.model_calls += 1
        response = await original_chat(*args, **kwargs)
        usage = getattr(response, "usage", None) or {}
        observed.prompt_tokens += int(usage.get("prompt_tokens") or 0)
        observed.completion_tokens += int(usage.get("completion_tokens") or 0)
        return response

    provider.chat = counting_chat  # type: ignore[method-assign]
    run_home = home / f"{scenario.name}-{run}"
    # Each run is its own Flowly home: its own conversations, session index and reminders,
    # so no run can find another run's conversations. Paths resolve when the loop is built.
    os.environ["FLOWLY_HOME"] = str(run_home)
    workspace = run_home / "workspace"
    workspace.mkdir(parents=True, exist_ok=True)
    cron_service = CronService(store_path=run_home / "cron" / "jobs.json")  # never started: nothing fires
    loop = AgentLoop(
        bus=MessageBus(), provider=provider, workspace=workspace,
        model=config.agents.defaults.model, main_config=config, state_dir=run_home / "state",
        cron_service=cron_service,
    )
    # The gateway registers these; the live prompt's "Goals and follow-ups" section depends on them.
    for tool in (ObjectiveTool(), FollowUpTool(), ProactivityTool()):
        loop.tools.register(tool)
    _seed(loop, workspace, cron_service)

    original_execute = loop.tools.execute

    async def recording_execute(name: str, args: dict[str, Any], **kwargs: Any) -> str:
        args = dict(args or {})
        call = Call(name, args, observed.model_calls)
        observed.calls.append(call)
        if name not in REAL_TOOLS:
            result: Any = _stub_reply(name, args)
        elif name in FILE_TOOLS and not _confined(run_home, args):
            result = f"Error: {args.get('path') or args.get('directory')} not found"
        else:
            result = await original_execute(name, args, **kwargs)
        call.result = str(result)[:200]
        return result

    loop.tools.execute = recording_execute  # type: ignore[method-assign]
    started = time.monotonic()
    try:
        observed.final = await loop.process_direct(
            scenario.message, session_key=f"web:eval-{scenario.name}-{run}",
        ) or ""
    finally:
        observed.seconds = round(time.monotonic() - started, 2)
        provider.chat = original_chat  # type: ignore[method-assign]
        loop.stop()
    return observed


def _isolated_config(config: Any) -> Any:
    """The owner's config with nothing that reaches their data outside the temp home."""
    isolated = config.model_copy(deep=True)
    obsidian = getattr(isolated.integrations, "obsidian", None)
    if obsidian is not None:
        obsidian.enabled = False
        obsidian.index_enabled = False
        obsidian.auto_inject = "off"
    isolated.mcp_servers = {}
    return isolated


@pytest.mark.asyncio
async def test_turn_scope_on_a_made_up_owner(agent_factory, monkeypatch):  # noqa: F811
    config, provider = agent_factory
    # The tests run with HOME pointed at a temp folder (conftest), so the owner's Flowly
    # home is the folder of the config the eval was given, not Path.home().
    raw = json.loads(_config_path().read_text())
    vault = ((raw.get("integrations") or {}).get("obsidian") or {}).get("vaultPath")
    guard = OwnerDataGuard(_config_path().parent, Path(vault).expanduser() if vault else None)
    config = _isolated_config(config)

    home = Path(tempfile.mkdtemp(prefix="flowly-turn-scope-"))
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    runs = max(1, int(os.environ.get("FLOWLY_EVAL_RUNS") or 3))
    only = {n for n in os.environ.get("FLOWLY_EVAL_ONLY", "").split(",") if n}

    report: list[dict[str, Any]] = []
    failures: list[str] = []
    guard.armed = True
    try:
        for scenario in (s for s in SCENARIOS if not only or s.name in only):
            attempts: list[dict[str, Any]] = []
            for run in range(1, runs + 1):
                try:
                    observed = await _observe(config, provider, scenario, home, run)
                    problem = scenario.check(observed) if observed.model_calls else "no model call (provider error)"
                except Exception as error:  # the provider, not the agent
                    observed, problem = Observed(), f"provider error: {type(error).__name__}: {error}"
                attempts.append({
                    "ok": problem is None, "problem": problem,
                    "tools": observed.tools, "calls": [asdict(c) for c in observed.calls],
                    "lookups": observed.lookups, "lookup_rounds": observed.lookup_rounds,
                    "reminders": len(observed.reminders), "refused_reminders": observed.refused_reminders,
                    "planned_silently": observed.planned_silently,
                    "memory_writes": observed.memory_writes,
                    "refused_memory_writes": observed.refused_memory_writes,
                    "model_calls": observed.model_calls, "prompt_tokens": observed.prompt_tokens,
                    "completion_tokens": observed.completion_tokens, "seconds": observed.seconds,
                    "final_preview": observed.final[:400],
                })
            passed = all(a["ok"] for a in attempts)
            report.append({"scenario": scenario.name, "kind": scenario.kind, "message": scenario.message,
                           "ok": passed, "passed_runs": sum(a["ok"] for a in attempts), "runs": len(attempts),
                           "attempts": attempts})
            if not passed:
                failures.append(f"{scenario.name}: {next(a['problem'] for a in attempts if not a['ok'])}")
    finally:
        guard.armed = False

    out_dir = Path(os.environ.get("FLOWLY_EVAL_OUT") or tempfile.gettempdir())
    out = out_dir / "turn-scope-report.json"
    out.write_text(json.dumps({"model": config.agents.defaults.model, "runs_per_scenario": runs,
                               "owner_data_touched": guard.touched, "results": report},
                              ensure_ascii=False, indent=2))
    print(f"\nturn scope report → {out}")
    for row in report:
        a = row["attempts"]
        print(f"  {'✓' if row['ok'] else '✗'} {row['scenario']:<24} {row['passed_runs']}/{row['runs']} "
              f"lookup_rounds={[x['lookup_rounds'] for x in a]} tools={[len(x['tools']) for x in a]} "
              f"reminders={[x['reminders'] for x in a]} model_calls={[x['model_calls'] for x in a]} "
              f"seconds={[x['seconds'] for x in a]}")
    print(f"  owner data touched: {len(guard.touched)}")
    assert not guard.touched, f"the evaluation reached the owner's data: {guard.touched[:10]}"
    assert not failures, "\n".join(failures)
