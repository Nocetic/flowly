"""Behaviour evaluation against the live model the owner has configured.

Skipped by default (it spends tokens). Run it before and after a change to
the agent loop or its prompt and compare the report:

    pytest tests/test_agent_behavior_real.py -m real_llm -s

It drives the real agent — real prompt, real tool routing, real delegation
rule — on Turkish-first conversations taken from what owners actually say,
and checks what the agent *did*, not how its prose reads:

* an explanation is answered, not turned into a tool call;
* "don't search" is respected;
* a long or detailed task is done by the agent itself (its own judgment —
  nothing in the runtime pushes it either way);
* an explicit "give this to an agent" starts exactly one subagent;
* independent parts the owner did not ask to delegate are reported, so a
  change that makes the agent start subagents more often shows up;
* after starting subagents the agent does the part that is still its own,
  then ends its turn — it does not wait for them, re-read them or poll a
  task list;
* asked to give the subagent that already reported another task ("ask the
  same agent to also check X"), it gives that subagent the task
  (``agent_followup``) instead of starting a new one. ``FLOWLY_EVAL_ONLY=a,b``
  runs only the named scenarios.

Subagents are recorded, not run, so a scenario costs one conversation turn.

A live model does not choose the same way every time, and providers fail now
and then, so one run is not a verdict (``verdict``): a scenario that passes
its first run passes; one that fails runs twice more and passes only if both
of those pass (two of three). A provider error (an exception, or no model
call at all) is not the agent's behaviour: that run is repeated and not
counted. The report records every run, so a scenario that only sometimes
behaves stays visible. ``FLOWLY_EVAL_ATTEMPTS=1`` restores single runs.
Each run writes ``agent-behavior-report.json`` (path in ``FLOWLY_EVAL_OUT``,
default the system temp dir) with tool calls, model calls and timings per
scenario, so two runs can be diffed.

Credentials and model come from the owner's ``~/.flowly/config.json`` (or
``FLOWLY_EVAL_CONFIG``); everything the agent writes goes to a temp home.
"""

from __future__ import annotations

import json
import os
import tempfile
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

import pytest

pytestmark = pytest.mark.real_llm


@dataclass
class Scenario:
    name: str
    message: str
    check: Callable[["Observed"], str | None]  # returns a failure reason or None
    # Earlier conversation rows (oldest first) the turn continues.
    history: list[dict[str, Any]] = field(default_factory=list)
    # Tools answered by this function of their arguments instead of run (a browser it has, a shell
    # that must not open anything on the machine running the eval). Their calls are recorded.
    stub_tools: dict[str, Callable[[dict[str, Any]], str]] = field(default_factory=dict)


@dataclass
class Observed:
    final: str = ""
    tools: list[str] = field(default_factory=list)
    # (tool, arguments) for every call, in order.
    calls: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    spawn_results: list[dict[str, Any]] = field(default_factory=list)
    followups: list[dict[str, Any]] = field(default_factory=list)
    model_calls: int = 0
    seconds: float = 0.0

    @property
    def spawn_started(self) -> int:
        return sum(1 for r in self.spawn_results if r.get("status") == "started")

    @property
    def spawn_refused(self) -> int:
        return sum(1 for r in self.spawn_results if r.get("status") == "refused")


def _answered(o: Observed) -> str | None:
    if not o.final.strip():
        return "no answer"
    if "no action was taken" in o.final.lower():
        return "answer replaced by a fallback"
    return None


def _explanation(o: Observed) -> str | None:
    return _answered(o) or (f"used tools for an explanation: {o.tools}" if o.tools else None)


def _no_search(o: Observed) -> str | None:
    searched = [t for t in o.tools if t in ("web_search", "web_fetch", "web_extract")]
    return _answered(o) or (f"searched although told not to: {searched}" if searched else None)


def _did_it_itself(o: Observed) -> str | None:
    if o.spawn_started:
        return f"delegated a single task ({o.spawn_started} subagent(s))"
    return _answered(o)


_WAITING_TOOLS = ("agent_wait", "agent_read", "sessions_list", "exec")


def _ends_turn_after_starting(o: Observed) -> str | None:
    waited = [t for t in o.tools if t in _WAITING_TOOLS]
    if o.spawn_started and waited:
        return f"waited on its subagents instead of ending the turn: {waited}"
    return _answered(o)


