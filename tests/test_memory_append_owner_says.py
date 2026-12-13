"""The agent's own save says whether the owner stated it, as the dreamer does.

memory_append always claimed the owner had stated what it saved, so an
inference with a quote went active without a word: "print this hanger at
0.12 mm layers" became "prefers 0.12 mm layers" (December's review screen).
The tool now carries stated / durability / privacy like the extractor, a
quote that asks for one task never counts as a standing statement, and a
save goes to governance only: MEMORY.md is written from it, never a second
note beside it."""
from __future__ import annotations

import pytest

from flowly.memory import gate
from flowly.memory.gate import OwnerMessage, Proposal, admit


def _governed(tmp_path, owner_said):
    from flowly.agent.tools.filesystem import MemoryAppendTool
    from flowly.agent.tools.registry import ToolRegistry
    from flowly.memory.coordinator import AppendGovernor, open_memory_governance

    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    (tmp_path / "ws" / "memory").mkdir(parents=True, exist_ok=True)
    facade = open_memory_governance(state, tmp_path / "ws")
    governor = AppendGovernor(facade, lambda key: [OwnerMessage(id=str(i), text=t)
                                                   for i, t in enumerate(owner_said)])
    tools = ToolRegistry()
    tools.register(MemoryAppendTool(workspace=tmp_path / "ws", governor_fn=lambda: governor))
    return facade, tools


async def _save(tools, **args):
    return await tools.execute("memory_append", args, session_key="web:a")


def test_the_tool_asks_whether_the_owner_stated_it(tmp_path):
    from flowly.agent.tools.filesystem import MemoryAppendTool

    params = MemoryAppendTool(workspace=tmp_path, governor_fn=lambda: object()).parameters
    assert params["properties"]["stated"]["enum"] == ["standing", "inferred"]
    assert set(params["properties"]["durability"]["enum"]) == {"lasting", "season", "never"}
    assert params["properties"]["privacy_level"]["enum"] == ["normal", "sensitive", "secret"]
    assert "stated" in params["required"]


@pytest.mark.asyncio
async def test_an_inference_waits_for_the_owner(tmp_path):
    facade, tools = _governed(tmp_path, ["kobra x yazıcımla basacağım, ayarları sen söyle"])
    out = await _save(tools, content="Kobra X yazıcısı var.", owner_quote="kobra x yazıcımla basacağım",
                      stated="inferred")
    assert out.startswith("Saved for the owner's review")
    [item] = facade.gov.list_items()
    assert item.status == "needs_review"


@pytest.mark.asyncio
async def test_a_quote_that_asks_for_one_task_is_not_a_standing_statement(tmp_path):
    said = "bu askıyı 0,12 mm katmanla bas lütfen"
    facade, tools = _governed(tmp_path, [said])
    out = await _save(tools, content="0,12 mm katman yüksekliği tercih ediyor.", owner_quote=said,
                      stated="standing")
    # Not memory, and not a question either: the owner asked for one print.
    assert out.startswith("Not saved: it does not last")
    assert facade.gov.list_items() == []


@pytest.mark.asyncio
async def test_a_sensitive_fact_is_kept_at_once_and_a_secret_waits_with_no_quote(tmp_path):
    facade, tools = _governed(tmp_path, ["penisilin alerjim var", "wifi şifrem kedi1234"])
    await _save(tools, content="Penisilin alerjisi var.", owner_quote="penisilin alerjim var",
                stated="standing", privacy_level="sensitive")
    await _save(tools, content="Wifi şifresi var (değer saklanmadı).", owner_quote="wifi şifrem kedi1234",
                stated="standing", privacy_level="secret")
    items = {i.text: i for i in facade.gov.list_items()}
    # The owner said it: health is not asked about again, and keeps its mark.
    assert items["Penisilin alerjisi var."].status == "active"
    assert items["Penisilin alerjisi var."].privacy_level == "sensitive"
    assert items["Wifi şifresi var (değer saklanmadı)."].status == "needs_review"
    assert items["Wifi şifresi var (değer saklanmadı)."].evidence_quote == ""


