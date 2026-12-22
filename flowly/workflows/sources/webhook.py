"""Starts a flow from a web request to its own address.

The address is ``/hooks/workflows/<token>`` on the gateway, or the Flowly
server's public form of it. The token is the whole secret: whoever has it can
start the flow, and nothing else. It is made by ``address``, kept in the
start's saved state, and never said in a config, a log or an error.

Both ways in, the gateway's route and the server's ``workflows.hook`` call,
end in ``receive``, so one set of rules answers them. A token works only while
its flow is on: ``watch`` gives the live starts, and any other token is
``NOT_FOUND``, whether it was never made, was renewed, or its flow is off.

The sender is a stranger who was given an address. A refusal names the field
that is missing, never what was sent.
"""

from __future__ import annotations

import asyncio
import contextvars
import hashlib
import hmac
import json
import re
import secrets
import time
import uuid
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs

from loguru import logger

from flowly.workflows.models import AnswerField, parse_answer_field
from flowly.workflows.runners.agent import validate_answer
from flowly.workflows.sources.base import Fire, SaveState, Watched

__all__ = [
    "HOOK_PATH", "INVALID", "MAX_BODY_BYTES", "MAX_REQUESTS_A_MINUTE", "NOT_FOUND", "NOT_TEXT", "RATE_LIMITED",
    "TOO_LARGE", "UNAVAILABLE", "HookResult", "ReadBody", "WebhookSource", "event_key",
]

#: Where the gateway takes a request; the token follows.
HOOK_PATH = "/hooks/workflows/"
MAX_BODY_BYTES = 256 * 1024
MAX_REQUESTS_A_MINUTE = 60
_MINUTE = 60.0

NOT_FOUND = "NOT_FOUND"
INVALID = "INVALID"
RATE_LIMITED = "RATE_LIMITED"
TOO_LARGE = "TOO_LARGE"
NOT_TEXT = "NOT_TEXT"
UNAVAILABLE = "UNAVAILABLE"
_STATUS = {"": 202, NOT_FOUND: 404, INVALID: 400, RATE_LIMITED: 429, TOO_LARGE: 413, NOT_TEXT: 415, UNAVAILABLE: 503}

_TOKEN_BYTES = 32
_TOKEN = re.compile(r"[A-Za-z0-9_-]{43}")  # what token_urlsafe(32) gives
_MAX_KEY_CHARS = 200
_CHARSET = re.compile(r";\s*charset\s*=\s*\"?([^\s\";]+)", re.IGNORECASE)
_UTF8_NAMES = frozenset({"utf-8", "utf8", "us-ascii", "ascii"})
_WANTED = {
    "text": "a text that is not empty", "number": "a number", "yes_no": "true or false",
    "list": "a list of texts", "choice": "one of its choices",
}

#: Reads a request's body up to the given size; None when it is larger.
ReadBody = Callable[[int], Awaitable[bytes | None]]


@dataclass(frozen=True)
class HookResult:
    """What the caller is told: no ``code`` when the request was taken."""

    code: str = ""
    message: str = ""
    retry_after: int = 0  # seconds, for RATE_LIMITED

    @property
    def ok(self) -> bool:
        return not self.code

    @property
    def status(self) -> int:
        return _STATUS[self.code]


_TAKEN = HookResult()
_UNKNOWN = HookResult(NOT_FOUND, "There is nothing at this address.")
_NOT_NOW = HookResult(UNAVAILABLE, "The request could not be taken. Try again in a moment.")


@dataclass
class _Live:
    """One start that can be called now."""

    workflow_id: str
    node_id: str
    token: str
    fields: tuple[AnswerField, ...]
    taken: deque[float] = field(default_factory=deque)  # when its last requests came, oldest first


