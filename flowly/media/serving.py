"""Serving generated media off this machine's disk — the shared rules.

Two transports hand media to clients: the gateway's HTTP streaming route and
the relay bridge (a client asks the relay, the relay asks this bot over its
agent socket). Both must answer the same questions the same way — is this id
safe, does the file exist, may this type be served — so the rules live here
once instead of drifting apart in two places.

The relay side works in WINDOWS rather than streams on purpose. A window
request ("give me bytes 4194304..8388607 of vid-abc.mp4") is stateless: the bot
reads, replies with one frame, and forgets. No open file handles across
messages, no per-connection stream state to leak when a socket drops, and
backpressure falls out for free — the relay simply doesn't ask for the next
window until the previous one has been written to the client.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from flowly.media.assets import DOCUMENT_TYPES, guess_mime

# Mirror of the gateway's streaming ceiling: bounds what one file may be, not
# what one request may read.
MAX_SERVE_BYTES = 2 * 1024 * 1024 * 1024

# What is shown inline: media. Documents too (below); every other file the
# agent sends is served as a download (:func:`served_mime`).
SERVABLE_MIME_PREFIXES = ("image/", "video/", "audio/")

# Files the agent shows in a chat besides media (``assets.DOCUMENT_TYPES``):
# served too, never indexed in the media library.
SHARED_DOCUMENT_TYPES = frozenset(DOCUMENT_TYPES.values())

# Types a browser would run if it opened them (markup, scripts). They are
# always handed over as a download, never shown.
ACTIVE_MIME_TYPES = frozenset({
    "image/svg+xml", "text/html", "application/xhtml+xml", "application/xml", "text/xml",
    "application/javascript", "text/javascript", "application/x-javascript", "text/x-python",
    "application/x-sh", "text/x-shellscript",
})
DOWNLOAD_MIME = "application/octet-stream"


def served_mime(name: str | Path) -> str:
    """The type a file in the media dir is served as.

    Media and the documents every app opens keep their own type and show
    inline; anything else (a 3D model, an archive, code, a page) is served as
    a plain download, so the agent can hand over any file it made without a
    browser ever running it.
    """
    mime = guess_mime(name)
    if mime in ACTIVE_MIME_TYPES:
        return DOWNLOAD_MIME
    if mime.startswith(SERVABLE_MIME_PREFIXES) or mime in SHARED_DOCUMENT_TYPES:
        return mime
    return DOWNLOAD_MIME


# A file outside the media dir is copied in to be shown, up to this size.
MAX_SHARE_BYTES = 512 * 1024 * 1024

# One window must fit in one relay frame after base64 (+33%) and JSON overhead.
# The relay caps agent frames at 10 MB; 4 MB raw → ~5.5 MB encoded. One frame
# per window is what keeps the protocol stateless.
MAX_WINDOW_BYTES = 4 * 1024 * 1024


def resolve_media_id(
    name: str, media_dir: Path | None = None
) -> tuple[Path | None, str, int]:
    """Resolve a media id (a bare basename) to a file inside the media dir.

    Returns ``(path, "", 0)`` on success or ``(None, error, http_status)``.
    ``media_dir`` lets a transport pin the directory it already knows (and lets
    tests isolate one); the default is this profile's media directory. The
    containment rules, in one place for every transport:

      * the id is a BASENAME — any separator, ``..`` or leading dot is rejected
        before it touches the filesystem;
      * the RESOLVED target must still sit inside the RESOLVED media dir, which
        is what stops a symlink planted in the media dir from reading elsewhere.
    """
    if not name or "/" in name or "\\" in name or ".." in name or name.startswith("."):
        return None, "invalid id", 400
    if media_dir is None:
        from flowly.profile import get_flowly_home

        media_dir = get_flowly_home() / "media"
    media_dir = media_dir.resolve()
    try:
        target = (media_dir / name).resolve()
    except (OSError, RuntimeError):
        return None, "invalid id", 400
    if target != media_dir and media_dir not in target.parents:
        return None, "forbidden", 403
    if not target.is_file():
        return None, "not found", 404
    from flowly.media.authority import media_visible

    if not media_visible(media_dir / name):
        return None, "not found", 404
    return target, "", 0


def share_in_media_dir(path: Path, media_dir: Path | None = None) -> str | None:
    """The media id a client fetches this file by, or None when it cannot be shown.

    A file in the media dir is its own name. One elsewhere (a screenshot, a
    file the message tool sends) is published there first, as a reply's
    ``MEDIA:`` file is (``publish_reply_file``): clients only ever fetch from
    the media dir (:func:`resolve_media_id`), so the copy is what makes the
    file reachable, and nothing beside it is.
    """
    from flowly.agent.reply_media import publish_reply_file

    if media_dir is None:
        from flowly.profile import get_flowly_home

        media_dir = get_flowly_home() / "media"
    try:
        source = path.resolve()
        if not source.is_file() or source.stat().st_size > MAX_SHARE_BYTES:
            return None
        published = Path(publish_reply_file(str(source), media_dir))
        target, _error, _status = resolve_media_id(published.name, media_dir)
        return published.name if target is not None and target == published.resolve() else None
    except OSError:
        return None


@dataclass(frozen=True, slots=True)
class MediaWindow:
    """One answered window request."""

    ok: bool
    size: int = 0
    mime_type: str = ""
    data: bytes = b""
    eof: bool = False
    error: str = ""


def read_media_window(
    media_id: str, offset: int = 0, length: int = 0, media_dir: Path | None = None
) -> MediaWindow:
    """Read one bounded window of a media file, or explain why not.

    ``length == 0`` is a metadata probe: size and mime only, no bytes — what a
    HEAD request or a Range validation needs. Errors come back as values, not
    exceptions, because every caller is about to serialize the answer onto a
    wire anyway.
    """
    target, error, _status = resolve_media_id(media_id, media_dir)
    if target is None:
        return MediaWindow(ok=False, error="invalid_id" if error == "invalid id" else (
            "forbidden" if error == "forbidden" else "not_found"
        ))

    mime = served_mime(target.name)

    try:
        size = target.stat().st_size
    except OSError:
        return MediaWindow(ok=False, error="not_found")
    if size > MAX_SERVE_BYTES:
        return MediaWindow(ok=False, error="too_large")

    if length <= 0:
        return MediaWindow(ok=True, size=size, mime_type=mime, eof=offset >= size)

    offset = max(0, int(offset))
    if offset >= size:
        # Past the end is an answerable question, not a failure: the caller
        # learns the real size and can 416 with a correct Content-Range.
        return MediaWindow(ok=True, size=size, mime_type=mime, eof=True)

    window = min(int(length), MAX_WINDOW_BYTES, size - offset)
    try:
        with target.open("rb") as handle:
            handle.seek(offset)
            data = handle.read(window)
    except OSError:
        return MediaWindow(ok=False, error="not_found")

    return MediaWindow(
        ok=True,
        size=size,
        mime_type=mime,
        data=data,
        eof=offset + len(data) >= size,
    )
