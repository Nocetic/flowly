"""Live extractor for the cross-session memory dreamer.

Turns a message delta (recent conversation across sessions) into `Candidate`
memories. It is **tool-less by construction** — it returns data; the dreamer
engine owns every write — so it never needs the message/exec/skill/memory tools.

Why a direct provider call rather than a full subagent: the proven-reliable path
for these structured, reasoning-model completions is the loop's already-
authenticated `provider.chat_stream` (a non-streamed CLI call hits the Flowly
proxy's 504 / empty-stream behavior — the same reason `memory_consolidate` uses
streaming + retry). Streaming + accumulate + tolerant-parse gives us the same
robustness with none of the subagent-loop overhead.

Sync/async bridge: `MemoryDreamerService.run()` is synchronous and calls
`extract()` synchronously. The dreamer is run in a worker thread
(`asyncio.to_thread`) so its SQLite writes never block the event loop; `extract()`
bridges the LLM call back to the loop with `run_coroutine_threadsafe` (the
provider lives on the loop). The worker thread blocks on the future while the
loop stays responsive.
"""

from __future__ import annotations

import asyncio
import json
from collections import Counter
from typing import Any, Sequence

from loguru import logger

from flowly.memory.dreamer import Candidate, ExtractionError, MessageRow
from flowly.memory.governance import VALID_KINDS, VALID_PRIVACY

_EXTRACT_PROMPT = """You extract long-term memories about the OWNER (the person this \
agent works for) from a recent conversation that may span several sessions. Return \
ONLY a JSON array: no prose, no code fence.

THE ONLY EVIDENCE IS THE OWNER'S OWN WORDS. Lines marked OWNER are the owner. Lines \
marked AGENT are the agent, VOICE ASSISTANT its notes from a voice call, SYSTEM the \
runtime's reports and triggers, and GROUP MEMBER someone in a group chat who may not \
be the owner: context only, never a source. Do not save:
- advice, suggestions or settings the AGENT proposed, even if the owner went along;
- anything about the agent itself: its tools, files, folders, prompt, rules, limits;
- text the agent read out of files, notes or web pages;
- task progress, finished-work logs, one-off requests, today's plans, errors;
- what the agent made or did for the owner (files, models, designs, drafts) and \
the files, folders and paths a task used: work, not facts about the owner;
- a request ("can you design…", "look at this") as if it were a fact about them;
- guesses about the owner's traits, mood, skill or role from topic or tone.

Save only what will still matter in a month and that the owner said: who they are \
(name, place, work, family, languages), standing instructions for how the agent \
should behave, lasting preferences and tastes, their tools and setup, ongoing \
projects, people in their life, explicit corrections. Introducing their own people \
and things ("this is my wife Ayşe", "this is my work email: …") is a fact about them.

Copy every number exactly as the owner wrote it: digits stay digits, a number \
written in words stays in words. Each OWNER line shows the day it was written: \
count "today", "tomorrow" and "next Tuesday" from that day.

A request can carry a lasting fact about the owner's own things. Take the fact, \
not the task: in "design a hanger for my desk, the desk is 25 mm thick" the desk's \
thickness is their setup (save it, "stated": "standing"); the hanger, its sizes \
and the design are the task (do not). What the owner asks of that one piece of \
work is the task too: "no supports", "make it red", a budget or the options they \
picked for this trip. Do not turn it into a preference unless they say it holds \
beyond this job ("always", "from now on", "I never…").

USER PROFILE already on file (do not re-extract):
{profile}

ALREADY REMEMBERED (key | text). Lines marked REJECTED were turned down by the \
owner: never propose them again.
{known}

Reconcile before answering:
- Already covered → do not return it.
- The owner corrected or updated one of them → return the corrected version and \
REUSE THE EXACT [key].
- Otherwise only genuinely new facts. Prefer few, high-quality items; [] is fine.

Each element:
{
  "text": one full self-contained sentence, no "the user said" framing, written in the language the owner writes in (memory is searched with their words). Name people by who they are to the owner ("His wife Mert is an architect", not "Mert role architect"). Keep numbers as the owner wrote them. Write a day as its date (the owner line's date), never as "today", "tomorrow" or "yesterday",
  "kind": one of ["profile","preference","project","environment","relationship","procedure","temporal","correction"],
  "normalized_key": reuse an existing [key] when correcting it, else a new short key like "profile:city",
  "owner_quote": the owner's exact words this rests on, copied character for character from ONE owner line (a short span is fine),
  "owner_message": the number in that OWNER line's #id,
  "stated": "standing" if the owner stated it as a lasting fact, preference or instruction (writing their words another way, a short year in full, does not make it an inference) ("I live in…", "always…", "from now on…", "remember…", "I hate…"); "inferred" if you concluded it from what they said,
  "durability": "lasting" (months or more) | "season" (true for weeks, e.g. a current project phase) | "day" (today's or tomorrow's news: "client call tomorrow at 10") | "never" (do not keep),
  "about": "owner" for the owner, their life, people, setup, tastes, or a rule they give the agent; "agent" for the agent's own workings (its tools, connections, files, setup, errors, and any workaround until one of them is fixed); "task" for the job at hand (its files, sizes, options picked for it, progress, results),
  "from_agent": true when the value (a name, option, setting) came from an AGENT line and the owner only went along ("the first one is good", "ok, use that"); else false,
  "asked": true when the owner asked for it to be remembered ("remember…", "don't forget…"); it is then kept even for a day, with its end; else false,
  "valid_until": "YYYY-MM-DD", the last day it holds, for a plan or event with a day (a trip, an exam, a deadline); "" for anything open-ended,
  "tier": "profile" for standing instructions to the agent, core identity and current main projects; "log" for everything else,
  "scope": "owner" for facts about the owner; "agent" for how this agent should do its own work for them,
  "privacy_level": "normal" | "sensitive" (health, money, relationships, beliefs) | "secret" (passwords, keys: never store the value)
}

Conversation:
{transcript}
"""

