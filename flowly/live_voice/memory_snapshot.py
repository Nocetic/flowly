"""The agent's memory and identity for a voice call: the same knowledge the
agent's own chat turns carry, minus what may not leave the agent.

A chat turn's system prompt carries the agent's identity files (SOUL.md plus
an active persona, IDENTITY.md, USER.md), its memory (the governed items as
MEMORY.md renders them, the knowledge-graph summary, the human-written notes)
and, when the agent has no memory search, its last days of notes. A voice
call's backend gets exactly those sources, built the same way: the governed
items go through the same renderer (``render_generated_block``), the KG
through the same summary, files through the same prompt-injection scan. What
differs is governance: only items a call may see (``GovernedMemory``), and a
paragraph that carries a withheld item's words is left out of every file.

The speaking model, which must answer within a breath, gets a short profile
from the same sources: who the agent is and who the user is.

Read-only and side-effect free. An unreadable governance index exports
nothing (fail closed). ``knownRevision`` lets a call refresh cheaply: when
nothing changed the reply carries only the revision.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from flowly.compaction.redaction import redact_secrets
from flowly.live_voice.context import manual_memory
from flowly.live_voice.memory_view import GovernedMemory, read_memory_file, revision_of
from flowly.live_voice.sessions import VoiceError

# UTF-8 bytes of section text a call's backend receives: generous next to a
# chat turn's memory, leaving room for tasks and recent conversation in the
# client's 48 KB initial-context frame (Turkish letters take two bytes).
SNAPSHOT_BUDGET = 30_000
# UTF-8 bytes of the speaking model's profile: an orientation, not the memory.
PROFILE_BUDGET = 2_000
RECENT_DAYS = 3
KG_ENTITIES = 20
TRUNCATION_NOTE = "[More is in the agent's memory; search it with flowly_recall.]"


@dataclass(frozen=True)
class Section:
    kind: str
    title: str
    text: str
    source: str

    def wire(self) -> dict[str, str]:
        return {'kind': self.kind, 'title': self.title, 'text': self.text, 'sourceRef': self.source}


def validate_snapshot(params: dict) -> dict:
    if set(params) - {'knownRevision', 'conversationId'}:
        raise VoiceError('INVALID_PARAMS', 'The snapshot accepts only knownRevision and conversationId; the runtime owns its scope.')
    known = params.get('knownRevision')
    if known is not None and (not isinstance(known, str) or not re.fullmatch(r'[0-9a-f]{24}', known)):
        raise VoiceError('INVALID_PARAMS', 'knownRevision must be a snapshot revision.')
    # The call this snapshot opens: a call bound to a chat (chat-wire-protocol
    # §7.6) takes that chat as its latest conversation. The binding is read
    # from the call's own ledger here, never taken from the client.
    conversation = params.get('conversationId')
    if conversation is not None and (not isinstance(conversation, str)
                                     or not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9.-]{0,127}', conversation)):
        raise VoiceError('INVALID_PARAMS', 'conversationId must be a voice conversation id.')
    return {'knownRevision': known, **({'conversationId': conversation} if conversation else {})}


def _bytes(text: str) -> int:
    return len(text.encode())


def _paragraphs(text: str) -> list[str]:
    return [chunk.strip() for chunk in re.split(r'\n\s*\n', text) if chunk.strip()]


class VoiceMemorySnapshot:
    def __init__(self, workspace: Path, *, state_db: Callable[[str], Path],
                 profile: Callable[[], tuple[str, str]], persona: Callable[[], str] = lambda: 'default',
                 search_enabled: Callable[[], bool] = lambda: False,
                 today: Callable[[], datetime] = lambda: datetime.now(),
                 sessions_dir: Callable[[], Path | None] = lambda: None):
        self.workspace = workspace.resolve()
        self.state_db = state_db
        self.profile = profile
        self.persona = persona
        self.search_enabled = search_enabled
        self.today = today
        self.sessions_dir = sessions_dir

    def snapshot(self, params: dict) -> dict:
        request = validate_snapshot(params)
        scope_profile, bot_id = self.profile()
        scope = {'profile': scope_profile, 'botId': bot_id}
        governed = GovernedMemory.load(self.state_db, datetime.now(timezone.utc).isoformat())
        if not governed.available:
            return {'scope': scope, 'contentRole': 'reference_data', 'revision': revision_of(['unavailable']),
                    'sections': [], 'profile': '', 'truncated': False, 'partial': True,
                    'sources': {'governance': {'status': 'unavailable'}}}

        sources: dict[str, dict] = {'governance': {'status': governed.status, 'revision': governed.revision}}
        sections: list[Section] = []

        def file_section(kind: str, title: str, relative: str, key: str | None = None) -> None:
            key = key or kind
            try:
                source = read_memory_file(self.workspace, relative)
            except (OSError, ValueError, UnicodeDecodeError):
                sources[key] = {'status': 'unavailable'}
                return
            if source is None:
                sources[key] = {'status': 'empty'}
                return
            raw, revision, _ = source
            text = (self._safe(raw, relative, governed) if kind != 'notes'
                    else self._safe(manual_memory(raw), relative, governed, stated=governed_notes))
            sources[key] = {'status': 'ok' if text else 'empty', 'revision': revision}
            if text:
                sections.append(Section(kind, title, text, f'memory://file/{relative}'))

        # A note memory_append wrote is also a governed item the Memory section
        # renders; the call states it there, once.
        from flowly.memory.summary import fold
        governed_notes = {fold(str(item.get('text') or '')) for item in governed.allowed
                          if item.get('ref_kind') == 'memory_md'}

        # The agent's identity, in the order its own prompt loads it.
        file_section('soul', 'Soul', 'SOUL.md')
        persona = self.persona()
        if persona and persona != 'default' and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', persona):
            file_section('persona', f'Active persona: {persona}', f'personas/{persona}.md')
        file_section('identity', 'Identity', 'IDENTITY.md')
        file_section('user', 'User', 'USER.md')

        # Governed memory, rendered as MEMORY.md renders it, from the items a
        # call may see (fresher than the file: no wait for the next render).
        memory = self._governed_block(governed, sources)
        if memory:
            sections.append(Section('memory', 'Memory', memory, 'memory://governance'))
        # Where the owner and the agent left off: a call continues it.
        sections.extend(self._conversations(governed, sources, request.get('conversationId')))
        file_section('notes', 'Notes', 'memory/MEMORY.md')

        # Without memory search the agent's prompt carries its recent notes.
        if not self.search_enabled():
            for offset in range(RECENT_DAYS):
                day = (self.today() - timedelta(days=offset)).strftime('%Y-%m-%d')
                file_section('recent', f'Notes from {day}', f'memory/{day}.md', key=f'recent:{day}')

        budgeted, truncated = self._budget(sections)
        revision = revision_of([section.wire() for section in budgeted])
        if request['knownRevision'] == revision:
            return {'scope': scope, 'contentRole': 'reference_data', 'revision': revision, 'unchanged': True}
        return {'scope': scope, 'contentRole': 'reference_data', 'revision': revision,
                'sections': [section.wire() for section in budgeted],
                'profile': self._profile(budgeted), 'truncated': truncated,
                'partial': any(source.get('status') == 'unavailable' for source in sources.values()),
                'sources': sources}

    def _conversations(self, governed: GovernedMemory, sources: dict,
                       conversation: str | None = None) -> list[Section]:
        """The call's conversations: its own chat first when it is bound (§7.6), then the latest other one.

        Both are ``recent`` sections (the kinds clients accept), told apart by
        title and source, and the same chat is never shown twice. A call of
        its own keeps the single "Latest …" section it always had.
        """
        from flowly.live_voice.recent_chat import bound_chat, chat_tail, latest_chat

        directory = self.sessions_dir()
        if directory is None:
            return []
        sections: list[Section] = []
        try:
            bound = bound_chat(directory, conversation)
            own = chat_tail(directory, bound) if bound else None
            latest = latest_chat(directory, exclude=bound)
        except Exception:  # noqa: BLE001 — memory never fails on a conversation read
            sources['conversation'] = {'status': 'unavailable'}
            return []
        if bound:
            text = self._safe(own.text, 'this chat', governed) if own else ''
            sources['chat'] = {'status': 'ok' if text else 'empty', 'revision': revision_of(text)}
            if text:
                title = f"This chat — the call is part of it{': ' + own.title if own.title else ''} ({own.updated_at:%Y-%m-%d %H:%M})"
                sections.append(Section('recent', title[:200], text, 'memory://conversation/this-chat'))
        if latest is None:
            sources['conversation'] = {'status': 'empty'}
            return sections
        text = self._safe(latest.text, 'latest conversation', governed)
        sources['conversation'] = {'status': 'ok' if text else 'empty', 'revision': revision_of(text)}
        if not text:
            return sections
        kind = 'call' if latest.is_call else 'conversation'
        label = f"Your last other {kind}" if bound else f"Latest {kind}"
        title = f"{label}{': ' + latest.title if latest.title else ''} ({latest.updated_at:%Y-%m-%d %H:%M})"
        sections.append(Section('recent', title[:200], text, 'memory://conversation/latest'))
        return sections

    def _safe(self, text: str, name: str, governed: GovernedMemory, *, stated: set[str] = frozenset()) -> str:
        """The paragraphs a call may see, through the agent's injection scan,
        less the notes another section already states (``stated``, folded)."""
        from flowly.cron.guard import scan_context_file
        from flowly.memory.summary import fold, note_body

        kept = [chunk for chunk in _paragraphs(text)
                if not governed.withholds(chunk) and fold(note_body(chunk)) not in stated]
        joined = redact_secrets('\n\n'.join(kept)).strip()
        if not joined:
            return ''
        blocked = scan_context_file(joined, name)
        return blocked or joined

    def _governed_block(self, governed: GovernedMemory, sources: dict) -> str:
        from flowly.memory.governance import GovernanceStore
        from flowly.memory.knowledge_graph import KnowledgeGraph
        from flowly.memory.summary import SENTINEL_END, SENTINEL_START, render_generated_block

        try:
            items = [GovernanceStore._row_to_item(row) for row in governed.allowed]
        except (KeyError, TypeError, ValueError):
            sources['governance'] = {'status': 'unavailable'}
            return ''
        kg_summary = ''
        path = self.state_db('knowledge_graph.sqlite3')
        try:
            if path.exists():
                kg_summary = KnowledgeGraph(str(path)).summary(
                    max_entities=KG_ENTITIES, exclude_triple_ids=governed.excluded_triples)
            sources['knowledge'] = {'status': 'ok' if kg_summary else 'empty', 'revision': revision_of(kg_summary)}
        except Exception:
            sources['knowledge'] = {'status': 'unavailable'}
        if not items and not kg_summary:
            return ''
        block = render_generated_block(items, kg_summary)
        # The markers and the edit warning are for people editing the file.
        lines = [line for line in block.splitlines()
                 if line not in (SENTINEL_START, SENTINEL_END) and not line.startswith('<!--')]
        text = '\n'.join(lines).strip()
        if governed.withholds(text):
            # Every memory line here was written from an item this call may
            # see. A withheld item's words inside one ("Koyu tema" retired,
            # "Koyu tema, akşamları" current) must not remove the whole
            # kind: only a line that is not one of those items goes.
            current = {f"- {item.text.strip()}".casefold() for item in items}
            text = '\n'.join(line for line in text.splitlines()
                             if line.strip().casefold() in current or not governed.withholds(line))
        return redact_secrets(text).strip()

    @staticmethod
    def _budget(sections: list[Section]) -> tuple[list[Section], bool]:
        """Keep sections in priority order within ``SNAPSHOT_BUDGET`` bytes,
        cutting only at a paragraph and saying so."""
        kept: list[Section] = []
        left = SNAPSHOT_BUDGET
        note = _bytes(TRUNCATION_NOTE) + 2
        truncated = False
        for section in sections:
            if left <= note:
                truncated = True
                break
            if _bytes(section.text) <= left:
                kept.append(section)
                left -= _bytes(section.text)
                continue
            truncated = True
            room = left - note
            taken: list[str] = []
            for chunk in _paragraphs(section.text):
                if _bytes(chunk) + 2 > room:
                    # A whole kind of memory is one paragraph: keep the lines
                    # of it that fit, not none of it.
                    lines: list[str] = []
                    for line in chunk.splitlines():
                        if _bytes(line) + 1 > room:
                            break
                        lines.append(line)
                        room -= _bytes(line) + 1
                    if any(line.startswith('- ') for line in lines):
                        taken.append('\n'.join(lines))
                    break
                taken.append(chunk)
                room -= _bytes(chunk) + 2
            if taken:
                text = '\n\n'.join(taken + [TRUNCATION_NOTE])
                kept.append(Section(section.kind, section.title, text, section.source))
                left -= _bytes(text)
            break
        return kept, truncated

    @staticmethod
    def _profile(sections: list[Section]) -> str:
        """Who the agent is and who the user is, for the speaking model."""
        by_kind = {section.kind: section.text for section in sections}
        parts: list[str] = []
        for kind, label, share in (('identity', 'Agent', 380), ('soul', 'Character', 380),
                                   ('user', 'User', 560), ('memory', 'Known about the user', 560)):
            text = by_kind.get(kind, '')
            if not text:
                continue
            excerpt = text if len(text) <= share else text[:share].rsplit('\n', 1)[0].rstrip() + ' …'
            parts.append(f'{label}:\n{excerpt}')
        latest = next((section.title for section in sections if section.kind == 'recent'
                       and section.title.startswith(('Latest conversation', 'Latest call'))), '')
        if latest:
            # The speaking model greets first: it should know where they left off.
            parts.insert(0, latest.replace('Latest conversation', 'Last talked about', 1)
                         .replace('Latest call', 'Last talked about in a call', 1))
        profile = '\n\n'.join(parts)
        while _bytes(profile) > PROFILE_BUDGET:
            if '\n' not in profile:
                return profile.encode()[:PROFILE_BUDGET].decode('utf-8', 'ignore')
            profile = profile.rsplit('\n', 1)[0]
        return profile
