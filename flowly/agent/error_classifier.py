"""LLM error classification and user-safe provider error presentation.

A compact taxonomy that matches what the agent retry loops and clients
can actually ACT on. Kept deliberately coarse because Flowly's
provider layer is just a single ``LLMResponse`` with no structured
status code. Explicit terminal product states are separated where callers
can offer a concrete recovery action:

    * rate_limit      → long jittered backoff, retry
    * context_overflow → compact against the model's context window
    * input_too_large  → compact against the provider/request input ceiling
    * auth            → no retry, fail fast (retries don't fix bad keys)
    * insufficient_credits → no retry, billing action required
    * image_input_unsupported → no retry, choose vision model/remove image
    * transient       → short jittered backoff, retry

Classification prefers structured HTTP status and provider error codes carried
by ``LLMResponse.error_info``. Text catalogs remain only as a compatibility
fallback for providers that expose no structured failure metadata.
"""

from __future__ import annotations

import random
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING

from flowly.providers.key_rotator import (
    classify_error,
    is_context_overflow,
    is_input_too_large,
)

if TYPE_CHECKING:
    from flowly.providers.base import LLMResponse


class ErrorCategory(str, Enum):
    RATE_LIMIT = "rate_limit"
    CONTEXT_OVERFLOW = "context_overflow"
    INPUT_TOO_LARGE = "input_too_large"
    AUTH = "auth"
    INSUFFICIENT_CREDITS = "insufficient_credits"
    IMAGE_INPUT_UNSUPPORTED = "image_input_unsupported"
    TRANSIENT = "transient"


# HTTP 402 / "out of credits" from the Flowly proxy's CREDITS_V2 ledger. This is
# a HARD stop for the USER's account balance — NOT a transient fault and NOT a
# per-key issue, so neither retrying nor rotating keys can clear it. Matched on
# the machine-readable code first (most reliable), then human phrasings and the
# bare status. Without this the subagent retry loop treats it as TRANSIENT and
# fires a backoff-retry burst against an account that can't pay for any of it.
_INSUFFICIENT_CREDITS_PHRASES = (
    "insufficient_credits",   # backend error type/code (machine-readable)
    "insufficient credits",   # human message
    "payment required",       # HTTP 402 reason phrase
    "402",                    # bare status code in a wrapped SDK error string
    "out of credits",
)


# Provider SDKs wrap this failure in several different shapes (plain text,
# OpenAI-style JSON, APIStatusError repr). Match the capability statement,
# not a provider/status code: OpenRouter currently returns 404 while other
# OpenAI-compatible endpoints use 400 or 422 for the same terminal condition.
_IMAGE_INPUT_UNSUPPORTED_PHRASES = (
    "no endpoints found that support image input",
    "does not support image input",
    "doesn't support image input",
    "do not support image input",
    "image input is not supported",
    "image inputs are not supported",
    "images are not supported",
    "model does not support images",
    "model doesn't support images",
    "vision input is not supported",
    "image modality is not supported",
    "input modality image is not supported",
    "image_url is only supported",
    "unsupported image input",
    "unsupported content type: image",
    "unsupported content type image",
)


@dataclass(frozen=True)
class ProviderErrorPresentation:
    """Stable, user-safe error contract sent to first-party clients.

    ``detail`` is deliberately absent: raw SDK/provider payloads can contain
    request internals and are too volatile for UI copy. They remain available
    in server logs for diagnostics.
    """

    code: str
    title: str
    message: str
    retryable: bool
    category: ErrorCategory

    def as_dict(self) -> dict[str, str | bool]:
        return {
            "code": self.code,
            "title": self.title,
            "message": self.message,
            "retryable": self.retryable,
            "category": self.category.value,
        }


def is_weekly_limit(response: "LLMResponse") -> bool:
    """True when an out-of-credits stop is the plan's weekly usage limit.

    The Flowly proxy (WEEKLY_LIMITS) still answers 402 ``insufficient_credits``
    so every Core stops; ``code: weekly_limit`` says the week is spent, and it
    resets by itself.
    """
    info = getattr(response, "error_info", None)
    if info is not None and str(info.code or "").strip().lower().replace("-", "_") == "weekly_limit":
        return True
    lowered = (response.content or "").lower()
    return "weekly_limit" in lowered or "weekly usage limit" in lowered


