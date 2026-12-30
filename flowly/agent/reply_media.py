"""Reply-media envelope — attach tool-produced files to the agent's OWN reply.

A media-producing tool (``image_generate``, ``screenshot``, …) returns
:func:`media_envelope` as its result. The agent loop parses it with
:func:`extract_reply_media`, collects the paths onto the turn's outgoing
``OutboundMessage.media`` (delivered to every surface — web/iOS via ``/api/media``,
messaging channels via native upload), and shows the model the human ``summary``
instead of the raw JSON.

This is how mainstream assistants surface generated media: it rides the assistant
turn (one bubble), and the model never orchestrates a separate send. The
``message`` tool stays for its real job — proactive / cross-channel sends.

One module owns the contract so the producer (tools) and consumer (loop) can't
drift apart.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

# Envelope key. Present in the JSON => the loop should peel media off and attach
# it to the reply. Chosen to be unlikely in any normal tool result.
_KEY = "_reply_media"

# Optional companion key: per-file descriptors (duration, dimensions, poster)
# that a path alone cannot express. Images never needed it — a client can open
# the file and see everything. Video does: a player must know the duration and
# aspect before it fetches a byte. Old envelopes omit the key and old readers
# ignore it, so both shapes coexist without a version negotiation.
_ASSETS_KEY = "_reply_media_assets"


def media_envelope(paths: list[str], summary: str, assets: list | None = None) -> str:
    """Build a tool result asking the loop to attach ``paths`` to the reply.

    ``summary`` is the human, model-facing text shown in place of the envelope.
    ``assets`` are optional :class:`~flowly.media.assets.MediaAsset` records for
    those paths. The path list stays authoritative for delivery, so a tool with
    no metadata to add keeps calling this with two arguments.
    """
    payload: dict = {_KEY: [str(p) for p in paths], "summary": summary}
    if assets:
        payload[_ASSETS_KEY] = [a.to_dict() for a in assets]
    return json.dumps(payload)


def extract_reply_media(
    raw_result: str, *, require_existing: bool = True, strict: bool = False,
) -> tuple[list[str], str | None]:
    """Parse a tool result → ``(existing_file_paths, human_summary)``.

    Returns ``([], None)`` when ``raw_result`` is not a reply-media envelope, so
    the loop can skip non-media tools cheaply (a substring guard avoids parsing
    every tool result as JSON). Only paths that exist on disk are returned — a
    stale or fabricated path is dropped rather than handed to a channel.

    Trust-boundary consumers can request ``require_existing=False, strict=True``
    to inspect every declared path with their own secure file reader, rejecting
    malformed envelopes and missing files instead of silently losing artifacts.
    """
    if not isinstance(raw_result, str) or _KEY not in raw_result:
        return [], None
    try:
        parsed = json.loads(raw_result)
    except (json.JSONDecodeError, TypeError, ValueError):
        if strict:
            raise ValueError("Invalid reply-media envelope") from None
        return [], None
    if not isinstance(parsed, dict):
        if strict:
            raise ValueError("Invalid reply-media envelope")
        return [], None
    if _KEY not in parsed:
        return [], None
    media = parsed.get(_KEY)
    if not isinstance(media, list) or not media:
        if strict:
            raise ValueError("Reply-media envelope requires a non-empty path list")
        return [], None
    if strict and any(not isinstance(path, str) or not path for path in media):
        raise ValueError("Invalid reply-media path")
    paths = [p for p in media if isinstance(p, str) and p and (not require_existing or Path(p).is_file())]
    summary = parsed.get("summary")
    return paths, (summary if isinstance(summary, str) else None)


def extract_reply_media_assets(raw_result: str) -> list:
    """Parse the optional asset descriptors out of a reply-media envelope.

    Kept separate from :func:`extract_reply_media` so the loop's existing
    two-value contract is untouched: callers that only need paths don't have to
    learn about assets, and an envelope without them is not an error.

    Only descriptors whose file still exists are returned — the same rule the
    path list follows, so the two can never disagree about what is deliverable.
    """
    if not isinstance(raw_result, str) or _ASSETS_KEY not in raw_result:
        return []
    try:
        parsed = json.loads(raw_result)
    except (json.JSONDecodeError, TypeError, ValueError):
        return []
    if not isinstance(parsed, dict):
        return []

    from flowly.media.assets import assets_from_meta

    return [a for a in assets_from_meta(parsed.get(_ASSETS_KEY)) if Path(a.path).is_file()]


# ``MEDIA:/absolute/path`` — the token the channel hints tell the agent to put
# in its reply to attach a file it made (flowly/agent/prompt_blocks.py). The
# loop takes the tokens out of the final reply and attaches the files the same
# way a media tool's envelope does, so every surface gets a real attachment
# instead of the literal token. Optional backticks around the token go with it.
_MEDIA_TOKEN = re.compile(r"`?MEDIA:(/[^\s`\"'<>]+)`?")
# Punctuation a sentence puts after a path, never part of the file name we
# were pointed at (checked only when the path as written does not exist).
_TRAILING = ".,;:!?)]}"

# How large an attachment may be: what the clients fetch from the media dir
# (``flowly.media.serving.MAX_SHARE_BYTES``).
_MAX_ATTACH_BYTES = 512 * 1024 * 1024

# The channels that are the owner's own apps. There a file the agent names goes
# wherever it is, as in any coding agent the owner runs; only private files are
# refused. On a channel other people may write to (Telegram, Slack, email, …) a
# file must be one of the agent's own or one this turn made, so nobody can talk
# the agent into sending them the owner's documents.
OWNER_APP_CHANNELS = frozenset({"desktop", "ios", "android", "web", "cli", "tui", "api", "voice"})

# Never sent anywhere: credentials, keys and system stores.
_PRIVATE_HOME_DIRS = (
    ".ssh", ".aws", ".gnupg", ".kube", ".docker", ".config", ".azure", ".gcloud",
    ".password-store", ".local/share/keyrings", ".mozilla", ".netrc.d",
)
_PRIVATE_SYSTEM_DIRS = ("/etc", "/private/etc", "/proc", "/sys", "/dev", "/var/db", "/private/var/db",
                        "/Library/Keychains", "/System")
_PRIVATE_NAMES = frozenset({
    ".netrc", ".npmrc", ".pypirc", ".git-credentials", ".pgpass", ".my.cnf",
    "authorized_keys", "known_hosts", "credentials", "credentials.json", "token.json",
})
_PRIVATE_NAME_PATTERNS = (
    re.compile(r"^\.env(\..*)?$"),
    re.compile(r"^id_(rsa|dsa|ecdsa|ed25519)(_sk)?(\.pub)?$"),
    re.compile(r".*\.(pem|key|p12|pfx|jks|keystore|kdbx|keychain|keychain-db|gpg|asc)$", re.IGNORECASE),
)
# In a Flowly home (the agent's, the default one, any agent's under profiles/)
# only these folders hold things to show a person; the rest is Flowly's own
# bookkeeping (settings, keys, chats, logs, databases).
_SHOWN_HOME_DIRS = frozenset({
    "media", "screenshots", "workspace", "flowlet_attachments", "clipboard", "pets", "skills",
})
_DATABASE_SUFFIXES = (".sqlite", ".sqlite3", ".db", "-wal", "-shm", ".sqlite-journal", ".db-journal")


def _flowly_homes() -> list[Path]:
    from flowly import profile

    homes: list[Path] = []
    for home in (profile.get_flowly_home(), getattr(profile, "_DEFAULT_HOME", None)):
        if home is None:
            continue
        try:
            resolved = Path(home).expanduser().resolve()
        except OSError:
            continue
        if resolved not in homes:
            homes.append(resolved)
    return homes


def private_path_reason(path: Path) -> str | None:
    """Why ``path`` (resolved) must never leave this machine, or None."""
    name = path.name
    if name in _PRIVATE_NAMES or any(p.match(name) for p in _PRIVATE_NAME_PATTERNS):
        return "private file"
    home = Path.home()
    try:
        home = home.resolve()
    except OSError:
        pass
    for folder in _PRIVATE_HOME_DIRS:
        if path.is_relative_to(home / folder):
            return "private file"
    library = home / "Library"
    if path.is_relative_to(library) and not path.is_relative_to(library / "Mobile Documents"):
        return "private file"
    for folder in _PRIVATE_SYSTEM_DIRS:
        if path.is_relative_to(folder):
            return "private file"
    for flowly_home in _flowly_homes():
        if not path.is_relative_to(flowly_home):
            continue
        parts = path.relative_to(flowly_home).parts
        if len(parts) >= 3 and parts[0] == "profiles":
            parts = parts[2:]
        if len(parts) < 2 or parts[0] not in _SHOWN_HOME_DIRS or any(part.startswith(".") for part in parts):
            return "private file"
        if name.endswith(_DATABASE_SUFFIXES):
            return "private file"
    return None


@dataclass
class DeliveryScope:
    """What one turn may attach, and what it could not.

    ``started_at`` (wall clock) lets a file this turn wrote go from anywhere;
    ``places`` are the agent's own folders (its home, workspace, the turn's
    working folder ``cwd``, temp); ``anywhere`` is set on the owner's own apps.
    ``refused`` collects ``(path, reason)`` so the reply can say what did not
    come, instead of dropping it in a log.
    """

    started_at: float
    places: tuple[Path, ...]
    anywhere: bool = False
    cwd: Path | None = None
    refused: list[tuple[str, str]] = field(default_factory=list)
    #: Files attached to the reply by code that has no reply list of its own:
    #: Flowly's tools lent to Claude Code (``flowly.mcp.server.tool_runtime``).
    attached: list[str] = field(default_factory=list)

    def attach(self, path: str) -> None:
        if path and path not in self.attached:
            self.attached.append(path)

    def check(self, raw: str) -> tuple[Path | None, str]:
        return deliverable_media_path(raw, list(self.places), since=self.started_at, anywhere=self.anywhere)


_DELIVERY_SCOPE: ContextVar[DeliveryScope | None] = ContextVar("flowly_delivery_scope", default=None)


def current_delivery_scope() -> DeliveryScope | None:
    return _DELIVERY_SCOPE.get()


@contextmanager
def delivery_scope(*, channel: str = "", workspace: str | Path | None = None,
                   cwd: str | Path | None = None, started_at: float | None = None):
    """Bind one turn's delivery rules for the code it runs (its tools included)."""
    scope = DeliveryScope(
        started_at=time.time() if started_at is None else started_at,
        places=tuple(media_token_roots(workspace, cwd=cwd)),
        anywhere=str(channel or "").lower() in OWNER_APP_CHANNELS,
        cwd=Path(cwd).expanduser() if cwd else None,
    )
    token = _DELIVERY_SCOPE.set(scope)
    try:
        yield scope
    finally:
        _DELIVERY_SCOPE.reset(token)


