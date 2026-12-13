"""Layered recall: what memory a turn carries once memory outgrows the prompt.

Layers, each a floor for the next:

* **L0 all.** While the prompt-stated memory fits ``all_under_chars`` every
  turn carries all of it, as before. Nothing below runs.
* **L1 profile.** The owner's standing instructions, identity and current
  projects (``tier='profile'``) are in every turn, within a budget.
* **L2 search.** A model-free lexical match of the owner's message (and the
  last turns) against every active item, Turkish suffixes folded. It cannot
  fail: no network, no model.
* **L3 model.** The memory model may re-pick from a one-line index. It runs
  under a hard timeout (skipped for calls and one-word replies); a timeout, an error, bad JSON or an id that is not in
  the index falls back to L2 without a trace in the conversation.
* **L4 the agent.** ``memory_search`` / ``session_search`` find the rest.

Selective recall (L1-L3) is off unless configured: it is turned on only
after ``scripts/memory_recall_probe.py`` shows L2 alone finds what a turn
needs. Every turn logs which layer supplied what.
"""

from __future__ import annotations

import asyncio
import json
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Optional, Sequence

from loguru import logger

from flowly.memory.gate import fold  # noqa: F401 (re-exported for callers)
from flowly.memory.match import keys, same_word, subjects, terms, things


@dataclass(frozen=True)
class RecallItem:
    id: str
    text: str
    kind: str
    tier: str
    durability: str
    updated_at: str
    ref_kind: str = "inline"


@dataclass
class Recall:
    profile: list[RecallItem]
    recalled: list[RecallItem]
    layer: str            # "all" | "search" | "model"
    took_ms: int = 0


# -- loading ----------------------------------------------------------------


def load_active_items(db_path: Path) -> Optional[list[RecallItem]]:
    """Every active, unexpired, non-secret item, read-only. None when the
    store cannot be read (the caller then keeps carrying all of MEMORY.md)."""
    if not db_path.exists():
        return []
    try:
        conn = sqlite3.connect(f"{db_path.as_uri()}?mode=ro", uri=True, timeout=0.25)
        conn.row_factory = sqlite3.Row
        try:
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(memory_items)")}
            tier = "tier" if "tier" in cols else "'log'"
            durability = "durability" if "durability" in cols else "'lasting'"
            rows = conn.execute(
                f"SELECT id, text, kind, {tier} AS tier, {durability} AS durability, "
                "updated_at, valid_to, ref_kind, privacy_level FROM memory_items "
                "WHERE status = 'active' LIMIT 5000"
            ).fetchall()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning(f"[memory-recall] store unreadable: {type(exc).__name__}")
        return None
    now = datetime.now(timezone.utc).isoformat()
    out = []
    for r in rows:
        if r["privacy_level"] == "secret":
            continue
        if r["valid_to"] and str(r["valid_to"]) < now:
            continue
        out.append(RecallItem(
            id=r["id"], text=" ".join(str(r["text"] or "").split()), kind=r["kind"],
            tier=r["tier"] or "log", durability=r["durability"] or "lasting",
            updated_at=r["updated_at"] or "", ref_kind=r["ref_kind"] or "inline",
        ))
    return out


# -- L1 ---------------------------------------------------------------------

_profile_overflow = 0


def profile_items(items: Sequence[RecallItem], budget_chars: int) -> list[RecallItem]:
    """The always-loaded layer: profile-tier items, newest first, within the
    budget. Items over the budget are left to L2 (they are still found)."""
    chosen, used, left = [], 0, 0
    for item in sorted((i for i in items if i.tier == "profile"),
                       key=lambda i: i.updated_at, reverse=True):
        cost = len(item.text) + 3
        if used + cost > budget_chars:
            left += 1
            continue
        chosen.append(item)
        used += cost
    global _profile_overflow
    if left and left != _profile_overflow:  # said once per change, not per turn
        logger.warning(
            f"[memory-recall] the profile is over its {budget_chars}-char budget: "
            f"{left} item(s) are found by search only"
        )
    _profile_overflow = left
    return chosen


