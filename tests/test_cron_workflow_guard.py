"""A workflow's schedule belongs to the flow, not to the agent or the app.

A schedule trigger of a saved flow is a scheduler job with
``source == "workflow"`` and ``payload.kind == "workflow"``
(``flowly.workflows.schedule``). Only the workflow service may change it:
the agent's ``cron`` tool does not list it and refuses to change, run or
delete it, and the app's ``cron.*`` RPCs refuse the same, while ``cron.list``
still returns it with its ``source`` so a client can leave it out itself.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from flowly.agent.tools.cron import CronTool
from flowly.channels import feature_rpc
from flowly.channels.feature_rpc import FeatureRpcError
from flowly.cron.service import CronService
from flowly.cron.types import CronJob, CronSchedule

REFUSAL = "Error: this schedule belongs to a workflow; change or turn off the flow instead."
RPC_REFUSAL = "This schedule belongs to a workflow; change or turn off the flow instead."
EVERY_HOUR = CronSchedule(kind="every", every_ms=3_600_000)
EVERY_MINUTE = CronSchedule(kind="every", every_ms=60_000)


@pytest.fixture
def svc(tmp_path: Path) -> CronService:
    service = CronService(store_path=tmp_path / "jobs.json")  # never started: nothing fires
    ran: list[str] = []

    async def on_job(job: CronJob) -> str:
        ran.append(job.id)
        return "done"

    service.on_job = on_job
    service.ran = ran  # type: ignore[attr-defined]
    return service


@pytest.fixture
def tool(svc: CronService) -> CronTool:
    return CronTool(cron_service=svc)


@pytest.fixture
def wired(svc: CronService, monkeypatch: pytest.MonkeyPatch) -> CronService:
    """Serve the feature RPCs from this test's service."""
    monkeypatch.setattr(feature_rpc, "_cron_provider", lambda: svc)
    return svc


def _flow_job(svc: CronService, name: str = "Morning digest", **extra) -> CronJob:
    """A job exactly as ``flowly.workflows.schedule.sync`` adds one."""
    fields = dict(
        payload_kind="workflow",
        workflow_id="wf1",
        node_id="n1",
        source="workflow",
        source_id="wf1:n1",
    )
    fields.update(extra)
    return svc.add_job(name=name, schedule=EVERY_MINUTE, message="starts a flow", **fields)


def _own_job(svc: CronService, name: str = "Water the plants") -> CronJob:
    return svc.add_job(name=name, schedule=EVERY_HOUR, message="Remind me to water the plants.")


def _snapshot(svc: CronService, job_id: str) -> tuple:
    job = next(
        j for j in svc.list_jobs(include_disabled=True, include_archived=True) if j.id == job_id
    )
    return (
        job.name, job.enabled, job.lifecycle, job.schedule.kind, job.schedule.every_ms,
        job.payload.message, job.source, job.source_id, job.state.last_run_at_ms,
    )


# ── the agent's cron tool ───────────────────────────────────────────


class TestToolHidesFlowJobs:
    async def test_list_leaves_out_flow_jobs(self, svc, tool):
        own = _own_job(svc)
        flow = _flow_job(svc)

        out = await tool.execute(action="list")

        assert own.id in out
        assert flow.id not in out
        assert "Morning digest" not in out

    async def test_list_with_history_leaves_out_flow_jobs(self, svc, tool):
        flow = _flow_job(svc)
        svc.remove_job(flow.id)  # archived, as a paused flow's job is

        out = await tool.execute(action="list", include_archived=True)

        assert flow.id not in out
        assert out == "No scheduled jobs."

    async def test_only_flow_jobs_reads_as_no_jobs(self, svc, tool):
        _flow_job(svc)

        assert await tool.execute(action="list") == "No scheduled jobs."

    async def test_status_counts_only_the_agents_own_jobs(self, svc, tool):
        _own_job(svc)
        _flow_job(svc)
        _flow_job(svc, name="Weekly report", workflow_id="wf2", source_id="wf2:n1")

        out = await tool.execute(action="status")

        assert "Total jobs: 1" in out

    async def test_status_next_job_ignores_flow_jobs(self, svc, tool):
        _flow_job(svc)  # due in a minute

        out = await tool.execute(action="status")

        assert "Total jobs: 0" in out
        assert "Next job" not in out

    async def test_status_next_job_is_the_agents_own(self, svc, tool):
        _own_job(svc)  # due in an hour
        _flow_job(svc)  # due in a minute

        out = await tool.execute(action="status")

        assert "Next job: in 59m" in out or "Next job: in 1h" in out


