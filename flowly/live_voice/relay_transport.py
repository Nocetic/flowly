"""Authenticated relay browser identity, independent of client-supplied fields.

Time is the Flowly server's, not this computer's. The server stamps every
frame `expiresAt = floor(its clock) + 300`. A frame is authentic because of
its MAC under this link's own key, and fresh because of its strictly rising
sequence; the expiry only bounds how long a verified identity lasts. So this
verifier reads the server's clock from the frames it has verified (the
newest estimate, carried forward on the monotonic clock) and checks expiry
against that. Before 2026-12 it used this computer's wall clock: a PC five
seconds slow (Windows syncs weekly by default) rejected every request and
the app saw only RPC_TIMEOUT (2026-11-30, a fresh Windows 4.0.19 install).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Callable
from dataclasses import dataclass

from flowly.live_voice.authority import RequestOwner, VoiceAuthorityError, valid_parent_key

CAPABILITY = 'voice-relay-authority-v1'
_MAX_SEQUENCE = 2**53 - 1
#: The server stamps `expiresAt` this many seconds after its own clock (relay voice-authority.ts `wrap`).
FRESHNESS_SECONDS = 300
#: How far this computer's clock may be from the server's before it is worth a log line.
NOTABLE_SKEW_SECONDS = 5


def _identity(value: object, limit: int) -> bool:
    return (isinstance(value, str) and 1 <= len(value) <= limit
            and all(ord(char) >= 32 and ord(char) != 127 for char in value))


@dataclass(frozen=True)
class RelayPrincipal:
    uid: str
    server_id: str
    session_id: str
    conversation_id: str | None
    expires_at: int
    link_id: str


class RelayMessage(dict):
    def __init__(self, payload: dict, principal: RelayPrincipal, kind: str):
        super().__init__(payload)
        self.principal, self.kind = principal, kind


class RelayRequestRejectedError(VoiceAuthorityError):
    """An authentic request from the server (its MAC checks out) that is refused all the same:
    out of order, expired, or malformed inside. It names the request, so the agent can answer it
    with an error instead of leaving the app to time out. Never raised for a frame whose MAC fails."""

    def __init__(self, session_id: str, rpc_id: str, reason: str):
        super().__init__()
        self.session_id, self.rpc_id, self.reason = session_id, rpc_id, reason


class RelayBrowserVerifier:
    def __init__(self, handshake: object, *, server_id: str,
                 now: Callable[[], float] = time.time, monotonic: Callable[[], float] = time.monotonic):
        if (not isinstance(handshake, dict) or set(handshake) != {'version', 'linkId', 'serverId', 'key'}
                or type(handshake['version']) is not int or handshake['version'] != 1
                or not _identity(handshake['linkId'], 128) or not _identity(server_id, 256)
                or handshake['serverId'] != server_id or not valid_parent_key(handshake['key'])):
            raise VoiceAuthorityError()
        self.link_id = handshake['linkId']
        self.server_id = server_id
        self._key = bytes.fromhex(handshake['key'])
        self._sequence = 0
        self._now, self._monotonic = now, monotonic
        self._wall_start, self._monotonic_start = now(), monotonic()
        # Server clock minus the monotonic clock, from the newest verified frames; None before the first.
        self._server_base: float | None = None

    def _local_now(self) -> float:
        return max(self._now(), self._wall_start + self._monotonic() - self._monotonic_start)

    def now(self) -> float:
        """The Flowly server's clock as this link has seen it; this computer's before the first verified frame."""
        if self._server_base is None:
            return self._local_now()
        return self._server_base + self._monotonic()

    @property
    def skew(self) -> float | None:
        """Seconds the server's clock is ahead of this computer's (negative: behind); None before a verified frame."""
        return None if self._server_base is None else self.now() - self._now()

    def verify(self, frame: object) -> RelayMessage:
        if (not isinstance(frame, dict) or set(frame) != {'type', 'body', 'authority', 'mac'}
                or frame['type'] != 'relay.browser' or not isinstance(frame['body'], str)
                or not valid_parent_key(frame['mac'])):
            raise VoiceAuthorityError()
        authority, body = frame['authority'], frame['body']
        if (not isinstance(authority, dict) or set(authority) != {'version', 'linkId', 'sequence', 'kind',
                'userId', 'serverId', 'sessionId', 'conversationId', 'expiresAt'}
                or type(authority['version']) is not int or authority['version'] != 1
                or authority['linkId'] != self.link_id or authority['serverId'] != self.server_id
                or not isinstance(authority['kind'], str) or authority['kind'] not in {'request', 'connected', 'disconnected'}
                or not _identity(authority['userId'], 128) or not _identity(authority['sessionId'], 256)
                or (authority['conversationId'] is not None and not _identity(authority['conversationId'], 512))
                or type(authority['expiresAt']) is not int
                or type(authority['sequence']) is not int or not 0 < authority['sequence'] <= _MAX_SEQUENCE):
            raise VoiceAuthorityError()
        # Authenticity first: nothing below trusts a field the MAC does not cover.
        material = ['flowly-relay-browser-v1', authority['linkId'], str(authority['sequence']),
                    str(authority['expiresAt']), authority['kind'], authority['userId'], authority['serverId'],
                    authority['sessionId'], authority['conversationId'] or '', body]
        try:
            if len(body.encode('utf-8')) > 10 * 1024 * 1024:
                raise VoiceAuthorityError()
            expected = hmac.new(self._key, '\0'.join(material).encode('utf-8'), hashlib.sha256).hexdigest()
        except UnicodeError:
            raise VoiceAuthorityError() from None
        if not hmac.compare_digest(expected, frame['mac']):
            raise VoiceAuthorityError()
        try:
            payload = json.loads(body)
        except ValueError:
            payload = None

        def rejected(reason: str) -> VoiceAuthorityError:
            # Only a request that names itself can be answered; anything else is just refused.
            rpc_id = payload.get('id') if isinstance(payload, dict) else None
            if (authority['kind'] == 'request' and isinstance(payload, dict) and payload.get('type') == 'rpc'
                    and isinstance(rpc_id, str) and 1 <= len(rpc_id) <= 256):
                return RelayRequestRejectedError(authority['sessionId'], rpc_id, reason)
            return VoiceAuthorityError()

        if not isinstance(payload, dict) or payload.get('sessionId') != authority['sessionId']:
            raise rejected('malformed')
        kind = authority['kind']
        expected_types = {'request': {'rpc', 'ping'}, 'connected': {'browser-connected'}, 'disconnected': {'browser-disconnected'}}
        if not isinstance(payload.get('type'), str) or payload['type'] not in expected_types[kind]:
            raise rejected('malformed')
        if not self._sequence < authority['sequence']:
            raise rejected('out_of_order')
        # The server's clock when it stamped this frame; transit makes it an underestimate, so the
        # newest one wins. A frame older than the newest by more than its lifetime has expired.
        stamped = authority['expiresAt'] - FRESHNESS_SECONDS
        base = stamped - self._monotonic()
        server_base = base if self._server_base is None else max(self._server_base, base)
        if not authority['expiresAt'] > server_base + self._monotonic():
            raise rejected('expired')
        # Validate account shape using the same identity type as certificate
        # admission. It remains private Python state, not RPC parameters.
        owner = RequestOwner(authority['userId'])
        principal = RelayPrincipal(owner.uid, self.server_id, authority['sessionId'], authority['conversationId'],
                                   authority['expiresAt'], self.link_id)
        self._sequence = authority['sequence']
        self._server_base = server_base
        return RelayMessage(payload, principal, kind)
