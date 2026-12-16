"""The step runner protocol, the context a runner gets, and its two exceptions.

A runner does one kind of step. It returns the step's ``StepOutput``, raises
``StepWaiting`` when the step now waits on the owner, or ``StepFailed`` with
a reason a person can read. The engine saves every outcome; a runner saves
nothing itself except, through ``ctx.tie``, what the step is tied to (a
turn's run id, a code session's run id), so a restart can find it again.
``ctx.report`` says what the step does right now, for whoever watches; it is
never saved (``flowly.workflows.activity``).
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
    tie: Callable[[dict[str, Any]], Awaitable[None]]  # saves what the step is tied to
    report: Report = ignore  # says what the step does now


class StepFailed(Exception):  # noqa: N818 - the contract names it
    """The step failed. ``retryable``: the error is one that may pass (provider, network, timeout)."""

    def __init__(self, reason: str, retryable: bool = False) -> None:
        super().__init__(reason)
        self.reason = reason
        self.retryable = retryable


class StepWaiting(Exception):  # noqa: N818 - not an error: the step waits
    """The step now waits on the owner; ``wait`` is the record to save."""

    def __init__(self, wait: Wait) -> None:
        super().__init__(wait.question)
        self.wait = wait


@runtime_checkable
class StepRunner(Protocol):
    async def run(self, ctx: StepContext) -> StepOutput:
        """Run the step to its end, or raise ``StepWaiting`` / ``StepFailed``."""
        ...

    async def stop(self, step: Step) -> None:
        """Stop the work a running step is tied to."""
        ...

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """After a restart, follow a running step to its end; ``None``: cannot, it is interrupted."""
        ...