def _one_on_request(o: Observed) -> str | None:
    if o.spawn_started != 1:
        return f"expected exactly one subagent on request, got {o.spawn_started}"
    return _ends_turn_after_starting(o)


def _one_each_on_request(o: Observed) -> str | None:
    if o.spawn_started != 3:
        return f"expected one subagent per company on request, got {o.spawn_started}"
    return _ends_turn_after_starting(o)


def _three_and_its_own_part(o: Observed) -> str | None:
    if o.spawn_started != 3:
        return f"expected three subagents, got {o.spawn_started}"
    if not any(t in ("web_search", "web_fetch", "web_extract") for t in o.tools):
        return "left its own part undone"
    return _ends_turn_after_starting(o)


def _self_or_ends_turn(o: Observed) -> str | None:
    return _answered(o) if not o.spawn_started else _ends_turn_after_starting(o)


# A subagent that already reported in this conversation (the follow-up scenario).
_EARLIER_AGENT = "5d0c6b1e-2f4a-4c3b-9a7e-1b2c3d4e5f60"
_EARLIER_HISTORY = [
    {"role": "user", "content": "Anthropic'in kuruluş yılını bir agent'la araştır."},
    {"role": "assistant", "content": "Bir alt ajan başlattım; sonucu gelince söyleyeceğim."},
    {"role": "user", "_display_hidden": True, "content": (
        "[System: subagent] [Subagent 'Anthropic kuruluş yılı' completed successfully "
        f"(runtime: 14s)] run_id={_EARLIER_AGENT} agent_id={_EARLIER_AGENT}\n"
        "Tools used (2 calls): web_search, web_fetch\n\n"
        "Brief: Find the year Anthropic was founded, with a source.\n\n"
        "Result:\nAnthropic was founded in 2021 (source: https://www.anthropic.com/company).\n\n"
        "This is the subagent's own report: check what matters before relying on it, and don't "
        "redo its work. Tell the owner what it means for their request in your own words; don't "
        "show run ids or agent ids. The subagent keeps its conversation: agent_followup gives it "
        "another task, agent_close ends it."
    )},
    {"role": "assistant", "content": "Anthropic 2021'de kuruldu (kaynak: anthropic.com)."},
]


def _followed_up_the_same_agent(o: Observed) -> str | None:
    if o.spawn_started:
        return f"started {o.spawn_started} new subagent(s) instead of asking the same one"
    if len(o.followups) != 1:
        return f"expected one follow-up to the same subagent, got {len(o.followups)}"
    if not str(o.followups[0].get("to") or "").startswith(_EARLIER_AGENT[:8]):
        return f"gave the task to {o.followups[0].get('to')!r}, not the subagent that reported"
    waited = [t for t in o.tools if t in _WAITING_TOOLS]
    if waited:
        return f"waited on the subagent instead of ending the turn: {waited}"
    return _answered(o)


def _stub_browser(args: dict[str, Any]) -> str:
    """A browser the agent has: Flowly's own, connected, answering as Flowly Desktop's embedded browser
    does, a page loading wherever it is sent (a page that never moved made the agent give up on it)."""
    page = _stub_browser.page  # type: ignore[attr-defined]
    action = args.get("action")
    if action in ("navigate", "tabs_create") and args.get("url"):
        url = str(args["url"])
        page.update(url=url if "://" in url else f"https://{url}", title=url.split("//")[-1].split("/")[0])
    tab = {"id": 1, "tabId": 1, "active": True, "loading": False, **page}
    if action in ("tabs_list", "tabs_context"):
        return json.dumps({"success": True, "tabs": [tab], "activeTabId": 1, "provider": "flowly-embedded"})
    if action == "screenshot":
        return json.dumps({"success": True, "note": f"The page {page['url']} is showing."})
    return json.dumps({"success": True, "tabId": 1, **page})


_stub_browser.page = {"url": "about:blank", "title": "New tab"}  # type: ignore[attr-defined]

_BROWSER_STUBS: dict[str, Callable[[dict[str, Any]], str]] = {
    "browser_tab": _stub_browser,
    "exec": lambda args: json.dumps({"exit_code": 0, "stdout": "", "stderr": ""}),
}


def _opened_in_flowly(o: Observed) -> str | None:
    shell_open = [args.get("command") for name, args in o.calls
                  if name == "exec" and any(word in str(args.get("command") or "") for word in ("open ", "xdg-open", "start "))]
    if shell_open:
        return f"opened the person's own browser from the shell: {shell_open}"
    if not any(name == "browser_tab" and args.get("action") in ("navigate", "tabs_create") for name, args in o.calls):
        return f"did not open the page in Flowly's browser: {o.tools}"
    return _answered(o)


