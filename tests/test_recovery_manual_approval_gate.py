from __future__ import annotations

from dataclasses import replace

import asyncio
from pathlib import Path

import pytest

import backend.approval.recovery
from backend.host import composition
from agent_approval_policy import OWNED_ROLLBACK_ARGUMENT
from backend.host.gateway import AgentGateway
from agent_task_loop import TASK_LOOP_SCHEMA
from dashboard_api_models import AgentApprovalScopeRequest
from tests.test_recovery_safety_scope import scoped_incident


def _full_auto_gateway(tmp_path: Path) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "roslyn_full_auto"
    config.roslyn_risk_acknowledged = True
    gateway.external_config.save_config(config)
    return gateway


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_checkpoint_restore_without_owned_recovery_obeys_current_mode(
    tmp_path: Path, monkeypatch, mode: str,
) -> None:
    recovery = {
        "id": "recovery-zero-effect-blocked",
        "checkpointId": "checkpoint-zero-effect-blocked",
        "status": "needs_recovery",
        "zeroEffectAutoLaunchBlocked": True,
    }
    monkeypatch.setattr(
        backend.approval.recovery.AgentCheckpointRecoveryService,
        "_active_apply_recoveries",
        lambda _service: [recovery],
    )
    gateway = _full_auto_gateway(tmp_path)
    with gateway.external_config.edit_config() as config:
        config.execution_mode = mode
    service = gateway.approval_transactions
    calls = []
    service.register_write_handler(
        "vrcforge_restore_checkpoint",
        "Restore a checkpoint for an interrupted approved write.",
        "high",
        lambda arguments: calls.append(dict(arguments)) or {"ok": True, "status": "rolled_back"},
    )
    arguments = {
        "checkpointId": recovery["checkpointId"],
        "recoveryId": recovery["id"],
        "preview": False,
    }

    requested = service.create_apply_request(
        {"target_tool": "vrcforge_restore_checkpoint", "arguments": arguments}
    )
    approval = requested["approval"]
    prepared = service.prepare_external_mcp_write("vrcforge_restore_checkpoint", arguments)
    for source in (approval, prepared):
        assert "_vrcforge_incident_restore_auto" not in source["arguments"]
        assert OWNED_ROLLBACK_ARGUMENT not in source["arguments"]
    if mode == "roslyn_full_auto":
        assert requested["autoApproved"] and requested["status"] == "rolled_back"
        assert not approval.get("requiresExplicitApproval") and not approval.get("autoApprovalBlocked")
        assert prepared["requiresUserConfirmation"] is False and not prepared["confirmationReason"]
        assert len(calls) == 1 and calls[0]["checkpointId"] == recovery["checkpointId"]
    else:
        assert requested["status"] == "pending" and not calls
        assert approval["requiresExplicitApproval"] is True
        assert approval["autoApprovalBlocked"] is True
        assert "approved task's exact recovery scope" in approval["explicitApprovalReason"]
        assert prepared["requiresUserConfirmation"] is True
        assert "approved task's exact recovery scope" in prepared["confirmationReason"]


