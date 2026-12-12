"""One message the extractor cannot read must not stop memory for good.

A failed part keeps the watermark so it is tried again, which is right for a
provider that is down. But an owner message too large for any prompt (a long
paste) failed the same way every pass, and every message after it waited
behind it forever."""
from __future__ import annotations

from flowly.memory.dreamer import ExtractionError, MemoryDreamerService, MessageRow
from flowly.memory.extractor import _render_line
from flowly.memory.governance import GovernanceStore


def _row(i: int, text: str) -> MessageRow:
    return MessageRow(id=i, session_key="chat:1", role="user", content=text, timestamp=float(i))


class _Rows:
    def __init__(self, rows):
        self.rows = rows

    def read_since(self, watermark, limit):
        return [r for r in self.rows if r.id > watermark][:limit]


class _FailsOn:
    """Fails whenever the part holds message ``bad``; reads one message a part."""

    def __init__(self, bad: int):
        self.bad, self.seen = bad, []

    def fit(self, delta):
        return 1

    def extract(self, part, known=(), profile=""):
        if any(m.id == self.bad for m in part):
            raise ExtractionError("context length exceeded")
        self.seen.extend(m.id for m in part)
        return []


def test_a_huge_owner_message_is_shortened_in_the_prompt():
    line = _render_line(_row(1, "masam 25 mm. " + "x" * 200_000 + " sonunda bunu hatırla"))
    assert len(line) < 10_000
    assert "masam 25 mm" in line and "sonunda bunu hatırla" in line


def test_a_part_that_keeps_failing_is_passed_after_three_tries(tmp_path):
    gov = GovernanceStore(tmp_path / "gov.sqlite3")
    extractor = _FailsOn(bad=2)
    dreamer = MemoryDreamerService(gov, _Rows([_row(1, "a"), _row(2, "b"), _row(3, "c")]), extractor)
    now = [0.0]
    dreamer._clock = lambda: now[0]

    for _ in range(3):
        dreamer.run()
    assert extractor.seen == [1]  # held for retry: the provider may just be down

    now[0] = 2 * 3600.0
    dreamer.run()
    assert extractor.seen == [1]  # an afternoon's outage costs nothing

    now[0] = 7 * 3600.0
    dreamer.run()
    assert extractor.seen == [1, 3]  # the stuck message no longer blocks the rest


def test_a_part_that_recovers_starts_its_count_again(tmp_path):
    gov = GovernanceStore(tmp_path / "gov.sqlite3")
    extractor = _FailsOn(bad=1)
    dreamer = MemoryDreamerService(gov, _Rows([_row(1, "a"), _row(2, "b")]), extractor)
    dreamer.run()
    dreamer.run()
    extractor.bad = None  # the provider is back
    dreamer.run()
    assert extractor.seen == [1, 2]
