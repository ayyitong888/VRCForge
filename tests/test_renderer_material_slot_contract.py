from pathlib import Path
from test_unity_mcp_core_policy import _declared_core_commands

import re

import pytest

from renderer_material_slot_assignment import (
    RendererMaterialSlotError,
    bind_authoritative_preview,
    build_wrapper_arguments,
    observed_no_change,
    validate_apply_result,
)


ROOT = Path(__file__).parents[1]
EDITOR = ROOT / "Assets" / "VRCForge" / "Editor"
TOOL = EDITOR / "RendererMaterialSlotTool.cs"
CONTRACT = EDITOR / "MCP" / "VRCForgeMcpToolContract.cs"


def read(path):
    return path.read_text(encoding="utf-8")


def test_raw_core_tool_is_in_exact_contract_and_preview_lane():
    contract = read(CONTRACT)
    from unity_core_test_source import tool_metadata
    assert re.search(r' ToolContractVersion = "[0-9]+";', contract)
    assert _declared_core_commands()["vrc_set_renderer_material_slot"] == ("VRCForge.Editor.RendererMaterialSlotTool", "RequiresApproval")
    assert tool_metadata("PreviewMode", "VRCForgePreviewMode")["vrc_set_renderer_material_slot"] == "Explicit"


def test_tool_is_generic_and_uses_stable_renderer_identity():
    tool = read(TOOL)
    assert 'toolId: "vrc_set_renderer_material_slot"' in tool
    assert 'RendererComponentIdentity.Create' in tool
    assert 'rendererComponentId' in tool
    assert 'SceneObjectCopyCore.ResolveSavedSceneOwner' in tool
    assert 'SceneObjectCopyCore.ResolveUniqueGameObject' in tool
    assert 'hierarchyPathIsDisplayOnly = true' in tool
    assert 'sharedMaterials' in tool


def test_apply_binds_scene_identity_and_material_evidence_with_persisted_readback():
    tool = read(TOOL)
    for field in ("expectedScenePath", "expectedSceneGuid", "expectedSceneHandle",
                  "expectedBeforeMaterialAssetPath",
                  "expectedBeforeMaterialGuid", "expectedBeforeMaterialLocalId",
                  "expectedNewMaterialGuid", "expectedNewMaterialLocalId"):
        assert field in tool
    assert 'EditorSceneManager.SaveScene' not in tool
    assert 'EditorSceneManager.MarkSceneDirty' in tool
    assert 'AssetDatabase.TryGetGUIDAndLocalFileIdentifier' in tool
    assert 'SceneObjectCopyCore.ResolveSceneForWrite' in tool
    assert 'inMemoryReadback' in tool
    assert 'readbackVerified' in tool
    assert 'SceneObjectCopyCore.SceneNotSavedNotice' in tool
    assert 'Undo.RegisterCompleteObjectUndo' in tool
    assert 'VerifySlots' in tool


def test_material_path_is_assets_mat_main_persistent_and_containment_checked():
    tool = read(TOOL)
    assert 'p.StartsWith("Assets/"' in tool
    assert 'p.EndsWith(".mat"' in tool
    assert 'AssetDatabase.IsMainAsset' in tool
    assert 'EditorUtility.IsPersistent' in tool
    assert 'escaped the project root' in tool
    assert 'FileAttributes.ReparsePoint' not in tool
    assert 'FileAttributes.ReadOnly' not in tool


def test_undo_restoration_uses_exact_slot_readback_after_scene_save():
    tool = read(TOOL)
    rollback = tool.split("if (mutationStarted)", 1)[1].split("private static object Payload", 1)[0]
    assert "EditorSceneManager.SaveScene" not in rollback
    assert "Undo.RevertAllDownToGroup" in rollback
    assert "restoredTarget.Renderer.sharedMaterials.Select(MaterialIdentity).SequenceEqual(beforeSlots)" in rollback
    assert rollback.index("Undo.RevertAllDownToGroup") < rollback.index("restored = true")


def _preview():
    return {
        "schema": "vrcforge.renderer_material_slot.v1",
        "preview": True,
        "mutationStarted": False,
        "applied": False,
        "committed": False,
        "sceneSaved": False,
        "persistedReadback": False,
        "rendererPath": "Root/Avatar/Body",
        "rendererComponentId": "a" * 64,
        "rendererComponentType": "UnityEngine.SkinnedMeshRenderer",
        "rendererComponentIndex": 0,
        "scenePath": "Assets/2.unity",
        "sceneGuid": "b" * 32,
        "sceneHandle": 7,
        "sceneFileVersion": "123:456:789:1024",
        "sceneFileDigest": "7" * 64,
        "sceneMetaDigest": "8" * 64,
        "sceneMetaIdentity": "meta",
        "assetDependencyHashes": {
            "Assets/VRCForge/Generated/OpaqueGenerated.mat": "1" * 32,
            "Assets/Voidcat/Sapphy/Materials/liltoon/Expressions.mat": "2" * 32,
            "Assets/ReferencedTexture.png": "3" * 32,
        },
        "slotIndex": 0,
        "beforeMaterial": {
            "name": "OpaqueGenerated",
            "shader": "Hidden/lilToonOutline",
            "renderQueue": 2000,
            "assetPath": "Assets/VRCForge/Generated/OpaqueGenerated.mat",
            "assetGuid": "d" * 32,
            "assetLocalId": 2100000,
        },
        "newMaterial": {
            "name": "Expressions",
            "shader": "Hidden/lilToonTransparent",
            "renderQueue": 2459,
            "assetPath": "Assets/Voidcat/Sapphy/Materials/liltoon/Expressions.mat",
            "assetGuid": "f" * 32,
            "assetLocalId": 2100001,
        },
        "newMaterialAssetPath": "Assets/Voidcat/Sapphy/Materials/liltoon/Expressions.mat",
        "newMaterialAssetGuid": "f" * 32,
        "newMaterialAssetLocalId": 2100001,
    }


