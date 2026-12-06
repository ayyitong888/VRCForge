"""Tests for Commit 2 of 四 · 3: dirty/untitled in-memory scene writes and live-memory reads."""
from __future__ import annotations

import copy
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

import agent_progress_evidence
import agent_task_loop
import dashboard_server
import execution_target
from agent_approval_transactions import _domain_write_receipt
from agent_gateway import AgentGateway
from agent_tool_result_contract import native_success_receipt, normalize_agent_tool_result
from authoritative_unity_writes import validated_unity_write_receipt_fields
from component_feature_write import (
    COMPATIBILITY_DIGEST_SCHEMA,
    EXPECTED_COMPATIBILITY,
    FEATURE_DIGEST_SCHEMA,
    RESULT_SCHEMA as FEATURE_RESULT_SCHEMA,
    TOOL_NAME as FEATURE_TOOL_NAME,
    bind_authoritative_preview as bind_feature_preview,
    compute_compatibility_digest,
    compute_feature_digest,
    compute_preview_digest as compute_feature_preview_digest,
)
from constraint_source_write import (
    RESULT_SCHEMA as CONSTRAINT_RESULT_SCHEMA,
    SOURCES_DIGEST_SCHEMA,
    TOOL_NAME as CONSTRAINT_TOOL_NAME,
    bind_authoritative_preview as bind_constraint_preview,
    compute_component_id,
    compute_sources_digest,
)
from execution_target import (
    EXECUTION_TARGET_SCHEMA,
    canonical_namespace,
    is_untitled_scene_identity,
    scene_identity_matches,
    validate_execution_target,
)
from tests.execution_target_fixtures import project_identity
from external_tool_result_contract import canonical_result_facts
from renderer_material_slot_assignment import (
    RESULT_SCHEMA as MATERIAL_RESULT_SCHEMA,
    RendererMaterialSlotError,
    validate_apply_result as validate_material_apply_result,
)
from texture_import_settings import (
    RESULT_SCHEMA as TEXTURE_RESULT_SCHEMA,
    TOOL_NAME as TEXTURE_TOOL_NAME,
    bind_authoritative_preview as bind_texture_preview,
    compute_settings_digest,
)
from unity_blendshape_checkpoint import prepare_blendshape_checkpoint
from unity_component_checkpoint import prepare_component_property_checkpoint
from unity_execution_plans_scene import build_scene_execution_plan
from unity_scene_workflow_checkpoint import prepare_scene_workflow_checkpoint
from unity_yaml_inspection import inspect_unity_yaml, register_yaml_inspection


ROOT = Path(__file__).resolve().parents[1]
EDITOR_DIR = ROOT / "Assets" / "VRCForge" / "Editor"
NOTICE = "改动在内存里，场景还没保存"


def _untitled_target(project_root: Path, *, scope: str = "object") -> dict:
    root_text = str(project_root.resolve())
    target: dict = {
        "schema": EXECUTION_TARGET_SCHEMA,
        "scope": scope,
        "ambiguous": False,
        "resolutionCandidateCount": 1,
        "project": {"root": root_text, "projectId": project_identity(root_text)},
        "editor": {"unityPid": 4321, "processStartTime": "123.000000", "coreInstanceId": "core-mem-1"},
        "scene": {"guid": "untitled:7", "assetPath": "", "absolutePath": "", "revision": "1", "digest": "a" * 64},
    }
    if scope in {"avatar", "object", "component"}:
        target["avatar"] = {"globalObjectId": "gid-avatar-1", "exactHierarchyPath": "Avatar"}
    if scope in {"object", "component"}:
        target["object"] = {"globalObjectId": "gid-object-1", "exactHierarchyPath": "Avatar/Hat"}
    if scope == "component":
        target["component"] = {
            "globalObjectId": "gid-comp-1",
            "type": "UnityEngine.SkinnedMeshRenderer",
        }
    target["namespace"] = canonical_namespace(target)
    return target


