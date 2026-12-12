"""A past-conversation search finds the chat that holds most of its words.

Every word of a query had to appear in one message, so "reklam karar sokak 15
saniye seslendirme" missed the chat that said "sokakta, 15 saniye, Ece'nin
sesiyle", and the agent kept rephrasing (three and four search rounds for a
decision it could have found at once). When no message holds every word, the
search now returns the messages that hold the most of them, says so, and an
empty result says plainly that the conversation is likely not there.
"""

from __future__ import annotations

import json
import time

from flowly.agent.tools.session_search import SessionSearchTool
from flowly.session.indexer import SessionIndexer


def _msg(role: str, content: str) -> dict:
    return {"role": role, "content": content, "timestamp": time.time()}


def _index(tmp_path) -> SessionIndexer:
    idx = SessionIndexer(db_path=tmp_path / "idx.sqlite")
    idx.index_session("web:ad", [
        _msg("user", "İlk not reklamının v2'si bitti."),
        _msg("assistant", "Not aldım: sonraki reklamlar sokakta, 15 saniye, Ece'nin sesiyle."),
    ])
    idx.index_session("web:run", [
        _msg("user", "Bugün sahilde 8 km koştum."),
        _msg("assistant", "Tebrikler!"),
    ])
    return idx


def test_a_query_whose_words_no_single_message_holds_still_finds_the_closest(tmp_path):
    results = _index(tmp_path).search("reklam karar sokak 15 saniye seslendirme")
    assert [r["session_key"] for r in results][:1] == ["web:ad"]
    assert results[0].get("partial") is True


def test_a_query_every_word_of_which_matches_is_not_marked_partial(tmp_path):
    results = _index(tmp_path).search("reklam sokak")
    assert [r["session_key"] for r in results] == ["web:ad"]
    assert not results[0].get("partial")


def test_nothing_shared_finds_nothing(tmp_path):
    assert _index(tmp_path).search("pasaport vize başvurusu") == []


def test_the_tool_says_when_results_are_partial_and_when_nothing_is_there(tmp_path):
    tool = SessionSearchTool(_index(tmp_path))
    partial = json.loads(tool._discover("reklam karar sokak 15 saniye seslendirme", 5, ""))
    assert partial["count"] >= 1 and "some of the words" in partial["message"]
    empty = json.loads(tool._discover("pasaport vize başvurusu", 5, ""))
    assert empty["count"] == 0 and "likely not in past conversations" in empty["message"]


def test_a_hit_does_not_send_the_agent_scrolling_by_default(tmp_path):
    tool = SessionSearchTool(_index(tmp_path))
    found = json.loads(tool._discover("reklam sokak", 5, ""))
    assert "Answer from them when they are enough" in found["next_action"]
