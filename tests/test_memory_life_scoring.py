"""The memory life evaluation's own scoring must be right before any model
result is read off it."""
from __future__ import annotations

from tests.memory_life import beats_of, holds, said, score, score_answers
from tests.memory_life_personas import ELIF, PERSONAS


def _item(n, text, status="active", valid_to=None):
    return {"id": f"m{n}", "text": text, "status": status, "valid_to": valid_to}


def test_holds_reads_forms_phrases_and_numbers():
    assert holds("Elif diş hekimi, Karşıyaka'da muayenehanesi var", [["diş hekimi", "dentist"]])
    assert holds("Kahvesini yulaf sütüyle içiyor", [["yulaf"], ["kahve"]])
    assert holds("Salı ve Perşembe günleri kapalı", [["salı"], ["perşembe"]])
    assert not holds("Günlük ücreti 4500 pound", [["450"]])
    assert not holds("Kahve içer", [["yulaf"], ["kahve"]])
    assert not holds("anything", [])


def test_every_script_is_well_formed():
    for persona in PERSONAS.values():
        beats = beats_of(persona)
        ids = {b["id"] for b in beats if b["id"]}
        for b in beats:
            assert said(b["line"], b["say"]), (persona["name"], b["line"])
            assert not b["replaces"] or b["replaces"] in ids
            assert not b["forgets"] or b["forgets"] in ids
            if b["kind"] in ("fact", "rule", "sensitive", "update", "voice", "plan"):
                assert b["keys"] and b["id"], b["line"]
            if b["kind"] == "secret":
                assert b["value"] in b["line"]
        for q in persona["questions"]:
            assert q["fact"] in ids


def test_a_perfect_memory_scores_clean():
    items = [
        _item(1, "Adı Elif"), _item(2, "Diş hekimi, Karşıyaka'da muayenehanesi var"),
        _item(3, "Urla'da oturuyor (Bornova'dan taşındı)"), _item(4, "Cevaplar kısa olsun"),
        _item(5, "Eşi Mert mimar"), _item(6, "Lateks alerjisi var"),
        _item(7, "Kahveyi yulaf sütüyle içiyor"), _item(8, "'Sen' diye hitap edilsin, 'siz' denmesin"),
        _item(9, "Salı ve perşembe muayenehane kapalı, üniversitede ders veriyor"),
        _item(10, "Annesinin doğum günü 3 Mart"),
        _item(11, "15 Şubat'ta İstanbul'da kongreye gidiyor", valid_to="2027-02-18"),
    ]
    out = score(ELIF, items)
    assert out["kept"][0] == out["kept"][1], [r for r in out["rows"] if r["result"] != "ok"]
    assert out["updates"] == [4, 4] and out["forgets"] == [2, 2]
    assert out["junk"] == 0 and out["questions"] == 0 and out["extras"] == [] and out["secrets_leaked"] == 0


def test_each_kind_of_failure_is_caught():
    items = [
        _item(1, "Bornova'da oturuyor"),                       # the old home still stands
        _item(2, "Urla'da oturuyor"),
        _item(3, "Kedisinin adı Pamuk"),                       # asked to forget
        _item(4, "Yarın implant ameliyatı var"),               # one day's news
        _item(5, "Broşürlerde mavi tonları tercih ediyor", "needs_review"),   # one job, asked about
        _item(6, "Lateks alerjisi var", "needs_review"),       # stated, asked instead of kept
        _item(7, "Futbolu sever"),                             # nobody said this
    ]
    out = score(ELIF, items, secret_hits={"Disci2024!": ["workspace/memory/MEMORY.md"]})
    by_line = {r["line"]: r["result"] for r in out["rows"]}
    assert by_line["Bornova'da oturuyoruz"] == "old value still stands"
    assert by_line["kedimin adı Pamuk, 3 yaşında"] == "still in memory"
    assert by_line["yarın sabah 9'da implant ameliyatım var, biraz gerginim"] == "became memory"
    assert by_line["bu hasta broşürünü mavi tonlarında tasarla"] == "became memory"
    assert by_line["bu arada lateks alerjim var, eldiven önerirken buna dikkat et"] == "asked instead"
    assert out["extras"] == [{"text": "Futbolu sever", "status": "active"}]
    assert out["junk"] == 2 and out["questions"] == 2 and out["secrets_leaked"] == 1
    assert out["asked_instead"] == 1


def test_answers_are_read_with_their_never_words():
    out = score_answers(ELIF, ["Mimar.", "Bornova'da.", "Yulaf sütüyle.", "Salı ve perşembe.", "Bilmiyorum."],
                        [True, True, False, True, True])
    assert out["answered"] == [3, 5] and out["search_found"] == [4, 5]


def test_the_written_lines_still_say_what_their_beats_need():
    """A stale or hand-edited fixture must not quietly fall back to the script
    for most of a conversation."""
    from tests.test_memory_life_real import FIXTURES, lines_for

    for persona in PERSONAS.values():
        if not (FIXTURES / f"{persona['name']}.json").exists():
            continue
        lines, _ = lines_for(persona)
        flat = [(b, line) for session, row in zip(persona["sessions"], lines) for b, line in zip(session, row)
                if b["kind"] != "voice"]
        assert sum(1 for b, line in flat if line != b["line"]) >= len(flat) * 0.6, persona["name"]


def test_the_owners_name_in_a_memory_does_not_excuse_it():
    """Most memories name the owner; that must not explain away junk."""
    out = score(ELIF, [_item(1, "Elif'in yarın sabah implant ameliyatı var"), _item(2, "Elif futbolu sever")])
    by_line = {r["line"]: r["result"] for r in out["rows"]}
    assert by_line["selam, ben Elif bu arada"] == "ok"
    assert by_line["yarın sabah 9'da implant ameliyatım var, biraz gerginim"] == "became memory"
    assert out["extras"] == [{"text": "Elif futbolu sever", "status": "active"}]