def test_csharp_editor_invariants_for_in_memory_writes_and_live_reads() -> None:
    save_scene_files = sorted(
        path.relative_to(EDITOR_DIR).as_posix()
        for path in EDITOR_DIR.rglob("*.cs")
        if "EditorSceneManager.SaveScene" in path.read_text(encoding="utf-8-sig")
    )
    assert save_scene_files == [
        "AtomicReferenceRenameTool.cs",
        "SaveNewSceneTool.cs",
        "Stage1SceneTools.cs",
    ]

    for path in EDITOR_DIR.rglob("*.cs"):
        assert "UnsavedSceneException" not in path.read_text(encoding="utf-8-sig"), path

    copy_core = (EDITOR_DIR / "SceneObjectCopyCore.cs").read_text(encoding="utf-8-sig")
    assert f'SceneNotSavedNotice = "{NOTICE}"' in copy_core

    setup_outfit = (EDITOR_DIR / "SetupOutfitTool.cs").read_text(encoding="utf-8-sig")
    assert 'Undo.SetCurrentGroupName("VRCForge: Setup Outfit");' in setup_outfit
    assert "EditorSceneManager.MarkSceneDirty" in setup_outfit
    assert "Undo.RevertAllDownToGroup" not in setup_outfit

    asset_crud = (EDITOR_DIR / "Generic/UnityAssetPrefabCrud.cs").read_text(encoding="utf-8-sig")
    assert "includeLiveInspection" in asset_crud
    assert '"unity_live_memory"' in asset_crud