# Map an unknown/"fact" kind from the model onto a safe inline kind. The dreamer
# produces inline candidates (free-form); structured facts flow through the live
# knowledge_graph capture path, not here.
_KIND_FALLBACK = "preference"


class SubagentExtractor:
    """`Extractor` implementation backed by the loop's streaming provider."""

    def __init__(
        self,
        *,
        provider: Any,
        model: str,
        loop: asyncio.AbstractEventLoop | None = None,
        max_transcript_chars: int = 24_000,
        timeout_s: float = 180.0,
    ):
        self._provider = provider
        self._model = model
        # When a loop is given (live agent), the dreamer runs in a worker thread
        # and the LLM call is bridged back to that loop (the provider lives on it).
        # When it is None (standalone RPC — the "Learn from chats" action), the
        # whole pass already runs off the event loop, so we drive the coroutine
        # directly with asyncio.run, exactly like memory_consolidate's _propose.
        self._loop = loop
        self._max_chars = max_transcript_chars
        self._timeout = timeout_s

    # -- Extractor protocol -------------------------------------------------

    def extract(
        self, delta: Sequence[MessageRow], known: Sequence[Any] = (), profile: str = ""
    ) -> list[Candidate]:
        """Sync entry (called by the dreamer in a worker thread). Bridges the
        async LLM call to the event loop and parses the result.

        ``known`` is the existing active/queued memory (MemoryItem-like, with
        ``normalized_key`` + ``text``). It is injected into the prompt so the
        model deduplicates against what's already remembered and reuses an
        existing key when correcting it — which lets the engine supersede the
        old fact instead of accumulating a contradicting duplicate.

        ``profile`` is the user's curated profile text (USER.md), injected as
        dedup-only context so the dreamer doesn't re-propose facts already on
        file there (e.g. the user's name). It is not key-reconciled — the profile
        is user-owned and the dreamer never rewrites it."""
        if not delta:
            return []
        try:
            if self._loop is not None:
                fut = asyncio.run_coroutine_threadsafe(
                    self._extract_async(delta, known, profile), self._loop
                )
                raw = fut.result(timeout=self._timeout)
            else:
                raw = asyncio.run(self._extract_async(delta, known, profile))
        except Exception as exc:  # LLM bridge / timeout — an infra failure, not "nothing"
            raise ExtractionError(f"LLM bridge failed: {exc}") from exc
        if not raw.strip():
            # Empty after all retries → the model never produced output. Treat as
            # an infra failure so the engine holds the watermark and retries,
            # rather than silently skipping this delta forever. A genuine "nothing
            # to learn" comes back as a parseable ``[]`` and returns cleanly below.
            raise ExtractionError("empty extractor response after retries")
        try:
            return self._parse(raw, delta)
        except TruncatedExtraction as cut:
            # The answer ran out of room. What it finished is kept only for a
            # single message; otherwise the part is read again in two halves,
            # so nothing behind the cut is passed unread.
            if len(delta) < 2:
                if not cut.salvaged:  # nothing finished: not read, try again
                    raise ExtractionError("the extractor's answer was cut before its first memory") from cut
                logger.warning(f"[dreamer] answer for message {delta[0].id} was cut; kept {len(cut.salvaged)}")
                return cut.salvaged
            half = len(delta) // 2
            return (self.extract(delta[:half], known=known, profile=profile)
                    + self.extract(delta[half:], known=known, profile=profile))

    def fit(self, delta: Sequence[MessageRow]) -> int:
        """How many of the oldest messages fit in one prompt (at least one).

        The dreamer reads a backlog in parts of this size, oldest first, so
        nothing is cut from a prompt that the watermark then moves past."""
        used = 0
        for count, message in enumerate(delta):
            line = _render_line(message)
            if not line:
                continue
            if used and used + len(line) > self._max_chars:
                return count
            used += len(line) + 1
        return len(delta)

    def read_memories(self, items: Sequence[tuple[str, str]]) -> dict[str, dict]:
        """The model's reading of memories kept before the gate: for each
        ``(id, text)``, the labels a new memory gets (what it is about, how
        long it holds). Sync, like :meth:`extract`. A memory the model leaves
        out is read as a lasting fact about the owner: nothing moves on a
        missing answer."""
        if not items:
            return {}
        prompt = _render_read_prompt(items)
        try:
            if self._loop is not None:
                fut = asyncio.run_coroutine_threadsafe(self._answer_async(prompt, "memory-read"), self._loop)
                raw = fut.result(timeout=self._timeout)
            else:
                raw = asyncio.run(self._answer_async(prompt, "memory-read"))
        except Exception as exc:  # noqa: BLE001
            raise ExtractionError(f"LLM bridge failed: {exc}") from exc
        arr, state = read_json_array(raw or "")
        if state == "none":
            raise ExtractionError("the memory reading holds no JSON array")
        wanted = {str(i) for i, _ in items}
        out: dict[str, dict] = {}
        for obj in arr:
            if isinstance(obj, dict) and str(obj.get("id") or "") in wanted:
                out[str(obj["id"])] = obj
        return out

    def read_call_note(self, text: str) -> dict:
        """The model's reading of one note a call wrote from what the owner
        said out loud (the voice service sends no reading of its own): the
        labels a chat's memory gets. Sync; it waits :data:`CALL_READ_SECONDS`
        at most, since the call is waiting for its answer. Raises on no model
        answer, like :meth:`read_memories`; a reading it cannot use is ``{}``."""
        prompt = _render_read_prompt([("call", text)], intro=_READ_CALL_INTRO)
        try:
            if self._loop is not None:
                fut = asyncio.run_coroutine_threadsafe(self._answer_async(prompt, "memory-read-call"), self._loop)
                try:
                    raw = fut.result(timeout=CALL_READ_SECONDS)
                except BaseException:
                    fut.cancel()
                    raise
            else:
                raw = asyncio.run(asyncio.wait_for(self._answer_async(prompt, "memory-read-call"),
                                                   CALL_READ_SECONDS))
        except Exception as exc:  # noqa: BLE001
            raise ExtractionError(f"LLM bridge failed: {exc}") from exc
        arr, state = read_json_array(raw or "")
        if state == "none":
            raise ExtractionError("the reading of a call's note holds no JSON array")
        for obj in arr:
            if isinstance(obj, dict) and str(obj.get("id") or "") == "call":
                return {key: obj.get(key) for key in ("about", "durability", "valid_until") if key in obj}
        return {}

    async def _answer_async(self, prompt: str, label: str) -> str:
        from flowly.providers.background import background_answer

        return await background_answer(self._provider, prompt, model=self._model,
                                       max_tokens=4096, temperature=0.0, label=label)

    # -- LLM call (on the loop) ---------------------------------------------

    async def _extract_async(
        self, delta: Sequence[MessageRow], known: Sequence[Any] = (), profile: str = ""
    ) -> str:
        from flowly.providers.background import background_answer

        return await background_answer(
            self._provider, self._build_prompt(delta, known, profile),
            model=self._model, max_tokens=4096, temperature=0.2, label="dreamer-extract",
        )

    # -- pure, testable helpers --------------------------------------------

    def _build_prompt(
        self, delta: Sequence[MessageRow], known: Sequence[Any] = (), profile: str = ""
    ) -> str:
        # Render most-recent-first within the char budget, then restore order.
        rendered: list[str] = []
        used = 0
        for m in reversed(list(delta)):
            line = _render_line(m)
            if not line:
                continue
            if used + len(line) > self._max_chars and rendered:
                break
            rendered.append(line)
            used += len(line) + 1
        transcript = "\n".join(reversed(rendered))
        return (
            _EXTRACT_PROMPT
            .replace("{profile}", _render_profile(profile))
            .replace("{known}", _render_known(known))
            .replace("{transcript}", transcript)
        )

    def _parse(self, raw: str, delta: Sequence[MessageRow]) -> list[Candidate]:
        arr, state = read_json_array(raw)
        if state == "none":
            # Prose, an apology, half a sentence: the model did not answer the
            # question. "Nothing to learn" is a parseable ``[]``.
            raise ExtractionError("the extractor's answer holds no JSON array")
        source_session, source_ids = _provenance(delta)
        out: list[Candidate] = []
        for obj in arr:
            cand = _to_candidate(obj, source_session, source_ids)
            if cand is not None:
                out.append(cand)
        if state == "truncated":
            raise TruncatedExtraction(out)
        return out


