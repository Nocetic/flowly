"""Starts from GitHub: one quiet poll per repository, shared by every flow on it.

GitHub has no feed of "what happened" that is both complete and prompt, so each
event is worked out from what its lists say now: an issue opened at its
``created_at``, closed at its ``closed_at``, a pull request merged at its
``merged_at``. A list is asked for what *changed* since a place, and an old
issue with a new label is in it too; what counts is the event's own time, not
the change's.

A start keeps three things (``_Start.state``), all small:

- ``from``: for each event it listens for, when it began to. Nothing older
  fires, also when the event was added to a start that was already live.
- ``place``: for each list, the time up to which everything has been read.
- ``seen``: the events from ``place`` on that were already dealt with, taken
  or not, so a filter changed later does not bring one back.

``place`` stays ``OVERLAP`` behind the newest change that was read, because a
list may show something a little late. It follows GitHub's clock, not ours,
and stands still while nothing happens, so the request stays the same and its
ETag makes the answer a 304, which costs nothing of the hourly limit.

Two lists grow from the old to the new (``sort=updated``), and their next page
is asked by time, not by the link GitHub offers: an issue that changes while
the pages are read moves to the end and shifts the rest, which would hide one
at every page's edge. It also means no address from an answer is ever used,
except a redirect, which is followed on ``api.github.com`` alone.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import re
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from email.utils import parsedate_to_datetime
from typing import Any

import httpx
from loguru import logger

from flowly.workflows.models import GITHUB_EVENTS, GITHUB_REPO_PATTERN, MAX_OUTPUT_CHARS
from flowly.workflows.sources.base import Fire, SaveState, Watched

__all__ = ["GitHubSource"]

_HOST = "api.github.com"
_API = f"https://{_HOST}"
_TIMEOUT = 20.0
_PER_PAGE = 100
_MAX_PAGES = 10  # of one list in one poll; the next poll goes on from there
_MAX_REDIRECTS = 3

POLL_SECONDS = 60
MAX_WAIT = 15 * 60
CATCH_UP = 24 * 3600
OVERLAP = 5 * 60
MAX_LIMIT_WAIT = 24 * 3600
# A place that stood still this long is brought up to QUIET_PLACE ago, so a
# restart after quiet days does not read them again. An hour, not a minute:
# this is the one place taken from our own clock, which may be wrong.
QUIET = 12 * 3600
QUIET_PLACE = 3600
# Failed runs are listed by when they were made, not by when they failed. One
# that took longer than this, or an older one run again, is found only among
# the newest hundred failures.
LONG_RUN = 24 * 3600
MAX_SEEN = 1000

# In this order, so that an issue's opening comes before its first comment.
_LISTS = ("issues", "comments", "runs")
_LIST_OF = {
    "issue_opened": "issues", "issue_closed": "issues",
    "pr_opened": "issues", "pr_merged": "issues", "pr_closed": "issues",
    "comment": "comments", "run_failed": "runs",
}
_PATHS = {"issues": "issues", "comments": "issues/comments", "runs": "actions/runs"}
_WORDS = {"issues": "the issues", "comments": "the comments", "runs": "the workflow runs"}

_TOKEN = re.compile(r"[\x21-\x7e]+")
_NO_TOKEN = "GitHub is not connected. Add a GitHub token in the settings."
_BAD_TOKEN = "The GitHub token cannot be used: it has a space or another character a token never has."
_REFUSED = "GitHub did not accept the token. It may have expired; add a new one in the settings."
_LIMITED = "GitHub's limit on requests is used up. Flowly looks again when it lifts."
_UNREACHABLE = "GitHub could not be reached. Flowly tries again by itself."
_TROUBLE = "GitHub did not answer as it should. Flowly tries again by itself."
_BAD_REPO = "This is not a GitHub repository. Write it as owner/name."


class _Failure(Exception):  # noqa: N818 - it carries a sentence for the owner
    """A poll that did not work. ``wide``: the repository's other lists would fail the same way."""

    def __init__(self, problem: str, *, wide: bool = False, until: float = 0.0) -> None:
        super().__init__(problem)
        self.problem = problem
        self.wide = wide
        self.until = until


# ── what an answer says ─────────────────────────────────────────────


