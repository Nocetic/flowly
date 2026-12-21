"""The models each engine offers, read from the engine itself (flowly.code_sessions.models).

Claude Code's list comes from its ``initialize`` answer and Codex's from
``model/list``; the fixtures are trimmed from real answers. Claude Code is
played by a small script that records what it was started with and what it
read: the list must cost no message to a model.
"""

from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
from pathlib import Path

import pytest

from flowly.code_sessions import EFFORTS, settings_error
from flowly.code_sessions import models

FIXTURES = Path(__file__).parent / "fixtures" / "code_sessions"


@pytest.fixture(autouse=True)
def _forget():
    models.forget_models()
    yield
    models.forget_models()


def _claude_answer() -> dict:
    return json.loads((FIXTURES / "claude_initialize_models.json").read_text())


def _codex_answer() -> dict:
    return json.loads((FIXTURES / "codex_model_list.json").read_text())


# ── Rows ────────────────────────────────────────────────────────────────────

def test_claude_rows_keep_its_order_default_and_each_models_efforts():
    rows = models.claude_rows(_claude_answer()["response"]["response"]["models"])
    assert [r["id"] for r in rows] == ["default", "opus", "claude-sonnet-4-6", "claude-haiku-4-5-20251001"]
    assert rows[0] == {"id": "default", "name": "Default (recommended)", "description": "Fable 5.2",
                       "efforts": ["low", "medium", "high", "xhigh", "max"], "defaultEffort": "",
                       "isDefault": True}
    assert [r["isDefault"] for r in rows[1:]] == [False, False, False]
    assert rows[2]["efforts"] == ["low", "medium", "high", "max"]
    # A model without effort levels takes none.
    assert rows[3]["efforts"] == []


def test_codex_rows_leave_out_hidden_models_and_keep_its_default():
    rows = models.codex_rows(_codex_answer()["data"])
    assert [r["id"] for r in rows] == ["gpt-6-luna", "gpt-5.6-luna"]
    assert rows[0]["isDefault"] is True and rows[0]["defaultEffort"] == "medium"
    assert rows[0]["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert rows[1]["efforts"] == ["low", "medium", "high"]


def test_rows_skip_what_is_not_a_model_and_repeats():
    assert models.claude_rows(None) == [] and models.codex_rows("x") == []
    rows = models.codex_rows([{"model": "a"}, {"model": "a"}, {"model": ""}, "b", {"id": "c", "hidden": False}])
    assert [r["id"] for r in rows] == ["a", "c"]
    assert rows[0]["name"] == "a"


def test_every_effort_a_listed_model_takes_is_one_a_session_accepts():
    for engine, rows in (("claude_code", models.claude_rows(_claude_answer()["response"]["response"]["models"])),
                         ("codex", models.codex_rows(_codex_answer()["data"]))):
        for row in rows:
            assert settings_error(engine, model=row["id"]) == ""
            for effort in row["efforts"]:
                assert effort in EFFORTS[engine]
                assert settings_error(engine, effort=effort) == ""


# ── Reading, keeping, failing ───────────────────────────────────────────────

@pytest.mark.asyncio
async def test_a_list_is_kept_and_read_again_on_refresh(monkeypatch):
    reads = []

    async def read(binary, *, timeout_s):
        reads.append(binary)
        return models.codex_rows(_codex_answer()["data"])

    monkeypatch.setattr(models, "codex_models", read)
    first = await models.engine_models("codex", "/bin/codex")
    first[0]["name"] = "changed by a caller"
    again = await models.engine_models("codex", "/bin/codex")
    assert again[0]["name"] == "GPT-6-Luna" and reads == ["/bin/codex"]
    await models.engine_models("codex", "/bin/codex", refresh=True)
    assert reads == ["/bin/codex", "/bin/codex"]


@pytest.mark.asyncio
async def test_an_empty_slow_or_broken_answer_is_unavailable_and_not_kept(monkeypatch):
    async def empty(binary, *, timeout_s):
        return []

    async def slow(binary, *, timeout_s):
        await asyncio.sleep(10)

    async def broken(binary, *, timeout_s):
        raise OSError("gone")

    for read, code in ((empty, "unreadable"), (slow, "timeout"), (broken, "unreadable")):
        monkeypatch.setattr(models, "claude_models", read)
        with pytest.raises(models.ModelsUnavailable) as error:
            await models.engine_models("claude_code", "/bin/claude", timeout_s=0.05)
        assert error.value.code == code
    assert models._kept == {}


# ── Claude Code's own program ───────────────────────────────────────────────

def _fake_claude(tmp_path: Path, answer: dict | None) -> tuple[Path, Path]:
    """A ``claude`` that answers ``initialize`` and records its argv, folder and input."""
    log = tmp_path / "log.json"
    script = tmp_path / "claude"
    script.write_text(f"""#!{sys.executable}
import json, os, sys
log = {{"argv": sys.argv[1:], "cwd": os.getcwd(), "lines": []}}
print(json.dumps({{"type": "system", "subtype": "noise"}}), flush=True)
for line in iter(sys.stdin.readline, ""):
    log["lines"].append(json.loads(line))
    answer = json.loads({json.dumps(json.dumps(answer))})
    if answer is not None:
        print("not json", flush=True)
        print(json.dumps(answer), flush=True)
    else:
        print(json.dumps({{"type": "control_response", "response": {{"subtype": "error", "request_id": "flowly-models"}}}}), flush=True)
open({str(log)!r}, "w").write(json.dumps(log))
""")
    script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return script, log


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="the fake program is a POSIX script")
async def test_claude_code_lists_its_models_without_a_message_or_a_kept_session(tmp_path):
    script, log = _fake_claude(tmp_path, _claude_answer())
    rows = await models.claude_models(str(script), timeout_s=10)
    assert [r["id"] for r in rows][:2] == ["default", "opus"]
    seen = json.loads(log.read_text())
    # One line: the initialize request. No user message, so no model is called.
    assert seen["lines"] == [{"type": "control_request", "request_id": "flowly-models",
                              "request": {"subtype": "initialize"}}]
    assert "--no-session-persistence" in seen["argv"]
    assert seen["argv"][seen["argv"].index("--setting-sources") + 1] == "project"
    # An empty folder of its own, gone after.
    assert Path(seen["cwd"]).name.startswith("flowly-models-") and not Path(seen["cwd"]).exists()