def is_email_not_verified(response: "LLMResponse") -> bool:
    """True when an out-of-credits stop is the account's unconfirmed email.

    The Flowly proxy's email verification gate answers 402
    ``insufficient_credits`` so every Core stops; ``code:
    email_not_verified`` says what clears it: confirming the email, not
    paying. The account's own provider keeps working.
    """
    info = getattr(response, "error_info", None)
    if info is not None and str(info.code or "").strip().lower().replace("-", "_") == "email_not_verified":
        return True
    return "email_not_verified" in (response.content or "").lower()


def is_insufficient_credits(error_msg: str) -> bool:
    """True when the error is a hard out-of-credits (HTTP 402) stop."""
    lowered = error_msg.lower()
    return any(p in lowered for p in _INSUFFICIENT_CREDITS_PHRASES)


def is_image_input_unsupported(error_msg: str) -> bool:
    """True only for an explicit provider statement rejecting image input."""
    lowered = error_msg.lower()
    return any(p in lowered for p in _IMAGE_INPUT_UNSUPPORTED_PHRASES)


# The token ceiling a too-large rejection advertises, when it advertises one.
# OpenAI-style TPM rejections spell it out ("Limit 30000, Requested 34712");
# other providers phrase the same fact as "maximum ... 30000 tokens". Thousands
# separators appear in some SDK renderings, so digits may carry , . or _.
_INPUT_LIMIT_TOKEN_PATTERNS = (
    re.compile(r"\blimit[:\s]+([0-9][0-9,._]*)", re.IGNORECASE),
    re.compile(r"\bmaximum[^.:;]*?\b([0-9][0-9,._]*)\s+tokens", re.IGNORECASE),
)


def extract_input_limit_tokens(response: "LLMResponse") -> int | None:
    """The provider-advertised input token ceiling in a too-large rejection.

    Only meaningful for a response already classified INPUT_TOO_LARGE — on
    arbitrary error text the word "limit" is too ambiguous to trust. Returns
    ``None`` when no plausible number is present; the caller falls back to
    its own estimate of the rejected payload.
    """
    text = str(response.content or "")
    if not text:
        return None
    for pattern in _INPUT_LIMIT_TOKEN_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        digits = re.sub(r"[,._]", "", match.group(1))
        try:
            value = int(digits)
        except ValueError:
            continue
        if value > 0:
            return value
    return None


# A request refused for asking for more OUTPUT than the model gives (its
# ``max_tokens``), which no amount of compacting the input can fix. Providers
# name the parameter; most name the ceiling too:
#   OpenAI    "max_tokens is too large: 16384. This model supports at most 4096 completion tokens"
#   Anthropic "max_tokens: 16384 > 8192, which is the maximum allowed number of output tokens for …"
#   DeepSeek  "Invalid max_tokens value, the valid range of max_tokens is [1, 8192]"
#   Groq      "`max_tokens` must be less than or equal to `8192`, the maximum value for …"
_OUTPUT_LIMIT_PARAMS = ("max_tokens", "max_completion_tokens", "max_output_tokens")
_OUTPUT_LIMIT_REFUSAL_WORDS = ("too large", "too high", "exceed", "must be less", "valid range", "at most")
# The parameter itself is not taken ("use max_completion_tokens instead"): a
# different limit would be refused the same way.
_OUTPUT_PARAM_UNSUPPORTED_WORDS = ("not supported", "unsupported", "unrecognized", "unknown parameter")
_OUTPUT_LIMIT_TOKEN_PATTERNS = (
    re.compile(r"\bat most\s+`?([0-9][0-9,._]*)", re.IGNORECASE),
    re.compile(r">\s*`?([0-9][0-9,._]*)`?\s*,\s*which is the maximum", re.IGNORECASE),
    re.compile(r"\brange of\s+`?max_\w*tokens`?\s+is\s+\[\s*[0-9]+\s*,\s*([0-9][0-9,._]*)\s*\]", re.IGNORECASE),
    re.compile(r"\bless than or equal to\s+`?([0-9][0-9,._]*)", re.IGNORECASE),
    re.compile(r"\bmaximum (?:value|allowed)\b[^0-9]{0,60}?([0-9][0-9,._]*)", re.IGNORECASE),
)


def extract_output_limit_tokens(response: "LLMResponse") -> int | None:
    """The output-token ceiling an output-limit rejection names, if it names one."""
    text = str(response.content or "")
    for pattern in _OUTPUT_LIMIT_TOKEN_PATTERNS:
        match = pattern.search(text)
        if not match:
            continue
        digits = re.sub(r"[,._]", "", match.group(1).rstrip(",._"))
        try:
            value = int(digits)
        except ValueError:
            continue
        if value > 0:
            return value
    return None


