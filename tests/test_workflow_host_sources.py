"""The host ties the sources of events to the workflow service.

A message, a web request and a mail really start the flow that listens for
them, through the host's own wiring; what can be chosen and what is connected
is read from the settings as they are now.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from flowly.channels import gmail_auth
from flowly.integrations import gmail_send
from flowly.profile_host import ProfileHost
from flowly.profile_host_contract import ProfileHostError
from tests.test_profile_host_workflows import drain, home, socket, switch  # noqa: F401 - fixtures

TELEGRAM = {"kind": "message", "profile": "default", "channel": "telegram", "contains": "invoice"}


def graph(event: dict[str, Any], *after: dict[str, Any]) -> dict[str, Any]:
    nodes = [{"id": "n1", "ref": "start", "kind": "when", "config": {"event": event}}, *after]
    edges = [
        {"id": f"e{i}", "from": nodes[i]["id"], "port": "out", "to": nodes[i + 1]["id"]}
        for i in range(len(nodes) - 1)
    ]
    return {"formatVersion": 1, "nodes": nodes, "edges": edges}


def a_host(**kwargs: Any) -> ProfileHost:
    host = ProfileHost()
    host.enable_workflows(cron=None, local_hook_url=lambda token: f"http://127.0.0.1:1/hooks/{token}", **kwargs)
    return host


async def settle(host: ProfileHost) -> None:
    await drain(host)
    await host.workflows.drain()


async def call(host: ProfileHost, method: str, **params: Any) -> dict[str, Any]:
    return await host.dispatch(f"profiles.workflows.{method}", params)


async def a_flow(host: ProfileHost, event: dict[str, Any], *after: dict[str, Any], state: str = "on") -> str:
    made = (await call(host, "create", name="Invoices", graph=graph(event, *after)))["workflow"]
    if state != "draft":
        await call(host, "edit", id=made["id"], baseRevision=made["revision"], ops=[], state=state)
    return made["id"]


async def runs(host: ProfileHost, flow: str) -> list[dict[str, Any]]:
    await settle(host)
    return (await call(host, "runs.list", id=flow))["runs"]


async def run_at(host: ProfileHost, flow: str, status: str) -> dict[str, Any]:
    """The flow's newest run once it is at ``status``; a step works in a task of its own."""
    async with asyncio.timeout(10):
        while not (found := await runs(host, flow)) or found[0]["status"] != status:
            await asyncio.sleep(0.01)
    return found[0]


async def test_a_message_in_the_main_agents_channel_starts_the_flow(home: Path) -> None:  # noqa: F811
    switch(home, True)
    host = a_host()
    flow = await a_flow(host, TELEGRAM)
    message = {"channel": "telegram", "text": "The invoice is here", "sender": "Ayşe", "sender_id": "7",
               "chat": "", "chat_id": "7", "group": False, "message_id": "1"}
    await host.offer_workflow_message("default", message)
    await host.offer_workflow_message("default", {**message, "message_id": "2", "text": "Hello"})
    await host.offer_workflow_message("someone-else", {**message, "message_id": "3"})
    assert [run["trigger"]["kind"] for run in await runs(host, flow)] == ["message"]
    await host.shutdown()


async def test_a_web_address_works_once_the_flow_is_on_and_only_the_new_one_after_a_renewal(home: Path) -> None:  # noqa: F811
    switch(home, True)
    host = a_host(public_hook_url=lambda token: f"https://example.test/v1/hooks/h/{token}")
    flow = await a_flow(host, {"kind": "webhook"}, state="draft")
    made = await call(host, "hook", id=flow, nodeId="n1")
    token = made["localUrl"].rsplit("/", 1)[1]
    assert made["publicUrl"].endswith(token)
    assert not (await host.workflow_hooks.receive(token, b"{}")).ok  # the flow is off

    view = (await call(host, "get", id=flow))["workflow"]
    assert token not in json.dumps(view)
    await call(host, "edit", id=flow, baseRevision=view["revision"], ops=[], state="on")
    assert (await host.workflow_hooks.receive(token, b"{}")).ok
    assert len(await runs(host, flow)) == 1

    renewed = (await call(host, "hook", id=flow, nodeId="n1", renew=True))["localUrl"].rsplit("/", 1)[1]
    assert renewed != token
    assert not (await host.workflow_hooks.receive(token, b"{}")).ok
    assert (await host.workflow_hooks.receive(renewed, b"{}")).ok
    await host.shutdown()


@pytest.mark.parametrize("started", [False, True])
async def test_what_arrives_while_the_host_starts_is_heard(home: Path, started: bool) -> None:  # noqa: F811
    switch(home, True)
    host = a_host()
    asked = await a_flow(host, {"kind": "webhook"}, state="draft")
    token = (await call(host, "hook", id=asked, nodeId="n1"))["localUrl"].rsplit("/", 1)[1]
    revision = (await call(host, "get", id=asked))["workflow"]["revision"]
    await call(host, "edit", id=asked, baseRevision=revision, ops=[], state="on")
    told = await a_flow(host, TELEGRAM)
    await host.shutdown()

    again = a_host()
    if started:
        again.start_workflows()  # in the background: nothing has been read yet
    assert (await again.workflow_hooks.receive("A" * 43, b"{}")).code == "NOT_FOUND"
    await again.shutdown()

    again = a_host()
    if started:
        again.start_workflows()
    assert (await again.workflow_hooks.receive(token, b"{}")).ok
    assert len(await runs(again, asked)) == 1
    await again.shutdown()

    again = a_host()
    if started:
        again.start_workflows()
    await again.offer_workflow_message("default", {"channel": "telegram", "text": "invoice", "chat_id": "7", "id": "1"})
    assert len(await runs(again, told)) == 1
    await again.shutdown()
    # Closed is not "never heard of": the sender tries again at the next start.
    assert (await again.workflow_hooks.receive(token, b"{}")).code == "UNAVAILABLE"