# -- L2 ---------------------------------------------------------------------

_SAME_THING = 0.8   # a synonym or the other language's word
_SAME_SUBJECT = 0.4  # only the same everyday subject
_TURN_BEFORE = 0.5   # a word from the turns before this message


def _words(text: str) -> set[str]:
    return terms(text)


def content_words(text: str) -> set[str]:
    """The words of a message that can say what it is about."""
    return terms(text)


def search(items: Sequence[RecallItem], query: str, *, k: int,
           exclude: Iterable[str] = (), recent: Iterable[str] = ()) -> list[RecallItem]:
    """Rank items by the query words they hold: as the same word in any
    suffixed form, as another word for the same thing (a synonym, the other
    language), or as the same everyday subject, in that order of strength,
    each weighted by how rare it is across memory. ``recent`` is what was
    said just before: a follow-up ("peki kalınlığı neydi?") names nothing,
    so those words count too, at half weight. No model, no network: this
    cannot fail."""
    skip = set(exclude)
    pool = [i for i in items if i.id not in skip]
    now = terms(query)
    before: set[str] = set()
    for earlier in recent or ():
        before |= terms(earlier or "")
    before -= now
    if not pool or not (now or before):
        return []
    docs = [(item, terms(item.text)) for item in pool]
    by_key: dict[str, set[int]] = {}
    by_root: dict[str, list[tuple[int, str]]] = {}
    by_thing: dict[int, set[int]] = {}
    by_subject: dict[int, set[int]] = {}
    for idx, (_, words) in enumerate(docs):
        for w in words:
            for key in keys(w):
                by_key.setdefault(key, set()).add(idx)
            if not w[0].isdigit():
                by_root.setdefault(w[:4], []).append((idx, w))
            for thing in things(w):
                by_thing.setdefault(thing, set()).add(idx)
            for subject in subjects(w):
                by_subject.setdefault(subject, set()).add(idx)
    n = len(docs)
    scores: dict[int, float] = {}

    def add(holders: set[int], weight: float) -> None:
        if holders:
            rarity = math.log(1 + n / len(holders)) * weight
            for idx in holders:
                scores[idx] = scores.get(idx, 0.0) + rarity

    for turn_weight, words in ((1.0, now), (_TURN_BEFORE, before)):
        for q in words:
            same: set[int] = set()
            for key in keys(q):
                same |= by_key.get(key, set())
            if not q[0].isdigit():
                for idx, w in by_root.get(q[:4], ()):
                    if idx not in same and same_word(q, w):
                        same.add(idx)
            thing: set[int] = set()
            for group in things(q):
                thing |= by_thing.get(group, set())
            subject: set[int] = set()
            for group in subjects(q):
                subject |= by_subject.get(group, set())
            add(same, turn_weight)
            add(thing - same, turn_weight * _SAME_THING)
            add(subject - same - thing, turn_weight * _SAME_SUBJECT)
    ranked = []
    for idx, score in scores.items():
        item, words = docs[idx]
        # A short item matching two words beats a long one matching two.
        ranked.append((score / math.sqrt(max(len(words), 4) / 4), item.updated_at, item))
    ranked.sort(key=lambda s: (s[0], s[1]), reverse=True)
    return [item for _, _, item in ranked[:k]]


def related(items: Sequence[RecallItem], text: str, *, k: int = 3,
            exclude: Iterable[str] = (), exact_forms: bool = False) -> list[RecallItem]:
    """Memories that speak of the same thing as ``text``: at least half of
    the shorter one's content words appear in the other (in any suffixed
    form). For "is this a correction of something I remember?" and "which
    memory did the owner mean?": a wide net, the caller decides.

    ``exact_forms``: only a real form of the same word counts ("kahve" and
    "kahveyi"), not two words that merely start alike ("kahve" and
    "kahvaltı"). For the caller that changes memory on the answer."""
    from flowly.memory.match import keys

    def agree(a: str, b: str) -> bool:
        if exact_forms:
            return a == b or not keys(a).isdisjoint(keys(b))
        return same_word(a, b)

    wanted = _words(text)
    if not wanted:
        return []
    skip = set(exclude)
    out = []
    for item in search(items, text, k=max(k * 4, 12), exclude=skip):
        words = _words(item.text)
        shared = sum(1 for w in wanted if any(agree(w, x) for x in words))
        if shared and shared * 2 >= min(len(wanted), len(words)):
            out.append(item)
        if len(out) >= k:
            break
    return out