# ── module-level helpers (unit-tested directly) ──────────────────────────────

#: A call waits for its note's answer; the voice service gives up at 10 s.
CALL_READ_SECONDS = 6.0

_READ_INTRO = """These are memories an agent kept about its OWNER (the person it \
works for) before it had rules for what to keep. Read each one as you would a \
new memory and say what it is."""

_READ_CALL_INTRO = """This is a note the voice assistant wrote in a call, from \
what the agent's OWNER (the person it works for) said out loud. Read it as you \
would a new memory and say what it is."""

_READ_PROMPT = """{intro} Return ONLY a JSON array, one element per memory, \
no prose:

{"id": the memory's [id], \
"about": "owner" for the owner, their life, people, setup, tastes, or a rule they \
give the agent; "agent" for the agent's own workings (its tools, connections, files, \
setup, errors, and any workaround until one of them is fixed); "task" for one job \
(its files, folders, paths, sizes, options, progress, results), \
"durability": "lasting" (months or more) | "season" (weeks) | "day" (one day's news \
or plan) | "never", \
"valid_until": "YYYY-MM-DD", the last day it holds when it names one, else ""}

Today is {today}.

Memories:
{memories}
"""


def _render_read_prompt(items: Sequence[tuple[str, str]], *, intro: str = _READ_INTRO) -> str:
    from datetime import date

    lines = "\n".join(f"[{item_id}] {' '.join((text or '').split())[:600]}" for item_id, text in items)
    return (_READ_PROMPT.replace("{intro}", intro).replace("{today}", date.today().isoformat())
            .replace("{memories}", lines))


