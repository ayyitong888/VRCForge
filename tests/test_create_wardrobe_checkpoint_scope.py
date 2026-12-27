from backend.approval.snapshot_store import SnapshotArchive
from unity_execution_plans_scene import build_ensure_animator_state_request, build_ensure_expression_menu_control_request, build_ensure_expression_parameter_request
from backend.unity import checkpoint_footprint, checkpoint_io
from backend.unity import editor as unity_editor
from backend.unity import animation
from pathlib import Path
from copy import deepcopy
import pytest

@pytest.fixture
def wardrobe_case(tmp_path, monkeypatch):
    from backend.host import composition as server
    root = tmp_path / "project"
    (root / "Assets").mkdir(parents=True)
    for name in ("Params.asset", "FX.controller", "Menu.asset", "Nested.asset", "Main.unity"):
        (root / "Assets" / name).write_text(name)
        (root / "Assets" / (name + ".meta")).write_text("guid: " + "a" * 32)
    target = {
        "schema": "vrcforge.execution_target.v1", "scope": "avatar", "ambiguous": False,
        "resolutionCandidateCount": 1,
        "project": {"root": str(root), "projectId": "project-id"},
        "editor": {"unityPid": 1, "processStartTime": "1", "coreInstanceId": "core"},
        "scene": {"assetPath": "Assets/Main.unity", "guid": "scene", "revision": "1", "digest": "a" * 64},
        "avatar": {"globalObjectId": "avatar-id", "exactHierarchyPath": "Avatar"},
    }
    paths = {
        "ensure_expression_parameter": ["Assets/Params.asset"],
        "ensure_animator_state": ["Assets/FX.controller", "Assets/Generated/Animations/Default.anim"],
        "ensure_expression_menu_control": ["Assets/Menu.asset", "Assets/Nested.asset", "Assets/Generated/Menus/Wardrobe.asset"],
    }
    def preview(action):
        def read(params, *, preview):
            assert preview is True
            return {"ok": True, "preview": True, "plan": {
                "action": action, "avatarPath": "Avatar", "checkpointAssetPaths": paths[action],
            }}
        return read
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda query: {"ok": True, "targets": [target]})
    for action in paths:
        monkeypatch.setattr(animation, action + "_sync", preview(action))
    inspected = []
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda root, **kw: inspected.append(kw) or {"ok": True})
    arguments = {
        "_checkpointTargetTool": "vrcforge_create_wardrobe", "projectPath": str(root),
        "avatarPath": "Avatar", "parameterName": "Outfit", "executionTarget": target,
    }
    handler = server.AGENT_GATEWAY._write_handlers["vrcforge_create_wardrobe"]
    arguments, _ = handler.request_preparer(arguments, None)
    return server, root, arguments, target, paths, inspected


def test_create_wardrobe_authoritative_preflight_accepts_complete_core_footprints(wardrobe_case):
    server, root, arguments, target, paths, inspected = wardrobe_case
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, arguments)
    assert result.get("ok") is True, result
    footprint = result["assetFootprint"]
    assert "Assets/Nested.asset" in footprint["archiveFiles"]
    assert "Assets/Generated/Animations/Default.anim" in footprint["archiveAbsentFiles"]
    assert "Assets/Generated/Menus/Wardrobe.asset.meta" in footprint["archiveAbsentFiles"]
    assert "Assets/Generated.meta" in footprint["archiveAbsentFiles"]
    assert "Assets/Generated/Animations" in footprint["archiveAbsentDirectories"]
    assert inspected[0]["checkpoint_files"] == sorted(footprint["archiveFiles"] + footprint["archiveAbsentFiles"])


@pytest.mark.parametrize("change", ["output", "avatar", "missing_scope"])
def test_checkpoint_uses_approved_wardrobe_paths_after_preview_changes(wardrobe_case, monkeypatch, change):
    server, root, arguments, target, paths, inspected = wardrobe_case
    if change == "output":
        paths["ensure_animator_state"].append("Assets/Unexpected.anim")
    else:
        def changed(params, *, preview):
            return {"ok": True, "preview": True, "plan": {
                "action": "ensure_expression_parameter", "avatarPath": "Other" if change == "avatar" else "Avatar",
                **({"checkpointAssetPaths": ["Assets/Params.asset"]} if change == "avatar" else {}),
            }}
        monkeypatch.setattr(animation, "ensure_expression_parameter_sync", changed)
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, arguments)
    assert result["ok"] is True and len(inspected) == 1
    assert "Assets/Unexpected.anim" not in inspected[0]["checkpoint_files"]
    assert "Assets/Params.asset" in inspected[0]["checkpoint_files"]


@pytest.mark.parametrize("path", ["Assets/../Escape.asset", "Packages/pkg.asset", "Assets/Other.unity", "Assets/Editor/Script.cs"])
def test_unproven_or_outside_footprints_are_rejected(wardrobe_case, path):
    server, root, arguments, target, paths, inspected = wardrobe_case
    from prepared_unity_execution import PREPARED_UNITY_EXECUTION_KEY
    raw = deepcopy(arguments); raw.pop(PREPARED_UNITY_EXECUTION_KEY)
    paths["ensure_expression_parameter"][:] = [path]
    handler = server.AGENT_GATEWAY._write_handlers["vrcforge_create_wardrobe"]
    sealed, _ = handler.request_preparer(raw, None)
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, sealed)
    assert result["ok"] is False and inspected == []


