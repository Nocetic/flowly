"""The ``send`` step: delivers a message to a channel, the owner's devices or an e-mail address.

The text is the step's own ``text`` with its references filled in or, when it
has none, the texts of the steps before it; the files are theirs. Files with
no text are sent as they are; with neither, the step fails. A trial
delivers nothing and records what it would have sent and to whom.

A delivery is not idempotent: once ``deliver`` is called, part of it may have
gone out. So the runner calls it at most once and never again by itself, not
on an error and not after a restart (``reattach`` gives up and the step shows
as interrupted for the owner to decide). A delivery that is not plainly
confirmed fails the step; it is never reported as sent.

An e-mail goes to one address, written on the step or brought by what started
the flow (``{{start.email}}`` of a form, ``{{start.from_address}}`` of a mail);
no step can choose it. It is asked about every time. The first call of ``run`` opens an
``ask`` wait that shows all of the mail and keeps it in the wait's ``ref``; the
engine calls ``run`` again with the answer, and what is sent is read from that
record. A mail the owner declines skips the step: it is their choice, not an
error. A new attempt, for whatever reason, asks again. A trial neither
sends nor asks.

Most of what the question shows may have been written by a stranger. Flowly's
own lines (the recipient, the subject, the files) come first, one line each;
every line of the text stands behind a ``>``, so none can pass for one of them.
"""

from __future__ import annotations

import asyncio
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from flowly.integrations.gmail_send import (
    AttachmentError,
    digest_attachments,
    header_value,
    one_address,
)
from flowly.workflows.models import (
    MAX_OUTPUT_CHARS,
    GraphError,
    Node,
    Step,
    StepOutput,
    Wait,
    address_fields,
)
from flowly.workflows.refs import REFERENCE_PATTERN, refs_in, render
from flowly.workflows.runners.base import (
    StepContext,
    StepFailed,
    StepSkipped,
    StepWaiting,
    to_continue,
)

# (target, text, files) -> {"delivered": bool, "error"?: str, "where": str}
# An e-mail's target also has its final ``subject`` and, by path, its files' ``sha256``.
Deliver = Callable[[dict[str, Any], str, list[str]], Awaitable[dict[str, Any]]]

NOTHING_TO_SEND = "There is nothing to send."
NOT_DELIVERED = "The message was not delivered."
DEVICES_WHERE = "the owner's devices"
MAX_LABEL_CHARS = 120

EMAIL_CHANNEL = "email"
SEND = "send"
DONT_SEND = "dont_send"
SEND_CHOICES: tuple[dict[str, str], ...] = (
    {"id": SEND, "label": "Send"},
    {"id": DONT_SEND, "label": "Don't send"},
)
DECLINED = "You chose not to send this e-mail."
NOT_APPROVED = "This e-mail was not approved, so it was not sent."
NO_SUBJECT = "(no subject)"
MAX_SUBJECT_CHARS = 200
MAX_SHOWN_FILES = 10
_OWNER = "owner"
# Characters that turn the reading direction: text could be made to read as another.
_DIRECTION = re.compile("[" + "".join(map(chr, (0x061C, 0x200E, 0x200F, *range(0x202A, 0x202F), *range(0x2066, 0x206A)))) + "]")

_CHANNEL_KEYS = ("profile", "channel", "to")
_CUT_MARK = "…"
_MAKERS = frozenset({"image", "video", "file"})  # their text only says what they made


def _label(raw: Mapping[Any, Any]) -> dict[str, str]:
    """The target's optional ``label`` (how the apps show it), checked and cleaned."""
    if "label" not in raw:
        return {}
    value = raw["label"]
    if not isinstance(value, str) or not value.strip():
        raise StepFailed("This send step's target label must be a short text, or left out.")
    value = value.strip()
    if len(value) > MAX_LABEL_CHARS:
        raise StepFailed(
            f"This send step's target label is too long: keep it to {MAX_LABEL_CHARS} characters."
        )
    return {"label": value}