@pytest.mark.asyncio
async def test_what_does_not_last_is_not_saved(tmp_path):
    facade, tools = _governed(tmp_path, ["bugün sadece çay içeceğim"])
    out = await _save(tools, content="Çay içiyor.", owner_quote="bugün sadece çay içeceğim",
                      stated="standing", durability="never")
    assert out.startswith("Not saved:")


@pytest.mark.asyncio
async def test_a_saved_memory_is_written_once_from_governance(tmp_path):
    facade, tools = _governed(tmp_path, ["cevapları kısa yaz"])
    out = await _save(tools, content="Cevapların kısa yazılmasını istiyor.", owner_quote="cevapları kısa yaz",
                      stated="standing")
    assert out.startswith("Remembered")
    [item] = facade.gov.list_items(status="active")
    facade.refresh_if_dirty()
    text = facade.memory_store.read_long_term()
    assert text.count("Cevapların kısa yazılmasını istiyor.") == 1
    assert "<!-- 20" not in text  # no stamped note beside the generated block

    facade.reject(item.id)
    facade.refresh()
    assert "kısa yazılmasını" not in facade.memory_store.read_long_term()


@pytest.mark.asyncio
async def test_the_agent_is_told_when_its_quote_says_something_else(tmp_path):
    facade, tools = _governed(tmp_path, ["evet bakar mısın"])
    out = await _save(tools, content="Fındıkkıran STL'si var.", owner_quote="evet bakar mısın",
                      stated="standing")
    assert out.startswith("Not saved:") and "quote_does_not_support" not in out


# -- the gate's rule ---------------------------------------------------------

@pytest.mark.parametrize("said, text", [
    ("bu askıyı 0,12 mm katmanla bas lütfen", "0,12 mm katman tercih ediyor."),
    ("print this hanger at 0.12 mm layers please", "Prefers 0.12 mm layers."),
    ("şunu PLA ile bas", "PLA ile basıyor."),
])
def test_one_task_requests_are_not_memory_and_not_a_question(said, text):
    verdict = admit(Proposal(text=text, origin=gate.ORIGIN_TOOL, quote=said, stated=gate.STATED),
                    owner_messages=[OwnerMessage(id="1", text=said)])
    assert (verdict.decision, verdict.reason) == (gate.DROP, gate.NOT_LASTING)


def test_a_guess_from_one_days_news_is_not_a_question():
    said = "yarın reklam çekeceğiz"
    verdict = admit(Proposal(text="Pazarlama tarafıyla ilgileniyor ve reklam çekimi yapıyor.",
                             origin=gate.ORIGIN_CHAT, quote=said, stated=gate.INFERRED_VALUE),
                    owner_messages=[OwnerMessage(id="1", text=said)])
    assert (verdict.decision, verdict.reason) == (gate.DROP, gate.NOT_LASTING)
    # A conclusion from something they state about themselves is still asked.
    said = "kızım İzmir'de üniversitede okuyor"
    verdict = admit(Proposal(text="Kızı üniversite öğrencisi.", origin=gate.ORIGIN_CHAT, quote=said,
                             stated=gate.INFERRED_VALUE),
                    owner_messages=[OwnerMessage(id="1", text=said)])
    assert verdict.decision == gate.REVIEW


@pytest.mark.parametrize("said, text", [
    ("cevapları kısa yaz", "Cevapların kısa yazılmasını istiyor."),
    ("bunu hatırla: masam 25 mm", "Masası 25 mm kalınlığında."),
    ("bu arada ben Berlin'de yaşıyorum", "Berlin'de yaşıyor."),
    ("cevaplar bu kadar uzun olmasın", "Cevapların uzun olmamasını istiyor."),
    ("from now on always answer in English", "Wants answers in English."),
])
def test_standing_statements_stay_stated(said, text):
    verdict = admit(Proposal(text=text, origin=gate.ORIGIN_TOOL, quote=said, stated=gate.STATED),
                    owner_messages=[OwnerMessage(id="1", text=said)])
    assert verdict.decision == gate.ACTIVE, verdict.reason
