from __future__ import annotations

from backend.unity import observation
from types import SimpleNamespace

from backend.host import composition as ds
from backend.host.gateway import AgentGateway


def test_pending_observation_status_uses_registered_runtime_read_route(monkeypatch, tmp_path):
    gateway = ds.AGENT_GATEWAY
    tool_name = "vrcforge_get_runtime_observation"
    tool = gateway._tools[tool_name]
    job_id = "00000000000000000000000000000001"  # fixture-job-existing
    avatar_path = "Avatar"
    project_root = tmp_path / "unity-project"
    observed = []

    def read_pending_job(arguments):
        observed.append(arguments)
        return {
            "schema": "vrcforge.runtime_observation.v1",
            "jobId": job_id,
            "avatarPath": avatar_path,
            "coreIdentity": "fixture-core",
            "status": "pending",
            "ok": True,
            "verified": False,
            "mutationStarted": True,
            "commitState": "pending",
            "frames": [{
                "sampleIndex": 0,
                "unityFrame": 12,
                "actualElapsedSeconds": 0.5,
                "states": [{
                    "controllerIndex": 0,
                    "layerIndex": 0,
                    "layerName": "Outfit",
                    "stateHash": 1,
                }],
            }],
        }

    monkeypatch.setattr(observation, "runtime_observation_status_raw", read_pending_job)

    with gateway.resources.resource_context("runtime:runtime-route-regression"):
        result = gateway.runtime_skills.execute(
            tool_name,
            {
                "projectPath": str(project_root),
                "avatarPath": avatar_path,
                "jobId": job_id,
                "stateDetail": "inline",
                "stateSelection": {"layerName": "Outfit"},
            },
            "runtime-route-regression",
        )

    assert tool.handler is observation.runtime_observation_status_sync
    assert tool.write is False
    assert result["status"] == "executed", result
    assert result["outcome"]["status"] == "ok"
    assert result["outcome"]["jobId"] == job_id
    assert result["outcome"]["jobStatus"] == "pending"
    assert result["result"]["status"] == "pending"
    assert len(observed) == 1
    assert observed[0]["jobId"] == job_id
    assert observed[0]["avatarPath"] == avatar_path
    assert observed[0]["projectPath"] == str(project_root)
    assert result["result"]["frames"][0]["states"][0]["stateHash"] == 1


def test_runtime_observation_start_remains_in_supervised_write_registry():
    gateway = ds.AGENT_GATEWAY
    start = "vrcforge_start_runtime_observation"
    assert start not in gateway._tools
    handler = gateway._write_handlers[start]
    assert handler.requires_approved_execution_context is True
    assert handler.verification_finalize_handler is observation.runtime_observation_finalize


def test_runtime_observation_category_does_not_authorize_write_tools(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    calls = []
    gateway.register_tool(
        "vrcforge_unapproved_observation_write",
        "fixture write",
        "runtime/observation",
        lambda params: calls.append(params) or {"ok": True},
        write=True,
    )
    monkeypatch.setattr(gateway.external_config, "ensure_config", lambda: SimpleNamespace())

    result = gateway.runtime_skills.execute(
        "vrcforge_unapproved_observation_write", {}, "runtime-route-regression"
    )

    assert result["status"] == "blocked"
    assert result["error"] == "This skill cannot run directly from the runtime loop."
    assert calls == []
