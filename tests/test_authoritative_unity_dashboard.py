from __future__ import annotations
from backend.unity import write_contract
from backend.unity import write_previews
from backend.unity import approved_writes, backup, checkpoint_footprint, transaction

from backend.unity import asset_previews
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.common import values as backend_values
from backend.host import composition
from backend.host.gateway import AgentGateway
from atomic_reference_rename import TOOL_NAME as ATOMIC_REFERENCE_RENAME_TOOL_NAME
from parameter_bit_packing import TOOL_NAME as PARAMETER_BIT_PACKING_TOOL_NAME
from material_shader_assignment import TOOL_NAME as MATERIAL_SHADER_ASSIGNMENT_TOOL_NAME
from material_texture_assignment import TOOL_NAME as MATERIAL_TEXTURE_ASSIGNMENT_TOOL_NAME
from material_variant_flatten import TOOL_NAME as MATERIAL_VARIANT_FLATTEN_TOOL_NAME
from renderer_material_slot_assignment import TOOL_NAME as RENDERER_MATERIAL_SLOT_TOOL_NAME
from component_feature_write import (
    EXPECTED_COMPATIBILITY,
    TOOL_NAME as COMPONENT_FEATURE_TOOL_NAME,
    build_wrapper_arguments as build_component_feature_wrapper,
)
from unity_mcp_tool_contract import EXPECTED_TOOL_NAMES
from constraint_source_write import (
    TOOL_NAME as CONSTRAINT_TOOL_NAME,
    build_wrapper_arguments as build_constraint_wrapper,
)
from scene_object_copy import (
    DUPLICATE_TOOL_NAME,
    PREFAB_TOOL_NAME,
    build_wrapper_arguments as build_scene_wrapper,
)
from texture_import_settings import (
    TOOL_NAME as TEXTURE_TOOL_NAME,
    build_wrapper_arguments as build_texture_wrapper,
)


def _scene_source() -> dict:
    return {
        "scenePath": "Assets/Scenes/Fixture.unity",
        "sceneGuid": "a" * 32,
        "sceneHandle": 7,
        "objectPath": "Avatar/Accessory",
        "objectId": f"GlobalObjectId_V1-2-{'a' * 32}-23-0",
        "pathUnique": True,
    }


def _duplicate_payload() -> dict:
    payload = {
        "schema": "vrcforge.scene_object_copy.v1",
        "ok": True,
        "operation": "duplicate_scene_object",
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "source": _scene_source(),
        "target": {
            "scenePath": "Assets/Scenes/Fixture.unity",
            "sceneGuid": "a" * 32,
            "sceneHandle": 7,
            "parentPath": "Avatar",
            "parentObjectId": f"GlobalObjectId_V1-2-{'a' * 32}-24-0",
            "objectPath": "Avatar/AccessoryCopy",
            "name": "AccessoryCopy",
            "parentPathUnique": True,
            "nameCollision": False,
            "sameDestination": False,
            "targetWithinSource": False,
        },
        "preserveWorldTransform": False,
    }
    return payload


def _prefab_payload() -> dict:
    payload = {
        "schema": "vrcforge.scene_object_copy.v1",
        "ok": True,
        "operation": "save_scene_object_as_prefab",
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "source": _scene_source(),
        "target": {
            "assetPath": "Assets/VRCForgeGenerated/Prefabs/Accessory.prefab",
            "parentFolderPath": "Assets/VRCForgeGenerated/Prefabs",
            "parentFolderGuid": "2" * 32,
            "stagingRootPath": "Assets/VRCForgeGenerated/Prefabs",
            "stagingRootGuid": "2" * 32,
            "stagingPolicy": "random_create_new_folder_v1",
            "assetExists": False,
            "metaExists": False,
            "createNew": True,
        },
    }
    return payload


def _texture_settings(*, target: bool) -> dict:
    return {
        "platform": "standalone",
        "platformName": "Standalone",
        "overridden": True,
        "maxTextureSize": 2048 if target else 4096,
        "format": "dxt5_crunched" if target else "automatic",
        "compression": "high" if target else "normal",
        "crunch": target,
        "quality": 82 if target else 50,
        "ignorePlatformSupport": False,
    }


