from __future__ import annotations

import unity_read_input_schemas
import unity_tool_schema_projection
import unity_write_input_schemas
import json
from pathlib import Path

import pytest

import authoritative_unity_writes
from backend.host import composition
from scene_asset_duplicate import (
    APPROVAL_SCHEMA,
    OPERATION,
    RESULT_SCHEMA,
    TOOL_NAME,
    SceneAssetDuplicateError,
    bind_authoritative_preview,
    build_preview_arguments,
    build_wrapper_arguments,
    validate_apply_result,
)
from test_unity_mcp_core_policy import _declared_core_commands
from unity_mcp_tool_contract import EXPECTED_TOOL_COUNT, EXPECTED_TOOL_NAMES


def preview_payload(*, open_copy: bool = True) -> dict:
    payload = {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "operation": OPERATION,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "mutationStarted": False,
        "commitState": "not_started",
        "checkpointRestoreRequired": False,
        "manualRecoveryRequired": False,
        "projectPath": "D:/DisposableUnityProject",
        "source": {
            "assetPath": "Assets/2.unity",
            "guid": "1" * 32,
            "mainAssetType": "UnityEditor.SceneAsset",
            "loaded": True,
        },
        "target": {
            "assetPath": "Assets/3.unity",
            "parentPath": "Assets",
            "assetExists": False,
            "metaExists": False,
            "createNew": True,
            "openAsOnlyActiveScene": open_copy,
            "willBecomeOnlyActiveScene": open_copy,
        },
        "cleanupRequired": False,
    }
    return payload


def wrapper(*, open_copy: bool = True) -> dict:
    return build_wrapper_arguments(
        {
            "projectPath": "D:/DisposableUnityProject",
            "sourceScenePath": "Assets/2.unity",
            "destinationScenePath": "Assets/3.unity",
            "openAsOnlyActiveScene": open_copy,
        }
    )


def test_preview_accepts_windows_project_alias_and_rejects_other_project(tmp_path: Path) -> None:
    project = tmp_path / "Milltina"
    request = {**wrapper(), "projectPath": str(project)}
    preview = preview_payload()
    preview["projectPath"] = project.as_posix().upper()
    canonical, _ = bind_authoritative_preview(request, preview)
    assert canonical["arguments"]["expectedProjectPath"] == str(project)
    preview["projectPath"] = str(project.with_name("Other"))
    with pytest.raises(SceneAssetDuplicateError, match="different Unity project"):
        bind_authoritative_preview(request, preview)


def apply_payload(canonical: dict) -> dict:
    args = canonical["arguments"]
    open_copy = args["openAsOnlyActiveScene"]
    return {
        "schema": RESULT_SCHEMA,
        "ok": True,
        "operation": OPERATION,
        "preview": False,
        "verified": True,
        "changed": True,
        "saved": True,
        "mutationCount": 2 if open_copy else 1,
        "mutationStarted": True,
        "commitState": "committed",
        "checkpointRestoreRequired": False,
        "manualRecoveryRequired": False,
        "source": {
            "assetPath": args["sourceScenePath"],
            "guid": args["expectedSourceGuid"],
            "mainAssetType": "UnityEditor.SceneAsset",
            "loaded": True,
        },
        "target": {
            "assetPath": args["destinationScenePath"],
            "guid": "8" * 32,
            "mainAssetType": "UnityEditor.SceneAsset",
            "bytesIdenticalToSource": True,
            "createNew": True,
            "readbackVerified": True,
            "openAsOnlyActiveScene": open_copy,
            "opened": open_copy,
            "active": open_copy,
        },
        "cleanupRequired": False,
    }


def test_preview_forces_create_new_and_discards_caller_preconditions() -> None:
    assert build_preview_arguments(
        {
            "sourceScenePath": "Assets/2.unity",
            "destinationScenePath": "Assets/3.unity",
            "openAsOnlyActiveScene": True,
            "overwrite": True,
            "expectedSourceGuid": "f" * 32,
            "secret": "must-not-cross",
        }
    ) == {
        "sourceScenePath": "Assets/2.unity",
        "destinationScenePath": "Assets/3.unity",
        "openAsOnlyActiveScene": True,
        "preview": True,
        "overwrite": False,
    }


