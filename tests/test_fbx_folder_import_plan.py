"""A single prepared FBX must reach the existing sealed loose-import lane."""
from backend.unity import checkpoint_io

import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.common import values as backend_values
from outfit_import_planner import build_outfit_import_plan
from test_outfit_import_planner import make_project


MODEL = "Milltina_FullRun_20261021_FT.fbx"
TARGET = "Assets/VRCForgeGenerated/FullRun_20261021/Models"


def fixture(tmp_path: Path, names=(MODEL,)):
    project = tmp_path / "Milltina"
    make_project(project)
    source = tmp_path / "Output"
    source.mkdir()
    for name in names:
        (source / name).write_bytes(b"model-contract-fixture-not-a-valid-fbx")
    return project, source


def test_single_fbx_folder_has_no_invented_prefab_selection(tmp_path):
    project, source = fixture(tmp_path)
    result = build_outfit_import_plan(source, project_path=project, target_folder=TARGET)
    plan = result["plan"]
    assert result["ok"] and plan["readyToApply"]
    assert plan["kind"] == "loose_prefab_copy"
    assert plan["selectedPrefab"] == plan["source"]["selectedPrefab"] == ""
    assert plan["expectedAssetPaths"] == [f"{TARGET}/{MODEL}"]
    assert plan["expectedRenderableModelPath"] == f"{TARGET}/{MODEL}"
    assert plan["requiresApproval"] and plan["requiresCheckpoint"]
    assert not (project / TARGET).exists()


@pytest.mark.parametrize("names", [("one.fbx", "two.fbx"), ("one.obj",), ("one.blend",), ("unknown.bin",)])
def test_loose_folder_copies_all_models_without_guessing_a_primary(tmp_path, names):
    project, source = fixture(tmp_path, names)
    plan = build_outfit_import_plan(source, project_path=project, target_folder=TARGET)["plan"]
    assert plan["readyToApply"] and plan["kind"] == "loose_prefab_copy"
    assert plan["expectedAssetPaths"] == [f"{TARGET}/{name}" for name in names]
    assert not plan["selectedPrefab"] and "expectedRenderableModelPath" not in plan


@pytest.mark.parametrize("options", [
    {"selected_prefab": "missing.prefab"},
    {"selected_unitypackage": "missing.unitypackage"},
    {"dependency_mode": "selected_only"},
])
def test_new_fbx_entry_respects_existing_explicit_selection_modes(tmp_path, options):
    project, source = fixture(tmp_path)
    assert not build_outfit_import_plan(source, project_path=project, **options)["plan"]["readyToApply"]


def test_single_fbx_file_still_requires_folder_context(tmp_path):
    project, source = fixture(tmp_path)
    assert not build_outfit_import_plan(source / MODEL, project_path=project)["plan"]["readyToApply"]


def test_loose_folder_preview_lists_all_files_and_routes_code_to_full_checkpoint(tmp_path, monkeypatch):
    from backend.host import composition as server
    from prepared_unity_execution import prepared_evidence

    project, source = fixture(tmp_path, ("README", "Extra.cs", "Plugin.dll", "Extra.cs.meta"))
    handler = server.AGENT_GATEWAY._write_handlers["vrcforge_import_outfit_package"]
    args = {"projectPath": str(project), "packagePath": str(source), "targetFolder": TARGET}
    plan = build_outfit_import_plan(source, project_path=project, target_folder=TARGET)["plan"]
    assert plan["readyToApply"] and plan["kind"] == "loose_prefab_copy"
    assert set(plan["expectedAssetPaths"]) == {f"{TARGET}/{path.name}" for path in source.iterdir()}
    assert plan["riskFacts"]["codePayloadPaths"] == ["Extra.cs", "Plugin.dll"]
    assert plan["riskFacts"]["fullProjectCheckpointRequired"] is True

    prepared, preview = handler.request_preparer(args, None)
    assert preview["plan"]["expectedAssetPaths"] == plan["expectedAssetPaths"]
    assert {item["relativePath"] for item in prepared_evidence(prepared)["loosePlan"]["files"]} == {
        path.name for path in source.iterdir()
    }
    calls = []

    def prepare(root, *, checkpoint_files):
        calls.append((root, checkpoint_files))
        return {"ok": True}

    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", prepare)
    checkpoint = handler.checkpoint_prepare_handler(project, {**prepared, "_checkpointTargetTool": handler.name})
    assert checkpoint["ok"] and checkpoint["checkpointScope"] == "full_project", checkpoint
    assert checkpoint["codeBearingPaths"] == [f"{TARGET}/Extra.cs", f"{TARGET}/Plugin.dll"]
    assert calls == [(project, None)]

    (source / "Plugin.dll").unlink()
    checkpoint_after_source_change = handler.checkpoint_prepare_handler(
        project, {**prepared, "_checkpointTargetTool": handler.name},
    )
    assert checkpoint_after_source_change["ok"], checkpoint_after_source_change
    assert checkpoint_after_source_change["codeBearingPaths"] == checkpoint["codeBearingPaths"]
    assert calls == [(project, None), (project, None)]