def is_output_limit_rejection(response: "LLMResponse") -> bool:
    """True when the provider refused the request's output limit itself.

    The error names the output-limit parameter and says it is too much. A
    refusal that is about the whole request not fitting the context window
    ("maximum context length is …") is not this one unless it also names the
    output ceiling: that one is a context overflow, and is recovered as one.
    """
    if response.finish_reason != "error":
        return False
    info = getattr(response, "error_info", None)
    status_code = info.status_code if info is not None else None
    if status_code not in (None, 400, 422):
        return False
    lowered = str(response.content or "").lower()
    if not any(param in lowered for param in _OUTPUT_LIMIT_PARAMS):
        return False
    if any(word in lowered for word in _OUTPUT_PARAM_UNSUPPORTED_WORDS):
        return False
    if extract_output_limit_tokens(response) is not None:
        return True
    if "context length" in lowered or "context window" in lowered:
        return False
    return any(word in lowered for word in _OUTPUT_LIMIT_REFUSAL_WORDS)


def classify_response(response: "LLMResponse") -> ErrorCategory:
    """Classify an error-carrying LLMResponse into a recovery category.

    Callers should only invoke this when ``finish_reason == "error"``;
    the content field is the only signal we have (providers collapse
    HTTP status codes into a string message in `_error_response`).
    Safe default is TRANSIENT so an unrecognised error still gets a
    retry rather than failing immediately.
    """
    msg = response.content or ""
    info = getattr(response, "error_info", None)
    status_code = info.status_code if info is not None else None
    machine_signals = {
        str(value).strip().lower().replace("-", "_")
        for value in (
            info.code if info is not None else None,
            info.type if info is not None else None,
        )
        if value
    }

    # Machine-readable provider codes are the highest-confidence signal.
    # No provider yet (flowly.providers.no_provider): retrying cannot help.
    if "no_provider" in machine_signals:
        return ErrorCategory.AUTH
    if machine_signals & {
        "context_length_exceeded",
        "model_context_window_exceeded",
    }:
        return ErrorCategory.CONTEXT_OVERFLOW
    if machine_signals & {
        "context_too_large",
        "input_too_large",
        "request_too_large",
        "payload_too_large",
    }:
        return ErrorCategory.INPUT_TOO_LARGE

    # HTTP status wins over ambiguous prose. In particular, provider 429
    # messages can say "request too large for your tier" while actually
    # enforcing a token-per-minute bucket; compacting cannot fix that.
    if status_code == 402:
        return ErrorCategory.INSUFFICIENT_CREDITS
    if status_code == 413:
        return ErrorCategory.INPUT_TOO_LARGE
    if status_code == 429:
        return ErrorCategory.RATE_LIMIT
    if status_code in {401, 403}:
        return ErrorCategory.AUTH

    # Checked first: a 402 is terminal regardless of any other phrasing the
    # wrapped error string might happen to contain.
    if is_insufficient_credits(msg):
        return ErrorCategory.INSUFFICIENT_CREDITS
    if is_image_input_unsupported(msg):
        return ErrorCategory.IMAGE_INPUT_UNSUPPORTED
    reason = classify_error(msg)
    if reason == "auth_error":
        return ErrorCategory.AUTH
    if reason == "rate_limit":
        return ErrorCategory.RATE_LIMIT
    if is_input_too_large(msg):
        return ErrorCategory.INPUT_TOO_LARGE
    if is_context_overflow(msg):
        return ErrorCategory.CONTEXT_OVERFLOW
    # "overload" and everything else → treat as transient + retry.
    return ErrorCategory.TRANSIENT