#: Where commands write by habit, also when this process has a temp dir of its own.
SHARED_TEMP = Path("/tmp")


def media_token_roots(workspace: str | Path | None = None, *, cwd: str | Path | None = None) -> list[Path]:
    """Where an agent's own files live: its home, its workspace, its working folder, temp dirs.

    Private files inside them are still refused (:func:`private_path_reason`).
    """
    from flowly.profile import get_flowly_home

    roots = [get_flowly_home(), Path(tempfile.gettempdir()), SHARED_TEMP]
    for extra in (workspace, cwd):
        if extra:
            roots.append(Path(extra).expanduser())
    resolved: list[Path] = []
    for root in roots:
        try:
            path = root.resolve()
        except OSError:
            continue
        if path not in resolved:
            resolved.append(path)
    return resolved


#: A file written this long before the turn began still counts as this turn's
#: (file systems with coarse timestamps, a clock step).
_TURN_CLOCK_SLACK_SECONDS = 2.0


def deliverable_media_path(
    raw: str, roots: list[Path], *, since: float | None = None, anywhere: bool = False,
) -> tuple[Path | None, str]:
    """``(path, "")`` when ``raw`` names a file a reply may attach, else ``(None, reason)``.

    Any type goes: what the apps cannot show they offer as a download
    (:func:`flowly.media.serving.served_mime`). Refused: private files
    everywhere; and, unless ``anywhere``, a file outside ``roots`` that was
    not written since ``since``.
    """
    raw = os.path.expanduser(raw) if isinstance(raw, str) else raw
    if not isinstance(raw, str) or not raw.startswith("/"):
        return None, "not absolute"
    try:
        path = Path(raw).resolve(strict=True)
    except (OSError, RuntimeError):
        return None, "not found"
    if not path.is_file():
        return None, "not a file"
    reason = private_path_reason(path)
    if reason:
        return None, reason
    try:
        stat = path.stat()
    except OSError:
        return None, "not found"
    if not anywhere and not any(path.is_relative_to(root) for root in roots):
        if since is None or stat.st_mtime < since - _TURN_CLOCK_SLACK_SECONDS:
            return None, "outside the agent's files"
    if stat.st_size <= 0:
        return None, "empty"
    if stat.st_size > _MAX_ATTACH_BYTES:
        return None, "too large"
    return path, ""