def _texture_payload(project: Path) -> dict:
    before = _texture_settings(target=False)
    target = _texture_settings(target=True)
    return {
        "schema": "vrcforge.texture_import_settings.v1",
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "wouldChange": True,
        "saved": False,
        "reimported": False,
        "projectPath": str(project.resolve()),
        "textureAssetPath": "Assets/Textures/Body.png",
        "textureAssetGuid": "4" * 32,
        "sourceFileVersion": "1:123:1:1234567:2345678:3456789:1024",
        "metaFileVersion": "2:123:1:1234567:2345678:3456789:1024",
        "importerType": "Default",
        "beforeSettings": before,
        "targetSettings": target,
        "importerDirtyBefore": False,
        "importerDirtyAfter": False,
    }


def _constraint_payload(project: Path) -> dict:
    scene_guid = "a" * 32
    component_global_id = "GlobalObjectId_V1-2-123-456-0"
    component_type = "VRC.SDK3.Dynamics.Constraint.Components.VRCPositionConstraint"
    target_sources = [
        {
            "sourcePath": "Avatar/SourceA",
            "sourceObjectId": "GlobalObjectId_V1-2-201-1-0",
            "weight": 0.25,
            "weightBits": "3e800000",
        }
    ]
    return {
        "schema": "vrcforge.constraint_source_write.v1",
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "wouldChange": True,
        "projectPath": str(project.resolve()),
        "scenePath": "Assets/Scenes/Fixture.unity",
        "sceneGuid": scene_guid,
        "sceneHandle": 7,
        "sceneDirtyBefore": False,
        "sceneDirtyAfter": False,
        "gameObjectPath": "Avatar/ConstraintHost",
        "constraintKind": "position",
        "componentType": component_type,
        "componentIndex": 0,
        "componentGlobalId": component_global_id,
        "beforeSources": [],
        "targetSources": target_sources,
    }


def _component_feature_payload(project: Path) -> dict:
    before = {"present": False, "featureKind": "toggle"}
    target = {
        "present": True,
        "featureKind": "toggle",
        "menuPath": "Wardrobe/Hat",
        "slider": False,
        "defaultOn": True,
        "saved": True,
        "globalParameter": "Wardrobe_Hat",
        "targets": [
            {
                "objectPath": "Avatar/Hat",
                "objectId": "GlobalObjectId_V1-2-100-0-0",
            }
        ],
    }
    compatibility = deepcopy(EXPECTED_COMPATIBILITY)
    compatibility.update(
        {
        }
    )
    payload = {
        "schema": "vrcforge.component_feature_write.v1",
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "projectPath": str(project.resolve()),
        "compatibility": compatibility,
        "scene": {
            "path": "Assets/Scenes/Fixture.unity",
            "guid": "a" * 32,
            "handle": -1322,
            "dirtyBefore": False,
            "dirtyAfter": False,
        },
        "host": {
            "objectPath": "Avatar/FeatureHost",
            "objectId": "GlobalObjectId_V1-2-300-0-0",
            "componentType": "VF.Model.VRCFury",
            "componentIndex": 0,
            "existingFeatureCount": 0,
        },
        "before": before,
        "target": target,
        "wouldChange": True,
    }
    return payload


