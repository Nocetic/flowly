"""The relay authority keeps the Flowly server's time, so a skewed PC clock cannot lose requests.

2026-11-30: a fresh Windows install (Desktop 4.0.19, Core 4.0.1) logged
"Relay browser identity could not be verified" 403 times in 17 minutes and the
app showed RPC_TIMEOUT for every list and chat: the PC's clock was a few seconds
behind the server's, and the verifier compared the server's `expiresAt` with the
local clock (accepting only -5 s .. +300 s). The frames were authentic all along.
"""
import copy
import hashlib
import hmac
import json
import logging
from unittest.mock import AsyncMock

import pytest

from flowly.live_voice.authority import VoiceAuthorityError
from flowly.live_voice.relay_transport import RelayBrowserVerifier, RelayRequestRejectedError

KEY = 'c' * 64
HANDSHAKE = {'version': 1, 'linkId': 'link-skew', 'serverId': 'server-a', 'key': KEY}


def frame(sequence: int, server_now: int, *, rpc_id: str | None = 'r', kind: str = 'request', body: dict | None = None):
    payload = body if body is not None else {'type': 'rpc', 'id': rpc_id, 'method': 'profiles.rooms.list', 'sessionId': 'browser-a'}
    text = json.dumps(payload)
    authority = {'version': 1, 'linkId': 'link-skew', 'sequence': sequence, 'kind': kind, 'userId': 'account-a',
                 'serverId': 'server-a', 'sessionId': 'browser-a', 'conversationId': None, 'expiresAt': server_now + 300}
    material = ['flowly-relay-browser-v1', 'link-skew', str(sequence), str(authority['expiresAt']), kind,
                'account-a', 'server-a', 'browser-a', '', text]
    mac = hmac.new(bytes.fromhex(KEY), '\0'.join(material).encode('utf-8'), hashlib.sha256).hexdigest()
    return {'type': 'relay.browser', 'authority': authority, 'body': text, 'mac': mac}


class Clocks:
    """A server clock, this computer's wall clock (off by `skew`), and its monotonic clock."""

    def __init__(self, skew: float):
        self.server, self.skew, self.mono = 1_000_000.0, skew, 500.0

    def wall(self):
        return self.server + self.skew

    def tick(self, seconds: float):
        self.server += seconds
        self.mono += seconds

    def reader(self):
        return RelayBrowserVerifier(HANDSHAKE, server_id='server-a', now=self.wall, monotonic=lambda: self.mono)


@pytest.mark.parametrize('skew', [-6, -30, -3600, 301, 7200])
def test_a_skewed_clock_loses_no_request(skew):
    """Before: 6 s slow or 301 s fast and every request was refused."""
    clocks = Clocks(skew)
    reader = clocks.reader()
    for sequence in range(1, 6):
        assert reader.verify(frame(sequence, int(clocks.server)))['method'] == 'profiles.rooms.list'
        clocks.tick(20)
    assert abs(reader.now() - clocks.server) <= 1
    assert abs(reader.skew + skew) <= 1


def test_this_computer_resyncing_its_clock_mid_link_changes_nothing():
    clocks = Clocks(-8)
    reader = clocks.reader()
    reader.verify(frame(1, int(clocks.server)))
    clocks.skew = +120  # Windows Time corrects, overshooting
    clocks.tick(5)
    reader.verify(frame(2, int(clocks.server)))
    clocks.skew = -400
    clocks.tick(5)
    assert reader.verify(frame(3, int(clocks.server)))['id'] == 'r'


def test_a_frame_older_than_its_lifetime_on_the_servers_clock_is_refused_and_answerable():
    clocks = Clocks(-10)
    reader = clocks.reader()
    old = frame(2, int(clocks.server), rpc_id='late')
    clocks.tick(400)
    reader.verify(frame(1, int(clocks.server)))
    with pytest.raises(RelayRequestRejectedError) as refused:
        reader.verify(old)
    assert (refused.value.session_id, refused.value.rpc_id, refused.value.reason) == ('browser-a', 'late', 'expired')


def test_transit_delay_on_the_first_frame_does_not_reject_the_next():
    clocks = Clocks(0)
    reader = clocks.reader()
    delayed = frame(1, int(clocks.server))
    clocks.tick(90)  # held up in transit before this computer read it
    reader.verify(delayed)
    clocks.tick(1)
    assert reader.verify(frame(2, int(clocks.server)))['id'] == 'r'


def test_an_authentic_request_out_of_order_is_answerable_an_unauthentic_one_is_not():
    clocks = Clocks(0)
    reader = clocks.reader()
    reader.verify(frame(2, int(clocks.server)))
    with pytest.raises(RelayRequestRejectedError) as refused:
        reader.verify(frame(1, int(clocks.server), rpc_id='replayed'))
    assert refused.value.reason == 'out_of_order'
    forged = frame(3, int(clocks.server), rpc_id='forged')
    forged['mac'] = 'd' * 64
    with pytest.raises(VoiceAuthorityError) as plain:
        reader.verify(forged)
    assert not isinstance(plain.value, RelayRequestRejectedError)
    tampered = frame(3, int(clocks.server), rpc_id='tampered')
    tampered['authority']['sessionId'] = 'browser-b'
    with pytest.raises(VoiceAuthorityError) as moved:
        reader.verify(tampered)
    assert not isinstance(moved.value, RelayRequestRejectedError)


def test_only_requests_with_an_id_are_answerable():
    clocks = Clocks(0)
    reader = clocks.reader()
    reader.verify(frame(2, int(clocks.server)))
    ping = frame(1, int(clocks.server), body={'type': 'ping', 'sessionId': 'browser-a'})
    with pytest.raises(VoiceAuthorityError) as refused:
        reader.verify(ping)
    assert not isinstance(refused.value, RelayRequestRejectedError)


