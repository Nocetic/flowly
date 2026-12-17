"""MemoryGovernance facade — the user/agent-facing surface over the store.

Backs the CLI (`memory list/correct/reject/undo/refresh/status/stats`) and the
`memory_recall` tool. Keeps all the lifecycle rules in one testable place so the
CLI and tool wrappers stay thin.

Privacy: ``secret`` items are never returned by recall or written to MEMORY.md.
``sensitive`` items are included in recall only when explicitly requested.
"""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional, Sequence

from loguru import logger

from flowly.memory.gate import tier_for

from flowly.memory.governance import (
    ACTOR_USER,
    STATUS_ACTIVE,
    STATUS_CANDIDATE,
    STATUS_NEEDS_REVIEW,
    STATUS_REJECTED,
    STATUS_STALE,
    STATUS_SUPERSEDED,
    GovernanceError,
    GovernanceStore,
    MemoryItem,
)


def _injection_flagged(text: str) -> bool:
    """True if ``text`` trips the prompt-injection scanner. Fail-CLOSED: if the
    guard can't run, treat the content as flagged (→ review, never auto-active)
    rather than trusting unscanned content into live memory."""
    try:
        from flowly.cron.guard import scan_context_file
        return scan_context_file(text, "memory-live") is not None
    except Exception:
        return True


def _same_words(text: str) -> str:
    """Text as compared for duplicates: case, spacing and punctuation ignored.

    "User prefers Turkish." and "user prefers turkish" are one memory; the
    consolidation pass only has to judge different wordings.
    """
    import re

    return " ".join(re.sub(r"[^\w\s]", " ", text.lower()).split())