@pytest.mark.parametrize("open_copy", [False, True])
def test_preview_binds_source_destination_setup_and_open_behavior(open_copy: bool) -> None:
    payload = preview_payload(open_copy=open_copy)
    request = wrapper(open_copy=open_copy)
    canonical, approval = bind_authoritative_preview(
        request,
        payload,
    )
    args = canonical["arguments"]

    assert canonical["toolName"] == TOOL_NAME
    assert args["preview"] is False
    assert args["overwrite"] is False
    assert args["expectedDestinationAbsent"] is True
    assert args["expectedDestinationParentPath"] == "Assets"
    assert args["expectedOpenAsOnlyActiveScene"] is open_copy
    assert args["expectedSourceGuid"] == approval["source"]["guid"] == payload["source"]["guid"]
    assert approval["schema"] == APPROVAL_SCHEMA
    assert approval["mutationCount"] == (2 if open_copy else 1)
    assert approval["createNew"] is True
    assert approval["overwrite"] is False


@pytest.mark.parametrize(
    ("source", "destination"),
    [
        ("Assets/2.prefab", "Assets/3.unity"),
        ("Assets/2.unity", "Assets/3.prefab"),
        ("Assets/2.unity", "Assets/2.unity"),
        ("Packages/2.unity", "Assets/3.unity"),
        ("Assets/../2.unity", "Assets/3.unity"),
    ],
)
def test_unsafe_scene_paths_fail_closed(source: str, destination: str) -> None:
    request = wrapper()
    request["arguments"]["sourceScenePath"] = source
    request["arguments"]["destinationScenePath"] = destination

    with pytest.raises(SceneAssetDuplicateError):
        bind_authoritative_preview(request, preview_payload())


def test_preview_from_another_project_fails_closed() -> None:
    payload = preview_payload()
    payload["projectPath"] = "D:/OtherUnityProject"

    with pytest.raises(SceneAssetDuplicateError):
        bind_authoritative_preview(wrapper(), payload)


@pytest.mark.parametrize("open_copy", [False, True])
def test_apply_receipt_requires_independent_guid_bytes_and_open_readback(open_copy: bool) -> None:
    canonical, _approval = bind_authoritative_preview(
        wrapper(open_copy=open_copy),
        preview_payload(open_copy=open_copy),
    )
    result = apply_payload(canonical)

    assert validate_apply_result(canonical["arguments"], result) == result


@pytest.mark.parametrize("mutation", ["same_guid", "changed_bytes", "not_opened", "source_mismatch"])
def test_invalid_apply_receipts_fail_closed(mutation: str) -> None:
    canonical, _approval = bind_authoritative_preview(wrapper(), preview_payload())
    result = apply_payload(canonical)
    if mutation == "same_guid":
        result["target"]["guid"] = result["source"]["guid"]
    elif mutation == "changed_bytes":
        result["target"]["bytesIdenticalToSource"] = False
    elif mutation == "not_opened":
        result["target"]["opened"] = False
    else:
        result["source"]["guid"] = "c" * 32

    with pytest.raises(SceneAssetDuplicateError):
        validate_apply_result(canonical["arguments"], result)


def test_core_uses_asset_database_single_open_exact_readback_and_owned_rollback() -> None:
    root = Path(__file__).resolve().parents[1]
    source = (root / "Assets/VRCForge/Editor/SceneAssetDuplicateTool.cs").read_text(
        encoding="utf-8"
    )

    assert 'toolId: "vrc_duplicate_scene_asset"' in source
    assert "when-to-use:" in source and "when-NOT-to-use:" in source
    assert "AssetDatabase.CopyAsset" in source
    assert "EditorSceneManager.OpenScene" in source
    assert "OpenSceneMode.Single" in source
    assert "EditorSceneManager.RestoreSceneManagerSetup" in source
    assert "SceneObjectCopyCore.ReadStableAssetEvidence" in source
    assert "createdEvidence.File.Digest != snapshot.SourceEvidence.File.Digest" in source
    assert "SceneObjectCopyCore.DeleteOwnedAsset" in source
    assert source.index("EditorSceneManager.RestoreSceneManagerSetup") < source.index(
        "SceneObjectCopyCore.DeleteOwnedAsset"
    )
    assert "File.Copy" not in source
    assert "File.Move" not in source
    assert "AssetDatabase.MoveAsset" not in source
    assert "overwrite is unsupported" in source