@pytest.mark.parametrize("changed_scope", [None, "taskId", "projectRoot", "planMode", "checkpoint", "explicit", "invalid_footprint"])
def test_checkpoint_restore_reuses_only_the_approved_incident_scope(tmp_path, monkeypatch, changed_scope):
    gateway, project, controller, checkpoint, _ = scoped_incident(tmp_path)
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "approval"
    gateway.external_config.save_config(config)
    service = gateway.approval_transactions
    seed = {
        "schema": TASK_LOOP_SCHEMA, "taskId": "exact-task", "sessionId": "session", "turnId": "turn",
        "objective": "Repair the controller", "projectRoot": str(project), "exposureLayer": "execution",
    }
    if changed_scope == "invalid_footprint":
        checkpoint = {**checkpoint, "archiveAbsentFiles": ["Assets/../outside.txt"]}
    incident = service._start_apply_recovery({
        "id": "approved-exact-write", "targetTool": "vrcforge_manage_fx_animator", "approvedAt": "approved",
        "taskContext": seed,
    }, {"projectRoot": str(project)}, checkpoint)
    controller.write_text("partially saved controller", encoding="utf-8")
    incident = service._finish_apply_recovery(incident, status="needs_recovery", resolution="write_partial_failure",
                                              write_failure={"commitState": "partial"})
    if changed_scope == "invalid_footprint":
        assert incident["status"] == "needs_recovery"
        assert "writePostFileState" not in incident
    calls = []
    service.register_write_handler("vrcforge_restore_checkpoint", "Restore an exact checkpoint", "high",
                                   lambda arguments: calls.append(dict(arguments)) or {"ok": True, "status": "rolled_back"})
    arguments = {"recoveryId": incident["id"], "checkpointId": checkpoint["id"], "preview": False}
    request = {"target_tool": "vrcforge_restore_checkpoint", "arguments": arguments}
    if changed_scope == "taskId":
        seed["taskId"] = "different-task"
    elif changed_scope == "projectRoot":
        seed["projectRoot"] = str(tmp_path / "different-project")
    elif changed_scope == "planMode":
        seed["planMode"] = True
    elif changed_scope == "checkpoint":
        arguments["checkpointId"] = "different-checkpoint"
    elif changed_scope == "explicit":
        request["requires_explicit_approval"] = True

    result = service.create_apply_request(request, internal_runtime=True, task_context=seed)

    assert result["status"] == "pending"
    assert calls == []
    assert controller.read_text(encoding="utf-8") == "partially saved controller"
    if changed_scope is None:
        decisions = replace(
            composition.APPROVAL_DECISIONS, transactions=gateway.approval_transactions,
            goals=gateway.goal, desktop=gateway.desktop, shell=gateway.shell, continuations=gateway.continuations,
        )
        approval_id = result["approval"]["id"]
        approval_scope = AgentApprovalScopeRequest(expectedProjectRoot=str(project), globalOnly=False)
        receipt = asyncio.run(decisions.approve(approval_id, approval_scope))
        assert receipt["ok"] is True and receipt["execution"]["status"] == "rolled_back"
        assert len(calls) == 1
        assert calls[0][OWNED_ROLLBACK_ARGUMENT] == {"approvalId": "approved-exact-write", "recoveryId": incident["id"]}
    else:
        assert result["approval"]["requiresExplicitApproval"] is True
    assert controller.read_text(encoding="utf-8") == "partially saved controller"


def test_owned_restore_succeeds_even_if_unity_touches_failed_file(tmp_path) -> None:
    gateway, project, controller, checkpoint, recovery = scoped_incident(tmp_path)
    gateway.checkpoint_recovery._append_checkpoint({
        **checkpoint,
        "createdAt": "2026-12-02T00:00:00Z",
        "targetTool": "vrcforge_manage_fx_animator",
        "status": "created",
    })
    controller.write_text("partially saved controller", encoding="utf-8")
    gateway.approval_transactions._finish_apply_recovery(
        recovery, status="needs_recovery", resolution="write_partial_failure",
        write_failure={"commitState": "partial"},
    )
    # Unity may re-serialize the asset after failure; restore safety backup still protects recovery.
    controller.write_text("re-serialized after failure", encoding="utf-8")
    gateway.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda *_args, **_kwargs: {"ok": True}
    gateway.checkpoint_recovery.checkpoint_restore_handler = lambda *_args, **_kwargs: {"ok": True}
    result = gateway.checkpoint_recovery.restore_checkpoint({
        "checkpointId": checkpoint["id"],
        "recoveryId": recovery["id"],
        "projectRoot": str(project),
        "_vrcforge_incident_restore_auto": True,
        "_vrcforge_owned_rollback": {"approvalId": "approved-write", "recoveryId": recovery["id"]},
    })
    assert result["ok"] is True, result
    assert result["status"] == "restored", result
    assert controller.read_text(encoding="utf-8") == "original controller"
