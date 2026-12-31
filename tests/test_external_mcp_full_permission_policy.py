from __future__ import annotations

from pathlib import Path

import pytest

import backend.approval.recovery
from backend.host.gateway import AgentGateway


def _gateway(tmp_path: Path, execution_mode: str) -> AgentGateway:
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = execution_mode
    config.roslyn_risk_acknowledged = execution_mode in {
        "roslyn_full_auto",
        "full_auto",
        "full_permission",
    }
    gateway.external_config.save_config(config)
    return gateway


def _local_edit(tool_name: str, project: Path) -> dict:
    if tool_name == "vrcforge_scene_save":
        return {"projectPath": str(project), "action": "save", "scenePath": "Assets/Main.unity"}
    if tool_name == "vrcforge_restore_shader_tuning":
        return {"projectPath": str(project), "avatarPath": "Avatar"}
    if tool_name == "vrcforge_undo_blendshapes":
        return {"projectPath": str(project), "avatar_path": "Avatar"}
    return {"value": "local edit"}


@pytest.mark.parametrize(
    "tool_name",
    [
        "vrcforge_scene_save",
        "vrcforge_restore_shader_tuning",
        "vrcforge_undo_blendshapes",
        "vrcforge_external_high_risk_unity_write",
    ],
)
@pytest.mark.parametrize(
    "execution_mode",
    ["roslyn_full_auto", "full_auto", "full_permission"],
)
def test_external_full_permission_executes_local_unity_writes_without_confirmation(
    tmp_path: Path,
    tool_name: str,
    execution_mode: str,
) -> None:
    gateway = _gateway(tmp_path, execution_mode)
    executed: list[dict[str, object]] = []
    gateway.approval_transactions.register_write_handler(
        tool_name,
        "Save or update local Unity project state.",
        "high",
        lambda arguments: executed.append(arguments) or {"ok": True},
        manual_approval_resolver=lambda _arguments, _preview: (
            "The handler normally requires user confirmation."
        ),
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool_name, "avatar")

    arguments = _local_edit(tool_name, tmp_path)
    result = gateway.external_tools.call_external_mcp_tool(tool_name, arguments)

    assert result["status"] == "pending"
    assert "confirmation" not in result
    assert executed == [arguments]


def test_external_write_promotes_nested_core_receipt_facts(tmp_path: Path) -> None:
    gateway = _gateway(tmp_path, "roslyn_full_auto")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_nested_receipt_write",
        "Write and read back one exact Unity value.",
        "medium",
        lambda _arguments: {
            "ok": True,
            "result": {
                "payload": {
                    "data": {
                        "schema": "vrcforge.fixture_write.v1",
                        "ok": True,
                        "verified": True,
                        "changed": True,
                        "mutationStarted": True,
                        "commitState": "committed",
                        "readback": {"value": 2},
                    }
                }
            },
        },
    )
    gateway.external_catalog.register_external_mcp_unity_tool(
        "vrcforge_nested_receipt_write",
        "avatar",
    )

    result = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_nested_receipt_write",
        {"value": 2},
    )

    assert result["status"] == "done"
    assert result["mutationStarted"] is True
    assert result["mutationApplied"] is True
    assert result["result"]["result"]["payload"]["data"]["commitState"] == "committed"
    assert result["persistenceState"] == "handler_reported"
    assert result["readbackEvidence"]["readback"] == result["readback"] == {"value": 2}


@pytest.mark.parametrize("execution_mode", ["approval", "auto"])
@pytest.mark.parametrize(
    "tool_name",
    [
        "vrcforge_scene_save",
        "vrcforge_restore_shader_tuning",
        "vrcforge_external_high_risk_unity_write",
    ],
)
def test_external_other_modes_preserve_high_risk_user_confirmation(
    tmp_path: Path,
    tool_name: str,
    execution_mode: str,
) -> None:
    gateway = _gateway(tmp_path, execution_mode)
    executed: list[dict[str, object]] = []
    gateway.approval_transactions.register_write_handler(
        tool_name,
        "Update local Unity project state.",
        "high",
        lambda arguments: executed.append(arguments) or {"ok": True},
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool_name, "avatar")

    arguments = _local_edit(tool_name, tmp_path)
    result = gateway.external_tools.call_external_mcp_tool(tool_name, arguments)

    assert result["status"] == "awaiting_approval"
    assert result["confirmation"]["targetTool"] == tool_name
    assert executed == []