@pytest.mark.parametrize(
    ("tool_name", "params", "payload", "plan_call", "expected_precondition"),
    [
        (
            DUPLICATE_TOOL_NAME,
            {
                "sourceScenePath": "Assets/Scenes/Fixture.unity",
                "sourceObjectPath": "Avatar/Accessory",
                "targetParentScenePath": "Assets/Scenes/Fixture.unity",
                "targetParentPath": "Avatar",
                "targetName": "AccessoryCopy",
                "preserveWorldTransform": False,
            },
            _duplicate_payload,
            lambda values: write_previews.preview_scene_object_copy_sync(values, DUPLICATE_TOOL_NAME),
            "expectedDestinationPath",
        ),
        (
            PREFAB_TOOL_NAME,
            {
                "sourceScenePath": "Assets/Scenes/Fixture.unity",
                "sourceObjectPath": "Avatar/Accessory",
                "prefabAssetPath": "Assets/VRCForgeGenerated/Prefabs/Accessory.prefab",
            },
            _prefab_payload,
            lambda values: write_previews.preview_scene_object_copy_sync(values, PREFAB_TOOL_NAME),
            "expectedStagingRootGuid",
        ),
    ],
)
def test_scene_plan_and_approval_use_one_authoritative_mapping(
    tmp_path: Path,
    tool_name: str,
    params: dict,
    payload,
    plan_call,
    expected_precondition: str,
) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    request = {"projectPath": str(project), **params}
    result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": payload()},
    )

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result) as invoke,
    ):
        plan = plan_call(deepcopy(request))
        wrapper = build_scene_wrapper(deepcopy(request), tool_name)
        prepared, approval = approved_writes.prepare_unity_mcp_write_request(
            wrapper,
            {"spoofed": True},
        )

    assert plan == {"ok": True, "preview": approval}
    assert prepared["toolName"] == tool_name
    assert prepared["projectPath"] == str(project.resolve())
    assert prepared["arguments"][expected_precondition]
    assert prepared["arguments"]["preview"] is False
    assert "spoofed" not in approval
    assert [call.args[1] for call in invoke.call_args_list] == [tool_name, tool_name]
    for call in invoke.call_args_list:
        assert call.args[2]["preview"] is True
        assert not any(key.startswith("expected") and key != "expectedProjectPath" for key in call.args[2])


def test_texture_plan_and_approval_use_one_authoritative_mapping(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    params = {
        "projectPath": str(project),
        "textureAssetPath": "Assets/Textures/Body.png",
        "platform": "standalone",
        "maxTextureSize": 2048,
        "format": "dxt5_crunched",
        "compression": "high",
        "crunch": True,
        "quality": 82,
    }
    result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": _texture_payload(project)},
    )

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result) as invoke,
    ):
        plan = write_previews.preview_texture_import_settings_sync(deepcopy(params))
        prepared, approval = approved_writes.prepare_unity_mcp_write_request(
            build_texture_wrapper(deepcopy(params)),
            {"spoofed": True},
        )

    assert plan == {"ok": True, "preview": approval}
    assert prepared["toolName"] == TEXTURE_TOOL_NAME
    assert prepared["projectPath"] == str(project.resolve())
    assert "expectedSourceFileVersion" not in prepared["arguments"]
    assert "expectedMetaFileVersion" not in prepared["arguments"]
    assert prepared["arguments"]["expectedImporterType"] == _texture_payload(project)["importerType"]
    assert prepared["arguments"]["saveAndReimport"] is True
    assert "spoofed" not in approval
    assert [call.args[1] for call in invoke.call_args_list] == [TEXTURE_TOOL_NAME, TEXTURE_TOOL_NAME]
    for call in invoke.call_args_list:
        assert call.args[2]["preview"] is True
        assert call.args[2]["saveAndReimport"] is False
        assert not any(key.startswith("expected") and key != "expectedProjectPath" for key in call.args[2])


def test_constraint_plan_and_approval_use_one_authoritative_mapping(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    params = {
        "projectPath": str(project),
        "scenePath": "Assets/Scenes/Fixture.unity",
        "gameObjectPath": "Avatar/ConstraintHost",
        "constraintKind": "position",
        "componentIndex": 0,
        "sources": [{"sourcePath": "Avatar/SourceA", "weight": 0.25}],
    }
    result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": _constraint_payload(project)},
    )

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result) as invoke,
    ):
        plan = write_previews.preview_constraint_sources_sync(deepcopy(params))
        prepared, approval = approved_writes.prepare_unity_mcp_write_request(
            build_constraint_wrapper(deepcopy(params)),
            {"spoofed": True},
        )

    assert plan == {"ok": True, "preview": approval}
    assert prepared["toolName"] == CONSTRAINT_TOOL_NAME
    assert prepared["projectPath"] == str(project.resolve())
    assert prepared["arguments"]["expectedComponentGlobalId"] == approval["target"]["componentGlobalId"]
    assert prepared["arguments"]["previewSources"] == approval["change"]["before"] == []
    assert prepared["arguments"]["targetSourceObjectIds"] == [row["sourceObjectId"] for row in approval["change"]["after"]]
    assert prepared["arguments"]["sources"] == params["sources"]
    assert prepared["arguments"]["preview"] is False
    assert prepared["arguments"]["saveScene"] is False
    assert "spoofed" not in approval
    assert [call.args[1] for call in invoke.call_args_list] == [CONSTRAINT_TOOL_NAME, CONSTRAINT_TOOL_NAME]
    for call in invoke.call_args_list:
        assert call.args[2]["preview"] is True
        assert call.args[2]["saveScene"] is False
        assert not any(key.startswith("expected") and key != "expectedProjectPath" for key in call.args[2])


