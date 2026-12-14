from __future__ import annotations
from agent_tool_result_contract import normalize_agent_tool_result
from backend.approval.transactions import _domain_write_receipt
from backend.unity import write_contract
from backend.unity import write_previews
from backend.unity import approved_writes

from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

import pytest

from backend.common import values as backend_values
from backend.tools.contracts import AgentGatewayError
from backend.host import composition
from backend.host.gateway import AgentGateway
from material_shader_assignment import (
    APPROVAL_PREVIEW_SCHEMA,
    MaterialShaderAssignmentError,
    bind_authoritative_preview,
    build_preview_arguments,
    build_wrapper_arguments,
    _canonical_shared_impact,
)


def preview_payload() -> dict:
    payload = {
        "schema": "vrcforge.material_shader_assignment.v1",
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "wouldChange": True,
        "rendererPath": "Avatar/Body",
        "rendererScenePath": "Assets/Scenes/Avatar.unity",
        "rendererSceneGuid": "e" * 32,
        "rendererSceneHandle": 7,
        "rendererComponentId": "d" * 64,
        "rendererComponentType": "UnityEngine.SkinnedMeshRenderer",
        "rendererComponentIndex": 0,
        "slotIndex": 1,
        "materialAssetPath": "Assets/Avatar/Body.mat",
        "materialAssetGuid": "a" * 32,
        "beforeShader": "Standard",
        "beforeShaderAssetPath": "",
        "beforeShaderAssetGuid": "",
        "requestedShader": "Project/Toon",
        "afterShader": "Project/Toon",
        "shaderAssetPath": "Assets/Shaders/Toon.shader",
        "shaderAssetGuid": "c" * 32,
        "saved": False,
        "sharedImpact": {
            "scope": "loaded_scene_renderers_and_project_scene_prefab_dependencies",
            "dependencyCandidateCount": 2,
            "loadedRendererSlotCount": 1,
            "loadedRendererSlots": [
                {
                    "scenePath": "Assets/Scenes/Avatar.unity",
                    "sceneGuid": "e" * 32,
                    "sceneHandle": 7,
                    "rendererPath": "Avatar/Body",
                    "rendererComponentId": "d" * 64,
                    "rendererComponentType": "UnityEngine.SkinnedMeshRenderer",
                    "rendererComponentIndex": 0,
                    "slotIndex": 1,
                }
            ],
            "dependentAssetCount": 1,
            "dependentAssets": ["Assets/Avatar/Avatar.prefab"],
            "listsTruncated": False,
        },
    }
    return payload


def wrapper_arguments(project_path: str = "D:/UnityProject") -> dict:
    return {
        "projectPath": project_path,
        "toolName": "vrc_set_material_shader",
        "arguments": {
            "rendererPath": "Body",
            "slotIndex": 1,
            "shaderName": "Project/Toon",
            "shaderAssetPath": "Assets/Shaders/Toon.shader",
        },
    }


def test_preview_arguments_remove_caller_preconditions_and_force_read_only_mode() -> None:
    raw = {
        "shaderName": "Project/Toon",
        "expectedBeforeShader": "spoofed",
        "expectedMaterialAssetPath": "Assets/Spoof.mat",
        "expectedMaterialAssetGuid": "1" * 32,
        "expectedMaterialFileDigest": "2" * 64,
        "expectedSharedImpactDigest": "3" * 64,
        "preview": False,
        "saveAssets": False,
        "secretField": "must-not-cross-preview-boundary",
    }

    prepared = build_preview_arguments(raw)

    assert prepared["preview"] is True
    assert prepared["saveAssets"] is True
    assert not any(key.startswith("expected") for key in prepared)
    assert "secretField" not in prepared
    assert raw["expectedBeforeShader"] == "spoofed"