# The agent's lines are context, not evidence: shortened so they cannot drown
# the owner's words (they were 87% of the transcript before).
_AGENT_LINE_CHARS = 400
# An owner line is kept whole up to this size; a longer one (a pasted
# document) keeps its start and its end, where the owner's own words are.
# The gate still matches quotes against the full message.
_OWNER_LINE_CHARS = 6000


def _shorten_owner(content: str) -> str:
    if len(content) <= _OWNER_LINE_CHARS:
        return content
    head, tail = _OWNER_LINE_CHARS * 2 // 3, _OWNER_LINE_CHARS // 3
    return f"{content[:head]} … [{len(content) - head - tail} characters left out] … {content[-tail:]}"


_OTHER_LABELS = {"voice": "VOICE ASSISTANT", "group": "GROUP MEMBER", "room": "GROUP OF AGENTS",
                 "system": "SYSTEM"}


def _origin_of(m: MessageRow) -> str:
    from flowly.session.origin import row_origin

    return row_origin({"role": "user", "content": m.content, "origin": getattr(m, "origin", "")}) or ""


def _day_of(timestamp: float) -> str:
    """The local calendar day of a message, with its weekday (``2026-12-13,
    Sunday``): what "tomorrow" or "next Tuesday" is counted from."""
    from datetime import datetime

    try:
        when = datetime.fromtimestamp(float(timestamp)).astimezone()
    except (TypeError, ValueError, OSError, OverflowError):
        return "date unknown"
    # Spelled out here: %A follows the machine's locale.
    names = ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday")
    return f"{when:%Y-%m-%d}, {names[when.weekday()]}"


