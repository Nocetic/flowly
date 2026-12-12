"""Old memories the admission gate would not let in today.

Memories written before the gate (file paths from one task, the agent's notes
about itself, one day's news, near copies) stay active and reach every prompt.
``judge`` sorts them with the gate's own rules, changing nothing; the cleanup
report prints that. ``queue_cleanup_once`` acts on the clear cases once per
store: they leave the prompt and wait in the review list under their own
heading, where the owner keeps or clears them. Nothing is deleted: "keep"
brings a memory back, "clear" makes it stale, and an unanswered one simply
stays out of the prompt.
"""

from __future__ import annotations

import re
from datetime import datetime, timezone

from loguru import logger

from flowly.memory.gate import (
    REJECTION_SIMILARITY,
    is_about_agent,
    is_work_detail,
    similarity,
    supports,
    time_bound,
)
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
    "work_detail": (REMOVE, "a file path or a file from one task"),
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
#: audit reason of a memory the cleanup sent to review: "cleanup: reason,reason"
CLEANUP_REASON = "cleanup:"


def judge(items: list[dict], lines: dict[str, list[str]], now_iso: str) -> list[dict]:
    """One finding list per memory, newest memories first (a copy defers to
    the newer one). ``lines`` holds the owner's own lines by session; a
    session missing from it is not judged on the owner's words."""
    report = []
    kept: list[dict] = []
    for item in items:
        text = item["text"]
        found: list[str] = []
        if is_about_agent(text):
            found.append("about_the_agent")
        if is_work_detail(text):
            found.append("work_detail")
        bound = time_bound(text)
        if bound == "day":
            found.append("one_day")
        elif bound == "season":
            found.append("season")
        if _DATED_NOTE.match(text):
            found.append("dated_note")
        if item.get("valid_to") and item["valid_to"] < now_iso:
            found.append("expired")
        twin = next((k for k in kept if similarity(text, k["text"]) >= REJECTION_SIMILARITY), None)
        if twin is not None:
            found.append("duplicate")
        session = item.get("source_session")
        if session and session in lines and not any(supports(line, text) for line in lines[session]):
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


def queue_cleanup_once(facade) -> int:
    """Once per store: active memories the gate's rules clearly would not let
    in leave the prompt and wait for the owner in the review list. Returns how
    many moved. A start that stops halfway resumes on the next one: what has
    moved is no longer active, one the owner already kept is not asked about
    again, and the flag is set only at the end. The store is copied before
    the first memory moves."""
    gov = facade.gov
    if gov.get_meta(CLEANUP_FLAG) is not None:
        return 0
    items = [i for i in gov.list_items(status=STATUS_ACTIVE)
             if i.privacy_level != "secret" and not _queued_before(gov, i.id)]
    items.sort(key=lambda i: i.updated_at or "", reverse=True)
    rows = [{
        "id": i.id, "kind": i.kind, "text": i.text, "privacy_level": i.privacy_level,
        "source_session": i.source_session, "valid_to": i.valid_to,
    } for i in items]
    found = [f for f in judge(rows, {}, datetime.now(timezone.utc).isoformat()) if f["verdict"] == REMOVE]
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
    gov.set_meta(CLEANUP_FLAG, str(moved))
    if moved:
        facade.refresh()
        logger.info(f"[memory-gov] {moved} older memories left the prompt for the owner's cleanup list")
    return moved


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
