"""Long-term memory writes from Live Voice, on the selected agent's own runtime.

Voice uses the agent's ordinary ``memory_append`` tool through the runtime's
tool registry, so the same content guard, duplicate protection, size cap and
tool routing apply as in a chat turn. Like ``voice.context`` this is served by
each runtime for itself: a named agent's note lands in that agent's memory.
"""
from __future__ import annotations

import re
from typing import Any, Awaitable, Callable

from flowly.live_voice.sessions import VoiceError, bounded_text

MAX_NOTE_CHARS = 2000

Execute = Callable[[dict], Awaitable[Any]]


#: The voice assistant's reading of a note, as a chat's memory_append gives it.
_LABELS = {'about': ('owner', 'agent', 'task'), 'durability': ('lasting', 'season', 'day', 'never')}


def validate_memory_append(params: dict) -> dict:
    if set(params) - {'content', 'about', 'durability', 'valid_until'}:
        raise VoiceError('INVALID_PARAMS', 'A voice memory note carries its content and its reading only; '
                                           'the runtime owns its scope.')
    note = {'content': bounded_text(params.get('content'), 'content', maximum=MAX_NOTE_CHARS)}
    for key, allowed in _LABELS.items():
        value = params.get(key)
        if value is not None:
            if value not in allowed:
                raise VoiceError('INVALID_PARAMS', f'{key} must be one of: {", ".join(allowed)}.')
            note[key] = value
    until = params.get('valid_until')
    if until is not None:
        if not isinstance(until, str) or (until and not re.fullmatch(r'\d{4}-\d{2}-\d{2}', until)):
            raise VoiceError('INVALID_PARAMS', 'valid_until must be YYYY-MM-DD.')
        note['valid_until'] = until
    return note


async def governed_voice_note(registry: Any, governor: Any, note: dict, *, platform: str = 'voice',
                              enabled_toolsets: Any = None, disabled_toolsets: Any = None) -> str:
    """A voice note where memory is governed: what the owner said out loud in
    a call, kept at once as in a chat (never asked about, 2026-12-13). The
    gate's quote-free rules, routing and the content guard still apply; with
    no governor it is the ordinary tool call."""
    if governor is None:
        note = {'content': note.get('content')}  # an ungoverned memory has no reading to give
        return await registry.execute('memory_append', note, platform=platform,
                                      enabled_toolsets=enabled_toolsets, disabled_toolsets=disabled_toolsets)
    if not registry.has('memory_append') or not registry.is_available(
        'memory_append', platform=platform, enabled_toolsets=enabled_toolsets, disabled_toolsets=disabled_toolsets,
    ):
        return f"Error: Tool 'memory_append' is unavailable for platform '{platform}'"
    from flowly.agent.tools.content_guard import scan_content

    content = str(note.get('content') or '').strip()
    violation = scan_content(content)
    if violation:
        return f'Error: {violation}'
    if not any(note.get(key) for key in ('about', 'durability', 'valid_until')):
        note = {**note, **await _read_note(governor, content)}
    return governor.voice_note(content, about=note.get('about') or 'owner',
                               durability=note.get('durability') or 'lasting',
                               valid_until=note.get('valid_until') or '')


async def _read_note(governor: Any, content: str) -> dict:
    """The agent's model reads a note the call sent without its reading (the
    voice service sends what it heard and nothing else), as it reads a chat:
    one day's news, one job or the agent's own workings stay out. A reading
    that fails or makes no sense leaves the note as it was before, a lasting
    fact the owner stated: what they said out loud is never lost to it."""
    import asyncio

    from loguru import logger

    from flowly.memory import gate

    reader_fn = getattr(governor, 'reader_fn', None)
    if reader_fn is None or not content or gate.holds_credential(content):
        return {}
    try:
        reader = reader_fn()
        if reader is None:
            return {}
        # Off the event loop: the model call is bridged back to it.
        labels = (await asyncio.to_thread(reader, [('call', content)]) or {}).get('call') or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning('[memory-gov] call note read failed, kept as said: {}', type(exc).__name__)
        return {}
    if not isinstance(labels, dict):
        return {}
    reading = {key: labels[key] for key, allowed in _LABELS.items() if labels.get(key) in allowed}
    until = labels.get('valid_until')
    if isinstance(until, str) and re.fullmatch(r'\d{4}-\d{2}-\d{2}', until):
        reading['valid_until'] = until
    # Labels only, never the note's words.
    logger.info('[memory-gov] call note read: {}', ' '.join(f'{k}={v}' for k, v in reading.items()) or 'no usable reading')
    return reading


def memory_receipt(result: Any) -> dict:
    """The tool's own outcome, typed for the voice backend. Never claims a save it did not make."""
    text = str(result or '')
    until = re.match(r'Remembered until (\d{4}-\d{2}-\d{2})', text)
    if until:
        return {'status': 'saved', 'reason': f'Kept until {until.group(1)}, then it drops by itself.'}
    if text.startswith('Appended to MEMORY.md') or text.startswith('Remembered'):
        return {'status': 'saved'}
    if text.startswith("Saved for the owner's review"):
        return {'status': 'saved', 'review': True,
                'reason': 'It becomes memory once the owner accepts it.'}
    if text.startswith('Rejected:') or text.startswith('Already remembered'):
        return {'status': 'duplicate', 'reason': 'This is already in memory.'}
    if text.startswith('Not saved:'):
        return {'status': 'rejected', 'reason': text[len('Not saved:'):].strip()}
    if text.startswith("Error: Tool 'memory_append'"):
        # Not registered, routed off for voice, or outside the caller's permissions.
        return {'status': 'unavailable', 'reason': 'Memory writing is not available for this agent.'}
    if text.startswith('[blocked:'):
        return {'status': 'rejected', 'reason': 'A policy on this agent blocked the note.'}
    if text.startswith('Error writing memory') or not text.startswith('Error:'):
        return {'status': 'failed', 'reason': 'The note could not be saved.'}
    # The content guard's refusal (an injection or exfiltration pattern).
    return {'status': 'rejected', 'reason': 'The note looks like instructions or secret data and was not saved.'}


class VoiceMemory:
    def __init__(self, execute: Execute):
        self._execute = execute

    async def append(self, params: dict) -> dict:
        note = validate_memory_append(params)
        return memory_receipt(await self._execute(note))
