"""Building and sending one e-mail through the connected Gmail.

The agent's ``email`` tool and a workflow's ``send`` step both build their
mail here. Nothing here asks the owner: the caller has asked before it sends.

``send_approved`` is the workflow's way. What the owner said yes to may be
hours old, so it takes the files' digests from the approval and sends the very
bytes it checked. It calls Gmail once, never again by itself, and says plainly
when a mail may have gone out although nobody confirmed it.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import mimetypes
import re
from collections.abc import Iterable, Mapping, Sequence
from email import encoders
from email.mime.base import MIMEBase
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

import httpx
from loguru import logger

from flowly.channels import gmail_auth
from flowly.integrations.gmail_reader import API

MAX_ATTACHMENT_BYTES = 35 * 1024 * 1024  # Gmail's limit for one mail
MAX_ADDRESS_CHARS = 254

NOT_CONNECTED = "Gmail is not connected. Connect it, then run this step again."
NO_ACCESS = "Gmail no longer lets Flowly send. Connect Gmail again, then run this step again."
BUSY = "Gmail takes no more e-mails from this account right now. Run this step again later."
REFUSED = "Gmail refused this e-mail. Nothing was sent."
UNREACHABLE = "Gmail could not be reached. Nothing was sent."
UNCONFIRMED = (
    "Gmail did not confirm this e-mail, so it may have gone out. "
    "Look in your Sent mail before you run this step again."
)

# One plain address. Braces are left out although a mailbox may hold them: a
# recipient is never filled in from a value.
_ADDRESS = re.compile(
    r"(?=.{1,64}@)[A-Za-z0-9!#$%&'*+/=?^_`|~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`|~-]+)*"
    r"@(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])"
)
# Everything ``str.splitlines`` (and so the e-mail package) ends a line at, and NUL.
_LINE_BREAKS = re.compile("[" + "".join(map(chr, (0, 10, 11, 12, 13, 28, 29, 30, 0x85, 0x2028, 0x2029))) + "]+")


class AttachmentError(ValueError):
    """A file that cannot go with the mail; its message names the file."""


def one_address(value: Any) -> str | None:
    """``value`` as one plain e-mail address, or ``None``: no name, no list, no line break."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    return value if len(value) <= MAX_ADDRESS_CHARS and _ADDRESS.fullmatch(value) else None


def header_value(value: str) -> str:
    """``value`` on one line: a line break in a mail header would start another header."""
    return _LINE_BREAKS.sub(" ", value)


def check_attachments(paths: Iterable[str]) -> list[Path]:
    """The files as they will be attached (links followed), or ``AttachmentError``."""
    checked: list[Path] = []
    total = 0
    for raw in paths:
        path = Path(raw).expanduser().resolve()
        if not path.exists():
            raise AttachmentError(f"Attachment not found: {path}")
        if not path.is_file():
            raise AttachmentError(f"Not a file: {path}")
        size = path.stat().st_size
        if size == 0:
            raise AttachmentError(f"Empty file: {path}")
        total += size
        if total > MAX_ATTACHMENT_BYTES:
            raise AttachmentError(
                f"Total attachment size exceeds Gmail's 35 MB limit ({total // (1024 * 1024)} MB)"
            )
        checked.append(path)
    return checked


def digest_attachments(paths: Iterable[str]) -> dict[str, str]:
    """What an approval keeps of its files: each one's real path and SHA-256, in order."""
    digests: dict[str, str] = {}
    for path in check_attachments(paths):
        with path.open("rb") as stream:
            digests[str(path)] = hashlib.file_digest(stream, "sha256").hexdigest()
    return digests


