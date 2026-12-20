"""Code sessions: the fields a thread and a run carry for an engine.

Additive only. Records written before code sessions decode with no engine;
an older Core reading a new record drops the keys it does not know (its
decoder keeps only known fields), so no value here may be one an older
decoder refuses: a code session's turn keeps ``trigger`` "spawn" or
"followup" and says who wrote it in ``written_by``.
"""

from __future__ import annotations

import json
import time
from dataclasses import asdict
from pathlib import Path

from flowly.agent.subagent_observation import run_view
from flowly.agent.subagent_registry import SubagentRegistry, SubagentRunRecord
from flowly.agent.subagent_threads import SubagentThreadRecord, decode_thread, thread_view
from flowly.code_sessions import ENGINE_NAMES, ENGINES, enabled
from flowly.config.loader import convert_keys
from flowly.config.schema import Config

RUN_ID = "0f8fad5b-d9cb-469f-a165-70867728950e"


def _run(**extra) -> SubagentRunRecord:
    return SubagentRunRecord(
        run_id=RUN_ID, child_session_key=f"subagent:{RUN_ID}", parent_session_key="web:owner",
        parent_channel="web", parent_chat_id="owner", task="Fix the preview", label="code",
        model=None, cleanup="keep", created_at=time.time(), thread_id=RUN_ID, origin="owner", **extra,
    )


def _thread(**extra) -> SubagentThreadRecord:
    return SubagentThreadRecord(
        thread_id=RUN_ID, parent_session_key="web:owner", child_session_key=f"subagent:{RUN_ID}",
        created_at=time.time(), origin="owner", title="Fix the preview", **extra,
    )


def test_records_written_before_code_sessions_decode_without_an_engine(tmp_path: Path) -> None:
    old_run = {k: v for k, v in asdict(_run()).items()
               if k not in ("engine", "cwd", "engine_pid", "engine_pid_started", "written_by")}
    (tmp_path / "runs.json").write_text(json.dumps([old_run]))
    old_thread = {k: v for k, v in asdict(_thread()).items()
                  if k not in ("engine", "cwd", "engine_session_id", "adopted_from",
                               "permission", "engine_model", "engine_effort")}
    old_thread["runs"] = [RUN_ID]
    (tmp_path / "threads.json").write_text(json.dumps([old_thread]))

    registry = SubagentRegistry(tmp_path / "runs.json")
    registry.all()

    assert registry.get(RUN_ID).engine == ""
    assert registry.get(RUN_ID).written_by == ""
    assert registry.get_thread(RUN_ID).cwd == ""
    assert registry.get_thread(RUN_ID).engine_session_id == ""


def test_an_older_decoder_keeps_a_code_session_record() -> None:
    # What an older Core does: keep known keys only, then validate.
    record = _run(engine="claude_code", cwd="/work/app", engine_pid=42, written_by="owner")
    older_fields = set(SubagentRunRecord.__dataclass_fields__) - {
        "engine", "cwd", "engine_pid", "engine_pid_started", "written_by"}
    older = {k: v for k, v in asdict(record).items() if k in older_fields}
    assert older["trigger"] in ("spawn", "followup")
    SubagentRegistry._decode(older)


def test_a_code_session_record_round_trips(tmp_path: Path) -> None:
    registry = SubagentRegistry(tmp_path / "runs.json")
    registry.register(
        _run(engine="codex", cwd="/work/app", written_by="owner"),
        thread=_thread(engine="codex", cwd="/work/app", permission="ask"),
    )
    registry.update_thread(RUN_ID, engine_session_id="thr_1", engine_model="gpt-5.5")

    again = SubagentRegistry(tmp_path / "runs.json")
    again.all()
    thread = again.get_thread(RUN_ID)
    assert (thread.engine, thread.cwd, thread.engine_session_id, thread.permission,
            thread.engine_model) == ("codex", "/work/app", "thr_1", "ask", "gpt-5.5")
    assert thread.revision == 2
    assert again.get(RUN_ID).written_by == "owner"


def test_update_thread_ignores_identity_and_unknown_fields(tmp_path: Path) -> None:
    registry = SubagentRegistry(tmp_path / "runs.json")
    registry.register(_run(engine="codex", cwd="/w"), thread=_thread(engine="codex", cwd="/w"))
    registry.update_thread(RUN_ID, thread_id="7c9e6679-7425-40de-944b-e07fc1f90ae7", parent_session_key="x", nonsense=1,
                           engine_session_id="s")
    thread = registry.get_thread(RUN_ID)
    assert thread.thread_id == RUN_ID and thread.parent_session_key == "web:owner"
    assert thread.engine_session_id == "s"


def test_a_bad_engine_field_is_refused() -> None:
    import pytest

    with pytest.raises(ValueError):
        decode_thread({**asdict(_thread()), "engine_session_id": 5})
    with pytest.raises(ValueError):
        SubagentRegistry._decode({**asdict(_run()), "engine_pid": "12"})


def test_a_flowly_run_view_has_no_engine_keys() -> None:
    view = run_view(_run(), thread=_thread())
    assert view["schemaVersion"] == 2
    for key in ("engine", "cwd", "engineSessionId", "writtenBy"):
        assert key not in view
    assert "engine" not in thread_view(_thread())


def test_an_engine_run_view_carries_them() -> None:
    thread = _thread(engine="claude_code", cwd="/work/app", engine_session_id="abc", permission="auto")
    view = run_view(_run(engine="claude_code", cwd="/work/app", written_by="owner"), thread=thread)
    assert (view["engine"], view["cwd"], view["engineSessionId"], view["writtenBy"]) == (
        "claude_code", "/work/app", "abc", "owner")
    tv = thread_view(thread)
    assert (tv["engine"], tv["cwd"], tv["engineSessionId"], tv["permission"]) == (
        "claude_code", "/work/app", "abc", "auto")


def test_code_sessions_config_defaults_and_camel_case() -> None:
    config = Config()
    cs = config.tools.code_sessions
    assert (cs.enabled, cs.permission, cs.turn_timeout_seconds, cs.approval_timeout_seconds,
            cs.max_concurrent) == (False, "auto", 7200, 1800, 3)
    assert enabled(config) is False

    loaded = Config.model_validate(convert_keys(
        {"tools": {"codeSessions": {"enabled": True, "permission": "ask", "maxConcurrent": 2}}}))
    assert loaded.tools.code_sessions.enabled is True
    assert loaded.tools.code_sessions.permission == "ask"
    assert loaded.tools.code_sessions.max_concurrent == 2


def test_engines_are_named_in_text() -> None:
    assert ENGINES == ("claude_code", "codex")
    assert ENGINE_NAMES == {"claude_code": "Claude Code", "codex": "Codex"}
