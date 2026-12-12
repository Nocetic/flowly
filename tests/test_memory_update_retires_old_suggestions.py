"""On the first start after the update, the old pending suggestions go.

Before the gate, the dreamer queued guesses with no owner words behind them
("Hakan 3B baskı yapıyor…"). The new review sheet would open with them first.
They were never accepted, so they leave once, as stale (not rejected: the
same fact said plainly later is still welcome)."""
from __future__ import annotations

import sqlite3

from flowly.memory.governance import (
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
    guess = gov.add_item(kind="preference", text="3B baskı yapıyor", status=STATUS_NEEDS_REVIEW)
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
