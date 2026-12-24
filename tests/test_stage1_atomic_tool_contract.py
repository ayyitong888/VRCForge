from __future__ import annotations

from backend.unity import write_contract
import external_mcp_tool_blocks
from pathlib import Path

from backend.host import composition
import unity_mcp_tool_contract
from stage1_atomic_writes import (
    SCENE_SAVE_TOOL,
    SCENE_TRANSITION_TOOL,
    TEXTURE_PATCH_TOOL,
    USER_ADJUSTMENT_HANDOFF_TOOL,
    bind_authoritative_preview,
    build_wrapper_arguments,
)


ROOT = Path(__file__).resolve().parents[1]


STAGE1_PUBLIC_TOOLS = {
    "vrcforge_scene_save": "avatar",
    "vrcforge_scene_transition": "project",
    "vrcforge_texture_patch": "materials",
    "vrcforge_user_adjustment_handoff": "avatar",
}

STAGE1_CORE_TOOLS = {
    "vrc_scene_save": "VRCForge.Editor.SceneSaveTool",
    "vrc_scene_transition": "VRCForge.Editor.SceneTransitionTool",
    "vrc_texture_patch": "VRCForge.Editor.TexturePatchTool",
    "vrc_user_adjustment_handoff": "VRCForge.Editor.UserAdjustmentHandoffTool",
}


def test_stage1_tools_are_registered_once_in_the_existing_lazy_tree() -> None:
    for name, block in STAGE1_PUBLIC_TOOLS.items():
        assert name in external_mcp_tool_blocks.EXTERNAL_MCP_WRITE_TOOL_BLOCKS[block]
        assert name in write_contract.VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS
        assert name in composition.AGENT_GATEWAY._write_handlers

    assert "vrcforge_save_current_scene" not in composition.AGENT_GATEWAY._write_handlers
    assert composition.AGENT_GATEWAY.external_catalog.resolve_external_mcp_tool_name(
        "vrcforge_save_current_scene"
    ) == "vrcforge_scene_save"


def test_stage1_core_contract_contains_real_handlers() -> None:
    assert STAGE1_CORE_TOOLS.keys() <= unity_mcp_tool_contract.EXPECTED_TOOL_NAMES
    from test_unity_mcp_core_policy import _declared_core_commands

    declarations = _declared_core_commands()
    for tool_name, type_name in STAGE1_CORE_TOOLS.items():
        assert declarations[tool_name] == (type_name, "RequiresApproval")

    for relative in (
        "Assets/VRCForge/Editor/Stage1SceneTools.cs",
        "Assets/VRCForge/Editor/TexturePatchTool.cs",
        "Assets/VRCForge/Editor/UserAdjustmentHandoffTool.cs",
    ):
        assert (ROOT / relative).is_file()


def test_stage1_descriptors_tell_an_agent_when_to_use_and_when_not_to_use() -> None:
    for name in STAGE1_PUBLIC_TOOLS:
        descriptor = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
            name,
            write=True,
            exposure_layer="execution",
        )
        assert descriptor["name"] == name
        assert descriptor["canonicalName"].startswith("vrcforge.")
        assert descriptor["whenToUse"]
        assert descriptor["whenNotToUse"]
        assert descriptor["negativeExamples"]
        assert descriptor["permission"] == "RequiresApproval"
        assert descriptor["freshReadback"]["required"] is True
        assert descriptor["inputSchema"]["additionalProperties"] is False
        assert "projectPath" in descriptor["inputSchema"]["properties"]
        assert "executionTarget" not in descriptor["inputSchema"].get("required", [])

    canonical = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
        "vrcforge_scene_save",
        write=True,
    )
    assert canonical["legacyAliases"] == ["vrcforge_save_current_scene"]


def test_stage1_internal_and_external_agents_share_one_descriptor_source() -> None:
    internal = composition.create_runtime_planner_catalog().read(
        "execution",
        project_context_active=True,
    )
    internal_by_runtime = {tool.runtime_name: tool for tool in internal.routable_tools}
    external = {
        tool["name"]: tool
        for tool in composition.AGENT_GATEWAY.build_external_mcp_tools(
            "execution",
            tool_blocks=set(external_mcp_tool_blocks.EXTERNAL_MCP_TOOL_BLOCKS),
        )
    }
    for name in STAGE1_PUBLIC_TOOLS:
        assert name in internal_by_runtime
        assert name in external
        assert internal_by_runtime[name].description == external[name]["description"]
        internal_schema = dict(internal_by_runtime[name].input_schema)
        external_schema = external[name]["inputSchema"]
        assert [field for field in internal_schema["required"] if field != "projectPath"] == external_schema["required"]
        assert internal_schema["additionalProperties"] == external_schema["additionalProperties"]
        from backend.external.catalog import CONTEXT_PROPERTY
        assert set(internal_schema["properties"]) | {"contextId"} == set(external_schema["properties"])
        assert external_schema["properties"]["contextId"] == CONTEXT_PROPERTY
        for property_name, internal_property in internal_schema["properties"].items():
            assert internal_property["type"] == external_schema["properties"][property_name]["type"]