def send_target(raw: Any) -> dict[str, str]:
    """The step's target, cleaned; ``StepFailed`` with a plain sentence when it is not usable.

    ``label`` is kept for the record; ``deliver`` gets the target without it.
    """
    if not isinstance(raw, Mapping):
        raise StepFailed("This send step has no target: choose a channel, an e-mail address or your devices.")
    kind = raw.get("kind")
    channel = raw.get("channel")
    # The channel of that name was listed but never ran: a step stored with it means an e-mail.
    if kind == "channel" and isinstance(channel, str) and channel.strip() == EMAIL_CHANNEL:
        return _email_target({key: value for key, value in raw.items() if key not in ("channel", "profile")})
    if kind == "email":
        return _email_target(raw)
    if kind == "devices":
        extra = sorted(str(key) for key in raw if key not in ("kind", "label"))
        if extra:
            raise StepFailed(
                f"A send step to your devices takes no other settings; remove: {', '.join(extra)}."
            )
        return {"kind": "devices", **_label(raw)}
    if kind == "channel":
        known = ("kind", "label", *_CHANNEL_KEYS)
        extra = sorted(str(key) for key in raw if key not in known)
        if extra:
            raise StepFailed(
                f"This send step's target has settings it does not know; remove: {', '.join(extra)}."
            )
        cleaned = {"kind": "channel"}
        for key in _CHANNEL_KEYS:
            value = raw.get(key)
            if not isinstance(value, str) or not value.strip():
                raise StepFailed(
                    f'This send step\'s target needs "{key}": the agent, the channel and '
                    "the recipient must all be set."
                )
            cleaned[key] = value.strip()
        if any(sign in REFERENCE_PATTERN.sub("", cleaned["to"]) for sign in "{}"):
            # Sent as written, it would go to whoever has that for a name.
            raise StepFailed(
                "This send step's recipient holds a value nothing can fill. Write a chat, a channel or a "
                "number, or a value of the start exactly, such as {{start.chat_id}}."
            )
        return {**cleaned, **_label(raw)}
    raise StepFailed('This send step\'s target must be a channel, an e-mail address or "devices".')


def _email_target(raw: Mapping[Any, Any]) -> dict[str, str]:
    extra = sorted(str(key) for key in raw if key not in ("kind", "label", "to", "subject"))
    if extra:
        raise StepFailed(
            f"This send step's target has settings it does not know; remove: {', '.join(extra)}."
        )
    to = one_address(raw.get("to")) or _address_of_the_start(raw.get("to"))
    if to is None:
        raise StepFailed(
            'This send step\'s "to" must be one e-mail address, such as name@example.com, or one value of '
            "the start alone, such as {{start.from_address}}."
        )
    subject = raw.get("subject")
    if subject is not None and not isinstance(subject, str):
        raise StepFailed("This send step's subject must be text.")
    subject = (subject or "").strip()
    return {"kind": "email", "to": to, **({"subject": subject} if subject else {}), **_label(raw)}


def _address_of_the_start(value: Any) -> str | None:
    """``value`` when it is one ``{{ref.field}}`` and nothing beside it."""
    value = value.strip() if isinstance(value, str) else ""
    match = REFERENCE_PATTERN.fullmatch(value)
    return value if match is not None and match["field"] else None


def _for_delivery(target: Mapping[str, str]) -> dict[str, str]:
    return {key: value for key, value in target.items() if key != "label"}


def _where(target: Mapping[str, str]) -> str:
    if target["kind"] == "devices":
        return DEVICES_WHERE
    return f"{target['channel']} {target['to']}"


def _cap(text: str) -> str:
    if len(text) <= MAX_OUTPUT_CHARS:
        return text
    return text[: MAX_OUTPUT_CHARS - len(_CUT_MARK)] + _CUT_MARK


def _files(inputs: Mapping[str, StepOutput]) -> list[str]:
    seen: set[str] = set()
    files: list[str] = []
    for output in inputs.values():
        for path in output.files:
            if isinstance(path, str) and path and path not in seen:
                seen.add(path)
                files.append(path)
    return files


