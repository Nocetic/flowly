"""Output tokens one main-agent reply may claim.

Every provider takes an output limit, and what a model spends thinking or
writing tool calls counts against it. The main agent used to send none, so
each provider fell back to its own built-in 4,096: a thinking model could use
all of it before writing a word, and a tool-call batch longer than that was
cut and (rightly) dropped by the provider. Either way the reply came back
empty with ``finish_reason="length"``.

The request is already sized to leave the reply a reserve of the window
(``CompactionService.effective_reserve_tokens_for``), so the limit asked for
is ``DEFAULT_REPLY_OUTPUT_TOKENS`` within that room, or the owner's own limit
(``agents.defaults.maxOutputTokens``) when they set one. A subagent's reply is
sized the same way (``subagent_output_budget``).
"""

from __future__ import annotations

#: What a reply is asked for when the owner set no limit of their own.
DEFAULT_REPLY_OUTPUT_TOKENS = 16_384
_REPLY_MAX_OUTPUT_SHARE = 0.25
_REPLY_MIN_OUTPUT_TOKENS = 512
# Kept free between the request and the end of the window when a reply is
# given more room: the provider's count of the request is not ours.
_ESCALATION_MARGIN_TOKENS = 1_024
_ESCALATION_FACTOR = 2


def reply_output_budget(configured: int, window: int, reserve: int) -> int:
    """Output tokens one reply may claim in ``window``.

    ``configured`` is the owner's limit. A small window gets a share of
    itself instead, and never more than the ``reserve`` the request left
    free: a limit the window cannot hold is a request the provider refuses,
    and no amount of compacting the messages can help.
    """
    return max(_REPLY_MIN_OUTPUT_TOKENS, min(
        max(1, configured), int(window * _REPLY_MAX_OUTPUT_SHARE), reserve,
    ))


def escalated_output_budget(current: int, window: int, prompt_tokens: int, reserve: int) -> int:
    """The budget for one more attempt at a reply that used all of ``current``
    and kept nothing: twice as much, within what the window has left.

    ``prompt_tokens`` is the provider's count of the request that was cut
    (0 when it reported none: then the room is the ``reserve`` the request
    was sized to leave). Returns ``current`` when there is no more room —
    asking again for the same amount would only be cut the same way.
    """
    room = window - prompt_tokens - _ESCALATION_MARGIN_TOKENS if prompt_tokens > 0 else reserve
    return max(current, min(current * _ESCALATION_FACTOR, room))
