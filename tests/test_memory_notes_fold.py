"""On the first start after the update, the agent's old notes in MEMORY.md
give way to governance.

memory_append wrote each save twice: a stamped note in MEMORY.md and a
governed item. Clearing or rejecting the item left the note in the file
(hidden from the prompt by extra code, but read_file and memory search still
found it). Saves now go to governance only; the old notes whose governed copy
exists leave the file once, and the generated block states the active ones."""
from __future__ import annotations

import pytest

from flowly.memory.cleanup import NOTES_FLAG, fold_tool_notes_once
from flowly.memory.coordinator import open_memory_governance
from flowly.memory.summary import SENTINEL_START


@pytest.fixture
def mg(tmp_path):
    (tmp_path / "workspace" / "memory").mkdir(parents=True)
    return open_memory_governance(tmp_path, tmp_path / "workspace")


def _old_file(mg):
    kept = mg.gov.add_item(kind="preference", text="Prefers short answers.", status="active",
                           ref_kind="memory_md")
    gone = mg.gov.add_item(kind="fact", text="Desktop path is /Users/someone/Desktop.",
                           status="needs_review", ref_kind="memory_md")
    mg.gov.transition(gone.id, "rejected", actor="user", reason="owner_rejected")
    mg.refresh()
    block = mg.memory_store.read_long_term()
    text = ("The studio is on the 3rd floor.\n\n"
            "<!-- 2026-12-01 10:00 -->\nPrefers short answers.\n\n"
            "<!-- 2026-12-02 11:00 -->\nDesktop path is /Users/someone/Desktop.\n\n"
            "<!-- 2026-12-03 12:00 -->\nA note from before governance.\n\n" + block)
    mg.memory_store.memory_file.write_text(text, encoding="utf-8")
    return kept, gone, text


def test_old_notes_with_a_governed_copy_leave_the_file_once(mg):
    kept, gone, before = _old_file(mg)

    assert fold_tool_notes_once(mg) == 2

    text = mg.memory_store.read_long_term()
    manual = text[:text.index(SENTINEL_START)]
    assert "Prefers short answers." not in manual
    assert "Desktop path" not in text
    assert "The studio is on the 3rd floor." in manual
    assert "A note from before governance." in manual
    assert text.count("Prefers short answers.") == 1  # stated by the block
    [backup] = list(mg.memory_store.memory_file.parent.glob("MEMORY.md.before-update-*"))
    assert backup.read_text(encoding="utf-8") == before
    assert mg.gov.get_meta(NOTES_FLAG) == "2"
    assert fold_tool_notes_once(mg) == 0


def test_a_file_with_no_old_notes_is_left_as_it_is(mg):
    mg.memory_store.memory_file.write_text("The studio is on the 3rd floor.\n", encoding="utf-8")
    assert fold_tool_notes_once(mg) == 0
    assert mg.memory_store.read_long_term() == "The studio is on the 3rd floor.\n"
    assert not list(mg.memory_store.memory_file.parent.glob("MEMORY.md.before-update-*"))
