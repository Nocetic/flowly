"""The e-mail starts: a synthetic mailbox over a mock transport, no network and no waiting."""

from __future__ import annotations

import asyncio
import base64
import json
from email.utils import parseaddr
from typing import Any

import httpx
import pytest
from loguru import logger

from flowly.integrations import gmail_reader
from flowly.workflows.models import Node, event_fields
from flowly.workflows.sources import email as email_source
from flowly.workflows.sources.base import Source, Watched
from flowly.workflows.sources.email import (
    ACCESS_ENDED,
    MAX_SEEN,
    NO_ACCESS_NOW,
    NOT_ALLOWED,
    NOT_CONNECTED,
    NOT_REACHED,
    SLOW_DOWN,
    EmailSource,
)

NOW = 1_800_000_000
DAY = 24 * 60 * 60
OWNER = "owner@example.test"
TOKEN = "synthetic-token"
_real_sleep = asyncio.sleep  # the fixture takes the waiting out of the module's own


async def a_moment() -> None:
    """Long enough for a poll over the mock transport, if one was started."""
    await _real_sleep(0.05)


def encoded(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def text_part(text: str, mime: str = "text/plain") -> dict[str, Any]:
    return {"mimeType": mime, "body": {"data": encoded(text)}}


class Mailbox:
    """Gmail as far as the source uses it, on a clock the test moves."""

    def __init__(self) -> None:
        self.now = float(NOW)
        self.mails: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.fail: Any = None  # request -> Response | None
        self.page_size = 100
        self.account: tuple[str | None, str | None] = (TOKEN, OWNER)

    def add(
        self,
        mail_id: str,
        *,
        at: float | None = None,
        sender: str = "Ada <ada@example.test>",
        subject: str | None = "Hello",
        body: str = "The text",
        thread: str | None = None,
        payload: dict[str, Any] | None = None,
        labels: tuple[str, ...] = ("INBOX", "UNREAD"),
        snippet: str = "",
    ) -> None:
        headers = [{"name": "From", "value": sender}]
        if subject is not None:
            headers.append({"name": "Subject", "value": subject})
        headers.append({"name": "Date", "value": "Fri, 15 Jan 2027 08:00:00 +0000"})
        payload = dict(payload or text_part(body))
        payload["headers"] = [*headers, *payload.get("headers", [])]
        self.mails[mail_id] = {
            "id": mail_id,
            "threadId": thread or f"t-{mail_id}",
            "internalDate": str(int((self.now if at is None else at) * 1000)),
            "labelIds": list(labels),
            "snippet": snippet,
            "payload": payload,
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.fail is not None and (answer := self.fail(request)) is not None:
            return answer
        name = request.url.path.split("/messages", 1)[1].strip("/")
        if name:
            mail = self.mails.get(name)
            if mail is None:
                return httpx.Response(404, json={})
            if request.url.params["format"] == "metadata":
                payload = {"mimeType": "x", "headers": mail["payload"]["headers"], "body": {"size": 0}}
                mail = {**mail, "payload": payload}
            return httpx.Response(200, json=mail)
        params = request.url.params
        assert params["labelIds"] == "INBOX"
        words = params["q"].split()
        after = int(next(word for word in words if word.startswith("after:"))[6:])
        assert "-from:me" in words
        found = [
            mail
            for mail in self.mails.values()
            if "INBOX" in mail["labelIds"]
            and int(mail["internalDate"]) / 1000 > after
            and parseaddr(mail["payload"]["headers"][0]["value"])[1] != OWNER
        ]
        found.sort(key=lambda mail: int(mail["internalDate"]), reverse=True)
        start = int(params.get("pageToken", "0"))
        page = found[start : start + self.page_size]
        answer: dict[str, Any] = {"resultSizeEstimate": len(found)}
        if page:
            answer["messages"] = [{"id": m["id"], "threadId": m["threadId"]} for m in page]
        if start + self.page_size < len(found):
            answer["nextPageToken"] = str(start + self.page_size)
        return httpx.Response(200, json=answer)

    def reads(self) -> list[str]:
        return [r.url.path.rsplit("/", 1)[1] for r in self.requests if "/messages/" in r.url.path]


class Host:
    """The service's side, and the source's clock and sleep."""

    def __init__(self, mailbox: Mailbox) -> None:
        self.mailbox = mailbox
        self.fired: list[dict[str, Any]] = []
        self.saved: dict[tuple[str, str], dict[str, Any]] = {}
        self.saves = 0
        self.keeps = True
        self.on_fire: Any = None
        self.waits: list[float] = []
        self.no_access = NOT_CONNECTED
        self._asleep = asyncio.Event()
        self._sleeping: asyncio.Future[None] | None = None
        self.source = self.make()

    def make(self) -> EmailSource:
        return EmailSource(
            self.fire,
            self.save,
            token=lambda: self.mailbox.account,
            no_access=lambda: self.no_access,
            client=lambda: httpx.AsyncClient(transport=httpx.MockTransport(self.mailbox.handle)),
            clock=lambda: self.mailbox.now,
            sleep=self.sleep,
        )

    async def fire(self, workflow_id, node_id, *, key, values, item="") -> bool:
        self.fired.append({"flow": workflow_id, "node": node_id, "key": key, "values": values, "item": item})
        if self.on_fire is not None:
            self.on_fire()
        return True

    def save(self, workflow_id, node_id, state) -> bool:
        self.saves += 1
        if self.keeps:
            self.saved[workflow_id, node_id] = json.loads(json.dumps(state))
        return self.keeps

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)
        self._sleeping = asyncio.get_running_loop().create_future()
        self._asleep.set()
        await self._sleeping

    def start(self, flow: str = "w1", state: dict[str, Any] | None = None, **event: Any) -> Watched:
        return Watched(flow, "n1", {"kind": "email", **event}, state or {})

    async def watch(self, *starts: Watched) -> None:
        """Watch, and wait for the poll it brings to end."""
        self._asleep.clear()
        self.source.watch(list(starts))
        await self.polled()

    async def polled(self) -> None:
        await asyncio.wait_for(self._asleep.wait(), 5)

    async def next(self, seconds: float | None = None) -> None:
        """Let the wait pass (or longer, as a sleeping computer does) and the next poll end."""
        self.mailbox.now += self.waits[-1] if seconds is None else seconds
        self._asleep.clear()
        self._sleeping.set_result(None)
        await self.polled()

    def keys(self, flow: str | None = None) -> list[str]:
        return [event["key"] for event in self.fired if flow in (None, event["flow"])]


@pytest.fixture
def mailbox() -> Mailbox:
    return Mailbox()


@pytest.fixture
async def host(mailbox, monkeypatch):
    async def at_once(_seconds):
        return None

    # The reader's own short retries.
    monkeypatch.setattr(gmail_reader.asyncio, "sleep", at_once)
    made = Host(mailbox)
    yield made
    await made.source.close()


@pytest.fixture
def log():
    lines: list[str] = []
    sink = logger.add(lambda message: lines.append(str(message)), level="TRACE")
    yield lines
    logger.remove(sink)


# ── what a start gives ──────────────────────────────────────────────


async def test_a_new_mail_starts_the_flow_with_what_it_says(host, mailbox):
    assert isinstance(host.source, Source) and host.source.kind == "email"
    await host.watch(host.start())
    mailbox.now += 5
    mailbox.add("m1", thread="t1", sender='"Doe, Jo" <jo@example.test>', subject="An\r\n offer", body="Hi\nthere")
    await host.next(55)
    assert host.fired == [
        {
            "flow": "w1",
            "node": "n1",
            "key": "m1",
            "item": "t1",
            "values": {
                "text": "Hi\nthere",
                "fields": {
                    "from": '"Doe, Jo" <jo@example.test>',
                    "from_address": "jo@example.test",
                    "subject": "An offer",
                    "date": "Fri, 15 Jan 2027 08:00:00 +0000",
                    "message_id": "m1",
                    "thread_id": "t1",
                    "has_files": False,
                },
                "files": [],
            },
        }
    ]


async def test_the_values_are_the_ones_the_start_declares(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1")
    await host.next()
    declared = event_fields(Node(id="n1", ref="start", kind="when", name="", config={"event": {"kind": "email"}}))
    assert set(host.fired[0]["values"]["fields"]) == {item.name for item in declared}


async def test_the_body_is_read_as_text_up_to_the_readers_limit(host, mailbox):
    await host.watch(host.start())
    mailbox.add("html", payload=text_part("<p>One</p><style>x</style><p>Two</p>", "text/html"))
    mailbox.add("long", payload=text_part("a" * 40_000))
    await host.next()
    texts = {event["key"]: event["values"]["text"] for event in host.fired}
    assert texts["html"].split() == ["One", "Two"]
    assert len(texts["long"]) == gmail_reader.MAX_BODY_CHARS


async def test_a_value_that_is_not_known_is_left_out(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1", subject=None, sender="undisclosed")
    await host.next()
    fields = host.fired[0]["values"]["fields"]
    assert "subject" not in fields and "from_address" not in fields
    assert fields["from"] == "undisclosed"


async def test_the_address_is_the_real_one_not_one_in_the_name(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1", sender='"boss@example.test <boss@example.test>" <mallory@example.test>')
    # A name that is encoded comes out of the reader without quotes.
    mailbox.add("m2", sender="=?utf-8?q?Doe=2C_Jo?= <jo@example.test>")
    await host.next()
    addresses = {event["key"]: event["values"]["fields"]["from_address"] for event in host.fired}
    assert addresses == {"m1": "mallory@example.test", "m2": "jo@example.test"}


@pytest.mark.parametrize(
    "part, has_files",
    [
        ({"mimeType": "application/pdf", "filename": "a.pdf", "body": {"attachmentId": "x"}}, True),
        ({"mimeType": "application/pdf", "filename": "a.pdf",
          "headers": [{"name": "Content-Disposition", "value": "inline"}]}, True),
        ({"mimeType": "image/png", "filename": "photo.png",
          "headers": [{"name": "Content-Disposition", "value": "attachment"},
                      {"name": "Content-ID", "value": "<p>"}]}, True),
        ({"mimeType": "image/png", "filename": "logo.png",
          "headers": [{"name": "Content-Disposition", "value": "inline"},
                      {"name": "Content-ID", "value": "<logo>"}]}, False),
    ],
)
async def test_files_are_attached_files_not_a_logo_in_the_text(host, mailbox, part, has_files):
    await host.watch(host.start("any"), host.start("files", files=True))
    related = {"mimeType": "multipart/related", "parts": [text_part("Hi"), part]}
    mailbox.add("m1", payload={"mimeType": "multipart/mixed", "parts": [related]})
    await host.next()
    assert host.fired[0]["values"]["fields"]["has_files"] is has_files
    assert host.keys("files") == (["m1"] if has_files else [])


# ── filters ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "event, starts",
    [
        ({}, True),
        ({"from": "BİLGİ"}, True),
        ({"from": "@shop.example"}, True),
        ({"from": "ada"}, False),
        ({"subject": "fatura"}, True),
        ({"subject": "odeme"}, False),
        ({"contains": "son gün cuma"}, True),
        ({"contains": "FATURANIZ"}, True),
        ({"contains": "salı"}, False),
        ({"from": "shop", "subject": "nothing"}, False),
        ({"files": True}, False),
        ({"from": None, "subject": " "}, True),
    ],
)
async def test_filters_match_a_part_whatever_the_case(host, mailbox, event, starts):
    await host.watch(host.start(**event))
    mailbox.add("m1", sender="Bilgi <info@shop.example>", subject="FATURANIZ", body="Son gün\nCuma.")
    await host.next()
    assert bool(host.fired) is starts


@pytest.mark.parametrize(
    "wanted, starts",
    [
        ("boss@company.com", False),
        ("@company.com", False),
        ("company.com", False),
        ("Boss <boss@company.com>", False),
        ("x@evil.example", True),
        ("X@Evil.Example", True),
        ("@evil.example", True),
        ("evil.example", True),
        ("ada", True),  # a name is a name: anyone's
    ],
)
async def test_an_address_is_compared_with_the_real_one(host, mailbox, wanted, starts):
    await host.watch(host.start(**{"from": wanted}))
    mailbox.add("m1", sender='"Ada boss@company.com" <x@evil.example>')
    await host.next()
    assert bool(host.fired) is starts


@pytest.mark.parametrize("sender", ["a@company.com.evil.example", "xboss@company.com", "a@notcompany.com",
                                    "a@mail.company.com"])
async def test_an_address_or_a_domain_is_whole(host, mailbox, sender):
    await host.watch(host.start(**{"from": "boss@company.com"}), host.start("w2", **{"from": "@company.com"}))
    mailbox.add("m1", sender=sender)
    await host.next()
    assert len(host.fired) == (1 if sender.endswith(("@company.com", ".company.com")) else 0)


async def test_one_poll_serves_every_flow_each_with_its_filters(host, mailbox):
    await host.watch(host.start("a"), host.start("b", subject="offer"), host.start("c", subject="bill"))
    mailbox.add("m1", subject="Offer")
    mailbox.requests.clear()
    await host.next()
    assert [(e["flow"], e["key"]) for e in host.fired] == [("a", "m1"), ("b", "m1")]
    assert len(mailbox.requests) == 2  # the list, and the mail once
    await host.next()
    assert len(mailbox.requests) == 3  # a mail that was looked at is not read again


async def test_a_changed_filter_applies_from_then_on_and_keeps_the_place(host, mailbox):
    await host.watch(host.start(subject="bill"))
    mailbox.add("m1", subject="Offer")
    await host.next()
    host.source.watch([host.start(subject="offer")])
    mailbox.add("m2", subject="Offer")
    await host.next()
    assert host.keys() == ["m2"]


async def test_mail_the_owner_sent_starts_nothing(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1", sender=f"Me <{OWNER}>")
    mailbox.add("m2", sender="Me <alias@example.test>", labels=("INBOX", "SENT"))
    mailbox.add("m3", sender=f"=?utf-8?q?A=2C_B?= <{OWNER.upper()}>")
    await host.next()
    assert host.fired == []


# ── the place ───────────────────────────────────────────────────────


async def test_a_start_never_watched_begins_now(host, mailbox):
    mailbox.add("old", at=NOW - 30)
    await host.watch(host.start())
    await host.next()
    mailbox.add("new")
    await host.next()
    assert host.keys() == ["new"]


async def test_a_new_start_does_not_get_what_an_older_one_catches_up_on(host, mailbox):
    mailbox.add("missed", at=NOW - 3600)
    await host.watch(host.start("old", {"after": NOW - 7200, "seen": {}}), host.start("new"))
    assert [(e["flow"], e["key"]) for e in host.fired] == [("old", "missed")]


async def test_a_resumed_start_catches_up_but_at_most_a_day(host, mailbox):
    mailbox.add("too-old", at=NOW - DAY - 60)
    mailbox.add("missed", at=NOW - DAY + 60)
    mailbox.add("known", at=NOW - 3600)
    await host.watch(host.start(state={"after": NOW - 3 * DAY, "seen": {"known": NOW - 3600}}))
    assert host.keys() == ["missed"]


async def test_a_computer_that_slept_catches_up_in_order(host, mailbox):
    await host.watch(host.start())
    for hour in (5, 1, 3):
        mailbox.add(f"h{hour}", at=NOW + hour * 3600)
    await host.next(8 * 3600)
    assert host.keys() == ["h1", "h3", "h5"]


async def test_mails_of_one_second_and_late_ones_are_neither_missed_nor_doubled(host, mailbox):
    await host.watch(host.start())
    mailbox.add("a", at=NOW + 60)
    await host.next()
    mailbox.add("b", at=NOW + 60)  # the same second, listed after the poll of that second
    mailbox.add("c", at=NOW + 10)  # listed later than it came
    await host.next()
    for _ in range(15):
        await host.next()
    assert sorted(host.keys()) == ["a", "b", "c"]


async def test_more_than_one_page(host, mailbox):
    mailbox.page_size = 3
    await host.watch(host.start())
    for number in range(10):
        mailbox.add(f"m{number}", at=NOW + number)
    await host.next()
    await host.next()
    assert host.keys() == [f"m{number}" for number in range(10)]


async def test_after_a_restart_nothing_is_missed_or_doubled(host, mailbox):
    await host.watch(host.start())
    mailbox.add("before")
    await host.next()
    await host.source.close()
    mailbox.now += 1800
    mailbox.add("between", at=mailbox.now - 900)
    host.source = host.make()
    await host.watch(host.start(state=host.saved["w1", "n1"]))
    assert host.keys() == ["before", "between"]


async def test_the_place_is_saved_before_the_first_request_so_an_offline_start_is_kept(host, mailbox):
    mailbox.fail = lambda request: httpx.Response(503, json={})
    await host.watch(host.start())
    assert host.saved["w1", "n1"]["after"] == NOW


async def test_a_place_that_was_not_saved_is_saved_later(host, mailbox):
    host.keeps = False
    await host.watch(host.start())
    mailbox.add("m1")
    await host.next()
    assert host.saved == {}
    host.keeps = True
    await host.next()
    assert "m1" in host.saved["w1", "n1"]["seen"]
    assert host.keys() == ["m1"]


async def test_a_mail_is_fired_before_its_place_is_saved(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1")
    seen_at_fire = []
    host.on_fire = lambda: seen_at_fire.append(dict(host.saved["w1", "n1"]["seen"]))
    await host.next()
    assert seen_at_fire == [{}]
    assert "m1" in host.saved["w1", "n1"]["seen"]


async def test_the_saved_state_stays_small_and_is_not_written_every_minute(host, mailbox):
    await host.watch(host.start())
    for number in range(MAX_SEEN + 100):
        mailbox.add(f"m{number}", at=NOW + number / 20)
    await host.next()
    assert len(host.fired) == MAX_SEEN + 100
    assert len(host.saved["w1", "n1"]["seen"]) <= MAX_SEEN
    assert len(json.dumps(host.saved["w1", "n1"])) < 20_000
    await host.next()
    assert len(host.fired) == MAX_SEEN + 100
    for _ in range(20):
        await host.next()
    assert host.saved["w1", "n1"]["seen"] == {}
    host.saves = 0
    for _ in range(10):
        await host.next()
    assert host.saves <= 2


@pytest.mark.parametrize(
    "state", [{"after": "x"}, {"after": True}, {"after": -1}, {"after": NOW + 10 * DAY}, {"seen": {"a": 1}}]
)
async def test_a_state_that_makes_no_sense_means_from_now(host, mailbox, state):
    mailbox.add("old", at=NOW - 30)
    await host.watch(host.start(state=state))
    mailbox.add("new", at=NOW + 1)
    await host.next()
    assert host.keys() == ["new"]


async def test_another_mailbox_begins_at_now(host, mailbox):
    await host.watch(host.start())
    mailbox.account = (None, None)
    await host.next()
    mailbox.mails.clear()
    mailbox.add("other", at=mailbox.now + 10)
    mailbox.account = (TOKEN, "second@example.test")
    await host.next(3600)
    mailbox.add("new", at=mailbox.now + 10)
    await host.next()
    assert host.keys() == ["new"]
    assert "second@" not in json.dumps(host.saved["w1", "n1"])


# ── starting and stopping ───────────────────────────────────────────


async def test_nothing_runs_with_no_flow_watched(host, mailbox):
    host.source.watch([])
    await a_moment()
    assert host.source._task is None and mailbox.requests == []
    await host.watch(host.start())
    task, count = host.source._task, len(mailbox.requests)
    host.source.watch([])
    await asyncio.wait_for(task, 5)
    assert len(mailbox.requests) == count


async def test_the_same_set_again_changes_nothing(host, mailbox):
    await host.watch(host.start())
    count, task = len(mailbox.requests), host.source._task
    host.source.watch([host.start()])
    await a_moment()
    assert len(mailbox.requests) == count and host.source._task is task


async def test_a_start_turned_off_during_a_poll_gets_nothing_more_and_saves_nothing(host, mailbox):
    await host.watch(host.start("a"), host.start("b"))
    mailbox.add("m1")
    mailbox.add("m2", at=NOW + 1)

    def turn_off():
        host.on_fire = None
        host.saved.clear()
        host.source.watch([host.start("b")])

    host.on_fire = turn_off
    await host.next()
    assert host.keys("a") == ["m1"] and host.keys("b") == ["m1", "m2"]
    assert list(host.saved) == [("b", "n1")]


async def test_a_start_turned_off_by_the_same_mail_does_not_get_it(host, mailbox):
    await host.watch(host.start("a"), host.start("b"))
    mailbox.add("m1")
    host.on_fire = lambda: host.source.watch([host.start("a")])
    await host.next()
    assert [(e["flow"], e["key"]) for e in host.fired] == [("a", "m1")]


async def test_off_and_on_again_does_not_replay_what_came_in_between(host, mailbox):
    await host.watch(host.start("a"), host.start("b"))
    host.source.watch([host.start("b")])
    mailbox.add("between", at=NOW + 10)
    mailbox.now += 30
    await host.watch(host.start("a"), host.start("b"))
    assert [(e["flow"], e["key"]) for e in host.fired] == [("b", "between")]


async def test_the_last_flow_turned_off_from_inside_its_own_event(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1")
    host.on_fire = lambda: host.source.watch([])
    task = host.source._task
    mailbox.now += 60
    host._sleeping.set_result(None)
    await asyncio.wait_for(task, 5)
    assert task.exception() is None and host.keys() == ["m1"]


async def test_closed_is_closed(host, mailbox):
    await host.watch(host.start())
    task = host.source._task
    await host.source.close()
    await host.source.close()
    count = len(mailbox.requests)
    host.source.watch([host.start()])
    await a_moment()
    assert task.done() and host.source._task is None and len(mailbox.requests) == count


async def test_only_get_requests_are_made(host, mailbox):
    await host.watch(host.start())
    mailbox.add("m1")
    big = {"mimeType": "text/plain", "body": {"data": "!"}}
    mailbox.add("m2", payload=big)
    await host.next()
    await host.next()
    assert len(host.fired) == 2
    assert {request.method for request in mailbox.requests} == {"GET"}
    assert {request.url.host for request in mailbox.requests} == {"gmail.googleapis.com"}
    assert all("UNREAD" in mail["labelIds"] for mail in mailbox.mails.values())


# ── what goes wrong ─────────────────────────────────────────────────


async def test_a_mail_whose_body_cannot_be_read_still_starts_the_flow(host, mailbox):
    await host.watch(host.start())
    file = {"mimeType": "application/pdf", "filename": "a.pdf", "body": {"attachmentId": "x"}}
    broken = {"mimeType": "text/plain", "body": {"data": "not base64!"}}
    mailbox.add("m1", payload={"mimeType": "multipart/mixed", "parts": [broken, file]}, snippet="Tom &amp; Ada")
    await host.next()
    values = host.fired[0]["values"]
    assert values["text"] == "Tom & Ada"
    assert values["fields"]["subject"] == "Hello" and values["fields"]["has_files"] is True
    assert host.source.problem("w1", "n1") == ""


async def test_a_mail_too_large_to_read_starts_with_its_headers(host, mailbox, monkeypatch):
    await host.watch(host.start())
    mailbox.add("m1", body="x" * 5000, snippet="First words")
    monkeypatch.setattr(gmail_reader, "MAX_RESPONSE_BYTES", 2000)
    await host.next()
    values = host.fired[0]["values"]
    assert values["text"] == "First words"
    assert values["fields"]["from_address"] == "ada@example.test"
    assert "has_files" not in values["fields"]


async def test_html_the_parser_gives_up_on_still_starts_the_flow(host, mailbox, monkeypatch):
    await host.watch(host.start())

    def give_up(self, data):
        raise AssertionError("unknown status keyword")

    monkeypatch.setattr(gmail_reader._HTMLText, "feed", give_up)
    mailbox.add("m1", payload=text_part("<![x", "text/html"), snippet="Words")
    await host.next()
    assert host.fired[0]["values"]["text"] == "Words"


async def test_a_mail_deleted_after_it_was_listed_is_passed_over(host, mailbox):
    await host.watch(host.start())
    mailbox.add("gone")
    mailbox.add("here", at=NOW + 1)
    mailbox.fail = lambda request: (
        httpx.Response(404, json={}) if request.url.path.endswith("/gone") else None
    )
    await host.next()
    assert host.keys() == ["here"] and host.source.problem("w1", "n1") == ""


async def test_one_mail_gmail_always_fails_on_does_not_hold_the_others_for_ever(host, mailbox):
    await host.watch(host.start())
    mailbox.add("bad", at=NOW + 1)
    mailbox.add("good", at=NOW + 2)
    mailbox.fail = lambda request: (
        httpx.Response(500, json={}) if request.url.path.endswith("/bad") else None
    )
    await host.next()
    assert host.keys() == [] and host.source.problem("w1", "n1") == NOT_REACHED
    await host.next()
    await host.next()
    assert host.keys() == ["good"] and host.source.problem("w1", "n1") == ""
    mailbox.fail = None
    await host.next()
    assert host.keys() == ["good", "bad"]


async def test_a_failure_half_way_keeps_what_was_done(host, mailbox):
    await host.watch(host.start())
    for number in range(4):
        mailbox.add(f"m{number}", at=NOW + 3600 * number)
    mailbox.fail = lambda request: (
        httpx.Response(429, json={}) if request.url.path.endswith("/m2") else None
    )
    await host.next(4 * 3600)
    assert host.keys() == ["m0", "m1"]
    assert host.source.problem("w1", "n1") == SLOW_DOWN
    mailbox.fail = None
    await host.next()
    assert host.keys() == ["m0", "m1", "m2", "m3"]


def refused(status: int, reason: str = ""):
    errors = [{"reason": reason}] if reason else []
    return lambda request: httpx.Response(status, json={"error": {"errors": errors}})


def unreachable(request):
    raise httpx.ConnectError("no route", request=request)


@pytest.mark.parametrize(
    "fail, problem",
    [
        (refused(401), ACCESS_ENDED),
        (refused(403, "insufficientPermissions"), NOT_ALLOWED),
        (refused(403, "userRateLimitExceeded"), SLOW_DOWN),
        (refused(429), SLOW_DOWN),
        (refused(503), NOT_REACHED),
        (unreachable, NOT_REACHED),
    ],
)
async def test_gmail_failing_is_said_waited_for_and_clears_by_itself(host, mailbox, log, fail, problem):
    mailbox.fail = fail
    await host.watch(host.start())
    assert host.source.problem("w1", "n1") == problem
    assert host.source.problem("other", "n1") == ""
    mailbox.add("meanwhile", at=NOW + 5)
    for _ in range(6):
        await host.next()
    assert host.waits == [60, 120, 240, 480, 900, 900, 900]
    assert len([line for line in log if problem in line]) == 1
    mailbox.fail = None
    await host.next()
    assert host.source.problem("w1", "n1") == ""
    assert host.waits[-1] == 60
    assert host.keys() == ["meanwhile"]


async def test_gmail_not_connected_is_said_and_a_new_start_looks_again_at_once(host, mailbox):
    mailbox.account = (None, None)
    await host.watch(host.start("a"))
    await host.next()
    assert host.source.problem("a", "n1") == NOT_CONNECTED
    assert mailbox.requests == []
    mailbox.account = (TOKEN, OWNER)
    await host.watch(host.start("a"), host.start("b"))
    assert host.source.problem("a", "n1") == "" and host.source.problem("b", "n1") == ""


@pytest.mark.parametrize(
    "saved, problem",
    [
        (None, NOT_CONNECTED),
        ({"refresh_token": "r", "disconnect_pending": True}, NOT_CONNECTED),
        ({"refresh_token": "r", "reauthorize_required": True}, ACCESS_ENDED),
        ({"refresh_token": "r"}, NO_ACCESS_NOW),
    ],
)
def test_why_there_is_no_access(monkeypatch, saved, problem):
    monkeypatch.setattr(email_source.gmail_auth, "load_credentials", lambda: saved)
    assert email_source._no_access() == problem


async def test_a_token_getter_that_breaks_stops_nothing(host, mailbox, log):
    def broken():
        raise RuntimeError(f"{TOKEN} {OWNER}")

    host.source._token = broken
    await host.watch(host.start())
    assert host.source.problem("w1", "n1")
    host.source._token = lambda: mailbox.account
    mailbox.add("m1")
    await host.next()
    assert host.keys() == ["m1"] and host.source.problem("w1", "n1") == ""
    assert TOKEN not in "".join(log) and OWNER not in "".join(log)


async def test_nothing_private_is_logged(host, mailbox, log):
    await host.watch(host.start())
    mailbox.add("secretid1", sender="Ada <ada@private.test>", subject="Secret subject", body="Secret body")
    mailbox.add("secretid2", payload={"mimeType": "text/plain", "body": {"data": "!"}}, subject="Secret subject")
    await host.next()
    mailbox.add("secretid3", subject="Secret subject")
    mailbox.fail = lambda request: (
        httpx.Response(500, text="Secret body") if request.url.path.endswith("/secretid3") else None
    )
    for _ in range(4):
        await host.next()
    said = "".join(log) + host.source.problem("w1", "n1")
    assert log
    for private in ("private.test", OWNER, "ecret", TOKEN, "secretid"):
        assert private not in said
