from __future__ import annotations

from types import SimpleNamespace

import agent_gateway
import dashboard_server
import unity_mcp_tool_contract


def test_remap_schema_is_shared_and_exposed_in_avatar_block() -> None:
    source_schema = agent_gateway.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_remap_skinned_mesh_bone"]
    schema = agent_gateway.canonical_unity_write_tool_input_schema("vrcforge_remap_skinned_mesh_bone")
    assert schema["additionalProperties"] is False
    assert schema["required"] == [
        "projectPath", "gameObjectPath", "componentIndex", "boneIndex",
        "expectedCurrentBonePath", "targetBonePath", "expectedMeshName", "preview",
    ]
    assert set(source_schema["properties"]) < set(schema["properties"])
    assert set(schema["properties"]) - set(source_schema["properties"]) == {"checkpointChoice"}
    assert "vrcforge_remap_skinned_mesh_bone" in agent_gateway.EXTERNAL_MCP_WRITE_TOOL_BLOCKS["avatar"]
    assert "vrcforge_remap_skinned_mesh_bone" in dashboard_server.AGENT_GATEWAY.approval_transactions.registered_write_target_names()
    from pathlib import Path
    core_contract = (Path(__file__).resolve().parents[1] / "Assets/VRCForge/Editor/MCP/VRCForgeMcpToolContract.cs").read_text()
    assert f'ToolContractVersion = "{unity_mcp_tool_contract.TOOL_CONTRACT_VERSION}"' in core_contract
    from test_unity_mcp_core_policy import _declared_core_commands
    assert set(_declared_core_commands()) == unity_mcp_tool_contract.EXPECTED_TOOL_NAMES | unity_mcp_tool_contract.SCAN_SCOPE_TOOL_NAMES
    assert int(unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_CONTRACT_VERSION) < int(unity_mcp_tool_contract.TOOL_CONTRACT_VERSION)
    assert unity_mcp_tool_contract.EXPECTED_TOOL_NAMES - unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES == {"vrc_scan_avatar_reference_diagnostics"}
    assert "vrc_inspect_skinned_mesh_deformation" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_set_material_texture" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_configure_aao_merge_physbone" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_revert_removed_component" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_duplicate_scene_asset" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_get_execution_targets" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES


def test_remap_execution_plan_freezes_one_exact_core_call() -> None:
    calls = dashboard_server.build_scene_execution_plan(
        "vrcforge_remap_skinned_mesh_bone",
        {
            "gameObjectPath": "Avatar/Shinano_CatEars",
            "componentIndex": 0,
            "boneIndex": 2,
            "expectedCurrentBonePath": "Avatar/Head/OldBone",
            "targetBonePath": "Avatar/Head/NewBone",
            "expectedMeshName": "Shinano_CatEars",
            "preview": True,
        },
    )
    assert calls == [
        (
            "vrc_remap_skinned_mesh_bone",
            {
                "gameObjectPath": "Avatar/Shinano_CatEars",
                "componentIndex": 0,
                "boneIndex": 2,
                "expectedCurrentBonePath": "Avatar/Head/OldBone",
                "targetBonePath": "Avatar/Head/NewBone",
                "expectedMeshName": "Shinano_CatEars",
                "preview": False,
            },
        )
    ]


def test_remap_forwards_core_failure_without_swallowing_cause(monkeypatch) -> None:
    observed = {}
    failure = {
        "success": False,
        "errorCode": "bone_slot_current_path_mismatch",
        "error": "Current bone path did not match the expected receipt.",
        "failureLayer": "unity_core_dispatch",
        "failurePhase": "argument_validation",
        "causeChain": [{"code": "expected_current_bone_mismatch"}],
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
    }

    monkeypatch.setattr(dashboard_server, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(
        dashboard_server,
        "invoke_unity_mcp",
        lambda _settings, tool, request, preserve_tool_error=False: (
            observed.update(tool=tool, request=request, preserve_tool_error=preserve_tool_error)
            or SimpleNamespace(exit_code=1, payload={"isError": True, "structuredContent": failure})
        ),
    )
    result = dashboard_server.remap_skinned_mesh_bone_sync(
        {
            "projectPath": "D:/Unity/Avatar",
            "gameObjectPath": "Avatar/Shinano_CatEars",
            "componentIndex": 0,
            "boneIndex": 2,
            "expectedCurrentBonePath": "Avatar/Head/OldBone",
            "targetBonePath": "Avatar/Head/NewBone",
            "expectedMeshName": "Shinano_CatEars",
            "preview": True,
        }
    )
    assert observed["tool"] == "vrc_remap_skinned_mesh_bone"
    assert observed["preserve_tool_error"] is True
    assert result["errorCode"] == failure["errorCode"]
    assert result["failureLayer"] == failure["failureLayer"]
    assert result["failurePhase"] == failure["failurePhase"]
    assert result["causeChain"] == failure["causeChain"]
    assert result["mutationStarted"] is False
    assert result["committed"] is False
    assert result["commitState"] == failure["commitState"]
    assert result["commitStateKnown"] is True


def test_remap_argument_failure_has_complete_canonical_envelope() -> None:
    result = dashboard_server.remap_skinned_mesh_bone_sync({"projectPath": "D:/Unity/Avatar"})
    assert result == {
        "ok": False,
        "errorCode": "remap_skinned_mesh_bone_arguments_missing",
        "error": "Missing required fields: gameObjectPath, componentIndex, boneIndex, expectedCurrentBonePath, targetBonePath, expectedMeshName, preview",
        "failureLayer": "external_tool_arguments",
        "failurePhase": "argument_validation",
        "causeChain": [],
        "mutationStarted": False,
        "committed": False,
        "commitState": "not_started",
        "commitStateKnown": True,
        "toolRoutingStarted": False,
    }


def test_remap_preserves_current_and_target_skinning_metrics_verbatim(monkeypatch) -> None:
    metrics = {
        "translationMagnitude": 0.125,
        "maxAbsDeviation": 0.5,
        "determinant": 1.0,
        "nearIdentity": False,
        "reconstructedSkinMatrix": [1.0, 2.0, 3.0, 4.0],
    }
    core_payload = {
        "success": True,
        "ok": True,
        "currentSkinningMetrics": metrics,
        "targetSkinningMetrics": {**metrics, "translationMagnitude": 0.25},
    }
    observed = {}
    monkeypatch.setattr(dashboard_server, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(
        dashboard_server,
        "invoke_unity_mcp",
        lambda _settings, tool, request, preserve_tool_error=False: (
            observed.update(tool=tool, request=request, preserve_tool_error=preserve_tool_error)
            or SimpleNamespace(exit_code=0, payload=core_payload)
        ),
    )
    result = dashboard_server.remap_skinned_mesh_bone_sync({
        "projectPath": "D:/Unity/Avatar",
        "gameObjectPath": "Avatar/Body",
        "componentIndex": 0,
        "boneIndex": 3,
        "expectedCurrentBonePath": "Avatar/Armature/Neck",
        "targetBonePath": "Avatar/Armature/Head",
        "expectedMeshName": "Body",
        "preview": True,
    })
    assert observed["tool"] == "vrc_remap_skinned_mesh_bone"
    assert observed["preserve_tool_error"] is True
    assert result["currentSkinningMetrics"] is metrics
    assert result["targetSkinningMetrics"]["translationMagnitude"] == 0.25
