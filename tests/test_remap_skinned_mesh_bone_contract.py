from __future__ import annotations
import external_mcp_tool_blocks
import unity_tool_schema_projection
import unity_write_input_schemas
from unity_execution_plans_scene import build_scene_execution_plan

from types import SimpleNamespace
from pathlib import Path

from backend.unity import scene as unity_scene
from backend.unity import skinning as unity_skinning
from backend.host import composition
import unity_mcp_tool_contract
from backend.approval.transactions import _build_recovery_readback_hint
from backend.host.gateway import AgentGateway


def test_remap_schema_is_shared_and_exposed_in_avatar_block() -> None:
    source_schema = unity_write_input_schemas.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_remap_skinned_mesh_bone"]
    schema = unity_tool_schema_projection.canonical_unity_write_tool_input_schema("vrcforge_remap_skinned_mesh_bone")
    assert schema["additionalProperties"] is False
    assert schema["required"] == [
        "projectPath", "gameObjectPath", "componentIndex", "expectedMeshName", "preview",
    ]
    assert schema["oneOf"][0]["required"] == ["boneIndex", "expectedCurrentBonePath", "targetBonePath"]
    assert schema["oneOf"][1]["required"] == ["items"]
    assert set(source_schema["properties"]) < set(schema["properties"])
    assert set(schema["properties"]) - set(source_schema["properties"]) == {"checkpointChoice"}
    assert "vrcforge_remap_skinned_mesh_bone" in external_mcp_tool_blocks.EXTERNAL_MCP_WRITE_TOOL_BLOCKS["avatar"]
    assert "vrcforge_remap_skinned_mesh_bone" in composition.AGENT_GATEWAY.approval_transactions.registered_write_target_names()
    from pathlib import Path
    core_contract = (Path(__file__).resolve().parents[1] / "Assets/VRCForge/Editor/MCP/VRCForgeMcpToolContract.cs").read_text()
    assert f'ToolContractVersion = "{unity_mcp_tool_contract.TOOL_CONTRACT_VERSION}"' in core_contract
    from test_unity_mcp_core_policy import _declared_core_commands
    assert set(_declared_core_commands()) == unity_mcp_tool_contract.EXPECTED_TOOL_NAMES | unity_mcp_tool_contract.SCAN_SCOPE_TOOL_NAMES
    assert int(unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_CONTRACT_VERSION) < int(unity_mcp_tool_contract.TOOL_CONTRACT_VERSION)
    assert unity_mcp_tool_contract.EXPECTED_TOOL_NAMES - unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES == {
        "vrc_scan_avatar_reference_diagnostics",
        "vrc_move_asset",
        "vrc_get_scene_view_display",
        "vrc_restore_scene_view_shaded",
        "vrc_inspect_editor_ui",
        "vrc_inspect_blendshape_impact",
        "vrc_scan_blendshape_drivers",
        "vrc_physics_query",
        "vrc_set_gameobject_layer",
    } | unity_mcp_tool_contract.WORLD_TOOL_NAMES | unity_mcp_tool_contract.SCENE_AUTHORING_COMMANDS
    assert "vrc_inspect_skinned_mesh_deformation" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_set_material_texture" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_configure_aao_merge_physbone" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_revert_removed_component" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_duplicate_scene_asset" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES
    assert "vrc_get_execution_targets" in unity_mcp_tool_contract.PREVIOUS_CORE_TOOL_NAMES


