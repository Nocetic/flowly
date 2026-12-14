"""Old memories the admission gate would not let in today.

Memories written before the gate (file paths from one task, the agent's notes
about itself, one day's news, near copies) stay active and reach every prompt.
The learning pass's model reads each of them once, as it reads a new line
(``read``: what it is about, how long it holds), in whatever language it was
written; ``judge`` adds what needs no language (a near copy, a date that has
passed) and changes nothing. ``queue_cleanup_once`` acts on the clear cases
once per store: they leave the prompt and wait in the review list under their
own heading, where the owner keeps or clears them. Nothing is deleted: "keep"
brings a memory back, "clear" makes it stale, and an unanswered one simply
stays out of the prompt.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from loguru import logger

from flowly.memory.gate import REJECTION_SIMILARITY, same_claim, similarity
from flowly.memory.match import same_word, terms
from flowly.memory.governance import (
    ACTOR_SYSTEM,
    GovernanceError,
    ACTOR_USER,
    STATUS_ACTIVE,
    STATUS_NEEDS_REVIEW,
    STATUS_STALE,
)

REMOVE = "remove"
CHECK = "check"
KEEP = "keep"

REASONS = {
    "about_the_agent": (REMOVE, "describes the agent, not the owner"),
    "work_detail": (REMOVE, "belongs to one task (its files, sizes, results)"),
    "one_day": (REMOVE, "rests on one day"),
    "duplicate": (REMOVE, "a near copy of a newer memory"),
    "no_owner_words": (CHECK, "no line of the owner in its conversation says it"),
    "season": (CHECK, "rests on this week or month"),
    "expired": (CHECK, "its time has passed"),
    "dated_note": (CHECK, "a dated note of one day's work, not something lasting"),
}

# "2026-12-08: Hakan did X" — a diary line the agent wrote down, not a fact.
_DATED_NOTE = re.compile(r"^\s*\d{4}-\d{2}-\d{2}\b")

#: memory_meta key: the one-time cleanup ran on this store (value: how many)
CLEANUP_FLAG = "cleanup_review_queued"
#: memory_meta key: the version of the gate's rules the last pass judged with.
CLEANUP_RULES_FLAG = "cleanup_rules_version"
#: Raise when the gate learns to keep out a kind of memory it let in before:
#: every store gets one more pass with the new rules.
#: 2 (2026-12-13): a setup that is broken today ("Gmail access is broken").
#: 3 (2026-12-14): the learning pass's model reads every older memory once;
#:    no rule in the code knows a language any more.
CLEANUP_RULES = 3
#: How many memories the model reads in one call.
READ_BATCH = 40
#: audit reason of a memory the cleanup sent to review: "cleanup: reason,reason"
CLEANUP_REASON = "cleanup:"


def _shares_a_word(line: str, text: str) -> bool:
    words = terms(text)
    return any(same_word(a, b) for a in terms(line) for b in words)


def judge(items: list[dict], lines: dict[str, list[str]], now_iso: str) -> list[dict]:
    """One finding list per memory, newest memories first (a copy defers to
    the newer one). ``lines`` holds the owner's own lines by session; a
    session missing from it is not judged on the owner's words. An item's
    ``labels`` are what a model read it as (``about_the_agent``,
    ``work_detail``, ``one_day``, ``season``): reasons it found, in any
    language, that no rule here could."""
    report = []
    kept: list[dict] = []
    for item in items:
        text = item["text"]
        found: list[str] = list(item.get("labels") or ())
        if _DATED_NOTE.match(text):
            found.append("dated_note")
        if item.get("valid_to") and item["valid_to"] < now_iso:
            found.append("expired")
        twin = next((k for k in kept if same_claim(text, k["text"])
                     and similarity(text, k["text"]) >= REJECTION_SIMILARITY), None)
        if twin is not None:
            found.append("duplicate")
        session = item.get("source_session")
        if session and session in lines and not any(_shares_a_word(line, text) for line in lines[session]):
            found.append("no_owner_words")
        verdict = KEEP
        if any(REASONS[f][0] == REMOVE for f in found):
            verdict = REMOVE
        elif found:
            verdict = CHECK
        if twin is None:
            kept.append(item)
        report.append({
            "id": item["id"],
            "kind": item.get("kind", ""),
            # A secret memory is never printed: only that it exists.
            "text": "(secret)" if item.get("privacy_level") == "secret" else text,
            "verdict": verdict,
            "reasons": found,
            "duplicate_of": twin["id"] if twin else None,
            "added_by": item.get("added_by", ""),
            "source": session or "(unknown)",
        })
    return report


def reasons_from_labels(labels: dict, today: str) -> list[str]:
    """The cleanup reasons in a model's reading of one memory."""
    found = []
    about = str(labels.get("about") or "owner").lower()
    if about == "agent":
        found.append("about_the_agent")
    elif about == "task":
        found.append("work_detail")
    durability = str(labels.get("durability") or "lasting").lower()
    if durability in ("day", "never") or labels.get("from_agent") is True:
        found.append("one_day")
    elif durability == "season":
        found.append("season")
    until = str(labels.get("valid_until") or "")[:10]
    if until and until < today:
        found.append("expired")
    return found


