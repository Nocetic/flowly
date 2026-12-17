"""One matcher for every place memory is looked up without a model: the
per-turn search, ``memory_search``, ``memory_recall``, a call's memory
search, "which memory did the owner mean?" and "does this replace something
I remember?".

It knows no language. Two words are one word when one is the other with a
short ending added ("yazıcım" / "yazıcı", "printers" / "printer"): many
languages keep the meaning at the start of a word. Synonyms, the other
language's word and words for the same subject are a model's job; with the
whole memory in every prompt the agent itself sees them.
"""

from __future__ import annotations

from functools import lru_cache

from flowly.memory.gate import fold

_ROOT = 4        # shortest shared beginning that counts as one word
_TAIL = 2        # how much longer the shorter word may run past it
_MIN_WORD = 3    # shorter words carry grammar, not what a text is about


@lru_cache(maxsize=20_000)
def keys(word: str) -> frozenset[str]:
    """The forms a (folded) word is compared by: itself. Kept so callers
    can index words without knowing how they are compared."""
    return frozenset({word})


def same_word(a: str, b: str) -> bool:
    """Two forms of one word: one is the other with a short ending ("yazıcım"
    and "yazıcı", "printers" and "printer"). Not "istasyon" and "İstanbul"."""
    if a == b:
        return True
    if a[:1].isdigit() or b[:1].isdigit():
        return False
    n = 0
    for x, y in zip(a, b):
        if x != y:
            break
        n += 1
    return n >= _ROOT and n >= min(len(a), len(b)) - _TAIL


def things(word: str) -> frozenset[int]:
    """No synonym table: kept for callers, always empty."""
    return frozenset()


def subjects(word: str) -> frozenset[int]:
    """No subject table: kept for callers, always empty."""
    return frozenset()


def terms(text: str) -> set[str]:
    """The words of a text that can say what it is about, folded."""
    return {w for w in fold(text).split() if w[0].isdigit() or len(w) >= _MIN_WORD}


def overlap(query_terms: set[str], text: str) -> float:
    """How many of a query's words a text holds, each counted once."""
    words = terms(text)
    if not words or not query_terms:
        return 0.0
    return float(sum(1 for q in query_terms if any(same_word(q, w) for w in words)))