# -- L3 ---------------------------------------------------------------------

_PICK_PROMPT = """You choose which of the owner's memories will help answer their \
next message. Reply with ONLY a JSON array of up to {k} id strings copied from \
the index, most useful first, like ["m_1a2b", "m_3c4d"]; [] if none fit. A \
memory may be in another language than the message. Pick a memory only if it \
clearly bears on this message.

Recent conversation (newest last):
{context}

Memory index (id | memory):
{index}
"""

_INDEX_LINE_CHARS = 90
_INDEX_MAX_ITEMS = 220


async def pick_with_model(provider: Any, model: str, items: Sequence[RecallItem],
                          query: str, context: str = "", *, k: int,
                          timeout_s: float) -> Optional[list[RecallItem]]:
    """The memory model's pick, or None (timeout, error, unusable answer)."""
    if not items:
        return []
    by_id = {i.id: i for i in items[:_INDEX_MAX_ITEMS]}
    index = "\n".join(f"{i.id} | {i.text[:_INDEX_LINE_CHARS]}" for i in by_id.values())
    prompt = (_PICK_PROMPT.replace("{k}", str(k))
              .replace("{context}", (context + "\n" + query).strip()[-3000:])
              .replace("{index}", index))
    from flowly.providers.background import background_answer

    try:
        raw = await asyncio.wait_for(
            background_answer(provider, prompt, model=model, max_tokens=300,
                              temperature=0.0, label="memory-recall", attempts=1),
            timeout=timeout_s,
        )
    except asyncio.TimeoutError:
        logger.info("[memory-recall] model pick timed out; search result stands")
        return None
    except Exception as exc:  # noqa: BLE001
        logger.info(f"[memory-recall] model pick failed ({type(exc).__name__}); search result stands")
        return None
    ids = _parse_ids(raw)
    if ids is None or any(i not in by_id for i in ids):
        # An id it made up means it did not read the index: trust none of it.
        logger.info("[memory-recall] model pick unusable; search result stands")
        return None
    seen: list[RecallItem] = []
    for i in ids:
        if by_id[i] not in seen:
            seen.append(by_id[i])
    return seen[:k]


def _parse_ids(raw: str) -> Optional[list[str]]:
    text = (raw or "").strip()
    start, end = text.find("["), text.rfind("]")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(value, list):
        return None
    ids = []
    for v in value:
        # Some models wrap each id: [{"id": "m_1"}].
        if isinstance(v, dict) and isinstance(v.get("id"), str):
            v = v["id"]
        if not isinstance(v, str):
            return None
        ids.append(v.strip())
    return ids


# -- the turn ---------------------------------------------------------------


def recall_for_turn(items: Sequence[RecallItem], query: str, *, profile_chars: int,
                    k: int, exclude: Iterable[str] = (), recent: Iterable[str] = ()) -> Recall:
    """L1 + L2: deterministic, instant, never fails."""
    started = time.monotonic()
    profile = profile_items(items, profile_chars)
    taken = {i.id for i in profile} | set(exclude)
    recalled = search(items, query, k=k, exclude=taken, recent=recent)
    return Recall(profile, recalled, "search", int((time.monotonic() - started) * 1000))


def render(items: Sequence[RecallItem]) -> str:
    return "\n".join(f"- {i.text}" for i in items)


def recalled_block(recall: Recall) -> str:
    if not recall.recalled:
        return ""
    return (
        "# Recalled memory\n\n"
        "Memories that may bear on this message (more with `memory_search`):\n"
        + render(recall.recalled)
    )