class MemoryGovernance:
    def __init__(
        self,
        gov: GovernanceStore,
        *,
        memory_store: Any = None,
        kg_mirror: Any = None,
        kg_summary_fn: Optional[Callable[[], str]] = None,
        kg_path: Optional[str] = None,
    ):
        self.gov = gov
        self.memory_store = memory_store
        self.kg_mirror = kg_mirror
        self.kg_summary_fn = kg_summary_fn
        # Path to the KG sqlite, used to materialise a triple when a
        # vault-derived fact candidate is accepted. Optional — without it,
        # accepting an Obsidian fact still activates the item, just without
        # writing into the graph.
        self.kg_path = kg_path
        # MEMORY.md regen is coalesced: ingests set this flag instead of
        # rewriting the file inline (which busts the prompt cache on every
        # write). refresh_if_dirty() regenerates once, called at end of turn.
        self._summary_dirty = False

    # -- user actions -------------------------------------------------------

    def accept(self, item_id: str) -> MemoryItem:
        """Approve a queued item: needs_review → active.

        For a vault-derived *fact* carrying a pending KG payload, accepting
        also materialises a knowledge-graph triple (source="obsidian") and
        rebinds the item's ref from ``obsidian_note`` to ``kg_triple`` so it
        behaves identically to a chat-learned fact thereafter.
        """
        item = self.gov.get_item(item_id)
        if (
            item is not None
            and item.ref_kind == "obsidian_note"
            and item.kind == "fact"
            and isinstance(item.metadata, dict)
            and isinstance(item.metadata.get("kg"), dict)
        ):
            return self._accept_obsidian_fact(item)
        return self.gov.transition(
            item_id, STATUS_ACTIVE, actor=ACTOR_USER, reason="user_accept"
        )

    def _accept_obsidian_fact(self, item: MemoryItem) -> MemoryItem:
        kg = item.metadata.get("kg") or {}
        subject = str(kg.get("subject", "")).strip()
        predicate = str(kg.get("predicate", "")).strip()
        obj = str(kg.get("object", "")).strip()
        triple_id = ""
        if subject and predicate and obj and self.kg_path:
            try:
                from flowly.memory.knowledge_graph import KnowledgeGraph
                graph = KnowledgeGraph(str(self.kg_path))
                triple_id = graph.add_triple(
                    subject, predicate, obj,
                    valid_from=kg.get("valid_from") or None,
                    confidence=float(item.confidence or 0.65),
                    source="obsidian",
                    subject_type=str(kg.get("subject_type", "") or ""),
                    object_type=str(kg.get("object_type", "") or ""),
                )
            except Exception:  # noqa: BLE001 — never lose the accept on a KG hiccup
                triple_id = ""

        key = item.normalized_key or (
            f"fact:{subject.lower()}|{predicate.lower()}" if subject and predicate else ""
        )
        # Supersede any prior active fact on the same key.
        if key:
            for sib in self.gov.find_by_key(key, statuses={STATUS_ACTIVE}):
                if sib.id == item.id or (triple_id and sib.ref_id == triple_id):
                    continue
                self.gov.transition(sib.id, STATUS_SUPERSEDED, actor=ACTOR_USER,
                                    reason="superseded_by_obsidian_fact")
                if self.kg_mirror is not None and sib.ref_kind == "kg_triple" and sib.ref_id:
                    self.kg_mirror.supersede(sib.ref_id)

        if triple_id:
            self.gov.update_fields(item.id, ref_kind="kg_triple", ref_id=triple_id)
        active = self.gov.transition(
            item.id, STATUS_ACTIVE, actor=ACTOR_USER, reason="user_accept_obsidian_fact"
        )
        self._summary_dirty = True
        self.mark_dirty()
        return active

    def reject(self, item_id: str, reason: str = "user_reject") -> MemoryItem:
        """User rejects an item (any non-terminal state) → rejected.

        A rejected fact also stops being current in the knowledge graph, which
        MEMORY.md and a call's memory render too; otherwise the graph kept
        stating what the owner had rejected.
        """
        item = self.gov.get_item(item_id)
        if item is None:
            raise GovernanceError(f"item not found: {item_id}")
        rejected = self.gov.transition(
            item_id, STATUS_REJECTED, actor=ACTOR_USER, reason=reason
        )
        if self.kg_mirror is not None and item.ref_kind == "kg_triple" and item.ref_id:
            self.kg_mirror.supersede(item.ref_id)
            self._summary_dirty = True
        return rejected

    def replace(self, old_id: str, new_id: str, *, reason: str = "replaced_by_owner") -> MemoryItem:
        """The owner said something that takes ``old_id``'s place: it leaves
        memory with an end date and stays in history, linked from ``new_id``.
        (A correction typed on the Memory page is :meth:`correct`.)"""
        old, new = self.gov.get_item(old_id), self.gov.get_item(new_id)
        if old is None or new is None:
            raise GovernanceError(f"item not found: {old_id if old is None else new_id}")
        if old.id == new.id:
            raise GovernanceError("a memory cannot replace itself")
        if new.status != STATUS_ACTIVE:
            raise GovernanceError("the replacement is not memory yet")
        replaced = self.gov.transition(old_id, STATUS_SUPERSEDED, actor=ACTOR_USER, reason=reason)
        self.gov.link_supersedes(new_id, old_id)
        if not old.valid_to:
            self.gov.update_fields(old_id, valid_to=datetime.now(timezone.utc).isoformat(timespec="seconds"))
        if self.kg_mirror is not None and old.ref_kind == "kg_triple" and old.ref_id:
            self.kg_mirror.supersede(old.ref_id)
        self._summary_dirty = True
        self.mark_dirty()
        return replaced

    def correct(
        self, item_id: str, new_text: str, *, confidence: Optional[float] = None
    ) -> MemoryItem:
        """User edits an item's text; a corrected item becomes active."""
        item = self.gov.get_item(item_id)
        if item is None:
            raise GovernanceError(f"item not found: {item_id}")
        fields: dict[str, Any] = {"text": new_text}
        if confidence is not None:
            fields["confidence"] = confidence
        self.gov.update_fields(item_id, **fields)
        if item.status in (STATUS_NEEDS_REVIEW, STATUS_CANDIDATE):
            try:
                self.gov.transition(
                    item_id, STATUS_ACTIVE, actor=ACTOR_USER, reason="user_correct"
                )
            except GovernanceError:
                pass
        return self.gov.get_item(item_id)  # type: ignore[return-value]

    def undo(self, item_id: str) -> MemoryItem:
        """Restore a superseded/stale item to active (rollback a bad supersede).

        Demotes any other active item sharing its key to superseded so the
        "one active per key" invariant holds, and mirrors both moves into the KG
        (restore this item's triple, close the demoted sibling's).
        """
        item = self.gov.get_item(item_id)
        if item is None:
            raise GovernanceError(f"item not found: {item_id}")
        if item.status not in (STATUS_SUPERSEDED, STATUS_STALE):
            raise GovernanceError(
                f"undo only applies to superseded/stale items (got {item.status})"
            )
        # Demote current active sibling(s) on the same key.
        if item.normalized_key:
            for sib in self.gov.find_by_key(item.normalized_key, statuses={STATUS_ACTIVE}):
                if sib.id == item_id:
                    continue
                self.gov.transition(
                    sib.id, STATUS_SUPERSEDED, actor=ACTOR_USER,
                    reason="demoted_by_undo", supersedes=item_id,
                )
                if self.kg_mirror is not None and sib.ref_kind == "kg_triple" and sib.ref_id:
                    self.kg_mirror.supersede(sib.ref_id)
        restored = self.gov.transition(
            item_id, STATUS_ACTIVE, actor=ACTOR_USER, reason="user_undo"
        )
        if self.kg_mirror is not None and item.ref_kind == "kg_triple" and item.ref_id:
            self.kg_mirror.restore(item.ref_id)
        return restored

    # -- reads --------------------------------------------------------------

    def list_items(self, *, status: Optional[str] = None) -> list[MemoryItem]:
        return self.gov.list_items(status=status)

    def review_queue(self) -> list[MemoryItem]:
        return self.gov.list_items(status=STATUS_NEEDS_REVIEW)

    def recall(
        self, *, include_sensitive: bool = False, limit: Optional[int] = None, query: str = ""
    ) -> dict[str, Any]:
        """Active memory for the agent. Excludes ``secret`` always; includes
        ``sensitive`` only when asked. Returns items with provenance + KG.
        With ``query``: the memories that speak to it, best first (the same
        matcher as the per-turn search: Turkish forms, synonyms, the other
        language)."""
        items = self.gov.list_items(status=STATUS_ACTIVE)
        if (query or "").strip():
            from flowly.memory.recall import RecallItem, search

            pool = [RecallItem(id=i.id, text=" ".join((i.text or "").split()), kind=i.kind,
                               tier=i.tier or "log", durability=i.durability or "lasting",
                               updated_at=i.updated_at or "") for i in items]
            order = {r.id: n for n, r in enumerate(search(pool, query, k=len(pool)))}
            items = sorted((i for i in items if i.id in order), key=lambda i: order[i.id])
        else:
            # Highest-trust first so feedback-adjusted confidence changes what the
            # agent sees first; apply the limit AFTER ordering.
            items.sort(key=lambda x: (-x.confidence, x.text.lower()))
        if limit is not None:
            items = items[:limit]
        out = []
        for it in items:
            if it.privacy_level == "secret":
                continue
            if it.privacy_level == "sensitive" and not include_sensitive:
                continue
            self.gov.touch_used(it.id)
            out.append({
                "id": it.id,
                "kind": it.kind,
                "text": it.text,
                "confidence": it.confidence,
                "source_session": it.source_session,
                "source_message_ids": it.source_message_ids,
                "ref": {"kind": it.ref_kind, "id": it.ref_id},
            })
        kg_summary = self.kg_summary_fn() if self.kg_summary_fn else ""
        return {"items": out, "kg_summary": kg_summary, "count": len(out)}

    # Trust-feedback confidence nudges (post-hoc; separate from calibration which
    # runs at ingest). Below this floor an active item is demoted to review.
    _FEEDBACK_HELPFUL = 0.10
    _FEEDBACK_UNHELPFUL = -0.15
    _REVIEW_FLOOR = 0.55

    def ingest_feedback(
        self, item_id: str, helpful: bool, note: str = ""
    ) -> Optional[MemoryItem]:
        """Record a helpful/unhelpful signal on a recalled item and nudge its
        confidence. If confidence falls below the review floor, demote the item
        from active to needs_review (audited). Returns the updated item."""
        item = self.gov.get_item(item_id)
        if item is None:
            raise GovernanceError(f"item not found: {item_id}")
        self.gov.add_feedback(item_id, helpful, note)
        delta = self._FEEDBACK_HELPFUL if helpful else self._FEEDBACK_UNHELPFUL
        new_conf = max(0.0, min(1.0, item.confidence + delta))
        self.gov.update_fields(item_id, confidence=new_conf)
        if not helpful and new_conf < self._REVIEW_FLOOR and item.status == STATUS_ACTIVE:
            self.gov.transition(
                item_id, STATUS_NEEDS_REVIEW, actor=ACTOR_USER,
                reason=f"feedback_below_floor ({new_conf:.2f})",
            )
        self._summary_dirty = True   # ordering/demotion changed; regen at turn end
        return self.gov.get_item(item_id)

    def stats(self) -> dict[str, Any]:
        """Counts for the Memory page and ``flowly memory stats``, with what
        learning could not do: messages it moved past unread (they are read
        again later) and what the gate kept out, by reason."""
        out = self.gov.stats()
        try:
            from flowly.memory.dreamer import _SKIPPED_KEY

            parts = json.loads(self.gov.get_meta(_SKIPPED_KEY) or "[]")
            out["unread_messages"] = sum(int(p.get("count", 0)) for p in parts if isinstance(p, dict))
            out["kept_out"] = self.gov.gate_drop_counts()
        except Exception:  # noqa: BLE001 — the counts above still stand
            out.setdefault("unread_messages", 0)
            out.setdefault("kept_out", {})
        try:
            # Memories the prompt leaves out because their text matches a
            # safety pattern: the owner sees them, the agent does not.
            from flowly.cron.guard import scan_memory_lines

            out["not_in_prompt"] = [
                i.id for i in self.gov.list_items(status=STATUS_ACTIVE)
                if scan_memory_lines(" ".join((i.text or "").split()))[1]
            ]
        except Exception:  # noqa: BLE001
            out.setdefault("not_in_prompt", [])
        return out

    # -- dirty tracking (drives autonomous consolidation) ------------------

    _DIRTY_KEY = "consolidate_dirty"

    def mark_dirty(self) -> None:
        self.gov.set_meta(self._DIRTY_KEY, "1")

    def is_dirty(self) -> bool:
        return self.gov.get_meta(self._DIRTY_KEY) == "1"

    def clear_dirty(self) -> None:
        self.gov.set_meta(self._DIRTY_KEY, "")

    # -- live ingest (post_tool_call hook) ---------------------------------

    @staticmethod
    def _slug(text: str) -> str:
        import re
        words = re.findall(r"[a-z0-9]+", text.lower())[:6]
        return "-".join(words)

    def ingest_append(
        self, content: str, *, source_session: str = "", auto_activate: bool = True,
        verdict: Any = None, kind: str = "preference", privacy_level: str = "normal",
        ref_kind: str = "memory_md", review_reason: str = "unreviewed_autonomous_write",
    ) -> Optional[MemoryItem]:
        """Record a memory_append as a governed item + refresh MEMORY.md.

        Deduplicates against existing active items (same normalized text).
        Returns the new item, or None if it was a duplicate.

        ``auto_activate`` (default True) keeps the trusted behaviour for real
        user-channel writes: the agent chose to save it → active. Set it False
        for autonomous/background runs (heartbeat/cron/subagent) — there the
        "decision" is the agent's own inference, so the item parks in
        ``needs_review`` instead of silently becoming active memory. A write
        that trips the prompt-injection scanner is always routed to review too,
        never auto-activated.
        """
        content = (content or "").strip()
        if not content:
            return None
        norm = _same_words(content)
        # A memory already waiting for the owner counts too: saying it again
        # must not put a second card in front of them.
        active = self.gov.list_items(status=STATUS_ACTIVE) + self.gov.list_items(status=STATUS_NEEDS_REVIEW)
        for it in active:
            if _same_words(it.text) == norm:
                self.gov.touch_seen(it.id)
                return None
        quote = getattr(verdict, "quote", "") or "" if verdict is not None else ""
        if quote:
            from flowly.memory.gate import duplicate_of
            # A graph line from the same owner line is not this sentence said
            # before: the sentence takes its place below.
            same = duplicate_of(content, quote, [(i.id, i.text, i.evidence_quote) for i in active
                                                 if i.ref_kind != "kg_triple"])
            if same is not None:  # another wording of the same owner line
                self.gov.touch_seen(same)
                return None
        flagged = _injection_flagged(content)
        if verdict is not None:
            # The admission gate already decided (flowly/memory/gate.py).
            from flowly.memory.governance import VALID_KINDS
            # Governance is the only record of a gated save: MEMORY.md is
            # written from it, with no note of its own beside the block.
            item = self.gov.add_item(
                kind=kind if kind in VALID_KINDS else "fact", text=content,
                status="candidate", ref_kind="inline",
                privacy_level=privacy_level if privacy_level in ("normal", "sensitive", "secret") else "normal",
                normalized_key="note:" + self._slug(content),
                confidence=0.9 if verdict.decision == STATUS_ACTIVE else 0.6,
                source_session=source_session,
                source_message_ids=[verdict.evidence_message_id] if verdict.evidence_message_id else [],
                valid_to=verdict.valid_to,
                evidence_quote=getattr(verdict, "quote", "") or "",
                evidence_message_id=verdict.evidence_message_id or "",
                tier=tier_for(tier=getattr(verdict, "tier", "") or "", kind=kind),
                actor="system", reason="memory_append",
            )
            target = STATUS_ACTIVE if verdict.decision == STATUS_ACTIVE and not flagged else STATUS_NEEDS_REVIEW
            reason = "injection_flagged" if flagged else verdict.reason
            self.gov.transition(item.id, target, actor="system", reason=reason)
            if target == STATUS_ACTIVE:
                self._retire_graph_lines_said_as(content, getattr(verdict, "quote", "") or "")
            self._summary_dirty = True
            self.mark_dirty()
            return self.gov.get_item(item.id)
        item = self.gov.add_item(
            kind="preference", text=content, status="candidate",
            ref_kind=ref_kind, normalized_key="pref:" + self._slug(content),
            confidence=0.85, source_session=source_session,
            actor="system", reason="memory_append",
        )
        if auto_activate and not flagged:
            self.gov.transition(item.id, STATUS_ACTIVE, actor="system", reason="memory_append")
        else:
            reason = "injection_flagged" if flagged else review_reason
            self.gov.transition(item.id, STATUS_NEEDS_REVIEW, actor="system", reason=reason)
        self._summary_dirty = True   # coalesced regen at end of turn
        self.mark_dirty()
        return self.gov.get_item(item.id)

    def ingest_kg_fact(
        self,
        subject: str,
        predicate: str,
        obj: str,
        triple_id: str,
        *,
        source_session: str = "",
        auto_activate: bool = True,
        verdict: Any = None,
        privacy_level: str = "normal",
        sentence: str = "",
    ) -> Optional[MemoryItem]:
        """Record a knowledge_graph add as a governed fact item. ``sentence``
        is the agent's own wording of it, kept instead of the bare triple.

        With a gate ``verdict`` (the agent's own wiring) the fact becomes
        memory only on the owner's word: ACTIVE activates it, REVIEW asks the
        owner, and anything else leaves it in the graph as the agent's working
        note (``candidate``: out of the prompt, nobody asked). The same triple
        added again with the owner's word becomes memory then. Without a
        verdict the older rule holds (``auto_activate``).

        If an active fact with the same subject+predicate already exists with a
        different triple, supersede it (and close its KG triple) so the new fact
        wins — the live, chat-visible version of the dreamer's arbitration. The
        supersede only happens when the newcomer itself activates: an unreviewed
        autonomous fact must not evict a known one before the user sees it.

        ``auto_activate``/injection handling mirror :meth:`ingest_append`.
        """
        subject, obj = subject.strip(), obj.strip()
        # Skip self-referential garbage (e.g. the agent set subject=object=email
        # before it knew the entity's name). Don't pollute governance with it.
        if not subject or not obj or subject.lower() == obj.lower():
            return None
        text = " ".join((sentence or "").split()) or kg_fact_text(subject, predicate, obj)
        key = f"fact:{subject.lower()}|{predicate.strip().lower()}"
        # Already recorded this exact triple? A working note the owner now
        # states becomes memory; anything else stays as it is.
        known = self.gov.find_by_ref("kg_triple", triple_id) if triple_id else []
        if known:
            return self._promote_kg_note(known[0], key, triple_id, verdict)
        # A fact the owner already turned down does not come back through the
        # graph: it is recorded as rejected and its triple closed at once.
        from flowly.memory import gate
        try:
            rejected = [(i.id, i.text, at) for i, at in self.gov.owner_rejected_items()]
        except Exception as exc:  # noqa: BLE001 — unknown → it may not activate
            logger.warning(f"[memory-gov] rejection lookup failed: {type(exc).__name__}")
            rejected, auto_activate = [], False
        # The gate saw the owner's words and let it through (said again after
        # the rejection, or not what was rejected): it does not ask twice.
        gate_passed = verdict is not None and verdict.decision in (gate.ACTIVE, gate.REVIEW)
        if not gate_passed and gate.match_rejection(text, rejected) is not None:
            item = self.gov.add_item(
                kind="fact", text=text, status="candidate", ref_kind="kg_triple",
                ref_id=triple_id or None, normalized_key=key, confidence=0.0,
                source_session=source_session, actor="system", reason="knowledge_graph_add",
            )
            self.gov.transition(item.id, STATUS_REJECTED, actor="system", reason=gate.REJECTED_BEFORE)
            if self.kg_mirror is not None and triple_id:
                self.kg_mirror.supersede(triple_id)
            return self.gov.get_item(item.id)
        flagged = _injection_flagged(text)
        if verdict is None:
            activate = auto_activate and not flagged
            review_reason = "injection_flagged" if flagged else "unreviewed_autonomous_write"
            ask = not activate
        else:
            activate = verdict.decision == gate.ACTIVE and not flagged
            ask = not activate and (flagged or verdict.decision != gate.DROP)
            review_reason = "injection_flagged" if flagged else verdict.reason
        quote = (getattr(verdict, "quote", "") or "") if verdict is not None else ""
        if activate and self._said_as_sentence(quote, obj):
            # The same owner line is already memory in a sentence: this line
            # stays the graph's own note, not a second copy in the prompt.
            activate = ask = False
        if activate:
            self._supersede_kg_siblings(key, triple_id, quote=quote)
        item = self.gov.add_item(
            kind="fact", text=text, status="candidate",
            metadata={"kg": {"subject": subject, "predicate": predicate.strip(), "object": obj}},
            ref_kind="kg_triple", ref_id=triple_id or None, normalized_key=key,
            confidence=0.9, source_session=source_session,
            privacy_level=privacy_level if privacy_level in ("normal", "sensitive", "secret") else "normal",
            # The owner's words it rests on, when the gate found them.
            evidence_quote=(getattr(verdict, "quote", "") or "") if activate or ask else "",
            evidence_message_id=(getattr(verdict, "evidence_message_id", "") or "") if activate or ask else "",
            valid_to=getattr(verdict, "valid_to", None) if activate or ask else None,
            actor="system", reason="knowledge_graph_add",
        )
        if activate:
            self.gov.transition(item.id, STATUS_ACTIVE, actor="system",
                                reason=verdict.reason if verdict is not None else "knowledge_graph_add")
        elif ask:
            self.gov.transition(item.id, STATUS_NEEDS_REVIEW, actor="system", reason=review_reason)
        # else: the agent's working note — in the graph, out of the prompt.
        self._summary_dirty = True   # coalesced regen at end of turn
        self.mark_dirty()
        return self.gov.get_item(item.id)

    def _said_as_sentence(self, quote: str, obj: str) -> bool:
        """An active sentence memory rests on the same owner line and names
        this graph fact's object."""
        from flowly.memory.gate import fold
        from flowly.memory.match import same_word

        if not quote.strip() or not obj.strip():
            return False
        line = fold(quote)
        wanted = [w for w in fold(obj).split() if len(w) >= 2]
        for item in self.gov.list_items(status=STATUS_ACTIVE):
            if item.ref_kind == "kg_triple" or fold(item.evidence_quote or "") != line:
                continue
            words = fold(item.text).split()
            if wanted and all(any(w == x or same_word(w, x) for x in words) for w in wanted):
                return True
        return False

    def _retire_graph_lines_said_as(self, sentence: str, quote: str) -> None:
        """A sentence memory takes the place of graph lines from the same owner
        line that it says too ("Priya role nurse" → "girlfriend Priya is a
        nurse"). The graph keeps its triples; only the prompt copy goes."""
        from flowly.memory.gate import fold
        from flowly.memory.match import same_word

        if not quote.strip():
            return
        line, words = fold(quote), fold(sentence).split()
        for item in self.gov.list_items(status=STATUS_ACTIVE):
            if item.ref_kind != "kg_triple" or fold(item.evidence_quote or "") != line:
                continue
            obj = ((item.metadata or {}).get("kg") or {}).get("object") or ""
            wanted = [w for w in fold(obj).split() if len(w) >= 2]
            if wanted and all(any(w == x or same_word(w, x) for x in words) for w in wanted):
                self.gov.transition(item.id, STATUS_SUPERSEDED, actor="system", reason="said_as_sentence")

    def _supersede_kg_siblings(self, key: str, triple_id: str, *, quote: str = "") -> None:
        """A newer fact on the same subject and relation replaces the active one.
        Two values the owner gave in one line ("salı ve perşembe kapalı") are
        both true: neither replaces the other."""
        from flowly.memory.gate import fold

        line = fold(quote or "")
        for sib in self.gov.find_by_key(key, statuses={STATUS_ACTIVE}):
            if sib.ref_id == triple_id:
                continue
            if line and fold(sib.evidence_quote or "") == line:
                continue
            self.gov.transition(sib.id, STATUS_SUPERSEDED, actor="system",
                                reason="superseded_by_newer_kg_fact")
            if self.kg_mirror is not None and sib.ref_kind == "kg_triple" and sib.ref_id:
                self.kg_mirror.supersede(sib.ref_id)

    def _promote_kg_note(self, item: MemoryItem, key: str, triple_id: str, verdict: Any) -> Optional[MemoryItem]:
        """A working note the owner now states becomes memory (or waits for
        their yes, when it is sensitive). Nothing else changes a known triple."""
        from flowly.memory import gate

        if verdict is None or item.status != STATUS_CANDIDATE or verdict.decision == gate.DROP:
            return None
        if _injection_flagged(item.text):
            return None
        if verdict.decision == gate.ACTIVE:
            self._supersede_kg_siblings(key, triple_id, quote=getattr(verdict, "quote", "") or "")
            self.gov.transition(item.id, STATUS_ACTIVE, actor="system", reason=verdict.reason)
        else:
            self.gov.transition(item.id, STATUS_NEEDS_REVIEW, actor="system", reason=verdict.reason)
        self._summary_dirty = True
        self.mark_dirty()
        return self.gov.get_item(item.id)

    def ingest_obsidian_candidate(
        self,
        *,
        kind: str,
        text: str,
        path: str,
        source_lines: str = "",
        confidence: float = 0.65,
        privacy_level: str = "normal",
        kg: Optional[dict[str, Any]] = None,
        source_session: str = "",
    ) -> MemoryItem:
        """Record a vault-derived candidate as ``needs_review`` (never auto-active).

        ``path``/``source_lines`` are stored as provenance. For ``fact`` kinds a
        ``kg`` payload may be attached; it is materialised into the knowledge
        graph only if and when the user accepts the item (see ``accept``).
        Nothing here enters recall until approved.
        """
        text = (text or "").strip()
        if not text:
            raise GovernanceError("empty candidate text")
        metadata: dict[str, Any] = {"source": "obsidian", "path": path}
        if source_lines:
            metadata["lines"] = source_lines
        key = ""
        if kind == "fact" and isinstance(kg, dict):
            metadata["kg"] = kg
            subj = str(kg.get("subject", "")).strip().lower()
            pred = str(kg.get("predicate", "")).strip().lower()
            if subj and pred:
                key = f"fact:{subj}|{pred}"
        ref_id = f"{path}#{source_lines}" if source_lines else path
        item = self.gov.add_item(
            kind=kind, text=text, status=STATUS_NEEDS_REVIEW,
            ref_kind="obsidian_note", ref_id=ref_id, normalized_key=key,
            confidence=confidence, privacy_level=privacy_level,
            source_session=source_session, metadata=metadata,
            actor="system", reason="obsidian_ingest",
        )
        return item

    def retire_kg_facts(self, triple_ids: list[str]) -> list[MemoryItem]:
        """A knowledge_graph invalidate closed these triples: their governed
        copies stop being active memory (stale), so MEMORY.md, recall and a
        call's memory stop stating them. ``undo`` restores the item and
        reopens its triple."""
        retired: list[MemoryItem] = []
        for triple_id in dict.fromkeys(t for t in triple_ids if t):
            for item in self.gov.find_by_ref("kg_triple", triple_id):
                if item.status not in (STATUS_ACTIVE, STATUS_NEEDS_REVIEW):
                    continue
                retired.append(self.gov.transition(
                    item.id, STATUS_STALE, actor="system", reason="knowledge_graph_invalidate"))
        if retired:
            self._summary_dirty = True
            self.mark_dirty()
        return retired

    def reconcile_kg_triples(self) -> dict[str, int]:
        """Repair governed facts and their triples that disagree.

        A governed fact is active exactly while its triple is current. Before
        invalidate, reject and consolidation were mirrored both ways, they
        could disagree: an invalidated fact stayed active memory, a rejected
        one stayed current in the graph. Repairs only what it can read: a
        triple the graph lacks, or an unreadable graph, changes nothing.
        """
        if self.kg_mirror is None:
            return {"staled": 0, "closed": 0}
        items = [i for i in self.gov.list_items() if i.ref_kind == "kg_triple" and i.ref_id]
        states = self.kg_mirror.triple_states([i.ref_id for i in items])
        if not states:
            return {"staled": 0, "closed": 0}
        # A triple another live item still stands on stays as it is.
        live = {i.ref_id for i in items if i.status in (STATUS_ACTIVE, STATUS_NEEDS_REVIEW, STATUS_CANDIDATE)}
        staled = closed = 0
        for item in items:
            current = states.get(item.ref_id)
            if current is False and item.status == STATUS_ACTIVE:
                self.gov.transition(item.id, STATUS_STALE, actor="system", reason="kg_triple_closed")
                staled += 1
            elif (current is True and item.ref_id not in live
                  and item.status in (STATUS_REJECTED, STATUS_STALE, STATUS_SUPERSEDED)):
                closed += self.kg_mirror.supersede(item.ref_id)
                states[item.ref_id] = False
        if staled or closed:
            self._summary_dirty = True
            self.mark_dirty()
        return {"staled": staled, "closed": closed}

    # -- maintenance --------------------------------------------------------

    def retire_expired(self) -> list[MemoryItem]:
        """Memories whose season ended leave: stale, their graph fact closed,
        MEMORY.md written again. Returns them."""
        retired = self.gov.retire_expired()
        if self.kg_mirror is not None:
            for item in retired:
                if item.ref_kind == "kg_triple" and item.ref_id:
                    self.kg_mirror.supersede(item.ref_id)
        if retired:
            self.refresh()
        return retired

    def refresh(self) -> Optional[str]:
        """Regenerate the MEMORY.md generated block from current active items."""
        if self.memory_store is None:
            return None
        from flowly.memory.summary import regenerate_memory_md
        kg_summary = self.kg_summary_fn() if self.kg_summary_fn else ""
        self._summary_dirty = False
        return regenerate_memory_md(self.gov, self.memory_store, kg_summary=kg_summary)

    def refresh_if_dirty(self) -> Optional[str]:
        """Regenerate MEMORY.md once iff an ingest marked it dirty this turn.

        Called once at the end of an agent turn so a turn with N memory writes
        rewrites MEMORY.md a single time instead of N times — the per-write
        rewrites otherwise bust the Anthropic prefix cache on every ingest.
        """
        if not self._summary_dirty:
            return None
        return self.refresh()