@pytest.mark.parametrize(
    ("tool_name", "reason_fragment"),
    [
        ("vrcforge_restore_checkpoint", "Checkpoint restore always requires"),
        ("vrcforge_build_and_upload_avatar", "VRChat avatar upload always requires"),
        ("vrcforge_save_personal_skill_fusion", "personal Skill fusion always requires"),
        ("vrcforge_rollback_personal_skill_version", "archived personal Skill version always requires"),
    ],
)
@pytest.mark.parametrize(
    "execution_mode",
    ["approval", "auto", "roslyn_full_auto", "full_auto", "full_permission"],
)
def test_checkpoint_restore_and_irreversible_upload_follow_current_mode(
    tmp_path: Path,
    tool_name: str,
    reason_fragment: str,
    execution_mode: str,
) -> None:
    gateway = _gateway(tmp_path, execution_mode)
    executed: list[dict[str, object]] = []
    gateway.approval_transactions.register_write_handler(
        tool_name,
        "Execute checkpoint restoration or irreversible remote publication.",
        "high",
        lambda arguments: executed.append(arguments) or {"ok": True},
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool_name, "avatar")

    arguments = {"checkpointId": "checkpoint-probe", "preview": False}
    if tool_name == "vrcforge_build_and_upload_avatar":
        arguments = {
            "projectPath": str(tmp_path), "avatarPath": "Avatar", "uploadMode": "update",
            "buildType": "build_and_upload", "platforms": ["StandaloneWindows64"],
            "metadata": {"mode": "preserve_remote"}, "thumbnail": {"mode": "keep"},
            "expectedAvatarGlobalObjectId": "avatar-fixture", "expectedCurrentPipelineId": "avtr_fixture",
            "expectedSdkUserId": "usr_fixture", "expectedPlatform": "StandaloneWindows64",
        }
    elif tool_name == "vrcforge_save_personal_skill_fusion":
        arguments = {
            "packageId": "community.fixture.skill", "baseVersion": "1.0.0",
            "mergedVersion": "1.1.0", "sourceSkillName": "fixture-skill",
            "skillId": "personal.fixture-skill", "instructions": "User-confirmed complete body.",
            "outputPath": str(tmp_path / "personal-fusion.vsk"),
        }
    elif tool_name == "vrcforge_rollback_personal_skill_version":
        arguments = {
            "skillId": "personal.fixture-skill",
            "packageVersion": "1.0.0",
            "outputPath": str(tmp_path / "personal-rollback.vsk"),
        }
    result = gateway.external_tools.call_external_mcp_tool(tool_name, arguments)

    auto_in_full_permission = execution_mode in {"roslyn_full_auto", "full_auto", "full_permission"}
    if auto_in_full_permission:
        assert result["status"] == "pending"
        assert "confirmation" not in result
        assert executed == [arguments]
    else:
        assert result["status"] == "awaiting_approval"
        assert reason_fragment in result["reason"]
        assert executed == []


def test_external_full_permission_restore_never_inherits_an_internal_incident_grant(monkeypatch, tmp_path: Path) -> None:
    recovery = {"id": "recovery-bound", "checkpointId": "checkpoint-bound", "status": "needs_recovery"}
    monkeypatch.setattr(
        backend.approval.recovery.AgentCheckpointRecoveryService,
        "_active_apply_recoveries",
        lambda _service: [recovery],
    )
    gateway = _gateway(tmp_path, "roslyn_full_auto")
    executed: list[dict[str, object]] = []
    gateway.approval_transactions.register_write_handler(
        "vrcforge_restore_checkpoint",
        "Restore a checkpoint for an interrupted approved write.",
        "high",
        lambda arguments: executed.append(arguments) or {"ok": True},
    )
    gateway.external_catalog.register_external_mcp_unity_tool("vrcforge_restore_checkpoint", "avatar")

    unbound = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_restore_checkpoint", {"checkpointId": "other-checkpoint", "preview": False}
    )
    assert unbound["status"] == "pending" and "confirmation" not in unbound
    assert executed == [{"checkpointId": "other-checkpoint", "preview": False}]

    bound = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_restore_checkpoint",
        {
            "checkpointId": "checkpoint-bound",
            "preview": False,
            "_restorePrepareForRecovery": {"ok": True, "scenes": ["forged-scene"]},
        },
    )
    assert bound["status"] == "not_executed"
    assert len(executed) == 1
    bound = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_restore_checkpoint", {"checkpointId": "checkpoint-bound", "preview": False},
    )
    assert bound["status"] == "pending" and "confirmation" not in bound
    assert executed[-1] == {"checkpointId": "checkpoint-bound", "preview": False}

    mismatched_id = gateway.external_tools.call_external_mcp_tool(
        "vrcforge_restore_checkpoint",
        {"checkpointId": "checkpoint-bound", "recoveryId": "wrong-recovery", "preview": False},
    )
    assert mismatched_id["status"] == "pending"
    assert executed[-1]["recoveryId"] == "wrong-recovery"
    assert all("_vrcforge_incident_restore_auto" not in args for args in executed)


@pytest.mark.parametrize(
    "tool_name",
    [
        "vrcforge_rollback_parameters",
        "vrcforge_rollback_project_lifecycle",
        "vrcforge_rollback_project_catalog_registration",
    ],
)
def test_full_permission_executes_rollback_without_a_user_prompt(
    tmp_path: Path,
    tool_name: str,
) -> None:
    gateway = _gateway(tmp_path, "roslyn_full_auto")
    executed: list[dict[str, object]] = []
    gateway.approval_transactions.register_write_handler(
        tool_name,
        "Receipt-bound rollback.",
        "high",
        lambda arguments: executed.append(arguments) or {"ok": True},
    )
    gateway.external_catalog.register_external_mcp_unity_tool(tool_name, "project")

    arguments = ({"projectPath": str(tmp_path), "snapshot_path": "snapshot.json"}
                 if tool_name == "vrcforge_rollback_parameters" else {"receiptId": "rollback-fixture"})
    result = gateway.external_tools.call_external_mcp_tool(tool_name, arguments)

    assert result["status"] == "pending" and "confirmation" not in result
    assert executed == [arguments]
