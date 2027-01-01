from types import SimpleNamespace

import pytest

from backend.common import values as backend_values
from backend.host import composition
from wardrobe_outfit_workflow_service import (
    normalize_setup_outfit_terminal_payload,
    setup_outfit_timeout_payload,
)


def test_setup_outfit_wait_uses_the_narrow_app_poll_lane(monkeypatch) -> None:
    job_id = "a" * 32
    calls = []

    def invoke(_settings, tool_name, arguments, *, execution_context=None):
        calls.append((tool_name, arguments, execution_context))
        return backend_values.McpResult(
            exit_code=0,
            stdout="",
            stderr="",
            payload={
                "data": {
                    "ok": True,
                    "pending": False,
                    "status": "completed",
                    "jobId": job_id,
                    "outfitGlobalObjectId": "GlobalObjectId_V1-2-complete",
                    "committed": True,
                    "commitState": "complete",
                    "checkpointRecoveryRequired": False,
                }
            },
        )

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = composition.SETUP_OUTFIT_APPROVED_WRITE.wait_for_existing_job(
        SimpleNamespace(unity_mcp_timeout_seconds=5),
        {
            "setupOutfitPollIntervalSeconds": 0,
            "setupOutfitPollTimeoutSeconds": 1,
        },
        {"ok": True, "pending": True, "status": "pending", "jobId": job_id},
    )

    assert result["status"] == "completed"
    assert calls == [
        (
            "vrc_setup_outfit",
            {"jobId": job_id},
            {"lane": "app_setup_outfit_poll"},
        )
    ]


def test_setup_outfit_unavailable_is_terminal_failure() -> None:
    payload = {"status": "unavailable", "pending": False, "jobId": "a" * 32}
    assert normalize_setup_outfit_terminal_payload(payload)["ok"] is False


def test_setup_outfit_unavailable_after_continuation_is_recovery_required() -> None:
    payload = {
        "status": "unavailable",
        "pending": False,
        "jobId": "a" * 32,
        "steps": [{"result": {"changed": True}}],
        "mutationStarted": True,
    }

    result = normalize_setup_outfit_terminal_payload(payload)

    assert result["ok"] is False
    assert result["committed"] is True
    assert result["commitState"] == "partial"
    assert result["checkpointRecoveryRequired"] is True


def test_setup_outfit_wait_rejects_incomplete_completed_receipt(monkeypatch) -> None:
    job_id = "d" * 32
    responses = iter(
        [
            {
                "ok": True,
                "pending": True,
                "status": "running",
                "jobId": job_id,
                "outfitGlobalObjectId": "GlobalObjectId_V1-2-running",
                "mutationStarted": True,
            },
            {
                "ok": True,
                "pending": False,
                "status": "completed",
                "jobId": job_id,
            },
        ]
    )

    monkeypatch.setattr(
        composition,
        "invoke_unity_mcp",
        lambda *_args, **_kwargs: backend_values.McpResult(
            exit_code=0,
            stdout="",
            stderr="",
            payload={"data": next(responses)},
        ),
    )
    result = composition.SETUP_OUTFIT_APPROVED_WRITE.wait_for_existing_job(
        SimpleNamespace(unity_mcp_timeout_seconds=5),
        {
            "setupOutfitPollIntervalSeconds": 0,
            "setupOutfitPollTimeoutSeconds": 1,
        },
        {"ok": True, "pending": True, "status": "pending", "jobId": job_id},
    )

    assert result["ok"] is False
    assert result["status"] == "error"
    assert result["committed"] is None
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True


def test_setup_outfit_timeout_preserves_running_mutation_authority() -> None:
    job_id = "b" * 32
    last_payload = {
        "status": "running",
        "jobId": job_id,
        "avatarPath": "Avatar",
        "outfitPath": "Avatar/Outfit",
        "outfitGlobalObjectId": "GlobalObjectId_V1-2-test",
        "mutationStarted": True,
    }

    result = setup_outfit_timeout_payload(job_id, last_payload, "poll failed")

    assert result["ok"] is False
    assert result["status"] == "timeout"
    assert result["outfitGlobalObjectId"] == "GlobalObjectId_V1-2-test"
    assert result["committed"] is None
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True


def test_setup_outfit_wait_preserves_running_authority_across_bare_unavailable(monkeypatch) -> None:
    job_id = "c" * 32
    responses = iter(
        [
            {
                "ok": True,
                "pending": True,
                "status": "running",
                "jobId": job_id,
                "outfitGlobalObjectId": "GlobalObjectId_V1-2-running",
                "mutationStarted": True,
            },
            {
                "ok": False,
                "pending": False,
                "status": "unavailable",
                "jobId": job_id,
                "reason": "job_not_found_or_editor_reloaded",
            },
        ]
    )

    def invoke(_settings, _tool_name, _arguments, *, execution_context=None):
        del execution_context
        return backend_values.McpResult(
            exit_code=0,
            stdout="",
            stderr="",
            payload={"data": next(responses)},
        )

    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    result = composition.SETUP_OUTFIT_APPROVED_WRITE.wait_for_existing_job(
        SimpleNamespace(unity_mcp_timeout_seconds=5),
        {
            "setupOutfitPollIntervalSeconds": 0,
            "setupOutfitPollTimeoutSeconds": 1,
        },
        {"ok": True, "pending": True, "status": "pending", "jobId": job_id},
    )

    assert result["status"] == "unavailable"
    assert result["outfitGlobalObjectId"] == "GlobalObjectId_V1-2-running"
    assert result["committed"] is None
    assert result["commitState"] == "unknown"
    assert result["checkpointRecoveryRequired"] is True