_REFUSAL_TEXT = {
    "tr": {
        "head": "Gönderemediğim dosyalar:",
        "not found": "dosya bulunamadı",
        "not a file": "bu bir klasör, dosya değil",
        "private file": "özel bir dosya (anahtar, parola ya da Flowly ayarı), hiçbir sohbete gönderilmez",
        "outside the agent's files": "bu sohbete yalnızca ajanın kendi dosyaları ve bu turda yaptıkları gider",
        "empty": "dosya boş",
        "too large": "dosya çok büyük (en fazla 512 MB)",
        "not absolute": "tam yol değil",
        "could not be published": "dosya sohbete hazırlanamadı",
    },
    "en": {
        "head": "Files I couldn't send:",
        "not found": "the file wasn't found",
        "not a file": "it's a folder, not a file",
        "private file": "it's a private file (keys, passwords or Flowly's settings) and never goes to a chat",
        "outside the agent's files": "this chat only receives the agent's own files and ones made this turn",
        "empty": "the file is empty",
        "too large": "the file is too large (512 MB at most)",
        "not absolute": "it isn't a full path",
        "could not be published": "the file couldn't be prepared for the chat",
    },
}


def refusal_note(refused: list[tuple[str, str]], language: str | None = None) -> str:
    """The lines a reply ends with when files it named could not be sent."""
    if not refused:
        return ""
    words = _REFUSAL_TEXT.get(language or "en", _REFUSAL_TEXT["en"])
    seen: set[str] = set()
    lines = [words["head"]]
    for raw, reason in refused:
        if raw in seen:
            continue
        seen.add(raw)
        lines.append(f"- `{Path(raw).name or raw}`: {words.get(reason, reason)}")
    return "\n".join(lines)


