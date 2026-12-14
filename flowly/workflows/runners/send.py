"""The ``send`` step: delivers a message to a channel or to the owner's devices.

The text is the step's own ``text`` with its references filled in or, when it
has none, the texts of the steps before it; the files are theirs. Files with
no text are sent as they are; with neither, the step fails. A trial
delivers nothing and records what it would have sent and to whom.

A delivery is not idempotent: once ``deliver`` is called, part of it may have
gone out. So the runner calls it at most once and never again by itself, not
on an error and not after a restart (``reattach`` gives up and the step shows
as interrupted for the owner to decide). A delivery that is not plainly
confirmed fails the step; it is never reported as sent.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from flowly.workflows.models import MAX_OUTPUT_CHARS, GraphError, Step, StepOutput
from flowly.workflows.refs import render
from flowly.workflows.runners.base import StepContext, StepFailed

# (target, text, files) -> {"delivered": bool, "error"?: str, "where": str}
Deliver = Callable[[dict[str, Any], str, list[str]], Awaitable[dict[str, Any]]]

NOTHING_TO_SEND = "There is nothing to send."
NOT_DELIVERED = "The message was not delivered."
DEVICES_WHERE = "the owner's devices"
MAX_LABEL_CHARS = 120

_CHANNEL_KEYS = ("profile", "channel", "to")
# Errors that may pass on their own: the owner (or the engine's retry rule) may try again.
_TRANSIENT = (ConnectionError, asyncio.TimeoutError, OSError)
_CUT_MARK = "…"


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
        raise StepFailed("This send step has no target: choose a channel or your devices.")
    kind = raw.get("kind")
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
        return {**cleaned, **_label(raw)}
    raise StepFailed('This send step\'s target must be a channel or "devices".')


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


def _text(config: Mapping[str, Any], inputs: Mapping[str, StepOutput]) -> str:
    """The text to send; ``""`` when neither the step nor its inputs have any."""
    raw = config.get("text")
    if raw is not None and not isinstance(raw, str):
        raise StepFailed("This send step's text must be text.")
    text = ""
    if raw:
        try:
            text = render(raw, inputs).strip()
        except GraphError as error:
            raise StepFailed(error.message) from error
    if not text:
        text = "\n\n".join(output.text.strip() for output in inputs.values() if output.text.strip())
    return _cap(text)


def _reason(error: BaseException) -> str:
    said = str(error).strip()
    return f"The message could not be delivered: {said or type(error).__name__}."


class SendRunner:
    """Delivers a ``send`` step through ``deliver``, once."""

    def __init__(self, deliver: Deliver) -> None:
        self._deliver = deliver

    async def run(self, ctx: StepContext) -> StepOutput:
        config = ctx.node.config
        target = send_target(config.get("target"))
        text = _text(config, ctx.inputs)
        files = _files(ctx.inputs)
        if not text and not files:
            raise StepFailed(NOTHING_TO_SEND)
        if ctx.trial:
            return StepOutput(text=text, files=files, detail={"wouldSend": True, "target": target})
        try:
            result = await self._deliver(_for_delivery(target), text, list(files))
        except _TRANSIENT as error:
            raise StepFailed(_reason(error), retryable=True) from error
        except Exception as error:
            raise StepFailed(_reason(error)) from error
        if not isinstance(result, Mapping) or result.get("delivered") is not True:
            said = result.get("error") if isinstance(result, Mapping) else None
            reason = said.strip() if isinstance(said, str) and said.strip() else NOT_DELIVERED
            raise StepFailed(reason)
        where = result.get("where")
        where = where.strip() if isinstance(where, str) and where.strip() else _where(target)
        return StepOutput(
            text=text,
            files=files,
            detail={"sent": True, "where": where, "target": target},
        )

    async def stop(self, step: Step) -> None:
        """A delivery is one call that cannot be taken back; there is nothing to stop."""
        return None

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """A delivery cut by a restart may have gone out: never send it again."""
        return None