def test_truncated_model_folder_cannot_become_a_single_model_selection(tmp_path):
    project, source = fixture(tmp_path, ("one.fbx", "two.fbx"))
    result = build_outfit_import_plan(source, project_path=project, max_entries=1)
    assert not result["plan"]["readyToApply"]


def test_registered_fbx_preparer_reaches_exact_approval_checkpoint_files(tmp_path, monkeypatch):
    from backend.host import composition as server
    from backend.host.gateway import AgentGateway
    from prepared_unity_execution import build_prepared_execution_plan, prepared_evidence

    project, source = fixture(tmp_path)
    sentinel = project / "Assets/Unrelated.shader"
    sentinel.write_bytes(b"unsaved-editor-state-has-separate-ownership")
    production = server.AGENT_GATEWAY._write_handlers["vrcforge_import_outfit_package"]
    # Use the actual registered preparer, planner and checkpoint owner. Only the
    # Unity transport is replaced: it records what the approval asks to inspect.
    arguments, _ = production.request_preparer({
        "projectPath": str(project), "packagePath": str(source), "targetFolder": TARGET,
        "archiveFiles": ["Assets/Unrelated.shader"],
    }, None)
    evidence = prepared_evidence(arguments)
    assert [item["relativePath"] for item in evidence["loosePlan"]["files"]] == [MODEL]
    assert evidence["kind"] == "loose_prefab_copy"
    assert evidence["plan"]["selectedPrefab"] == ""
    assert [name for name, _ in build_prepared_execution_plan(arguments)] == ["vrc_refresh_asset_database"]
    seen = []

    def inspect(root, *, checkpoint_files=None):
        assert root == project
        seen.append(checkpoint_files)
        return {"ok": True, "mutationStarted": False, "saved": False}

    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", inspect)
    gateway = AgentGateway(tmp_path / "app/config.json", tmp_path / "app/audit")
    service = gateway.approval_transactions
    service.register_write_handler(
        production.name, production.description, production.risk_level, production.handler,
        checkpoint_prepare_handler=production.checkpoint_prepare_handler,
    )
    checkpoint = service._create_pre_write_checkpoint(
        {"id": "fbx-contract-replay", "targetTool": production.name}, arguments,
    )
    expected = sorted([
        "Assets/VRCForgeGenerated.meta", "Assets/VRCForgeGenerated/FullRun_20261021.meta",
        f"{TARGET}.meta", f"{TARGET}/{MODEL}", f"{TARGET}/{MODEL}.meta",
    ])
    assert checkpoint["ok"], checkpoint
    assert seen == [expected]
    assert checkpoint["archiveAbsentFiles"] == expected
    assert checkpoint["archiveFiles"] == []
    assert checkpoint["archiveScopeReason"] == "sealed_import_complete_asset_footprint"
    assert not (project / TARGET).exists()
    assert sentinel.read_bytes() == b"unsaved-editor-state-has-separate-ownership"

    (source / MODEL).write_bytes(b"source-drift")
    before = len(seen)
    current = service._create_pre_write_checkpoint(
        {"id": "fbx-source-drift", "targetTool": production.name}, arguments,
    )
    assert current["ok"] and current["archiveAbsentFiles"] == expected
    assert len(seen) == before + 1 and seen[-1] == expected
    assert (source / MODEL).read_bytes() == b"source-drift"
    assert not (project / TARGET).exists()


