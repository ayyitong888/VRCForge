from __future__ import annotations

from test_unity_mcp_core_policy import _declared_core_commands

import re
from pathlib import Path

import unity_mcp_tool_contract as contract


ROOT = Path(__file__).resolve().parents[1]
INSPECTOR = (ROOT / "Assets" / "VRCForge" / "Editor" / "ExecutionTargetInspector.cs").read_text(encoding="utf-8-sig")
CORE_SERVER = (ROOT / "Assets" / "VRCForge" / "Editor" / "MCP" / "VRCForgeMcpCoreServer.cs").read_text(encoding="utf-8-sig")


def test_execution_target_tool_is_fixed_read_only_core_contract() -> None:
    core_contract = (
        ROOT / "Assets" / "VRCForge" / "Editor" / "MCP" / "VRCForgeMcpToolContract.cs"
    ).read_text(encoding="utf-8-sig")
    version = re.search(r'ToolContractVersion = "([^"]+)"', core_contract)
    assert version and contract.TOOL_CONTRACT_VERSION == version.group(1)
    names = set(_declared_core_commands())
    assert names == contract.EXPECTED_TOOL_NAMES | contract.SCAN_SCOPE_TOOL_NAMES
    assert len(names) == contract.EXPECTED_TOOL_COUNT + len(contract.SCAN_SCOPE_TOOL_NAMES)
    assert "vrc_get_execution_targets" in contract.EXPECTED_TOOL_NAMES
    assert "vrc_get_execution_targets" in contract.READ_ONLY_TOOL_NAMES
    assert {"vrc_get_execution_targets", "vrc_set_renderer_material_slot"} <= contract.PREVIOUS_CORE_TOOL_NAMES
    assert contract.EXPECTED_TOOL_NAMES - contract.PREVIOUS_CORE_TOOL_NAMES == contract.PREVIOUS_CORE_UPGRADE_MISSING_TOOLS
    assert _declared_core_commands()["vrc_get_execution_targets"] == ("VRCForge.Editor.ExecutionTargetInspector", "ReadOnly")


def test_inspector_emits_complete_identity_fields_and_never_mutates_scene() -> None:
    for field in (
        '"vrcforge.execution_target.v1"', '"projectId"', '"unityPid"',
        '"processStartTime"', '"coreInstanceId"', '"assetPath"',
        '"absolutePath"', '"guid"', '"revision"',
        '"globalObjectId"', '"exactHierarchyPath"', '"namespace"',
        '"resolutionCandidateCount"', '"ambiguous"',
        '"targets"',
    ):
        assert field in INSPECTOR
    assert "GlobalObjectId.GetGlobalObjectIdSlow" in INSPECTOR
    assert "GlobalObjectId.GlobalObjectIdentifierToObjectSlow" in INSPECTOR
    assert "Selection.activeGameObject" not in INSPECTOR
    assert "VRCForgeMcpCoreServer.CurrentInstanceId" in INSPECTOR
    assert "GetField(" not in INSPECTOR
    assert "File.GetLastWriteTimeUtc" in INSPECTOR
    assert "ComputeFileSha256" not in INSPECTOR
    assert "includeSceneDigest" not in INSPECTOR
    assert "ComputeProjectId" not in INSPECTOR
    assert "EditorSceneManager.SaveScene" not in INSPECTOR
    assert "SceneManager.MoveGameObjectToScene" not in INSPECTOR
    assert "AssetDatabase.SaveAssets" not in INSPECTOR
    assert "explicitly requested Avatar" in INSPECTOR
    assert "parameters.avatarGlobalObjectId" in INSPECTOR
    assert '"execution_target_avatar_unavailable"' in INSPECTOR
    assert "ResolveObject(parameters.objectGlobalObjectId, avatar) == null" in INSPECTOR


def test_component_scope_supports_bounded_avatar_discovery_with_exact_targets() -> None:
    assert 'public int? maxItems' in INSPECTOR
    assert 'public int? offset' in INSPECTOR
    assert 'DiscoverComponents(avatar, componentType, parameters.componentType)' in INSPECTOR
    assert '"totalCandidateCount"' in INSPECTOR
    assert '"hasMore"' in INSPECTOR
    assert '"complete"' in INSPECTOR
    assert 'DescribeGameObject(component.gameObject)' in INSPECTOR
    assert 'DescribeComponent(component)' in INSPECTOR
    assert 'execution_target_avatar_required' in INSPECTOR
    assert 'execution_target_paging_invalid' in INSPECTOR
    assert 'candidateSetHash' in INSPECTOR
    assert 'nextOffset' in INSPECTOR
    assert 'ComputeCandidateSetHash(allComponents)' in INSPECTOR
    assert 'ThenBy(component => GlobalObjectId.GetGlobalObjectIdSlow(component).ToString()' in INSPECTOR


def test_inspector_is_discoverable_by_the_existing_editor_registry_contract() -> None:
    declaration = re.search(
        r'\[VRCForgeCommand\([\s\S]{0,500}?toolId:\s*"vrc_get_execution_targets"[\s\S]{0,500}?\)\]\s*public static class ExecutionTargetInspector',
        INSPECTOR,
    )
    assert declaration
    assert 'Access = VRCForgeCommandAccess.ReadOnly' in declaration.group(0)
    assert "VRCForgeMcpToolContract.Snapshot(" in CORE_SERVER


def test_core_validator_and_context_lock_removed_from_core_server() -> None:
    assert "ValidateExecutionTargetContext" not in CORE_SERVER
    assert "ValidateExecutionTargetScene" not in CORE_SERVER