def present_provider_error(response: "LLMResponse") -> ProviderErrorPresentation:
    """Convert a provider failure into stable product copy + machine metadata."""
    category = classify_response(response)
    if category == ErrorCategory.IMAGE_INPUT_UNSUPPORTED:
        return ProviderErrorPresentation(
            code="MODEL_IMAGE_INPUT_UNSUPPORTED",
            title="This model can't read images",
            message=(
                "Choose a vision-capable model or remove the image, then try again. "
                "No action was taken."
            ),
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.CONTEXT_OVERFLOW:
        return ProviderErrorPresentation(
            code="MODEL_CONTEXT_LIMIT_EXCEEDED",
            title="This conversation is too large",
            message="Start a new chat or compact the conversation, then try again.",
            retryable=False,
            category=category,
        )
    info = getattr(response, "error_info", None)
    if (
        category == ErrorCategory.INPUT_TOO_LARGE
        and info is not None
        and info.code == "context_window_too_small"
        and info.context_window and info.fixed_overhead and info.required_context
    ):
        return ProviderErrorPresentation(
            code="MODEL_CONTEXT_WINDOW_TOO_SMALL",
            title="This model's context is too small for your agent",
            message=(
                f"The model runs with {info.context_window:,} tokens of context, and your "
                f"agent's instructions and tools alone take about {info.fixed_overhead:,}. "
                f"Load the model with at least {info.required_context:,} tokens of context, "
                "or choose another model."
            ),
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.INPUT_TOO_LARGE:
        return ProviderErrorPresentation(
            code="MODEL_INPUT_LIMIT_EXCEEDED",
            title="This request is too large",
            message=(
                "Compact the conversation or reduce large attachments, then try again."
            ),
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.AUTH and info is not None and info.code == "no_provider":
        return ProviderErrorPresentation(
            code="NO_PROVIDER",
            title="Your agent has no model yet",
            message="Sign in to Flowly or connect a model provider, then try again.",
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.AUTH:
        return ProviderErrorPresentation(
            code="PROVIDER_AUTHENTICATION_FAILED",
            title="Model provider needs attention",
            message="Check the provider connection or API key in Settings, then try again.",
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.INSUFFICIENT_CREDITS and is_email_not_verified(response):
        return ProviderErrorPresentation(
            code="EMAIL_NOT_VERIFIED",
            title="Confirm your email",
            message=(
                "Confirm your email to keep using Flowly's free models. "
                "Your own provider keeps working."
            ),
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.INSUFFICIENT_CREDITS and is_weekly_limit(response):
        return ProviderErrorPresentation(
            code="WEEKLY_LIMIT_REACHED",
            title="Weekly usage limit reached",
            message="It resets by itself. Extra usage keeps your agent going now.",
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.INSUFFICIENT_CREDITS:
        return ProviderErrorPresentation(
            code="INSUFFICIENT_CREDITS",
            title="Usage credits are exhausted",
            message="Top up or upgrade your plan to continue.",
            retryable=False,
            category=category,
        )
    if category == ErrorCategory.RATE_LIMIT:
        return ProviderErrorPresentation(
            code="MODEL_RATE_LIMITED",
            title="The model is busy",
            message="Wait a moment and try again.",
            retryable=True,
            category=category,
        )
    return ProviderErrorPresentation(
        code="MODEL_PROVIDER_UNAVAILABLE",
        title="The model couldn't respond",
        message="Try again. If this continues, choose another model or provider.",
        retryable=True,
        category=category,
    )


def jittered_backoff(
    attempt: int,
    *,
    base_delay: float = 5.0,
    max_delay: float = 120.0,
    jitter_ratio: float = 0.5,
) -> float:
    """Decorrelated exponential backoff with jitter.

    ``attempt`` is 1-indexed (first retry = 1). Returns seconds.
    The jitter is seeded from wall-clock nanoseconds so concurrent
    sessions hitting the same rate limit don't synchronise their retry
    windows (thundering-herd).
    """
    attempt = max(1, attempt)
    if base_delay <= 0:
        return max_delay
    exponent = min(attempt - 1, 63)
    delay = min(base_delay * (2 ** exponent), max_delay)
    seed = (time.time_ns() ^ (attempt * 0x9E3779B9)) & 0xFFFFFFFF
    rng = random.Random(seed)
    jitter = rng.uniform(0, jitter_ratio * delay)
    return delay + jitter


def backoff_for(
    category: ErrorCategory,
    attempt: int,
    *,
    retry_after_seconds: float | None = None,
) -> float | None:
    """Recovery policy for each category.

    Returns the number of seconds to wait before retrying, or ``None``
    if the category is not retryable (caller should exit the loop with
    a clear error message).
    """
    if category in {
        ErrorCategory.CONTEXT_OVERFLOW,
        ErrorCategory.INPUT_TOO_LARGE,
    }:
        return None  # retrying with same context won't help
    if category == ErrorCategory.AUTH:
        return None  # same key will still be rejected
    if category == ErrorCategory.INSUFFICIENT_CREDITS:
        return None  # account is out of credits — no retry/rotation clears it
    if category == ErrorCategory.IMAGE_INPUT_UNSUPPORTED:
        return None  # same model + same image will be rejected again
    if category == ErrorCategory.RATE_LIMIT:
        if retry_after_seconds is not None:
            return max(0.0, min(float(retry_after_seconds), 900.0))
        # Long windows, jittered — anti thundering-herd.
        return jittered_backoff(attempt, base_delay=30.0, max_delay=120.0)
    # TRANSIENT: keep current 5/10/20-ish shape but jittered.
    return jittered_backoff(attempt, base_delay=5.0, max_delay=30.0)