@pytest.mark.parametrize("section,key,value", [("scene", "guid", "other-scene"), ("avatar", "globalObjectId", "other"), ("editor", "coreInstanceId", "other")])
def test_checkpoint_keeps_approved_scope_when_live_identity_changes(wardrobe_case, monkeypatch, section, key, value):
    server, root, arguments, target, paths, inspected = wardrobe_case
    live = deepcopy(target); live[section][key] = value
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda query: {"ok": True, "targets": [live]})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, arguments)
    assert result["ok"] is True and len(inspected) == 1
    assert "Assets/Unexpected.anim" not in inspected[0]["checkpoint_files"]
    assert "Assets/Params.asset" in inspected[0]["checkpoint_files"]


def test_wardrobe_checkpoint_ignores_scene_content_snapshot(wardrobe_case, monkeypatch):
    server, root, arguments, target, paths, inspected = wardrobe_case
    target["scene"].pop("digest")
    target["scene"].pop("revision")
    live = deepcopy(target)
    live["scene"].update(digest="current-content", revision="new")
    monkeypatch.setattr(unity_editor, "list_execution_targets_sync", lambda query: {"ok": True, "targets": [live]})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, arguments)
    assert result["ok"] is True, result
    assert len(inspected) == 1


def test_unsealed_wardrobe_plan_is_rejected(wardrobe_case):
    server, root, arguments, target, paths, inspected = wardrobe_case
    arguments.pop("_vrcforge_prepared_unity_execution")
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, arguments)
    assert result["ok"] is False and inspected == []


def test_sealed_expected_paths_reach_exact_primitive_requests(wardrobe_case):
    server, root, arguments, target, paths, inspected = wardrobe_case
    from wardrobe_outfit_workflow_service import build_create_wardrobe_core_calls
    builders = {"vrc_ensure_expression_parameter": build_ensure_expression_parameter_request,
                "vrc_ensure_animator_state": build_ensure_animator_state_request,
                "vrc_ensure_expression_menu_control": build_ensure_expression_menu_control_request}
    for tool, request in build_create_wardrobe_core_calls(arguments, False):
        assert builders[tool](request, False) == request


def test_checkpoint_archive_covers_existing_graph_and_records_new_outputs(wardrobe_case, tmp_path):
    from backend.host.gateway import AgentGateway
    server, root, arguments, target, paths, inspected = wardrobe_case
    (root / "Assets/Unrelated.asset").write_text("unrelated")
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, arguments)
    footprint = result["assetFootprint"]
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    record = {"id": "wardrobe-checkpoint", "projectRoot": str(root), "assetFootprint": footprint,
              **{key: value for key, value in footprint.items() if key != "schema"}}
    checkpoint = gateway.checkpoint_recovery._create_archive_checkpoint(root, record)
    assert checkpoint["ok"] is True, checkpoint
    with SnapshotArchive(checkpoint["archivePath"]) as archive:
        assert set(archive.namelist()) == set(footprint["archiveFiles"])
        assert "Assets/Nested.asset" in archive.namelist()
        assert "Assets/Unrelated.asset" not in archive.namelist()
    assert "Assets/Generated/Animations/Default.anim" in checkpoint["archiveAbsentFiles"]


def test_add_binding_has_same_prepared_asset_and_scene_guards(wardrobe_case, monkeypatch):
    from prepared_unity_execution import build_prepared_execution_plan
    from wardrobe_outfit_workflow_service import build_add_wardrobe_outfit_request
    server, root, arguments, target, paths, inspected = wardrobe_case
    raw = deepcopy(arguments); raw.pop("_vrcforge_prepared_unity_execution")
    raw.update(_checkpointTargetTool="vrcforge_add_wardrobe_outfit", outfitName="City", objectPaths=["Outfit"], value=1)
    old_clip = "Assets/Default.anim"
    (root / old_clip).write_text("existing clip")
    (root / (old_clip + ".meta")).write_text("guid: " + "b" * 32)
    plan = {"action": "add_wardrobe_outfit", "avatarPath": "Avatar", "value": 1,
            "existingClipChanges": {old_clip: {"Outfit": False, "Original": True}},
            "checkpointAssetPaths": ["Assets/FX.controller", "Assets/Menu.asset", "Assets/Nested.asset", "Assets/Main.unity", "Assets/Generated/City.anim", old_clip]}
    monkeypatch.setattr(server.WARDROBE_OUTFIT_WORKFLOWS, "preview_add_wardrobe_outfit", lambda query: {"ok": True, "preview": True, "plan": deepcopy(plan)})
    handler = server.AGENT_GATEWAY._write_handlers["vrcforge_add_wardrobe_outfit"]
    assert handler.request_preparer is not None
    sealed, _ = handler.request_preparer(raw, None)
    assert build_add_wardrobe_outfit_request(sealed, False) == build_prepared_execution_plan(sealed)[0][1]
    assert build_add_wardrobe_outfit_request(sealed, False)["expectedExistingClipChanges"] == plan["existingClipChanges"]
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, sealed)
    assert result["ok"] is True, result
    assert "Assets/Main.unity" in result["assetFootprint"]["archiveFiles"]
    assert {old_clip, old_clip + ".meta"} <= set(result["assetFootprint"]["archiveFiles"])
    assert "Assets/Generated/City.anim.meta" in result["assetFootprint"]["archiveAbsentFiles"]
    inspected.clear(); plan["checkpointAssetPaths"].append("Assets/Other.anim")
    assert checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(root, sealed)["ok"] is True
    assert len(inspected) == 1 and "Assets/Other.anim" not in inspected[0]["checkpoint_files"]