async def test_a_request_is_not_called_unknown_when_the_flows_cannot_be_read(home: Path) -> None:  # noqa: F811
    switch(home, True)
    first = a_host()
    await a_flow(first, TELEGRAM)
    await first.shutdown()
    [database] = home.rglob("workflows.sqlite3")
    for extra in database.parent.glob("workflows.sqlite3-*"):
        extra.unlink()
    database.write_bytes(b"not a database" * 100)
    host = a_host()
    assert (await host.workflow_hooks.receive("A" * 43, b"{}")).code == "UNAVAILABLE"
    await host.offer_workflow_message("default", {"channel": "telegram", "text": "invoice", "chat_id": "7", "id": "1"})
    await host.shutdown()


async def test_a_request_that_waits_for_the_start_is_answered_when_the_host_stops(  # noqa: F811
    home: Path, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    switch(home, True)
    host = a_host()
    never = asyncio.Event()

    async def ready() -> None:
        await never.wait()

    monkeypatch.setattr(host.workflows, "_ready", ready)
    request = asyncio.create_task(host.workflow_hooks.receive("A" * 43, b"{}"))
    given_up = asyncio.create_task(host.workflow_hooks.receive("A" * 43, b"{}"))
    await asyncio.sleep(0.01)
    given_up.cancel()
    await asyncio.sleep(0.01)
    assert not request.done()
    await host.shutdown()
    assert (await asyncio.wait_for(request, 5)).code == "UNAVAILABLE"


async def test_nothing_is_opened_for_a_request_while_workflows_are_off(home: Path) -> None:  # noqa: F811
    switch(home, False)
    host = a_host()
    assert (await host.workflow_hooks.receive("A" * 43, b"{}")).code == "NOT_FOUND"
    await host.offer_workflow_message("default", {"channel": "telegram", "text": "invoice", "chat_id": "7", "id": "1"})
    assert not list(home.rglob("workflows.sqlite3"))
    await host.shutdown()


async def test_a_mail_goes_out_only_after_the_owner_says_send(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    switch(home, True)
    sent: list[tuple[Any, ...]] = []

    async def send_approved(target: dict[str, Any], text: str, files: list[str]) -> dict[str, Any]:
        sent.append((target["to"], text))
        return {"delivered": True, "where": target["to"]}

    monkeypatch.setattr(gmail_send, "send_approved", send_approved)
    host = a_host()
    flow = await a_flow(host, TELEGRAM, {
        "id": "n2", "ref": "mail", "kind": "send",
        "config": {"target": {"kind": "email", "to": "ayse@example.com"}, "text": "Got: {{start}}"},
    })
    await host.offer_workflow_message("default", {
        "channel": "telegram", "text": "invoice 12", "chat_id": "7", "message_id": "1"})
    run = await run_at(host, flow, "waiting")
    waits = (await call(host, "runs.get", runId=run["id"]))["run"]["waits"]
    assert sent == [] and "ayse@example.com" in waits[0]["question"]
    await call(host, "answer", waitId=waits[0]["id"], choice="send")
    await run_at(host, flow, "done")
    assert sent == [("ayse@example.com", "Got: invoice 12")]
    await host.shutdown()


async def test_the_listing_and_the_problems_follow_what_is_connected_now(home: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    switch(home, True, channels={"telegram": {"enabled": True, "token": "t"}})
    held: dict[str, Any] = {}
    monkeypatch.setattr(gmail_auth, "load_credentials", lambda service="gmail": held or None)
    host = a_host(channel_running=lambda name: False, public_hooks=lambda: True)
    flow = await a_flow(host, {"kind": "email"}, state="draft")
    listed = await call(host, "sources")
    assert listed["channels"] == [
        {"profile": "default", "channel": "telegram", "label": "Telegram", "connected": False}]
    assert listed["email"] == {"connected": False, "address": ""}
    assert listed["github"] == {"connected": False, "defaultRepo": ""}
    assert listed["webhook"] == {"public": True}
    codes = [p["code"] for p in (await call(host, "get", id=flow))["workflow"]["problems"]]
    assert "EMAIL_NOT_CONNECTED" in codes

    held.update(email="me@example.com", refresh_token="r")
    switch(home, True, integrations={"github": {"token": "secret", "defaultRepo": "me/app"}})
    listed = await call(host, "sources")
    assert listed["email"] == {"connected": True, "address": "me@example.com"}
    assert listed["github"] == {"connected": True, "defaultRepo": "me/app"}
    assert listed["channels"] == [] and "secret" not in json.dumps(listed)
    codes = [p["code"] for p in (await call(host, "get", id=flow))["workflow"]["problems"]]
    assert "EMAIL_NOT_CONNECTED" not in codes

    held.update(reauthorize_required=True)
    assert (await call(host, "sources"))["email"]["connected"] is False
    await host.shutdown()


async def test_nothing_starts_while_workflows_are_off_and_an_agent_is_never_told_the_address(home: Path) -> None:  # noqa: F811
    switch(home, True)
    host = a_host()
    flow = await a_flow(host, {"kind": "webhook"})
    token = (await call(host, "hook", id=flow, nodeId="n1"))["localUrl"].rsplit("/", 1)[1]
    with pytest.raises(ProfileHostError):
        await host.workflows.dispatch("profiles.workflows.hook", {"id": flow, "nodeId": "n1"}, by="agent")
    await call(host, "settings.set", enabled=False)
    assert not (await host.workflow_hooks.receive(token, b"{}")).ok
    await host.shutdown()
