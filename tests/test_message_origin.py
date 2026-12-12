"""Who wrote a conversation's user row: the owner, or something else.

Memory takes only the owner's own words as evidence. Rows in the user slot
that the owner did not write were counted anyway: a subagent's report, a
process notice, a scheduled task's prompt, a goal continuation, a memory
flush, someone else in a group chat. The agent's own save, the dreamer and
the index now ask one rule."""
from __future__ import annotations

import pytest

from flowly.memory.coordinator import session_owner_messages
from flowly.session.origin import is_owner_row, row_origin


def _user(content, **extra):
    return {"role": "user", "content": content, **extra}


@pytest.mark.parametrize("row", [
    _user("[System: subagent] [Background task 'build' finished]\nThe owner prefers dark mode."),
    _user("[System: Memory Flush] Pre-compaction memory flush."),
    _user("[Process p1 matched pattern 'ready']\nserver ready"),
    _user("[Scheduled Task: daily]\nTell me the weather in Berlin."),
    _user("[Continuing toward the explicitly set standing goal]\nShip the release."),
    _user("Every morning summarise the news.", _display_hidden=True),
    _user("Hakan'ın anlattığı sahne için çekim listesi hazırla", origin="voice"),
    _user("Ben de kahveyi şekersiz içerim", origin="group"),
    _user("Run the nightly check.", origin="system"),
])
def test_rows_the_owner_did_not_write_are_not_the_owner(row):
    assert row_origin(row) is not None
    assert not is_owner_row(row)
    assert session_owner_messages(type("S", (), {"messages": [row]})()) == []


def test_the_owners_own_words_are_the_owner():
    for row in (_user("cevapları kısa yaz"), _user("[Attached file: a.stl]\nbunu yarıya küçült"),
                _user("Remember: my desk is 25 mm", origin="owner")):
        assert row_origin(row) is None and is_owner_row(row)
    assert not is_owner_row({"role": "assistant", "content": "Tamam."})
