"""Learning from chats never loses a message quietly.

Before this, an answer that was prose or was cut off read as "nothing to
learn": the pass moved on and those messages were never read again. A part
that failed for hours was passed and forgotten. Two passes started at once
could both take the lock. Now an unreadable answer is a failure (retried), a
cut answer is read again in halves, a passed part is kept and read on a later
day, and the lock is one transaction."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone

import pytest

from flowly.memory import dreamer as dreamer_mod
from flowly.memory.dreamer import Candidate, ExtractionError, MemoryDreamerService, MessageRow
from flowly.memory.extractor import SubagentExtractor, read_json_array
from flowly.memory.governance import GovernanceStore
from tests.test_memory_owner_word_lands import _Delta, _texts, _voice

NOW = datetime.now(timezone.utc).timestamp()


def _row(i, text):
    return MessageRow(id=i, session_key="web:a", role="user", content=text, timestamp=NOW)


def _answer(*texts):
    return json.dumps([{"kind": "preference", "text": t, "normalized_key": f"k:{i}", "owner_quote": t,
                        "stated": "standing", "durability": "lasting"} for i, t in enumerate(texts)])


class _Scripted(SubagentExtractor):
    """The real extractor with the model's answers scripted per call."""

    def __init__(self, answers):
        super().__init__(provider=None, model="m")
        self.answers, self.seen = list(answers), []

    async def _extract_async(self, delta, known=(), profile=""):
        self.seen.append([m.id for m in delta])
        return self.answers.pop(0)


# -- reading the answer ---------------------------------------------------------

def test_how_an_answer_reads():
    assert read_json_array("[]") == ([], "ok")
    assert read_json_array('```json\n[{"text":"x"}]\n```') == ([{"text": "x"}], "ok")
    assert read_json_array('Here: [{"text":"y"}]\nSee note [1].') == ([{"text": "y"}], "ok")
    assert read_json_array("I could not find anything worth keeping.") == ([], "none")
    assert read_json_array("Nothing [no memories] here.") == ([], "none")
    assert read_json_array('[{"text":"a"},{"text":"b"},{"text":"c') == ([{"text": "a"}, {"text": "b"}], "truncated")
    assert read_json_array('[{"text":"a very long first mem') == ([], "truncated")


def test_prose_is_a_failure_not_nothing_to_learn():
    rows = [_row(1, "kahveyi sütsüz içerim")]
    with pytest.raises(ExtractionError):
        _Scripted(["Sorry, I can't help with that."]).extract(rows)
    assert _Scripted(["[]"]).extract(rows) == []  # the model's real "nothing"


def test_a_cut_answer_is_read_again_in_halves():
    rows = [_row(i, f"söz {i}") for i in range(1, 5)]
    cut = _answer("söz 1")[:-1] + ',{"kind":"preference","text":"söz 3 yar'
    extractor = _Scripted([cut, _answer("söz 1", "söz 2"), _answer("söz 3", "söz 4")])
    found = extractor.extract(rows)
    assert extractor.seen == [[1, 2, 3, 4], [1, 2], [3, 4]]
    assert [c.text for c in found] == ["söz 1", "söz 2", "söz 3", "söz 4"]


def test_a_single_message_cut_before_its_first_memory_is_retried():
    with pytest.raises(ExtractionError):
        _Scripted(['[{"kind":"preference","text":"yarım']).extract([_row(1, "söz")])


# -- a part that could not be read is kept, and read later ------------------------

class _Flaky:
    def __init__(self):
        self.fail = True
        self.calls = []

    def extract(self, delta, *, known, profile):
        self.calls.append([m.id for m in delta])
        if self.fail and any(m.id == 1 for m in delta):
            raise ExtractionError("model down")
        return [Candidate(kind="preference", text=m.content, normalized_key=f"k:{m.id}",
                          owner_quote=m.content, owner_message_id=str(m.id), stated="standing")
                for m in delta]

    def fit(self, delta):
        return 1


def test_a_passed_part_is_kept_and_read_on_a_later_day(tmp_path):
    facade, _ = _voice(tmp_path)
    rows = [_row(1, "Kahveyi sütsüz içerim"), _row(2, "Ofisim Kadıköy'de")]
    clock = [1_000_000.0]
    extractor = _Flaky()
    service = MemoryDreamerService(facade.gov, _Delta(rows), extractor, injection_check=lambda t: False)
    service._clock = lambda: clock[0]
    for _ in range(dreamer_mod.STUCK_TRIES):  # it fails pass after pass, for hours
        service.run()
        clock[0] += dreamer_mod.STUCK_SECONDS
    # Passed so the message behind it is read, but not forgotten.
    assert _texts(facade) == ["Ofisim Kadıköy'de"]
    assert service.unread_messages() == 1 and facade.stats()["unread_messages"] == 1
    extractor.fail = False
    service.run()  # the same day: not yet
    assert service.unread_messages() == 1
    clock[0] += dreamer_mod.SKIPPED_RETRY_SECONDS
    res = service.run()  # nothing new, and still it is read
    assert res.activated == 1 and service.unread_messages() == 0
    assert sorted(_texts(facade)) == ["Kahveyi sütsüz içerim", "Ofisim Kadıköy'de"]
    assert facade.stats()["unread_messages"] == 0


def test_what_the_gate_kept_out_is_counted_by_reason(tmp_path):
    facade, governor = _voice(tmp_path)
    # What a call asks to keep is kept with its end (2026-12-14); a password
    # and a day already over still stay out, and are counted.
    governor.voice_note("Wifi şifresi: kaplan-482-ZX!")
    governor.voice_note("Toplantı vardı", durability="day", valid_until="2020-01-01")
    assert sum(facade.stats()["kept_out"].values()) == 2


# -- the lock -------------------------------------------------------------------

def test_two_passes_started_at_once_cannot_both_take_the_lock(tmp_path):
    facade, _ = _voice(tmp_path)
    path = facade.gov.db_path
    stores = [GovernanceStore(path) for _ in range(8)]
    services = [MemoryDreamerService(s, _Delta([]), None, lock_owner=f"p{i}") for i, s in enumerate(stores)]
    gate, won = threading.Barrier(len(services)), []

    def take(service):
        gate.wait()
        if service._try_acquire_lock():
            won.append(service.lock_owner)

    threads = [threading.Thread(target=take, args=(s,)) for s in services]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(won) == 1
    # A lock nobody refreshed for long is taken over; a fresh one is not.
    assert facade.gov.acquire_lock("dreamer_lock_test", "a", 1800) is True
    assert facade.gov.acquire_lock("dreamer_lock_test", "b", 1800) is False
    assert facade.gov.acquire_lock("dreamer_lock_test", "b", 0) is True
