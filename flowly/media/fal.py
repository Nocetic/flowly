"""FAL image-generation client.

Calls FAL's synchronous endpoint (``POST https://fal.run/{model}``), then
downloads the result image(s) into ``<flowly home>/media`` under the media
layer's download rules (``generate.download_output``: HTTPS only, no
redirects, a size ceiling held while streaming, the content type checked),
so they flow through
Flowly's existing media delivery (``/api/media`` for remote/web/iOS clients,
direct upload for messaging channels). Returns local paths + source URLs.

Sync is fine for image models (a few seconds); long jobs/video can move to the
queue API later. Network failures and auth errors are raised as ``FalError`` with
a short, user-facing message.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from flowly.media.authority import capture_media_access

_FAL_SYNC = "https://fal.run"
# Generation can take a while; the download leg is quick.
_TIMEOUT = httpx.Timeout(180.0, connect=10.0)
_UA = "flowly/media-fal"


class FalError(RuntimeError):
    """A FAL request failed (auth, network, or malformed response).

    ``refused`` is True when FAL turned the generation down when it was sent
    (a 4xx answer other than a timeout): nothing was made, nothing is owed.
    """

    def __init__(self, message: str, *, refused: bool = False) -> None:
        super().__init__(message)
        self.refused = refused


def access_refusal(response: httpx.Response) -> str | None:
    """What a 401, 402 or 403 from fal means, in a sentence that says what to fix; None for any other answer.

    An account whose balance ran out is answered 403 like a key without access,
    and only fal's own words tell them apart.
    """
    status = response.status_code
    if status not in (401, 402, 403):
        return None
    try:
        body = response.json()
    except ValueError:
        body = None
    detail = " ".join(str(body.get("detail") or "").split()) if isinstance(body, dict) else ""
    try:
        key = response.request.headers.get("Authorization", "").removeprefix("Key ").strip()
    except RuntimeError:  # an answer with no request behind it
        key = ""
    detail = (detail.replace(key, "…") if key else detail)[:200]
    if status == 402 or "balance" in detail.lower():
        return "fal has no balance left on this account. Top it up at fal.ai/dashboard/billing, then try again."
    if status == 401:
        return "fal rejected the API key. Put one that works in Flowly's media settings."
    return f"fal does not allow this account to do it: {detail}" if detail else "fal does not allow this account to do it (HTTP 403)."


def media_dir() -> Path:
    from flowly.profile import get_flowly_home

    d = get_flowly_home() / "media"
    d.mkdir(parents=True, exist_ok=True)
    return d


async def generate_image(
    *,
    api_key: str,
    model: str,
    prompt: str,
    image_size: str = "landscape_4_3",
    num_images: int = 1,
    output_format: str = "png",
    image_urls: list[str] | None = None,
    on_submit: Any = None,
) -> dict[str, Any]:
    """Generate image(s) and download them to the media dir.

    ``image_urls`` (https or ``data:`` URIs) are the images an edit model works
    from; one alone is also sent as ``image_url``, the name single-image
    models use.

    ``on_submit`` is called just before the request is sent: from then on
    the pictures may be paid for, whatever happens after.

    Returns ``{"paths": [...], "urls": [...], "model": str, "seed": Any}``.
    """
    if not (api_key or "").strip():
        raise FalError("FAL API key is missing — set it in setup.")
    if not (prompt or "").strip():
        raise FalError("prompt is empty.")

    access = capture_media_access()
    payload: dict[str, Any] = {
        "prompt": prompt.strip(),
        "num_images": max(1, min(int(num_images or 1), 4)),
        "output_format": output_format,
    }
    if image_size:
        payload["image_size"] = image_size
    if image_urls:
        payload["image_urls"] = list(image_urls)
        if len(image_urls) == 1:
            payload["image_url"] = image_urls[0]

    headers = {"Authorization": f"Key {api_key}", "Content-Type": "application/json", "User-Agent": _UA}
    if on_submit is not None:
        on_submit()
    async with httpx.AsyncClient(timeout=_TIMEOUT) as client:
        try:
            r = await client.post(f"{_FAL_SYNC}/{model}", headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise FalError(f"network error contacting FAL: {exc}") from exc
        refused = 400 <= r.status_code < 500 and r.status_code != 408
        if (why := access_refusal(r)) is not None:
            raise FalError(why, refused=True)
        if r.status_code != 200:
            raise FalError(f"FAL returned HTTP {r.status_code}: {r.text[:200]}", refused=refused)
        try:
            data = r.json()
        except Exception as exc:  # noqa: BLE001
            raise FalError(f"malformed FAL response: {exc}") from exc

    images = data.get("images") or []
    if not images:
        raise FalError("FAL returned no images.")

    from flowly.media.generate import GenerationError, download_output

    paths: list[str] = []
    urls: list[str] = []
    for img in images:
        src = (img or {}).get("url") if isinstance(img, dict) else None
        if not src:
            continue
        urls.append(src)
        try:
            dest = await download_output(src, kind="image", dest_dir=media_dir(), access=access)
        except GenerationError:
            continue
        paths.append(str(dest))

    if not paths:
        raise FalError("generated image(s) could not be downloaded.")
    return {"paths": paths, "urls": urls, "model": model, "seed": data.get("seed")}