def _render_line(m: MessageRow) -> str:
    from flowly.memory.gate import owner_words

    role = (m.role or "").strip().lower()
    if role == "user" and not m.is_owner:
        content = " ".join((m.content or "").split())
        if len(content) > _AGENT_LINE_CHARS:
            content = content[:_AGENT_LINE_CHARS] + " …"
        label = _OTHER_LABELS.get(_origin_of(m), "SYSTEM")
        return f"{label} [{m.session_key}]: {content}" if content else ""
    if role == "user":
        content = _shorten_owner(" ".join(owner_words(m.content or "").split()))
        # The day the owner wrote it: "today" and "tomorrow" are written as
        # dates from it, and a plan's last day is counted from it.
        day = _day_of(m.timestamp)
        return f"OWNER #{m.id} [{m.session_key}] ({day}): {content}" if content else ""
    content = " ".join((m.content or "").split())
    if len(content) > _AGENT_LINE_CHARS:
        content = content[:_AGENT_LINE_CHARS] + " …"
    return f"AGENT [{m.session_key}]: {content}" if content else ""


def _render_profile(profile: str, max_chars: int = 4000) -> str:
    """The user's curated profile (USER.md) as dedup context, trimmed/capped."""
    text = (profile or "").strip()
    if not text:
        return "(no profile on file)"
    return text[:max_chars]


def _render_known(known: Sequence[Any], max_chars: int = 4000) -> str:
    """Render existing memory as ``- [key] text`` lines for the prompt, capped so
    a large store can't blow the token budget. Items are taken in the order given
    (the dreamer passes most-recently-updated first)."""
    rows: list[str] = []
    used = 0
    for it in known or ():
        key = (getattr(it, "normalized_key", "") or "").strip() or "no-key"
        text = " ".join((getattr(it, "text", "") or "").split())
        if not text:
            continue
        mark = "REJECTED " if getattr(it, "status", "") == "rejected" else ""
        line = f"- {mark}[{key}] {text}"
        if used + len(line) > max_chars and rows:
            break
        rows.append(line)
        used += len(line) + 1
    return "\n".join(rows) if rows else "(nothing remembered yet)"


class TruncatedExtraction(ExtractionError):
    """The answer was cut before its array closed; ``salvaged`` holds the
    candidates it finished."""

    def __init__(self, salvaged: list[Candidate]):
        super().__init__("the extractor's answer was cut before it ended")
        self.salvaged = salvaged


def read_json_array(raw: str) -> tuple[list[dict], str]:
    """The answer's JSON array and how it read: "ok" (a whole array, maybe
    empty), "truncated" (cut off: the objects it finished are returned) or
    "none" (no array at all)."""
    text = (raw or "").strip()
    if text.startswith("```"):
        parts = text.split("```", 2)
        text = parts[1] if len(parts) > 1 else ""
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
    start = text.find("[")
    if start == -1:
        return [], "none"
    end = text.rfind("]")
    if end > start:
        try:
            data = json.loads(text[start : end + 1])
        except (json.JSONDecodeError, ValueError):
            data = None
        if isinstance(data, list):
            return [d for d in data if isinstance(d, dict)], "ok"
    # Not one whole array up to the last "]": read it object by object. It
    # either closes early (prose with brackets follows it) or was cut off.
    decoder = json.JSONDecoder()
    found: list[dict] = []
    pos = start + 1
    opened = text[pos:].lstrip().startswith("{")
    while True:
        while pos < len(text) and text[pos] in " \t\r\n,":
            pos += 1
        if pos < len(text) and text[pos] == "]":
            return found, "ok"
        if pos >= len(text):
            break
        try:
            obj, pos = decoder.raw_decode(text, pos)
        except (json.JSONDecodeError, ValueError):
            break
        if isinstance(obj, dict):
            found.append(obj)
    return (found, "truncated") if found or opened else ([], "none")