def test_a_rejected_frame_does_not_move_the_servers_clock_or_sequence():
    clocks = Clocks(0)
    reader = clocks.reader()
    reader.verify(frame(1, int(clocks.server)))
    before = reader.now()
    future = frame(5, int(clocks.server) + 10_000, body={'type': 'nope', 'sessionId': 'browser-a'})
    with pytest.raises(VoiceAuthorityError):
        reader.verify(future)
    assert reader.now() == before
    assert reader.verify(frame(2, int(clocks.server)))['id'] == 'r'


@pytest.fixture
def channel():
    from flowly.bus.queue import MessageBus
    from flowly.channels.web import WebChannel
    from flowly.config.schema import WebChannelConfig
    from tests.test_chat_command_transport import Socket

    web, socket = WebChannel(WebChannelConfig(enabled=True, server_id='server-a'), MessageBus()), Socket()
    return web, socket


def attach(web, socket, clocks):
    web._ws = socket
    web._relay_authority = clocks.reader()
    web._relay_authority_enabled = True
    web._relay_principals.clear()


@pytest.mark.asyncio
async def test_the_agent_answers_a_skewed_computers_request(channel, monkeypatch):
    web, socket = channel
    clocks = Clocks(-12)
    attach(web, socket, clocks)
    dispatch = AsyncMock()
    monkeypatch.setattr(web, '_dispatch_rpc', dispatch)
    await web._handle_relay_message(socket, frame(1, int(clocks.server)))
    assert dispatch.await_count == 1
    # The verified identity lives on the server's clock, not this computer's.
    assert 'browser-a' in web._relay_principals
    clocks.tick(200)
    await web._handle_relay_message(socket, frame(2, int(clocks.server), rpc_id='r2'))
    assert dispatch.await_count == 2


@pytest.mark.asyncio
async def test_a_refused_request_gets_an_error_instead_of_silence(channel, monkeypatch):
    web, socket = channel
    clocks = Clocks(0)
    attach(web, socket, clocks)
    dispatch = AsyncMock()
    monkeypatch.setattr(web, '_dispatch_rpc', dispatch)
    first = frame(1, int(clocks.server), rpc_id='once')
    await web._handle_relay_message(socket, first)
    await web._handle_relay_message(socket, copy.deepcopy(first))
    assert dispatch.await_count == 1
    assert socket.sent[-1] == {'type': 'rpc', 'id': 'once', 'sessionId': 'browser-a',
                               'error': {'code': 'AGENT_REQUEST_REJECTED',
                                         'message': 'Your agent could not accept this request. Try again.',
                                         'retryable': True}}
    sent = len(socket.sent)
    forged = frame(2, int(clocks.server), rpc_id='forged')
    forged['mac'] = 'e' * 64
    await web._handle_relay_message(socket, forged)
    assert len(socket.sent) == sent  # nothing answers a frame the server did not sign


@pytest.mark.asyncio
async def test_a_skewed_clock_is_logged_once_per_link(channel, monkeypatch, caplog):
    from loguru import logger

    web, socket = channel
    clocks = Clocks(-42)
    attach(web, socket, clocks)
    monkeypatch.setattr(web, '_dispatch_rpc', AsyncMock())
    handler = logger.add(lambda message: logging.getLogger('skew').info(message.record['message']), level='INFO')
    try:
        with caplog.at_level(logging.INFO, logger='skew'):
            for sequence in range(1, 4):
                await web._handle_relay_message(socket, frame(sequence, int(clocks.server), rpc_id=f'r{sequence}'))
    finally:
        logger.remove(handler)
    lines = [record.message for record in caplog.records if 'clock' in record.message]
    assert lines == ["[WebChannel] This computer's clock is 42s behind the Flowly server's; using the server's"]


@pytest.mark.asyncio
async def test_a_voice_token_from_the_servers_clock_is_valid_on_a_slow_computer(monkeypatch):
    """Before: a token issued now (`iat` = server time) was "from the future" on a PC 20 s slow."""
    from flowly.live_voice import server_clock
    from flowly.live_voice.access import VoiceAccessError, VoiceAccessVerifier
    from tests.test_voice_access import HOST
    from tests.test_voice_access import fixture as certificate_fixture

    token, _, fetch, _, issued = certificate_fixture()
    monkeypatch.setattr('flowly.live_voice.server_clock.time.time', lambda: issued - 20)
    with pytest.raises(VoiceAccessError):
        await VoiceAccessVerifier(fetch_keys=fetch).verify(token(), HOST)  # no link yet: the local clock
    source = lambda: float(issued)  # noqa: E731 - a link that has verified the server's clock
    server_clock.use(source)
    try:
        principal = await VoiceAccessVerifier(fetch_keys=fetch).verify(token(), HOST)
        assert principal.uid == 'account-1'
    finally:
        server_clock.release(source)


@pytest.mark.asyncio
async def test_the_web_channel_lends_its_links_server_clock_and_takes_it_back(channel):
    from flowly.live_voice import server_clock

    web, socket = channel
    clocks = Clocks(-90)
    attach(web, socket, clocks)
    assert web._server_clock_now() is None  # nothing verified yet
    web._relay_authority.verify(frame(1, int(clocks.server)))
    assert abs(server_clock.now() - clocks.server) <= 1
    socket.close = AsyncMock()
    await web.stop()
    assert abs(server_clock.now() - clocks.wall()) > 60  # released: back to this computer's clock