_TRIPLE_ID = re.compile(r"\bt_[^\s,()]+")


LEGACY_APPEND_RESULT = "Appended to MEMORY.md"


class AppendGovernor:
    """The admission gate for the agent's own ``memory_append``.

    ``owner_messages_fn(session_key)`` returns the owner's recent messages in
    that conversation (empty for background runs, which have no owner words
    to stand on). Lookups that fail never open the gate: no evidence drops,
    and a failed rejection lookup keeps an item out of active memory.

    ``reader_fn()`` returns the agent's model reader for a call's note
    (``reader([(id, text)]) -> {id: labels}``), or ``None`` without a model."""

    def __init__(self, facade: MemoryGovernance, owner_messages_fn,
                 tool_names_fn=None, reader_fn=None):
        self.facade = facade
        self.owner_messages_fn = owner_messages_fn
        self.tool_names_fn = tool_names_fn
        self.reader_fn = reader_fn

    def admit(self, content: str, owner_quote: str, session_key: str, *,
              stated: str = "inferred", durability: str = "lasting",
              privacy_level: str = "normal", about: str = "owner",
              from_agent: bool = False, valid_until: str = "", tier: str = "log",
              asked: bool = False):
        """The gate's verdict on one save. The keyword arguments are the
        agent's own reading of it, as the extractor gives them; an unknown or
        missing ``stated`` is an inference."""
        from flowly.memory import gate
        from flowly.memory.dreamer import is_automation_session

        owner = []
        if session_key and not is_automation_session(session_key):
            try:
                owner = list(self.owner_messages_fn(session_key) or [])
            except Exception as exc:  # noqa: BLE001
                logger.warning(f"[memory-gov] owner message lookup failed: {type(exc).__name__}")
        try:
            rejected = [(i.id, i.text, at) for i, at in self.facade.gov.owner_rejected_items()]
            lookup_ok = True
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"[memory-gov] rejection lookup failed: {type(exc).__name__}")
            rejected, lookup_ok = [], False
        tools = ()
        if self.tool_names_fn is not None:
            try:
                tools = list(self.tool_names_fn() or ())
            except Exception:  # noqa: BLE001
                tools = ()
        verdict = gate.admit(
            gate.Proposal(text=content, origin=gate.ORIGIN_TOOL, quote=owner_quote or "",
                          stated=stated if stated in (gate.STATED, gate.INFERRED_VALUE) else gate.INFERRED_VALUE,
                          durability=durability or "lasting",
                          privacy_level=privacy_level if privacy_level in ("normal", "sensitive", "secret") else "normal",
                          about=about or "owner", from_agent=bool(from_agent),
                          valid_until=valid_until or "", tier=tier or "log", asked=asked is True),
            owner_messages=owner, rejected=rejected, tool_names=tools,
        )
        if not lookup_ok and verdict.decision == gate.ACTIVE:
            verdict.decision, verdict.reason = gate.REVIEW, "rejection_lookup_unavailable"
        verdict.quote = owner_quote or ""
        if verdict.decision == gate.DROP:
            try:
                self.facade.gov.log_gate_drop(reason=verdict.reason, text=content,
                                              origin=gate.ORIGIN_TOOL, quote=owner_quote or "",
                                              source_session=session_key or "",
                                              privacy_level=privacy_level)
            except Exception:  # noqa: BLE001 — the log is observability only
                pass
        return verdict

    def admit_fact(self, text: str, owner_quote: str, session_key: str, *,
                   privacy_level: str = "normal", valid_until: str = "", about: str = "owner"):
        """The gate's verdict on a knowledge-graph fact. Without the owner's
        quote it is the agent's working note: no evidence, nothing logged.
        ``valid_until`` is the agent's: the day an event the owner gave a
        date for ("attending → Lisbon conference on 20 February") is over."""
        from flowly.memory import gate

        if not (owner_quote or "").strip():
            return gate.Verdict(decision=gate.DROP, reason=gate.NO_EVIDENCE)
        return self.admit(text, owner_quote, session_key, stated=gate.STATED,
                          durability="lasting", privacy_level=privacy_level,
                          valid_until=valid_until, about=about or "owner")

    def said_by_owner(self, values: Sequence[str], session_key: str) -> str:
        """The owner's own sentence, in their last messages, that names every
        one of ``values`` and reads as a statement: the quote for a graph fact
        the agent added without one ("eşimin adı Ayşe" for wife → Ayşe).
        Empty when they said no such thing."""
        from flowly.memory import gate
        from flowly.memory.dreamer import is_automation_session

        wanted = [gate.fold(v) for v in values if len(gate.fold(v)) >= 3]
        if not wanted or not session_key or is_automation_session(session_key):
            return ""
        try:
            owner = list(self.owner_messages_fn(session_key) or [])
        except Exception:  # noqa: BLE001 — no evidence, no quote
            return ""
        for message in reversed(owner[-3:]):
            for sentence in re.findall(r"[^.!?\n]+[.!?]?", gate.owner_words(message.text)):
                folded = gate.fold(sentence)
                # A question names the thing too ("eşimin adı Ayşe mi?"),
                # without saying it is so.
                if all(v in folded for v in wanted) and not sentence.rstrip().endswith("?"):
                    return sentence.strip()
        return ""

    #: Why a call's note was not kept, in words the voice assistant can pass on.
    _VOICE_REASONS = {
        "secret_not_kept": ("passwords and keys are never kept in memory; the agent keeps them "
                            "in its vault when the owner gives them in a chat"),
        "about_the_agent": "it names the agent's own tools, which is the agent's know-how, not something about the owner",
        "not_lasting": "that day is already over",
        "quote_does_not_support": "a number in it is not one the owner said",
        "rejected_before": "the owner removed this from memory before",
        "empty": "the note is empty",
    }

    def voice_note(self, content: str, *, about: str = "owner", durability: str = "lasting",
                   valid_until: str = "") -> str:
        """A note the voice assistant wrote in a call because the owner said
        it out loud: memory at once, as in a chat, with no card asking for
        their yes (2026-12-13, Hakan: a plain spoken fact must not be asked
        about). The voice assistant saves only what the owner asks it to or a
        lasting fact they share, so a note is the owner asking: kept even when
        it is one day's news or about the agent's setup, with its end
        (2026-12-14, Hakan: "bunu hatırla" is never refused). Its reading
        (``about``, ``durability``, ``valid_until``) decides how long. A
        password, a note naming the agent's own tools and an injected note
        still never become memory at once; a removal holds against words said
        before it, and a call's words are said now."""
        import time

        from flowly.memory import gate

        content = (content or "").strip()
        if not content:
            return f"Not saved: {self._VOICE_REASONS['empty']}."
        tools = ()
        if self.tool_names_fn is not None:
            try:
                tools = list(self.tool_names_fn() or ())
            except Exception:  # noqa: BLE001
                tools = ()
        try:
            rejected = [(i.id, i.text, at) for i, at in self.facade.gov.owner_rejected_items()]
        except Exception:  # noqa: BLE001 — a call's words are said now, after any removal
            rejected = []
        # The note is the owner's spoken words as the call heard them.
        verdict = gate.admit(
            gate.Proposal(text=content, origin=gate.ORIGIN_TOOL, quote=content, stated=gate.STATED,
                          about=about or "owner", durability=durability or "lasting",
                          valid_until=valid_until or "", asked=True),
            owner_messages=[gate.OwnerMessage(id="", text=content, timestamp=time.time())],
            rejected=rejected, tool_names=tools)
        if verdict.decision == gate.DROP:
            try:
                self.facade.gov.log_gate_drop(
                    reason=verdict.reason, text="" if verdict.reason == gate.SECRET else content, origin="voice")
            except Exception:  # noqa: BLE001
                pass
            return f"Not saved: {self._VOICE_REASONS.get(verdict.reason, 'it was not kept')}."
        kept = (verdict.text or content).strip()
        if self.already_known(kept, ""):
            return "Rejected: memory says this already."
        item = self.facade.ingest_append(kept, source_session="voice", verdict=verdict, kind="preference")
        if item is None:
            return "Rejected: memory says this already."
        if item.status != "active":
            return "Saved for the owner's review: it becomes memory once they accept it."
        if verdict.valid_to:
            return f"Remembered until {verdict.valid_to[:10]}: {kept}"
        return f"Remembered: {kept}"

    # -- update and forget ----------------------------------------------------

    def _recall_items(self, statuses: Sequence[str] = (STATUS_ACTIVE,)) -> list:
        from flowly.memory.recall import RecallItem

        return [
            RecallItem(id=i.id, text=" ".join((i.text or "").split()), kind=i.kind, tier=i.tier or "log",
                       durability=i.durability or "lasting", updated_at=i.updated_at or "",
                       ref_kind=i.ref_kind or "inline")
            for status in statuses for i in self.facade.gov.list_items(status=status)
            if i.privacy_level != "secret"
        ]

    def related(self, text: str, *, exclude: Sequence[str] = ()) -> list:
        """Active memories that speak of the same thing as ``text``."""
        from flowly.memory.recall import related

        try:
            return related(self._recall_items(), text, k=3, exclude=exclude)
        except Exception as exc:  # noqa: BLE001 — a hint, never a failure
            logger.debug(f"[memory-gov] related lookup failed: {type(exc).__name__}")
            return []

    def _owner_said(self, owner_quote: str, session_key: str) -> bool:
        from flowly.memory import gate
        from flowly.memory.dreamer import is_automation_session

        if not session_key or is_automation_session(session_key):
            return False
        try:
            owner = list(self.owner_messages_fn(session_key) or [])
        except Exception:  # noqa: BLE001 — no evidence
            return False
        return gate.find_quote(owner_quote, owner) is not None

    def replace(self, old_id: str, new_id: str) -> str:
        """``new_id`` takes ``old_id``'s place; returns the replaced text
        ("" when it could not be replaced)."""
        old = self.facade.gov.get_item(old_id)
        if old is None or old.status not in (STATUS_ACTIVE, "stale"):
            return ""
        try:
            self.facade.replace(old_id, new_id)
        except GovernanceError as exc:
            logger.debug(f"[memory-gov] replace refused: {exc}")
            return ""
        return "(secret)" if old.privacy_level == "secret" else old.text

    def forget(self, session_key: str, owner_quote: str, *, memory_id: str = "", query: str = "",
               replaced_by: str = "") -> str:
        """The body of ``memory_forget``: only on the owner's own words."""
        from flowly.memory.recall import related

        if not self._owner_said(owner_quote, session_key):
            return ("Not forgotten: owner_quote is not the owner's words in this conversation. "
                    "Only the owner retires a memory; quote them exactly.")
        gov = self.facade.gov
        if memory_id:
            target = gov.get_item(memory_id)
            if target is None or target.status not in (STATUS_ACTIVE, STATUS_NEEDS_REVIEW):
                return f"Not forgotten: {memory_id} is not a current memory."
        elif query:
            # Words that only start alike must never retire a memory.
            found = related(self._recall_items((STATUS_ACTIVE, STATUS_NEEDS_REVIEW)), query, k=4,
                            exclude=[replaced_by] if replaced_by else (), exact_forms=True)
            if not found:
                return "Not forgotten: no memory matches. Nothing was changed."
            if len(found) > 1:
                listing = "; ".join(f'[{i.id}] "{i.text}"' for i in found)
                return f"Several memories match, nothing was changed. Call again with memory_id: {listing}"
            target = gov.get_item(found[0].id)
        else:
            return "Not forgotten: give memory_id or query."
        shown = "(secret)" if target.privacy_level == "secret" else target.text
        if replaced_by:
            if not self.replace(target.id, replaced_by):
                return (f"Not replaced: {replaced_by} is not an active memory. Save the new statement "
                        "with memory_append first, then pass its id.")
            return f'Replaced: "{shown}" left memory; the new one stands in its place.'
        self.facade.reject(target.id, reason="owner_asked_in_chat")
        self.facade._summary_dirty = True
        self.facade.mark_dirty()
        return f'Forgotten: "{shown}". The owner can bring it back from the Memory page.'

    def already_known(self, content: str, owner_quote: str) -> Optional[str]:
        """The id of an active memory that already says this (the same words,
        or another wording of the same owner line), touched as seen again."""
        from flowly.memory.gate import duplicate_of

        try:
            active = self.facade.gov.list_items(status=STATUS_ACTIVE)
        except Exception as exc:  # noqa: BLE001 — the save goes on; ingest dedupes again
            logger.warning(f"[memory-gov] duplicate lookup failed: {type(exc).__name__}")
            return None
        same = duplicate_of(content, owner_quote, [(i.id, i.text, i.evidence_quote) for i in active])
        if same is not None:
            self.facade.gov.touch_seen(same)
        return same

    def record(self, content: str, verdict, *, session_key: str, kind: str = "fact",
               privacy_level: str = "normal"):
        return self.facade.ingest_append(content, source_session=session_key or "",
                                         verdict=verdict, kind=kind, privacy_level=privacy_level)


