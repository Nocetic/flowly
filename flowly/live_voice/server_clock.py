"""The Flowly server's clock, as this agent's relay link last read it.

Voice access tokens (`access.py`) and voice event recipients (`events.py`)
check server-issued times (`iat`, `exp`, a verified identity's `expiresAt`).
Against this computer's clock, a few seconds of skew turned valid tokens
away (`iat` more than 15 s "in the future" on a slow PC). The relay authority
(`relay_transport.RelayBrowserVerifier`) knows the server's clock from the
frames it verified; the web channel makes it the source here. Before a link
has verified a frame, or with no link at all, this is the local clock.
"""
from __future__ import annotations

import time
from collections.abc import Callable

_source: Callable[[], float | None] | None = None


def use(source: Callable[[], float | None]) -> None:
    """Read the server's clock from `source` (None from it: not known yet)."""
    global _source
    _source = source


def release(source: Callable[[], float | None]) -> None:
    """Stop reading `source`, if it is still the one in use (compared by equality: a bound
    method is a new object each time it is read, but equal to the same method of the same object)."""
    global _source
    if _source == source:
        _source = None


def now() -> float:
    source = _source
    if source is not None:
        try:
            value = source()
        except Exception:  # noqa: BLE001 - a clock read must never fail a request
            value = None
        if value is not None:
            return value
    return time.time()