def test_component_feature_plan_and_approval_use_one_authoritative_mapping(
    tmp_path: Path,
) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    params = {
        "projectPath": str(project),
        "scenePath": "Assets/Scenes/Fixture.unity",
        "gameObjectPath": "Avatar/FeatureHost",
        "featureKind": "toggle",
        "menuPath": "Wardrobe/Hat",
        "targetObjectPaths": ["Avatar/Hat"],
        "slider": False,
        "defaultOn": True,
        "saved": True,
        "globalParameter": "Wardrobe_Hat",
    }
    result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": _component_feature_payload(project)},
    )

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result) as invoke,
    ):
        plan = write_previews.preview_component_feature_sync(deepcopy(params))
        prepared, approval = approved_writes.prepare_unity_mcp_write_request(
            build_component_feature_wrapper(deepcopy(params)),
            {"spoofed": True},
        )

    assert plan == {"ok": True, "preview": approval}
    assert prepared["toolName"] == COMPONENT_FEATURE_TOOL_NAME
    assert prepared["projectPath"] == str(project.resolve()).replace("\\", "/")
    assert prepared["arguments"]["expectedSceneHandle"] == -1322
    assert prepared["arguments"]["expectedHostObjectId"] == approval["target"]["host"]["objectId"]
    assert prepared["arguments"]["expectedComponentType"] == approval["target"]["host"]["componentType"]
    assert prepared["arguments"]["expectedComponentIndex"] == approval["target"]["host"]["componentIndex"]
    assert prepared["arguments"]["preview"] is False
    assert prepared["arguments"]["saveScene"] is False
    assert "spoofed" not in approval
    assert [call.args[1] for call in invoke.call_args_list] == [
        COMPONENT_FEATURE_TOOL_NAME,
        COMPONENT_FEATURE_TOOL_NAME,
    ]
    for call in invoke.call_args_list:
        assert call.args[2]["preview"] is True
        assert call.args[2]["saveScene"] is False
        assert not any(
            key.startswith("expected") and key != "expectedProjectPath"
            for key in call.args[2]
        )


def test_new_write_protocols_are_required_allowlisted_and_registered() -> None:
    assert write_contract.VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST.issubset(EXPECTED_TOOL_NAMES)


def test_duplicate_scene_object_external_failure_reports_unknown_commit_state() -> None:
    params = {
        "toolName": "vrc_duplicate_scene_object",
        "arguments": {"sourceScenePath": "Assets/A.unity", "sourceObjectPath": "Avatar/Body"},
    }
    failed = backend_values.McpResult(exit_code=1, stdout="", stderr="Unity disconnected", payload=None)
    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=failed),
    ):
        result = asset_previews.duplicate_scene_object_sync(params)

    assert result["ok"] is False
    assert result["failureLayer"] == "unity_mcp_transport"
    assert result["mutationStarted"] is None
    assert result["committed"] is None
    assert result["commitState"] == "unknown"
    assert result["requestMayHaveCommitted"] is True
    assert result["checkpointRecoveryRequired"] is True


def test_duplicate_scene_object_plan_claim_rejection_is_confirmed_no_write() -> None:
    params = {
        "toolName": "vrc_duplicate_scene_object",
        "arguments": {"sourceScenePath": "Assets/A.unity", "sourceObjectPath": "Avatar/Body"},
    }
    failure = composition.UnityMcpError(
        "Approved Unity execution arguments do not match the frozen plan.",
        cause_code="approved_execution_claim_rejected",
        core_tool="vrc_duplicate_scene_object",
    )
    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", side_effect=failure),
    ):
        result = asset_previews.duplicate_scene_object_sync(params)

    assert result["ok"] is False
    assert result["failureLayer"] == "gateway_execution_plan"
    assert result["errorCode"] == "approved_execution_claim_rejected"
    assert result["mutationStarted"] is False
    assert result["committed"] is False
    assert result["commitState"] == "not_started"
    assert result["requestMayHaveCommitted"] is False
    assert result["checkpointRecoveryRequired"] is False