def kg_fact_text(subject: str, predicate: str, obj: str) -> str:
    """A graph triple as the memory sentence governance keeps for it."""
    return f"{subject.strip()} {predicate.replace('_', ' ').strip()} {obj.strip()}".strip()


def fact_sentence(params: dict) -> str:
    """The memory sentence for a graph add: the agent's own full sentence in
    the owner's words when it gave one, else the triple spelled out."""
    sentence = " ".join(str(params.get("sentence") or "").split())
    if sentence:
        return sentence
    return kg_fact_text(str(params.get("subject") or ""), str(params.get("predicate") or ""),
                        str(params.get("object") or ""))


def session_owner_messages(session, pending: dict | None = None) -> list:
    """The owner's messages in a session, newest last, as gate evidence.

    ``pending`` is the owner's message of the turn being answered: the session
    stores it only when the turn ends, so without it a save the owner asked
    for in that very message ("always answer short") has nothing to stand on.
    """
    from datetime import datetime

    from flowly.memory.gate import OwnerMessage

    messages = list(getattr(session, "messages", []) or [])
    if pending and not any(m is pending or m == pending for m in messages[-4:]):
        messages.append(pending)
    out = []
    from flowly.session.origin import is_owner_row

    for index, message in enumerate(messages):
        if not is_owner_row(message):
            continue  # a report, notice, trigger or voice note is not the owner speaking
        content = message.get("content")
        if isinstance(content, list):  # multimodal parts
            content = " ".join(str(p.get("text", "")) for p in content
                               if isinstance(p, dict) and p.get("text")).strip()
        if not isinstance(content, str) or not content.strip():
            continue
        try:
            ts = datetime.fromisoformat(str(message.get("timestamp"))).timestamp()
        except (TypeError, ValueError):
            ts = 0.0
        ident = str(message.get("event_id") or message.get("id") or f"m{index}")
        out.append(OwnerMessage(id=ident, text=content, timestamp=ts))
    return out[-60:]