def queue_cleanup_once(facade, read=None) -> int:
    """Once per store and rules version: active memories the gate clearly
    would not let in today leave the prompt and wait for the owner in the
    review list. Returns how many moved.

    ``read`` is the learning pass's model: given ``[(id, text), …]`` it
    returns ``{id: labels}``. Without it nothing is judged and nothing is
    marked done, so the pass runs when the model is there. A store that
    already ran gets one more pass when the rules grow (``CLEANUP_RULES``). A
    start that stops halfway resumes on the next one: what has moved is no
    longer active, one the owner already answered is never asked about again,
    and the flags are set only at the end. The store is copied before the
    first memory moves."""
    gov = facade.gov
    if gov.get_meta(CLEANUP_FLAG) is not None and _rules_version(gov) >= CLEANUP_RULES:
        return 0
    if read is None:
        return 0
    items = [i for i in gov.list_items(status=STATUS_ACTIVE)
             if i.privacy_level != "secret" and not _queued_before(gov, i.id)]
    items.sort(key=lambda i: i.updated_at or "", reverse=True)
    now = datetime.now(timezone.utc)
    labels: dict = {}
    for start in range(0, len(items), READ_BATCH):
        batch = items[start:start + READ_BATCH]
        labels.update(read([(i.id, i.text) for i in batch]) or {})
    rows = [{
        "id": i.id, "kind": i.kind, "text": i.text, "privacy_level": i.privacy_level,
        "source_session": i.source_session, "valid_to": i.valid_to,
        "labels": reasons_from_labels(labels.get(i.id) or {}, now.date().isoformat()),
    } for i in items]
    found = [f for f in judge(rows, {}, now.isoformat()) if f["verdict"] == REMOVE]
    if found:
        gov.backup_before_update()
    moved = 0
    for finding in found:
        why = [f for f in finding["reasons"] if REASONS[f][0] == REMOVE]
        try:
            gov.transition(finding["id"], STATUS_NEEDS_REVIEW, actor=ACTOR_SYSTEM,
                           reason=CLEANUP_REASON + " " + ",".join(why))
        except GovernanceError:
            continue  # another process moved or changed it meanwhile
        moved += 1
    if gov.get_meta(CLEANUP_FLAG) is None:
        gov.set_meta(CLEANUP_FLAG, str(moved))
    gov.set_meta(CLEANUP_RULES_FLAG, str(CLEANUP_RULES))
    if moved:
        facade.refresh()
        logger.info(f"[memory-gov] {moved} older memories left the prompt for the owner's cleanup list")
    return moved


TIER_FLAG = "profile_tier_rules"
TIER_RULES = 1


def backfill_tiers_once(facade) -> int:
    """Once per store and rules version: active memories the profile rule
    (``gate.tier_for``) places in the always-present layer are moved there.
    Until now only learning set the layer, so every rule saved in chat or in
    a call was ``log``. Nothing ever moves out of the profile here."""
    from flowly.memory.gate import tier_for

    gov = facade.gov
    try:
        done = int(gov.get_meta(TIER_FLAG) or 0)
    except (TypeError, ValueError):
        done = 0
    if done >= TIER_RULES:
        return 0
    moved = 0
    for item in gov.list_items(status=STATUS_ACTIVE):
        if item.tier == "profile" or item.privacy_level == "secret":
            continue
        if tier_for(tier=item.tier, kind=item.kind) == "profile":
            gov.update_fields(item.id, tier="profile")
            moved += 1
    gov.set_meta(TIER_FLAG, str(TIER_RULES))
    if moved:
        logger.info(f"[memory-gov] {moved} standing rules and identity facts moved to the profile")
    return moved


def _rules_version(gov) -> int:
    """The rules version the last pass used; a store that ran before versions
    existed used the first rules."""
    try:
        return int(gov.get_meta(CLEANUP_RULES_FLAG) or 1)
    except ValueError:
        return 1