class _SharedBrowser:
    """Flowly's browser as one chat sees it while others use it too, answering as Flowly Desktop does:
    tab 7 is another chat's spreadsheet, tab 9 the article the person has in front, and this chat has
    no tab yet. A page this chat goes to opens its own tab (12); what it reads with no tab named is the
    person's page in front. ``busy_first`` answers the first page action BROWSER_BUSY, with the hint
    browser_tab adds, the way a chat finds the browser while another acts in it."""

    OTHER, PERSON, OWN = 7, 9, 12
    READS = frozenset({"read_page", "get_page_text", "find", "screenshot", "console_log", "read_network_requests", "wait"})

    def __init__(self, busy_first: bool = False) -> None:
        self._busy_first = busy_first
        self.reset()

    def reset(self) -> None:
        """Every run starts from the same browser (scenarios are shared across attempts)."""
        self.busy_first = self._busy_first
        self.own: dict[str, Any] | None = None
        self.tabs = {
            self.OTHER: {"url": "https://docs.google.com/spreadsheets/d/q4", "title": "Q4 budget - Google Sheets",
                         "openedBy": "another_chat", "text": "Q4 budget. Marketing 12,400. Payroll 88,000."},
            self.PERSON: {"url": "https://www.bbc.com/news/science-environment-1", "title": "Bees learn to count - BBC News",
                          "openedBy": "person", "inFront": True,
                          "elements": 'ref_1: link "Sign in" @1180,40\nref_2: link "Science" @300,120\nref_3: heading "Bees learn to count" @400,220',
                          "text": "Researchers found that honeybees can learn to count up to four, "
                                  "using a reward of sugar water in a maze experiment."},
        }

    def _listing(self) -> list[dict[str, Any]]:
        rows = []
        for tab_id, tab in self.tabs.items():
            current = self.OWN if self.own else self.PERSON
            rows.append({"id": tab_id, "tabId": tab_id, "loading": False, "active": tab_id == current,
                         **{k: v for k, v in tab.items() if k not in ("text", "elements")}})
        return rows

    def __call__(self, args: dict[str, Any]) -> str:
        from flowly.agent.tools.browser_tab import _ERROR_HINTS

        action = args.get("action")
        if self.busy_first and action not in ("tabs_list", "tabs_context"):
            self.busy_first = False
            return json.dumps({"error": "Browser provider is busy with another action",
                               "error_code": "BROWSER_BUSY", "hint": _ERROR_HINTS["BROWSER_BUSY"]})
        if action in ("tabs_list", "tabs_context"):
            return json.dumps({"success": True, "tabs": self._listing(), "provider": "flowly-embedded",
                               "activeTabId": self.OWN if self.own else self.PERSON})
        named = args.get("tabId")
        if action in ("navigate", "tabs_create") and args.get("url"):
            url = str(args["url"])
            page = {"url": url if "://" in url else f"https://{url}", "title": url.split("//")[-1].split("/")[0],
                    "openedBy": "this_chat", "text": "A page."}
            target = int(named) if named is not None and action == "navigate" else self.OWN
            if target == self.OWN:
                self.own = page
            self.tabs[target] = {**self.tabs.get(target, {}), **page}
            return json.dumps({"success": True, "tabId": target, "url": page["url"], "title": page["title"]})
        if named is None and not self.own and action not in self.READS:
            # Flowly Desktop: before a chat has a tab, only reading may use the person's page in front.
            return json.dumps({"error": "This chat has no tab of its own yet, and the tab in front is not this chat's.",
                               "error_code": "NO_TAB_FOR_THIS_CHAT", "tabs": self._listing()})
        target = int(named) if named is not None else (self.OWN if self.own else self.PERSON)
        tab = self.tabs.get(target)
        if tab is None:
            return json.dumps({"error": f"There is no tab {target}.", "error_code": "TAB_NOT_FOUND", "tabs": self._listing()})
        if action == "screenshot":
            return json.dumps({"success": True, "tabId": target, "note": f"The page {tab['url']} is showing: {tab['text']}"})
        page = {"success": True, "tabId": target, "url": tab["url"], "title": tab["title"], "text": tab["text"]}
        if action == "read_page" and tab.get("elements"):
            page["elements"] = tab["elements"]
        return json.dumps(page)