def test_core_contract_gateway_and_package_manifest_register_scene_duplicate() -> None:
    root = Path(__file__).resolve().parents[1]
    from unity_core_test_source import tool_metadata
    # Schema definitions have leaf owners; verify the actual Gateway exports.
    gateway = json.dumps({
        "read": unity_read_input_schemas.UNITY_READ_TOOL_INPUT_SCHEMAS,
        "write": unity_write_input_schemas.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS,
    })
    manifest = (root / "packaging/unitypackage_guid_manifest.json").read_text(
        encoding="utf-8"
    )

    internal_reads = {"vrc_capture_scan_scope", "vrc_validate_scan_scope"}
    assert internal_reads.isdisjoint(EXPECTED_TOOL_NAMES)
    commands = _declared_core_commands()
    assert internal_reads <= commands.keys()
    assert len(commands) == EXPECTED_TOOL_COUNT + len(internal_reads)
    assert commands["vrc_duplicate_scene_asset"] == ("VRCForge.Editor.SceneAssetDuplicateTool", "RequiresApproval")
    assert tool_metadata("PreviewMode", "VRCForgePreviewMode")["vrc_duplicate_scene_asset"] == "Explicit"
    assert "vrcforge_preview_scene_asset_duplicate" in composition.AGENT_GATEWAY._tools
    assert "vrcforge_duplicate_scene_asset" in composition.AGENT_GATEWAY._write_handlers
    assert '"vrcforge_preview_scene_asset_duplicate"' in gateway
    assert '"vrcforge_duplicate_scene_asset"' in gateway
    assert '"Assets/VRCForge/Editor/SceneAssetDuplicateTool.cs"' in manifest


def test_external_handler_binds_exact_core_execution_plan() -> None:
    handler = composition.AGENT_GATEWAY._write_handlers[  # noqa: SLF001
        "vrcforge_duplicate_scene_asset"
    ]
    canonical, _approval = bind_authoritative_preview(wrapper(), preview_payload())

    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is not None
    assert handler.approved_execution_plan_builder(canonical) == [
        (TOOL_NAME, canonical["arguments"]),
    ]


def test_authoritative_write_registry_replaces_caller_binding_with_live_preview(
    tmp_path: Path,
) -> None:
    project = tmp_path / "Project"
    (project / "Assets").mkdir(parents=True)
    request = wrapper()
    request["projectPath"] = str(project)
    observed: list[tuple[str, dict]] = []
    payload = preview_payload()
    payload["projectPath"] = str(project.resolve())

    canonical, approval = authoritative_unity_writes.prepare_authoritative_unity_write(
        request,
        {"spoofed": True},
        lambda tool_name, arguments: (
            observed.append((tool_name, arguments.copy())) or payload
        ),
    )

    assert TOOL_NAME in authoritative_unity_writes.AUTHORITATIVE_UNITY_WRITE_TOOLS
    assert observed == [
        (
            TOOL_NAME,
            {
                "sourceScenePath": "Assets/2.unity",
                "destinationScenePath": "Assets/3.unity",
                "openAsOnlyActiveScene": True,
                "preview": True,
                "overwrite": False,
                "expectedProjectPath": str(project.resolve()),
            },
        )
    ]
    assert canonical["arguments"]["expectedProjectPath"] == str(project.resolve())
    assert canonical["arguments"]["expectedDestinationAbsent"] is True
    assert approval["schema"] == APPROVAL_SCHEMA


def test_preview_and_write_share_one_closed_public_input_schema() -> None:
    write_schema = unity_write_input_schemas.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[
        "vrcforge_duplicate_scene_asset"
    ]

    assert write_schema["additionalProperties"] is False
    assert write_schema["required"] == [
        "projectPath",
        "sourceScenePath",
        "destinationScenePath",
    ]
    preview_schema = unity_tool_schema_projection.canonical_unity_read_tool_input_schema(
        "vrcforge_preview_scene_asset_duplicate"
    )
    assert preview_schema["additionalProperties"] is False
    assert preview_schema["required"] == [
        "projectPath",
        "sourceScenePath",
        "destinationScenePath",
    ]
    assert "executionTarget" not in preview_schema["properties"]
    canonical_write_schema = unity_tool_schema_projection.canonical_unity_write_tool_input_schema(
        "vrcforge_duplicate_scene_asset"
    )
    write_properties = dict(canonical_write_schema["properties"])
    assert write_properties.pop("checkpointChoice")["required"] == ["mode", "quote"]
    assert {**canonical_write_schema, "properties": write_properties} == preview_schema
    assert canonical_write_schema["additionalProperties"] is False
    assert "executionTarget" not in canonical_write_schema["properties"]