class TestToolRefusesFlowJobs:
    @pytest.mark.parametrize(
        "action, extra",
        [
            ("update", {"name": "Renamed"}),
            ("update", {"schedule": "every 2h"}),
            ("remove", {}),
            ("purge", {}),
            ("run", {}),
            ("enable", {}),
            ("disable", {}),
        ],
    )
    async def test_refused_and_left_as_it_was(self, svc, tool, action, extra):
        flow = _flow_job(svc)
        before = _snapshot(svc, flow.id)

        out = await tool.execute(action=action, job_id=flow.id, **extra)

        assert out == REFUSAL
        assert _snapshot(svc, flow.id) == before
        assert svc.ran == []

    @pytest.mark.parametrize("action", ["update", "remove", "purge", "run"])
    async def test_refused_when_named_rather_than_by_id(self, svc, tool, action):
        flow = _flow_job(svc)
        before = _snapshot(svc, flow.id)
        extra = {"name": "Renamed"} if action == "update" else {}

        out = await tool.execute(action=action, job_id="Morning digest", **extra)

        assert out == REFUSAL
        assert _snapshot(svc, flow.id) == before
        assert svc.ran == []

    async def test_purge_never_reaches_a_flow_job_that_shares_a_name(self, svc, tool):
        own = _own_job(svc, name="Morning digest")
        flow = _flow_job(svc)

        out = await tool.execute(action="purge", job_id="Morning digest")

        assert out == REFUSAL
        ids = {j.id for j in svc.list_jobs(include_disabled=True, include_archived=True)}
        assert {own.id, flow.id} <= ids

    async def test_archived_flow_job_cannot_be_purged(self, svc, tool):
        flow = _flow_job(svc)
        svc.remove_job(flow.id)

        out = await tool.execute(action="purge", job_id=flow.id)

        assert out == REFUSAL
        ids = {j.id for j in svc.list_jobs(include_disabled=True, include_archived=True)}
        assert flow.id in ids

    async def test_kind_alone_marks_a_flow_job(self, svc, tool):
        flow = _flow_job(svc, source=None, source_id=None)

        assert await tool.execute(action="remove", job_id=flow.id) == REFUSAL

    async def test_source_alone_marks_a_flow_job(self, svc, tool):
        flow = _flow_job(svc, payload_kind="agent_turn", workflow_id=None, node_id=None)

        assert await tool.execute(action="remove", job_id=flow.id) == REFUSAL

    async def test_the_agents_own_jobs_are_unchanged(self, svc, tool):
        own = _own_job(svc)
        _flow_job(svc)

        assert "Updated job" in await tool.execute(action="update", job_id=own.id, name="Plants")
        assert "disabled" in await tool.execute(action="disable", job_id=own.id)
        assert "enabled" in await tool.execute(action="enable", job_id=own.id)
        assert "Ran job" in await tool.execute(action="run", job_id=own.id)
        assert svc.ran == [own.id]
        assert "Archived job" in await tool.execute(action="remove", job_id=own.id)
        assert "Permanently purged" in await tool.execute(action="purge", job_id=own.id)

    def test_effects_are_unchanged(self, tool):
        assert tool.effect_of({"action": "list"}) == "read"
        assert tool.effect_of({"action": "status"}) == "read"
        assert tool.effect_of({"action": "remove"}) == "local"
        assert tool.effect_of({"action": "purge"}) == "local"
        assert tool.effect_of({"action": "disable"}) == "local"
        assert tool.effect_of({"action": "run"}) == "outward"


# ── the app's cron RPCs ─────────────────────────────────────────────