def test_remap_execution_plan_freezes_one_exact_core_call() -> None:
    calls = build_scene_execution_plan(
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

    monkeypatch.setattr(unity_skinning, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(
        unity_skinning,
        "invoke_unity_mcp",
        lambda _settings, tool, request, preserve_tool_error=False: (
            observed.update(tool=tool, request=request, preserve_tool_error=preserve_tool_error)
            or SimpleNamespace(exit_code=1, payload={"isError": True, "structuredContent": failure})
        ),
    )
    result = unity_skinning.remap_skinned_mesh_bone_sync(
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
    result = unity_skinning.remap_skinned_mesh_bone_sync({"projectPath": "D:/Unity/Avatar"})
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
    monkeypatch.setattr(unity_skinning, "load_dashboard_settings", lambda _request: SimpleNamespace())
    monkeypatch.setattr(
        unity_skinning,
        "invoke_unity_mcp",
        lambda _settings, tool, request, preserve_tool_error=False: (
            observed.update(tool=tool, request=request, preserve_tool_error=preserve_tool_error)
            or SimpleNamespace(exit_code=0, payload=core_payload)
        ),
    )
    result = unity_skinning.remap_skinned_mesh_bone_sync({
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


def _remap_recovery(
    tmp_path: Path,
    *,
    game_object_path: str,
    mesh_name: str,
    bone_index: int,
    old_path: str,
    target_path: str,
    current_path: str,
) -> dict:
    return {
        "projectRoot": str(tmp_path),
        "targetTool": "vrcforge_remap_skinned_mesh_bone",
        # This is the shape of the original stored recoveries: readbackHint is
        # sparse, while target and argumentsSummary retain the exact receipt.
        "readbackHint": {"projectPath": str(tmp_path), "gameObjectPath": game_object_path, "componentIndex": 0},
        "target": {
            "projectPath": str(tmp_path), "gameObjectPath": game_object_path,
            "expectedCurrentBonePath": old_path, "targetBonePath": target_path,
        },
        "argumentsSummary": {
            "projectPath": str(tmp_path), "gameObjectPath": game_object_path,
            "componentIndex": 0, "boneIndex": bone_index, "expectedMeshName": mesh_name,
            "expectedCurrentBonePath": old_path, "targetBonePath": target_path,
        },
        "currentPath": current_path,
    }


def test_original_remap_recovery_is_settled_by_exact_component_slot_and_paths(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    monkeypatch.setattr(composition.RECOVERY_READBACK, "unity_status", SimpleNamespace(
        build_unity_status_snapshot=lambda project_root: {"connected": True}))
    monkeypatch.setattr(unity_scene, "get_gameobject_sync", lambda params: {
        "ok": True, "gameObjectPath": params["gameObjectPath"],
        "scenePath": "Assets/Avatar.unity", "globalObjectId": "object-tail",
        "componentIdentities": [{"type": "UnityEngine.SkinnedMeshRenderer", "componentIndex": 0,
                                  "globalObjectId": "component-1"}],
    })

    def inspect_tail(params):
        assert params["minimumWeight"] == 0.0
        return {
            "ok": True, "gameObjectPath": params["gameObjectPath"], "componentIndex": 0,
            "meshName": "Tail Mesh", "allUsedBonesResolved": False,
            "usedBones": [{"index": 183, "gameObjectPath": "Avatar/Armature/Hips/New_Tail_Rig/Tail.001/Tail.002/Tail.003/Tail.004/Tail.005/Tail.006"}],
        }
    monkeypatch.setattr(unity_skinning, "inspect_skinned_mesh_bone_usage_sync", inspect_tail)
    recovery = _remap_recovery(
            tmp_path,
            game_object_path="Avatar/Tail",
            mesh_name="Tail Mesh",
            bone_index=183,
            old_path="Donor/Armature/Hips/Tail/Tail.001/Tail.002/Tail.003/Tail.004/Tail.005/Tail.006",
            target_path="Avatar/Armature/Hips/New_Tail_Rig/Tail.001/Tail.002/Tail.003/Tail.004/Tail.005/Tail.006",
            current_path="Avatar/Armature/Hips/New_Tail_Rig/Tail.001/Tail.002/Tail.003/Tail.004/Tail.005/Tail.006",
        )
    recovery["argumentsSummary"].update({
        "scenePath": "Assets/Avatar.unity",
        "globalObjectId": "object-tail",
        "componentGlobalObjectId": "component-1",
    })
    recovery["executionTarget"] = {
        "scene": {"assetPath": "Assets/Avatar.unity"},
        "object": {"exactHierarchyPath": "Avatar/Tail", "globalObjectId": "object-tail"},
        "component": {"type": "UnityEngine.SkinnedMeshRenderer", "globalObjectId": "component-1"},
    }
    result = composition.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(recovery)
    assert result["status"] == "done"
    assert result["needsUserAttention"] is False
    assert result["readback"]["boneIndex"] == 183


def test_remap_recovery_distinguishes_not_executed_and_unresolved_slot(monkeypatch, tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    monkeypatch.setattr(composition.RECOVERY_READBACK, "unity_status", SimpleNamespace(
        build_unity_status_snapshot=lambda project_root: {"connected": True}))
    monkeypatch.setattr(unity_scene, "get_gameobject_sync", lambda params: {
        "ok": True, "gameObjectPath": params["gameObjectPath"],
        "componentIdentities": [{"type": "UnityEngine.SkinnedMeshRenderer", "componentIndex": 0}],
    })

    monkeypatch.setattr(unity_skinning, "inspect_skinned_mesh_bone_usage_sync", lambda params: {
        "ok": True, "gameObjectPath": params["gameObjectPath"], "componentIndex": 0,
        "meshName": "Ear Mesh", "allUsedBonesResolved": True,
        "usedBones": [{"index": 145, "gameObjectPath": "Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot"}],
    })
    not_executed = composition.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(
        _remap_recovery(
            tmp_path,
            game_object_path="Avatar/Ears",
            mesh_name="Ear Mesh",
            bone_index=145,
            old_path="Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
            target_path="Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
            current_path="Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
        ))
    assert not_executed["status"] == "not_executed"
    assert not_executed["needsUserAttention"] is False
    monkeypatch.setattr(unity_skinning, "inspect_skinned_mesh_bone_usage_sync", lambda params: {
        "ok": True, "gameObjectPath": params["gameObjectPath"], "componentIndex": 0,
        "meshName": "Ear Mesh", "allUsedBonesResolved": True,
        "usedBones": [{"index": 145, "gameObjectPath": "Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig"}],
    })
    done = composition.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(
        _remap_recovery(
            tmp_path,
            game_object_path="Avatar/Ears",
            mesh_name="Ear Mesh",
            bone_index=145,
            old_path="Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
            target_path="Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
            current_path="Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
        ))
    assert done["status"] == "done"
    assert done["needsUserAttention"] is False
    monkeypatch.setattr(unity_skinning, "inspect_skinned_mesh_bone_usage_sync", lambda params: {
        "ok": True, "gameObjectPath": params["gameObjectPath"], "componentIndex": 0,
        "meshName": "Ear Mesh", "allUsedBonesResolved": True,
        "usedBones": [{"index": 145, "gameObjectPath": "Avatar/Armature/Hips/Spine/Chest/Neck/Head/Unexpected"}],
    })
    unresolved = composition.RECOVERY_READBACK.probe_interrupted_apply_recovery_readback(
        _remap_recovery(
            tmp_path,
            game_object_path="Avatar/Ears",
            mesh_name="Ear Mesh",
            bone_index=145,
            old_path="Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
            target_path="Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
            current_path="Avatar/Armature/Hips/Spine/Chest/Neck/Head/Unexpected",
        ))
    assert unresolved["status"] == "unknown"
    assert unresolved["needsUserAttention"] is True


def test_new_remap_recovery_hint_retains_exact_slot_and_path_receipt(tmp_path: Path) -> None:
    hint = _build_recovery_readback_hint("vrcforge_remap_skinned_mesh_bone", {
        "projectPath": str(tmp_path), "gameObjectPath": "Avatar/Ears",
        "componentIndex": 0, "boneIndex": 145,
        "expectedCurrentBonePath": "Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
        "targetBonePath": "Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
        "expectedMeshName": "Ear Mesh",
    })
    assert {key: hint[key] for key in (
        "componentIndex", "boneIndex", "expectedCurrentBonePath", "targetBonePath", "expectedMeshName"
    )} == {
        "componentIndex": 0, "boneIndex": 145,
        "expectedCurrentBonePath": "Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
        "targetBonePath": "Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
        "expectedMeshName": "Ear Mesh",
    }


def test_terminal_remap_recovery_keeps_arguments_summary_for_restart_probe(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    recovery = {
        "id": "fixture-remap-restart",
        "approvalId": "approval-fixture-remap",
        "targetTool": "vrcforge_remap_skinned_mesh_bone",
        "projectRoot": str(tmp_path),
        "checkpointId": "checkpoint-fixture-remap",
        "argumentsSummary": {
            "gameObjectPath": "Avatar/Ears",
            "componentIndex": 0,
            "boneIndex": 145,
            "expectedMeshName": "Ear Mesh",
            "expectedCurrentBonePath": "Donor/Armature/Hips/Spine/Chest/Neck/Head/EarRoot",
            "targetBonePath": "Avatar/Armature/Hips/Spine/Chest/Neck/Head/New_Ear_Rig",
        },
    }
    saved = gateway.approval_transactions._finish_apply_recovery(  # noqa: SLF001
        recovery,
        status="needs_recovery",
        resolution="write_failed_after_checkpoint",
        auto_reconcile_status="undetermined",
        auto_reconcile_reason="readback unavailable",
    )
    assert saved["argumentsSummary"]["boneIndex"] == 145
    assert saved["argumentsSummary"]["targetBonePath"].endswith("New_Ear_Rig")


def test_legacy_terminal_row_rehydrates_original_remap_receipt_for_refresh_probe(tmp_path: Path) -> None:
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    initial = {
        "id": "legacy-fixture-remap",
        "status": "applying",
        "targetTool": "vrcforge_remap_skinned_mesh_bone",
        "projectRoot": str(tmp_path),
        "argumentsSummary": {"boneIndex": 183, "expectedMeshName": "Tail Mesh"},
        "target": {"gameObjectPath": "Avatar/Tail"},
        "readbackHint": {"componentIndex": 0},
    }
    gateway.checkpoint_recovery._append_apply_recovery_entry(initial)  # noqa: SLF001
    gateway.checkpoint_recovery._append_apply_recovery_entry({  # noqa: SLF001
        "id": initial["id"], "status": "unknown", "targetTool": initial["targetTool"],
        "projectRoot": str(tmp_path), "needsUserAttention": True,
    })
    active = gateway.checkpoint_recovery._active_apply_recoveries()  # noqa: SLF001
    assert active[0]["argumentsSummary"]["boneIndex"] == 183
    assert active[0]["readbackHint"]["componentIndex"] == 0


def test_chain_is_one_frozen_call_and_recovery_requires_every_weighted_slot(monkeypatch, tmp_path):
    from skinned_mesh_recovery import probe_remap_recovery_readback

    tool = "vrcforge_remap_skinned_mesh_bone"
    items = [{"boneIndex": i, "expectedCurrentBonePath": "A" + suffix, "targetBonePath": "B" + suffix}
             for i, suffix in enumerate(("", "/Tip"))]
    args = dict(projectPath=str(tmp_path), gameObjectPath="Body", componentIndex=0,
                expectedMeshName="BodyMesh", preview=True, items=items)
    calls = build_scene_execution_plan(tool, args)
    assert len(calls) == 1 and calls[0][1]["items"] == items and calls[0][1]["preview"] is False
    assert calls[0][1]["items"][0] is not items[0]
    sent = []
    monkeypatch.setattr(unity_skinning, "load_dashboard_settings", lambda request: SimpleNamespace())
    monkeypatch.setattr(unity_skinning, "invoke_unity_mcp", lambda settings, name, request, **kwargs:
                        sent.append((name, request)) or SimpleNamespace(exit_code=0, payload={"structuredContent": {"ok": True}}))
    assert unity_skinning.remap_skinned_mesh_bone_sync(args)["ok"]
    assert sent == [(calls[0][0], {**calls[0][1], "preview": True})]
    for invalid in (dict(items=[]), dict(items=[items[0], items[0]]), dict(boneIndex=0)):
        assert not unity_skinning.remap_skinned_mesh_bone_sync({**args, **invalid})["ok"]
    assert len(sent) == 1
    hint = _build_recovery_readback_hint(tool, args)
    assert hint["items"] == items
    for paths, expected in [(("A", "A/Tip"), "not_executed"), (("B", "A/Tip"), "unknown"), (("B", "B/Tip"), "done")]:
        result = probe_remap_recovery_readback(
            {"readbackHint": hint}, project_root=str(tmp_path),
            read_gameobject=lambda request: dict(ok=True, gameObjectPath="Body", componentIdentities=[
                dict(type="UnityEngine.SkinnedMeshRenderer", componentIndex=0)]),
            inspect_usage=lambda request: dict(ok=True, gameObjectPath="Body", componentIndex=0,
                meshName="BodyMesh", usedBones=[dict(index=i, gameObjectPath=path) for i, path in enumerate(paths)]),
        )
        assert result["status"] == expected, result