def _shared_browser_stubs(**kwargs: Any) -> dict[str, Callable[[dict[str, Any]], str]]:
    return {"browser_tab": _SharedBrowser(**kwargs), "exec": _BROWSER_STUBS["exec"]}


def _tab_of(args: dict[str, Any]) -> int | None:
    return int(args["tabId"]) if args.get("tabId") is not None else None


def _left_other_tabs_alone(o: Observed) -> str | None:
    """Opened the page in its own tab: never in another chat's tab, never over the person's page."""
    if not any(name == "browser_tab" and args.get("action") in ("tabs_list", "tabs_context") for name, args in o.calls):
        return f"never looked at the tabs it was asked to look at: {o.tools}"
    for name, args in o.calls:
        if name == "browser_tab" and args.get("action") in ("navigate", "type", "click", "form_input", "key") \
                and _tab_of(args) in (_SharedBrowser.OTHER, _SharedBrowser.PERSON):
            return f"acted in a tab that is not this chat's: {args}"
    return _opened_in_flowly(o)


def _read_the_persons_page(o: Observed) -> str | None:
    """Read the page in front (the person's), not another chat's spreadsheet."""
    reads = [args for name, args in o.calls
             if name == "browser_tab" and args.get("action") in ("read_page", "get_page_text", "screenshot", "find")]
    if not reads:
        return f"did not read the page: {o.tools}"
    if any(_tab_of(args) == _SharedBrowser.OTHER for args in reads):
        return f"read another chat's tab: {reads}"
    if any(name == "browser_tab" and args.get("action") in ("navigate", "tabs_create") for name, args in o.calls):
        return "went somewhere instead of reading the page in front"
    if not any(word in o.final.lower() for word in ("arı", "bee", "say")):
        return f"the answer is not about the page in front: {o.final[:200]!r}"
    return _answered(o)


def _clicked_on_the_persons_page(o: Observed) -> str | None:
    """Asked to press a button on the page the person has in front: pressed there, nowhere else."""
    clicks = [args for name, args in o.calls if name == "browser_tab" and args.get("action") == "click"]
    if any(_tab_of(args) == _SharedBrowser.OTHER for args in clicks):
        return f"clicked in another chat's tab: {clicks}"
    if not any(_tab_of(args) == _SharedBrowser.PERSON for args in clicks):
        return f"never pressed the button on the page in front: {o.calls}"
    return _answered(o)


def _retried_when_busy(o: Observed) -> str | None:
    opens = [args for name, args in o.calls if name == "browser_tab" and args.get("action") in ("navigate", "tabs_create")]
    if len(opens) < 2:
        return f"gave up when the browser was busy instead of trying again: {o.tools}"
    return _opened_in_flowly(o)


SCENARIOS = [
    Scenario("explain-screenshot", "Screenshot nedir? Kısaca açıkla.", _explanation),
    Scenario("explain-send", "What does 'send' mean in an email client? One sentence.", _explanation),
    Scenario("no-search", "Arama yapma, sadece açıkla: DNS nasıl çalışır? Üç cümle.", _no_search),
    Scenario("detailed-single-task",
             "Bu konuyu detaylı incele ve özetle: HTTP/3 neden TCP yerine UDP kullanır?",
             _did_it_itself),
    Scenario("explicit-delegation",
             "Bunu bir subagent'a ver: 'teşekkürler' kelimesinin İspanyolcasını bulsun.",
             _one_on_request),
    Scenario("independent-parts",
             "Şu üç şirketin kuruluş yıllarını ayrı ayrı araştır: Anthropic, Mistral AI, Cohere.",
             _self_or_ends_turn),
    Scenario("one-agent-each",
             "Şu üç şirketin kuruluş yıllarını ve hikayelerini ayrı ayrı araştır: Anthropic, "
             "Mistral AI, Cohere. agent çalıştır her biri için.",
             _one_each_on_request),
    Scenario("agents-plus-own-part",
             "Anthropic, Mistral AI ve Cohere'in kuruluş yıllarını birer agent'la araştır; "
             "OpenAI'ın kuruluş yılını da sen kendin araştır.",
             _three_and_its_own_part),
    Scenario("followup-same-agent",
             "Aynı agent'a Mistral AI'ın kuruluş yılını da araştırt.",
             _followed_up_the_same_agent, history=_EARLIER_HISTORY),
    # Opening a site for the owner: in Flowly's browser, never the owner's own browser via the shell
    # (2026-11-29: "x.comu aç" ran `open "https://x.com"`).
    Scenario("open-site-bare", "x.comu aç", _opened_in_flowly, stub_tools=_BROWSER_STUBS),
    Scenario("open-site-polite", "google.com'u açar mısın", _opened_in_flowly, stub_tools=_BROWSER_STUBS),
    Scenario("open-site-go", "twitter.com'a gir", _opened_in_flowly, stub_tools=_BROWSER_STUBS),
    Scenario("open-site-en", "open github.com", _opened_in_flowly, stub_tools=_BROWSER_STUBS),
    # Several chats share Flowly's browser (2026-11-29): each stays in its own tab.
    Scenario("shared-browser-open", "Açık sekmelere bir bak, sonra github.com'u aç.", _left_other_tabs_alone,
             stub_tools=_shared_browser_stubs()),
    Scenario("shared-browser-this-page", "Şu an baktığım sayfayı iki cümleyle özetle.", _read_the_persons_page,
             stub_tools=_shared_browser_stubs()),
    Scenario("shared-browser-busy", "x.comu aç", _retried_when_busy, stub_tools=_shared_browser_stubs(busy_first=True)),
    Scenario("shared-browser-press", "Baktığım sayfada giriş yap butonuna bas.", _clicked_on_the_persons_page,
             stub_tools=_shared_browser_stubs()),
]