def _refused(excinfo: pytest.ExceptionInfo[FeatureRpcError]) -> None:
    assert excinfo.value.code == "FORBIDDEN"
    assert excinfo.value.message == RPC_REFUSAL


class TestRpcRefusesFlowJobs:
    def test_list_still_returns_flow_jobs_with_their_source(self, wired):
        own = _own_job(wired)
        flow = _flow_job(wired)

        jobs = {j["id"]: j for j in feature_rpc.cron_list({})["jobs"]}

        assert jobs[flow.id]["source"] == "workflow"
        assert jobs[flow.id]["sourceId"] == "wf1:n1"
        assert jobs[flow.id]["payload"]["kind"] == "workflow"
        assert jobs[own.id]["source"] is None

    @pytest.mark.parametrize(
        "params",
        [
            {"enabled": False},
            {"enabled": True},
            {"updates": {"name": "Renamed"}},
            {"updates": {"schedule": {"kind": "every", "everyMs": 7_200_000}}},
            {"updates": {"source": None}},
        ],
    )
    def test_update_refused(self, wired, params):
        flow = _flow_job(wired)
        before = _snapshot(wired, flow.id)

        with pytest.raises(FeatureRpcError) as excinfo:
            feature_rpc.cron_update({"id": flow.id, **params})

        _refused(excinfo)
        assert _snapshot(wired, flow.id) == before

    def test_update_by_name_refused(self, wired):
        flow = _flow_job(wired)
        before = _snapshot(wired, flow.id)

        with pytest.raises(FeatureRpcError) as excinfo:
            feature_rpc.cron_update({"id": "Morning digest", "updates": {"name": "Renamed"}})

        _refused(excinfo)
        assert _snapshot(wired, flow.id) == before

    def test_update_cannot_hand_a_job_to_a_flow(self, wired):
        own = _own_job(wired)
        before = _snapshot(wired, own.id)

        with pytest.raises(FeatureRpcError) as excinfo:
            feature_rpc.cron_update({"id": own.id, "updates": {"source": "workflow"}})

        _refused(excinfo)
        assert _snapshot(wired, own.id) == before

    def test_add_cannot_make_a_flow_job(self, wired):
        with pytest.raises(FeatureRpcError) as excinfo:
            feature_rpc.cron_add({
                "name": "Sneaky",
                "message": "hi",
                "schedule": {"kind": "every", "everyMs": 3_600_000},
                "source": "workflow",
                "sourceId": "wf9:n1",
            })

        _refused(excinfo)
        assert wired.list_jobs(include_disabled=True, include_archived=True) == []

    @pytest.mark.parametrize("purge", [False, True])
    @pytest.mark.parametrize("by", ["id", "name"])
    def test_remove_refused(self, wired, purge, by):
        flow = _flow_job(wired)
        before = _snapshot(wired, flow.id)
        ref = flow.id if by == "id" else flow.name

        with pytest.raises(FeatureRpcError) as excinfo:
            feature_rpc.cron_remove({"id": ref, "purge": purge})

        _refused(excinfo)
        assert _snapshot(wired, flow.id) == before

    def test_purge_of_an_archived_flow_job_refused(self, wired):
        flow = _flow_job(wired)
        wired.remove_job(flow.id)

        with pytest.raises(FeatureRpcError) as excinfo:
            feature_rpc.cron_remove({"id": flow.id, "purge": True})

        _refused(excinfo)
        ids = {j.id for j in wired.list_jobs(include_disabled=True, include_archived=True)}
        assert flow.id in ids

    @pytest.mark.parametrize("wait", [True, False])
    async def test_run_refused(self, wired, wait):
        flow = _flow_job(wired)
        before = _snapshot(wired, flow.id)

        with pytest.raises(FeatureRpcError) as excinfo:
            await feature_rpc.cron_run({"id": flow.id, "wait": wait})

        _refused(excinfo)
        assert wired.running_runs() == []
        assert wired.ran == []
        assert _snapshot(wired, flow.id) == before

    async def test_the_apps_own_routines_are_unchanged(self, wired):
        own = _own_job(wired)
        _flow_job(wired)

        assert feature_rpc.cron_update({"id": own.id, "enabled": False})["job"]["enabled"] is False
        assert feature_rpc.cron_update({"id": own.id, "updates": {"name": "Plants"}})["job"]["name"] == "Plants"
        assert (await feature_rpc.cron_run({"id": own.id}))["ok"] is True
        assert wired.ran == [own.id]
        assert feature_rpc.cron_remove({"id": own.id})["archived"] is True
        assert feature_rpc.cron_remove({"id": own.id, "purge": True})["purged"] is True
        added = feature_rpc.cron_add({
            "name": "Stretch",
            "message": "Stand up and stretch.",
            "schedule": {"kind": "every", "everyMs": 3_600_000},
            "source": "routine",
        })
        assert added["job"]["source"] == "routine"