def take_media_tokens(
    text: str, roots: list[Path] | None = None, *, scope: DeliveryScope | None = None,
) -> tuple[str, list[str], list[tuple[str, str]]]:
    """Take every ``MEDIA:`` token out of ``text``.

    Returns the text without them, the files to attach (resolved, in order, no
    repeats) and the refused tokens with why. Refused tokens leave the text
    too: a raw server path is noise to the reader, and a channel adapter must
    never get a second chance to send it.
    """
    if not isinstance(text, str) or "MEDIA:" not in text:
        return text, [], []
    accepted: list[str] = []
    refused: list[tuple[str, str]] = []

    def take(match: re.Match) -> str:
        raw, tail = match.group(1), ""
        while raw and raw[-1] in _TRAILING and not os.path.exists(raw):
            raw, tail = raw[:-1], raw[-1] + tail
        path, reason = scope.check(raw) if scope is not None else deliverable_media_path(raw, roots or [])
        if path is None:
            refused.append((raw, reason))
        elif str(path) not in accepted:
            accepted.append(str(path))
        return tail

    cleaned = _MEDIA_TOKEN.sub(take, text)
    # A token on its own line leaves the line empty: close the gap it leaves.
    lines = [line.rstrip() for line in cleaned.splitlines()]
    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
    return cleaned, accepted, refused


def publish_reply_file(path: str, media_dir: Path | None = None) -> str:
    """The copy of an attached file the clients can open at full size.

    Clients show a reply's attachment from a small inline preview and fetch
    the original by its name from the media directory (``/api/media``, and the
    relay's media window). A file attached from anywhere else (a screenshot in
    ``screenshots/``, a file in the workspace) was never there, so the client
    could only blow its preview up. It is published there: hard-linked when it
    can be, copied otherwise, under a name that does not overwrite another
    file. Returns the published path, or ``path`` when it is already there, is
    a URL, or cannot be published (the preview still shows then).
    """
    if not isinstance(path, str) or not path or path.startswith(("http://", "https://")):
        return path
    import shutil
    from hashlib import sha256

    from loguru import logger

    if media_dir is None:
        from flowly.profile import get_flowly_home

        media_dir = get_flowly_home() / "media"
    try:
        source = Path(path).resolve(strict=True)
        media_dir.mkdir(parents=True, exist_ok=True)
        media_dir = media_dir.resolve()
        if source.parent == media_dir:
            # Already servable; the path stays as the producing tool wrote it,
            # which is the key its asset descriptor is filed under.
            return path
        name = source.name
        if name.startswith("."):
            name = "attachment" + source.suffix
        target = media_dir / name
        if target.exists() and not target.samefile(source):
            stat = source.stat()
            digest = sha256(f"{source}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()[:8]
            target = media_dir / f"{source.stem}-{digest}{source.suffix}"
        if target.exists():
            if target.samefile(source):
                return str(target)
            raise FileExistsError(target)
        try:
            os.link(source, target)
        except OSError:
            shutil.copy2(source, target)
        return str(target)
    except (OSError, ValueError) as exc:
        logger.warning(f"[media] could not publish {path} for full-size viewing: {exc}")
        return path