def _mail_recipient(ctx: StepContext, target: dict[str, str]) -> dict[str, str]:
    """An e-mail target with the address the start brought. The owner sees it before anything is sent."""
    named = refs_in(target["to"])
    if not named:
        return target
    ref, field = named[0]
    source = ctx.run.graph.by_ref(ref)
    # Checked when the flow was saved; held here too, since a mail cannot be taken back.
    if source is None or field not in address_fields(source):
        raise StepFailed("Only an address that started the flow, from a form or a mail, may say who gets this e-mail.")
    output = ctx.inputs.get(ref)
    value = output.fields.get(field) if output is not None else None
    to = one_address(value)
    if to is None:
        given = _cut(_one_line(value), MAX_LABEL_CHARS) if isinstance(value, str) and value.strip() else ""
        raise StepFailed(
            f'What started the flow gave no usable address in "{field}"'
            + (f": {given}." if given else ".") + " It must be one e-mail address."
        )
    return {**target, "to": to}


def _recipient(ctx: StepContext, target: dict[str, str]) -> dict[str, str]:
    """A target with its ``to`` filled: ``{{start.chat_id}}`` answers where a message came from."""
    if target["kind"] == "email":
        return _mail_recipient(ctx, target)
    if target["kind"] != "channel":
        return target
    inputs = ctx.inputs
    try:
        to = render(target["to"], inputs).strip()
    except GraphError as error:
        raise StepFailed(error.message) from error
    if not to or "\n" in to or "\r" in to:
        raise StepFailed(
            "This send step's recipient came out empty or on several lines; "
            "it must be one chat, channel or number."
        )
    return {**target, "to": to}


def _writes(node: Node) -> bool:
    """Whether a step's text is something to read, not a note of what it did."""
    return node.kind in ("agent", "code") or (node.kind == "file" and node.config.get("action") == "read")


def nearest_text(ctx: StepContext) -> str:
    """What a step that has no text of its own uses: the text of the nearest step before it that wrote one.

    On each way back it stops at the first step with a text of its own (an
    agent or code step, a file it read). A question, a check, a picture and another send
    are passed: they write nothing to send on. Only the ways this run took lead
    back: past a branch that was skipped stands the step that chose it, and its
    note is not part of the answer. With no such step it is what a
    picture, video or file step says it made, and then what started the flow: a
    message that asks for something is not sent along with the answer.
    """
    graph = ctx.run.graph
    wrote: set[str] = set()
    made: set[str] = set()
    began: set[str] = set()
    seen: set[str] = set()
    frontier = [ctx.node.id]
    while frontier:
        target = frontier.pop()
        for edge in graph.edges:
            source = graph.node(edge.source) if edge.target == target else None
            if source is None or source.id in seen:
                continue
            output = ctx.inputs.get(source.ref)
            if output is None or output.port != edge.port:
                # This way was not taken: its step was skipped, or left by another port.
                continue
            seen.add(source.id)
            has_text = bool(output.text.strip())
            if source.kind == "when":
                if has_text:
                    began.add(source.ref)
            elif has_text and _writes(source):
                wrote.add(source.ref)
            else:
                if has_text and source.kind in _MAKERS:
                    made.add(source.ref)
                frontier.append(source.id)
    chosen = wrote or made or began
    return "\n\n".join(output.text.strip() for ref, output in ctx.inputs.items() if ref in chosen)


def _text(ctx: StepContext) -> str:
    """The text to send; ``""`` when neither the step nor a step before it has any."""
    raw = ctx.node.config.get("text")
    if raw is not None and not isinstance(raw, str):
        raise StepFailed("This send step's text must be text.")
    text = ""
    if raw:
        try:
            text = render(raw, ctx.inputs).strip()
        except GraphError as error:
            raise StepFailed(error.message) from error
    if not text:
        text = nearest_text(ctx)
    return _cap(text)