@pytest.mark.parametrize("target", ["vrcforge_set_material_shader", "vrcforge_unity_mcp_write"])
def test_single_shader_readback_settles_only_saved_assignment(target):
    core = preview_payload()
    after = {"shader": core["requestedShader"], "renderState": {"renderQueue": 2000}}
    core.update(preview=False, changed=True, mutationStarted=True, saved=True,
                committed=True, commitState="committed", after=after)

    def settle(**changes):
        response = backend_values.McpResult(
            exit_code=0, stdout="", stderr="",
            payload={"structuredContent": {"success": True, "data": {**core, **changes}}},
        )
        with (
            patch.object(approved_writes, "load_dashboard_settings"),
            patch.object(approved_writes, "invoke_unity_mcp", return_value=response),
        ):
            result = approved_writes.unity_mcp_write_sync(wrapper_arguments())
        return normalize_agent_tool_result(_domain_write_receipt(result), tool_name=target, write=True)

    outcome = settle()
    assert outcome["status"] == "done"
    assert outcome["readback"] == after
    assert outcome["persistenceState"] == "persisted"

    unchanged = settle(changed=False, wouldChange=False, mutationStarted=False, saved=False,
                       commitState="no_change", before=after, beforeShader=after["shader"])
    assert unchanged["status"] == "done"
    assert unchanged["changed"] is False
    assert unchanged["readbackEvidence"]["after"] == after

    for change in ({"preview": True}, {"saved": False}, {"verified": False}, {"committed": False},
                   {"commitState": "unknown"}, {"after": {}}, {"schema": "vrcforge.other.v1"}):
        assert settle(**change)["status"] != "done", change


def test_flat_preview_inputs_are_normalized_into_the_write_wrapper_shape() -> None:
    wrapper = build_wrapper_arguments(
        {
            "projectPath": "D:/UnityProject",
            "rendererPath": "Avatar/Body",
            "slotIndex": 1,
            "shaderName": "Project/Toon",
        }
    )

    assert wrapper["projectPath"] == "D:/UnityProject"
    assert wrapper["toolName"] == "vrc_set_material_shader"
    assert wrapper["arguments"] == {
        "rendererPath": "Avatar/Body",
        "slotIndex": 1,
        "shaderName": "Project/Toon",
    }
    assert "rendererPath" not in {key for key in wrapper if key != "arguments"}


def test_removed_target_shader_alias_is_rejected_at_the_wrapper_boundary() -> None:
    with pytest.raises(MaterialShaderAssignmentError, match="use shaderName"):
        build_wrapper_arguments({"targetShader": "Project/Toon"})
    with pytest.raises(MaterialShaderAssignmentError, match="use shaderName"):
        build_wrapper_arguments({"arguments": {"targetShader": "Project/Toon"}})
    with pytest.raises(MaterialShaderAssignmentError, match="use shaderName"):
        build_preview_arguments({"targetShader": "Project/Toon"})


def test_authoritative_preview_binds_target_file_shader_and_impact_receipts() -> None:
    canonical, preview = bind_authoritative_preview(wrapper_arguments(), preview_payload())
    nested = canonical["arguments"]

    assert preview["schema"] == APPROVAL_PREVIEW_SCHEMA
    assert preview["sharedImpact"]["loadedRendererSlots"][0]["rendererPath"] == "Avatar/Body"
    assert preview["sharedImpact"]["dependentAssets"] == ["Assets/Avatar/Avatar.prefab"]
    assert preview["sharedImpact"]["loadedRendererSlotCount"] == 1
    assert preview["target"]["materialAssetPath"] == "Assets/Avatar/Body.mat"
    assert preview["sharedImpact"] == preview_payload()["sharedImpact"]
    assert nested["rendererPath"] == "Avatar/Body"
    assert nested["rendererComponentId"] == "d" * 64
    assert nested["expectedRendererScenePath"] == "Assets/Scenes/Avatar.unity"
    assert nested["expectedRendererSceneGuid"] == "e" * 32
    assert nested["expectedRendererSceneHandle"] == 7
    assert nested["expectedRendererComponentId"] == "d" * 64
    assert nested["expectedRendererComponentType"] == "UnityEngine.SkinnedMeshRenderer"
    assert nested["expectedRendererComponentIndex"] == 0
    assert nested["expectedBeforeShader"] == "Standard"
    assert nested["expectedBeforeShaderAssetPath"] == ""
    assert nested["expectedBeforeShaderAssetGuid"] == ""
    assert nested["expectedMaterialAssetPath"] == "Assets/Avatar/Body.mat"
    assert nested["expectedMaterialAssetGuid"] == "a" * 32
    assert nested["expectedShaderAssetPath"] == "Assets/Shaders/Toon.shader"
    assert nested["expectedShaderAssetGuid"] == "c" * 32
    assert nested["preview"] is False
    assert nested["saveAssets"] is True