def test_gateway_binds_authoritative_preview_to_exact_apply_fields():
    wrapper = build_wrapper_arguments(
        {
            "projectPath": "D:/UnityProject",
            "rendererPath": "Root/Avatar/Body",
            "slotIndex": 0,
            "newMaterialAssetPath": "Assets/Voidcat/Sapphy/Materials/liltoon/Expressions.mat",
        }
    )
    canonical, approval = bind_authoritative_preview(wrapper, _preview())
    arguments = canonical["arguments"]
    assert arguments["rendererComponentId"] == "a" * 64
    assert "expectedSceneFileDigest" not in arguments
    assert arguments["expectedAssetDependencyHashes"] == _preview()["assetDependencyHashes"]
    assert approval["assetDependencyHashes"] == arguments["expectedAssetDependencyHashes"]
    assert arguments["expectedBeforeMaterialLocalId"] == 2100000
    assert arguments["expectedNewMaterialLocalId"] == 2100001
    assert approval["freshReadbackRequired"] is True


@pytest.mark.parametrize("versions", [None, {}, {"Assets/ReferencedTexture.png": "1" * 32}, {"Assets/ReferencedTexture.png": True}])
def test_gateway_refuses_unbound_material_dependencies(versions):
    preview = _preview()
    wrapper = build_wrapper_arguments({"projectPath": "D:/UnityProject", "rendererPath": preview["rendererPath"],
        "slotIndex": 0, "newMaterialAssetPath": preview["newMaterialAssetPath"]})
    preview["assetDependencyHashes"] = versions
    with pytest.raises(RendererMaterialSlotError, match="dependency version"):
        bind_authoritative_preview(wrapper, preview)


def test_gateway_accepts_verified_noop_and_rejects_forged_change_facts():
    preview = _preview()
    preview["newMaterial"]["assetPath"] = preview["beforeMaterial"]["assetPath"]
    preview["newMaterial"]["assetGuid"] = preview["beforeMaterial"]["assetGuid"]
    preview["newMaterial"]["assetLocalId"] = preview["beforeMaterial"]["assetLocalId"]
    preview["newMaterialAssetLocalId"] = preview["beforeMaterial"]["assetLocalId"]
    preview["newMaterialAssetPath"] = preview["beforeMaterial"]["assetPath"]
    preview["newMaterialAssetGuid"] = preview["beforeMaterial"]["assetGuid"]
    wrapper = build_wrapper_arguments(
        {
            "rendererPath": "Root/Avatar/Body",
            "slotIndex": 0,
            "newMaterialAssetPath": preview["newMaterialAssetPath"],
        }
    )
    canonical, approval = bind_authoritative_preview(wrapper, preview)
    assert approval["changed"] is False and approval["rollbackRequired"] is False
    result = observed_no_change("vrcforge_set_renderer_material_slot", canonical, approval)
    assert result["status"] == "done" and result["mutationStarted"] is False
    assert result["readback"]["material"]["assetGuid"] == preview["newMaterialAssetGuid"]
    assert observed_no_change("another_tool", canonical, approval) is None
    noop = {**preview, "preview": False, "changed": False, "verified": True, "commitState": "no_change",
            "inMemoryReadback": True, "readbackVerified": True}
    assert validate_apply_result(canonical["arguments"], noop) == noop
    with pytest.raises(RendererMaterialSlotError, match="conflicts"):
        validate_apply_result(canonical["arguments"], {**noop, "mutationStarted": True})
    with pytest.raises(RendererMaterialSlotError, match="Unchanged material"):
        validate_apply_result(canonical["arguments"], {**noop, "beforeMaterial": _preview()["newMaterial"]})

    apply = _preview()
    apply.update(
        {
            "preview": False,
            "mutationStarted": True,
            "applied": True,
            "committed": True,
            "sceneSaved": True,
            "persistedReadback": True,
        }
    )
    arguments = {
        "rendererComponentId": "a" * 64,
        "slotIndex": 0,
        "newMaterialAssetPath": apply["newMaterialAssetPath"],
        "expectedNewMaterialGuid": apply["newMaterialAssetGuid"],
        "expectedNewMaterialLocalId": apply["newMaterialAssetLocalId"],
    }
    assert validate_apply_result(arguments, apply) == apply


def test_authoritative_already_satisfied_request_returns_without_approval_or_dispatch(tmp_path):
    from backend.host.gateway import AgentGateway

    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    service = gateway.approval_transactions
    target = "vrcforge_set_renderer_material_slot"
    preview = _preview()
    preview["beforeMaterial"] = preview["newMaterial"]
    request = {"projectPath": str(tmp_path), "rendererPath": preview["rendererPath"], "slotIndex": 0,
               "newMaterialAssetPath": preview["newMaterialAssetPath"]}
    service.register_write_handler(target, "Set one fixture material slot", "medium",
                                   lambda *_: pytest.fail("No mutation should be dispatched"),
                                   request_preparer=lambda args, _: bind_authoritative_preview(build_wrapper_arguments(args), preview))
    result = service._execute_write_request(target, request, "fixture-agent")
    assert result["status"] == "done" and result["result"]["changed"] is False
    assert gateway._approvals == {}

    prepared = service.prepare_external_mcp_write(target, request)
    assert prepared["requiresUserConfirmation"] is False
    external = service.execute_prepared_external_mcp_write(prepared)
    assert external["status"] == "done" and external["changed"] is False
    assert external.get("checkpoint") is None and gateway._approvals == {}