def test_execution_target_and_checkpoints_support_dirty_and_untitled_scenes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert is_untitled_scene_identity({"guid": "untitled:7", "assetPath": "", "absolutePath": ""}) is True
    assert is_untitled_scene_identity({"guid": "a" * 32, "assetPath": "Assets/Main.unity"}) is False

    left_scene = {"guid": "a" * 32, "assetPath": "Assets/Main.unity", "dirty": False, "revision": "1", "digest": "x" * 64}
    right_scene = {"guid": "a" * 32, "assetPath": "Assets/Main.unity", "dirty": True, "revision": "2", "digest": "y" * 64}
    assert scene_identity_matches(left_scene, right_scene) is True

    (tmp_path / "Assets").mkdir()
    scene_target = _untitled_target(tmp_path, scope="scene")
    validated = validate_execution_target(
        copy.deepcopy(scene_target),
        project_root=str(tmp_path),
        core_identity={
            "processId": 4321,
            "processStartTime": "123.000000",
            "instanceId": "core-mem-1",
            "sceneGuid": "untitled:7",
        },
        required_scope="scene",
    )
    assert validated["scene"]["untitled"] is True
    assert validated["scene"]["assetPath"] == ""
    assert validated["scene"]["absolutePath"] == ""

    descriptor_path = tmp_path / "Library" / "VRCForge" / "mcp-core.json"
    descriptor_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor_path.write_text(
        json.dumps(
            {
                "projectPath": str(tmp_path.resolve()),
                "projectId": project_identity(str(tmp_path.resolve())),
                "processId": 4321,
                "processStartTime": "123.000000",
                "instanceId": "core-mem-1",
            }
        ),
        encoding="utf-8",
    )
    untitled_target = copy.deepcopy(_untitled_target(tmp_path, scope="object"))
    assert is_untitled_scene_identity(untitled_target["scene"]) is True
    runtime_validated = validate_execution_target(
        untitled_target,
        project_root=str(tmp_path),
        required_scope="object",
    )
    assert runtime_validated["project"]["root"] == str(tmp_path.resolve())

    untitled_obj = _untitled_target(tmp_path, scope="object")
    monkeypatch.setattr(
        dashboard_server,
        "list_execution_targets_sync",
        lambda _query: {"ok": True, "targets": [copy.deepcopy(untitled_obj)]},
    )
    toggle_cp = dashboard_server.prepare_authoritative_unity_checkpoint_sync(
        tmp_path,
        {
            "_checkpointTargetTool": "vrcforge_toggle_scene_object",
            "executionTarget": copy.deepcopy(untitled_obj),
            "objectPath": "Avatar/Hat",
            "active": False,
        },
    )
    assert toggle_cp["ok"] is True, toggle_cp
    assert toggle_cp["archiveAssetPaths"] == []

    canvas_cp = dashboard_server.prepare_authoritative_unity_checkpoint_sync(
        tmp_path,
        {
            "_checkpointTargetTool": "vrcforge_add_component",
            "executionTarget": copy.deepcopy(untitled_obj),
            "gameObjectPath": "Avatar/Hat",
            "componentType": "UnityEngine.CanvasGroup",
        },
    )
    assert canvas_cp["ok"] is True, canvas_cp
    assert canvas_cp["archiveAssetPaths"] == []

    workflow_cp = prepare_scene_workflow_checkpoint(
        tmp_path,
        {
            "executionTarget": copy.deepcopy(untitled_obj),
            "gameObjectPath": "Avatar/Hat",
            "active": False,
        },
        checkpoint_target="vrcforge_set_gameobject_active",
        build_plan=build_scene_execution_plan,
        discover=lambda _query: {"ok": True, "targets": [copy.deepcopy(untitled_obj)]},
        prepare=lambda _root: {"ok": True, "checkpointId": "cp-untitled-wf"},
    )
    assert workflow_cp["ok"] is True, workflow_cp
    assert workflow_cp["archiveAssetPaths"] == []

    untitled_comp = _untitled_target(tmp_path, scope="component")
    prop_cp = prepare_component_property_checkpoint(
        tmp_path,
        {
            "executionTarget": copy.deepcopy(untitled_comp),
            "gameObjectPath": "Avatar/Hat",
            "componentType": "UnityEngine.SkinnedMeshRenderer",
            "componentIndex": 0,
            "propertyPath": "enabled",
            "value": False,
        },
        build_plan=build_scene_execution_plan,
        inspect_owner=lambda _req: {
            "ok": True,
            "checkpointScope": {
                "schema": "vrcforge.component_property_checkpoint.v1",
                "ownerKind": "scene",
                "scenePath": "",
                "sceneGuid": "untitled:7",
                "objectGlobalObjectId": "gid-object-1",
                "componentGlobalObjectId": "gid-comp-1",
                "componentType": "UnityEngine.SkinnedMeshRenderer",
                "componentIndex": 0,
                "propertyPath": "enabled",
                "archiveAssetPaths": [],
            },
        },
        prepare=lambda _root: {"ok": True, "checkpointId": "cp-untitled-prop"},
    )
    assert prop_cp["ok"] is True, prop_cp
    assert prop_cp["archiveAssetPaths"] == []

    blend_cp = prepare_blendshape_checkpoint(
        tmp_path,
        {
            "projectPath": str(tmp_path),
            "avatarPath": "Avatar",
            "executionTarget": copy.deepcopy(untitled_obj),
            "adjustments": [{"rendererPath": "Avatar/Hat", "blendshapeName": "Smile", "targetWeight": 50.0}],
        },
        build_plan=lambda _values: [(
            "vrc_apply_blendshapes",
            {
                "avatarPath": "Avatar",
                "adjustments": [{"rendererPath": "Avatar/Hat", "blendshapeName": "Smile", "targetWeight": 50.0}],
                "saveAssets": False,
            },
        )],
        resolve_reference=lambda ref, **_kw: ref,
        discover=lambda _query: {
            "ok": True,
            "targets": [copy.deepcopy(untitled_comp)],
            "totalCandidateCount": 1,
            "candidateSetHash": "cand-hash-1",
            "complete": True,
            "hasMore": False,
        },
        inspect_owner=lambda _req: {
            "ok": True,
            "checkpointScope": {
                "schema": "vrcforge.component_property_checkpoint.v1",
                "ownerKind": "scene",
                "scenePath": "",
                "sceneGuid": "untitled:7",
                "objectGlobalObjectId": "gid-object-1",
                "componentGlobalObjectId": "gid-comp-1",
                "componentType": "UnityEngine.SkinnedMeshRenderer",
                "componentIndex": 0,
                "propertyPath": "enabled",
                "archiveAssetPaths": [],
            },
        },
        prepare=lambda _root: {"ok": True, "checkpointId": "cp-untitled-blend"},
        required_scope="avatar",
    )
    assert blend_cp["ok"] is True, blend_cp
    assert blend_cp["archiveAssetPaths"] == []


