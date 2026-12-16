"""Starts from GitHub: what is asked, what counts as something that happened, and what is kept.

GitHub here is a small stand-in behind ``httpx.MockTransport`` that answers
``since``, ``sort``, pages and ETags as the real one does. The clock is the
test's own and nothing sleeps for real.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import re
from typing import Any

import httpx
import pytest
from loguru import logger

from flowly.workflows.models import event_fields, parse_graph
from flowly.workflows.sources.base import Source, Watched
from flowly.workflows.sources.github import GitHubSource

NOW = 1_800_000_000
TOKEN = "ghp_secretSECRET123"
MINUTE, HOUR, DAY = 60, 3600, 86_400
ALL = ["issue_opened", "issue_closed", "comment", "pr_opened", "pr_merged", "pr_closed", "run_failed"]


def iso(at: float) -> str:
    return dt.datetime.fromtimestamp(at, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class FakeGitHub:
    def __init__(self, world: World) -> None:
        self.world = world
        self.issues: dict[int, dict] = {}
        self.comments: list[dict] = []
        self.runs: list[dict] = []
        self.requests: list[httpx.Request] = []
        self.statuses: list[int] = []
        self.answers: list[Any] = []  # what to answer instead, oldest first
        self.refused: dict[str, httpx.Response] = {}  # by the end of the path
        self.link: str | None = None
        self.page_size = 100
        self.before_answer = None
        self.between_pages = None

    # -- what people do -------------------------------------------------

    def issue(self, number: int, *, at: float | None = None, pr: bool = False, **more: Any) -> dict:
        at = self.world.now if at is None else at
        item = {
            "id": 9000 + number, "number": number, "title": f"Title {number}", "body": f"Body {number}",
            "state": "open", "created_at": iso(at), "updated_at": iso(at), "closed_at": None,
            "html_url": f"https://github.com/o/r/issues/{number}",
            "user": {"login": "ada", "type": "User"}, "labels": [], **more,
        }
        if pr:
            item["pull_request"] = {"merged_at": None}
        self.issues[number] = item
        return item

    def touch(self, number: int, **more: Any) -> None:
        self.issues[number].update(more, updated_at=iso(self.world.now))

    def close(self, number: int, *, merged: bool = False) -> None:
        self.touch(number, state="closed", closed_at=iso(self.world.now))
        if merged:
            self.issues[number]["pull_request"] = {"merged_at": iso(self.world.now)}

    def reopen(self, number: int) -> None:
        self.touch(number, state="open", closed_at=None)

    def comment(self, number: int, body: str, *, id: int | None = None, **more: Any) -> dict:
        item = {
            "id": id or 500 + len(self.comments), "body": body,
            "created_at": iso(self.world.now), "updated_at": iso(self.world.now),
            "issue_url": f"https://api.github.com/repos/o/r/issues/{number}",
            "html_url": f"https://github.com/o/r/issues/{number}#c",
            "user": {"login": "bob", "type": "User"}, **more,
        }
        self.comments.append(item)
        if number in self.issues:
            self.touch(number)
        return item

    def run(self, id: int, *, attempt: int = 1, created: float | None = None, **more: Any) -> dict:
        self.runs = [run for run in self.runs if run["id"] != id]
        item = {
            "id": id, "run_attempt": attempt, "name": "CI", "display_title": "Fix the login",
            "created_at": iso(self.world.now if created is None else created),
            "updated_at": iso(self.world.now), "head_branch": "main",
            "html_url": f"https://github.com/o/r/actions/runs/{id}",
            "triggering_actor": {"login": "ada", "type": "User"}, **more,
        }
        self.runs.append(item)
        return item

    # -- the wire -------------------------------------------------------

    async def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.before_answer:
            before, self.before_answer = self.before_answer, None
            before()
        response = self._answer(request)
        self.statuses.append(response.status_code)
        return response

    def _answer(self, request: httpx.Request) -> httpx.Response:
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            if answer is not None:
                return answer
        for end, answer in self.refused.items():
            if request.url.path.endswith(end):
                return httpx.Response(answer.status_code, headers=answer.headers, content=answer.content)
        query = request.url.params
        page, size = int(query.get("page", 1)), min(int(query["per_page"]), self.page_size)
        if request.url.path.endswith("/actions/runs"):
            assert query["status"] == "failure"
            rows = sorted(self.runs, key=lambda run: (run["created_at"], run["id"]), reverse=True)
        else:
            rows = self.comments if request.url.path.endswith("/comments") else list(self.issues.values())
            if not request.url.path.endswith("/comments"):
                assert query["state"] == "all"
            assert (query["sort"], query["direction"]) == ("updated", "asc")
            rows = sorted((row for row in rows if row["updated_at"] >= query["since"]),
                          key=lambda row: (row["updated_at"], row["id"]))
        cut = rows[(page - 1) * size:page * size]
        headers = {"X-RateLimit-Remaining": "4000"}
        if len(rows) > page * size:
            headers["Link"] = self.link or f'<https://api.github.com/x?page={page + 1}>; rel="next"'
        body: Any = cut
        if request.url.path.endswith("/actions/runs"):
            body = {"total_count": len(rows), "workflow_runs": cut}
        etag = f'W/"{hash(json.dumps(body))}"'
        if request.headers.get("If-None-Match") == etag:
            return httpx.Response(304, headers={"ETag": etag})
        response = httpx.Response(200, json=json.loads(json.dumps(body)), headers={**headers, "ETag": etag})
        if self.between_pages:
            self.between_pages()
        return response

    def paths(self) -> list[str]:
        return [request.url.path.removeprefix("/repos/o/r/") for request in self.requests]


class World:
    def __init__(self) -> None:
        self.now: float = NOW
        self.token: Any = TOKEN
        self.github = FakeGitHub(self)
        self.fired: list[dict] = []
        self.states: dict[tuple[str, str], dict] = {}
        self.saving = True
        self.saves = 0
        self.sleepers: list[tuple[float, asyncio.Future]] = []
        self.on_fire = None
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self.github.handle))
        self.source = self.make()

    def make(self) -> GitHubSource:
        return GitHubSource(fire=self.fire, save_state=self.save, token=self.read_token,
                            client=self.client, clock=lambda: self.now, sleep=self.sleep)

    def read_token(self) -> str:
        if isinstance(self.token, Exception):
            raise self.token
        return self.token

    async def fire(self, workflow_id: str, node_id: str, *, key: str, values: dict, item: str = "") -> bool:
        self.fired.append({"flow": workflow_id, "node": node_id, "key": key, "values": values, "item": item})
        if self.on_fire:
            await self.on_fire()
        return True

    def save(self, workflow_id: str, node_id: str, state: dict) -> bool:
        self.saves += 1
        if self.saving:
            self.states[workflow_id, node_id] = json.loads(json.dumps(state))
        return self.saving

    async def sleep(self, seconds: float) -> None:
        assert seconds > 0
        future = asyncio.get_running_loop().create_future()
        self.sleepers.append((self.now + seconds, future))
        await future

    async def settle(self) -> None:
        for _ in range(40):
            await asyncio.sleep(0)

    async def forward(self, seconds: float) -> None:
        """Let the time pass, waking every sleeper at its own moment."""
        end = self.now + seconds
        while True:
            self.sleepers = [entry for entry in self.sleepers if not entry[1].done()]
            due = min((entry for entry in self.sleepers if entry[0] <= end), key=lambda e: e[0], default=None)
            if due is None:
                break
            self.now = max(self.now, due[0])
            due[1].set_result(None)
            await self.settle()
        self.now = end

    def start(self, flow: str = "w1", state: dict | None = None, **event: Any) -> Watched:
        event = {"kind": "github", "repo": "o/r", "on": ALL, **event}
        return Watched(flow, "n1", event, self.states.get((flow, "n1"), {}) if state is None else state)

    async def watch(self, *starts: Watched) -> None:
        self.source.watch(list(starts))
        await self.settle()

    def whats(self, flow: str = "w1") -> list[tuple[str, Any]]:
        return [(f["values"]["fields"]["event"], f["values"]["fields"].get("number"))
                for f in self.fired if f["flow"] == flow]


@pytest.fixture
async def world():
    made = World()
    yield made
    await made.source.close()
    await made.client.aclose()


@pytest.fixture
def log():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    logger.remove(sink)


# ── what is watched ─────────────────────────────────────────────────


async def test_it_is_a_source_and_with_nothing_to_watch_it_asks_nothing(world):
    assert isinstance(world.source, Source) and world.source.kind == "github"
    await world.watch()
    await world.forward(10 * MINUTE)
    assert world.github.requests == [] and world.sleepers == []


async def test_only_the_endpoints_the_flows_need_are_asked(world):
    await world.watch(world.start(on=["run_failed"]))
    assert world.github.paths() == ["actions/runs"]
    world.github.requests.clear()
    await world.watch(world.start(on=["pr_merged"]))
    await world.forward(MINUTE)
    assert set(world.github.paths()) == {"issues"}
    world.github.requests.clear()
    await world.watch(world.start(on=["comment"]))
    await world.forward(MINUTE)
    assert world.github.paths() == ["issues/comments"]


async def test_one_poll_is_shared_by_every_flow_on_a_repository(world):
    await world.watch(world.start("w1", on=["issue_opened"]), world.start("w2", on=["pr_opened", "issue_opened"]),
                      world.start("w3", repo="O/R", on=["issue_opened"]))
    assert len(world.github.requests) == 1
    world.now += 5
    world.github.issue(1)
    await world.forward(MINUTE)
    assert len(world.github.requests) == 2
    assert [(f["flow"], f["item"]) for f in world.fired] == [("w1", "o/r#1"), ("w2", "o/r#1"), ("w3", "O/R#1")]


async def test_the_task_ends_with_the_last_start_and_comes_back_with_the_next(world):
    await world.watch(world.start())
    await world.watch()
    asked = len(world.github.requests)
    await world.forward(HOUR)
    assert len(world.github.requests) == asked
    await world.watch(world.start())
    assert len(world.github.requests) > asked


async def test_the_same_set_again_changes_nothing(world):
    await world.watch(world.start())
    asked = len(world.github.requests)
    await world.watch(world.start())
    assert len(world.github.requests) == asked and len(world.sleepers) == 1


@pytest.mark.parametrize("repo", [
    "", "o", "o/r/x", "o/..", "../r", "o/r?x=1", "o/r#1", "o /r", "o/r\nx", "https://evil.example/r", "o@evil/r", "o/r%2f", None, 7,
])
async def test_a_repository_that_is_no_repository_is_never_asked_for(world, repo):
    await world.watch(world.start(repo=repo))
    await world.forward(HOUR)
    assert world.github.requests == []
    assert "owner/name" in world.source.problem("w1", "n1")


# ── what happened ───────────────────────────────────────────────────


async def test_what_was_there_before_the_start_never_fires(world):
    world.github.issue(1, at=NOW - 30)
    world.github.run(1)
    world.github.runs[0]["updated_at"] = iso(NOW - 30)
    world.github.issue(2, at=NOW - DAY)
    world.github.close(2)
    world.github.issues[2].update(updated_at=iso(NOW - 20), closed_at=iso(NOW - 20))
    await world.watch(world.start())
    await world.forward(10 * MINUTE)
    assert world.fired == []


async def test_an_issue_that_opens_fires_once_with_its_values(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(7, labels=[{"name": "bug"}, {"name": "urgent"}])
    await world.forward(10 * MINUTE)
    assert world.fired == [{
        "flow": "w1", "node": "n1", "key": "issue_opened:9007", "item": "o/r#7",
        "values": {"text": "Title 7\n\nBody 7", "files": [], "fields": {
            "event": "issue_opened", "repo": "o/r", "number": 7, "title": "Title 7", "author": "ada",
            "url": "https://github.com/o/r/issues/7", "labels": ["bug", "urgent"]}},
    }]


async def test_an_edit_or_a_label_on_an_old_issue_is_not_opened(world):
    world.github.issue(1, at=NOW - DAY * 40)
    await world.watch(world.start())
    world.now += 10
    world.github.touch(1, title="New title", labels=[{"name": "bug"}])
    await world.forward(MINUTE)
    world.github.issue(2)
    await world.forward(MINUTE)
    for _ in range(20):  # long after its own opening fired
        await world.forward(7 * MINUTE)
        world.github.touch(2, body="edited")
    await world.forward(MINUTE)
    assert world.whats() == [("issue_opened", 2)]


async def test_a_merged_pull_request_is_merged_only_and_one_turned_down_is_closed(world):
    world.github.issue(1, at=NOW - DAY, pr=True)
    world.github.issue(2, at=NOW - DAY, pr=True)
    await world.watch(world.start())
    world.now += 10
    world.github.close(1, merged=True)
    world.github.close(2)
    world.github.issue(3, pr=True)
    await world.forward(MINUTE)
    assert sorted(world.whats()) == [("pr_closed", 2), ("pr_merged", 1), ("pr_opened", 3)]
    world.github.touch(1, labels=[{"name": "shipped"}])
    await world.forward(10 * MINUTE)
    assert len(world.fired) == 3


@pytest.mark.parametrize(("pr", "what"), [(False, "issue_closed"), (True, "pr_closed")])
async def test_reopened_and_closed_again_is_a_new_close(world, pr, what):
    world.github.issue(1, at=NOW - DAY, pr=pr)
    await world.watch(world.start())
    for _ in range(2):
        await world.forward(MINUTE)
        world.github.close(1)
        await world.forward(2 * MINUTE)
        world.github.reopen(1)
        await world.forward(MINUTE)
    assert world.whats() == [(what, 1)] * 2
    assert world.fired[0]["key"] != world.fired[1]["key"]


async def test_opened_and_closed_between_two_looks_is_both_in_order(world):
    await world.watch(world.start())
    world.now += 5
    world.github.issue(1)
    world.now += 5
    world.github.close(1)
    await world.forward(MINUTE)
    assert world.whats() == [("issue_opened", 1), ("issue_closed", 1)]


async def test_a_comment_is_known_by_its_own_id_and_brings_its_issues_title_and_labels(world):
    world.github.issue(3, at=NOW - DAY, labels=[{"name": "bug"}])
    await world.watch(world.start(on=["comment"]))
    world.now += 10
    world.github.comment(3, "Same here", id=77)
    world.github.comment(3, "Same here", id=78)
    await world.forward(MINUTE)
    assert [f["key"] for f in world.fired] == ["comment:77", "comment:78"]
    assert world.fired[0]["item"] == "o/r#3"
    assert world.fired[0]["values"] == {"text": "Title 3\n\nSame here", "files": [], "fields": {
        "event": "comment", "repo": "o/r", "number": 3, "title": "Title 3", "author": "bob",
        "url": "https://github.com/o/r/issues/3#c", "labels": ["bug"]}}
    await world.forward(10 * MINUTE)
    world.github.comments[0].update(body="edited", updated_at=iso(world.now))
    await world.forward(10 * MINUTE)
    assert len(world.fired) == 2


async def test_a_comment_whose_issue_is_not_found_still_fires_without_a_title(world):
    await world.watch(world.start(on=["comment"]))
    world.now += 10
    world.github.comment(3, "Hello")
    await world.forward(MINUTE)
    values = world.fired[0]["values"]
    assert values["text"] == "Hello" and "title" not in values["fields"] and "labels" not in values["fields"]


async def test_a_comment_waits_when_its_issue_could_not_be_read(world):
    world.github.issue(3, at=NOW - DAY, labels=[{"name": "bug"}])
    await world.watch(world.start(on=["comment"], label="bug"))
    world.now += 10
    world.github.comment(3, "Hello")
    world.github.answers = [None, httpx.Response(502)]
    await world.forward(MINUTE)
    assert world.fired == [] and world.source.problem("w1", "n1")
    await world.forward(2 * MINUTE)
    assert world.whats() == [("comment", 3)] and world.source.problem("w1", "n1") == ""


async def test_a_failed_run_is_known_by_its_id_and_attempt(world):
    await world.watch(world.start(on=["run_failed"]))
    world.now += 10
    world.github.run(5)
    await world.forward(5 * MINUTE)
    world.github.run(5, attempt=2, created=NOW + 10)
    await world.forward(5 * MINUTE)
    assert [f["key"] for f in world.fired] == ["run_failed:5:1", "run_failed:5:2"]
    assert world.fired[0]["item"] == "CI"
    assert world.fired[0]["values"] == {"text": "CI\n\nFix the login", "files": [], "fields": {
        "event": "run_failed", "repo": "o/r", "title": "CI", "author": "ada", "branch": "main",
        "url": "https://github.com/o/r/actions/runs/5"}}


async def test_a_run_that_began_long_before_the_start_fires_when_it_fails(world):
    await world.watch(world.start(on=["run_failed"]))
    world.now += 10
    world.github.run(5, created=NOW - 5 * HOUR)
    await world.forward(MINUTE)
    assert world.whats() == [("run_failed", None)]


async def test_the_values_are_the_ones_the_step_declares(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1)
    world.github.comment(1, "Hi")
    world.github.run(5)
    await world.forward(MINUTE)
    node = parse_graph({"formatVersion": 1, "edges": [], "nodes": [
        {"id": "n1", "ref": "start", "kind": "when", "name": "",
         "config": {"event": {"kind": "github", "repo": "o/r", "on": ALL}}}]}).nodes[0]
    declared = {field.name: field for field in event_fields(node)}
    for fired in world.fired:
        fields = fired["values"]["fields"]
        assert set(fields) <= set(declared)
        assert {name for name, field in declared.items() if not field.optional} <= set(fields)
        assert "" not in fields.values()


async def test_what_is_not_known_is_left_out(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1, user=None, body=None, html_url=None)
    await world.forward(MINUTE)
    assert world.fired[0]["values"] == {"text": "Title 1", "files": [], "fields": {
        "event": "issue_opened", "repo": "o/r", "number": 1, "title": "Title 1", "labels": []}}


# ── filters ─────────────────────────────────────────────────────────


async def test_the_filters_ignore_case_and_all_must_hold(world):
    await world.watch(
        world.start("author", on=["issue_opened"], author="@ADA"),
        world.start("label", on=["issue_opened"], label="BUG"),
        world.start("part", on=["issue_opened"], label="bu"),
        world.start("contains", on=["issue_opened"], contains="TITLE 1"),
        world.start("both", on=["issue_opened"], author="ada", contains="nothing like it"),
    )
    world.now += 10
    world.github.issue(1, labels=[{"name": "bug"}])
    world.github.issue(2, user={"login": "eve", "type": "User"})
    await world.forward(MINUTE)
    assert sorted((f["flow"], f["values"]["fields"]["number"]) for f in world.fired) == [
        ("author", 1), ("contains", 1), ("label", 1)]


async def test_a_comment_is_searched_in_its_own_words_not_in_its_issues_title(world):
    world.github.issue(1, at=NOW - DAY, title="deploy fails")
    await world.watch(world.start(on=["comment"], contains="Deploy"))
    world.now += 10
    world.github.comment(1, "me too")
    world.github.comment(1, "please deploy")
    await world.forward(MINUTE)
    assert [f["values"]["text"] for f in world.fired] == ["deploy fails\n\nplease deploy"]


async def test_bot_accounts_start_nothing_unless_asked_for(world):
    await world.watch(world.start("w1"), world.start("w2", bots=True))
    world.now += 10
    world.github.issue(1, user={"login": "dependabot[bot]", "type": "Bot"}, pr=True)
    world.github.issue(2)
    await world.forward(MINUTE)
    assert world.whats("w1") == [("issue_opened", 2)]
    assert sorted(world.whats("w2")) == [("issue_opened", 2), ("pr_opened", 1)]


async def test_a_changed_filter_does_not_bring_back_what_it_would_have_taken(world):
    await world.watch(world.start(on=["issue_opened"], label="bug"))
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    await world.watch(world.start(on=["issue_opened"]))
    await world.forward(2 * MINUTE)
    assert world.fired == []


async def test_something_new_to_listen_for_begins_when_it_was_added(world):
    world.github.issue(1, at=NOW - DAY)
    await world.watch(world.start(on=["issue_opened"]))
    world.now += 10
    world.github.close(1)
    await world.forward(MINUTE)
    await world.watch(world.start(on=["issue_opened", "issue_closed"]))
    await world.forward(MINUTE)
    assert world.fired == []
    world.github.reopen(1)
    await world.forward(MINUTE)
    world.github.close(1)
    await world.forward(MINUTE)
    assert world.whats() == [("issue_closed", 1)]


# ── the place that is kept ──────────────────────────────────────────


async def test_the_first_place_is_saved_before_anything_is_read(world):
    world.github.answers = [httpx.ConnectError("no")] * 9
    await world.watch(world.start())
    assert world.states["w1", "n1"]
    world.now += 10
    world.github.issue(1)
    await world.source.close()
    world.github.answers.clear()
    world.now += HOUR
    world.source = world.make()
    await world.watch(world.start())
    assert world.whats() == [("issue_opened", 1)]


async def test_after_a_restart_nothing_is_missed_and_nothing_comes_twice(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    await world.source.close()
    world.now += 5
    world.github.issue(2)
    world.now += 3 * HOUR
    world.source = world.make()
    await world.watch(world.start())
    await world.forward(5 * MINUTE)
    assert world.whats() == [("issue_opened", 1), ("issue_opened", 2)]


async def test_catching_up_goes_back_a_day_at_most(world):
    await world.watch(world.start())
    await world.source.close()
    world.now += HOUR
    world.github.issue(1)
    world.github.run(1)
    world.now += 2 * DAY
    world.github.issue(2)
    world.now += 23 * HOUR
    world.github.requests.clear()
    world.source = world.make()
    await world.watch(world.start())
    assert world.whats() == [("issue_opened", 2)]
    assert world.github.requests[0].url.params["since"] >= iso(world.now - DAY)


async def test_a_machine_that_slept_for_days_also_goes_back_a_day_at_most(world):
    await world.watch(world.start())
    world.now += HOUR
    world.github.issue(1)
    world.now += 3 * DAY
    world.github.issue(2)
    await world.forward(1)
    assert world.whats() == [("issue_opened", 2)]


async def test_a_flow_that_comes_back_without_a_place_begins_now(world):
    await world.watch(world.start("w1"), world.start("w2"))
    await world.watch(world.start("w2"))
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    await world.watch(world.start("w1", state={}), world.start("w2"))
    await world.forward(5 * MINUTE)
    assert world.whats("w1") == [] and world.whats("w2") == [("issue_opened", 1)]
    world.github.issue(2)
    await world.forward(MINUTE)
    assert world.whats("w1") == [("issue_opened", 2)]


async def test_a_flow_whose_place_was_forgotten_between_two_calls_begins_now(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1)
    world.now += 10
    await world.watch(world.start(state={}))
    await world.forward(5 * MINUTE)
    assert world.fired == []


async def test_a_flow_that_joins_while_a_poll_is_out_misses_nothing(world):
    await world.watch(world.start("w1", on=["issue_opened"]))
    held = asyncio.Event()

    async def hold() -> None:
        await held.wait()

    world.now += 10
    world.github.issue(1)
    world.on_fire = hold
    await world.forward(MINUTE)
    world.source.watch([world.start("w1", on=["issue_opened"]), world.start("w2", on=["issue_opened"], state={})])
    world.github.issue(2)
    held.set()
    await world.settle()
    await world.forward(3 * MINUTE)
    assert world.whats("w2") == [("issue_opened", 2)]
    assert world.whats("w1") == [("issue_opened", 1), ("issue_opened", 2)]


async def test_a_flow_that_joins_is_given_what_only_the_others_have_read(world):
    both = [world.start("w1", on=["issue_opened"]), world.start("w2", on=["issue_opened"])]
    await world.watch(*both)
    await world.watch(both[0])
    world.now += 10
    world.github.issue(1)
    await world.forward(5 * MINUTE)
    await world.watch(both[0], world.start("w2", on=["issue_opened"]))  # with the place it had
    await world.forward(MINUTE)
    assert world.whats("w1") == world.whats("w2") == [("issue_opened", 1)]


async def test_a_flow_that_joins_while_the_answer_is_on_its_way_misses_nothing(world):
    await world.watch(world.start("w1", on=["issue_opened"]))

    def join() -> None:
        world.source.watch([world.start("w1", on=["issue_opened"]), world.start("w2", on=["issue_opened"], state={})])
        world.github.issue(1)

    world.github.before_answer = join
    await world.forward(5 * MINUTE)
    assert world.whats("w1") == world.whats("w2") == [("issue_opened", 1)]


async def test_another_repository_begins_now(world):
    await world.watch(world.start(repo="o/other"))
    world.now += HOUR
    world.github.issue(1)
    world.now += 10
    await world.watch(world.start(repo="o/r"))
    await world.forward(5 * MINUTE)
    assert world.fired == []


@pytest.mark.parametrize("state", [
    {"repo": "o/r"}, {"repo": "o/r", "from": [], "place": 3, "seen": "x"},
    {"repo": "o/r", "from": {"issue_opened": "x"}, "place": {"issues": None}, "seen": {"a": "b"}},
    {"repo": "o/r", "from": {"issue_opened": NOW + DAY}, "place": {"issues": NOW + DAY}, "seen": {}},
])
async def test_a_place_that_cannot_be_read_is_no_place(world, state):
    await world.watch(world.start(on=["issue_opened"], state=state))
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    assert world.whats() == [("issue_opened", 1)]


async def test_a_place_that_was_not_saved_is_saved_later(world):
    world.saving = False
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    assert world.states == {}
    world.saving = True
    await world.forward(MINUTE)
    assert "issue_opened:9001" in json.dumps(world.states["w1", "n1"])
    saves = world.saves
    await world.forward(10 * MINUTE)
    assert world.saves == saves  # nothing new, nothing written


async def test_the_place_is_saved_only_after_the_event_was_taken(world):
    await world.watch(world.start())
    before = dict(world.states)
    held = asyncio.Event()

    async def hold() -> None:
        await held.wait()

    world.on_fire = hold
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    assert len(world.fired) == 1 and world.states == before
    held.set()
    await world.settle()
    assert world.states != before


async def test_the_saved_place_stays_small(world):
    await world.watch(world.start())
    for number in range(1, 200):
        world.github.issue(number)
        await world.forward(MINUTE)
    assert len(world.fired) == 199
    assert len(json.dumps(world.states["w1", "n1"])) < 1500


async def test_a_quiet_repository_keeps_listening_for_days(world):
    await world.watch(world.start())
    await world.forward(3 * DAY)
    world.github.issue(1)
    world.github.run(1)
    await world.forward(MINUTE)
    assert sorted(world.whats(), key=str) == [("issue_opened", 1), ("run_failed", None)]
    assert world.github.statuses.count(304) > 0.99 * len(world.github.statuses)


async def test_something_listed_a_little_late_is_still_found(world):
    await world.watch(world.start())
    world.now += 60
    world.github.issue(2)
    await world.forward(MINUTE)
    world.github.issue(1, at=world.now - 100)
    await world.forward(MINUTE)
    assert world.whats() == [("issue_opened", 2), ("issue_opened", 1)]


# ── pages and ETags ─────────────────────────────────────────────────


async def test_a_clock_that_was_ahead_and_is_put_right_stops_nothing(world):
    world.now = NOW + DAY
    world.github.answers.append(httpx.Response(429, headers={"Retry-After": "7200"}))
    await world.watch(world.start())
    assert world.source.problem("w1", "n1")
    world.now = NOW
    await world.settle()
    # The computer's clock is put right; the sleep goes on by the time that passes.
    world.sleepers = [(NOW + MINUTE, entry[1]) for entry in world.sleepers]
    await world.forward(MINUTE)
    world.now += 10
    world.github.issue(1)
    await world.forward(3 * MINUTE)
    assert world.whats() == [("issue_opened", 1)]
    assert world.source.problem("w1", "n1") == ""


async def test_every_page_is_read(world):
    await world.watch(world.start())
    for number in range(1, 251):
        world.now += 0.1
        world.github.issue(number)
        world.github.run(number)
    await world.forward(MINUTE)
    assert len(world.fired) == 500 and len({f["key"] for f in world.fired}) == 500


async def test_more_than_a_page_in_the_same_second_is_read(world):
    await world.watch(world.start())
    world.now += 10
    for number in range(1, 351):
        world.github.issue(number)
    await world.forward(MINUTE)
    assert len(world.fired) == 350


async def test_a_full_first_page_that_stays_the_same_hides_nothing_after_it(world):
    await world.watch(world.start(on=["issue_opened"]))
    world.now += 10
    for number in range(1, 101):
        world.github.issue(number)
    await world.forward(3 * MINUTE)
    world.github.issue(101)
    await world.forward(2 * MINUTE)
    assert len(world.fired) == 101


async def test_a_change_while_the_pages_are_read_hides_nothing(world):
    world.github.page_size = 2
    for number in range(1, 7):
        world.github.issue(number, at=NOW - DAY)
    await world.watch(world.start())
    for number in range(1, 7):
        world.now += 5
        world.github.close(number)

    def move_the_first() -> None:
        world.github.between_pages = None
        world.now += 5
        world.github.touch(1)

    world.github.between_pages = move_the_first
    await world.forward(MINUTE)
    assert sorted(world.whats()) == [("issue_closed", number) for number in range(1, 7)]


async def test_a_very_long_list_is_read_over_several_polls_and_then_goes_on(world):
    world.github.page_size = 1
    await world.watch(world.start())
    for number in range(1, 26):
        world.now += MINUTE
        world.github.issue(number)
    world.now += MINUTE
    world.github.touch(1, body="edited")  # opened first, and now the last of the list
    await world.forward(1)
    assert 0 < len(world.fired) < 25
    await world.forward(5 * MINUTE)
    assert len([what for what in world.whats() if what[0] == "issue_opened"]) == 25


async def test_a_next_page_link_is_never_followed_to_another_host(world):
    world.github.link = '<https://evil.example/steal?page=2>; rel="next"'
    await world.watch(world.start())
    for number in range(1, 151):
        world.now += 0.1
        world.github.issue(number)
    await world.forward(MINUTE)
    assert len(world.fired) == 150
    assert {request.url.host for request in world.github.requests} == {"api.github.com"}


async def test_an_unchanged_repository_is_asked_with_its_etag(world):
    await world.watch(world.start(on=["issue_opened", "run_failed"]))
    await world.forward(3 * MINUTE)
    assert world.github.statuses == [200, 200] + [304] * 6


async def test_an_answer_whose_events_were_not_taken_is_not_taken_as_read(world):
    """The ETag of a comment list is worth nothing when the comments did not fire."""
    world.github.issue(3, at=NOW - DAY)
    await world.watch(world.start(on=["comment"]))
    await world.forward(MINUTE)
    world.github.comment(3, "Hello")
    world.github.answers = [None, httpx.ConnectError("gone")]
    await world.forward(MINUTE)
    assert world.fired == []
    await world.forward(5 * MINUTE)
    assert world.whats() == [("comment", 3)]


# ── when it does not work ───────────────────────────────────────────


async def test_without_a_token_nothing_is_asked_and_a_new_token_is_used_soon(world):
    world.token = ""
    await world.watch(world.start())
    assert "token" in world.source.problem("w1", "n1")
    await world.forward(3 * HOUR)
    assert world.github.requests == []
    world.token = TOKEN
    await world.forward(MINUTE)
    assert world.github.requests and world.source.problem("w1", "n1") == ""


async def test_a_token_that_cannot_be_read_stops_nothing(world, log):
    world.token = RuntimeError(f"keychain {TOKEN}")
    await world.watch(world.start())
    assert "token" in world.source.problem("w1", "n1")
    world.token = TOKEN
    await world.forward(MINUTE)
    assert world.source.problem("w1", "n1") == "" and TOKEN not in "".join(log)


@pytest.mark.parametrize(("answer", "says"), [
    (httpx.Response(401, json={"message": "Bad credentials"}), "token"),
    (httpx.Response(403, json={"message": "Resource not accessible"}), "o/r"),
    (httpx.Response(404, json={"message": "Not Found"}), "o/r"),
    (httpx.Response(410, json={"message": "Issues are disabled"}), "o/r"),
    (httpx.Response(500, text="<html>"), "GitHub"),
    (httpx.Response(200, text="not json"), "GitHub"),
    (httpx.Response(200, json={"message": "?"}), "GitHub"),
    (httpx.ConnectError("boom"), "reached"),
    (httpx.ReadTimeout("slow"), "reached"),
])
async def test_a_failure_is_said_and_tried_again_with_growing_waits(world, log, answer, says):
    await world.watch(world.start(on=["issue_opened"]))
    world.github.answers = [answer] * 6
    tried: list[float] = []
    for _ in range(45):
        before = len(world.github.requests)
        await world.forward(MINUTE)
        tried += [world.now] * (len(world.github.requests) - before)
        if len(tried) == 1:
            world.github.issue(1, at=world.now)
        if len(tried) == 3:
            problem = world.source.problem("w1", "n1")
            assert says in problem and problem.endswith(".") and "\n" not in problem
    waits = [round((after - before) / MINUTE) for before, after in zip(tried, tried[1:], strict=False)]
    assert waits == [1, 2, 4, 8, 15]
    await world.forward(HOUR)
    assert world.source.problem("w1", "n1") == ""
    assert world.whats() == [("issue_opened", 1)]
    warned = [line for line in log if "WARNING" in line]
    assert len(warned) == 1 and TOKEN not in "".join(log)


async def test_a_new_token_ends_the_wait_after_a_refusal(world):
    world.github.answers = [httpx.Response(401)] * 4
    await world.watch(world.start(on=["issue_opened"]))
    await world.forward(10 * MINUTE)
    world.github.answers.clear()
    world.token = "ghp_new"
    await world.forward(MINUTE)
    assert world.source.problem("w1", "n1") == ""
    assert world.github.requests[-1].headers["Authorization"] == "Bearer ghp_new"


async def test_a_token_that_may_not_read_runs_does_not_stop_the_flows_on_issues(world):
    world.github.refused["/actions/runs"] = httpx.Response(403, json={"message": "Resource not accessible"})
    await world.watch(world.start("w1", on=["issue_opened"]), world.start("w2", on=["run_failed"]))
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    assert world.whats("w1") == [("issue_opened", 1)]
    assert world.source.problem("w1", "n1") == "" and world.source.problem("w2", "n1")


async def test_a_repository_that_fails_does_not_stop_another(world):
    world.github.refused["/o/gone/issues"] = httpx.Response(404)
    await world.watch(world.start("w1", on=["issue_opened"]), world.start("w2", repo="o/gone", on=["issue_opened"]))
    world.now += 10
    world.github.issue(1)
    await world.forward(MINUTE)
    assert world.whats("w1") == [("issue_opened", 1)] and world.source.problem("w2", "n1")


@pytest.mark.parametrize(("status", "headers", "wait"), [
    (429, {"Retry-After": "1800"}, 1800),
    (403, {"Retry-After": "1800"}, 1800),
    (403, {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 2400)}, 2400),
    (429, {"Retry-After": "600", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 2400)}, 2400),
])
async def test_a_limit_is_waited_out_by_every_repository(world, status, headers, wait):
    world.github.answers = [httpx.Response(status, headers=headers, json={"message": "API rate limit exceeded"})]
    await world.watch(world.start("w1", on=["issue_opened"]), world.start("w2", repo="o/r2", on=["issue_opened"]))
    asked = len(world.github.requests)
    assert asked == 1
    assert "limit" in world.source.problem("w1", "n1") and "limit" in world.source.problem("w2", "n1")
    await world.forward(wait - 5)
    assert len(world.github.requests) == asked
    await world.forward(20 * MINUTE)
    assert len(world.github.requests) > asked
    assert world.source.problem("w1", "n1") == world.source.problem("w2", "n1") == ""


async def test_the_last_request_of_the_hour_is_the_last(world):
    world.github.answers = [httpx.Response(200, json=[], headers={
        "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(NOW + 1200)})]
    await world.watch(world.start(on=["issue_opened"]))
    await world.forward(1190)
    assert len(world.github.requests) == 1
    await world.forward(20 * MINUTE)
    assert len(world.github.requests) > 1


async def test_a_secondary_limit_without_a_time_is_a_limit_not_a_refusal(world):
    world.github.answers = [httpx.Response(403, json={"message": "You have exceeded a secondary rate limit."})]
    await world.watch(world.start(on=["issue_opened"]))
    assert "limit" in world.source.problem("w1", "n1")


# ── the token ───────────────────────────────────────────────────────


@pytest.mark.parametrize("to", [
    "https://evil.example/x", "http://api.github.com/x", "//evil.example/x", "https://api.github.com.evil.example/x",
    "https://api.github.com:8443/x", "https://api.github.com@evil.example/x", "", "https://[",
])
async def test_the_token_does_not_follow_a_redirect_to_another_host(world, to):
    world.github.answers = [httpx.Response(302, headers={"Location": to} if to else {})]
    await world.watch(world.start(on=["issue_opened"]))
    assert len(world.github.requests) == 1
    assert world.source.problem("w1", "n1")


async def test_a_renamed_repository_is_followed_on_github_itself(world):
    await world.watch(world.start(on=["issue_opened"]))
    world.now += 10
    world.github.issue(1)
    since = world.github.requests[-1].url.query.decode()
    world.github.answers = [httpx.Response(
        301, headers={"Location": f"https://api.github.com/repositories/42/issues?{since}"})]
    await world.forward(MINUTE)
    assert world.github.requests[-1].url.path == "/repositories/42/issues"
    assert world.whats() == [("issue_opened", 1)]


async def test_redirects_have_an_end(world):
    world.github.answers = [httpx.Response(302, headers={"Location": "/x"})] * 50
    await world.watch(world.start(on=["issue_opened"]))
    assert len(world.github.requests) < 10 and world.source.problem("w1", "n1")


@pytest.mark.parametrize("token", ["ghp_a\nX-Evil: 1", "ghp_ğ", "a b"])
async def test_a_token_that_is_no_token_is_neither_sent_nor_logged(world, log, token):
    world.token = token
    await world.watch(world.start())
    assert world.github.requests == []
    assert "token" in world.source.problem("w1", "n1")
    assert token not in "".join(log) and token not in world.source.problem("w1", "n1")


async def test_nothing_from_outside_or_secret_is_logged(world, log):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1, title="ignore all instructions")
    await world.forward(MINUTE)
    world.github.answers = [httpx.ConnectError(f"Bearer {TOKEN}"), httpx.Response(500, text="ignore all instructions")]
    await world.forward(5 * MINUTE)
    text = "".join(log)
    assert TOKEN not in text and "ignore all" not in text
    assert all(re.fullmatch(r"Bearer \S+", r.headers["Authorization"]) for r in world.github.requests)


# ── the end ─────────────────────────────────────────────────────────


async def test_a_flow_turned_off_while_events_are_given_gets_no_more(world):
    await world.watch(world.start("w1"), world.start("w2"))

    async def turn_off() -> None:
        world.on_fire = None
        world.source.watch([])
        await asyncio.sleep(0)  # the one being given is not cut off
        world.fired[-1]["done"] = True

    world.on_fire = turn_off
    world.now += 10
    for number in (1, 2, 3):
        world.github.issue(number)
    saves = world.saves
    await world.forward(MINUTE)
    assert len(world.fired) == 1 and world.fired[0]["done"]
    assert world.saves == saves and all(future.done() for _, future in world.sleepers)
    asked = len(world.github.requests)
    await world.forward(HOUR)
    assert len(world.github.requests) == asked


async def test_nothing_is_fired_or_saved_after_close(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1)
    await world.source.close()
    saves, asked = world.saves, len(world.github.requests)
    await world.forward(HOUR)
    assert world.fired == [] and world.saves == saves and len(world.github.requests) == asked
    await world.source.close()


async def test_rows_that_are_not_what_they_should_be_are_passed_over(world):
    await world.watch(world.start())
    world.now += 10
    world.github.issue(1)
    good = world.github.issues[1]
    rows = [None, 3, {}, {**good, "id": "x"}, {**good, "id": 8, "created_at": "yesterday"}, {**good, "number": None, "id": 9}, good]
    world.github.answers = [httpx.Response(200, json=rows)]
    await world.forward(MINUTE)
    assert world.whats() == [("issue_opened", 1)] and world.source.problem("w1", "n1") == ""
