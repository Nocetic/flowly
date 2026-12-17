"""End to end: a real extractor + dreamer pass remembers only what the owner said.

Kept apart from ``test_memory_gate.py`` and free of gate imports so it can run
against code from before the gate and show the old behaviour.
"""

from __future__ import annotations

import asyncio


class _Chunk:
    def __init__(self, content):
        self.content = content


class _Provider:
    def __init__(self, raw):
        self.raw = raw
        self.prompt = ""

    async def chat_stream(self, messages, **kwargs):
        self.prompt = messages[0]["content"]
        yield _Chunk(self.raw)


def test_agent_advice_in_a_real_pass_is_not_remembered(tmp_path):
    """Regression for the December review cards: the model scored the agent's
    own advice as an explicit, confident fact about the owner and it went
    straight into memory. It must not, however sure the model is."""
    from flowly.memory.dreamer import MemoryDreamerService, MessageRow
    from flowly.memory.extractor import SubagentExtractor
    from flowly.memory.governance import STATUS_ACTIVE, STATUS_NEEDS_REVIEW, GovernanceStore

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    rows = [
        MessageRow(id=1, session_key="web:a", role="user",
                   content="kobra x ile basacağım, ayarları sen söyle", timestamp=1.0),
        MessageRow(id=2, session_key="web:a", role="assistant",
                   content="Yüz detayı için 0,12 mm katman ve 3-4 duvar öneririm; "
                           "Sculta CLI'da ~ genişlemiyor, mutlak yol kullanıyorum.",
                   timestamp=2.0),
    ]

    class _DS:
        def __init__(self):
            self.n = 0

        def read_since(self, wm, limit):
            self.n += 1
            return rows if self.n == 1 else []

    provider = _Provider(
        '[{"kind":"preference","text":"Küçük figürlerde 0,12 mm katman tercih ediliyor",'
        '"normalized_key":"pref:layer","is_explicit":true,"confidence":0.95,'
        '"owner_quote":"0,12 mm katman ve 3-4 duvar","stated":"standing"},'
        '{"kind":"environment","text":"Sculta CLI\'da ~ genişlemiyor",'
        '"normalized_key":"env:sculta","is_explicit":true,"confidence":0.95,'
        '"owner_quote":"Sculta CLI\'da ~ genişlemiyor","stated":"standing"}]'
    )

    async def main():
        ex = SubagentExtractor(provider=provider, model="m", loop=asyncio.get_running_loop())
        svc = MemoryDreamerService(gov, _DS(), ex, calibrate=True,
                                   injection_check=lambda t: False)
        return await asyncio.to_thread(svc.run, max_messages=50)

    asyncio.run(main())
    assert gov.list_items(status=STATUS_ACTIVE) == []
    assert gov.list_items(status=STATUS_NEEDS_REVIEW) == []
    gov.close()


def test_the_extractor_sees_whose_line_is_whose(tmp_path):
    from flowly.memory.dreamer import MessageRow
    from flowly.memory.extractor import SubagentExtractor

    ex = SubagentExtractor(provider=object(), model="m")
    long_reply = "x" * 3000
    prompt = ex._build_prompt([
        MessageRow(id=41, session_key="web:a", role="user", content="masam 25 mm", timestamp=1.0),
        MessageRow(id=42, session_key="web:a", role="assistant", content=long_reply, timestamp=2.0),
    ])
    # The owner's line carries its day, so a date the model writes is the real one.
    from flowly.memory.extractor import _day_of

    assert f"OWNER #41 [web:a] ({_day_of(1.0)}): masam 25 mm" in prompt
    assert _day_of(1.0).split(", ")[1] in ("Wednesday", "Thursday")  # whatever the machine's locale
    assert "AGENT [web:a]:" in prompt
    assert long_reply not in prompt  # the agent's long lines are shortened


def test_rejections_reach_the_extractor(tmp_path):
    from flowly.memory.dreamer import MemoryDreamerService
    from flowly.memory.governance import GovernanceStore

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    item = gov.add_item(kind="fact", text="Hakan loves dark mode", status="needs_review")
    gov.transition(item.id, "rejected", actor="user", reason="owner_rejected")
    dropped = gov.add_item(kind="fact", text="system dropped this", status="needs_review")
    gov.transition(dropped.id, "rejected", actor="dreamer", reason="prompt_injection_flagged")

    svc = MemoryDreamerService(gov, object(), object())
    known = svc._known_memory()
    assert [i.text for i in known if i.status == "rejected"] == ["Hakan loves dark mode"]
    gov.close()