def test_duplicate_preview_preserves_managed_peer_error_state(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    params = {
        "projectPath": str(project),
        "sourceScenePath": "Assets/A.unity",
        "sourceObjectPath": "Avatar/Body",
        "targetParentScenePath": "Assets/A.unity",
        "targetParentPath": "Avatar",
        "targetName": "BodyCopy",
    }
    with patch(
        "backend.unity.asset_previews.invoke_unity_mcp",
        return_value=backend_values.McpResult(
            exit_code=1,
            stdout="",
            stderr="",
            payload={
                "isError": True,
                "structuredContent": {
                    "code": "managed_peer_ineligible",
                    "message": "The selected Unity peer is not eligible for managed writes.",
                    "data": {
                        "mutationStarted": False,
                        "committed": False,
                        "commitState": "not_started",
                    },
                },
            },
        ),
    ):
        result = write_previews.preview_scene_object_copy_sync(params, DUPLICATE_TOOL_NAME)

    assert result["ok"] is False
    assert result["failureLayer"] == "unity_core_preview"
    assert result["errorCode"] == "managed_peer_ineligible"
    assert result["mutationStarted"] is False
    assert result["committed"] is False
    assert result["commitState"] == "not_started"
    assert result["requestMayHaveCommitted"] is False
    assert result["checkpointRecoveryRequired"] is False
    assert "managed writes" in result["error"]
    for tool_name in (
        DUPLICATE_TOOL_NAME,
        PREFAB_TOOL_NAME,
        TEXTURE_TOOL_NAME,
        CONSTRAINT_TOOL_NAME,
        COMPONENT_FEATURE_TOOL_NAME,
        PARAMETER_BIT_PACKING_TOOL_NAME,
        ATOMIC_REFERENCE_RENAME_TOOL_NAME,
    ):
        assert tool_name in EXPECTED_TOOL_NAMES
        assert tool_name in write_contract.VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST
    for plan_tool in (
        "vrcforge_preview_scene_object_duplicate",
        "vrcforge_preview_scene_object_prefab",
        "vrcforge_preview_texture_import_settings",
        "vrcforge_preview_constraint_sources",
        "vrcforge_preview_component_feature",
        "vrcforge_preview_parameter_bit_packing",
        "vrcforge_preview_atomic_reference_rename",
    ):
        assert plan_tool in composition.AGENT_GATEWAY._tools

    texture_handler = composition.AGENT_GATEWAY._write_handlers[
        "vrcforge_set_texture_import_settings"
    ]
    assert texture_handler.risk_level == "medium"
    assert (
        texture_handler.request_preparer
        is write_previews.prepare_texture_import_settings_request
    )
    assert texture_handler.handler is approved_writes.unity_mcp_write_sync
    assert texture_handler.requires_approved_execution_context is True
    assert (
        texture_handler.approved_execution_plan_builder
        is approved_writes.build_unity_mcp_write_execution_plan
    )

    component_handler = composition.AGENT_GATEWAY._write_handlers[
        "vrcforge_create_component_feature"
    ]
    assert component_handler.risk_level == "medium"
    assert (
        component_handler.request_preparer
        is write_previews.prepare_component_feature_request
    )
    assert component_handler.handler is approved_writes.unity_mcp_write_sync
    assert component_handler.requires_approved_execution_context is True
    assert (
        component_handler.approved_execution_plan_builder
        is approved_writes.build_unity_mcp_write_execution_plan
    )
    description = component_handler.description.lower()
    assert "vrcfury" in description
    assert "when to use" in description
    assert "when not to use" in description
    assert "negative example" in description

    write_handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_unity_mcp_write"]
    assert write_handler.manual_approval_resolver is approved_writes.unity_mcp_manual_approval_reason
    assert (
        write_handler.checkpoint_prepare_handler
        is checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync
    )
    managed_artifact_targets = {
        "vrcforge_capture_screenshot",
        "vrcforge_capture_multi_screenshot",
    }
    for target_name in write_contract.VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS:
        target = composition.AGENT_GATEWAY._write_handlers[target_name]
        if target_name in managed_artifact_targets:
            assert target.checkpoint_prepare_handler is None
        elif target_name == "vrcforge_execute_transaction":
            assert target.checkpoint_prepare_handler is transaction.checkpoint
        else:
            assert (
                target.checkpoint_prepare_handler
                is checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync
            )
    for nested_tool in (PARAMETER_BIT_PACKING_TOOL_NAME, ATOMIC_REFERENCE_RENAME_TOOL_NAME):
        assert write_handler.manual_approval_resolver({"toolName": nested_tool}, {})
    assert write_handler.manual_approval_resolver({"toolName": DUPLICATE_TOOL_NAME}, {}) == ""


@pytest.mark.parametrize(
    ("target_name", "arguments", "expected_plan"),
    [
        (
            "vrcforge_toggle_scene_object",
            {"objectPath": "Avatar/Hat", "active": True},
            [
                (
                    "vrc_toggle_scene_object",
                    {"objectPath": "Avatar/Hat", "active": True, "saveAssets": False},
                )
            ],
        ),
        (
            "vrcforge_apply_clothing_fx",
            {"avatarPath": "Assets/Avatar.prefab", "items": [{"name": "Hat"}], "dryRun": False},
            [("vrc_apply_clothing_fx", {"avatarPath": "Assets/Avatar.prefab", "items": [{"name": "Hat"}]})],
        ),
        (
            "vrcforge_apply_parameter_optimization",
            {"avatarPath": "Assets/Avatar.prefab", "suggestions": [{"name": "Hat"}], "dryRun": False},
            [
                (
                    "vrc_apply_parameter_optimization",
                    {"avatarPath": "Assets/Avatar.prefab", "suggestions": [{"name": "Hat"}]},
                )
            ],
        ),
        (
            "vrcforge_restore_safe_backup",
            {"backupId": "backup-1", "assetPaths": ["Assets/Avatar.prefab"]},
            [
                (
                    "vrc_restore_safe_backup",
                    backup.build_safe_backup_restore_request(
                        {"backupId": "backup-1", "assetPaths": ["Assets/Avatar.prefab"]},
                        True,
                    ),
                )
            ],
        ),
    ],
)
def test_core_write_handlers_are_approval_gated_with_exact_frozen_plans(
    target_name: str,
    arguments: dict[str, object],
    expected_plan: list[tuple[str, dict[str, object]]],
) -> None:
    handler = composition.AGENT_GATEWAY._write_handlers[target_name]
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is not None
    assert handler.approved_execution_plan_builder(arguments) == expected_plan


@pytest.mark.parametrize(
    ("target_name", "arguments"),
    [
        (
            "vrcforge_apply_clothing_fx",
            {"avatarPath": "Assets/Avatar.prefab", "items": [{"name": "Hat"}], "dryRun": True},
        ),
        (
            "vrcforge_apply_parameter_optimization",
            {"avatarPath": "Assets/Avatar.prefab", "suggestions": [{"name": "Hat"}], "dryRun": True},
        ),
    ],
)
def test_tuning_dry_runs_cannot_be_frozen_as_approved_core_plans(
    target_name: str,
    arguments: dict[str, object],
) -> None:
    handler = composition.AGENT_GATEWAY._write_handlers[target_name]
    assert handler.approved_execution_plan_builder is not None
    with pytest.raises(ValueError, match="dry_run=false"):
        handler.approved_execution_plan_builder(arguments)


def test_strict_apply_exposes_only_the_canonical_validated_receipt() -> None:
    transport = backend_values.McpResult(
        exit_code=0,
        stdout="untrusted transport text",
        stderr="untrusted transport error",
        payload={
            "data": {"schema": "valid.inner.v1"},
            "spoofed": {"ok": False, "secret": "must-not-cross"},
        },
    )
    with (
        patch("backend.unity.approved_writes.load_dashboard_settings"),
        patch("backend.unity.approved_writes.invoke_unity_mcp", return_value=transport),
        patch(
            "backend.unity.approved_writes.validate_authoritative_unity_write_result",
            return_value={"schema": "canonical.inner.v1"},
        ) as validate,
    ):
        result = approved_writes.unity_mcp_write_sync(
            {
                "projectPath": "D:/Project",
                "toolName": PARAMETER_BIT_PACKING_TOOL_NAME,
                "arguments": {},
                "_vrcforge_approved_execution": {"lane": "approved_write"},
            }
        )

    assert result == {
        "ok": True,
        "toolName": PARAMETER_BIT_PACKING_TOOL_NAME,
        "result": {
            "exitCode": 0,
            "stdout": "",
            "stderr": "",
            "payload": {"data": {"schema": "canonical.inner.v1"}},
        },
    }
    assert validate.call_args.args[1] == {"schema": "valid.inner.v1"}


def test_strict_apply_transport_failure_does_not_expose_raw_output() -> None:
    transport = backend_values.McpResult(
        exit_code=7,
        stdout="stdout diagnostic token=fixture-secret-stdout",
        stderr="stderr diagnostic password=fixture-secret-stderr",
        payload={"secret": "secret payload must not cross"},
    )
    with (
        patch("backend.unity.approved_writes.load_dashboard_settings"),
        patch("backend.unity.approved_writes.invoke_unity_mcp", return_value=transport),
        patch("backend.unity.approved_writes.validate_authoritative_unity_write_result") as validate,
    ):
        result = approved_writes.unity_mcp_write_sync(
            {
                "projectPath": "D:/Project",
                "toolName": PARAMETER_BIT_PACKING_TOOL_NAME,
                "arguments": {},
                "_vrcforge_approved_execution": {"lane": "approved_write"},
            }
        )

    assert result["ok"] is False
    assert result["toolName"] == PARAMETER_BIT_PACKING_TOOL_NAME
    assert result["error"] == "The authoritative Unity write transport failed."
    assert result["failureCause"]["kind"] == "transport_failure"
    assert result["commitState"] == "unknown"
    for detail in (result["failureCause"], result["result"]):
        assert detail["stdout"].startswith("stdout diagnostic ")
        assert detail["stderr"].startswith("stderr diagnostic ")
        assert detail["payload"] == {"[REDACTED_FIELD]": "[REDACTED]"}
    assert "fixture-secret" not in repr(result)
    assert "secret payload must not cross" not in repr(result)
    validate.assert_not_called()


@pytest.mark.parametrize(
    "nested_tool",
    [
        ATOMIC_REFERENCE_RENAME_TOOL_NAME,
        CONSTRAINT_TOOL_NAME,
        DUPLICATE_TOOL_NAME,
        PREFAB_TOOL_NAME,
        RENDERER_MATERIAL_SLOT_TOOL_NAME,
        MATERIAL_SHADER_ASSIGNMENT_TOOL_NAME,
        MATERIAL_TEXTURE_ASSIGNMENT_TOOL_NAME,
        MATERIAL_VARIANT_FLATTEN_TOOL_NAME,
    ],
)
def test_strict_checkpoint_revalidates_canonical_state_without_saving(
    tmp_path: Path,
    nested_tool: str,
) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    approved = {
        "projectPath": str(project.resolve()),
        "toolName": nested_tool,
        "arguments": {
            "operationKind": "parameter",
            "expectedSceneGuid": "a" * 32,
        },
    }
    apply_arguments = {
        **deepcopy(approved),
        "_vrcforge_user_constraints": {
            "status": "ok",
            "path": "<configured>",
            "enabled": True,
        },
    }
    with (
        patch(
            "backend.unity.approved_writes.prepare_unity_mcp_write_request",
            return_value=(deepcopy(approved), {"schema": "refreshed.v1"}),
        ) as reprepare,
        patch("backend.unity.checkpoint_io.prepare_unity_checkpoint_sync") as save_prepare,
    ):
        result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
            project.resolve(),
            apply_arguments,
        )

    if nested_tool in {MATERIAL_SHADER_ASSIGNMENT_TOOL_NAME, MATERIAL_TEXTURE_ASSIGNMENT_TOOL_NAME}:
        # This generic synthetic request has no exact material footprint.
        # Material preparation now rejects it before any save or baseline call.
        assert result["ok"] is False
        assert "exact material asset paths" in result["error"]
        reprepare.assert_not_called()
        save_prepare.assert_not_called()
        return
    if nested_tool == RENDERER_MATERIAL_SLOT_TOOL_NAME:
        assert result["ok"] is True
        assert "archiveAssetPaths" not in result
        reprepare.assert_not_called()
        save_prepare.assert_not_called()
        return
    assert result["ok"] is True
    assert result["mode"] == "approved_checkpoint_scope"
    assert "canonicalRevalidated" not in result
    reprepare.assert_not_called()
    save_prepare.assert_not_called()


