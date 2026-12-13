"""Long-term memory writes from Live Voice, on the selected agent's own runtime.

Voice uses the agent's ordinary ``memory_append`` tool through the runtime's
tool registry, so the same content guard, duplicate protection, size cap and
tool routing apply as in a chat turn. Like ``voice.context`` this is served by
each runtime for itself: a named agent's note lands in that agent's memory.
"""
from __future__ import annotations

from typing import Any, Awaitable, Callable

from flowly.live_voice.sessions import VoiceError, bounded_text

MAX_NOTE_CHARS = 2000

Execute = Callable[[dict], Awaitable[Any]]


def validate_memory_append(params: dict) -> dict:
    if set(params) - {'content'}:
        raise VoiceError('INVALID_PARAMS', 'A voice memory note carries its content only; the runtime owns its scope.')
    return {'content': bounded_text(params.get('content'), 'content', maximum=MAX_NOTE_CHARS)}


async def governed_voice_note(registry: Any, governor: Any, note: dict, *, platform: str = 'voice',
                              enabled_toolsets: Any = None, disabled_toolsets: Any = None) -> str:
    """A voice note where memory is governed: what the owner said out loud in
    a call, kept at once as in a chat (never asked about, 2026-12-13). The
    gate's quote-free rules, routing and the content guard still apply; with
    no governor it is the ordinary tool call."""
    if governor is None:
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
    return governor.voice_note(content)


def memory_receipt(result: Any) -> dict:
    """The tool's own outcome, typed for the voice backend. Never claims a save it did not make."""
    text = str(result or '')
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