def _reason(error: BaseException) -> str:
    said = str(error).strip()
    return f"The message could not be delivered: {said or type(error).__name__}."


def _one_line(text: str) -> str:
    return " ".join(_DIRECTION.sub("", header_value(text)).split())


def _cut(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - len(_CUT_MARK)] + _CUT_MARK


#: The first line of the question before a mail (Desktop and the phones read it too).
_ASKS = "Send this e-mail?"


@dataclass(frozen=True)
class _Mail:
    """An e-mail as the owner is asked about it, and exactly as it is sent."""

    target: dict[str, str]  # as the step has it, for the record
    subject: str
    text: str
    sha256: dict[str, str]  # each file's real path and digest, in order

    def to_json(self) -> dict[str, Any]:
        return {
            "target": dict(self.target),
            "subject": self.subject,
            "text": self.text,
            "sha256": dict(self.sha256),
        }

    @classmethod
    def from_json(cls, raw: Any) -> _Mail:
        try:
            target = send_target(raw["target"])
            subject, text = raw["subject"], raw["text"]
            sha256 = dict(raw["sha256"])
        except (KeyError, TypeError, ValueError, StepFailed) as error:
            raise StepFailed(NOT_APPROVED) from error
        if target["kind"] != "email" or not all(isinstance(value, str) for value in (subject, text)):
            raise StepFailed(NOT_APPROVED)
        return cls(target=target, subject=subject, text=text, sha256=sha256)

    def question(self) -> str:
        lines = [_ASKS, f"To: {self.target['to']}", f"Subject: {self.subject}"]
        if self.sha256:
            names = [_one_line(Path(path).name) for path in self.sha256]
            more = len(names) - MAX_SHOWN_FILES
            listed = ", ".join(names[:MAX_SHOWN_FILES]) + (f" and {more} more" if more > 0 else "")
            lines.append(f"Files ({len(names)}): {listed}")
        lines.append("")
        if not self.text:
            lines.append("The e-mail has no text.")
            return "\n".join(lines)
        # All of it (``_cap`` bounds it): nothing is sent that the owner could not read.
        lines += [f"> {line}".rstrip() for line in _DIRECTION.sub("", self.text).splitlines()]
        return "\n".join(lines)


def mail_line(question: str) -> str:
    """Who the mail in a question of :class:`_Mail` goes to and what about, on one line; "" for another question."""
    first, *rest = question.split("\n", 3)
    if first != _ASKS or len(rest) < 2 or not rest[0].startswith("To: ") or not rest[1].startswith("Subject: "):
        return ""
    return f"Send an e-mail to {rest[0][4:]}? Subject: {rest[1][9:]}"


def _new_id() -> str:
    return uuid.uuid4().hex