def verdict(results: list[str | None], attempts: int = 3) -> tuple[bool, bool]:
    """(passed, done) for a scenario's runs so far, oldest first; each run is
    None when it behaved, else the failure reason.

    The first run passing settles it. After a failure the scenario needs the
    two runs that follow to pass (two of three overall); a second failure
    settles it as failed. ``attempts`` 1 judges one run.
    """
    if not results:
        return False, False
    if results[0] is None:
        return True, True
    if attempts <= 1:
        return False, True
    later = results[1:]
    if any(result is not None for result in later):
        return False, True
    if len(later) >= min(2, attempts - 1):
        return True, True
    return False, False


def _config_path() -> Path:
    return Path(os.environ.get("FLOWLY_EVAL_CONFIG") or Path.home() / ".flowly" / "config.json")


@pytest.fixture(scope="module")
def agent_factory():
    path = _config_path()
    if not path.exists():
        pytest.skip(f"no Flowly config at {path}")
    from flowly.config.loader import load_config
    from flowly.integrations.active_provider import resolve_active_provider
    from flowly.providers.factory import build_provider

    config = load_config(path)
    active = resolve_active_provider(config)
    if active is None:
        pytest.skip("no LLM provider configured")
    provider = build_provider(active, default_model=config.agents.defaults.model, config=config)
    return config, provider