def test_setup_stops_waiting_without_claiming_job_ended(monkeypatch):
    from unity_mcp_core_client import bind_runtime_core_dispatch
    job = {"ok": True, "pending": True, "status": "running", "jobId": "c" * 32, "mutationStarted": True}
    calls = []
    monkeypatch.setattr(composition, "invoke_unity_mcp", lambda *_a, **_k: calls.append("read") or
                        backend_values.McpResult(0, "", "", payload={"data": {**job, "status": "completed", "pending": False}}))
    with bind_runtime_core_dispatch(lambda **_: False):
        result = composition.SETUP_OUTFIT_APPROVED_WRITE.wait_for_existing_job(
            SimpleNamespace(unity_mcp_timeout_seconds=5),
            {"setupOutfitPollIntervalSeconds": 0, "setupOutfitPollTimeoutSeconds": 1}, job)
    assert not calls
    assert result["pending"] and result["jobId"] == job["jobId"] and result["waitStatus"] == "cancelled"
    assert result.get("committed") is not True and result.get("restored") is not True


@pytest.mark.parametrize("waiting", ["cancelled", "pending", "completed"])
def test_setup_approved_dispatch_queries_same_job_after_unlock_and_restart(tmp_path, monkeypatch, waiting):
    from agent_tool_wait import await_tool_observation
    from backend.unity import job_status
    from tests.test_phase1_7_interrupted_recovery_settlement import _make_project, _make_gateway, _approve_and_apply

    project, gateway = _make_project(tmp_path), _make_gateway(tmp_path)
    owner = gateway.approval_transactions
    tool, job = "vrcforge_setup_outfit", "d" * 32
    writer = composition.AGENT_GATEWAY._write_handlers[tool]
    calls = []
    received = {"ok": True, "pending": True, "jobId": job, "status": "running", "mutationStarted": True}
    done = {**received, "status": "completed", "pending": False, "committed": True, "commitState": "complete",
            "checkpointRecoveryRequired": False, "outfitGlobalObjectId": "outfit"}
    monkeypatch.setattr(composition, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(job_status, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(composition.RECOVERY_READBACK, "unity_status", SimpleNamespace(
        build_unity_status_snapshot=lambda **_: {"connected": True}))

    def invoke(settings, name, args, **kwargs):
        assert name == "vrc_setup_outfit"
        if args.get("jobId"):
            assert args == {"jobId": job} and not any(lock.locked() for lock in owner._project_write_locks.values())
            calls.append("poll")
            payload = done if waiting == "completed" or reopened else received
        else:
            calls.append("start")
            assert any(lock.locked() for lock in owner._project_write_locks.values())
            payload = received
        return backend_values.McpResult(0, "", "", payload={"data": dict(payload)})

    reopened = None
    monkeypatch.setattr(composition, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(job_status, "invoke_unity_mcp", invoke)
    owner.register_write_handler(tool, writer.description, "high", writer.handler, await_observation=writer.await_observation)
    args = {"projectPath": str(project), "avatarPath": "Avatar", "outfitPath": "Avatar/Outfit",
            "setupOutfitPollTimeoutSeconds": 1, "setupOutfitPollIntervalSeconds": 0}
    applied = _approve_and_apply(gateway, tool, args)
    assert calls == ["start"] and applied["status"] == "pending", str(applied)[:430]
    pending = applied["result"]
    assert pending["jobId"] == job and pending["pollTimeoutSeconds"] == 1
    now = [0]
    def read(route):
        now[0] += .5 if waiting == "cancelled" else 2
        return {"result": job_status.get_setup_outfit_status_sync(route["arguments"])}
    def wait(delay):
        return not now[0] or waiting != "cancelled"
    def poll(*a, **kw):
        return await_tool_observation(*a, **kw, clock=lambda: now[0])
    _, result, status = next(writer.await_observation(pending, read, wait, timeout=180, poll=poll))
    assert status == waiting and result["result"]["jobId"] == job
    reopened = _make_gateway(tmp_path)
    entry, = reopened.checkpoint_recovery._active_apply_recoveries()
    assert entry["jobId"] == job
    reopened.approval_transactions.recovery_readback_probe = composition.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback
    settled, = reopened.approval_transactions.reconcile_unsettled_apply_recoveries(project_root=str(project))
    assert settled["status"] == "done" and calls == ["start", "poll", "poll"]