@dataclass(frozen=True)
class _Event:
    what: str
    key: str
    at: int
    number: int | None
    title: str
    body: str
    author: str
    bot: bool
    url: str
    labels: tuple[str, ...] | None  # None: not known
    branch: str = ""
    item: str = ""  # when it is not about a number

    def values(self, repo: str) -> dict[str, Any]:
        fields: dict[str, Any] = {"event": self.what, "repo": repo}
        if self.number is not None:
            fields["number"] = self.number
        known = {"title": self.title, "author": self.author, "url": self.url, "branch": self.branch}
        fields.update({name: value for name, value in known.items() if value})
        if self.labels is not None:
            fields["labels"] = list(self.labels)
        text = "\n\n".join(part for part in (self.title, self.body) if part)
        return {"text": text[:MAX_OUTPUT_CHARS], "fields": fields, "files": []}


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _whole(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def _time(value: Any) -> int | None:
    if not isinstance(value, str):
        return None
    try:
        read = dt.datetime.fromisoformat(value)
        return int((read if read.tzinfo else read.replace(tzinfo=dt.UTC)).timestamp())
    except (ValueError, OverflowError):
        return None


def _iso(at: int) -> str:
    return dt.datetime.fromtimestamp(at, dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _account(value: Any) -> tuple[str, bool]:
    """An account's name, and whether it is a bot's."""
    if not isinstance(value, dict):
        return "", False
    login = _text(value.get("login"))
    return login, value.get("type") == "Bot" or login.endswith("[bot]")


def _labels(row: dict[str, Any]) -> tuple[str, ...]:
    raw = row.get("labels")
    names = [_text(entry.get("name") if isinstance(entry, dict) else entry)
             for entry in (raw if isinstance(raw, list) else [])]
    return tuple(name for name in names if name)


def _issue_events(row: dict[str, Any]) -> list[_Event]:
    """What has happened to one issue or pull request, as far as it shows now."""
    ident, number = _whole(row.get("id")), _whole(row.get("number"))
    if ident is None or number is None:
        return []
    pull = row.get("pull_request")
    author, bot = _account(row.get("user"))

    def event(what: str, key: str, at: int) -> _Event:
        return _Event(what=what, key=key, at=at, number=number, title=_text(row.get("title")),
                      body=_text(row.get("body")), author=author, bot=bot,
                      url=_text(row.get("html_url")), labels=_labels(row))

    found: list[_Event] = []
    if (opened := _time(row.get("created_at"))) is not None:
        what = "issue_opened" if pull is None else "pr_opened"
        found.append(event(what, f"{what}:{ident}", opened))
    merged = _time(pull.get("merged_at")) if isinstance(pull, dict) else None
    closed = _time(row.get("closed_at"))
    if merged is not None:
        found.append(event("pr_merged", f"pr_merged:{ident}", merged))
    elif closed is not None:
        what = "issue_closed" if pull is None else "pr_closed"
        # With its time: it can be opened again and closed again.
        found.append(event(what, f"{what}:{ident}:{closed}", closed))
    return found


def _comment_events(row: dict[str, Any]) -> list[_Event]:
    ident, at = _whole(row.get("id")), _time(row.get("created_at"))
    about = re.search(r"/issues/([0-9]{1,15})\Z", _text(row.get("issue_url")))
    if ident is None or at is None or about is None:
        return []
    author, bot = _account(row.get("user"))
    return [_Event(what="comment", key=f"comment:{ident}", at=at, number=int(about[1]), title="",
                   body=_text(row.get("body")), author=author, bot=bot,
                   url=_text(row.get("html_url")), labels=None)]


def _run_events(row: dict[str, Any]) -> list[_Event]:
    # ``updated_at`` is when the attempt ended; the list has no other time for it.
    ident, at = _whole(row.get("id")), _time(row.get("updated_at"))
    if ident is None or at is None:
        return []
    author, bot = _account(row.get("triggering_actor") or row.get("actor"))
    name = _text(row.get("name")) or _text(row.get("path"))
    return [_Event(what="run_failed", key=f"run_failed:{ident}:{_whole(row.get('run_attempt')) or 1}",
                   at=at, number=None, title=name, body=_text(row.get("display_title")),
                   author=author, bot=bot, url=_text(row.get("html_url")), labels=None,
                   branch=_text(row.get("head_branch")), item=name)]


_EVENTS_IN: dict[str, Callable[[dict[str, Any]], list[_Event]]] = {
    "issues": _issue_events, "comments": _comment_events, "runs": _run_events,
}


# ── one start ───────────────────────────────────────────────────────


def _times(raw: Any, latest: int) -> dict[str, int]:
    """Names with a time, from a saved place; what is not one is left out."""
    if not isinstance(raw, dict):
        return {}
    return {name: min(at, latest) for name, at in raw.items() if _whole(at) is not None}


class _Start:
    """A live start and its place. Compared by identity: a changed one is another."""

    def __init__(self, watched: Watched, repo: str, state: dict[str, Any], now: int) -> None:
        event = watched.event
        self.key = (watched.workflow_id, watched.node_id)
        self.event = event
        self.repo = repo
        raw_on = event.get("on")
        on = [what for what in GITHUB_EVENTS if isinstance(raw_on, list) and what in raw_on]
        if not isinstance(state.get("repo"), str) or state["repo"].lower() != repo.lower():
            state = {}
        begins, places = _times(state.get("from"), now), _times(state.get("place"), now)
        self.begins = {what: begins.get(what, now) for what in on}
        self.places = {name: places.get(name, now)
                       for name in _LISTS if any(_LIST_OF[what] == name for what in on)}
        self.seen = {key: at for key, at in _times(state.get("seen"), now).items()
                     if _LIST_OF.get(key.partition(":")[0]) in self.places}
        self.kept = bool(state)  # the service holds a place for it
        self.unsaved = True
        self._author = _text(event.get("author")).lstrip("@").casefold()
        self._label = _text(event.get("label")).casefold()
        self._contains = _text(event.get("contains")).casefold()
        self._bots = event.get("bots") is True

    def state(self) -> dict[str, Any]:
        return {"repo": self.repo, "from": dict(self.begins), "place": dict(self.places),
                "seen": dict(self.seen)}

    def is_new(self, event: _Event, floor: int) -> bool:
        begins = self.begins.get(event.what)
        return (begins is not None and event.key not in self.seen
                and event.at >= max(begins, floor, self.places[_LIST_OF[event.what]]))

    def takes(self, event: _Event, *, but_label: bool = False) -> bool:
        if event.bot and not self._bots:
            return False
        if self._author and event.author.casefold() != self._author:
            return False
        if self._contains:
            # A comment's title is its issue's: every comment there would match.
            words = event.body if event.what == "comment" else f"{event.title}\n{event.body}"
            if self._contains not in words.casefold():
                return False
        return but_label or not self._label or self._label in [name.casefold() for name in event.labels or ()]

    def not_after(self, now: int) -> None:
        self.begins = _times(self.begins, now)
        self.places = _times(self.places, now)
        self.unsaved = True

    def saw(self, event: _Event) -> None:
        self.seen[event.key] = event.at
        self.unsaved = True

    def advance(self, name: str, place: int) -> None:
        if place <= self.places[name]:
            return
        self.places[name] = place
        kept = {key: at for key, at in self.seen.items()
                if at >= place or _LIST_OF[key.partition(":")[0]] != name}
        if len(kept) > MAX_SEEN:
            kept = dict(sorted(kept.items(), key=lambda entry: entry[1])[-MAX_SEEN:])
        self.seen = kept
        self.unsaved = True


# ── one repository ──────────────────────────────────────────────────


@dataclass
class _List:
    """One list of a repository: when to ask again, and what is known of the last answer."""

    due: float = 0.0
    failures: int = 0
    problem: str = ""
    etag: tuple[int, str] | None = None  # the ``since`` it was asked with, and the ETag
    resume: int | None = None  # where a list too long for one poll goes on


@dataclass(frozen=True)
class _Read:
    rows: list[dict[str, Any]] = field(default_factory=list)
    newest: int | None = None
    etag: str = ""
    resume: int | None = None


@dataclass(eq=False)
class _Repo:
    name: str  # as the first start on it writes it
    starts: dict[tuple[str, str], _Start] = field(default_factory=dict)
    lists: dict[str, _List] = field(default_factory=dict)
    task: asyncio.Task[None] | None = None
    firing: bool = False
    clock: float = 0.0  # our clock at the last look


class GitHubSource:
    """Watches the repositories of every live GitHub start (``sources.base.Source``)."""

    kind = "github"

    def __init__(
        self,
        *,
        fire: Fire,
        save_state: SaveState,
        token: Callable[[], str],
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """``token`` reads the setting anew each time, so a new one is used without a restart."""
        self._fire = fire
        self._save_state = save_state
        self._read_token = token
        self._client = client
        self._own_client: httpx.AsyncClient | None = None
        self._clock = clock
        self._sleep = sleep
        self._repos: dict[str, _Repo] = {}
        self._unusable: set[tuple[str, str]] = set()
        self._tasks: set[asyncio.Task[None]] = set()
        self._token: str | None = None  # the last one read; None: never
        self._token_problem = ""
        self._limited_until = 0.0  # the limit is the token's, so it holds for every repository

    # -- the source ----------------------------------------------------

    def watch(self, starts: list[Watched]) -> None:
        now = int(self._clock())
        live = {key: start for repo in self._repos.values() for key, start in repo.starts.items()}
        wanted: dict[str, dict[tuple[str, str], _Start]] = {}
        self._unusable = set()
        for watched in starts:
            key = (watched.workflow_id, watched.node_id)
            repo = _text(watched.event.get("repo"))
            if not GITHUB_REPO_PATTERN.fullmatch(repo):
                self._unusable.add(key)
                continue
            start, state = live.get(key), watched.state
            if start is not None and start.kept and not state:
                start = None  # its place was forgotten: turned off and on since the last call
            if start is None:
                start = _Start(watched, repo, state, now)
            elif start.event != watched.event:
                # Our own place is newer than the one it comes with.
                kept = start.kept
                start = _Start(watched, repo, start.state(), now)
                start.kept = kept
            # GitHub's names do not tell large letters from small ones.
            wanted.setdefault(repo.lower(), {})[key] = start

        for name in [name for name in self._repos if name not in wanted]:
            self._drop(name)
        for name, group in wanted.items():
            repo_now = self._repos.get(name)
            if repo_now is None:
                repo_now = self._repos[name] = _Repo(next(iter(group.values())).repo)
            if repo_now.starts == group:
                continue
            repo_now.starts = group
            needed = {list_name for start in group.values() for list_name in start.places}
            # An unchanged answer is news to a start that has not read it yet.
            repo_now.lists = {
                list_name: replace(repo_now.lists.get(list_name, _List()), etag=None, resume=None)
                for list_name in _LISTS if list_name in needed
            }
            if repo_now.task is None:
                repo_now.task = asyncio.get_running_loop().create_task(
                    self._run(name, repo_now), name=f"workflow-github:{name}"
                )
                self._tasks.add(repo_now.task)
                repo_now.task.add_done_callback(self._tasks.discard)

    def problem(self, workflow_id: str, node_id: str) -> str:
        key = (workflow_id, node_id)
        if key in self._unusable:
            return _BAD_REPO
        for repo in self._repos.values():
            if key in repo.starts:
                return next((repo.lists[name].problem for name in repo.starts[key].places
                             if repo.lists[name].problem), "")
        return ""

    async def close(self) -> None:
        self._repos.clear()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        own, self._own_client = self._own_client, None
        if own is not None:
            await own.aclose()

    def _drop(self, name: str) -> None:
        repo = self._repos.pop(name)
        # While it hands an event over, the service may be the one calling:
        # that is not cut off, and the task ends by itself right after.
        if repo.task is not None and not repo.firing:
            repo.task.cancel()

    # -- the poll ------------------------------------------------------

    async def _run(self, name: str, repo: _Repo) -> None:
        while self._repos.get(name) is repo:
            await self._look(name, repo)
            if self._repos.get(name) is not repo:
                return
            due = min((entry.due for entry in repo.lists.values()), default=self._clock() + POLL_SECONDS)
            # Never asleep for longer than a minute: a new token, a list a new
            # start needs and a Mac that was asleep are all noticed by then.
            await self._sleep(min(max(due - self._clock(), 1.0), POLL_SECONDS))

    async def _look(self, name: str, repo: _Repo) -> None:
        """Ask every list whose time has come."""
        self._look_at_clock(repo)
        self._keep(name, repo)
        self._look_at_token()
        issues: dict[int, dict[str, Any]] = {}  # by number, for the comments read after them
        due = [entry for entry in _LISTS if entry in repo.lists and repo.lists[entry].due <= self._clock()]
        for index, entry in enumerate(due):
            if self._repos.get(name) is not repo:
                return
            if entry not in repo.lists:
                continue
            started = self._clock()
            try:
                if self._token_problem:
                    raise _Failure(self._token_problem, wide=True)
                await self._poll(name, repo, entry, issues)
            except _Failure as error:
                failure = error
            except Exception as error:  # noqa: BLE001 - a source never stops the host
                # Its words may hold what GitHub, or a header, said.
                logger.warning("A GitHub start failed unexpectedly: {}", type(error).__name__)
                failure = _Failure(_TROUBLE)
            else:
                self._worked(repo, entry, started)
                continue
            finally:
                self._keep(name, repo)
            for failed in due[index:] if failure.wide else [entry]:
                self._failed(repo, failed, failure)
            if failure.wide:
                return

    def _worked(self, repo: _Repo, name: str, started: float) -> None:
        entry = repo.lists.get(name)
        if entry is None:
            return
        had, entry.problem, entry.failures = entry.problem, "", 0
        entry.due = started + POLL_SECONDS
        if had and not any(other.problem for other in repo.lists.values()):
            logger.info("GitHub starts on {} work again.", repo.name)

    def _failed(self, repo: _Repo, name: str, failure: _Failure) -> None:
        entry = repo.lists.get(name)
        if entry is None:
            return
        if all(other.problem != failure.problem for other in repo.lists.values()):
            logger.warning("GitHub starts on {}: {}", repo.name, failure.problem)
        entry.problem = failure.problem
        wait = min(POLL_SECONDS * 2 ** min(entry.failures, 10), MAX_WAIT)
        entry.failures += 1
        entry.due = max(self._clock() + wait, failure.until)

    def _look_at_clock(self, repo: _Repo) -> None:
        """A clock that was ahead and is put right must not keep the lists waiting for the time it had shown."""
        now, before = self._clock(), repo.clock
        repo.clock = now
        if now >= before - POLL_SECONDS:
            return
        self._limited_until = 0.0
        for entry in repo.lists.values():
            entry.due, entry.resume = 0.0, None
        for start in repo.starts.values():
            start.not_after(int(now))

    def _look_at_token(self) -> None:
        try:
            token = _text(self._read_token())
        except Exception as error:  # noqa: BLE001
            if self._token != "":
                logger.warning("The GitHub token could not be read: {}", type(error).__name__)
            token = ""
        if token == self._token:
            return
        self._token = token
        self._token_problem = "" if _TOKEN.fullmatch(token) else _BAD_TOKEN if token else _NO_TOKEN
        # What kept the old one waiting says nothing about this one.
        self._limited_until = 0.0
        for repo in self._repos.values():
            for entry in repo.lists.values():
                entry.due, entry.failures = 0.0, 0

    def _keep(self, name: str, repo: _Repo) -> None:
        if self._repos.get(name) is not repo:
            return
        for start in repo.starts.values():
            if start.unsaved and self._save_state(*start.key, start.state()):
                start.unsaved = False
                start.kept = True

    async def _poll(self, name: str, repo: _Repo, what: str, issues: dict[int, dict[str, Any]]) -> None:
        """Read one list, give its new events, and move the places on."""
        entry, now = repo.lists[what], int(self._clock())
        starts = [start for start in repo.starts.values() if what in start.places]
        floor = now - CATCH_UP
        oldest = min(start.places[what] for start in starts)
        since = max(floor, entry.resume if entry.resume is not None else oldest)
        etag = entry.etag[1] if entry.etag is not None and entry.etag[0] == since else ""
        read = await (self._runs(repo, since, etag) if what == "runs" else self._changed(repo, what, since, etag))
        if what == "issues":
            issues.update({row["number"]: row for row in read.rows if _whole(row.get("number")) is not None})

        # The sort is stable: in one second, opened stays before closed.
        events = sorted((event for row in read.rows for event in _EVENTS_IN[what](row)), key=lambda event: event.at)
        if what == "comments":
            events = await self._about(repo, starts, events, issues, floor)
        for start in starts:
            for event in events:
                if not start.is_new(event, floor):
                    continue
                if self._repos.get(name) is not repo or repo.starts.get(start.key) is not start:
                    break
                await self._give(repo, start, event)

        if self._repos.get(name) is not repo:
            return
        # A set that changed meanwhile has put a fresh list in this one's place.
        entry.resume = read.resume
        entry.etag = (since, read.etag) if read.etag else None
        if read.resume is not None:
            return  # what is left has older events too, so the places wait for the end
        for start in starts:
            if read.newest is not None:
                start.advance(what, min(read.newest, now) - OVERLAP)
            if start.places[what] < now - QUIET:
                start.advance(what, now - QUIET_PLACE)

    async def _give(self, repo: _Repo, start: _Start, event: _Event) -> None:
        if start.takes(event):
            item = f"{start.repo}#{event.number}" if event.number is not None else event.item or start.repo
            repo.firing = True
            try:
                # False needs no second try, so every answer is the end of it.
                await self._fire(*start.key, key=event.key, values=event.values(start.repo), item=item)
            finally:
                repo.firing = False
        start.saw(event)

    async def _about(
        self, repo: _Repo, starts: list[_Start], events: list[_Event],
        issues: dict[int, dict[str, Any]], floor: int,
    ) -> list[_Event]:
        """The comments with their issue's title and labels, which the list of comments leaves out.

        A comment also changes its issue, so the issues changed since the
        oldest new comment hold them all: one request, and only when a flow
        would take one.
        """
        new = [event for event in events if any(
            start.is_new(event, floor) and start.takes(event, but_label=True) for start in starts)]
        missing = [event.at for event in new if event.number not in issues]
        if missing:
            read = await self._changed(repo, "issues", min(missing) - 1, "")
            issues.update({row["number"]: row for row in read.rows if _whole(row.get("number")) is not None})
        return [
            replace(event, title=_text(row.get("title")), labels=_labels(row))
            if (row := issues.get(event.number or 0)) is not None else event
            for event in events
        ]

    # -- the lists -----------------------------------------------------

    async def _changed(self, repo: _Repo, what: str, since: int, etag: str) -> _Read:
        """The issues or comments changed since then, the oldest change first."""
        found: dict[Any, dict[str, Any]] = {}
        begin, page, newest, tag = since, 1, None, ""
        for asked in range(_MAX_PAGES):
            params: dict[str, Any] = {"sort": "updated", "direction": "asc", "since": _iso(begin), "per_page": _PER_PAGE}
            if what == "issues":
                params["state"] = "all"
            if page > 1:
                params["page"] = page
            response = await self._get(repo, what, params, "" if asked else etag)
            if response.status_code == 304:
                return _Read(etag=etag)
            rows, more = _page(response)
            found.update({row.get("id"): row for row in rows})
            last = max((at for row in rows if (at := _time(row.get("updated_at"))) is not None), default=None)
            if last is not None:
                newest = max(last, newest or 0)
            if not more:
                # With more than one page, an unchanged first one says nothing of the rest.
                tag = "" if asked else response.headers.get("ETag", "")
                return _Read(list(found.values()), newest, tag)
            if last is not None and last - 1 > begin:
                begin, page = last - 1, 1
            else:
                page += 1  # a whole page within a second
        return _Read(list(found.values()), newest, resume=max(begin, since + 1))

    async def _runs(self, repo: _Repo, since: int, etag: str) -> _Read:
        """The failed runs, the newest first: this list cannot be asked for what changed."""
        found: list[dict[str, Any]] = []
        tag = ""
        for page in range(1, _MAX_PAGES + 1):
            params: dict[str, Any] = {"status": "failure", "per_page": _PER_PAGE}
            if page > 1:
                params["page"] = page
            response = await self._get(repo, "runs", params, "" if page > 1 else etag)
            if response.status_code == 304:
                return _Read(etag=etag)
            rows, more = _page(response, "workflow_runs")
            found += rows
            made = min((at for row in rows if (at := _time(row.get("created_at"))) is not None), default=None)
            if not more or made is None or made < since - LONG_RUN:
                tag = "" if page > 1 or more else response.headers.get("ETag", "")
                break
        newest = max((at for row in found if (at := _time(row.get("updated_at"))) is not None), default=None)
        return _Read(found, newest, tag)

    # -- the request ---------------------------------------------------

    async def _get(self, repo: _Repo, what: str, params: dict[str, Any], etag: str) -> httpx.Response:
        if self._clock() < self._limited_until:
            raise _Failure(_LIMITED, wide=True, until=self._limited_until)
        headers = {
            "Authorization": f"Bearer {self._token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "flowly-workflows",
            **({"If-None-Match": etag} if etag else {}),
        }
        if self._client is None and self._own_client is None:
            self._own_client = httpx.AsyncClient()
        client = self._client or self._own_client
        assert client is not None
        # The errors' own words are never passed on: they can hold a header.
        try:
            url = httpx.URL(f"{_API}/repos/{repo.name}/{_PATHS[what]}", params=params)
            for _ in range(_MAX_REDIRECTS + 1):
                response = await client.get(url, headers=headers, timeout=_TIMEOUT, follow_redirects=False)
                if response.status_code not in (301, 302, 303, 307, 308):
                    self._check(response, repo, what)
                    return response
                # A renamed repository answers with its new address.
                location = response.headers.get("Location", "")
                url = url.join(location)
                if not location or (url.scheme, url.host, url.port, url.userinfo) != ("https", _HOST, None, b""):
                    break
        except (httpx.HTTPError, OSError):
            raise _Failure(_UNREACHABLE, wide=True) from None
        except (httpx.InvalidURL, UnicodeError):
            pass
        raise _Failure(_TROUBLE)

    def _check(self, response: httpx.Response, repo: _Repo, what: str) -> None:
        """Nothing for an answer that can be used, else the failure it means."""
        status, headers = response.status_code, response.headers
        used_up = headers.get("X-RateLimit-Remaining") == "0"
        if status in (200, 304):
            if used_up:
                self._limited_until = self._limit_end(response)
            return
        if status == 429 or (status == 403 and (
            used_up or "Retry-After" in headers or "rate limit" in response.text[:2000].lower()
        )):
            self._limited_until = self._limit_end(response)
            raise _Failure(_LIMITED, wide=True, until=self._limited_until)
        if status == 401:
            raise _Failure(_REFUSED, wide=True)
        if status == 403:
            raise _Failure(f"The GitHub token may not read {_WORDS[what]} of {repo.name}.")
        if status == 404:
            raise _Failure(f"There is no repository {repo.name} on GitHub, or the token cannot see it.")
        if status == 410:
            raise _Failure(f"GitHub says {_WORDS[what]} of {repo.name} are turned off.")
        raise _Failure(_TROUBLE)

    def _limit_end(self, response: httpx.Response) -> float:
        """When to ask again after a limit, on our clock; a minute when GitHub does not say."""
        headers, now = response.headers, self._clock()
        waits: list[float] = []
        sent = _header_time(headers.get("Date", ""))
        there = sent if sent is not None else now  # GitHub's times are on its own clock
        after = headers.get("Retry-After", "").strip()
        if after.isascii() and after.isdigit():
            waits.append(float(after[:9]))
        elif (until := _header_time(after)) is not None:
            waits.append(until - there)
        reset = headers.get("X-RateLimit-Reset", "").strip()
        if headers.get("X-RateLimit-Remaining") == "0" and reset.isascii() and reset.isdigit():
            waits.append(float(reset[:12]) - there + 1)
        return now + min(max(waits, default=float(POLL_SECONDS)), MAX_LIMIT_WAIT)


def _header_time(value: str) -> float | None:
    try:
        return parsedate_to_datetime(value).timestamp() if value else None
    except (ValueError, TypeError, OverflowError):
        return None


def _page(response: httpx.Response, inside: str = "") -> tuple[list[dict[str, Any]], bool]:
    """A page's rows, and whether there is another. GitHub may send a short page in the middle."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if inside:
        body = body.get(inside) if isinstance(body, dict) else None
    if not isinstance(body, list):
        raise _Failure(_TROUBLE)
    return ([row for row in body if isinstance(row, dict)],
            len(body) >= _PER_PAGE or 'rel="next"' in response.headers.get("Link", ""))