def mirror_tool_write(facade: MemoryGovernance, tool_name: str, params: dict, result: str,
                      *, source_session: str = "", auto_activate: bool = True,
                      governor: Optional["AppendGovernor"] = None) -> None:
    """Mirror one successful memory tool call into governance (the agent's
    post_tool_call hook). memory_append records a note; knowledge_graph add
    records the fact; invalidate retires the facts it closed."""
    if tool_name == "memory_append":
        # A governed memory_append records itself through AppendGovernor. Only
        # an ungoverned one (a tool built without a governor) lands here, and
        # with no evidence behind it, it waits for the owner's review.
        if (result or "").startswith(LEGACY_APPEND_RESULT):
            facade.ingest_append(params.get("content", ""), source_session=source_session,
                                 auto_activate=False)
    elif tool_name == "knowledge_graph" and params.get("action") == "add":
        match = re.search(r"id:\s*(t_[^)\s]+)", result or "")
        if match:  # no id: the add failed, nothing to record
            privacy = str(params.get("privacy_level") or "normal")
            verdict = None
            if governor is not None:  # the gate decides, on the owner's word
                quote = str(params.get("owner_quote") or "").strip()
                if not quote:  # the agent left it out: did the owner just say it?
                    quote = governor.said_by_owner([str(params.get("object") or "")], source_session)
                verdict = governor.admit_fact(
                    fact_sentence(params),
                    quote, source_session, privacy_level=privacy,
                    valid_until=str(params.get("valid_until") or ""),
                    about=str(params.get("about") or "owner"),
                )
            facade.ingest_kg_fact(params.get("subject", ""), params.get("predicate", ""),
                                  params.get("object", ""), match.group(1),
                                  source_session=source_session, auto_activate=auto_activate,
                                  verdict=verdict, privacy_level=privacy,
                                  sentence=str(params.get("sentence") or "") if verdict is not None else "")
    elif tool_name == "knowledge_graph" and params.get("action") == "invalidate":
        _, _, listed = (result or "").partition("ids:")
        if (result or "").startswith("Invalidated:") and listed:
            facade.retire_kg_facts(_TRIPLE_ID.findall(listed))