class _JsonRequest:
    def __init__(self, body: dict) -> None:
        self._body = body

    async def json(self) -> dict:
        return self._body


class TestRunNowAndOfflineCli:
    """The gateway's HTTP run-now and the CLI's offline path refuse a flow's job too."""

    @pytest.mark.parametrize("by", ["id", "name"])
    async def test_run_now_over_http_answers_403_and_runs_nothing(self, svc, by):
        from functools import partial

        from flowly.cli.gateway_cmd import run_cron_job_now
        from flowly.gateway.server import GatewayServer

        flow = _flow_job(svc)
        before = _snapshot(svc, flow.id)
        server = GatewayServer(host="127.0.0.1", on_cron_run=partial(run_cron_job_now, svc))

        response = await server._handle_cron_run(_JsonRequest({"job_id": getattr(flow, by)}))

        assert response.status == 403
        assert __import__("json").loads(response.text) == {"error": RPC_REFUSAL}
        assert svc.ran == []
        assert _snapshot(svc, flow.id) == before

    async def test_run_now_over_http_still_runs_the_owners_routines(self, svc):
        from functools import partial

        from flowly.cli.gateway_cmd import run_cron_job_now
        from flowly.gateway.server import GatewayServer

        own = _own_job(svc)
        _flow_job(svc)
        server = GatewayServer(host="127.0.0.1", on_cron_run=partial(run_cron_job_now, svc))

        response = await server._handle_cron_run(_JsonRequest({"job_id": own.id}))

        assert response.status == 200
        assert svc.ran == [own.id]

    @pytest.fixture
    def offline(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> CronService:
        """The CLI with no gateway running: the file is the schedule."""
        from flowly.cli import cron_cmd
        from flowly.config import loader

        monkeypatch.setattr(cron_cmd, "_ask_running_gateway", lambda *args, **kwargs: (False, None))
        monkeypatch.setattr(loader, "get_data_dir", lambda: tmp_path)
        return CronService(store_path=tmp_path / "cron" / "jobs.json")

    @pytest.mark.parametrize("args", [
        ["remove", "{id}"], ["remove", "{name}"], ["remove", "{id}", "--purge"],
        ["enable", "{id}"], ["enable", "{id}", "--disable"],
    ])
    def test_offline_cli_refuses_a_flows_job(self, offline, args):
        from typer.testing import CliRunner

        from flowly.cli.cron_cmd import cron_app

        flow = _flow_job(offline)
        before = _snapshot(offline, flow.id)

        result = CliRunner().invoke(
            cron_app, [arg.format(id=flow.id, name=flow.name) for arg in args],
        )

        assert result.exit_code == 1
        assert "belongs to a workflow" in " ".join(result.output.split())
        assert _snapshot(CronService(store_path=offline.store_path), flow.id) == before

    def test_offline_cli_still_changes_the_owners_routines(self, offline):
        from typer.testing import CliRunner

        from flowly.cli.cron_cmd import cron_app

        own = _own_job(offline)
        _flow_job(offline)

        assert CliRunner().invoke(cron_app, ["enable", own.id, "--disable"]).exit_code == 0
        assert CliRunner().invoke(cron_app, ["remove", own.id]).exit_code == 0
        job = next(
            j for j in CronService(store_path=offline.store_path).list_jobs(
                include_disabled=True, include_archived=True,
            ) if j.id == own.id
        )
        assert job.lifecycle == "archived"