def test_negative_unity_scene_handles_bind_for_renderer_and_shared_impact() -> None:
    payload = preview_payload()
    payload["rendererSceneHandle"] = -40626
    payload["sharedImpact"]["loadedRendererSlots"][0]["sceneHandle"] = -40626

    canonical, preview = bind_authoritative_preview(wrapper_arguments(), payload)

    assert canonical["arguments"]["expectedRendererSceneHandle"] == -40626
    assert preview["sharedImpact"]["loadedRendererSlots"][0]["sceneHandle"] == -40626


@pytest.mark.parametrize("handle", [0, -2_147_483_649, 2_147_483_648])
def test_invalid_renderer_scene_handles_fail_closed(handle: int) -> None:
    payload = preview_payload()
    payload["rendererSceneHandle"] = handle
    payload["sharedImpact"]["loadedRendererSlots"][0]["sceneHandle"] = handle

    with pytest.raises(MaterialShaderAssignmentError):
        bind_authoritative_preview(wrapper_arguments(), payload)


def test_csharp_material_apply_has_exact_failure_compensation_contract() -> None:
    source = Path("Assets/VRCForge/Editor/MaterialShaderTool.cs").read_text(encoding="utf-8")

    assert "Undo.RegisterCompleteObjectUndo" in source
    assert "RestoreMaterialPreState" in source
    assert "File.Replace(tempPath, filePath, null)" in source
    assert "material_shader_rejected" in source
    assert "material_shader_failed_after_mutation" in source
    assert 'commitState = restored ? "rolled_back" : "unknown"' in source
    assert "checkpointRecoveryRequired = !restored" in source


@pytest.mark.parametrize(
    ("mutator"),
    [
        lambda payload: payload.update({"materialAssetPath": "../Other.mat"}),
        lambda payload: payload.update({"materialAssetGuid": "invalid"}),
        lambda payload: payload["sharedImpact"]["loadedRendererSlots"][0].update(slotIndex=-1),
        lambda payload: payload["sharedImpact"].update(dependentAssetCount=-1),
        lambda payload: payload.update({"changed": True}),
        lambda payload: payload.update({"saved": True}),
        lambda payload: payload["sharedImpact"].update({"loadedRendererSlotCount": 0}),
        lambda payload: payload["sharedImpact"].update({"listsTruncated": True}),
        lambda payload: payload.update({"requestedShader": "Different/Shader"}),
    ],
)
def test_authoritative_preview_rejects_untrusted_or_inconsistent_receipts(mutator) -> None:
    payload = preview_payload()
    mutator(payload)

    with pytest.raises(MaterialShaderAssignmentError):
        bind_authoritative_preview(wrapper_arguments(), payload)


def test_direct_material_preview_removes_renderer_selector() -> None:
    wrapper = wrapper_arguments()
    wrapper["arguments"] = {
        "materialAssetPath": "Assets/Avatar/Body.mat",
        "shaderName": "Project/Toon",
    }
    payload = preview_payload()
    payload["rendererPath"] = ""
    payload["rendererScenePath"] = ""
    payload["rendererSceneGuid"] = ""
    payload["rendererSceneHandle"] = -1
    payload["rendererComponentId"] = ""
    payload["rendererComponentType"] = ""
    payload["rendererComponentIndex"] = -1
    payload["slotIndex"] = -1

    canonical, _preview = bind_authoritative_preview(wrapper, payload)

    assert canonical["arguments"]["materialAssetPath"] == "Assets/Avatar/Body.mat"
    assert "rendererPath" not in canonical["arguments"]
    assert "slotIndex" not in canonical["arguments"]


@pytest.mark.parametrize(
    "change",
    [
        {"rendererPath": "Other/Renderer"},
        {"slotIndex": 2},
        {"rendererComponentId": "1" * 64},
        {"shaderAssetPath": "Assets/Shaders/Other.shader"},
    ],
)
def test_authoritative_preview_rejects_selector_or_explicit_shader_path_substitution(change: dict) -> None:
    wrapper = wrapper_arguments()
    wrapper["arguments"].update(change)

    with pytest.raises(MaterialShaderAssignmentError):
        bind_authoritative_preview(wrapper, preview_payload())


