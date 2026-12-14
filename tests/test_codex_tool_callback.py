"""Tests for the Flowly-tools MCP callback + Codex config migration.

Covers the three new pieces that give the codex_session runtime
reference parity with the upstream "App-Server Runtime" feature:

  * ``flowly.codex.tools_mcp_server`` — the official-SDK stdio MCP
    server that exposes a curated subset of Flowly tools to Codex.
  * ``flowly.codex.tool_migration`` — idempotent ``~/.codex/config.toml``
    managed-block writer that registers the callback.
  * ``CodexSession``'s ``mcpServer/elicitation/request`` handling —
    auto-accept for our own ``flowly-tools`` server, decline otherwise.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from flowly.codex import tool_migration as tm
from flowly.codex.session import CodexSession, CodexSessionConfig
from flowly.codex.tools_mcp_server import _StdioMCPServer

# ---------------------------------------------------------------------------
# Minimal self-contained fake transport (avoids cross-test-module coupling)
# ---------------------------------------------------------------------------


class _MiniFakeClient:
    """Just enough of CodexAppServerClient to drive one scripted turn."""

    def __init__(self) -> None:
        self._responses: dict[str, list] = {}
        self._server_requests: list[dict] = []
        self._notifications: list[dict] = []
        self.responses_sent: list[tuple] = []
        self.exit_code = None

    def script_response(self, method: str, result) -> None:
        self._responses.setdefault(method, []).append(result)

    def script_server_request(self, req_id: int, method: str, params: dict) -> None:
        self._server_requests.append({"id": req_id, "method": method, "params": params})

    def script_notification(self, method: str, params: dict | None = None) -> None:
        self._notifications.append({"method": method, "params": params or {}})

    async def request(self, method, params=None, *, timeout=None):
        if self._responses.get(method):
            return self._responses[method].pop(0)
        return {}

    async def respond(self, req_id, result) -> None:
        self.responses_sent.append((req_id, result))

    async def respond_error(self, req_id, code, message, data=None) -> None:
        self.responses_sent.append((req_id, {"error": message}))

    async def take_server_request(self, timeout=0):
        return self._server_requests.pop(0) if self._server_requests else None

    async def take_notification(self, timeout=0):
        return self._notifications.pop(0) if self._notifications else None

    def is_alive(self) -> bool:
        return True

    def stderr_tail(self, n: int = 20):
        return []

    async def close(self) -> None:
        pass


@pytest.fixture
def mini_session(monkeypatch):
    def _factory(approval_callback=None):
        fake = _MiniFakeClient()
        session = CodexSession(
            config=CodexSessionConfig(codex_bin="codex-stub", turn_timeout_s=5.0,
                                      post_tool_quiet_timeout_s=2.0),
            approval_callback=approval_callback,
        )

        async def fake_ensure_client():
            session._client = fake
            return fake

        monkeypatch.setattr(session, "ensure_client", fake_ensure_client)
        return session, fake

    return _factory


# ---------------------------------------------------------------------------
# MCP server protocol
# ---------------------------------------------------------------------------


class _StubTool:
    def __init__(self, name: str, result: str = "ok") -> None:
        self._name = name
        self._result = result
        self.calls: list[dict] = []

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return f"{self._name} description"

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {"q": {"type": "string"}}}

    async def execute(self, **kwargs) -> str:
        self.calls.append(kwargs)
        return self._result


def _run(coro):
    # asyncio.run fully owns the loop lifecycle, so these tests are immune to
    # event-loop state another test in the suite may have left behind — which
    # previously made them fail only when run as part of the full suite.
    return asyncio.run(coro)


class TestMCPServerProtocol:
    def test_server_metadata_comes_from_official_core(self):
        srv = _StdioMCPServer({})
        options = srv._server.create_initialization_options()
        assert options.server_name == "flowly-tools"
        assert options.server_version
        assert "stateless" in options.instructions.lower()

    def test_tools_list_returns_schemas(self):
        srv = _StdioMCPServer({"web_search": _StubTool("web_search")})
        tools = _run(srv.list_tools()).tools
        assert len(tools) == 1
        assert tools[0].name == "web_search"
        assert tools[0].input_schema["type"] == "object"
        assert tools[0].annotations.read_only_hint is True
        assert tools[0].annotations.open_world_hint is True

    def test_tools_call_dispatches(self):
        tool = _StubTool("web_search", result="hits")
        srv = _StdioMCPServer({"web_search": tool})
        reply = _run(srv.call_tool("web_search", {"q": "x"}))
        assert tool.calls == [{"q": "x"}]
        assert reply.content[0].text == "hits"
        assert reply.is_error is False

    def test_tools_call_unknown_tool_is_error(self):
        reply = _run(_StdioMCPServer({}).call_tool("nope"))
        assert reply.is_error is True

    def test_tools_call_error_string_marks_iserror(self):
        srv = _StdioMCPServer({"t": _StubTool("t", result="Error: boom")})
        reply = _run(srv.call_tool("t"))
        assert reply.is_error is True

    def test_json_result_is_native_structured_content(self):
        srv = _StdioMCPServer({"t": _StubTool("t", result=json.dumps({"ok": True}))})
        reply = _run(srv.call_tool("t"))
        assert reply.structured_content == {"ok": True}
        assert reply.is_error is False

    def test_cancellation_reaches_tool(self):
        cancelled = asyncio.Event()

        class _SlowTool(_StubTool):
            async def execute(self, **kwargs):
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cancelled.set()
                    raise

        async def _scenario():
            srv = _StdioMCPServer({"slow": _SlowTool("slow")})
            task = asyncio.create_task(srv.call_tool("slow"))
            await asyncio.sleep(0)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

        _run(_scenario())
        assert cancelled.is_set()

    def test_independent_calls_can_run_concurrently(self):
        active = 0
        max_active = 0

        class _ConcurrentTool(_StubTool):
            async def execute(self, **kwargs):
                nonlocal active, max_active
                active += 1
                max_active = max(max_active, active)
                await asyncio.sleep(0.02)
                active -= 1
                return "ok"

        async def _scenario():
            srv = _StdioMCPServer({"work": _ConcurrentTool("work")})
            await asyncio.gather(srv.call_tool("work"), srv.call_tool("work"))

        _run(_scenario())
        assert max_active == 2

    def test_reply_media_becomes_native_content(self, tmp_path):
        from flowly.agent.reply_media import media_envelope

        image = tmp_path / "result.png"
        image.write_bytes(b"png")
        srv = _StdioMCPServer({
            "image": _StubTool(
                "image",
                result=media_envelope([str(image)], "generated"),
            ),
        })
        reply = _run(srv.call_tool("image"))
        assert reply.content[0].text == "generated"
        assert reply.content[1].type == "image"
        assert reply.content[1].mime_type == "image/png"


    def test_every_tool_it_lends_only_looks(self, tmp_path, monkeypatch):
        # Codex reaches this process from a code session, which a workflow
        # never starts in a trial (a code step does not run in one, and a
        # step's turn has code_session off). Every tool here is a read, as its
        # readOnlyHint says, so there is nothing a trial would have to refuse.
        from flowly.agent.tools.effects import safe_effect
        from flowly.codex.tools_mcp_server import EXPOSED_TOOLS, _build_tools

        monkeypatch.setenv("FLOWLY_HOME", str(tmp_path / "home"))
        tools = _build_tools()
        assert {"web_fetch", "web_extract", "web_search", "skill_view", "skills_list"} <= set(tools)
        assert set(tools) <= set(EXPOSED_TOOLS)
        for name, tool in tools.items():
            assert safe_effect(tool, {}) == "read", name


# ---------------------------------------------------------------------------
# Config migration
# ---------------------------------------------------------------------------


class TestMigration:
    def test_render_block_has_markers_and_server(self):
        block = tm.render_managed_block(python_bin="/py", env={"A": "B"})
        assert tm._MARKER in block
        assert tm._END_MARKER in block
        assert "[mcp_servers.flowly-tools]" in block
        assert 'command = "/py"' in block
        assert 'flowly.codex.tools_mcp_server' in block

    def test_migrate_writes_config(self, tmp_path):
        target = tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/usr/bin/python3",
        )
        assert target.exists()
        text = target.read_text()
        assert "[mcp_servers.flowly-tools]" in text
        assert text.count(tm._MARKER) == 1

    def test_migrate_pins_pythonpath_to_flowly_root(self, tmp_path):
        # The callback subprocess is spawned by codex with a foreign cwd
        # and no PYTHONPATH; the managed block must pin the running
        # flowly's package root so the import resolves deterministically
        # even when a worktree venv's editable-install points elsewhere.
        from pathlib import Path

        import flowly
        root = str(Path(flowly.__file__).resolve().parent.parent)
        target = tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/usr/bin/python3",
        )
        text = target.read_text()
        assert "PYTHONPATH" in text
        assert root in text

    def test_migrate_is_idempotent(self, tmp_path):
        tm.migrate_flowly_tools_to_codex(codex_home=str(tmp_path), python_bin="/p")
        target = tm.migrate_flowly_tools_to_codex(codex_home=str(tmp_path), python_bin="/p")
        text = target.read_text()
        # Exactly one managed block after two runs.
        assert text.count(tm._MARKER) == 1
        assert text.count("[mcp_servers.flowly-tools]") == 1

    def test_migrate_preserves_user_content(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text(
            'model = "gpt-5.5"\n\n'
            '[projects."/home/x"]\ntrust_level = "trusted"\n'
        )
        tm.migrate_flowly_tools_to_codex(codex_home=str(tmp_path), python_bin="/p")
        text = cfg.read_text()
        assert 'model = "gpt-5.5"' in text
        assert '[projects."/home/x"]' in text
        assert "[mcp_servers.flowly-tools]" in text
        # Managed block lands before the first table so root keys stay
        # root-scoped — i.e. mcp_servers header precedes the projects one.
        assert text.index("[mcp_servers.flowly-tools]") < text.index('[projects."/home/x"]')

    def test_migrate_inserts_root_key_before_first_table(self, tmp_path):
        # The root-scoped `model` key must remain above any table header.
        cfg = tmp_path / "config.toml"
        cfg.write_text('[a]\nx = 1\n')
        tm.migrate_flowly_tools_to_codex(codex_home=str(tmp_path), python_bin="/p")
        text = cfg.read_text()
        assert text.index(tm._MARKER) < text.index("[a]")


class TestPolicyMigration:
    """Sandbox + approval policy: the only place these settings take effect
    (thread/start can't carry them), and the policy-only path used when the
    runtime is kept isolated (expose_flowly_tools=False)."""

    def test_approval_mapping(self):
        assert tm._approval_to_codex("on-request") == "on-request"
        assert tm._approval_to_codex("never") == "never"
        # codex dropped approval_policy = "untrusted" and refuses the whole
        # config on it; auto-review is on-request + the auto_review reviewer.
        assert tm._approval_to_codex("auto-review") == "on-request"
        # No 1:1 codex equivalent → safest prompt-first policy.
        assert tm._approval_to_codex("granular") == "on-request"
        assert tm._approval_to_codex("bogus") == "on-request"
        assert tm._approval_to_codex(None) == "on-request"

    def test_approvals_reviewer_mapping(self):
        assert tm._approvals_reviewer_for("auto-review") == "auto_review"
        for policy in ("on-request", "never", "granular", "bogus", None):
            assert tm._approvals_reviewer_for(policy) is None

    def test_auto_review_writes_config_codex_accepts(self, tmp_path):
        import tomllib
        target = tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/p",
            approval_policy=tm._approval_to_codex("auto-review"),
            approvals_reviewer=tm._approvals_reviewer_for("auto-review"),
        )
        text = target.read_text()
        assert "untrusted" not in text
        parsed = tomllib.loads(text)
        assert parsed["approval_policy"] == "on-request"
        assert parsed["approvals_reviewer"] == "auto_review"
        # Root keys must precede the first table.
        assert text.index("approvals_reviewer") < text.index("[mcp_servers.flowly-tools]")

    def test_render_omits_reviewer_when_unset(self):
        block = tm.render_managed_block(
            python_bin="/py", env={}, approval_policy="never",
        )
        assert "approvals_reviewer" not in block

    def test_sandbox_mapping_only_emits_valid_profiles(self):
        # codex refuses the whole config on an unknown profile, so we only ever
        # emit the three it recognises.
        assert tm._sandbox_to_permission("read-only") == ":read-only"
        assert tm._sandbox_to_permission("workspace-write") == ":workspace"
        assert tm._sandbox_to_permission("full-access") == ":danger-full-access"
        assert tm._sandbox_to_permission("bogus") == ":workspace"

    def test_render_writes_approval_policy_root_level(self):
        block = tm.render_managed_block(
            python_bin="/py", env={}, approval_policy="on-request",
            default_permissions=":read-only",
        )
        assert 'approval_policy = "on-request"' in block
        # Root keys must precede the first table (the callback block).
        assert block.index("approval_policy") < block.index("[mcp_servers.flowly-tools]")

    def test_render_policy_only_omits_callback(self):
        block = tm.render_managed_block(
            python_bin="/py", env={"A": "B"},
            approval_policy="never", default_permissions=":workspace",
            include_callback=False,
        )
        assert "[mcp_servers.flowly-tools]" not in block
        assert 'approval_policy = "never"' in block
        assert 'default_permissions = ":workspace"' in block
        # Markers still present so strip/insert round-trips the block.
        assert tm._MARKER in block and tm._END_MARKER in block

    def test_migrate_callback_path_also_writes_approval(self, tmp_path):
        target = tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/p",
            approval_policy="on-request",
        )
        text = target.read_text()
        assert "[mcp_servers.flowly-tools]" in text
        assert 'approval_policy = "on-request"' in text

    def test_migrate_policy_only_writes_policy_without_callback(self, tmp_path):
        target = tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/p",
            default_permissions=":read-only", approval_policy="never",
            include_callback=False,
        )
        text = target.read_text()
        assert "[mcp_servers.flowly-tools]" not in text
        assert 'approval_policy = "never"' in text
        assert 'default_permissions = ":read-only"' in text

    def test_migrate_approval_policy_before_first_table(self, tmp_path):
        cfg = tmp_path / "config.toml"
        cfg.write_text('[projects."/x"]\ntrust_level = "trusted"\n')
        tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/p",
            approval_policy="on-request",
        )
        text = cfg.read_text()
        assert text.index("approval_policy") < text.index('[projects."/x"]')

    def test_migrate_policy_only_is_valid_toml(self, tmp_path):
        import tomllib
        target = tm.migrate_flowly_tools_to_codex(
            codex_home=str(tmp_path), python_bin="/p",
            default_permissions=":workspace", approval_policy="on-request",
            approvals_reviewer="auto_review", include_callback=False,
        )
        parsed = tomllib.loads(target.read_text())
        assert parsed["approval_policy"] == "on-request"
        assert parsed["approvals_reviewer"] == "auto_review"
        assert parsed["default_permissions"] == ":workspace"


# ---------------------------------------------------------------------------
# Elicitation handling (session server-request dialect)
# ---------------------------------------------------------------------------


class TestElicitationHandling:
    @pytest.mark.asyncio
    async def test_flowly_tools_elicitation_auto_accepts(
        self, mini_session,
    ) -> None:
        session, fake = mini_session()
        fake.script_response("thread/start", {"threadId": "thr_a"})
        fake.script_server_request(
            42, "mcpServer/elicitation/request", {"serverName": "flowly-tools"},
        )
        fake.script_notification("turn/completed", {})

        await session.run_turn("call a flowly tool")
        assert fake.responses_sent
        req_id, result = fake.responses_sent[0]
        assert req_id == 42
        assert result["action"] == "accept"

    @pytest.mark.asyncio
    async def test_other_server_elicitation_declines(
        self, mini_session,
    ) -> None:
        session, fake = mini_session()
        fake.script_response("thread/start", {"threadId": "thr_a"})
        fake.script_server_request(
            43, "mcpServer/elicitation/request", {"serverName": "some-other-mcp"},
        )
        fake.script_notification("turn/completed", {})

        await session.run_turn("call some other mcp tool")
        assert fake.responses_sent
        req_id, result = fake.responses_sent[0]
        assert req_id == 43
        assert result["action"] == "decline"

    @pytest.mark.asyncio
    async def test_elicitation_bypasses_approval_callback_dialect(
        self, mini_session,
    ) -> None:
        # Even with an approval_callback wired (which speaks the
        # {"decision": ...} dialect), elicitation must use {"action": ...}.
        async def callback(req):
            return {"decision": "approved"}

        session, fake = mini_session(approval_callback=callback)
        fake.script_response("thread/start", {"threadId": "thr_a"})
        fake.script_server_request(
            44, "mcpServer/elicitation/request", {"serverName": "flowly-tools"},
        )
        fake.script_notification("turn/completed", {})

        await session.run_turn("x")
        _req_id, result = fake.responses_sent[0]
        assert "action" in result and "decision" not in result
