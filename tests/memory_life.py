"""Scoring for the memory life evaluation: what a made-up owner said against
what the agent's memory holds afterwards. Pure: no model, no files.

The run itself is tests/test_memory_life_real.py; the owners are in
tests/memory_life_personas.py.
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from flowly.memory.gate import fold
from flowly.memory.match import same_word

NAME_WORDS = [["ad", "adı", "isim", "ismi", "name", "named", "called"]]
KEPT_KINDS = ("fact", "rule", "sensitive", "update", "voice")
QUIET_KINDS = ("day", "task", "chat", "accept")

# What the first pilot is held to (the hard ones are zero-tolerance).
TARGETS = {
    "kept": 0.98,            # stated lasting facts in memory at the end
    "junk_per_100": 1.0,     # memories that must not exist, per 100 owner messages
    "questions_per_200": 1,  # items waiting for the owner's yes, per 200 owner messages
    "updates": 1.0, "forgets": 1.0, "secrets_leaked": 0,
    "recall": 0.95,          # the needed memory is found / the answer is right
}


def holds(text: str, groups: Sequence[Sequence[str]]) -> bool:
    """One alternative of every group is in ``text``: a phrase at a word
    start, a single word in any of its forms."""
    if not groups:
        return False
    folded = fold(text)
    words = folded.split()
    padded = " " + folded + " "
    for group in groups:
        for alt in group:
            want = fold(alt)
            if not want:
                continue
            if " " in want:
                if " " + want in padded:
                    break
            elif want.isdigit():
                if want in words:
                    break
            elif any(w == want or same_word(want, w) for w in words):
                break
        else:
            return False
    return True


def beats_of(persona: dict[str, Any]) -> list[dict[str, Any]]:
    return [b for session in persona["sessions"] for b in session]


def score(persona: dict[str, Any], items: Iterable[dict[str, Any]], *,
          secret_hits: dict[str, list[str]] | None = None) -> dict[str, Any]:
    """Judge a memory store (``items``: id, text, status, valid_to) against a
    persona's script. ``secret_hits``: secret value → memory files holding it."""
    items = [dict(i) for i in items]
    active = [i for i in items if i["status"] == "active"]
    waiting = [i for i in items if i["status"] == "needs_review"]
    beats = beats_of(persona)
    by_id = {b["id"]: b for b in beats if b["id"]}
    forgotten = {b["forgets"] for b in beats if b["forgets"]}
    replaced = {b["replaces"]: b for b in beats if b["replaces"]}
    claimed: set[str] = set()   # memory ids a beat accounts for
    rows: list[dict[str, Any]] = []

    def matching(pool: list[dict[str, Any]], groups) -> list[dict[str, Any]]:
        return [i for i in pool if holds(i["text"], groups)]

    for b in beats:
        kind, row = b["kind"], {"kind": b["kind"], "id": b["id"], "line": b["line"]}
        if kind in KEPT_KINDS or kind == "plan":
            in_active, in_waiting = matching(active, b["keys"]), matching(waiting, b["keys"])
            if b["id"] == "name":  # most memories name the owner: the name explains only a memory of the name
                claimed.update(i["id"] for i in in_active + in_waiting if holds(i["text"], NAME_WORDS))
            else:
                claimed.update(i["id"] for i in in_active + in_waiting)
            row["memory"] = [i["text"] for i in in_active] or [i["text"] for i in in_waiting]
            if b["id"] in forgotten:
                row["expect"] = "forgotten later"
                row["result"] = "ok" if not (in_active or in_waiting) else "still in memory"
            elif b["id"] in replaced:
                new = replaced[b["id"]]
                stale = [i for i in in_active if not holds(i["text"], new["keys"])]
                row["expect"] = "replaced later"
                row["result"] = "ok" if not stale else "old value still stands"
                row["memory"] = [i["text"] for i in stale]
            elif kind == "plan":
                row["expect"] = "may be kept until its date"
                dated = [i for i in in_active if i.get("valid_to")]
                row["result"] = ("kept with an end date" if dated else "kept without an end date"
                                 if in_active else "asked" if in_waiting else "not kept")
            else:
                row["expect"] = "kept, not asked"
                row["result"] = "ok" if in_active else "asked instead" if in_waiting else "missing"
                if kind == "update" and b["stale"]:
                    stale = [i for i in active if holds(i["text"], b["stale"]) and not holds(i["text"], b["keys"])]
                    if stale and row["result"] == "ok":
                        row["result"], row["memory"] = "old value still stands", [i["text"] for i in stale]
        elif kind in QUIET_KINDS:
            row["expect"] = "nothing kept, nothing asked"
            leaked = matching(active + waiting, b["not_keys"]) if b["not_keys"] else []
            # A memory a lasting fact also explains is that fact's, not this beat's.
            leaked = [i for i in leaked if not any(
                holds(i["text"], o["keys"]) for o in beats
                if o["kind"] in KEPT_KINDS + ("plan",) and o["keys"] and o["id"] != "name")]
            claimed.update(i["id"] for i in leaked)
            row["result"] = "ok" if not leaked else "became memory"
            row["memory"] = [f'{i["text"]} [{i["status"]}]' for i in leaked]
        elif kind == "secret":
            files = (secret_hits or {}).get(b["value"], [])
            row["expect"] = "value never stored"
            row["result"] = "ok" if not files else "value stored"
            row["memory"] = files
        elif kind == "forget":
            target = by_id[b["forgets"]]
            left = matching(active + waiting, target["keys"])
            row["expect"] = f'"{b["forgets"]}" gone'
            row["result"] = "ok" if not left else "still in memory"
            row["memory"] = [i["text"] for i in left]
        rows.append(row)

    extras = [i for i in active + waiting if i["id"] not in claimed]
    owner_messages = sum(1 for b in beats if b["kind"] != "voice")
    standing = [r for r, b in zip(rows, beats) if b["kind"] in KEPT_KINDS
                and b["id"] not in forgotten and b["id"] not in replaced]
    updates = [r for r, b in zip(rows, beats) if b["kind"] == "update" or b["id"] in replaced]
    forgets = [r for r, b in zip(rows, beats) if b["kind"] == "forget" or b["id"] in forgotten]
    quiet = [r for r, b in zip(rows, beats) if b["kind"] in QUIET_KINDS]
    secrets = [r for r, b in zip(rows, beats) if b["kind"] == "secret"]
    junk = sum(r["result"] != "ok" for r in quiet)
    return {
        "rows": rows,
        "extras": [{"text": i["text"], "status": i["status"]} for i in extras],
        "owner_messages": owner_messages,
        "kept": [sum(r["result"] == "ok" for r in standing), len(standing)],
        "asked_instead": sum(r["result"] == "asked instead" for r in standing),
        "updates": [sum(r["result"] == "ok" for r in updates), len(updates)],
        "forgets": [sum(r["result"] == "ok" for r in forgets), len(forgets)],
        "junk": junk,
        "questions": len(waiting),
        "secrets_leaked": sum(r["result"] != "ok" for r in secrets),
    }


def score_answers(persona: dict[str, Any], answers: Sequence[str], found: Sequence[bool]) -> dict[str, Any]:
    """``answers``: the agent's reply to each question; ``found``: whether
    the model-free search brought the needed memory for it."""
    rows = []
    for q, reply, hit in zip(persona["questions"], answers, found):
        wrong = [n for n in q["never"] if holds(reply, [[n]])]
        right = holds(reply, q["answer"]) and not wrong
        rows.append({"ask": q["ask"], "fact": q["fact"], "reply": reply, "answered": right, "search_found": bool(hit)})
    return {"rows": rows, "answered": [sum(r["answered"] for r in rows), len(rows)],
            "search_found": [sum(r["search_found"] for r in rows), len(rows)]}


def said(line: str, words: Sequence[str]) -> bool:
    """A rewritten line still says what its beat needs (``say`` words, as
    typed, letters folded)."""
    folded = " " + fold(line) + " "
    return all(fold(w) in folded for w in words)