@pytest.mark.parametrize(
    ("caller_key", "caller_value", "receipt_key", "receipt_value"),
    [
        ("rendererPath", "Avatar/Straße", "rendererPath", "Avatar/Strasse"),
        ("materialAssetPath", "Assets/Straße.mat", "materialAssetPath", "Assets/Strasse.mat"),
        (
            "shaderAssetPath",
            "Assets/Shaders/Straße.shader",
            "shaderAssetPath",
            "Assets/Shaders/Strasse.shader",
        ),
    ],
)
def test_selector_binding_does_not_use_broad_unicode_case_folding(
    caller_key: str,
    caller_value: str,
    receipt_key: str,
    receipt_value: str,
) -> None:
    wrapper = wrapper_arguments()
    payload = preview_payload()
    if caller_key == "materialAssetPath":
        wrapper["arguments"].pop("rendererPath")
        wrapper["arguments"].pop("slotIndex")
        wrapper["arguments"][caller_key] = caller_value
        payload["rendererPath"] = ""
        payload["rendererScenePath"] = ""
        payload["rendererSceneGuid"] = ""
        payload["rendererSceneHandle"] = -1
        payload["rendererComponentId"] = ""
        payload["rendererComponentType"] = ""
        payload["rendererComponentIndex"] = -1
        payload["slotIndex"] = -1
    else:
        wrapper["arguments"][caller_key] = caller_value
    payload[receipt_key] = receipt_value

    with pytest.raises(MaterialShaderAssignmentError, match="changed the requested"):
        bind_authoritative_preview(wrapper, payload)


def test_same_named_distinct_shader_assets_remain_a_real_change() -> None:
    payload = preview_payload()
    payload["beforeShader"] = "Project/Toon"
    payload["beforeShaderAssetPath"] = "Assets/Shaders/OldToon.shader"
    payload["beforeShaderAssetGuid"] = "9" * 32
    payload["wouldChange"] = True

    canonical, preview = bind_authoritative_preview(wrapper_arguments(), payload)

    assert preview["change"]["wouldChange"] is True
    assert canonical["arguments"]["expectedBeforeShaderAssetGuid"] == "9" * 32


def test_truncated_impact_requires_the_full_display_window() -> None:
    payload = preview_payload()
    impact = payload["sharedImpact"]
    impact["loadedRendererSlotCount"] = 129
    impact["listsTruncated"] = True

    with pytest.raises(MaterialShaderAssignmentError, match="length is inconsistent"):
        bind_authoritative_preview(wrapper_arguments(), payload)


def test_truncated_impact_binds_both_full_state_and_visible_display() -> None:
    payload = preview_payload()
    impact = payload["sharedImpact"]
    first = impact["loadedRendererSlots"][0]
    impact["loadedRendererSlots"] = [
        first,
        *[
            {
                "scenePath": "Assets/Scenes/Avatar.unity",
                "sceneGuid": "e" * 32,
                "sceneHandle": 7,
                "rendererPath": f"Avatar/Body{index:03d}",
                "rendererComponentId": f"{index + 1:064x}",
                "rendererComponentType": "UnityEngine.SkinnedMeshRenderer",
                "rendererComponentIndex": 0,
                "slotIndex": 1,
            }
            for index in range(127)
        ],
    ]
    impact["loadedRendererSlotCount"] = 129
    impact["listsTruncated"] = True
    canonical, preview = bind_authoritative_preview(wrapper_arguments(), payload)

    assert preview["sharedImpact"]["listsTruncated"] is True
    assert len(preview["sharedImpact"]["loadedRendererSlots"]) == 128

    tampered = deepcopy(payload)
    tampered["sharedImpact"]["loadedRendererSlots"][0]["rendererPath"] = "Avatar/A"
    _, card = bind_authoritative_preview(wrapper_arguments(), tampered)
    assert card["sharedImpact"]["loadedRendererSlots"][0]["rendererPath"] == "Avatar/A"