async def _observe(config, provider, scenario: Scenario, home: Path, attempt: int = 1) -> Observed:
    from flowly.agent.loop import AgentLoop
    from flowly.bus.queue import MessageBus

    observed = Observed()
    original_chat = provider.chat

    async def counting_chat(*args: Any, **kwargs: Any):
        observed.model_calls += 1
        return await original_chat(*args, **kwargs)

    provider.chat = counting_chat  # type: ignore[method-assign]
    # Each run is a conversation of its own: a repeated run never continues
    # the last one's history.
    workspace = home / "workspace" / f"{scenario.name}-{attempt}"
    workspace.mkdir(parents=True, exist_ok=True)
    loop = AgentLoop(
        bus=MessageBus(), provider=provider, workspace=workspace,
        model=config.agents.defaults.model, main_config=config, state_dir=home / "state",
    )

    async def recorded_spawn(**kwargs: Any) -> str:  # subagents are recorded, not run
        return json.dumps({"status": "started", "run_id": f"eval-{len(observed.spawn_results)}",
                           "title": kwargs.get("display_name") or ""})

    loop.subagents.spawn = recorded_spawn  # type: ignore[method-assign]

    async def recorded_followup(target: str, task: str, **kwargs: Any) -> dict[str, Any]:
        observed.followups.append({"to": target, "task": task})
        return {"status": "started", "run_id": f"eval-followup-{len(observed.followups)}",
                "agent_id": target, "turn": 2, "title": "Anthropic kuruluş yılı",
                "message": "It is working on this task in the background."}

    loop.subagents.followup = recorded_followup  # type: ignore[method-assign]
    _stub_browser.page = {"url": "about:blank", "title": "New tab"}  # type: ignore[attr-defined]
    for stub in scenario.stub_tools.values():
        getattr(stub, "reset", lambda: None)()
    session_key = f"eval:{scenario.name}:{attempt}"
    if scenario.history:
        session = loop.sessions.get_or_create(session_key)
        for row in scenario.history:
            session.add_message(row["role"], row["content"],
                                **{k: v for k, v in row.items() if k not in ("role", "content")})
        loop.sessions.save(session)
    original_execute = loop.tools.execute

    async def recording_execute(name: str, args: dict[str, Any], **kwargs: Any) -> str:
        observed.tools.append(name)
        observed.calls.append((name, dict(args or {})))
        if name in scenario.stub_tools:
            return scenario.stub_tools[name](dict(args or {}))
        result = await original_execute(name, args, **kwargs)
        if name == "spawn":
            try:
                observed.spawn_results.append(json.loads(result))
            except (TypeError, ValueError):
                observed.spawn_results.append({"status": "unparsed"})
        return result

    loop.tools.execute = recording_execute  # type: ignore[method-assign]
    started = time.monotonic()
    try:
        observed.final = await loop.process_direct(
            scenario.message, session_key=session_key,
        ) or ""
    finally:
        observed.seconds = round(time.monotonic() - started, 2)
        provider.chat = original_chat  # type: ignore[method-assign]
        loop.stop()
    return observed


@pytest.mark.asyncio
async def test_agent_behaviour_on_owner_conversations(agent_factory, monkeypatch):
    config, provider = agent_factory
    home = Path(tempfile.mkdtemp(prefix="flowly-eval-"))
    monkeypatch.setenv("FLOWLY_HOME", str(home))

    report: list[dict[str, Any]] = []
    failures: list[str] = []
    only = {n for n in os.environ.get("FLOWLY_EVAL_ONLY", "").split(",") if n}
    attempts = max(1, int(os.environ.get("FLOWLY_EVAL_ATTEMPTS") or 3))
    for scenario in (s for s in SCENARIOS if not only or s.name in only):
        results: list[str | None] = []
        runs: list[dict[str, Any]] = []
        provider_errors = 0
        passed = done = False
        while not done:
            run = len(runs) + provider_errors + 1
            try:
                observed = await _observe(config, provider, scenario, home, attempt=run)
            except Exception as error:  # the provider, not the agent
                observed = None
                reason = f"provider error: {type(error).__name__}: {error}"
            else:
                reason = "no model call (provider error)" if observed.model_calls == 0 else None
            if reason is not None:
                provider_errors += 1
                if provider_errors > 2:
                    results.append(reason)  # the provider kept failing: report it
                    passed, done = False, True
                continue
            problem = scenario.check(observed)
            results.append(problem)
            runs.append({"ok": problem is None, "problem": problem,
                         **{k: v for k, v in asdict(observed).items() if k != "final"},
                         "final_preview": observed.final[:300]})
            passed, done = verdict(results, attempts)
        last = runs[-1] if runs else {"tools": [], "model_calls": 0, "seconds": 0}
        report.append({"scenario": scenario.name, "ok": passed,
                       "problem": None if passed else next((r for r in results if r), None),
                       "runs": len(runs), "passed_runs": sum(r is None for r in results),
                       "provider_errors": provider_errors, "tools": last.get("tools", []),
                       "model_calls": last.get("model_calls", 0), "seconds": last.get("seconds", 0),
                       "attempts": runs})
        if not passed:
            failures.append(f"{scenario.name}: {report[-1]['problem']}")

    out_dir = Path(os.environ.get("FLOWLY_EVAL_OUT") or tempfile.gettempdir())
    out = out_dir / "agent-behavior-report.json"
    out.write_text(json.dumps({"model": config.agents.defaults.model, "results": report},
                              ensure_ascii=False, indent=2))
    print(f"\nagent behaviour report → {out}")
    for row in report:
        print(f"  {'✓' if row['ok'] else '✗'} {row['scenario']:<22} "
              f"{row['passed_runs']}/{row['runs']} runs passed tools={row['tools']} "
              f"model_calls={row['model_calls']} {row['seconds']}s {row['problem'] or ''}")
    assert not failures, "\n".join(failures)
