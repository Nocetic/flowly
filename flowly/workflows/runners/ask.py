"""The ``ask`` step: the run waits on the owner's choice.

The runner only builds the wait. The engine saves it, sets the step and the
run to ``waiting``, tells the clients and notifies the owner; any client then
answers with ``profiles.workflows.answer``. Nothing runs while the step waits,
so there is nothing to stop and nothing to follow after a restart.
"""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable

from flowly.workflows.models import ID_PATTERN, GraphError, Step, StepOutput, Wait, ask_choices
from flowly.workflows.refs import render_quoted
from flowly.workflows.runners.base import StepContext, StepFailed, StepWaiting

NO_QUESTION = "This ask step has no question."
CHOICES_UNUSABLE = (
    "This ask step offers a choice that cannot be answered: give each choice an id of "
    "letters, digits, '-' or '_' (at most 64 characters), and put longer words in its label."
)


def _new_id() -> str:
    return uuid.uuid4().hex


class AskRunner:
    """Turns an ``ask`` step into a ``Wait`` of kind ``ask``."""

    def __init__(
        self,
        *,
        new_id: Callable[[], str] = _new_id,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._new_id = new_id
        self._now = now

    async def run(self, ctx: StepContext) -> StepOutput:
        """Always raises: ``StepWaiting`` with the wait, or ``StepFailed``."""
        raw = ctx.node.config.get("question")
        if not isinstance(raw, str) or not raw.strip():
            raise StepFailed(NO_QUESTION)
        try:
            question = render_quoted(raw, ctx.inputs).strip()
        except GraphError as error:
            raise StepFailed(error.message) from error
        if not question:
            raise StepFailed(NO_QUESTION)
        choices = list(ask_choices(ctx.node))
        if not all(ID_PATTERN.match(choice["id"]) for choice in choices):
            # Its id is the port the run leaves by and the answer the apps send.
            raise StepFailed(CHOICES_UNUSABLE)
        raise StepWaiting(
            Wait(
                id=self._new_id(),
                run_id=ctx.run.id,
                node_id=ctx.node.id,
                kind="ask",
                question=question,
                choices=choices,
                asked_at=self._now(),
            )
        )

    async def stop(self, step: Step) -> None:
        """Nothing runs while an ask waits; the engine closes the wait itself."""
        return None

    async def reattach(self, ctx: StepContext, step: Step) -> StepOutput | None:
        """The engine keeps a waiting step waiting; there is no work to follow."""
        return None