def build_message(
    *,
    sender: str,
    to: str,
    subject: str,
    body: str,
    attachments: Sequence[tuple[str, bytes]] = (),
    in_reply_to: str = "",
    references: str = "",
) -> str:
    """The mail as Gmail takes it (base64url). ``attachments``: each file's name and bytes."""
    mail: MIMEText | MIMEMultipart
    if attachments:
        mail = MIMEMultipart()
        mail.attach(MIMEText(body, "plain", "utf-8"))
        for name, content in attachments:
            name = header_value(name)
            guessed, _ = mimetypes.guess_type(name)
            main_type, sub_type = (guessed or "application/octet-stream").split("/", 1)
            part = MIMEBase(main_type, sub_type)
            part.set_payload(content)
            encoders.encode_base64(part)
            part.add_header("Content-Disposition", "attachment", filename=name)
            mail.attach(part)
    else:
        mail = MIMEText(body, "plain", "utf-8")
    mail["To"] = header_value(to)
    mail["From"] = header_value(sender)
    mail["Subject"] = header_value(subject)
    if in_reply_to:
        mail["In-Reply-To"] = header_value(in_reply_to)
        mail["References"] = header_value(references or in_reply_to)
    return base64.urlsafe_b64encode(mail.as_bytes()).decode("ascii")


def _read_approved(paths: Iterable[str], digests: Mapping[str, Any]) -> list[tuple[str, bytes]]:
    attachments: list[tuple[str, bytes]] = []
    for raw in paths:
        path = Path(raw)
        name = header_value(path.name)
        try:
            content = path.read_bytes()
        except OSError as error:
            raise AttachmentError(
                f'The file "{name}" can no longer be read, so nothing was sent. Run this step again.'
            ) from error
        if hashlib.sha256(content).hexdigest() != digests.get(raw):
            raise AttachmentError(
                f'The file "{name}" changed after you were asked, so nothing was sent. '
                "Run this step again to see it as it is now."
            )
        attachments.append((path.name, content))
    return attachments


def _refusal(status: int) -> str:
    if status in (401, 403):
        return NO_ACCESS
    if status == 429:
        return BUSY
    return REFUSED if 400 <= status < 500 else UNCONFIRMED


async def send_approved(target: Mapping[str, Any], text: str, files: Sequence[str]) -> dict[str, Any]:
    """Send a mail the owner has said yes to, once.

    ``target`` holds ``to``, ``subject`` and, with ``files``, ``sha256`` (each
    path's digest from ``digest_attachments``). ``{"delivered": True, "where"}``
    only when Gmail confirmed it, else ``{"delivered": False, "error"}`` with a
    sentence for the owner.
    """

    def failed(reason: str) -> dict[str, Any]:
        return {"delivered": False, "error": reason}

    to = one_address(target.get("to"))
    subject = target.get("subject")
    digests = target.get("sha256") or {}
    if to is None or not isinstance(subject, str) or not isinstance(digests, Mapping):
        return failed(REFUSED)
    try:
        attachments = await asyncio.to_thread(_read_approved, files, digests)
    except AttachmentError as error:
        return failed(str(error))
    # A token refresh does HTTPS of its own; the gateway stays responsive.
    token, sender = await asyncio.to_thread(gmail_auth.get_valid_access_token)
    if not token:
        return failed(NOT_CONNECTED)
    raw = await asyncio.to_thread(
        build_message, sender=sender or "", to=to, subject=subject, body=text, attachments=attachments
    )
    try:
        async with httpx.AsyncClient(follow_redirects=False) as client:
            response = await client.post(
                f"{API}/messages/send",
                headers={"Authorization": f"Bearer {token}"},
                json={"raw": raw},
                timeout=60 if attachments else 30,
            )
    except (httpx.ConnectError, httpx.ConnectTimeout):
        return failed(UNREACHABLE)
    except httpx.HTTPError as error:
        logger.warning("[Gmail] A workflow's e-mail was not confirmed: {}", type(error).__name__)
        return failed(UNCONFIRMED)
    if response.status_code != 200:
        logger.warning("[Gmail] A workflow's e-mail was answered with {}", response.status_code)
        return failed(_refusal(response.status_code))
    return {"delivered": True, "where": to}