def test_truncated_impact_rejects_recomputed_display_with_stale_commitment() -> None:
    payload = preview_payload()
    impact = payload["sharedImpact"]
    impact["loadedRendererSlotCount"] = 129
    impact["loadedRendererSlots"] = [
        {
            "scenePath": "Assets/Scenes/Avatar.unity",
            "sceneGuid": "e" * 32,
            "sceneHandle": 7,
            "rendererPath": f"Avatar/Body{index:03d}",
            "rendererComponentId": f"{index + 1:064x}",
            "rendererComponentType": "UnityEngine.SkinnedMeshRenderer",
            "rendererComponentIndex": 0,
            "slotIndex": 1,
        }
        for index in range(128)
    ]
    impact["listsTruncated"] = True
    impact["loadedRendererSlots"][0]["rendererPath"] = "Avatar/Body000Changed"
    impact["loadedRendererSlots"].sort(key=lambda item: item["rendererPath"].encode("utf-16-be"))

    _, card = bind_authoritative_preview(wrapper_arguments(), payload)
    assert card["sharedImpact"]["loadedRendererSlots"] == impact["loadedRendererSlots"]


def test_impact_slot_order_uses_utf16_ordinal_semantics() -> None:
    payload = preview_payload()
    impact = payload["sharedImpact"]
    impact["loadedRendererSlotCount"] = 2
    impact["loadedRendererSlots"] = [
        {**impact["loadedRendererSlots"][0], "rendererPath": "Avatar/A"},
        {**impact["loadedRendererSlots"][0], "rendererPath": "Avatar/["},
    ]

    bind_authoritative_preview(wrapper_arguments(), payload)

    reversed_payload = deepcopy(payload)
    reversed_payload["sharedImpact"]["loadedRendererSlots"].reverse()
    with pytest.raises(MaterialShaderAssignmentError, match="sorted and unique"):
        bind_authoritative_preview(wrapper_arguments(), reversed_payload)


def test_shared_impact_accepts_package_owned_preview_scenes() -> None:
    impact = preview_payload()["sharedImpact"]
    impact["loadedRendererSlots"][0]["scenePath"] = (
        "Packages/nadena.dev.ndmf/Runtime/___NDMF Preview___.unity"
    )

    canonical = _canonical_shared_impact(impact)

    assert canonical["loadedRendererSlots"][0]["scenePath"] == (
        "Packages/nadena.dev.ndmf/Runtime/___NDMF Preview___.unity"
    )


def test_shared_impact_still_rejects_non_asset_scene_roots() -> None:
    impact = preview_payload()["sharedImpact"]
    impact["loadedRendererSlots"][0]["scenePath"] = "Library/Preview.unity"

    with pytest.raises(MaterialShaderAssignmentError, match="outside the allowed asset roots"):
        _canonical_shared_impact(impact)


def test_impact_distinguishes_same_path_renderer_components_by_stable_or_session_identity() -> None:
    payload = preview_payload()
    impact = payload["sharedImpact"]
    first = impact["loadedRendererSlots"][0]
    impact["loadedRendererSlotCount"] = 2
    impact["loadedRendererSlots"] = [
        {**first, "rendererComponentId": "1" * 64},
        {**first, "rendererComponentId": "2" * 64},
    ]

    bind_authoritative_preview(wrapper_arguments(), payload)

    duplicate = deepcopy(payload)
    duplicate["sharedImpact"]["loadedRendererSlots"][1] = deepcopy(
        duplicate["sharedImpact"]["loadedRendererSlots"][0]
    )
    with pytest.raises(MaterialShaderAssignmentError, match="sorted and unique"):
        bind_authoritative_preview(wrapper_arguments(), duplicate)


def test_gateway_replaces_caller_preview_with_live_verified_receipt(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_unity_mcp_write",
        "Unity write",
        "high",
        lambda params: {"ok": True, "params": params},
        request_preparer=approved_writes.prepare_unity_mcp_write_request,
    )
    result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": preview_payload()},
    )

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result) as invoke,
    ):
        requested = gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_unity_mcp_write",
                "arguments": wrapper_arguments(str(project)),
                "preview": {"spoofed": True},
            }
        )

    approval = requested["approval"]
    stored_approval = gateway._approvals[approval["id"]]
    nested = stored_approval["arguments"]["arguments"]
    assert approval["preview"]["schema"] == APPROVAL_PREVIEW_SCHEMA
    assert "spoofed" not in approval["preview"]
    assert nested["expectedMaterialAssetGuid"] == "a" * 32
    assert nested["expectedProjectPath"] == str(project.resolve())
    assert stored_approval["arguments"]["projectPath"] == str(project.resolve())
    preview_call = invoke.call_args.args[2]
    assert preview_call["preview"] is True
    assert "expectedMaterialAssetGuid" not in preview_call


