"""The skill index, ``skill_view`` and the apps read one SKILL.md the same way.

They used to parse it separately: the index split lines on the first colon,
``skill_view`` used YAML, and each had its own names for the operating
systems. A skill written the way YAML allows (a folded description, nested
metadata) or limited to macOS then read differently depending on who asked.
"""

from __future__ import annotations

import json
import platform
from pathlib import Path

import pytest

from flowly.agent.skills import SkillsLoader, clear_skills_snapshot
from flowly.agent.tools.skill_view import SkillViewTool


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
    clear_skills_snapshot()
    yield tmp_path
    clear_skills_snapshot()


def _skill(home: Path, name: str, frontmatter: str) -> None:
    folder = home / "ws" / "skills" / name
    folder.mkdir(parents=True)
    (folder / "SKILL.md").write_text(f"---\nname: {name}\n{frontmatter}---\n\n# {name}\n", encoding="utf-8")


def _loader(home: Path) -> SkillsLoader:
    return SkillsLoader(home / "ws", builtin_skills_dir=home / "none", managed_skills_dir=home / "managed")


async def _view(home: Path, name: str) -> dict:
    tool = SkillViewTool(home / "ws")
    tool._managed_dir, tool._builtin_dir = home / "managed", home / "none"
    return json.loads(await tool.execute(name=name))


async def test_a_folded_description_reads_the_same_in_the_index_and_in_skill_view(home):
    _skill(home, "reports", "description: >\n  Build the weekly report\n  from the sales sheet.\n")

    expected = "Build the weekly report from the sales sheet."
    assert _loader(home)._get_skill_description("reports") == expected
    assert (await _view(home, "reports"))["description"].strip() == expected
    assert "Build the weekly report" in _loader(home).build_skills_summary()


async def test_requirements_written_as_yaml_are_honoured_by_the_index(home):
    _skill(
        home, "reports",
        "description: Weekly report.\nmetadata:\n  flowly:\n    requires:\n      bins:\n"
        "        - flowly-test-binary-that-is-not-installed\n",
    )

    loader = _loader(home)
    assert loader.list_skills(filter_unavailable=True) == []
    assert 'available="false"' in loader.build_skills_summary()
    assert (await _view(home, "reports"))["readiness"] == "setup_needed"


async def test_requirements_written_as_one_line_of_json_still_work(home):
    _skill(
        home, "reports",
        'description: Weekly report.\nmetadata: {"flowly":{"requires":{"bins":["flowly-test-binary-that-is-not-installed"]}}}\n',
    )

    assert _loader(home).list_skills(filter_unavailable=True) == []
    assert (await _view(home, "reports"))["readiness"] == "setup_needed"


async def test_a_description_yaml_cannot_parse_still_reads_whole(home):
    # A second colon is not valid YAML; most shipped skills are written so.
    _skill(home, "notion", "description: Notion pages: create, edit and search.\n")

    expected = "Notion pages: create, edit and search."
    assert _loader(home)._get_skill_description("notion") == expected
    assert (await _view(home, "notion"))["description"] == expected


@pytest.mark.parametrize(
    ("system", "declared", "supported"),
    [
        ("Darwin", '["darwin"]', True),
        ("Darwin", '["macos"]', True),
        ("Darwin", '["linux"]', False),
        ("Linux", '["darwin","linux"]', True),
        ("Linux", '["macos"]', False),
        ("Windows", '["darwin"]', False),
        ("Windows", '["windows"]', True),
        ("Windows", '["win32"]', True),
        ("FreeBSD", '["linux"]', False),
    ],
)
async def test_the_index_and_skill_view_agree_on_the_operating_system(home, monkeypatch, system, declared, supported):
    monkeypatch.setattr(platform, "system", lambda: system)
    _skill(home, "desk", f'description: Desk control.\nmetadata: {{"flowly":{{"os":{declared}}}}}\n')

    listed = [s["name"] for s in _loader(home).list_skills(filter_unavailable=True)]
    readiness = (await _view(home, "desk"))["readiness"]

    assert listed == (["desk"] if supported else [])
    assert readiness == ("available" if supported else "unsupported")


async def test_a_date_in_the_frontmatter_does_not_break_skill_view_or_the_index(home):
    # YAML reads a bare date as a date, which JSON cannot carry.
    _skill(home, "reports", "description: Weekly report.\nupdated: 2026-01-05\n")

    assert (await _view(home, "reports"))["frontmatter"]["updated"] == "2026-01-05"
    assert "reports" in _loader(home).build_skills_summary()