class SendRunner:
    """Delivers a ``send`` step through ``deliver``, once."""

    def __init__(
        self,
        deliver: Deliver,
        *,
        flow_name: Callable[[str], str] | None = None,
        new_id: Callable[[], str] = _new_id,
        now: Callable[[], float] = time.time,
    ) -> None:
        """``flow_name``: a flow's name by its id, an e-mail's subject when the step has none."""
        self._deliver = deliver
        self._flow_name = flow_name
        self._new_id = new_id
        self._now = now

    async def run(self, ctx: StepContext) -> StepOutput:
        if ctx.answered is not None:
            return await self._send_mail(ctx.answered)
        config = ctx.node.config
        target = _recipient(ctx, send_target(config.get("target")))
        text = _text(ctx)
        files = _files(ctx.inputs)
        if not text and not files:
            raise StepFailed(NOTHING_TO_SEND)
        if target["kind"] == "email":
            return await self._ask_about_mail(ctx, target, text, files)
        if ctx.trial:
            return StepOutput(text=text, files=files, detail={"wouldSend": True, "target": target})
        delivery = _for_delivery(target)
        if target["kind"] == "devices" and files:
            # A notification cannot hold a file: it opens the run, where the files are shown.
            delivery = {**delivery, "workflowId": ctx.run.workflow_id, "runId": ctx.run.id}
        try:
            result = await self._deliver(delivery, text, list(files))
        except Exception as error:
            # Never retried by itself, not even a timeout: it may have come
            # after the message went out. The owner retries if they choose.
            raise StepFailed(_reason(error)) from error
        where = self._confirmed(result) or _where(target)
        return StepOutput(
            text=text,
            files=files,
            detail={"sent": True, "where": where, "target": target},
        )

    @staticmethod
    def _confirmed(result: Any) -> str:
        """Where a delivery went ("" when it does not say); ``StepFailed`` unless it plainly went."""
        if not isinstance(result, Mapping) or result.get("delivered") is not True:
            said = result.get("error") if isinstance(result, Mapping) else None
            reason = said.strip() if isinstance(said, str) and said.strip() else NOT_DELIVERED
            raise StepFailed(reason)
        where = result.get("where")
        return where.strip() if isinstance(where, str) else ""

    def _subject(self, ctx: StepContext, target: Mapping[str, str]) -> str:
        try:
            subject = _one_line(render(target.get("subject", ""), ctx.inputs))
        except GraphError as error:
            raise StepFailed(error.message) from error
        if not subject and self._flow_name is not None:
            subject = _one_line(self._flow_name(ctx.run.workflow_id) or "")
        return _cut(subject, MAX_SUBJECT_CHARS) or NO_SUBJECT

    async def _ask_about_mail(
        self, ctx: StepContext, target: dict[str, str], text: str, files: list[str]
    ) -> StepOutput:
        """Raises ``StepWaiting`` with the question; a trial returns what it would have sent."""
        subject = self._subject(ctx, target)
        try:
            sha256 = await asyncio.to_thread(digest_attachments, files)
        except AttachmentError as error:
            raise StepFailed(f"{error}.") from error
        except OSError as error:
            raise StepFailed(f"A file of this e-mail cannot be read: {error.strerror or error}.") from error
        if ctx.trial:
            return StepOutput(
                text=text, files=files, detail={"wouldSend": True, "target": target, "subject": subject}
            )
        mail = _Mail(target=target, subject=subject, text=text, sha256=sha256)
        raise StepWaiting(
            to_continue(
                Wait(
                    id=self._new_id(),
                    run_id=ctx.run.id,
                    node_id=ctx.node.id,
                    kind="ask",
                    question=mail.question(),
                    choices=[dict(choice) for choice in SEND_CHOICES],
                    asked_at=self._now(),
                    ref={"email": mail.to_json()},
                )
            )
        )

    async def _send_mail(self, answered: Wait) -> StepOutput:
        if answered.answer == DONT_SEND:
            raise StepSkipped(DECLINED)
        if answered.answer != SEND or answered.by != _OWNER:
            raise StepFailed(NOT_APPROVED)
        mail = _Mail.from_json(answered.ref.get("email"))
        files = list(mail.sha256)
        target = {
            "kind": "email", "to": mail.target["to"], "subject": mail.subject, "sha256": dict(mail.sha256),
        }
        try:
            result = await self._deliver(target, mail.text, files)
        except Exception as error:
            # Never retryable, even when the error may pass: the mail may have gone out.
            said = str(error).strip() or type(error).__name__
            raise StepFailed(
                f"The e-mail was not confirmed ({said}), so it may have gone out. "
                "Look in your Sent mail before you run this step again."
            ) from error
        where = self._confirmed(result) or mail.target["to"]
        return StepOutput(
            text=mail.text,
            files=files,
            detail={"sent": True, "where": where, "target": mail.target, "subject": mail.subject},
        )

    async def stop(self, step: Step) -> None:
        """A delivery is one call that cannot be taken back; there is nothing to stop."""
        return None

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """A delivery cut by a restart may have gone out: never send it again. A mail the
        owner declined had nothing to deliver, so its answer stands."""
        if ctx.answered is not None and ctx.answered.answer == DONT_SEND:
            raise StepSkipped(DECLINED)
        return None