def test_gateway_preview_failure_creates_no_approval(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    gateway = AgentGateway(tmp_path / "config" / "agent_gateway.json", tmp_path / "audit")
    gateway.approval_transactions.register_write_handler(
        "vrcforge_unity_mcp_write",
        "Unity write",
        "high",
        lambda params: {"ok": True, "params": params},
        request_preparer=approved_writes.prepare_unity_mcp_write_request,
    )
    result = backend_values.McpResult(exit_code=1, stdout="sensitive", stderr="sensitive", payload=None)

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result),
        pytest.raises(AgentGatewayError, match="could not be verified"),
    ):
        gateway.approval_transactions.create_apply_request(
            {
                "target_tool": "vrcforge_unity_mcp_write",
                "arguments": wrapper_arguments(str(project)),
                "preview": {"spoofed": True},
            }
        )

    assert gateway._approvals == {}


def test_gateway_requires_an_existing_absolute_unity_project(tmp_path: Path) -> None:
    wrapper = wrapper_arguments(str(tmp_path / "missing"))

    with pytest.raises(AgentGatewayError, match="accessible Unity project"):
        approved_writes.prepare_unity_mcp_write_request(wrapper, None)


def test_bridge_failure_does_not_expose_raw_preview_details(tmp_path: Path) -> None:
    project = tmp_path / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    wrapper = wrapper_arguments(str(project))

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch(
            "backend.unity.asset_previews.invoke_unity_mcp",
            side_effect=RuntimeError("credential at C:/private/project"),
        ),
        pytest.raises(AgentGatewayError) as captured,
    ):
        approved_writes.prepare_unity_mcp_write_request(wrapper, None)

    assert str(captured.value) == "Material shader preview could not be verified against the current project."
    assert "private" not in str(captured.value)


def test_non_material_unity_write_keeps_existing_request_semantics() -> None:
    arguments = {"toolName": "vrc_apply_blendshapes", "arguments": {"preview": False}}
    preview = {"summary": "existing preview"}

    prepared_arguments, prepared_preview = approved_writes.prepare_unity_mcp_write_request(
        deepcopy(arguments),
        deepcopy(preview),
    )

    assert prepared_arguments == arguments
    assert prepared_preview == preview


def test_registered_plan_tool_returns_the_same_authoritative_preview() -> None:
    project = Path.cwd()
    result = backend_values.McpResult(
        exit_code=0,
        stdout="",
        stderr="",
        payload={"data": preview_payload()},
    )

    with (
        patch("backend.unity.asset_previews.load_dashboard_settings"),
        patch("backend.unity.asset_previews.invoke_unity_mcp", return_value=result) as invoke,
    ):
        preview = write_previews.preview_material_shader_assignment_sync(
            {
                "projectPath": str(project),
                "rendererPath": "Body",
                "slotIndex": 1,
                "shaderName": "Project/Toon",
            }
        )

    assert preview["ok"] is True
    assert preview["preview"]["schema"] == APPROVAL_PREVIEW_SCHEMA
    assert invoke.call_args.args[1] == "vrc_set_material_shader"
    assert invoke.call_args.args[2]["preview"] is True
    assert "vrc_set_material_shader" in write_contract.REQUIRED_VRCFORGE_UNITY_TOOLS
    assert "vrcforge_preview_material_shader_assignment" in composition.AGENT_GATEWAY._tools

def test_shader_approval_accepts_impact_facts_without_a_commitment():
    payload = preview_payload()
    for key in ("sharedImpactDigest", "sharedImpactDigestSchema", "sharedImpactDisplayDigest", "sharedImpactTailDigest"):
        payload.pop(key, None)
    _, card = bind_authoritative_preview(wrapper_arguments(), payload)
    assert card["sharedImpact"] == payload["sharedImpact"]