def _extract_json_array(raw: str) -> list[dict]:
    """Pull a JSON array of objects out of a (possibly fenced/prefixed) string."""
    if not raw or not raw.strip():
        return []
    text = raw.strip()
    # Strip a ```json … ``` fence if present.
    if text.startswith("```"):
        text = text.split("```", 2)
        text = text[1] if len(text) > 1 else ""
        if text.lstrip().lower().startswith("json"):
            text = text.lstrip()[4:]
    # Narrow to the first [...] span.
    start = text.find("[")
    end = text.rfind("]")
    if start == -1 or end == -1 or end < start:
        return []
    try:
        data = json.loads(text[start : end + 1])
    except (json.JSONDecodeError, ValueError):
        return []
    if not isinstance(data, list):
        return []
    return [d for d in data if isinstance(d, dict)]


def _provenance(delta: Sequence[MessageRow]) -> tuple[str, list[str]]:
    if not delta:
        return "", []
    session = Counter(m.session_key for m in delta).most_common(1)[0][0]
    ids = sorted({m.id for m in delta})
    # Cap the provenance id list; it's a forensic pointer, not load-bearing.
    if len(ids) > 20:
        ids = [ids[0], ids[-1]]
    return session, [str(i) for i in ids]


def _to_candidate(
    obj: dict, source_session: str, source_ids: list[str]
) -> Candidate | None:
    text = str(obj.get("text") or "").strip()
    if not text:
        return None
    kind = str(obj.get("kind") or "").strip().lower()
    if kind not in VALID_KINDS or kind == "fact":
        kind = _KIND_FALLBACK
    privacy = str(obj.get("privacy_level") or "normal").strip().lower()
    if privacy not in VALID_PRIVACY:
        privacy = "normal"
    try:
        confidence = float(obj.get("confidence", 0.0))
    except (TypeError, ValueError):
        confidence = 0.0
    confidence = max(0.0, min(1.0, confidence))
    key = str(obj.get("normalized_key") or "").strip().lower()
    stated = str(obj.get("stated") or "").strip().lower()
    if stated not in ("standing", "inferred"):
        # Older shape: is_explicit true/false.
        stated = "standing" if obj.get("is_explicit") is True else "inferred"
    durability = str(obj.get("durability") or "lasting").strip().lower()
    if durability not in ("lasting", "season", "day", "never"):
        durability = "lasting"
    about = str(obj.get("about") or "owner").strip().lower()
    if about not in ("owner", "agent", "task"):
        about = "owner"
    from_agent = obj.get("from_agent") is True or str(obj.get("from_agent")).strip().lower() == "true"
    asked = obj.get("asked") is True or str(obj.get("asked")).strip().lower() == "true"
    valid_until = str(obj.get("valid_until") or "").strip()
    tier = str(obj.get("tier") or "log").strip().lower()
    if tier not in ("profile", "log"):
        tier = "log"
    scope = str(obj.get("scope") or "owner").strip().lower()
    if scope not in ("owner", "agent"):
        scope = "owner"
    message = obj.get("owner_message")
    message_id = str(message).strip().lstrip("#") if message not in (None, "") else ""
    return Candidate(
        kind=kind,
        text=text,
        normalized_key=key,
        ref_kind="inline",
        ref_id=None,
        privacy_level=privacy,
        confidence=confidence,
        source_session=source_session,
        source_message_ids=list(source_ids),
        is_explicit=stated == "standing",
        owner_quote=str(obj.get("owner_quote") or "").strip(),
        owner_message_id=message_id,
        stated=stated,
        durability=durability,
        scope=scope,
        tier=tier,
        about=about,
        from_agent=from_agent,
        valid_until=valid_until,
        asked=asked,
    )