def test_receipt_pipeline_accepts_verified_in_memory_writes_and_fails_closed_on_unverified(tmp_path: Path) -> None:
    domain_ok = _domain_write_receipt({
        "schema": "vrcforge.renderer_material_slot.v1",
        "ok": True,
        "preview": False,
        "changed": True,
        "saved": False,
        "sceneSaved": False,
        "inMemoryReadback": True,
        "readbackVerified": True,
        "persistedReadback": False,
        "mutationStarted": True,
        "applied": True,
        "committed": True,
        "scenePath": "",
        "sceneGuid": "untitled:7",
        "sceneHandle": 7,
    })
    assert domain_ok["ok"] is True
    assert domain_ok["verified"] is True
    assert domain_ok["persistenceState"] == "in_memory"
    assert domain_ok["sceneSaveNotice"] == NOTICE
    assert domain_ok["readback"]["inMemory"] is True

    domain_unverified = _domain_write_receipt({
        "schema": "vrcforge.domain.v1",
        "ok": True,
        "verified": True,
        "preview": False,
        "changed": True,
        "saved": False,
    })
    assert domain_unverified["ok"] is False

    auth_payload = {
        "schema": "vrcforge.component_feature_write.v1",
        "ok": True,
        "preview": False,
        "verified": True,
        "changed": True,
        "saved": False,
        "sceneSaved": False,
        "inMemoryReadback": True,
        "readbackVerified": True,
        "persistedReadback": False,
        "sceneSaveNotice": NOTICE,
    }
    auth_fields = validated_unity_write_receipt_fields(auth_payload)
    assert auth_fields["committed"] is True
    assert auth_fields["commitState"] == "committed"
    assert auth_fields["persistenceState"] == "in_memory"
    assert auth_fields["sceneSaveNotice"] == NOTICE
    assert validated_unity_write_receipt_fields({
        **auth_payload,
        "inMemoryReadback": False,
        "readbackVerified": False,
    }) == {}

    in_memory_raw = {
        "ok": True,
        "preview": False,
        "changed": True,
        "saved": False,
        "sceneSaved": False,
        "inMemoryReadback": True,
        "readbackVerified": True,
        "persistedReadback": False,
        "persistenceState": "in_memory",
        "sceneSaveNotice": NOTICE,
        "verified": True,
        "mutationStarted": True,
        "committed": True,
        "commitState": "committed",
        "readback": {"persisted": False, "inMemory": True, "verified": True},
    }
    verified_outcome = agent_task_loop.apply_declared_verification(
        "vrcforge_set_gameobject_active",
        in_memory_raw,
        normalize_agent_tool_result(in_memory_raw, fallback_summary="Set active in memory", write=True),
        verification_profile="persisted_scene_write",
    )
    assert verified_outcome["status"] == "done", verified_outcome
    assert verified_outcome["readback"] == in_memory_raw["readback"]

    unverified_raw = {
        "ok": True,
        "preview": False,
        "changed": True,
        "saved": False,
        "sceneSaved": False,
        "persistedReadback": False,
        "mutationStarted": True,
        "committed": True,
        "commitState": "committed",
    }
    rejected_outcome = agent_task_loop.apply_declared_verification(
        "vrcforge_set_gameobject_active",
        unverified_raw,
        normalize_agent_tool_result(unverified_raw, fallback_summary="Unverified write", write=True),
        verification_profile="persisted_scene_write",
    )
    assert rejected_outcome["status"] == "pending", rejected_outcome
    assert rejected_outcome["next"]["action"] == "follow_instruction"

    normalized = normalize_agent_tool_result(in_memory_raw, fallback_summary="Scene edit in memory", write=True)
    assert normalized["status"] == "done"
    assert normalized["readback"] == in_memory_raw["readback"]
    assert normalized["persistenceState"] == "in_memory"
    native_fields = native_success_receipt({"kind": "write", "result": in_memory_raw, "outcome": normalized})
    assert "readbackEvidence" in native_fields

    normalized_unverified = normalize_agent_tool_result(unverified_raw, fallback_summary="Unverified write", write=True)
    assert normalized_unverified["status"] == "pending"
    assert "readback" not in normalized_unverified

    accepted = agent_progress_evidence.accepted_receipt(
        "vrcforge_set_property",
        "write",
        "rcpt-1",
        {"gameObjectPath": "Avatar/Hat"},
        in_memory_raw,
        normalized,
        status="applied",
    )
    assert accepted is not None
    assert agent_progress_evidence.accepted_receipt(
        "vrcforge_set_property",
        "write",
        "rcpt-2",
        {"gameObjectPath": "Avatar/Hat"},
        unverified_raw,
        normalized_unverified,
        status="applied",
    ) is None

    ext_facts = canonical_result_facts([in_memory_raw], success=True, status="done", write=True)
    assert ext_facts["persistenceState"] == "in_memory"

    gateway = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    projected = gateway._external_mcp_write_result(
        "vrcforge_set_property",
        {
            "ok": True,
            "status": "applied",
            "result": in_memory_raw,
            "saved": False,
            "sceneSaved": False,
            "inMemoryReadback": True,
            "readbackVerified": True,
            "persistedReadback": False,
            "persistenceState": "in_memory",
            "sceneSaveNotice": NOTICE,
            "committed": True,
            "commitState": "committed",
            "mutationStarted": True,
            "mutationApplied": True,
        },
    )
    assert projected["status"] == "done"
    assert projected["outcome"]["readback"] == in_memory_raw["readback"]
    assert projected["persistenceState"] == "in_memory"
    assert projected["inMemoryReadback"] is True
    assert projected["readbackVerified"] is True
    assert projected["sceneSaved"] is False
    assert projected["persistedReadback"] is False
    assert projected["sceneSaveNotice"] == NOTICE