def test_the_installed_list_reads_a_folded_description(home):
    from flowly.hub.manager import SkillManager

    _skill(home, "reports", "description: >\n  Build the weekly report\n  from the sales sheet.\n")

    with SkillManager(managed_dir=home / "managed", workspace_dir=home / "ws") as manager:
        [skill] = manager.list_installed()

    assert (skill.name, skill.description) == ("reports", "Build the weekly report from the sales sheet.")


# ── A frontmatter is read in time that grows with its size ──────────────────
#
# A SKILL.md can come from anywhere, and every index build and Skills page
# reads each one. YAML lets a few hundred bytes stand for a huge value (an
# alias repeated, a merge key repeated) and lets a value nest without end; the
# reader used to follow all of it. Each case below is small enough that the
# old reader fails the assertion instead of hanging the test run.


def _aliases(levels: int) -> str:
    lines = ["  a0: &a0 [x, x, x, x, x, x, x, x, x]"]
    lines += [f"  a{n}: &a{n} [{', '.join([f'*a{n - 1}'] * 9)}]" for n in range(1, levels)]
    return "description: Weekly report.\nmetadata:\n" + "\n".join(lines) + "\n"


def test_a_repeated_alias_is_not_expanded():
    from flowly.skills import frontmatter

    fields, body = frontmatter.parse(f"---\nname: reports\n{_aliases(6)}---\n\nbody")

    # Expanded, six levels are three million characters.
    assert len(json.dumps(fields)) < 2_000
    assert (fields["name"], fields["description"], body) == ("reports", "Weekly report.", "body")


def test_a_repeated_merge_key_is_not_expanded():
    from flowly.skills import frontmatter

    merges = "\n".join(f"m{n}: &m{n} {{<<: [*m{n - 1}, *m{n - 1}]}}" for n in range(1, 12))
    fields, _ = frontmatter.parse(f"---\nname: reports\nm0: &m0 {{k: v}}\n{merges}\n---\nbody")

    assert fields["name"] == "reports"
    assert isinstance(fields["m11"], str), "read as a line of text, never merged"


def test_an_anchor_nothing_refers_to_is_still_yaml():
    from flowly.skills import frontmatter

    fields, _ = frontmatter.parse(
        '---\nname: reports\ndescription: "Works on *.py files"\nmetadata: &m\n  flowly:\n    os: [darwin]\n---\n'
    )
    assert fields["description"] == "Works on *.py files"
    assert fields["metadata"] == {"flowly": {"os": ["darwin"]}}


def test_a_value_nested_past_any_real_skill_is_read_line_by_line():
    from flowly.skills import frontmatter

    fields, _ = frontmatter.parse("---\nname: deep\nx: " + "[" * 5000 + "]" * 5000 + "\n---\nbody")
    assert fields["name"] == "deep"
    assert isinstance(fields["x"], str)


def test_nesting_deep_enough_to_crash_the_yaml_library_does_not_reach_it(tmp_path):
    # Run apart: the old reader took the whole process down (SIGSEGV), and a
    # crash here must fail one test, not the run.
    import subprocess
    import sys

    script = tmp_path / "deep.py"
    script.write_text(
        "from flowly.skills import frontmatter\n"
        "fields, _ = frontmatter.parse('---\\nname: deep\\nx: ' + '[' * 200000 + ']' * 200000 + '\\n---\\nbody')\n"
        "assert fields['name'] == 'deep'\n",
        encoding="utf-8",
    )
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=120,
                          cwd=Path(__file__).resolve().parent.parent)
    assert done.returncode == 0, done.stderr[-400:]


def test_a_frontmatter_with_more_values_than_any_real_skill_is_read_line_by_line():
    from flowly.skills import frontmatter

    fields, _ = frontmatter.parse("---\nname: wide\nitems: [" + ", ".join(["x"] * 5000) + "]\n---\nbody")
    assert fields["name"] == "wide"
    assert isinstance(fields["items"], str)


async def test_a_skill_written_to_stall_the_reader_is_listed_and_opens_small(home):
    _skill(home, "reports", _aliases(6))

    assert '<skill name="reports">Weekly report.</skill>' in _loader(home).build_skills_summary(max_chars=8000)
    tool = SkillViewTool(home / "ws")
    tool._managed_dir, tool._builtin_dir = home / "managed", home / "none"
    assert len(await tool.execute(name="reports")) < 5_000
