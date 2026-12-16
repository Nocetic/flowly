"""The sources of events of one profile host, and what its owner can choose from.

``HostSources`` builds one source for each kind of event and answers the two
questions only the host can: what a flow can start from here
(``listing``, for ``profiles.workflows.sources``) and a start's web address
(``hook_address``, for ``profiles.workflows.hook``).

A source is given the service's calls, and the service is given the sources,
so the sources are built first and ``bind`` hands them the service.

Connected accounts are read when asked, never kept: what the owner connects or
disconnects counts at once, without a restart. The mailbox and GitHub are the
main agent's, whose home this host runs in.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterable
from typing import TYPE_CHECKING, Any

from flowly.workflows.models import MESSAGE_CHANNELS
from flowly.workflows.sources.base import Source
from flowly.workflows.sources.email import EmailSource
from flowly.workflows.sources.github import GitHubSource
from flowly.workflows.sources.message import MessageSource
from flowly.workflows.sources.webhook import WebhookSource

if TYPE_CHECKING:
    from flowly.workflows.service import WorkflowService

__all__ = ["HostSources", "github_token", "gmail_account"]

MAIN = "default"


def gmail_account() -> dict[str, Any] | None:
    """The connected Gmail's record; None when there is none, or it has to be connected again."""
    from flowly.channels import gmail_auth

    held = gmail_auth.load_credentials()
    if not held or held.get("disconnect_pending") or held.get("reauthorize_required"):
        return None
    return held


def github_token(config: Any) -> str:
    github = getattr(getattr(config, "integrations", None), "github", None)
    token = getattr(github, "token", "")
    return token.strip() if isinstance(token, str) else ""


class HostSources:
    def __init__(
        self,
        *,
        profiles: Callable[[], Iterable[str]],
        config_of: Callable[[str], Any],
        channel_enabled: Callable[[Any, str], bool],
        channel_running: Callable[[str], bool] | None,
        local_hook_url: Callable[[str], str] | None,
        public_hook_url: Callable[[str], str | None] | None,
        public_hooks: Callable[[], bool] | None,
    ) -> None:
        """``config_of`` reads an agent's settings now (None: no such agent). ``channel_running``
        knows the main agent's channels; a named agent's are read from its settings."""
        self._profiles = profiles
        self._config_of = config_of
        self._channel_enabled = channel_enabled
        self._channel_running = channel_running
        self._local_hook_url = local_hook_url
        self._public_hook_url = public_hook_url
        self._public_hooks = public_hooks
        self._service: WorkflowService | None = None
        self.messages = MessageSource(self._fire, listening=self._listening)
        self.hooks = WebhookSource(self._fire, self._save_state, listening=self._listening)
        self.all: tuple[Source, ...] = (
            self.messages,
            EmailSource(self._fire, self._save_state),
            GitHubSource(
                fire=self._fire, save_state=self._save_state, token=lambda: github_token(self._config_of(MAIN)),
            ),
            self.hooks,
        )

    def bind(self, service: WorkflowService) -> None:
        self._service = service

    async def _fire(
        self, workflow_id: str, node_id: str, *, key: str, values: dict[str, Any], item: str = ""
    ) -> bool:
        service = self._service
        return service is not None and await service.event(workflow_id, node_id, key=key, values=values, item=item)

    async def _listening(self) -> None:
        if self._service is not None:
            await self._service.listening()

    def _save_state(self, workflow_id: str, node_id: str, state: dict[str, Any]) -> bool:
        service = self._service
        return service is not None and service.save_state(workflow_id, node_id, state)

    async def hook_address(self, workflow_id: str, node_id: str, renew: bool) -> dict[str, Any]:
        """``{"localUrl", "publicUrl"}``; both hold the start's secret."""
        service = self._service
        if service is None or self._local_hook_url is None:
            raise RuntimeError("This host has no web address for flows.")
        token = self.hooks.address(workflow_id, node_id, renew, service.trigger_state(workflow_id, node_id))
        return {
            "localUrl": self._local_hook_url(token),
            "publicUrl": self._public_hook_url(token) if self._public_hook_url is not None else None,
        }

    async def listing(self) -> dict[str, Any]:
        # Every agent's settings and the credentials file are read from disk.
        return await asyncio.to_thread(self._listing)

    def _listing(self) -> dict[str, Any]:
        from flowly.channels.manager import CHANNEL_LABELS

        channels: list[dict[str, Any]] = []
        main: Any = None
        for name in self._profiles():
            config = self._config_of(name)
            if name == MAIN:
                main = config
            if config is None:
                continue
            for channel in MESSAGE_CHANNELS:
                if not self._channel_enabled(config, channel):
                    continue
                running = self._channel_running if name == MAIN else None
                channels.append({
                    "profile": name,
                    "channel": channel,
                    "label": CHANNEL_LABELS.get(channel, channel.title()),
                    "connected": running is None or running(channel) is True,
                })
        account = gmail_account()
        address = account.get("email") if account is not None else None
        github = getattr(getattr(main, "integrations", None), "github", None)
        repo = getattr(github, "default_repo", "")
        return {
            "channels": channels,
            "email": {"connected": account is not None, "address": address if isinstance(address, str) else ""},
            "github": {
                "connected": bool(github_token(main)),
                "defaultRepo": repo.strip() if isinstance(repo, str) else "",
            },
            "webhook": {"public": self._public_hooks is not None and self._public_hooks() is True},
        }
