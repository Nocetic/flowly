"""What a source of events is, and the two calls it is given.

A source watches one place for the starts of one kind (``kind``, one of
``models.EVENT_KINDS``): a channel, a mailbox, GitHub, a web address. The
workflow service tells it which starts are live and is told of each event;
whether an event starts a run, and when, is the service's alone.

``watch`` is called from the host's event loop with the whole set of live
starts: at start-up and after every change of a flow or of the feature's
switch. It returns at once and never waits on the network. A set that is the
same as before changes nothing. With an empty set a source runs no task and
makes no request.

A start that leaves the set is over: what was on its way for it is dropped,
and when it comes back it begins from the ``state`` it comes with. An empty
``state`` means "from now": the service forgets a start's place when its flow
is turned off, so what happened in between is never read. (A webhook's state
is its address and stays.)

A failure is the source's to handle: logged once per change of reason, tried
again with growing waits, and said by ``problem`` while it lasts. Nothing a
source does may stop the host.
"""

from __future__ import annotations

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

__all__ = ["Fire", "SaveState", "Source", "Watched"]


@dataclass(frozen=True)
class Watched:
    """One live start: a ``when`` step with an event, in a flow that is on."""

    workflow_id: str
    node_id: str
    event: dict[str, Any]  # the step's ``event`` config
    state: dict[str, Any]  # what the source saved for it last; {} when nothing


class Fire(Protocol):
    """``WorkflowService.event``: something happened that a start listens for.

    Never raises. ``key`` names the event (the same one offered again starts
    nothing); ``item`` names what it is about (an issue, a mail thread), for
    the limit against a flow that answers itself; ``values`` is ``{"text": str,
    "fields": {...}, "files": [path, ...]}``. True when the event was saved and
    will have its turn. False needs no second try: it was seen before, nobody
    listens any more, or the limit of waiting events was reached.
    """

    def __call__(
        self, workflow_id: str, node_id: str, *, key: str, values: dict[str, Any], item: str = ""
    ) -> Awaitable[bool]: ...


class SaveState(Protocol):
    """``WorkflowService.save_state``: keep a start's place. Never raises.

    The whole state, plain JSON, in place of the one before. Not kept (False)
    when the start is no longer live, so a poll that ends late cannot bring
    back a place that was forgotten.
    """

    def __call__(self, workflow_id: str, node_id: str, state: dict[str, Any]) -> bool: ...


@runtime_checkable
class Source(Protocol):
    kind: str

    def watch(self, starts: list[Watched]) -> None:
        """The whole set of live starts of this kind."""
        ...

    def problem(self, workflow_id: str, node_id: str) -> str:
        """Why the start cannot be heard right now, as a plain sentence; "" when it can."""
        ...

    async def close(self) -> None:
        """Stop every task. Nothing is fired or saved after it returns."""
        ...