def open_memory_governance(state_dir: Path, workspace: Path, *,
                           governance_db: Path | None = None,
                           kg_path: Path | None = None) -> MemoryGovernance:
    """The governance facade every surface uses (the agent, the memory panel's
    RPCs, the CLI), wired to the knowledge graph so supersede, reject, stale
    and undo keep governed facts and their triples in agreement."""
    from flowly.agent.memory import MemoryStore
    from flowly.memory.governance import GovernanceStore
    from flowly.memory.kg_mirror import SqliteKGMirror

    graph = kg_path or state_dir / "knowledge_graph.sqlite3"
    store = GovernanceStore(governance_db or state_dir / "memory_governance.sqlite3")

    def kg_summary() -> str:
        """The graph as memory states it: a triple whose governed fact is not
        active (rejected, superseded, stale, waiting for review) is left out,
        as a call's memory leaves it out."""
        try:
            if graph.exists():
                from flowly.memory.knowledge_graph import KnowledgeGraph
                facts = [i for i in store.list_items(ref_kind="kg_triple") if i.ref_id]
                live = {i.ref_id for i in facts if i.status == STATUS_ACTIVE}
                withheld = {i.ref_id for i in facts if i.status != STATUS_ACTIVE}
                return KnowledgeGraph(str(graph)).summary(max_entities=20, exclude_triple_ids=withheld - live)
        except Exception:  # noqa: BLE001 — a summary never blocks memory
            pass
        return ""

    return MemoryGovernance(
        store,
        memory_store=MemoryStore(workspace),
        kg_mirror=SqliteKGMirror(str(graph)),
        kg_summary_fn=kg_summary,
        kg_path=str(graph),
    )