def test_a_pass_does_not_add_a_second_wording_of_a_saved_memory(tmp_path):
    """The agent saved it in the turn; the dreamer reads the same owner line
    later and words it its own way. One memory, not two."""
    from flowly.memory.dreamer import MemoryDreamerService, MessageRow
    from flowly.memory.extractor import SubagentExtractor
    from flowly.memory.governance import STATUS_ACTIVE, GovernanceStore

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    saved = gov.add_item(kind="preference", text="Cevapların kısa yazılmasını istiyor.",
                         status="active", evidence_quote="cevapları kısa yaz tamam mı")
    rows = [MessageRow(id=1, session_key="web:a", role="user",
                       content="cevapları kısa yaz tamam mı", timestamp=1.0)]

    class _DS:
        def __init__(self):
            self.n = 0

        def read_since(self, wm, limit):
            self.n += 1
            return rows if self.n == 1 else []

    provider = _Provider(
        '[{"kind":"preference","text":"Hakan yanıtların kısa yazılmasını istiyor.",'
        '"normalized_key":"pref:short","is_explicit":true,"confidence":0.95,'
        '"owner_quote":"cevapları kısa yaz tamam mı","stated":"standing"}]'
    )

    async def main():
        ex = SubagentExtractor(provider=provider, model="m", loop=asyncio.get_running_loop())
        svc = MemoryDreamerService(gov, _DS(), ex, calibrate=True,
                                   injection_check=lambda t: False)
        return await asyncio.to_thread(svc.run, max_messages=50)

    result = asyncio.run(main())
    assert [i.id for i in gov.list_items(status=STATUS_ACTIVE)] == [saved.id]
    assert result.duplicates == 1
    gov.close()


def test_a_long_backlog_is_read_in_parts_and_nothing_is_skipped(tmp_path):
    """A pass reads up to hundreds of messages but the prompt holds a few
    thousand characters. The extractor kept the newest that fit and dropped
    the oldest, and the watermark still moved past them: what the owner said
    early in a long gap was never read (2026-12-11)."""
    from flowly.memory.dreamer import MemoryDreamerService, MessageRow
    from flowly.memory.extractor import SubagentExtractor
    from flowly.memory.governance import GovernanceStore

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    said = [f"bilgi {n}: " + "kelime " * 30 for n in range(1, 7)]
    rows = [MessageRow(id=n, session_key="web:a", role="user", content=text, timestamp=float(n))
            for n, text in enumerate(said, start=1)]

    class _DS:
        def read_since(self, wm, limit):
            return [r for r in rows if r.id > wm][:limit]

    prompts = []

    class _Recording(_Provider):
        async def chat_stream(self, messages, **kwargs):
            prompts.append(messages[0]["content"])
            yield _Chunk("[]")

    async def main():
        ex = SubagentExtractor(provider=_Recording("[]"), model="m",
                               loop=asyncio.get_running_loop(), max_transcript_chars=600)
        svc = MemoryDreamerService(gov, _DS(), ex, calibrate=True, injection_check=lambda t: False)
        return await asyncio.to_thread(svc.run, max_messages=50)

    result = asyncio.run(main())
    seen = "\n".join(prompts)
    assert all(f"bilgi {n}:" in seen for n in range(1, 7))
    assert result.processed_messages == 6
    assert result.watermark == 6
    gov.close()


def test_a_failed_part_keeps_the_parts_before_it_and_retries_from_there(tmp_path):
    from flowly.memory.dreamer import MemoryDreamerService, MessageRow
    from flowly.memory.extractor import SubagentExtractor
    from flowly.memory.governance import GovernanceStore

    gov = GovernanceStore(str(tmp_path / "gov.sqlite3"))
    rows = [MessageRow(id=n, session_key="web:a", role="user",
                       content=f"bilgi {n}: " + "kelime " * 30, timestamp=float(n)) for n in range(1, 5)]

    class _DS:
        def read_since(self, wm, limit):
            return [r for r in rows if r.id > wm][:limit]

    calls = []

    class _FailsSecond(_Provider):
        async def chat_stream(self, messages, **kwargs):
            calls.append(1)
            yield _Chunk("[]" if len(calls) == 1 else "")  # empty = extraction failed

    async def main():
        ex = SubagentExtractor(provider=_FailsSecond("[]"), model="m",
                               loop=asyncio.get_running_loop(), max_transcript_chars=600)
        svc = MemoryDreamerService(gov, _DS(), ex, calibrate=True, injection_check=lambda t: False)
        return await asyncio.to_thread(svc.run, max_messages=50)

    result = asyncio.run(main())
    assert result.reason == "extract_failed"
    assert 0 < result.watermark < 4
    assert gov.get_meta("dreamer_watermark") == str(result.watermark)
    gov.close()