def test_validators_accept_hardlinks_dirty_untitled_and_in_memory_apply_receipts(tmp_path: Path) -> None:
    project = str(tmp_path.resolve())
    scene_path = "Assets/Main.unity"
    comp_type = "VRC.SDK3.Dynamics.Constraint.Components.VRCPositionConstraint"
    comp_id = compute_component_id(
        scene_guid="1" * 32,
        component_global_id="GlobalObjectId_V1-2-1-1-0",
        game_object_path="Avatar/Host",
        component_type=comp_type,
        component_index=0,
    )
    target_sources = [{"sourcePath": "Avatar/Src", "sourceObjectId": "GlobalObjectId_V1-2-2-1-0", "weight": 0.5, "weightBits": "3f000000"}]
    constraint_preview = {
        "schema": CONSTRAINT_RESULT_SCHEMA,
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "wouldChange": True,
        "projectPath": project,
        "scenePath": scene_path,
        "sceneGuid": "1" * 32,
        "sceneHandle": -7,
        "sceneFileDigestBefore": "2" * 64,
        "sceneFileDigestAfter": "2" * 64,
        "sceneFileIdentity": "3" * 64,
        "sceneFileLinkCount": 2,
        "sceneMetaDigestBefore": "4" * 64,
        "sceneMetaDigestAfter": "4" * 64,
        "sceneMetaIdentity": "5" * 64,
        "sceneMetaLinkCount": 2,
        "sceneDirtyBefore": True,
        "sceneDirtyAfter": True,
        "gameObjectPath": "Avatar/Host",
        "constraintKind": "position",
        "componentType": comp_type,
        "componentIndex": 0,
        "componentId": comp_id,
        "componentGlobalId": "GlobalObjectId_V1-2-1-1-0",
        "beforeSources": [],
        "targetSources": target_sources,
        "beforeSourcesDigest": compute_sources_digest([]),
        "targetSourcesDigest": compute_sources_digest(target_sources),
        "sourcesDigestSchema": SOURCES_DIGEST_SCHEMA,
    }
    constraint_canon, _ = bind_constraint_preview(
        {
            "projectPath": project,
            "toolName": CONSTRAINT_TOOL_NAME,
            "arguments": {
                "scenePath": scene_path,
                "gameObjectPath": "Avatar/Host",
                "constraintKind": "position",
                "componentIndex": 0,
                "sources": [{"sourcePath": "Avatar/Src", "weight": 0.5}],
            },
        },
        constraint_preview,
    )
    assert constraint_canon["arguments"]["saveScene"] is False

    before_tex = {
        "platform": "standalone", "platformName": "Standalone", "overridden": True,
        "maxTextureSize": 4096, "format": "automatic", "compression": "normal",
        "crunch": False, "quality": 50, "ignorePlatformSupport": False,
    }
    target_tex = {
        "platform": "standalone", "platformName": "Standalone", "overridden": True,
        "maxTextureSize": 2048, "format": "dxt5_crunched", "compression": "high",
        "crunch": True, "quality": 82, "ignorePlatformSupport": False,
    }
    tex_canon, _ = bind_texture_preview(
        {
            "projectPath": project,
            "toolName": TEXTURE_TOOL_NAME,
            "arguments": {
                "textureAssetPath": "Assets/Tex/Body.png",
                "platform": "standalone",
                "maxTextureSize": 2048,
                "format": "dxt5_crunched",
                "compression": "high",
                "crunch": True,
                "quality": 82,
            },
        },
        {
            "schema": TEXTURE_RESULT_SCHEMA,
            "ok": True,
            "preview": True,
            "verified": True,
            "changed": False,
            "wouldChange": True,
            "saved": False,
            "reimported": False,
            "projectPath": project,
            "textureAssetPath": "Assets/Tex/Body.png",
            "textureAssetGuid": "a" * 32,
            "sourceFileDigestBefore": "b" * 64,
            "sourceFileDigestAfter": "b" * 64,
            "sourceFileVersion": "1:1:1:1:2:3:4",
            "sourceFileLinkCount": 2,
            "metaFileDigestBefore": "c" * 64,
            "metaFileDigestAfter": "c" * 64,
            "metaFileVersion": "2:1:1:1:2:3:4",
            "metaFileLinkCount": 2,
            "importerType": "Default",
            "importerDirtyBefore": False,
            "importerDirtyAfter": False,
            "importerSettingsDigestSchema": "vrcforge.texture_import_settings_digest.v1",
            "importerSettingsDigestBefore": compute_settings_digest("Default", before_tex),
            "importerSettingsDigestAfter": compute_settings_digest("Default", before_tex),
            "targetSettingsDigest": compute_settings_digest("Default", target_tex),
            "beforeSettings": before_tex,
            "targetSettings": target_tex,
        },
    )
    assert tex_canon["arguments"]["saveAndReimport"] is True

    compat = {
        **EXPECTED_COMPATIBILITY,
        "apiAssemblyDigest": "1" * 64,
        "runtimeAssemblyDigest": "2" * 64,
    }
    feature_req = {
        "scenePath": scene_path,
        "gameObjectPath": "Avatar/FeatureHost",
        "featureKind": "toggle",
        "menuPath": "Wardrobe/Hat",
        "targetObjectPaths": ["Avatar/Hat"],
        "slider": False,
        "defaultOn": True,
        "saved": True,
        "globalParameter": "Wardrobe_Hat",
    }
    feature_target = {
        "present": True,
        "featureKind": "toggle",
        "menuPath": "Wardrobe/Hat",
        "slider": False,
        "defaultOn": True,
        "saved": True,
        "globalParameter": "Wardrobe_Hat",
        "targets": [{"objectPath": "Avatar/Hat", "objectId": "GlobalObjectId_V1-2-10-0-0"}],
    }
    feature_payload = {
        "schema": FEATURE_RESULT_SCHEMA,
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "projectPath": project,
        "compatibility": compat,
        "compatibilityDigestSchema": COMPATIBILITY_DIGEST_SCHEMA,
        "compatibilityDigest": compute_compatibility_digest(compat),
        "scene": {
            "path": scene_path,
            "guid": "1" * 32,
            "handle": -12,
            "fileDigestBefore": "2" * 64,
            "fileDigestAfter": "2" * 64,
            "fileIdentity": "3" * 64,
            "metaDigestBefore": "4" * 64,
            "metaDigestAfter": "4" * 64,
            "metaIdentity": "5" * 64,
            "dirtyBefore": True,
            "dirtyAfter": True,
        },
        "host": {
            "objectPath": "Avatar/FeatureHost",
            "objectId": "GlobalObjectId_V1-2-30-0-0",
            "componentType": "VF.Model.VRCFury",
            "componentIndex": 0,
            "componentIdentitySeed": "6" * 64,
            "existingFeatureCount": 0,
        },
        "wouldChange": True,
        "beforeFeatureDigest": compute_feature_digest({"present": False, "featureKind": "toggle"}),
        "targetFeatureDigest": compute_feature_digest(feature_target),
        "featureDigestSchema": FEATURE_DIGEST_SCHEMA,
        "before": {"present": False, "featureKind": "toggle"},
        "target": feature_target,
    }
    feature_payload["previewDigest"] = compute_feature_preview_digest(feature_payload)
    feature_canon, _ = bind_feature_preview(
        {"projectPath": project, "toolName": FEATURE_TOOL_NAME, "arguments": feature_req},
        feature_payload,
    )
    assert feature_canon["arguments"]["saveScene"] is False

    mat_args = {
        "rendererComponentId": "a" * 64,
        "slotIndex": 0,
        "newMaterialAssetPath": "Assets/New.mat",
        "expectedNewMaterialGuid": "f" * 32,
        "expectedNewMaterialLocalId": 2100001,
    }
    mat_apply_in_mem = {
        "schema": MATERIAL_RESULT_SCHEMA,
        "preview": False,
        "mutationStarted": True,
        "applied": True,
        "committed": True,
        "sceneSaved": False,
        "inMemoryReadback": True,
        "readbackVerified": True,
        "persistedReadback": False,
        "rendererComponentId": "a" * 64,
        "slotIndex": 0,
        "newMaterialAssetPath": "Assets/New.mat",
        "newMaterialAssetGuid": "f" * 32,
        "newMaterialAssetLocalId": 2100001,
    }
    assert validate_material_apply_result(mat_args, mat_apply_in_mem) == mat_apply_in_mem
    with pytest.raises(RendererMaterialSlotError):
        validate_material_apply_result(
            mat_args,
            {**mat_apply_in_mem, "inMemoryReadback": False, "readbackVerified": False},
        )


