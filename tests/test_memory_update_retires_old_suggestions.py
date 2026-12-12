"""On the first start after the update, the old pending suggestions go.

Before the gate, the dreamer queued guesses with no owner words behind them
("Hakan 3B baskı yapıyor…"). The new review sheet would open with them first.
They were never accepted, so they leave once, as stale (not rejected: the
same fact said plainly later is still welcome)."""
from __future__ import annotations

import sqlite3
import threading

from flowly.memory.governance import (
    ACTOR_DREAMER,
    STATUS_ACTIVE,
    STATUS_NEEDS_REVIEW,
    STATUS_STALE,
    GovernanceStore,
)

_FLAG = "retired_unquoted_suggestions"


def _as_before_the_update(path) -> None:
    """A store the old Core wrote: it never set the flag."""
    conn = sqlite3.connect(path)
    conn.execute("DELETE FROM memory_meta WHERE key = ?", (_FLAG,))
    conn.commit()
    conn.close()


def test_old_pending_suggestions_leave_once_and_the_rest_stays(tmp_path):
    path = tmp_path / "gov.sqlite3"
    gov = GovernanceStore(path)
    guess = gov.add_item(kind="preference", text="3B baskı yapıyor", status=STATUS_NEEDS_REVIEW,
                         actor=ACTOR_DREAMER, reason="extracted")
    quoted = gov.add_item(kind="preference", text="Penisilin alerjisi var", status=STATUS_NEEDS_REVIEW,
                          evidence_quote="penisilin alerjim var")
    kept = gov.add_item(kind="profile", text="Adı Hakan", status=STATUS_ACTIVE)
    gov.close()
    _as_before_the_update(path)

    gov = GovernanceStore(path)
    assert gov.get_item(guess.id).status == STATUS_STALE
    assert gov.get_item(quoted.id).status == STATUS_NEEDS_REVIEW
    assert gov.get_item(kept.id).status == STATUS_ACTIVE
    [entry] = gov.audit_log(guess.id)[-1:]
    assert entry.to_status == STATUS_STALE and "update" in entry.reason
    assert gov.owner_rejected_items() == []  # not a "no" from the owner
    gov.close()


def test_it_runs_only_once(tmp_path):
    path = tmp_path / "gov.sqlite3"
    GovernanceStore(path).close()
    gov = GovernanceStore(path)
    later = gov.add_item(kind="preference", text="sonradan gelen öneri", status=STATUS_NEEDS_REVIEW)
    gov.close()
    gov = GovernanceStore(path)
    assert gov.get_item(later.id).status == STATUS_NEEDS_REVIEW
    gov.close()


def test_only_the_dreamers_old_guesses_leave(tmp_path):
    """Imports the owner left for later, vault suggestions, items a thumbs-down
    sent back and sensitive ones held for a yes have no quote either: they are
    the owner's to decide, not old guesses."""
    path = tmp_path / "gov.sqlite3"
    gov = GovernanceStore(path)
    guess = gov.add_item(kind="preference", text="Kahve seviyor", status=STATUS_NEEDS_REVIEW,
                         actor=ACTOR_DREAMER, reason="extracted")
    imported = gov.add_item(kind="preference", text="Prefers metric units", status=STATUS_NEEDS_REVIEW,
                            reason="import:chatgpt")
    vault = gov.add_item(kind="fact", text="Works at Acme", status=STATUS_NEEDS_REVIEW,
                         ref_kind="obsidian_note", ref_id="note-1", reason="obsidian")
    demoted = gov.add_item(kind="preference", text="Likes jazz", status=STATUS_ACTIVE,
                           actor=ACTOR_DREAMER, reason="extracted")
    gov.transition(demoted.id, STATUS_NEEDS_REVIEW, reason="feedback_below_floor")
    gov.close()
    _as_before_the_update(path)

    gov = GovernanceStore(path)
    assert gov.get_item(guess.id).status == STATUS_STALE
    for item in (imported, vault, demoted):
        assert gov.get_item(item.id).status == STATUS_NEEDS_REVIEW
    gov.close()


def test_a_copy_of_the_store_is_kept_before_the_first_change(tmp_path):
    path = tmp_path / "gov.sqlite3"
    gov = GovernanceStore(path)
    guess = gov.add_item(kind="preference", text="Kahve seviyor", status=STATUS_NEEDS_REVIEW,
                         actor=ACTOR_DREAMER, reason="extracted")
    gov.close()
    _as_before_the_update(path)

    GovernanceStore(path).close()

    [backup] = list(tmp_path.glob("gov.sqlite3.before-update-*"))
    conn = sqlite3.connect(backup)
    assert conn.execute("SELECT status FROM memory_items WHERE id=?", (guess.id,)).fetchone()[0] == STATUS_NEEDS_REVIEW
    conn.close()


def test_no_copy_when_nothing_changes(tmp_path):
    path = tmp_path / "gov.sqlite3"
    GovernanceStore(path).close()
    _as_before_the_update(path)
    GovernanceStore(path).close()
    assert list(tmp_path.glob("gov.sqlite3.before-update-*")) == []


def test_two_processes_opening_a_new_store_at_once_do_not_fail(tmp_path):
    """The gateway and a CLI can open the same store for the first time together."""
    errors: list[BaseException] = []
    for run in range(5):
        path = tmp_path / f"gov-{run}.sqlite3"
        start = threading.Barrier(3)

        def open_it() -> None:
            try:
                start.wait()
                GovernanceStore(path).close()
            except BaseException as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=open_it) for _ in range(3)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    assert errors == []


def _dreamed(gov, text, *, why="mid_confidence_review", **kw):
    """A suggestion as the dreamer before the update queued it: created as a
    candidate, then moved to review in a second step."""
    item = gov.add_item(kind="preference", text=text, status="candidate",
                        actor=ACTOR_DREAMER, reason="extracted", **kw)
    gov.transition(item.id, STATUS_NEEDS_REVIEW, actor=ACTOR_DREAMER, reason=why)
    return item


def test_the_old_dreamers_two_step_guesses_leave_and_its_imports_stay(tmp_path):
    """The dreamer before the update queued in two steps, and an import went
    through the same dreamer (2026-12-12: a one-step seed hid both — the
    retire matched no real guess, and a real import would have looked like
    one)."""
    path = tmp_path / "gov.sqlite3"
    gov = GovernanceStore(path)
    guess = _dreamed(gov, "Kendi tasarladığı modelleri basıyor")
    imported = _dreamed(gov, "Prefers metric units", source_session="import:chatgpt:run1",
                        metadata={"source": "chatgpt", "import_run": "run1"})
    imported_no_session = _dreamed(gov, "Lives in Berlin", metadata={"source": "claude", "import_run": "run2"})
    sensitive = _dreamed(gov, "Hoşlandığı biri var", why="sensitive_requires_review")
    conflict = _dreamed(gov, "Lives in Munich", why="contradicts_active_fact")
    gov.close()
    _as_before_the_update(path)

    gov = GovernanceStore(path)
    assert gov.get_item(guess.id).status == STATUS_STALE
    for item in (imported, imported_no_session, sensitive, conflict):
        assert gov.get_item(item.id).status == STATUS_NEEDS_REVIEW, item.text
    gov.close()