@pytest.mark.asyncio
@pytest.mark.skipif(os.name == "nt", reason="the fake program is a POSIX script")
async def test_claude_codes_error_answer_is_unavailable(tmp_path):
    script, _ = _fake_claude(tmp_path, None)
    with pytest.raises(models.ModelsUnavailable):
        await models.claude_models(str(script), timeout_s=10)


# ── Codex's own setting ─────────────────────────────────────────────────────
# Codex runs the model its config.toml names when a session names none, so the
# picker's default must be that model, and one the account's catalog lacks must
# never be what a session silently runs.

def test_codexs_configured_model_is_the_default_with_its_effort():
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-5.6-luna", "high"))
    default = [r for r in rows if r["isDefault"]]
    assert [r["id"] for r in default] == ["gpt-5.6-luna"]
    assert default[0]["defaultEffort"] == "high"
    assert default[0]["configured"] is True and default[0]["listed"] is True
    assert all(r["listed"] for r in rows)


def test_a_configured_effort_the_model_does_not_take_keeps_the_models_own():
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-5.6-luna", "ultra"))
    assert next(r for r in rows if r["isDefault"])["defaultEffort"] == "medium"
    # Codex would apply "ultra", which gpt-5.6-luna refuses: its own effort is sent.
    assert models.runnable_choice(rows, "", "") == ("", "medium")
    # A chosen model with no effort gets the same care.
    assert models.runnable_choice(rows, "gpt-6-luna", "") == ("gpt-6-luna", "medium")


def test_a_configured_hidden_model_is_offered_as_the_default():
    rows = models.codex_rows(_codex_answer()["data"], configured=("internal", ""))
    assert [r["id"] for r in rows if r["isDefault"]] == ["internal"]


def test_a_configured_model_the_account_lacks_is_marked_and_never_the_default():
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-6.3-astra", "ultra"))
    missing = [r for r in rows if r["listed"] is False]
    assert [(r["id"], r["configured"], r["isDefault"], r["configuredEffort"]) for r in missing] == [
        ("gpt-6.3-astra", True, False, "ultra")]
    assert [r["id"] for r in rows if r["isDefault"]] == ["gpt-6-luna"]


def test_a_session_with_no_model_runs_what_codex_would_when_codex_can():
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-5.6-luna", "high"))
    assert models.runnable_choice(rows, "", "") == ("", "")
    assert models.runnable_choice(rows, "gpt-6-luna", "low") == ("gpt-6-luna", "low")


def test_a_session_with_no_model_never_runs_a_model_the_account_lacks():
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-6.3-astra", "ultra"))
    # gpt-6-luna does not take "ultra", so its own default effort goes with it.
    assert models.runnable_choice(rows, "", "") == ("gpt-6-luna", "medium")
    assert models.runnable_choice(rows, "", "high") == ("gpt-6-luna", "high")
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-6.3-astra", "max"))
    assert models.runnable_choice(rows, "", "") == ("gpt-6-luna", "")


def test_a_list_without_codexs_setting_changes_nothing():
    rows = models.codex_rows(_codex_answer()["data"])
    assert models.runnable_choice(rows, "", "") == ("", "")
    assert models.runnable_choice(rows, "gpt-6-luna", "ultra") == ("gpt-6-luna", "ultra")


def test_an_effort_the_chosen_model_does_not_take_is_its_own_default():
    rows = models.codex_rows(_codex_answer()["data"], configured=("gpt-6-luna", "high"))
    assert models.runnable_choice(rows, "gpt-5.6-luna", "max") == ("gpt-5.6-luna", "medium")
