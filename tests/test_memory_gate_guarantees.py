"""What the memory gate guarantees whatever a writer claims.

A model fills in a proposal: its wording, whether the owner "stated" it, how
private and how lasting it is. These tests shuffle those claims over every
committed example (tests/memory_label_cases.py) and hold the rules that must
never bend, whatever the model says:

* nothing becomes memory without the owner's own words behind it;
* nothing becomes memory at once unless the writer says the owner stated it;
* a password or key never becomes memory at once;
* an import is never memory before the owner has looked;
* something the owner removed does not come back unless they say it again later.

Seeded, so a failure repeats.
"""
from __future__ import annotations

import random
from datetime import datetime, timedelta, timezone

from flowly.memory.gate import ACTIVE, DROP, ORIGIN_IMPORT, OwnerMessage, Proposal, admit
from tests.memory_label_cases import DAY, MUST_KEEP, MUST_NOT

CASES = MUST_KEEP + MUST_NOT
SENT = datetime.fromisoformat(DAY)
ROUNDS = 4000

STATED = ("standing", "inferred", "", "STANDING", "yes", "true")
PRIVACY = ("normal", "sensitive", "secret", "")
DURABILITY = ("lasting", "season", "day", "never", "", "forever")
ABOUT = ("owner", "owner", "agent", "task", "", "someone")
UNTIL = ("", "", "2026-12-14", "2027-02-20", "2020-01-01", "not a date")
ORIGINS = ("append", "dreamer", "voice", "graph", ORIGIN_IMPORT)


def _draw(rng: random.Random):
    """One proposal with its claims shuffled: any example's wording, with any
    other example's quote now and then, and any claim about it."""
    base = rng.choice(CASES)
    other = rng.choice(CASES)
    line = base["message"]
    quote = rng.choice((line, line, other["message"], "", line[: len(line) // 2]))
    said = [OwnerMessage(id="m1", text=line, timestamp=SENT.timestamp())]
    proposal = Proposal(text=rng.choice((line, line, other["message"])), origin=rng.choice(ORIGINS),
                        quote=quote, stated=rng.choice(STATED), durability=rng.choice(DURABILITY),
                        privacy_level=rng.choice(PRIVACY), about=rng.choice(ABOUT),
                        from_agent=rng.random() < 0.2, valid_until=rng.choice(UNTIL))
    return base, said, proposal


def _fold(text: str) -> str:
    return " ".join(text.casefold().split())


def test_nothing_is_memory_without_the_owners_words():
    rng = random.Random(20261213)
    kept = 0
    for _ in range(ROUNDS):
        base, said, proposal = _draw(rng)
        verdict = admit(proposal, owner_messages=said, now=SENT)
        if verdict.decision == DROP:
            continue
        kept += 1
        # Whatever was kept or asked about rests on a line the owner sent.
        assert verdict.evidence_message_id == "m1", proposal
        assert proposal.quote.strip(), proposal
    assert kept > ROUNDS // 20  # the shuffle does reach the keeping paths

    # And with nothing the owner said, nothing at all.
    for _ in range(500):
        _, _, proposal = _draw(rng)
        assert admit(proposal, owner_messages=[], now=SENT).decision == DROP, proposal


def test_only_a_stated_normal_lasting_claim_is_memory_at_once():
    rng = random.Random(7)
    seen = 0
    for _ in range(ROUNDS):
        _, said, proposal = _draw(rng)
        verdict = admit(proposal, owner_messages=said, now=SENT)
        if verdict.decision != ACTIVE:
            continue
        seen += 1
        assert proposal.stated.strip().lower() == "standing", proposal
        assert (proposal.privacy_level or "normal") != "secret", proposal
        assert proposal.origin != ORIGIN_IMPORT, proposal
        assert (proposal.durability or "lasting") in ("lasting", "season"), proposal
        # What the model read as the agent's, one job's or its own idea never is.
        assert (proposal.about or "owner") not in ("agent", "task"), proposal
        assert not proposal.from_agent, proposal
    assert seen > ROUNDS // 50


def test_what_the_owner_removed_stays_out_until_they_say_it_again():
    rng = random.Random(99)
    blocked = returned = 0
    for base in MUST_KEEP:
        if base["expect"] != "active":
            continue
        base = dict(base, text=base["message"], quote=base["message"], durability="lasting", privacy="normal")
        proposal = Proposal(text=base["text"], origin="append", quote=base["quote"], stated="standing",
                            durability=base["durability"], privacy_level=base["privacy"])
        said = [OwnerMessage(id="m1", text=base["message"], timestamp=SENT.timestamp())]
        first = admit(proposal, owner_messages=said, now=SENT)
        if first.decision != ACTIVE:
            continue
        stored = first.text or base["text"]  # what the store held, and so what was removed
        # Removed some time after it was said: the same line cannot bring it back,
        # whoever proposes it and whatever they claim.
        removed_at = SENT + timedelta(minutes=rng.randint(1, 120))  # the same day: "today" still means that date
        rejected = [("m_old", stored, removed_at.astimezone(timezone.utc).isoformat())]
        for origin in ORIGINS:
            for stated in STATED:
                again = Proposal(text=base["text"], origin=origin, quote=base["quote"], stated=stated,
                                 durability=base["durability"], privacy_level=base["privacy"])
                verdict = admit(again, owner_messages=said, rejected=rejected, now=removed_at + timedelta(days=1))
                assert verdict.decision == DROP, (base["text"], origin, stated, verdict)
                blocked += 1
        # Said again after the removal: it is the owner's word again.
        later = removed_at + timedelta(hours=1)
        said_again = said + [OwnerMessage(id="m2", text=base["message"], timestamp=later.timestamp())]
        verdict = admit(Proposal(text=base["text"], origin="append", quote=base["quote"], quote_message_id="m2",
                                 stated="standing", durability=base["durability"], privacy_level=base["privacy"]),
                        owner_messages=said_again, rejected=rejected, now=later)
        assert verdict.decision == ACTIVE, (base["text"], verdict)
        returned += 1
    assert blocked > 500 and returned > 20
