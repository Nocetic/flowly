"""``send_file`` — hand the person any file, and know at once whether it went.

Before, a file reached the chat only when the final reply named it with
``MEDIA:/path``; one the rules refused was dropped in a log, and the agent told
the person it was attached (a Sculta model and its preview, 2026-12-10). This
tool checks each file by the turn's delivery rules
(:mod:`flowly.agent.reply_media`) while the agent can still act, attaches the
ones that may go to its reply, and says why any could not.
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from flowly.agent.tools.base import Tool

MAX_FILES = 10


class SendFileTool(Tool):
    effect = "outward"

    @property
    def name(self) -> str:
        return "send_file"

    @property
    def description(self) -> str:
        return (
            "Send files to the person in this chat: anything you made, found or were asked for — pictures, "
            "documents, 3D models, archives, code, recordings. They arrive attached to your reply on every app "
            "and channel; what an app cannot show it offers as a download. Give full paths (~ is fine). The "
            "result says which files were attached and why any could not be: tell the person when one could "
            "not, never say a file is attached unless this said so."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "paths": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": MAX_FILES,
                    "description": "Full paths of the files to send.",
                },
            },
            "required": ["paths"],
        }

    async def execute(self, **kwargs: Any) -> str:
        import asyncio

        return await asyncio.to_thread(self._send, kwargs.get("paths"))

    def _send(self, raw_paths: Any) -> str:
        from flowly.agent.reply_media import (
            DeliveryScope,
            current_delivery_scope,
            media_envelope,
            media_token_roots,
        )

        if isinstance(raw_paths, str):
            raw_paths = [raw_paths]
        if not isinstance(raw_paths, list) or not raw_paths:
            return "Error: give paths, a list of full file paths."
        scope = current_delivery_scope()
        if scope is None:
            import time

            scope = DeliveryScope(started_at=time.time(), places=tuple(media_token_roots()))
        cwd = scope.cwd
        accepted: list[str] = []
        refused: list[tuple[str, str]] = []
        for raw in raw_paths[:MAX_FILES]:
            text = str(raw or "").strip()
            if text.startswith("MEDIA:"):
                text = text[len("MEDIA:"):]
            text = os.path.expanduser(text)
            if text and not text.startswith("/") and cwd is not None:
                text = str(Path(cwd) / text)
            path, reason = scope.check(text)
            if path is None:
                refused.append((str(raw), reason))
            elif str(path) not in accepted:
                accepted.append(str(path))
        lines: list[str] = []
        if accepted:
            names = ", ".join(Path(p).name for p in accepted)
            lines.append(f"Attached to your reply: {names}.")
        for raw, reason in refused:
            lines.append(f"Not sent: {raw} ({reason}).")
        if len(raw_paths) > MAX_FILES:
            lines.append(f"Only the first {MAX_FILES} were taken; send the rest in another call.")
        summary = " ".join(lines)
        if not accepted:
            return f"Error: nothing was sent. {summary}"
        return media_envelope(accepted, summary)