def test_checkpoint_uses_the_approved_scope_without_refreshing_arguments(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    approved = {
        "projectPath": str(project.resolve()),
        "toolName": PARAMETER_BIT_PACKING_TOOL_NAME,
        "arguments": {"expectedPreviewDigest": "a" * 64},
    }
    changed = deepcopy(approved)
    changed["arguments"]["expectedPreviewDigest"] = "b" * 64
    with (
        patch(
            "backend.unity.approved_writes.prepare_unity_mcp_write_request",
            return_value=(changed, {"schema": "refreshed.v1"}),
        ),
        patch("backend.unity.checkpoint_io.prepare_unity_checkpoint_sync") as save_prepare,
    ):
        result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
            project.resolve(),
            deepcopy(approved),
        )

    assert result["ok"] is True
    assert result["toolName"] == PARAMETER_BIT_PACKING_TOOL_NAME
    assert result["projectPath"] == str(project.resolve())
    save_prepare.assert_not_called()


def test_unproven_unity_write_scope_blocks_before_checkpoint_prepare(tmp_path: Path) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    expected = {"ok": True, "mode": "save_existing_state"}
    with patch(
        "backend.unity.checkpoint_io.prepare_unity_checkpoint_sync",
        return_value=expected,
    ) as save_prepare:
        result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(
            project.resolve(),
            {
                "projectPath": str(project.resolve()),
                "toolName": "vrc_set_gameobject_active",
                "arguments": {},
            },
        )

    assert result['ok'] is False and result['blocking'] is True
    assert result['code'] == 'checkpoint_scope_unresolved'
    save_prepare.assert_not_called()


