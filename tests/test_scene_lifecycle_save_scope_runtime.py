"""Gateway save receipts. The corresponding disk and dirty-state checks run in Unity EditMode."""
import os
from pathlib import Path
import subprocess
import pytest

ROOT = Path(__file__).resolve().parents[1]


def _source(name):
    path = f"Assets/VRCForge/Editor/{name}.cs"
    before = os.environ.get("VRCFORGE_SCENE_SAVE_SCOPE_SOURCE_DIR")
    if before and (Path(before) / (name + ".cs")).exists():
        return (Path(before) / (name + ".cs")).read_text(encoding="utf-8-sig")
    revision = os.environ.get("VRCFORGE_SCENE_SAVE_SCOPE_GIT_REF")
    if revision:
        return subprocess.check_output(["git", "show", f"{revision}:{path}"], cwd=ROOT, text=True, encoding="utf-8")
    return (ROOT / path).read_text(encoding="utf-8-sig")


@pytest.mark.parametrize("kind,save_project_assets", [("new", True), ("save", False), ("save_as", False), ("save", True), ("save_clean", True), ("save_as", True)])
def test_explicit_save_preserves_unrelated_assets_unless_requested(tmp_path, kind, save_project_assets):
    from agent_tool_result_contract import normalize_agent_tool_result
    from dashboard_server import _scene_save_receipt

    source = "Assets/Original.unity"
    destination = "Assets/New.unity" if kind == "new" else "Assets/Copy.unity" if kind == "save_as" else source
    owned = {"path": "Assets/Owned.mat", "guid": "a" * 32, "bytes": 1986, "dirty": False}
    user = {"path": "Assets/User.mat", "guid": "b" * 32, "attribution": "未确认"}
    tool = "vrc_save_new_scene" if kind == "new" else "vrc_scene_save"
    args = {"scenePath": source if kind == "save_as" else destination, "saveProjectAssets": save_project_assets,
            "targetAssetGuids": [owned["guid"]]}
    data = {"changed": True, "mutationStarted": True, "commitState": "committed", "verified": True,
            "savedAssets": [owned], "remainingDirtyAssets": [user], "scenePath": args["scenePath"]}
    if kind == "new":
        data["sceneGuid"] = "c" * 32
    else:
        data["readback"] = {"path": destination, "guid": "c" * 32,
                            "scene": {"isDirty": False, "isLoaded": True}}
    params = {"toolName": tool, "arguments": args, "targetAssetReceipts": {owned["guid"]: ["owned-write"]}}
    receipt = _scene_save_receipt(params, data)
    observed = receipt["readback"]
    assert observed["scenePath"] == destination
    assert observed["sceneGuid"] == "c" * 32
    assert observed["savedAssets"] == [{**owned, "receiptIds": ["owned-write"]}]
    assert observed["remainingDirtyAssets"] == [user]
    assert normalize_agent_tool_result(receipt, write=True, fallback_summary="save")["status"] == "done"


def test_scene_save_uses_approved_assets_for_both_values_of_the_old_switch():
    source = _source("Stage1SceneTools")
    block = source[source.index("public static class SceneSaveTool"):source.index("public static class SceneTransitionTool")]
    assert 'public bool? saveProjectAssets { get; set; } = false;' in block
    assert 'var saveProjectAssets = parameters["saveProjectAssets"]?.Value<bool?>() ?? false;' in block
    assert 'if (saveProjectAssets)' not in block
    assert 'AssetDatabase.SaveAssets()' not in block
    assert 'saveScope = "scene_and_approved_assets"' in block
    clean = block.split('if (action == "save" && !scene.isDirty)', 1)[1]
    assert clean.lstrip().startswith("return NewSceneSaveAssets.Finish(parameters,")
    assert 'NewSceneSaveAssets.SaveScene(scene, action == "save_as" ? destination : scenePath)' in block


def test_save_as_reads_the_original_scene_and_verifies_the_saved_destination() -> None:
    source = _source("Stage1SceneTools")
    block = source[source.index("public static class SceneSaveTool"):source.index("public static class SceneTransitionTool")]
    assert 'SceneObjectCopyCore.ReadStableAssetEvidence(scenePath, "scene asset"' in block
    assert 'var targetScenePath = action == "save_as" ? destination : scenePath;' in block
    assert 'NewSceneSaveAssets.ReadSavedScene(targetScenePath, null, out var loaded, out var afterEvidence)' in block
    assert 'binding, loaded, afterEvidence' in block


def test_scene_save_public_schema_exposes_explicit_project_save_scope():
    import unity_write_input_schemas
    schemas = [v for v in vars(unity_write_input_schemas).values() if isinstance(v, dict) and "vrcforge_scene_save" in v]
    assert schemas
    prop = schemas[0]["vrcforge_scene_save"]["properties"]["saveProjectAssets"]
    assert prop["type"] == "boolean" and prop["default"] is False


@pytest.mark.parametrize("save_project_assets", [False, True])
def test_scene_save_scope_survives_preview_and_approval_binding(tmp_path, save_project_assets):
    from stage1_atomic_writes import SCENE_SAVE_TOOL, build_wrapper_arguments, build_preview_arguments, bind_authoritative_preview
    (tmp_path / "Assets").mkdir()
    request = {"projectPath": str(tmp_path), "action": "save", "scenePath": "Assets/Target.unity", "saveProjectAssets": save_project_assets}
    wrapper = build_wrapper_arguments(request, SCENE_SAVE_TOOL)
    preview = build_preview_arguments(wrapper["arguments"])
    assert preview["saveProjectAssets"] is save_project_assets
    assert preview["preview"] is True
    receipt = {"schema": "vrcforge.scene_save.v1", "operation": "scene_save_save", "ok": True,
               "preview": True, "verified": True, "mutationStarted": False, "commitState": "not_started",
               "projectPath": str(tmp_path), "applyBinding": {"expectedSceneGuid": "a" * 32},
               "effect": {"savesActiveScene": True, "saveScope": "scene_and_approved_assets"},
               "dirtyAssets": [{"path": "Assets/User.mat", "guid": "b" * 32}]}
    prepared, approval = bind_authoritative_preview(wrapper, receipt)
    assert prepared["arguments"]["saveProjectAssets"] is save_project_assets
    assert receipt["applyBinding"].items() <= prepared["arguments"].items()
    assert prepared["arguments"]["preview"] is False
    assert approval["effect"] == receipt["effect"]
    assert approval["dirtyAssets"] == receipt["dirtyAssets"]