def test_copy_rollback_needs_witness_of_created_file(tmp_path):
    from test_constraint_conversion_scope_runtime import run
    from test_curve_fx_authoring_runtime_contract import method
    import os
    import subprocess

    root = Path(__file__).resolve().parents[1]
    asset_path = "Assets/VRCForge/Editor/SceneAssetDuplicateTool.cs"
    ref = os.environ.get("VRCFORGE_SCENE_DUPLICATE_GIT_REF")
    source = (
        subprocess.check_output(["git", "show", f"{ref}:{asset_path}"], cwd=root, text=True, encoding="utf-8")
        if ref else (root / asset_path).read_text(encoding="utf-8")
    )
    rollback = method(source, "private static bool Rollback(")
    run(tmp_path, r'''
using System;
class StableAssetEvidence {}
class SceneSetup {}
class EditorSceneManager {
    public static SceneSetup[] GetSceneManagerSetup() => new SceneSetup[0];
    public static void RestoreSceneManagerSetup(SceneSetup[] setup) {}
}
class SceneObjectCopyCore {
    public static int Deletes;
    public static bool AssetOrMetaExists(string path) => true;
    public static bool DeleteOwnedAsset(string path, StableAssetEvidence evidence) {
        Deletes++; return evidence != null;
    }
}
class Probe {
    class SceneDuplicateSnapshot {
        public string DestinationPath = "Assets/Copy.unity";
        public string SceneSetupDigest = "";
        public SceneSetup[] OriginalSceneSetup = {};
    }
    static string ComputeSceneSetupDigest(SceneSetup[] setup) => "";
    static bool SceneSetupsMatch(SceneSetup[] before, SceneSetup[] after) => true;
    static StableAssetEvidence ReadCreatedEvidenceWithRetry(string path) => new StableAssetEvidence();
    static void VerifyCreatedScene(SceneDuplicateSnapshot snapshot, StableAssetEvidence evidence) {}
    ROLLBACK
    static void Main() {
        if (Rollback(new SceneDuplicateSnapshot(), null, false) || SceneObjectCopyCore.Deletes != 0)
            throw new Exception("Foreign late destination was treated as the owned copy");
        if (!Rollback(new SceneDuplicateSnapshot(), new StableAssetEvidence(), false) || SceneObjectCopyCore.Deletes != 1)
            throw new Exception("Witnessed destination was not cleaned up");
    }
}
'''.replace("ROLLBACK", rollback))


def test_old_app_gets_upgrade_before_scene_copy_authorization(tmp_path):
    from test_component_property_checkpoint_runtime import run
    from test_curve_fx_authoring_runtime_contract import method

    source = (Path(__file__).resolve().parents[1] / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs").read_text(encoding="utf-8")
    # Exercise the actual pre-authorization dispatch and error envelope, stopping at the authorization boundary.
    dispatch = method(source, "private static JObject InvokeTool(")
    dispatch = dispatch[:dispatch.index("var executionContext =")] + "return null; }"
    run(tmp_path, r'''
using System;
using System.Collections.Generic;
using System.Net.Sockets;
using Newtonsoft.Json.Linq;
class Probe {
    class VRCForgeMcpProtocolException : Exception {}
    class VRCForgeMcpConnectionSession {}
    class VRCForgeToolDescriptor {}
    class SceneAssetDuplicateTool { public const string ToolName = "vrc_duplicate_scene_asset"; }
    enum InvocationLane { DirectRead }
    static VRCForgeToolDescriptor FindTool(string name) => new VRCForgeToolDescriptor();
    static bool IsRegisteredRead(VRCForgeToolDescriptor descriptor, JObject args) => false;
    static JObject QueueInvocation(params object[] args) => throw new Exception("Unexpected dispatch");
    DISPATCH
    TOOL_ERROR
    static void Main() {
        var meta = new JObject();
        var request = new JObject { ["name"] = SceneAssetDuplicateTool.ToolName, ["_meta"] = meta };
        foreach (var version in new[] { null, "203", "204" }) {
            if (version != null) meta["io.vrcforge/toolContractVersion"] = version;
            var result = InvokeTool(request, null, null, true);
            if (version == "204") {
                if (result != null) throw new Exception("Paired App rejected");
                continue;
            }
            var error = result["structuredContent"];
            if ((string)error["code"] != "unity_app_upgrade_required" || !error["error"].ToString().Contains("破坏性升级")
                || (bool)error["toolRoutingStarted"] || (bool)error["mutationStarted"])
                throw new Exception("Old App was not told to upgrade before routing");
        }
    }
}
'''.replace("DISPATCH", dispatch).replace("TOOL_ERROR", method(source, "private static JObject ToolError(")))