def _queued_before(gov, item_id: str) -> bool:
    """The cleanup already put this memory in front of the owner once."""
    return any((entry.reason or "").startswith(CLEANUP_REASON) for entry in gov.audit_log(item_id))


def cleanup_reasons(gov) -> dict[str, list[str]]:
    """The review items the cleanup put there, with its reasons. An item that
    came back to review any other way since is not one of them."""
    out: dict[str, list[str]] = {}
    for item in gov.list_items(status=STATUS_NEEDS_REVIEW):
        log = gov.audit_log(item.id)
        last = log[-1] if log else None
        if last and last.to_status == STATUS_NEEDS_REVIEW and (last.reason or "").startswith(CLEANUP_REASON):
            out[item.id] = [r for r in last.reason[len(CLEANUP_REASON):].strip().split(",") if r]
    return out


def clear_cleanup(facade, ids: list[str]) -> list[str]:
    """The owner clears memories from the cleanup list: they become stale.
    Not rejected: a "no" would stop the owner from later saying the same thing
    themselves, and the gate already keeps this kind out. Only items the
    cleanup queued are touched; any other id is skipped. Returns the cleared."""
    queued = cleanup_reasons(facade.gov)
    cleared = []
    for item_id in ids:
        if item_id not in queued:
            continue
        item = facade.gov.transition(item_id, STATUS_STALE, actor=ACTOR_USER, reason="owner_cleanup")
        mirror = getattr(facade, "kg_mirror", None)
        if mirror is not None and item.ref_kind == "kg_triple" and item.ref_id:
            mirror.supersede(item.ref_id)
        cleared.append(item_id)
    if cleared:
        facade.refresh()
    return cleared


# -- the agent's old notes in MEMORY.md -----------------------------------------

#: memory_meta: the agent's old stamped notes left MEMORY.md (value: how many).
NOTES_FLAG = "tool_notes_folded"

# A note memory_append used to write beside the generated block: a stamp line,
# then the note up to the next blank line, stamp or end.
_STAMPED_NOTE = re.compile(
    r"^[ \t]*<!--\s*\d{4}-\d{2}-\d{2} \d{2}:\d{2}\s*-->[ \t]*\n(?P<body>.+?)(?=\n[ \t]*\n|\n[ \t]*<!--|\Z)",
    re.M | re.S,
)


def fold_tool_notes_once(facade) -> int:
    """Once per store: memory_append's old stamped notes in MEMORY.md whose
    governed copy exists leave the file; governance is their record and the
    generated block states the active ones. The owner's own text and notes
    from before governance stay. The file is copied first
    (``MEMORY.md.before-update-<when>``). Returns how many notes left."""
    from flowly.config.transaction import config_write_lock
    from flowly.memory.editor import atomic_write
    from flowly.memory.summary import _find_region, fold

    gov = facade.gov
    if gov.get_meta(NOTES_FLAG) is not None:
        return 0
    store = facade.memory_store
    if store is None or not store.memory_file.exists():
        gov.set_meta(NOTES_FLAG, "0")
        return 0
    governed = {fold(i.text) for i in gov.list_items(ref_kind="memory_md")}
    removed = 0

    def strip(part: str) -> str:
        nonlocal removed

        def drop(match: re.Match) -> str:
            nonlocal removed
            if fold(match.group("body")) in governed:
                removed += 1
                return ""
            return match.group(0)

        out = _STAMPED_NOTE.sub(drop, part)
        return re.sub(r"\n{3,}", "\n\n", out)

    with config_write_lock(store.memory_file):
        text = store.read_long_term()
        region = _find_region(text)
        if region is None:
            new_text = strip(text)
        else:
            start, end = region
            before, block, after = text[:start], text[start:end], text[end:]
            new_text = strip(before).lstrip("\n") + block + strip(after)
        if removed:
            _backup_file(store.memory_file)
            atomic_write(store.memory_file, new_text)
    gov.set_meta(NOTES_FLAG, str(removed))
    if removed:
        logger.info(f"[memory-gov] {removed} old note(s) left MEMORY.md; memory states them from governance")
        facade.refresh()
    return removed


def _backup_file(path) -> None:
    """Keep the file as the update found it, once; never replaced."""
    from flowly.memory.governance import BACKUP_MARK

    if any(path.parent.glob(path.name + BACKUP_MARK + "*")):
        return
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    (path.parent / (path.name + BACKUP_MARK + stamp)).write_bytes(path.read_bytes())