def test_point2_all_three_read_tools_prefer_unity_live_memory_when_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "UnityProject"
    scene_file = project / "Assets" / "Main.unity"
    scene_file.parent.mkdir(parents=True)
    # Deliberately stale/malformed YAML on disk to prove open-editor reads skip stale disk YAML.
    stale_disk_yaml = "--- !u!1 &1\nGameObject: [stale_broken_disk_yaml\n"
    scene_file.write_text(stale_disk_yaml, encoding="utf-8")

    live_payload = {
        "assetPath": "Assets/Main.unity",
        "guid": "1" * 32,
        "isOpenInEditor": True,
        "isOpenDirtyInEditor": True,
        "liveInspection": {
            "assetPath": "Assets/Main.unity",
            "source": "unity_live_memory",
            "isOpenInEditor": True,
            "sceneDirty": True,
            "gameObjectCount": 3,
            "componentCount": 5,
            "objectCount": 8,
            "rootNames": ["LiveAvatarRoot"],
            "findings": [],
            "status": "no_findings_in_checked_scope",
            "unityLoadVerified": True,
            "mutationStarted": False,
        },
    }

    # 1. vrcforge_inspect_unity_yaml (direct + registered gateway wrapper)
    open_yaml_result = inspect_unity_yaml(
        {"projectPath": str(project), "assetPath": "Assets/Main.unity"},
        str,
        live_inspector=lambda _root, _asset: live_payload,
    )
    assert open_yaml_result["ok"] is True
    assert open_yaml_result["source"] == "unity_live_memory"
    assert open_yaml_result["isOpenInEditor"] is True
    assert open_yaml_result["isOpenDirtyInEditor"] is True
    assert open_yaml_result["gameObjectCount"] == 3
    assert open_yaml_result["rootNames"] == ["LiveAvatarRoot"]

    reg_gw = AgentGateway(tmp_path / "gw1" / "config.json", tmp_path / "gw1" / "audit")
    register_yaml_inspection(reg_gw, lambda _p: str(project), live_inspector=lambda _r, _a: live_payload)
    reg_res = reg_gw._tools["vrcforge_inspect_unity_yaml"].handler(
        {"projectPath": str(project), "assetPath": "Assets/Main.unity"}
    )
    assert reg_res["source"] == "unity_live_memory"

    offline_yaml_result = inspect_unity_yaml(
        {"projectPath": str(project), "assetPath": "Assets/Main.unity"},
        str,
        live_inspector=lambda _root, _asset: None,
    )
    assert offline_yaml_result["ok"] is False  # fell back to broken disk YAML

    # 2. vrcforge_get_asset_info (includeText / textSearch)
    monkeypatch.setattr(dashboard_server, "load_dashboard_settings", lambda _req: SimpleNamespace(unity_mcp_timeout_seconds=10))
    seen_requests: list[tuple[str, dict]] = []

    def fake_invoke(_settings, tool, req):
        seen_requests.append((tool, dict(req)))
        return SimpleNamespace(payload={"ok": True, "assetPath": "Assets/Main.unity", "guid": "1" * 32, **live_payload})

    monkeypatch.setattr(dashboard_server, "invoke_unity_mcp", fake_invoke)
    info_live = dashboard_server.get_asset_info_sync(
        {
            "projectPath": str(project),
            "assetPath": "Assets/Main.unity",
            "includeText": True,
            "textSearch": {"literal": "LiveAvatarRoot"},
        }
    )
    assert seen_requests and seen_requests[0][1].get("includeLiveInspection") is True
    assert info_live["source"] == "unity_live_memory"
    assert info_live["status"] == info_live["text"]["status"] == "truncated"
    assert info_live["text"]["sourceComplete"] is False
    assert info_live["text"]["textSearch"]["searchComplete"] is False
    assert "vrcforge_get_property" in info_live["next"]["instruction"]
    assert info_live["text"]["source"] == "unity_live_memory"
    assert "LiveAvatarRoot" in info_live["text"]["text"]
    assert info_live["text"]["textSearch"]["matches"]

    monkeypatch.setattr(
        dashboard_server,
        "invoke_unity_mcp",
        lambda _s, _t, _r: SimpleNamespace(payload={"ok": True, "assetPath": "Assets/Main.unity", "guid": "1" * 32, "isOpenInEditor": False}),
    )
    info_disk = dashboard_server.get_asset_info_sync(
        {"projectPath": str(project), "assetPath": "Assets/Main.unity", "includeText": True}
    )
    assert info_disk.get("source") != "unity_live_memory"
    assert "stale_broken_disk_yaml" in info_disk["text"]["text"]

    # 3. vrcforge_read_text_file
    read_handler = dashboard_server.AGENT_GATEWAY._tools["vrcforge_read_text_file"].handler
    monkeypatch.setattr(dashboard_server, "_inspect_open_unity_asset_in_memory", lambda _root, _rel: live_payload)
    read_live = read_handler(
        {
            "projectPath": str(project),
            "path": str(scene_file),
            "_generalAllowedRoots": [str(project)],
        }
    )
    assert read_live["status"] == "truncated"
    assert read_live["truncated"] is True
    assert "vrcforge_get_gameobject" in read_live["next"]["instruction"]
    assert "上次保存" in info_disk["text"]["note"]
    assert read_live["source"] == "unity_live_memory"
    assert read_live["isOpenInEditor"] is True
    assert read_live["isOpenDirtyInEditor"] is True
    assert "LiveAvatarRoot" in read_live["text"]

    monkeypatch.setattr(dashboard_server, "_inspect_open_unity_asset_in_memory", lambda _root, _rel: None)
    read_disk = read_handler(
        {
            "projectPath": str(project),
            "path": str(scene_file),
            "_generalAllowedRoots": [str(project)],
        }
    )
    assert "上次保存" in read_disk["note"]
    assert read_disk.get("source") != "unity_live_memory"
    assert "stale_broken_disk_yaml" in read_disk["text"]
