"""Update and forget from the conversation.

Before this, chat had no way to change what memory holds: "İstanbul'da
yaşıyorum" and later "artık İzmir'de yaşıyorum" left both in every prompt,
and "bunu unut" could only be answered with words. Now a correction retires
the old memory (kept in history, linked from the new one), and forgetting is
the owner's own "no". Both need the owner's words, as a save does."""
from __future__ import annotations

import pytest

from flowly.agent.tools.memory_forget import MemoryForgetTool
from flowly.memory.gate import OwnerMessage
from tests.test_memory_append_owner_says import _governed, _save


def _with_forget(tmp_path, owner_said, session_ok=True):
    facade, tools = _governed(tmp_path, owner_said)
    append = tools.get("memory_append")
    tools.register(MemoryForgetTool(governor_fn=append.governor_fn))
    return facade, tools


async def _forget(tools, session="web:a", **args):
    return await tools.execute("memory_forget", args, session_key=session)


def _by_status(facade):
    out: dict[str, list[str]] = {}
    for item in facade.gov.list_items():
        out.setdefault(item.status, []).append(item.text)
    return {status: sorted(texts) for status, texts in out.items()}


def _id(result: str) -> str:
    return result.split("[", 1)[1].split("]", 1)[0]


@pytest.mark.asyncio
async def test_a_correction_is_shown_what_it_may_replace_and_retires_it(tmp_path):
    facade, tools = _with_forget(tmp_path, ["İstanbul'da yaşıyorum", "artık İzmir'de yaşıyorum, taşındım"])
    first = await _save(tools, content="İstanbul'da yaşıyor", owner_quote="İstanbul'da yaşıyorum",
                        stated="standing")
    second = await _save(tools, content="İzmir'de yaşıyor", owner_quote="artık İzmir'de yaşıyorum",
                         stated="standing")
    # The save names the older memory that speaks of the same thing.
    assert f"[{_id(first)}]" in second and "memory_forget" in second
    out = await _forget(tools, memory_id=_id(first), replaced_by=_id(second),
                        owner_quote="artık İzmir'de yaşıyorum")
    assert out.startswith('Replaced: "İstanbul\'da yaşıyor"')
    assert _by_status(facade) == {"active": ["İzmir'de yaşıyor"], "superseded": ["İstanbul'da yaşıyor"]}
    new = facade.gov.get_item(_id(second))
    old = facade.gov.get_item(_id(first))
    assert new.supersedes == old.id and old.valid_to  # history: linked, with an end date


@pytest.mark.asyncio
async def test_replaces_on_the_save_itself(tmp_path):
    facade, tools = _with_forget(tmp_path, ["masam 25 mm", "yanlış söyledim, masam 28 mm"])
    first = await _save(tools, content="Masası 25 mm", owner_quote="masam 25 mm", stated="standing")
    out = await _save(tools, content="Masası 28 mm", owner_quote="masam 28 mm", stated="standing",
                      replaces=_id(first))
    assert 'It replaces: "Masası 25 mm"' in out
    assert _by_status(facade) == {"active": ["Masası 28 mm"], "superseded": ["Masası 25 mm"]}


@pytest.mark.asyncio
async def test_forget_by_words_is_the_owners_no(tmp_path):
    facade, tools = _with_forget(tmp_path, ["kahveyi sütsüz içerim", "kahve meselesini unut lütfen"])
    await _save(tools, content="Kahveyi sütsüz içer", owner_quote="kahveyi sütsüz içerim", stated="standing")
    out = await _forget(tools, query="kahve sütsüz", owner_quote="kahve meselesini unut")
    assert out.startswith('Forgotten: "Kahveyi sütsüz içer"')
    assert _by_status(facade) == {"rejected": ["Kahveyi sütsüz içer"]}
    # It is the owner's own no: an inference does not bring it back …
    again = await _save(tools, content="Kahveyi sütsüz içer", owner_quote="kahve meselesini unut",
                        stated="inferred")
    assert again.startswith("Not saved")
    assert [i.text for i, _ in facade.gov.owner_rejected_items()] == ["Kahveyi sütsüz içer"]


@pytest.mark.asyncio
async def test_words_that_only_start_alike_never_retire_a_memory(tmp_path):
    """"kahve" is not "kahvaltı": the search may show a loosely related
    memory, forgetting must not act on one."""
    facade, tools = _with_forget(tmp_path, ["kahvaltıda hep yumurta yerim", "kahve meselesini unut",
                                            "kahvaltı meselesini unut"])
    await _save(tools, content="Kahvaltıda yumurta yer", owner_quote="kahvaltıda hep yumurta yerim",
                stated="standing")
    result = await _forget(tools, owner_quote="kahve meselesini unut", query="kahve")
    assert result.startswith("Not forgotten: no memory matches")
    assert _by_status(facade) == {"active": ["Kahvaltıda yumurta yer"]}
    # The word itself, in another form, still finds it.
    result = await _forget(tools, owner_quote="kahvaltı meselesini unut", query="kahvaltı")
    assert result.startswith("Forgotten"), result


@pytest.mark.asyncio
async def test_nothing_is_forgotten_without_the_owners_words(tmp_path):
    facade, tools = _with_forget(tmp_path, ["kahveyi sütsüz içerim"])
    saved = await _save(tools, content="Kahveyi sütsüz içer", owner_quote="kahveyi sütsüz içerim",
                        stated="standing")
    assert (await _forget(tools, memory_id=_id(saved), owner_quote="bunu unut")).startswith("Not forgotten")
    # A background run has no owner to quote, whatever it passes.
    assert (await _forget(tools, session="cron:nightly", memory_id=_id(saved),
                          owner_quote="kahveyi sütsüz içerim")).startswith("Not forgotten")
    assert _by_status(facade) == {"active": ["Kahveyi sütsüz içer"]}


@pytest.mark.asyncio
async def test_several_matches_change_nothing_and_ask_for_the_id(tmp_path):
    facade, tools = _with_forget(tmp_path, ["yazıcım Kobra X", "yazıcı ayarım 0,2 mm katman", "yazıcıyı unut"])
    await _save(tools, content="Yazıcısı Kobra X", owner_quote="yazıcım Kobra X", stated="standing")
    await _save(tools, content="Yazıcı ayarı 0,2 mm katman", owner_quote="yazıcı ayarım 0,2 mm katman",
                stated="standing")
    out = await _forget(tools, query="yazıcı", owner_quote="yazıcıyı unut")
    assert out.startswith("Several memories match") and out.count("[m_") == 2
    assert _by_status(facade) == {"active": ["Yazıcı ayarı 0,2 mm katman", "Yazıcısı Kobra X"]}


@pytest.mark.asyncio
async def test_an_unrelated_save_carries_no_hint(tmp_path):
    _, tools = _with_forget(tmp_path, ["kahveyi sütsüz içerim", "ofisim Kadıköy'de"])
    await _save(tools, content="Kahveyi sütsüz içer", owner_quote="kahveyi sütsüz içerim", stated="standing")
    out = await _save(tools, content="Ofisi Kadıköy'de", owner_quote="ofisim Kadıköy'de", stated="standing")
    assert "Memory also holds" not in out and out.endswith("The owner can remove it from memory.")


def test_the_agent_is_told_never_to_claim_it_without_the_call():
    from flowly.agent.tools.filesystem import MemoryAppendTool
    assert "memory_forget" in MemoryAppendTool(workspace=None, governor_fn=lambda: object()).description
    params = MemoryForgetTool(governor_fn=lambda: None).parameters
    assert params["required"] == ["owner_quote"]