class WebhookSource:
    """Hears of each request as it arrives; it runs no task and makes no request."""

    kind = "webhook"

    def __init__(
        self, fire: Fire, save_state: SaveState, *, clock: Callable[[], float] = time.monotonic,
        listening: Callable[[], Awaitable[None]] | None = None,
    ) -> None:
        """``listening`` returns once ``watch`` was given the live starts (a request may come before)."""
        self._fire = fire
        self._listening = listening
        self._save_state = save_state
        self._clock = clock
        # By the token's digest, so finding one says nothing of how much of a guess was right.
        self._live: dict[bytes, _Live] = {}
        self._without_address: set[tuple[str, str]] = set()

    # ── the source ──────────────────────────────────────────────────

    def watch(self, starts: list[Watched]) -> None:
        live: dict[bytes, _Live] = {}
        without: set[tuple[str, str]] = set()
        for start in starts:
            if start.event.get("kind") != self.kind:
                continue
            token = _saved_token(start.state)
            if token is None:
                without.add((start.workflow_id, start.node_id))
                continue
            name = _digest(token)
            before = self._live.get(name)
            live[name] = _Live(start.workflow_id, start.node_id, token, _declared(start.event),
                               before.taken if before is not None else deque())
        self._live, self._without_address = live, without

    def problem(self, workflow_id: str, node_id: str) -> str:
        if (workflow_id, node_id) in self._without_address:
            return "This start has no web address yet. Open its settings to make one."
        return ""

    async def close(self) -> None:
        self._live, self._without_address = {}, set()

    # ── the address ─────────────────────────────────────────────────

    def address(self, workflow_id: str, node_id: str, renew: bool, state: Mapping[str, Any]) -> str:
        """The start's token: the one in its saved ``state``, or a new one, saved.

        Works for a flow that is off too, so the address can be given out
        before the flow is turned on. With ``renew`` the old one stops here,
        before this returns. ``RuntimeError`` when the new one was not saved;
        the old one then still works.
        """
        token = _saved_token(state)
        if token is not None and not renew:
            return token
        token = secrets.token_urlsafe(_TOKEN_BYTES)
        if not self._save_state(workflow_id, node_id, {**state, "token": token}):
            raise RuntimeError("The start's web address could not be saved.")
        for name, live in list(self._live.items()):
            if (live.workflow_id, live.node_id) == (workflow_id, node_id):
                del self._live[name]
                self._live[_digest(token)] = _Live(workflow_id, node_id, token, live.fields, live.taken)
        return token

    # ── a request ───────────────────────────────────────────────────

    async def receive(
        self, token: str, body: bytes | ReadBody, content_type: str = "", key: str = ""
    ) -> HookResult:
        """Start the token's flow with ``body``. Raises only what reading the body raises.

        ``body`` may be the way to read it: it is then read only for a token
        that is known and within its limit, and never past ``MAX_BODY_BYTES``.
        ``key`` names the request (``event_key``); the same one again is taken
        and starts nothing.
        """
        live = self._find(token)
        if live is None and self._listening is not None:
            try:
                await self._listening()
            except Exception as exc:
                # Not "unknown": the sender would take that for good and not try again.
                logger.warning("[Workflows] A web request came while the flows could not be read: {}",
                               type(exc).__name__)
                return _NOT_NOW
            live = self._find(token)
        if live is None:
            return _UNKNOWN
        wait = self._over_limit(live)
        if wait:
            return HookResult(RATE_LIMITED, f"At most {MAX_REQUESTS_A_MINUTE} requests a minute.", retry_after=wait)
        if not isinstance(body, bytes):
            read = await body(MAX_BODY_BYTES)
            # The address may have been renewed, or the flow turned off, while the body came in.
            live = self._find(token)
            if live is None:
                return _UNKNOWN
        else:
            read = body
        if read is None or len(read) > MAX_BODY_BYTES:
            return HookResult(TOO_LARGE, f"The body must be at most {MAX_BODY_BYTES // 1024} KiB.")
        text = _text(read, content_type)
        if text is None:
            return HookResult(NOT_TEXT, "The body must be UTF-8 text, such as JSON.")
        fields, problem = _read_fields(live.fields, text, form=_is_form(content_type))
        if problem:
            return HookResult(INVALID, problem)
        try:
            # A context of its own: the account a request came in with is not the flow's.
            taken = await asyncio.create_task(
                self._tell(live, key=_bounded(key), values={"text": text, "fields": fields, "files": []}),
                name="workflow-web-request", context=contextvars.Context(),
            )
        except Exception as exc:
            # By its type alone: the error may hold what was sent.
            logger.warning("[Workflows] A web request could not start flow {}: {}", live.workflow_id, type(exc).__name__)
            return _NOT_NOW
        # Not taken also means "seen before" or "too much waits", which the flow's
        # history says. Only a flow turned off at this very moment is no longer here.
        return _TAKEN if taken or self._find(token) is not None else _UNKNOWN

    async def _tell(self, live: _Live, *, key: str, values: dict[str, Any]) -> bool:
        return await self._fire(live.workflow_id, live.node_id, key=key, values=values)

    def _find(self, token: Any) -> _Live | None:
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            return None
        live = self._live.get(_digest(token))
        return live if live is not None and hmac.compare_digest(live.token, token) else None

    def _over_limit(self, live: _Live) -> int:
        """0 and the request counted, or the seconds until there is room. Refused ones do not count."""
        now = self._clock()
        while live.taken and now - live.taken[0] >= _MINUTE:
            live.taken.popleft()
        if len(live.taken) >= MAX_REQUESTS_A_MINUTE:
            return max(1, int(live.taken[0] + _MINUTE - now + 0.999))
        live.taken.append(now)
        return 0