@pytest.mark.parametrize("case", ["empty", "valid", "mesh_on_second_page"])
def test_prepared_fbx_import_requires_unity_renderer_mesh_readback(tmp_path, monkeypatch, case):
    from backend.host import composition as server

    project, source = fixture(tmp_path)
    path = f"{TARGET}/{MODEL}"
    prepared, _ = server.PREPARED_OUTFIT_IMPORT_PREPARER.prepare({
        "projectPath": str(project), "packagePath": str(source), "targetFolder": TARGET,
    }, None)
    monkeypatch.setattr(server, "load_dashboard_settings",
                        lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    calls = []
    receipt = json.loads((Path(__file__).parent / "fixtures" / "outfit_refresh_readback.json").read_text(encoding="utf-8"))

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, dict(arguments)))
        if tool == "vrc_refresh_asset_database":
            return backend_values.McpResult(0, "", "", {"structuredContent": receipt["job"]})
        if tool == "vrc_get_compile_errors":
            assert arguments["includeConsoleFallback"] is True
            return backend_values.McpResult(0, "", "", {"structuredContent": receipt["console"]})
        assert tool == "vrc_get_asset_info"
        assert arguments["assetPath"] == path and arguments["includeRendererMaterials"] is True
        offset = arguments["rendererOffset"]
        has_more = case == "mesh_on_second_page" and offset == 0
        rows = ([{"mesh": None}] if has_more else [] if case == "empty" else [{
            "relativePath": "Model", "mesh": {"assetPath": path, "localFileId": "4300000"},
        }])
        return backend_values.McpResult(0, "", "", {"assetPath": path, "rendererMaterialListing": {
            "offset": offset, "truncated": has_more, "nextOffset": 1 if has_more else None,
            "renderers": rows,
        }})

    from backend.unity import import_jobs

    monkeypatch.setattr(import_jobs, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(server, "invoke_unity_mcp", invoke)
    result = server.PREPARED_OUTFIT_IMPORT_APPROVED_WRITE.execute(prepared)
    assert [tool for tool, _ in calls[:2]] == ["vrc_refresh_asset_database", "vrc_get_compile_errors"]
    assert [args["rendererOffset"] for _, args in calls[2:]] == ([0, 1] if case == "mesh_on_second_page" else [0])
    assert (project / path).is_file()
    if case == "empty":
        assert not result["ok"]
        assert result["errorCode"] == "fbx_model_has_no_renderable_mesh"
        assert result["commitState"] == "partial" and result["checkpointRecoveryRequired"]
        assert result["modelReadback"]["assetPath"] == path
    else:
        assert result["ok"]
        assert result["modelReadback"] == {"verified": True, "assetPath": path,
                                           "rendererPath": "Model", "meshLocalFileId": "4300000"}


@pytest.mark.parametrize("names,limit,expected", [
    ((MODEL,), 5000, "loose_prefab_assets"),
    (("one.fbx", "two.fbx"), 5000, "loose_prefab_assets"),
    (("one.fbx", "two.fbx"), 1, "manual_review"),
    (("one.blend",), 5000, "loose_prefab_assets"),
])
def test_inspection_summary_uses_the_same_model_fact(tmp_path, names, limit, expected):
    from outfit_package_inspector import inspect_outfit_package
    _, source = fixture(tmp_path, names)
    inspected = inspect_outfit_package(source, max_entries=limit)
    assert inspected["summary"]["importPlanKind"] == expected
