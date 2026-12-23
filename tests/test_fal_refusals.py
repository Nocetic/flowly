"""What fal's refusal means, said apart: a wrong key, an empty balance, or no access.

Live, 2026-12-23: a flow's picture failed with "rejected the API key (401/403)".
fal answers 403 for an account without balance too, so nobody could tell what to fix.
"""

from __future__ import annotations

import httpx
import pytest

from flowly.media import fal, fal_queue

EMPTY = '{"detail": "User is locked. Reason: Exhausted balance. Top up your balance at fal.ai/dashboard/billing."}'
CASES = [
    (403, EMPTY, "no balance left", "key"),
    (402, "", "no balance left", "key"),
    (401, '{"detail": "Cannot access application. Authentication is required."}', "rejected the API key", "balance"),
    (403, '{"detail": "Model is not available to this account."}', "Model is not available to this account.", "balance"),
    (403, "<html>", "HTTP 403", "balance"),
]


async def _picture(monkeypatch, status: int, body: str) -> fal.FalError:
    client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda _request: httpx.Response(status, text=body))
    monkeypatch.setattr(fal.httpx, "AsyncClient", lambda **_kwargs: client(transport=transport))
    with pytest.raises(fal.FalError) as error:
        await fal.generate_image(api_key="secret-key", model="fal-ai/flux/schnell", prompt="A cat.")
    return error.value


@pytest.mark.parametrize("status, body, said, never", CASES)
async def test_a_picture_says_what_to_fix(monkeypatch, status, body, said, never):
    error = await _picture(monkeypatch, status, body)
    assert said in str(error) and never not in str(error) and error.refused is True


@pytest.mark.parametrize("status, body, said, never", CASES)
def test_a_queued_job_says_the_same(status, body, said, never):
    with pytest.raises(fal_queue.FalQueueError) as error:
        fal_queue._raise_for_status(httpx.Response(status, text=body), "submit", "secret-key")
    assert said in str(error.value) and never not in str(error.value) and error.value.refused is True


async def test_what_fal_says_never_shows_the_key(monkeypatch):
    error = await _picture(monkeypatch, 403, '{"detail": "Key secret-key may not use this."}')
    assert "secret-key" not in str(error)
