"""Regression checks for repeated Core evidence reads in one call."""
from pathlib import Path

from test_curve_fx_authoring_runtime_contract import method


def _source(path: str) -> str:
    return Path(path).read_text(encoding="utf-8-sig")


def test_single_material_slot_apply_uses_the_resolved_scene_evidence():
    source = _source("Assets/VRCForge/Editor/RendererMaterialSlotTool.cs")
    handle = method(source, "public static object HandleCommand")
    before_mutation = handle[:handle.index("Undo.IncrementCurrentGroup();")]
    assert "var current = SceneObjectCopyCore.ResolveSavedScene" not in before_mutation


def test_batch_apply_builds_the_current_plan_once_before_mutation():
    source = _source("Assets/VRCForge/Editor/Generic/UnityRendererMaterialSlotsBatch.cs")
    handle = method(source, "internal static object HandleCommand")
    before_mutation = handle[:handle.index("Undo.IncrementCurrentGroup();")]
    assert handle.count("Build(rows, approvedScene)") == 1
    assert 'var current = (JArray)plan.Evidence["assignments"];' in before_mutation
    for field in ("rendererComponentId", "slotIndex", "beforeMaterial", "newMaterial"):
        assert f'bound["{field}"]' in before_mutation
        assert f'row["{field}"]' in before_mutation
    assert "return VRCForgeToolResult.TargetChanged(" in before_mutation


def test_component_feature_preview_reuses_the_verified_snapshot():
    source = _source("Assets/VRCForge/Editor/ComponentFeatureWriterTool.cs")
    handle = method(source, "public static object HandleCommand")
    assert "snapshot.ToPayload(snapshot.Scene)" in handle
    assert "snapshot.ToPayload(ComponentFeatureWriteCore.ResolveSavedScene" not in handle


def test_execution_target_digest_and_context_lock_removed_from_core_server():
    source = _source("Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs")
    assert "ValidateExecutionTargetContext" not in source
    assert 'RequiredBoundedString(context, "executionTargetDigest"' not in source


def test_descriptor_reuses_project_id_calculated_for_current_root():
    source = _source("Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs")
    descriptor = method(source, "private static void WriteDescriptor(")
    assert descriptor.count("ComputeProjectId(root)") == 1
    assert '["projectId"] = descriptorProjectId' in descriptor
