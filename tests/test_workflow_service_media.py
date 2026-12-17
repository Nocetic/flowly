"""Picture and video steps through the service: what the host advertises, a trial, a live run, its send."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from flowly.workflows.models import KINDS, STEP_ERROR_CODES
from flowly.workflows.runners.media import GENERATE
from flowly.workflows.service import WorkflowService
from tests.test_workflow_service import Host, create, run_status


@pytest.fixture
def host(tmp_path: Path) -> Host:
    return Host(tmp_path)


class Agent:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def __call__(self, profile: str, method: str, params: dict[str, Any], timeout: float) -> Any:
        self.calls.append((profile, method, dict(params)))
        names = [f"img-{index}.png" for index in range(params.get("count", 1))]
        for name in names:
            (self.home / name).write_bytes(b"\x89PNG")
        return {
            "made": len(names),
            "files": [str(self.home / name) for name in names],
            "media": [{"name": name, "mime": "image/png", "bytes": 4, "mediaId": name} for name in names],
            "model": "fal-ai/flux/dev",
        }


def picture_then_send() -> list[dict[str, Any]]:
    return [
        {"ref": "start", "kind": "when", "config": {}},
        {"ref": "pic", "kind": "image", "config": {"profile": "mira", "prompt": "A lighthouse", "count": 2}},
        {"ref": "tell", "kind": "send", "config": {"target": {"kind": "devices"}, "text": "Here they are."}},
    ]


def test_the_host_says_which_kinds_it_runs_and_every_media_code(host: Host) -> None:
    capabilities = WorkflowService.capabilities()
    assert capabilities["kinds"] == list(KINDS)
    assert {"image", "video"} <= set(capabilities["kinds"])
    for code in ("MEDIA_DAILY_LIMIT", "MEDIA_NOT_READY", "VIDEO_MODEL_MISSING", "EDIT_MODEL_MISSING"):
        assert code in capabilities["stepErrorCodes"] == list(STEP_ERROR_CODES)
    for code in ("MEDIA_NOT_READY", "VIDEO_MODEL_MISSING", "EDIT_MODEL_MISSING", "MEDIA_FROM_INVALID",
                 "MEDIA_SETTINGS_INVALID"):
        assert code in capabilities["problemCodes"]
    assert (capabilities["limits"]["imagesPerDay"], capabilities["limits"]["videosPerDay"]) == (20, 3)


async def test_a_trial_run_makes_no_picture_and_sends_nothing(host: Host, tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    service = host.service(runners=None, generate=agent)
    view = await create(service, steps=picture_then_send())
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"], "mode": "trial"}))["run"]
    done = await run_status(service, run["id"], "done")
    assert agent.calls == []
    assert host.delivered == []
    pic = next(step for step in done["steps"] if step["nodeId"] == view["nodes"][1]["id"])
    full = (await service.dispatch("profiles.workflows.runs.step",
                                   {"runId": run["id"], "nodeId": pic["nodeId"]}))
    output = (full.get("step") or full)["output"]
    assert output["files"] == []
    assert output["detail"]["wouldGenerate"]["count"] == 2
    await service.shutdown()


async def test_a_live_run_makes_the_pictures_and_the_send_carries_them(host: Host, tmp_path: Path) -> None:
    agent = Agent(tmp_path)
    service = host.service(runners=None, generate=agent)
    view = await create(service, steps=picture_then_send())
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    await run_status(service, run["id"], "done")
    assert [method for _profile, method, _params in agent.calls] == [GENERATE]
    [(target, text, files)] = host.delivered
    assert target["kind"] == "devices" and text == "Here they are."
    assert files == [str(tmp_path / "img-0.png"), str(tmp_path / "img-1.png")]
    await service.shutdown()


async def test_a_host_that_cannot_reach_an_agent_for_media_makes_nothing(host: Host) -> None:
    service = host.service(runners=None)
    view = await create(service, steps=picture_then_send())
    run = (await service.dispatch("profiles.workflows.run", {"id": view["id"]}))["run"]
    failed = await run_status(service, run["id"], "failed")
    assert "cannot make pictures" in failed["error"] or any(
        "cannot make pictures" in step["error"] for step in failed["steps"]
    )
    assert host.delivered == []
    await service.shutdown()