@pytest.mark.parametrize(
    "execution_mode", ["auto", "roslyn_full_auto"],
)
def test_generic_parameter_request_respects_selected_permission_mode(
    tmp_path: Path,
    execution_mode: str,
) -> None:
    gateway = AgentGateway(
        tmp_path / "gateway" / "config.json",
        tmp_path / "gateway" / "audit",
    )
    executed: list[dict] = []
    gateway.approval_transactions.register_write_handler(
        "vrcforge_unity_mcp_write",
        "Test Unity wrapper.",
        "high",
        lambda arguments: executed.append(arguments) or {"ok": True},
        request_preparer=lambda arguments, preview: (arguments, preview),
        manual_approval_resolver=approved_writes.unity_mcp_manual_approval_reason,
    )
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = execution_mode
    config.roslyn_risk_acknowledged = execution_mode == "roslyn_full_auto"
    config.allow_roslyn_advanced = execution_mode == "roslyn_full_auto"
    gateway.external_config.save_config(config)
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True, exist_ok=True)

    result = gateway.approval_transactions.create_apply_request(
        {
            "target_tool": "vrcforge_unity_mcp_write",
            "arguments": {
                "projectPath": str(project),
                "toolName": PARAMETER_BIT_PACKING_TOOL_NAME,
                "arguments": {},
            },
            "never_auto_approve": False,
            "requires_explicit_approval": False,
        }
    )

    assert result["status"] == "pending"
    if execution_mode == "auto":
        assert result["approval"]["requiresExplicitApproval"] is True
        assert result["approval"]["autoApprovalBlocked"] is True
        assert executed == []
        gateway.approval_transactions.approve(result["approval"]["id"])
        gateway.approval_transactions.apply_approved({"approval_id": result["approval"]["id"]})
    else:
        assert result["autoApproved"] is True
        assert result["approval"]["status"] == "applied"
        assert "read back" in result["nextAction"].lower()
    assert [call["toolName"] for call in executed] == [PARAMETER_BIT_PACKING_TOOL_NAME]