# ── what a request says ─────────────────────────────────────────────


_MAX_FORM_FIELDS = 200
# A ticked box is sent as "on"; a box not ticked is not sent at all.
_FORM_YES_NO = {"on": True, "yes": True, "true": True, "1": True, "no": False, "false": False, "0": False, "off": False}


def event_key(headers: Mapping[str, str]) -> str:
    """The name the sender gave the request, so that its second try starts nothing; "" when it gave none."""
    for name in ("Idempotency-Key", "X-GitHub-Delivery"):
        value = (headers.get(name) or "").strip()
        if value:
            return value
    return ""


def _bounded(key: Any) -> str:
    said = key.strip() if isinstance(key, str) else ""
    if not said:
        return uuid.uuid4().hex
    return said if len(said) <= _MAX_KEY_CHARS else hashlib.sha256(said.encode("utf-8", "surrogatepass")).hexdigest()


def _text(body: bytes, content_type: Any) -> str | None:
    """The body as text; None when it is not UTF-8 or says it is something else."""
    charset = _CHARSET.search(content_type) if isinstance(content_type, str) else None
    if charset is not None and charset[1].lower() not in _UTF8_NAMES:
        return None
    try:
        return body.decode("utf-8-sig")
    except UnicodeDecodeError:
        return None


def _is_form(content_type: Any) -> bool:
    said = content_type.partition(";")[0].strip().lower() if isinstance(content_type, str) else ""
    return said == "application/x-www-form-urlencoded"


def _form_values(fields: tuple[AnswerField, ...], text: str) -> dict[str, Any]:
    """What an ordinary web form sends, each value in its field's type; a page sends only text."""
    try:
        sent = parse_qs(text, keep_blank_values=False, max_num_fields=_MAX_FORM_FIELDS)
    except ValueError:
        return {}
    values: dict[str, Any] = {}
    for item in fields:
        given = sent.get(item.name)
        if not given:
            continue
        said = given[-1].strip()
        if item.type == "list":
            values[item.name] = given
        elif item.type == "yes_no":
            values[item.name] = _FORM_YES_NO.get(said.lower(), said)
        elif item.type == "number":
            try:
                number = float(said)
                values[item.name] = int(number) if number.is_integer() else number
            except (ValueError, OverflowError):
                values[item.name] = said
        else:
            values[item.name] = given[-1]
    return values


def _read_fields(
    fields: tuple[AnswerField, ...], text: str, *, form: bool = False
) -> tuple[dict[str, Any], str]:
    """The declared values from the JSON object or web form ``text`` is, or a sentence naming the first missing.

    A value of the wrong type is left out where the flow can do without it.
    """
    if not fields:
        return {}, ""
    try:
        raw = _form_values(fields, text) if form else json.loads(text)
    except (ValueError, RecursionError):
        raw = None
    given = raw if isinstance(raw, dict) else None
    clean: dict[str, Any] = {}
    for item in fields:
        value = given.get(item.name) if given is not None else None
        # The flow reads these values with the same check, so what passes here is not lost there.
        good, _problems = validate_answer((item,), {item.name: value})
        if item.name in good:
            clean[item.name] = good[item.name]
        elif item.optional:
            continue
        elif given is None:
            return {}, f'The body must be a JSON object, or a web form, with the field "{item.name}".'
        elif value is None:
            return {}, f'The field "{item.name}" is missing.'
        else:
            return {}, f'The field "{item.name}" must be {_WANTED[item.type]}.'
    return clean, ""


def _declared(event: Mapping[str, Any]) -> tuple[AnswerField, ...]:
    raw = event.get("fields")
    parsed = [parse_answer_field(entry) for entry in raw] if isinstance(raw, list) else []
    return tuple(item for item in parsed if item is not None)


def _saved_token(state: Mapping[str, Any]) -> str | None:
    token = state.get("token")
    return token if isinstance(token, str) and _TOKEN.fullmatch(token) else None


def _digest(token: str) -> bytes:
    return hashlib.sha256(token.encode("ascii")).digest()
