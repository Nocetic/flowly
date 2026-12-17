"""The step runner protocol, the context a runner gets, and its three exceptions.

A runner does one kind of step. It returns the step's ``StepOutput``, raises
``StepWaiting`` when the step now waits on the owner, ``StepSkipped`` when the
owner chose that it is not done, or ``StepFailed`` with a reason a person can
read. The engine saves every outcome; a runner saves
nothing itself except, through ``ctx.tie``, what the step is tied to (a
turn's run id, a code session's run id), so a restart can find it again.
``ctx.report`` says what the step does right now, for whoever watches; it is
never saved (``flowly.workflows.activity``).

A question usually ends its step: the owner's choice is the step's result. A
runner that has work left to do once it is answered (a mail to send) marks the
wait with ``to_continue``. The engine then runs the same attempt again with
the answered wait in ``ctx.answered``, and the runner reads what it asked about
from that record, not from the step: it is all that is sure to be unchanged.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from flowly.workflows.activity import Report, ignore
from flowly.workflows.models import Node, Run, Step, StepOutput, Wait

# (profile, method, params, timeout seconds) -> the RPC's result.
TargetRpc = Callable[[str, str, dict[str, Any], float], Awaitable[Any]]


@dataclass
class StepContext:
    run: Run
    node: Node
    attempt: int
    inputs: dict[str, StepOutput]  # by upstream ref
    session_key: str
    idempotency_key: str
    trial: bool
    tie: Callable[[dict[str, Any]], Awaitable[None]]  # saves what the step is tied to; TieRefused when it stopped
    report: Report = ignore  # says what the step does now
    answered: Wait | None = None  # this attempt's own question, once answered (``to_continue``)


class TieRefused(RuntimeError):  # noqa: N818 - an outcome the runner acts on
    """``ctx.tie`` on a step that is no longer running (stopped meanwhile): nothing may be started for it."""


class StepFailed(Exception):  # noqa: N818 - the contract names it
    """The step failed. ``retryable``: the error is one that may pass (provider, network, timeout).

    ``code``, when given, is one of ``models.STEP_ERROR_CODES``: the apps say the
    failure in the owner's language by it, and fall back to ``reason``.
    """

    def __init__(self, reason: str, retryable: bool = False, code: str = "") -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable
        self.code = code


class StepSkipped(Exception):  # noqa: N818 - not an error: the owner chose it
    """The owner chose that the step is not done; ``reason`` says so. What only follows from it is skipped too."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StepWaiting(Exception):  # noqa: N818 - not an error: the step waits
    """The step now waits on the owner; ``wait`` is the record to save."""

    def __init__(self, wait: Wait) -> None:
        super().__init__(wait.question)
        self.wait = wait


_CONTINUES = "continues"


def to_continue(wait: Wait) -> Wait:
    """``wait`` marked so that its answer runs the step again instead of ending it."""
    wait.ref = {**wait.ref, _CONTINUES: True}
    return wait


def continues(wait: Wait) -> bool:
    """Whether the answer to ``wait`` goes back to the step's runner."""
    return wait.kind == "ask" and wait.ref.get(_CONTINUES) is True


@runtime_checkable
class StepRunner(Protocol):
    async def run(self, ctx: StepContext) -> StepOutput:
        """Run the step to its end, or raise ``StepWaiting`` / ``StepSkipped`` / ``StepFailed``."""
        ...

    async def stop(self, step: Step) -> None:
        """Stop the work a running step is tied to."""
        ...

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """After a restart, follow a running step to its end; ``None``: cannot, it is interrupted."""
        ...
