"""The skill index spends its budget on descriptions, not on markup.

The model picks a skill from its description alone, so the index shows as
much of each one as the budget allows: whole when there is room, evenly
shortened when there is not, and longer for the skills the message is about.
"""

from __future__ import annotations

import re

import pytest

from flowly.agent.skills import _SKILLS_PROMPT_CACHE, SkillsLoader

BUDGET = 8_000

WHEN = "Use when the owner asks for a second opinion before signing."


def _describe(index: int, length: int) -> str:
    """A description of exactly ``length`` characters, ending in WHEN."""
    lead = f"Routine capability number {index} for ordinary desk work"
    filler = " and one more everyday chore"
    text = lead
    while len(text) + 1 + len(WHEN) < length:
        text += filler
    text = text[: length - len(WHEN) - 1].rstrip() + " " + WHEN
    return text


def _library(tmp_path, monkeypatch, descriptions: dict[str, str], requires: dict[str, str] | None = None):
    home = tmp_path / "flowly-home"
    home.mkdir(exist_ok=True)
    monkeypatch.setenv("FLOWLY_HOME", str(home))
    workspace = tmp_path / "workspace"
    for name, description in descriptions.items():
        skill_dir = workspace / "skills" / name
        skill_dir.mkdir(parents=True)
        extra = ""
        if requires and name in requires:
            extra = f'metadata: {{"flowly":{{"requires":{{"bins":["{requires[name]}"]}}}}}}\n'
        (skill_dir / "SKILL.md").write_text(
            f"---\nname: {name}\ndescription: \"{description}\"\n{extra}---\n# {name}\n",
            encoding="utf-8",
        )
    _SKILLS_PROMPT_CACHE.clear()
    return SkillsLoader(workspace, builtin_skills_dir=workspace / "no-builtins")


@pytest.fixture(autouse=True)
def _fresh_cache():
    _SKILLS_PROMPT_CACHE.clear()
    yield
    _SKILLS_PROMPT_CACHE.clear()


def _shown(index: str) -> dict[str, str]:
    """Skill name -> the description the index shows for it."""
    return {
        name: text
        for name, text in re.findall(r'<skill name="([^"]+)"[^>]*>(.*?)</skill>', index)
    }


def _index(loader: SkillsLoader, message: str = "", budget: int = BUDGET) -> str:
    return loader.build_skills_summary(
        available_tools={"skill_view"}, max_chars=budget, intent_text=message,
    )


def test_a_small_library_shows_every_description_whole(tmp_path, monkeypatch) -> None:
    descriptions = {f"skill-{i:02d}": _describe(i, 200) for i in range(12)}
    loader = _library(tmp_path, monkeypatch, descriptions)

    shown = _shown(_index(loader))

    assert shown == descriptions


def test_a_large_library_still_describes_every_skill(tmp_path, monkeypatch) -> None:
    # The owner's own agent: 74 skills, descriptions around 190 characters.
    descriptions = {f"skill-{i:02d}": _describe(i, 190) for i in range(74)}
    loader = _library(tmp_path, monkeypatch, descriptions)

    index = _index(loader)
    shown = _shown(index)

    assert len(index) <= BUDGET
    assert set(shown) == set(descriptions)
    assert all(len(text) >= 50 for text in shown.values())
    assert "<skill_index>" not in index  # nobody is left with a name alone


def test_the_skill_the_message_is_about_keeps_more_of_its_description(tmp_path, monkeypatch) -> None:
    descriptions = {f"skill-{i:02d}": _describe(i, 190) for i in range(73)}
    descriptions["contract-review"] = (
        "Review a contract for risk and summarise the key terms in plain words, "
        "flag the clauses that need a lawyer, and list what is missing. " + WHEN
    )
    loader = _library(tmp_path, monkeypatch, descriptions)

    shown = _shown(_index(loader, "review this contract before I sign"))

    assert shown["contract-review"] == descriptions["contract-review"]
    others = [text for name, text in shown.items() if name != "contract-review"]
    assert max(len(text) for text in others) < len(shown["contract-review"])


def test_a_shortened_description_ends_on_a_whole_word(tmp_path, monkeypatch) -> None:
    descriptions = {f"skill-{i:02d}": _describe(i, 190) for i in range(74)}
    loader = _library(tmp_path, monkeypatch, descriptions)

    shown = _shown(_index(loader))

    cut = {name: text for name, text in shown.items() if text != descriptions[name]}
    assert cut, "this library does not fit whole"
    for name, text in cut.items():
        assert text.endswith("…")
        kept = text[:-1]
        assert descriptions[name].startswith(kept)
        assert descriptions[name][len(kept)] == " ", f"{name} was cut inside a word"


def test_a_cut_never_lands_inside_an_escaped_character(tmp_path, monkeypatch) -> None:
    descriptions = {
        f"skill-{i:02d}": ("R&D notes & plans " * 12).strip() for i in range(74)
    }
    loader = _library(tmp_path, monkeypatch, descriptions)

    index = _index(loader)

    assert "&" in index
    assert not re.search(r"&(?!amp;|lt;|gt;|quot;)", index)


def test_a_skill_that_cannot_run_says_what_it_needs(tmp_path, monkeypatch) -> None:
    descriptions = {"issues": "Read and file issues.", "notes": "Keep notes."}
    loader = _library(
        tmp_path, monkeypatch, descriptions, requires={"issues": "flowly-test-cli-that-is-not-installed"},
    )

    index = _index(loader)

    assert (
        '<skill name="issues" available="false" '
        'requires="CLI: flowly-test-cli-that-is-not-installed">Read and file issues.</skill>'
    ) in index
    assert '<skill name="notes">Keep notes.</skill>' in index


@pytest.mark.parametrize("count", [1, 10, 39, 74, 150, 400, 2_000])
@pytest.mark.parametrize("budget", [1_000, 8_000, 50_000])
def test_the_index_stays_inside_its_budget_and_names_every_skill(
    tmp_path, monkeypatch, count, budget,
) -> None:
    descriptions = {f"skill-{i:04d}": _describe(i, 120 + (i * 37) % 500) for i in range(count)}
    loader = _library(tmp_path, monkeypatch, descriptions)

    index = _index(loader, "capability number 7", budget)

    assert len(index) <= budget
    if 'truncated="true"' not in index:
        listed = re.search(r"<skill_index>(.*?)</skill_index>", index)
        named = set(_shown(index)) | set(listed.group(1).split(" | ") if listed else [])
        assert named == set(descriptions)


def test_when_the_budget_is_too_small_the_best_matches_are_described_first(tmp_path, monkeypatch) -> None:
    descriptions = {f"skill-{i:03d}": _describe(i, 190) for i in range(150)}
    descriptions["invoice-chaser"] = "Chase unpaid invoices and draft the reminder. " + WHEN
    loader = _library(tmp_path, monkeypatch, descriptions)

    index = _index(loader, "chase the unpaid invoice from March")
    shown = _shown(index)

    assert "invoice-chaser" in shown
    assert len(shown) < len(descriptions)
    listed = re.search(r"<skill_index>(.*?)</skill_index>", index).group(1).split(" | ")
    assert set(shown).isdisjoint(listed), "a described skill is not named twice"
    assert set(shown) | set(listed) == set(descriptions)


def test_a_caller_without_a_budget_gets_the_old_catalog_unchanged(tmp_path, monkeypatch) -> None:
    loader = _library(tmp_path, monkeypatch, {"notes": _describe(1, 200)})

    catalog = loader.build_skills_summary()

    assert "<name>notes</name>" in catalog
    assert "<location>" in catalog
    assert 'available="true"' in catalog