def test_stage1_identity_scope_matches_each_tools_real_target() -> None:
    expected = {
        "vrcforge_scene_save": "scene",
        "vrcforge_scene_transition": "scene",
        "vrcforge_texture_patch": "project",
        "vrcforge_user_adjustment_handoff": "object",
    }
    for name, scope in expected.items():
        descriptor = composition.AGENT_GATEWAY.external_catalog.shared_agent_tool_descriptor(
            name,
            write=True,
        )
        assert descriptor["requiredIdentity"]["scope"] == scope


def test_stage1_write_tools_are_hidden_from_planning_exposure() -> None:
    planning = composition.AGENT_GATEWAY.build_external_mcp_tools(
        exposure_layer="planning",
        tool_blocks=set(external_mcp_tool_blocks.EXTERNAL_MCP_TOOL_BLOCKS),
    )
    names = {tool["name"] for tool in planning}
    assert names.isdisjoint(STAGE1_PUBLIC_TOOLS)
    assert "vrcforge_save_current_scene" not in names


def test_stage1_preview_receipt_binds_only_expected_fields(tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    for tool_name, schema in (
        (SCENE_SAVE_TOOL, "vrcforge.scene_save.v1"),
        (SCENE_TRANSITION_TOOL, "vrcforge.scene_transition.v1"),
        (TEXTURE_PATCH_TOOL, "vrcforge.texture_patch.v1"),
        (USER_ADJUSTMENT_HANDOFF_TOOL, "vrcforge.user_adjustment_handoff.v1"),
    ):
        wrapper = build_wrapper_arguments(
            {"projectPath": str(tmp_path), "action": "fixture"},
            tool_name,
        )
        prepared, approval = bind_authoritative_preview(
            wrapper,
            {
                "schema": schema,
                "operation": "fixture",
                "ok": True,
                "preview": True,
                "verified": True,
                "mutationStarted": False,
                "commitState": "not_started",
                "projectPath": str(tmp_path),
                "previewDigest": "a" * 64,
                "applyBinding": {"expectedFixtureIdentity": "exact"},
                "target": {"handle": "exact"},
                "effect": "fixture",
            },
        )
        assert prepared["arguments"]["expectedFixtureIdentity"] == "exact"
        assert prepared["arguments"]["preview"] is False
        assert approval["requiresExplicitUserApproval"] is True


def test_loaded_scene_transition_scopes_evidence_to_editor_state() -> None:
    scene = (ROOT / "Assets/VRCForge/Editor/Stage1SceneTools.cs").read_text(encoding="utf-8-sig")
    transition = scene.split("public static class SceneTransitionTool", 1)[1]
    assert 'var loadedSceneOnly = action == "set_active" || action == "unload";' in transition
    assert 'if (action != "new_saved" && !loadedSceneOnly)\n                    targetEvidence' in transition
    assert 'if (!loadedSceneOnly)\n                    AssetDatabase.Refresh' in transition
    assert 'var readbackEvidence = loadedSceneOnly\n                    ? null' in transition
    assert 'SceneManager.GetActiveScene().handle != readbackScene.handle' in transition


def test_stage1_core_sources_keep_preview_nonmutating_and_identity_fail_closed() -> None:
    core_server = (
        ROOT / "Assets/VRCForge/Editor/MCP/VRCForgeMcpCoreServer.cs"
    ).read_text(encoding="utf-8-sig")
    scene = (ROOT / "Assets/VRCForge/Editor/Stage1SceneTools.cs").read_text(encoding="utf-8-sig")
    texture = (ROOT / "Assets/VRCForge/Editor/TexturePatchTool.cs").read_text(encoding="utf-8-sig")
    handoff = (ROOT / "Assets/VRCForge/Editor/UserAdjustmentHandoffTool.cs").read_text(encoding="utf-8-sig")

    assert scene.index('if (preview)') < scene.index('NewSceneSaveAssets.SaveScene(scene')
    assert "The transition would drop dirty scene changes" in scene
    assert "overwrite is unsupported" in scene

    assert texture.index("if (preview)") < texture.index("FileMode.CreateNew")
    assert "previewSourceGuid" in texture and "previewMaskGuid" in texture
    assert "outsideAndProtectedPixelsUnchanged = true" in texture
    assert "alphaUnchanged = true" in texture
    assert "inpaint" not in texture.casefold()

    assert handoff.index("if (p.preview ?? false)") < handoff.index("new GameObject(proxyName)")
    assert "Undo.SetTransformParent(target, proxy.transform, true," in handoff
    assert "Undo.RevertAllDownToGroup(undoGroup)" in handoff
    assert "GlobalObjectIdentifierToObjectSlow" in handoff
    assert "was deleted, replaced, or recreated." in handoff
    assert "hierarchy path" not in handoff.casefold() or "never resolve by hierarchy path" in handoff.casefold()

    from unity_core_test_source import tool_metadata
    previews = tool_metadata("PreviewMode", "VRCForgePreviewMode")
    assert all(previews.get(tool_name) == "Explicit" for tool_name in STAGE1_CORE_TOOLS)
    assert "BindTransportExecutionTarget" not in core_server
    assert "ValidateExecutionTargetContext" not in core_server
    assert "ValidateManagedWriteExecutionContext" in core_server
    assert "ReadUnityMetaGuid" not in core_server
    assert "AssetDatabase.AssetPathToGUID(assetPath)" not in core_server
