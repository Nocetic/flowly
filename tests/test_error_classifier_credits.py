"""Tests for the CREDITS_V2 out-of-credits (HTTP 402) terminal classification.

When the Flowly proxy's USD credit ledger is depleted it returns 402 with an
``insufficient_credits`` error. The subagent retry loop must treat that as a
HARD stop — retrying or rotating keys can't make an empty account pay, and a
backoff-retry burst against a 402 is pure waste (and noise). These tests pin
that contract on the classifier the loop drives.
"""

from __future__ import annotations

import pytest

from flowly.agent.error_classifier import (
    ErrorCategory,
    backoff_for,
    classify_response,
    is_insufficient_credits,
)
from flowly.providers.base import LLMResponse


def _err(content: str) -> LLMResponse:
    """An error-carrying response as the provider would emit on failure."""
    return LLMResponse(content=content, tool_calls=[], finish_reason="error")


class TestInsufficientCreditsDetection:
    @pytest.mark.parametrize(
        "msg",
        [
            'Error calling LLM: {"error":{"type":"insufficient_credits"}}',
            "Insufficient credits. Available: $0.00. Please purchase more.",
            "HTTP 402 Payment Required",
            "You are out of credits",
            "openai.APIStatusError: Error code: 402 - insufficient_credits",
        ],
    )
    def test_recognised_as_insufficient_credits(self, msg: str) -> None:
        assert is_insufficient_credits(msg) is True
        assert classify_response(_err(msg)) is ErrorCategory.INSUFFICIENT_CREDITS

    def test_insufficient_credits_is_terminal(self) -> None:
        # None backoff == do not retry.
        assert backoff_for(ErrorCategory.INSUFFICIENT_CREDITS, 1) is None
        assert backoff_for(ErrorCategory.INSUFFICIENT_CREDITS, 5) is None


class TestNoFalsePositives:
    @pytest.mark.parametrize(
        "msg",
        [
            "rate limit exceeded, please slow down",
            "401 invalid api key",
            "maximum context length exceeded",
            "the server is overloaded (503)",
            "some unknown transient blip",
        ],
    )
    def test_other_errors_not_misread_as_credits(self, msg: str) -> None:
        assert is_insufficient_credits(msg) is False
        assert classify_response(_err(msg)) is not ErrorCategory.INSUFFICIENT_CREDITS


class TestCreditsTakesPriority:
    def test_402_wins_even_with_other_noise(self) -> None:
        # A wrapped SDK error can carry several status-ish tokens; the hard
        # 402 stop must win so we don't fall through to a retryable bucket.
        msg = "429-ish wording but really: 402 insufficient_credits, service unavailable"
        assert classify_response(_err(msg)) is ErrorCategory.INSUFFICIENT_CREDITS


class TestWeeklyLimit:
    """The proxy's weekly limit (WEEKLY_LIMITS) is a 402 too: a hard stop, said as a weekly limit."""

    WEEKLY = (
        'Error calling LLM: {"error":{"message":"Weekly usage limit reached. It resets Mon, 02 Nov 2026 '
        '12:30:00 GMT. Buy extra usage to keep going now.","type":"insufficient_credits","code":"weekly_limit"}}'
    )

    def test_is_a_hard_stop_like_any_402(self) -> None:
        from flowly.agent.error_classifier import is_weekly_limit

        response = _err(self.WEEKLY)
        assert classify_response(response) == ErrorCategory.INSUFFICIENT_CREDITS
        assert backoff_for(ErrorCategory.INSUFFICIENT_CREDITS, 0) is None
        assert is_weekly_limit(response) is True

    def test_says_weekly_limit_not_out_of_credits(self) -> None:
        from flowly.agent.error_classifier import present_provider_error

        presentation = present_provider_error(_err(self.WEEKLY))
        assert presentation.code == "WEEKLY_LIMIT_REACHED"
        assert presentation.title == "Weekly usage limit reached"
        assert presentation.retryable is False

    def test_plain_out_of_credits_is_unchanged(self) -> None:
        from flowly.agent.error_classifier import present_provider_error

        presentation = present_provider_error(_err('Error calling LLM: {"error":{"type":"insufficient_credits"}}'))
        assert presentation.code == "INSUFFICIENT_CREDITS"


class TestEmailNotVerified:
    """The proxy's email verification gate is a 402 too: a hard stop, said as "confirm your email"."""

    GATED = (
        'Error calling LLM: {"error":{"message":"Confirm your email to use Flowly\'s free models and Live Voice. '
        'Your own provider keeps working.","type":"insufficient_credits","code":"email_not_verified"}}'
    )

    def test_is_a_hard_stop_like_any_402(self) -> None:
        from flowly.agent.error_classifier import is_email_not_verified

        response = _err(self.GATED)
        assert classify_response(response) == ErrorCategory.INSUFFICIENT_CREDITS
        assert backoff_for(ErrorCategory.INSUFFICIENT_CREDITS, 0) is None
        assert is_email_not_verified(response) is True

    def test_reads_the_structured_code(self) -> None:
        from flowly.agent.error_classifier import is_email_not_verified
        from flowly.providers.base import LLMErrorInfo

        response = _err("Payment Required")
        response.error_info = LLMErrorInfo(status_code=402, code="email-not-verified", type="insufficient_credits")
        assert is_email_not_verified(response) is True

    def test_says_confirm_your_email_not_out_of_credits(self) -> None:
        from flowly.agent.error_classifier import present_provider_error

        presentation = present_provider_error(_err(self.GATED))
        assert presentation.code == "EMAIL_NOT_VERIFIED"
        assert presentation.title == "Confirm your email"
        assert "Your own provider keeps working" in presentation.message
        assert presentation.retryable is False

    def test_weekly_limit_and_plain_credits_are_unchanged(self) -> None:
        from flowly.agent.error_classifier import is_email_not_verified, present_provider_error

        assert is_email_not_verified(_err(TestWeeklyLimit.WEEKLY)) is False
        assert present_provider_error(_err(TestWeeklyLimit.WEEKLY)).code == "WEEKLY_LIMIT_REACHED"
        assert present_provider_error(_err('{"error":{"type":"insufficient_credits"}}')).code == "INSUFFICIENT_CREDITS"

    def test_an_unreadable_account_is_retried(self) -> None:
        # The gate answers 503 when it cannot read the account: transient, not a stop.
        from flowly.providers.base import LLMErrorInfo

        response = _err('Error calling LLM: {"error":{"type":"api_error","code":"email_verification_unavailable"}}')
        response.error_info = LLMErrorInfo(status_code=503, code="email_verification_unavailable", type="api_error")
        assert classify_response(response) == ErrorCategory.TRANSIENT
        assert backoff_for(ErrorCategory.TRANSIENT, 1) is not None
