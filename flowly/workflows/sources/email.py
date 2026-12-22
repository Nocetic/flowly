"""New mail in the main agent's connected Gmail.

Read only: the inbox is listed and each new mail is read once, all with GET
requests through ``GmailReader``. A mail is never changed, not even marked as
read.

One poll serves every start. Each start keeps its own place:

- ``after``: mail that Gmail received before this second is not for it;
- ``seen``: what it has already looked at since then, id to second.

After a poll ``after`` follows the clock ``OVERLAP_SECONDS`` behind, because
Gmail may list a mail some time after it received it. The ids in between are
what keeps that window, and mails of the same second, from starting a flow
twice. ``account`` is a digest of the mailbox's address: a place in one mailbox
means nothing in another.

Mail is written by strangers and read by nobody here: no address, subject,
body, id or token may reach a log line or a problem sentence.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import time
import unicodedata
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import parseaddr
from typing import Any

import httpx
from loguru import logger

from flowly.channels import gmail_auth
from flowly.integrations.gmail_reader import (
    MAX_BODY_CHARS,
    MAX_PAGE,
    GmailReader,
    GmailReadError,
    headers_of,
    message_summary,
    valid_id,
)
from flowly.workflows.sources.base import Fire, SaveState, Watched

POLL_SECONDS = 60
MAX_WAIT_SECONDS = 15 * 60
CATCH_UP_SECONDS = 24 * 60 * 60
OVERLAP_SECONDS = 10 * 60
#: How far a place moves before it is worth a write of its own.
SAVE_EVERY_SECONDS = 5 * 60
MAX_SEEN = 500
#: How often Gmail may fail on one mail before the mails behind it stop waiting for it.
MAX_READ_TRIES = 3
REQUEST_SECONDS = 90
MAX_HEADER_CHARS = 2000
_MAX_PARTS = 500

NOT_CONNECTED = "Gmail is not connected. Connect it to start this flow from new mail."
ACCESS_ENDED = "Gmail no longer lets Flowly in. Connect Gmail again."
NOT_ALLOWED = "Flowly is not allowed to read this Gmail. Connect Gmail again and allow reading mail."
NO_ACCESS_NOW = (
    "Flowly could not sign in to Gmail. It tries again by itself; if this stays, connect Gmail again."
)
SLOW_DOWN = "Gmail asked Flowly to slow down. It tries again by itself."
NOT_REACHED = "Gmail could not be reached. Flowly tries again by itself."
NOT_UNDERSTOOD = "Gmail gave an answer Flowly could not read. It tries again by itself."

_PROBLEMS = {
    "AUTH_REQUIRED": ACCESS_ENDED,
    "FORBIDDEN": NOT_ALLOWED,
    "RATE_LIMITED": SLOW_DOWN,
    "UNAVAILABLE": NOT_REACHED,
}
# Failures of the account, whichever mail was being read.
_ACCOUNT_WIDE = frozenset({"AUTH_REQUIRED", "FORBIDDEN", "RATE_LIMITED"})
_DOMAIN = re.compile(r"[^\s@.]+(?:\.[^\s@.]+)*\.[^\W\d_]{2,}")
_LAST_ADDRESS = re.compile(r"<\s*([^<>\s]+@[^<>\s]+)\s*>[^<>]*\Z")

#: ``(access token, address of the account)``; ``(None, None)`` when there is none. May block.
TokenGetter = Callable[[], tuple[str | None, str | None]]


def _no_access() -> str:
    """Why there is no token, from the saved connection. May block."""
    saved = gmail_auth.load_credentials()
    if not saved or saved.get("disconnect_pending"):
        return NOT_CONNECTED
    return ACCESS_ENDED if saved.get("reauthorize_required") else NO_ACCESS_NOW


def _is_second(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@dataclass(eq=False)
class _Start:
    """One live start and its place. Another object for the same step is another watch."""

    workflow_id: str
    node_id: str
    event: dict[str, Any]
    after: int
    seen: dict[str, int] = field(default_factory=dict)
    account: str = ""
    changed: bool = True
    saved_after: int = 0

    @classmethod
    def of(cls, item: Watched, now: int) -> _Start:
        start = cls(item.workflow_id, item.node_id, dict(item.event), after=now)
        after, seen, account = (item.state.get(key) for key in ("after", "seen", "account"))
        if _is_second(after):
            start.after = start.saved_after = after
            start.changed = False
            if isinstance(seen, dict):
                start.seen = {key: at for key, at in seen.items() if valid_id(key) and _is_second(at)}
            if isinstance(account, str):
                start.account = account
        return start

    def state(self) -> dict[str, Any]:
        saved: dict[str, Any] = {"after": self.after, "seen": dict(self.seen)}
        if self.account:
            saved["account"] = self.account
        return saved

    def begin(self, now: int) -> None:
        self.after, self.seen, self.changed = now, {}, True

    def bound(self, now: int) -> None:
        """Reach back no further than the catch-up, nor (a clock that was set back) ahead of now."""
        self._move(max(min(self.after, now), now - CATCH_UP_SECONDS))

    def advance(self, to: int) -> None:
        """Every mail up to ``to`` was looked at."""
        self._move(max(self.after, to - OVERLAP_SECONDS))
        if len(self.seen) > MAX_SEEN:
            self._move(sorted(self.seen.values())[-MAX_SEEN - 1] + 1)

    def _move(self, after: int) -> None:
        if after != self.after:
            self.after = after
            self.seen = {key: at for key, at in self.seen.items() if at >= after}


@dataclass(frozen=True)
class _Mail:
    id: str
    thread_id: str
    at: int  # the second Gmail received it
    own: bool
    sender: str
    address: str
    subject: str
    date: str
    text: str
    has_files: bool | None  # None: not known

    def values(self) -> dict[str, Any]:
        fields: dict[str, Any] = {
            "from": self.sender,
            "from_address": self.address,
            "subject": self.subject,
            "date": self.date,
            "message_id": self.id,
            "thread_id": self.thread_id,
            "has_files": self.has_files,
        }
        return {
            "text": self.text,
            "fields": {key: value for key, value in fields.items() if value not in ("", None)},
            "files": [],
        }


def _line(value: Any) -> str:
    """A header on one line."""
    return " ".join(value.split())[:MAX_HEADER_CHARS] if isinstance(value, str) else ""


def _address(sender: str) -> str:
    """The address in a From line whose name is already decoded.

    The name is the sender's own text and may hold commas or another address
    in brackets; the real one is the last.
    """
    if match := _LAST_ADDRESS.search(sender):
        return match[1]
    address = parseaddr(sender)[1]
    return address if "@" in address else ""


def _folded(text: str) -> str:
    """For comparing: without case (the Turkish dotted and dotless i included) or line breaks."""
    folded = unicodedata.normalize("NFKC", text).casefold()
    return " ".join(folded.replace("̇", "").replace("ı", "i").split())


def _is_from(wanted: str, mail: _Mail) -> bool:
    """Whether the mail is from ``wanted``: an address, a domain (``@shop.com`` or ``shop.com``) or part of a name.

    An address and a domain (with what is under it) are compared, whole, with
    the real address: the name before it is the sender's own text and may hold
    anyone's.
    """
    wanted = _folded(wanted)
    if " " in wanted and "@" in wanted:
        wanted = _folded(_address(wanted)) or wanted
    address = _folded(mail.address)
    if "@" in wanted.lstrip("@"):
        return wanted == address
    if wanted.startswith("@") or _DOMAIN.fullmatch(wanted):
        return f".{address.rpartition('@')[2]}".endswith(f".{wanted.lstrip('@')}")
    return wanted in _folded(mail.sender)


def _matches(event: dict[str, Any], mail: _Mail) -> bool:
    """Whether the mail passes every filter. What is not known of it passes none."""
    wanted = event.get("from")
    if isinstance(wanted, str) and not _is_from(wanted, mail):
        return False
    for key, value in (
        ("subject", mail.subject),
        ("contains", f"{mail.subject}\n{mail.text}"),
    ):
        wanted = event.get(key)
        if isinstance(wanted, str) and _folded(wanted) not in _folded(value):
            return False
    return mail.has_files is True or not event.get("files")


def _has_files(payload: dict[str, Any]) -> bool:
    """Whether a file is attached. A picture the text itself shows (a logo) is not one."""
    parts, looked = [payload], 0
    while parts and looked < _MAX_PARTS:
        part = parts.pop()
        looked += 1
        if not isinstance(part, dict):
            continue
        headers = headers_of(part)
        attached = headers.get("content-disposition", "").strip().lower().startswith("attachment")
        shown = str(part.get("mimeType", "")).lower().startswith("image/") and "content-id" in headers
        if attached or (part.get("filename") and not shown):
            return True
        children = part.get("parts")
        if isinstance(children, list):
            parts.extend(children)
    return False


class _Reader(GmailReader):
    """Keeps the mail being read, so what is known of it outlives a body that cannot be read."""

    def __init__(self, client: httpx.AsyncClient, token: str):
        super().__init__(client, token)
        self.mail: dict[str, Any] | None = None
        self.whole = False  # or only its headers

    async def get(self, path: str, params: Any = None) -> dict:
        try:
            async with asyncio.timeout(REQUEST_SECONDS):
                data = await super().get(path, params)
        except (TimeoutError, httpx.HTTPError):
            raise GmailReadError("UNAVAILABLE", "Gmail could not be reached.") from None
        if params and params.get("format"):
            self.mail, self.whole = data, params["format"] == "full"
        return data


class EmailSource:
    """The ``email`` starts."""

    kind = "email"

    def __init__(
        self,
        fire: Fire,
        save_state: SaveState,
        *,
        token: TokenGetter | None = None,
        no_access: Callable[[], str] = _no_access,
        client: Callable[[], httpx.AsyncClient] = httpx.AsyncClient,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ):
        """``client`` opens the HTTP client of one poll, which closes it.

        ``no_access`` says, when ``token`` gives none, why.
        """
        self._fire = fire
        self._save_state = save_state
        self._token = token or gmail_auth.get_valid_access_token
        self._no_access = no_access
        self._client = client
        self._clock = clock
        self._sleep = sleep
        self._starts: dict[tuple[str, str], _Start] = {}
        self._task: asyncio.Task[None] | None = None
        self._wake = asyncio.Event()
        self._closed = False
        self._problem = ""
        self._failures = 0
        self._tries: dict[str, int] = {}  # mail id -> polls in which Gmail failed on it

    # ── the source ──────────────────────────────────────────────────

    def watch(self, starts: list[Watched]) -> None:
        if self._closed:
            return
        now = int(self._clock())
        live: dict[tuple[str, str], _Start] = {}
        added = False
        for item in starts:
            key = (item.workflow_id, item.node_id)
            start = self._starts.get(key)
            if start is None:
                start, added = _Start.of(item, now), True
            else:
                start.event = dict(item.event)
            live[key] = start
        self._starts = live
        # A new start is polled for at once: its place is saved, and the owner,
        # who may just have connected Gmail, is not left with an old problem.
        # The task is never cancelled here: this may be called from inside the
        # very event it is telling the service about. It ends by itself.
        if added or not live:
            self._wake.set()
        if live and (self._task is None or self._task.done()):
            self._task = asyncio.get_running_loop().create_task(self._run(), name="workflow-email")

    def problem(self, workflow_id: str, node_id: str) -> str:
        return self._problem if (workflow_id, node_id) in self._starts else ""

    async def close(self) -> None:
        self._closed = True
        self._starts = {}
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    # ── polling ─────────────────────────────────────────────────────

    async def _run(self) -> None:
        while self._starts:
            self._wake.clear()
            try:
                problem = await self._poll()
            except Exception as error:  # noqa: BLE001 - a source never stops the host
                logger.error("[Workflows] the e-mail poll failed ({})", type(error).__name__)
                problem = NOT_UNDERSTOOD
            self._tell(problem)
            await self._pause()
        self._problem, self._failures = "", 0
        self._tries.clear()

    def _tell(self, problem: str) -> None:
        if problem and problem != self._problem:
            logger.warning("[Workflows] e-mail starts: {}", problem)
        elif self._problem and not problem:
            logger.info("[Workflows] e-mail starts: Gmail works again")
        self._problem = problem
        self._failures = self._failures + 1 if problem else 0

    async def _pause(self) -> None:
        wait = min(POLL_SECONDS * 2 ** min(max(self._failures - 1, 0), 10), MAX_WAIT_SECONDS)
        waits = [asyncio.ensure_future(self._sleep(wait)), asyncio.ensure_future(self._wake.wait())]
        try:
            await asyncio.wait(waits, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiting in waits:
                waiting.cancel()
            await asyncio.gather(*waits, return_exceptions=True)

    def _is_live(self, start: _Start) -> bool:
        return self._starts.get((start.workflow_id, start.node_id)) is start

    def _keep(self, start: _Start) -> None:
        if not self._is_live(start):
            return
        if start.changed or start.after - start.saved_after >= SAVE_EVERY_SECONDS:
            if self._save_state(start.workflow_id, start.node_id, start.state()):
                start.changed, start.saved_after = False, start.after

    async def _poll(self) -> str:
        """Look once for every live start; what is wrong, or ""."""
        begun = int(self._clock())
        for start in list(self._starts.values()):
            start.bound(begun)
            self._keep(start)
        token, address = await asyncio.to_thread(self._token)
        if not token:
            return await asyncio.to_thread(self._no_access)
        starts = list(self._starts.values())
        if not starts:
            return ""
        self._use_account(starts, address or "", begun)

        problem, looked_to = "", 0
        try:
            async with self._client() as client:
                reader = _Reader(client, token)
                listed = await self._list(reader, min(start.after for start in starts))
                # Oldest first: flows start in the order the mail came, and when
                # Gmail fails half way the place is right up to there.
                for mail_id, thread_id in reversed(listed.items()):
                    waiting = [s for s in starts if mail_id not in s.seen and self._is_live(s)]
                    if not waiting:
                        continue
                    mail = await self._read(reader, mail_id, thread_id, address or "", begun)
                    if mail is None:
                        continue
                    for start in waiting:
                        await self._offer(start, mail)
                    looked_to = max(looked_to, min(mail.at, begun))
            looked_to = begun
            self._tries = {key: count for key, count in self._tries.items() if key in listed}
        except GmailReadError as error:
            problem = _PROBLEMS.get(error.code, NOT_UNDERSTOOD)
        for start in starts:
            start.advance(looked_to)
            self._keep(start)
        return problem

    def _use_account(self, starts: list[_Start], address: str, now: int) -> None:
        if not address:
            return
        account = hashlib.sha256(address.casefold().encode()).hexdigest()[:16]
        for start in starts:
            if start.account == account:
                continue
            if start.account:
                start.begin(now)
            start.account, start.changed = account, True

    async def _offer(self, start: _Start, mail: _Mail) -> None:
        if not self._is_live(start):
            return
        if mail.at >= start.after and not mail.own and _matches(start.event, mail):
            await self._fire(
                start.workflow_id,
                start.node_id,
                key=mail.id,
                values=mail.values(),
                item=mail.thread_id,
            )
        start.seen[mail.id] = mail.at
        start.changed = True

    # ── reading ─────────────────────────────────────────────────────

    async def _list(self, reader: _Reader, after: int) -> dict[str, str]:
        """The inbox since ``after``, newest first: mail id to thread id.

        ``GmailReader.list_messages`` would read every mail of the overlap
        again in each poll; here only the new ones are read.
        """
        params: dict[str, Any] = {
            "labelIds": ["INBOX"],
            # One second early: whether Gmail's "after" takes the second itself
            # is not said, and each start checks the time anyway.
            "q": f"after:{max(after - 1, 0)} -from:me",
            "maxResults": MAX_PAGE,
            "includeSpamTrash": "false",
        }
        found: dict[str, str] = {}
        pages: set[str] = set()
        while True:
            page = await reader.get("messages", params)
            entries, following = page.get("messages", []), page.get("nextPageToken")
            if not isinstance(entries, list):
                raise GmailReadError("INVALID_RESPONSE", "Gmail returned an invalid result page.")
            for entry in entries:
                if isinstance(entry, dict) and valid_id(entry.get("id")):
                    thread = entry.get("threadId")
                    found.setdefault(entry["id"], thread if valid_id(thread) else entry["id"])
            if not following:
                return found
            if not isinstance(following, str) or following in pages:
                raise GmailReadError("INVALID_RESPONSE", "Gmail returned an invalid page token.")
            pages.add(following)
            params["pageToken"] = following

    async def _read(
        self, reader: _Reader, mail_id: str, thread_id: str, account: str, now: int
    ) -> _Mail | None:
        """The mail, with what can be known of it; ``None`` when that is nothing.

        Raises when reading should stop and be tried again later.
        """
        reader.mail = None
        body: str | None = None
        try:
            summary = await reader.read_message(mail_id, body_limit=MAX_BODY_CHARS)
            body = summary["body"]
        except GmailReadError as error:
            if error.code == "NOT_FOUND" and reader.mail is None:
                return None  # deleted since it was listed
            if error.code in _ACCOUNT_WIDE or self._try_again(mail_id, error):
                raise
            summary = await self._read_outline(reader, mail_id)
        except Exception:  # noqa: BLE001 - a stranger wrote it; the parsers may give up in any way
            summary = await self._read_outline(reader, mail_id)
        if summary is None:
            logger.warning("[Workflows] e-mail starts: a mail could not be read and was passed over")
            return None
        self._tries.pop(mail_id, None)

        labels = summary["labels"]
        sender = _line(summary["from"])
        address = _address(sender)
        snippet = summary["snippet"] if isinstance(summary["snippet"], str) else ""
        received = summary["received_at"]
        thread = summary["thread_id"]
        return _Mail(
            id=mail_id,
            thread_id=thread if valid_id(thread) else thread_id,
            at=int(datetime.fromisoformat(received).timestamp()) if received else now,
            own="SENT" in labels or bool(account and address.casefold() == account.casefold()),
            sender=sender,
            address=address,
            subject=_line(summary["subject"]),
            date=_line(summary["date"]),
            # Gmail's own first words of a body that cannot be read, which it gives as HTML.
            text=html.unescape(snippet) if body is None else body,
            has_files=self._files_of(reader),
        )

    def _try_again(self, mail_id: str, error: GmailReadError) -> bool:
        if error.code != "UNAVAILABLE":
            return False
        self._tries[mail_id] = self._tries.get(mail_id, 0) + 1
        return self._tries[mail_id] < MAX_READ_TRIES

    @staticmethod
    async def _read_outline(reader: _Reader, mail_id: str) -> dict[str, Any] | None:
        """Headers and first words of a mail whose body cannot be read."""
        try:
            if reader.mail is None:
                await reader.get(f"messages/{mail_id}", {"format": "metadata"})
            return message_summary(reader.mail or {}, mail_id)
        except GmailReadError as error:
            if error.code in _ACCOUNT_WIDE:
                raise
            return None

    @staticmethod
    def _files_of(reader: _Reader) -> bool | None:
        payload = (reader.mail or {}).get("payload")
        if not reader.whole or not isinstance(payload, dict):
            return None
        try:
            return _has_files(payload)
        except GmailReadError:
            return None
