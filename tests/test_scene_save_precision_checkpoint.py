"""Regression tests for normal archive timings and exact vrcforge_scene_save checkpoint scope."""
from __future__ import annotations

import zipfile
from backend.approval.snapshot_store import SnapshotArchive
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from backend.approval import transactions as approval_transactions
from backend.common.values import McpResult
from backend.host.gateway import AgentGateway
from backend.unity import approved_writes, asset_previews
from backend.unity.checkpoint_footprint import prepare_authoritative_unity_checkpoint_sync
from backend.unity.scene_save_checkpoint import prepare_scene_save_checkpoint
from stage1_atomic_writes import SCENE_SAVE_TOOL


SCENE_GUID = "1" * 32
MAT_GUID = "2" * 32
TEX_GUID = "3" * 32
PKG_GUID = "4" * 32


@pytest.fixture(autouse=True)
def _isolate_user_data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path / "user-data"))


def _make_unity_project(tmp_path: Path) -> Path:
    project = tmp_path / "UnityProject"
    (project / "Assets" / "Materials").mkdir(parents=True)
    (project / "Packages" / "LocalPkg").mkdir(parents=True)
    (project / "ProjectSettings").mkdir()

    (project / "Assets" / "Main.unity").write_text("original-scene-yaml\n" * 8, encoding="utf-8")
    (project / "Assets" / "Main.unity.meta").write_text(f"fileFormatVersion: 2\nguid: {SCENE_GUID}\n", encoding="utf-8")
    (project / "Assets" / "Materials" / "Shirt.mat").write_text("original-mat-yaml\n" * 6, encoding="utf-8")
    (project / "Assets" / "Materials" / "Shirt.mat.meta").write_text(
        f"fileFormatVersion: 2\nguid: {MAT_GUID}\n", encoding="utf-8",
    )
    (project / "Assets" / "BigModel.fbx").write_bytes(b"FBX" + b"\x01\x02\x03" * 2048)
    (project / "Assets" / "BigModel.fbx.meta").write_text(f"fileFormatVersion: 2\nguid: {TEX_GUID}\n", encoding="utf-8")
    (project / "Assets" / "Texture.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"\xaa\xbb" * 512)
    (project / "Assets" / "Texture.png.meta").write_text("fileFormatVersion: 2\nguid: " + "5" * 32 + "\n", encoding="utf-8")
    (project / "Packages" / "LocalPkg" / "PkgMat.mat").write_text("pkg-mat\n", encoding="utf-8")
    (project / "Packages" / "LocalPkg" / "PkgMat.mat.meta").write_text(
        f"fileFormatVersion: 2\nguid: {PKG_GUID}\n", encoding="utf-8",
    )
    (project / "ProjectSettings" / "TagManager.asset").write_text("tags: []\n", encoding="utf-8")
    return project


def _scene_save_preview(
    project: Path,
    *,
    action: str = "save",
    dirty_assets: list[dict[str, Any]] | None = None,
    save_callbacks_may_affect_other_assets: bool = False,
) -> dict[str, Any]:
    return {
        "schema": "vrcforge.scene_save.v1",
        "operation": f"scene_save_{action}",
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "mutationStarted": False,
        "commitState": "not_started",
        "checkpointRestoreRequired": False,
        "manualRecoveryRequired": False,
        "projectPath": project.as_posix(),
        "action": action,
        "scenePath": "Assets/Main.unity",
        "sceneGuid": SCENE_GUID,
        "destinationScenePath": "Assets/MainCopy.unity" if action == "save_as" else "Assets/Main.unity",
        "destinationExists": False,
        "destinationMetaExists": False,
        "sceneHandle": 101,
        "sceneName": "Main",
        "sceneWasDirty": True,
        "applyBinding": {
            "expectedSceneGuid": SCENE_GUID,
        },
        "effect": {
            "savesActiveScene": True,
            "saveScope": "scene_and_approved_assets",
            "saveCallbacksMayAffectOtherAssets": save_callbacks_may_affect_other_assets,
        },
        "saveScope": "scene_and_approved_assets",
        "saveCallbacksMayAffectOtherAssets": save_callbacks_may_affect_other_assets,
        "dirtyAssets": list(dirty_assets or []),
    }


def _approval_preview_payload(
    project: Path,
    *,
    action: str = "save",
    assets_to_save: list[dict[str, Any]] | None = None,
    save_callbacks_may_affect_other_assets: Any = False,
) -> dict[str, Any]:
    return {
        "schema": "vrcforge.scene_save_approval.v1",
        "operation": f"scene_save_{action}",
        "requiresExplicitUserApproval": True,
        "projectPath": str(project.resolve()),
        "assetsToSave": list(assets_to_save or []),
        "effect": {
            "saveScope": "scene_and_approved_assets",
            "saveCallbacksMayAffectOtherAssets": save_callbacks_may_affect_other_assets,
        },
    }


def _register_scene_save_handler(gw: AgentGateway, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        approved_writes,
        "load_dashboard_settings",
        lambda _req: SimpleNamespace(unity_mcp_timeout_seconds=15, unity_mcp_retries=1),
        raising=False,
    )
    gw.approval_transactions.register_write_handler(
        "vrcforge_scene_save",
        "Explicitly save the active scene or save_as to a new Assets scene.",
        "high",
        approved_writes.unity_mcp_write_sync,
        request_preparer=lambda params, preview: approved_writes.prepare_stage1_atomic_request(
            params, preview, SCENE_SAVE_TOOL,
        ),
        approved_execution_plan_builder=approved_writes.build_unity_mcp_write_execution_plan,
        fresh_readback_required=True,
        checkpoint_prepare_handler=prepare_authoritative_unity_checkpoint_sync,
    )


def test_archive_checkpoint_records_segmented_timings_and_stored_suffixes(tmp_path: Path) -> None:
    project = _make_unity_project(tmp_path)
    gw = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")

    ckpt = gw.checkpoint_recovery._create_archive_checkpoint(  # noqa: SLF001
        project,
        {
            "schema": "vrcforge.checkpoint.v1",
            "id": "ckpt-timing",
            "createdAt": "2026-12-16T00:00:00Z",
            "targetTool": "vrcforge_write_probe",
            "actionId": "act-timing",
            "projectRoot": str(project),
        },
    )
    assert ckpt["ok"] is True
    timing = ckpt["archiveTiming"]
    assert set(timing) == {"walkMs", "readMs", "compressMs", "flushMs", "totalMs", "hashMs", "readBytes", "storedBytes", "reusedFiles"}
    assert all(isinstance(timing[k], float if k.endswith("Ms") else int) and timing[k] >= 0.0 for k in timing)
    assert timing["totalMs"] == ckpt["archiveElapsedMs"]

    with SnapshotArchive(ckpt["archivePath"]) as zf:
        assert zf.getinfo("Assets/Texture.png").compress_type == zipfile.ZIP_STORED
        assert zf.getinfo("Assets/Main.unity").compress_type == zipfile.ZIP_DEFLATED

    original_png = (project / "Assets" / "Texture.png").read_bytes()
    original_scene = (project / "Assets" / "Main.unity").read_text(encoding="utf-8")
    (project / "Assets" / "Texture.png").write_bytes(b"corrupted")
    (project / "Assets" / "Main.unity").write_text("modified-scene", encoding="utf-8")

    gw.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda *_a, **_k: {"ok": True}
    gw.checkpoint_recovery.checkpoint_restore_handler = lambda *_a, **_k: {"ok": True}
    restored = gw.checkpoint_recovery.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert restored["status"] == "restored", restored
    assert (project / "Assets" / "Texture.png").read_bytes() == original_png
    assert (project / "Assets" / "Main.unity").read_text(encoding="utf-8") == original_scene


@pytest.mark.parametrize("with_dirty_asset", [False, True])
def test_scene_save_action_save_archives_only_exact_files_and_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_dirty_asset: bool,
) -> None:
    project = _make_unity_project(tmp_path)
    gw = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    _register_scene_save_handler(gw, monkeypatch)
    dirty_rows = (
        [{"path": "Assets/Materials/Shirt.mat", "guid": MAT_GUID, "assetType": "Material", "isDirty": True}]
        if with_dirty_asset else []
    )
    monkeypatch.setattr(
        asset_previews,
        "_invoke_authoritative_unity_preview",
        lambda *_a, **_k: _scene_save_preview(project, action="save", dirty_assets=dirty_rows),
    )

    def _fake_apply(_settings, _tool, arguments, **_kwargs):
        assert arguments["action"] == "save"
        (project / "Assets" / "Main.unity").write_text("saved-scene-yaml\n", encoding="utf-8")
        if with_dirty_asset:
            (project / "Assets" / "Materials" / "Shirt.mat").write_text("saved-mat-yaml\n", encoding="utf-8")
        payload = {
            "schema": "vrcforge.scene_save.v1",
            "operation": "scene_save_save",
            "ok": True,
            "preview": False,
            "verified": True,
            "changed": True,
            "saved": True,
            "mutationCount": 1,
            "mutationStarted": True,
            "commitState": "committed",
            "checkpointRestoreRequired": False,
            "manualRecoveryRequired": False,
            "action": "save",
            "scenePath": "Assets/Main.unity",
            "sceneGuid": SCENE_GUID,
            "sceneIsDirty": False,
            "readback": {
                "path": "Assets/Main.unity",
                "guid": SCENE_GUID,
                "scene": {"isDirty": False, "isLoaded": True},
            },
            "savedAssets": (
                [{"path": "Assets/Materials/Shirt.mat", "guid": MAT_GUID, "dirty": False}]
                if with_dirty_asset else []
            ),
            "remainingDirtyAssets": [],
        }
        return McpResult(exit_code=0, stdout="", stderr="", payload=payload)

    from backend.unity import approved_writes
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", _fake_apply)

    svc = gw.approval_transactions
    created = svc.create_apply_request({
        "target_tool": "vrcforge_scene_save",
        "arguments": {
            "projectPath": str(project),
            "action": "save",
            "scenePath": "Assets/Main.unity",
            "targetAssetGuids": [MAT_GUID] if with_dirty_asset else [],
        },
    })
    approval_id = created["approval"]["id"]
    svc.approve(approval_id)
    applied = svc.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done", applied

    ckpt = applied["checkpoint"]
    assert ckpt["archiveScopeReason"] == "approved_scene_save_exact_files"
    expected_members = {"Assets/Main.unity", "Assets/Main.unity.meta"}
    if with_dirty_asset:
        expected_members |= {"Assets/Materials/Shirt.mat", "Assets/Materials/Shirt.mat.meta"}
    with SnapshotArchive(ckpt["archivePath"]) as zf:
        assert set(zf.namelist()) == expected_members
    assert "Assets/BigModel.fbx" not in expected_members

    # Leave an unrelated file touched after apply to verify rollback does not clobber it.
    from backend.diagnostics.dispatch_timing import dispatch_clock

    (project / "Assets" / "BigModel.fbx").write_bytes(b"UNTOUCHED-AFTER")
    gw.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda *_a, **_k: {"ok": True}
    gw.checkpoint_recovery.checkpoint_restore_handler = lambda *_a, **_k: {"ok": True}
    with dispatch_clock() as clock:
        restored = gw.checkpoint_recovery.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    spans = clock.tool_timing()["intervalsMs"]
    restore, = spans["restore"]
    reload, = spans["reloadAndReadback"]
    assert restore[0] <= reload[0] <= reload[1] <= restore[1]
    assert restored["status"] == "restored", restored
    assert (project / "Assets" / "Main.unity").read_text(encoding="utf-8").startswith("original-scene-yaml")
    if with_dirty_asset:
        assert (project / "Assets" / "Materials" / "Shirt.mat").read_text(encoding="utf-8").startswith("original-mat-yaml")
    assert (project / "Assets" / "BigModel.fbx").read_bytes() == b"UNTOUCHED-AFTER"


@pytest.mark.parametrize("with_dirty_asset", [False, True])
def test_scene_save_action_save_as_uses_footprint_captures_post_state_and_rolls_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_dirty_asset: bool,
) -> None:
    project = _make_unity_project(tmp_path)
    gw = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    _register_scene_save_handler(gw, monkeypatch)
    dirty_rows = (
        [{"path": "Assets/Materials/Shirt.mat", "guid": MAT_GUID, "assetType": "Material", "isDirty": True}]
        if with_dirty_asset else []
    )
    monkeypatch.setattr(
        asset_previews,
        "_invoke_authoritative_unity_preview",
        lambda *_a, **_k: _scene_save_preview(project, action="save_as", dirty_assets=dirty_rows),
    )

    def _fake_apply(_settings, _tool, arguments, **_kwargs):
        assert arguments["action"] == "save_as"
        (project / "Assets" / "MainCopy.unity").write_text("copied-scene-yaml\n", encoding="utf-8")
        (project / "Assets" / "MainCopy.unity.meta").write_text("fileFormatVersion: 2\nguid: " + "9" * 32 + "\n", encoding="utf-8")
        if with_dirty_asset:
            (project / "Assets" / "Materials" / "Shirt.mat").write_text("saved-mat-after-save-as\n", encoding="utf-8")
        payload = {
            "schema": "vrcforge.scene_save.v1",
            "operation": "scene_save_save_as",
            "ok": True,
            "preview": False,
            "verified": True,
            "changed": True,
            "saved": True,
            "mutationCount": 1,
            "mutationStarted": True,
            "commitState": "committed",
            "checkpointRestoreRequired": False,
            "manualRecoveryRequired": False,
            "action": "save_as",
            "scenePath": "Assets/MainCopy.unity",
            "sceneGuid": "9" * 32,
            "sceneIsDirty": False,
            "readback": {
                "path": "Assets/MainCopy.unity",
                "guid": "9" * 32,
                "scene": {"isDirty": False, "isLoaded": True},
            },
            "savedAssets": (
                [{"path": "Assets/Materials/Shirt.mat", "guid": MAT_GUID, "dirty": False}]
                if with_dirty_asset else []
            ),
            "remainingDirtyAssets": [],
        }
        return McpResult(exit_code=0, stdout="", stderr="", payload=payload)

    from backend.unity import approved_writes
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", _fake_apply)

    svc = gw.approval_transactions
    created = svc.create_apply_request({
        "target_tool": "vrcforge_scene_save",
        "arguments": {
            "projectPath": str(project),
            "action": "save_as",
            "destinationScenePath": "Assets/MainCopy.unity",
            "targetAssetGuids": [MAT_GUID] if with_dirty_asset else [],
        },
    })
    approval_id = created["approval"]["id"]
    svc.approve(approval_id)
    applied = svc.apply_approved({"approval_id": approval_id})
    assert applied["status"] == "done", applied

    ckpt = applied["checkpoint"]
    assert ckpt["archiveScopeReason"] == "approved_scene_save_as_exact_footprint"
    assert ckpt["checkpointScope"]["archiveAbsentFiles"] == ["Assets/MainCopy.unity", "Assets/MainCopy.unity.meta"]
    assert ckpt["createdAssetPostState"]
    expected_members = (
        {"Assets/Materials/Shirt.mat", "Assets/Materials/Shirt.mat.meta"}
        if with_dirty_asset else set()
    )
    with SnapshotArchive(ckpt["archivePath"]) as zf:
        assert set(zf.namelist()) == expected_members

    gw.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda *_a, **_k: {"ok": True}
    gw.checkpoint_recovery.checkpoint_restore_handler = lambda *_a, **_k: {"ok": True}
    restored = gw.checkpoint_recovery.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert restored["status"] == "restored", restored
    assert not (project / "Assets" / "MainCopy.unity").exists()
    assert not (project / "Assets" / "MainCopy.unity.meta").exists()
    if with_dirty_asset:
        assert (project / "Assets" / "Materials" / "Shirt.mat").read_text(encoding="utf-8").startswith("original-mat-yaml")


def test_clean_scene_with_approved_asset_only_snapshots_that_asset(tmp_path):
    project = _make_unity_project(tmp_path)
    args = {"toolName": "vrc_scene_save", "arguments": {"action": "save", "scenePath": "Assets/Main.unity",
            "expectedSceneGuid": SCENE_GUID, "expectedSceneClean": True, "targetAssetGuids": [MAT_GUID]}}
    preview = _approval_preview_payload(project, assets_to_save=[{"path": "Assets/Materials/Shirt.mat", "guid": MAT_GUID}])
    assert prepare_scene_save_checkpoint(project, args, preview)["archiveAssetPaths"] == ["Assets/Materials/Shirt.mat"]


def test_scene_save_precision_checkpoint_fail_closed_fallbacks(tmp_path: Path) -> None:
    project = _make_unity_project(tmp_path)
    base_args = {
        "projectPath": str(project),
        "toolName": "vrc_scene_save",
        "arguments": {
            "action": "save",
            "scenePath": "Assets/Main.unity",
            "expectedSceneGuid": SCENE_GUID,
            "targetAssetGuids": [],
        },
        "_checkpointTargetTool": "vrcforge_scene_save",
    }

    cases: list[tuple[str, dict[str, Any], Any]] = [
        (
            "uncertain_save_callbacks",
            base_args,
            _approval_preview_payload(project, save_callbacks_may_affect_other_assets=True),
        ),
        (
            "uncertain_save_callbacks",
            base_args,
            {**_approval_preview_payload(project), "effect": {"saveScope": "scene_and_approved_assets"}},
        ),
        ("missing_approval_preview", base_args, None),
        (
            "dirty_asset_or_meta_unverified",
            {
                **base_args,
                "arguments": {**base_args["arguments"], "targetAssetGuids": ["f" * 32]},
            },
            _approval_preview_payload(
                project,
                assets_to_save=[{"path": "Assets/Materials/Shirt.mat", "guid": "f" * 32}],
            ),
        ),
        (
            "unmapped_target_asset_guid",
            {
                **base_args,
                "arguments": {**base_args["arguments"], "targetAssetGuids": [MAT_GUID]},
            },
            _approval_preview_payload(project, assets_to_save=[]),
        ),
    ]

    for expected_reason, args, preview in cases:
        prepared = prepare_scene_save_checkpoint(project, args, preview)
        assert prepared["archiveScopeReason"] == f"full_project_scene_save_fallback:{expected_reason}", prepared
        assert "archiveAssetPaths" not in prepared
        assert "assetFootprint" not in prepared

        via_dispatch = prepare_authoritative_unity_checkpoint_sync(project, {**args, "_checkpointApprovalPreview": preview})
        assert via_dispatch == prepared


@pytest.mark.parametrize("tool, schema, operation", [
    ("vrc_scene_save", "vrcforge.scene_save_approval.v1", "scene_save_save"),
    ("vrc_save_current_scene", "vrcforge.current_scene_save_approval.v1", "save_current_scene"),
    ("vrc_save_new_scene", "vrcforge.scene_asset_save_approval.v1", "save_new_scene"),
])
def test_scene_entries_include_local_package_and_require_callback_evidence(tmp_path, tool, schema, operation):
    project = _make_unity_project(tmp_path)
    creating = tool == "vrc_save_new_scene"
    path = "Assets/New.unity" if creating else "Assets/Main.unity"
    package = "Packages/LocalPkg/PkgMat.mat"
    preview = {**_approval_preview_payload(project, assets_to_save=[{"path": package, "guid": PKG_GUID}]),
               "scenePath": path, "schema": schema, "operation": operation}
    args = {"projectPath": str(project), "toolName": tool, "_checkpointApprovalPreview": preview,
            "arguments": {"action": "save", "scenePath": path, "expectedSceneGuid": SCENE_GUID,
                          "targetAssetGuids": [PKG_GUID]}}
    prepared = prepare_authoritative_unity_checkpoint_sync(project, args)
    if creating:
        assert prepared["assetFootprint"]["archiveAbsentFiles"] == [path, path + ".meta"]
        assert prepared["assetFootprint"]["archiveFiles"] == [package, package + ".meta"]
    else:
        assert prepared["archiveAssetPaths"] == [path, package]
    preview["effect"].pop("saveCallbacksMayAffectOtherAssets")
    assert prepare_authoritative_unity_checkpoint_sync(project, args)["archiveScopeReason"].endswith("uncertain_save_callbacks")


def test_exact_archive_restores_package_and_settings_without_metadata(tmp_path):
    project = _make_unity_project(tmp_path)
    (project / "Packages/manifest.json").write_bytes(b"{}")
    paths = ["Packages/manifest.json", "ProjectSettings/TagManager.asset", "Packages/LocalPkg/PkgMat.mat"]
    original = {path: (project / path).read_bytes() for path in [*paths, paths[-1] + ".meta"]}
    gw = AgentGateway(tmp_path / "app/config.json", tmp_path / "app/audit")
    svc = gw.checkpoint_recovery
    record = {"schema": "vrcforge.checkpoint.v1", "id": "ckpt-exact", "createdAt": "2026-12-16T00:00:00Z",
              "targetTool": "vrcforge_write_probe", "actionId": "act-exact", "projectRoot": str(project),
              "archiveFiles": paths}
    ckpt = svc._create_archive_checkpoint(project, record)
    assert ckpt["ok"], ckpt
    with SnapshotArchive(ckpt["archivePath"]) as archive:
        assert set(archive.namelist()) == set(original)
    for name in original:
        (project / name).write_bytes(b"changed")
    (project / "Assets/Main.unity").write_bytes(b"unrelated")
    svc.checkpoint_restore_prepare_handler = lambda *_a, **_k: {"ok": True}
    svc.checkpoint_restore_handler = lambda *_a, **_k: {"ok": True}
    restored = svc.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert restored["status"] == "restored", restored
    assert all((project / name).read_bytes() == content for name, content in original.items())
    assert (project / "Assets/Main.unity").read_bytes() == b"unrelated"


def test_save_callback_mutating_clean_file_outside_preview_restores_all_and_keeps_later_unrelated_edits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Section 3.5 counter-example: OnWillSaveAssets callback writes an originally clean file outside preview."""
    project = _make_unity_project(tmp_path)
    clean_asset = project / "Assets" / "CleanPluginTarget.asset"
    clean_meta = project / "Assets" / "CleanPluginTarget.asset.meta"
    clean_asset.write_text("clean-before-callback\n", encoding="utf-8")
    clean_meta.write_text("fileFormatVersion: 2\nguid: " + "7" * 32 + "\n", encoding="utf-8")
    original_scene = (project / "Assets" / "Main.unity").read_bytes()
    original_scene_meta = (project / "Assets" / "Main.unity.meta").read_bytes()
    original_clean = clean_asset.read_bytes()
    original_clean_meta = clean_meta.read_bytes()

    gw = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    _register_scene_save_handler(gw, monkeypatch)
    # Preview only lists Shirt.mat as dirty, while saveCallbacksMayAffectOtherAssets is True.
    dirty_rows = [{"path": "Assets/Materials/Shirt.mat", "guid": MAT_GUID, "assetType": "Material", "isDirty": True}]
    monkeypatch.setattr(
        asset_previews,
        "_invoke_authoritative_unity_preview",
        lambda *_a, **_k: _scene_save_preview(
            project,
            action="save",
            dirty_assets=dirty_rows,
            save_callbacks_may_affect_other_assets=True,
        ),
    )

    def _fake_apply_with_callback(_settings, _tool, _arguments, **_kwargs):
        # Scene + metadata saved AND a plugin OnWillSaveAssets callback mutates CleanPluginTarget + its .meta!
        (project / "Assets" / "Main.unity").write_text("saved-scene-yaml\n", encoding="utf-8")
        (project / "Assets" / "Main.unity.meta").write_text(f"fileFormatVersion: 2\nguid: {SCENE_GUID}\n# touched\n", encoding="utf-8")
        clean_asset.write_text("mutated-by-plugin-callback\n", encoding="utf-8")
        clean_meta.write_text("fileFormatVersion: 2\nguid: " + "7" * 32 + "\n# plugin-meta\n", encoding="utf-8")
        payload = {
            "schema": "vrcforge.scene_save.v1",
            "operation": "scene_save_save",
            "ok": True,
            "preview": False,
            "verified": True,
            "changed": True,
            "saved": True,
            "mutationCount": 1,
            "mutationStarted": True,
            "commitState": "committed",
            "checkpointRestoreRequired": False,
            "manualRecoveryRequired": False,
            "action": "save",
            "scenePath": "Assets/Main.unity",
            "sceneGuid": SCENE_GUID,
            "sceneIsDirty": False,
            "readback": {
                "path": "Assets/Main.unity",
                "guid": SCENE_GUID,
                "scene": {"isDirty": False, "isLoaded": True},
            },
            "savedAssets": [],
            "remainingDirtyAssets": [],
        }
        return McpResult(exit_code=0, stdout="", stderr="", payload=payload)

    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", _fake_apply_with_callback)

    svc = gw.approval_transactions
    created = svc.create_apply_request({
        "target_tool": "vrcforge_scene_save",
        "arguments": {
            "projectPath": str(project),
            "action": "save",
            "scenePath": "Assets/Main.unity",
            "targetAssetGuids": [],
        },
    })
    aid = created["approval"]["id"]
    svc.approve(aid)
    applied = svc.apply_approved({"approval_id": aid})
    assert applied["status"] == "done", applied

    ckpt = applied["checkpoint"]
    assert ckpt["unityPrepare"]["archiveScopeReason"] == "full_project_scene_save_fallback:uncertain_save_callbacks"
    assert ckpt["checkpointScope"]["kind"] == "unity_project_top_level"
    assert ckpt["restoreMode"] == "operation"
    assert "Assets/CleanPluginTarget.asset" in ckpt["fileChanges"]
    assert "Assets/CleanPluginTarget.asset.meta" in ckpt["fileChanges"]
    assert "Assets/Main.unity" in ckpt["fileChanges"]
    assert "directoryBaseline" not in ckpt

    # Later unrelated edit to BigModel.fbx must survive rollback!
    (project / "Assets" / "BigModel.fbx").write_bytes(b"LATER-UNRELATED-EDIT")
    gw.checkpoint_recovery.checkpoint_restore_prepare_handler = lambda *_a, **_k: {"ok": True}
    gw.checkpoint_recovery.checkpoint_restore_handler = lambda *_a, **_k: {"ok": True}
    restored = gw.checkpoint_recovery.restore_checkpoint({"checkpointId": ckpt["id"], "projectRoot": str(project)})
    assert restored["status"] == "restored", restored
    assert (project / "Assets" / "Main.unity").read_bytes() == original_scene
    assert (project / "Assets" / "Main.unity.meta").read_bytes() == original_scene_meta
    assert clean_asset.read_bytes() == original_clean
    assert clean_meta.read_bytes() == original_clean_meta
    assert (project / "Assets" / "BigModel.fbx").read_bytes() == b"LATER-UNRELATED-EDIT"


def test_capture_operation_single_handle_preserves_missing_unreadable_directory_and_non_ntfs_semantics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from backend.approval import operation_undo
    from backend.approval.operation_undo import capture_operation

    project = _make_unity_project(tmp_path)
    gw = AgentGateway(tmp_path / "app" / "config.json", tmp_path / "app" / "audit")
    rec = gw.checkpoint_recovery
    ckpt = rec._create_archive_checkpoint(  # noqa: SLF001
        project,
        {
            "schema": "vrcforge.checkpoint.v1",
            "id": "ckpt-single-handle",
            "createdAt": "2026-12-26T00:00:00Z",
            "targetTool": "vrcforge_scene_save",
            "restoreMode": "operation",
            "projectRoot": str(project),
        },
    )
    archive_path = Path(ckpt["archivePath"])

    # 1. Missing file must be recorded as deletion (after=None), NOT swallowed into skipped.
    (project / "Assets" / "Texture.png").unlink()
    settled_missing = capture_operation(ckpt, archive_path, rec._iter_archive_project_files)  # noqa: SLF001
    assert settled_missing["fileChanges"]["Assets/Texture.png"]["after"] is None
    assert "Assets/Texture.png" not in settled_missing.get("afterStateSkippedFiles", [])

    # 2. Sharing conflict / unreadable file must go into afterStateSkippedFiles, NOT deletion.
    real_stable_key = operation_undo.stable_key

    def sharing_violation(path: Path):
        if path.name == "BigModel.fbx":
            raise PermissionError(13, "sharing violation")
        return real_stable_key(path)

    monkeypatch.setattr(operation_undo, "stable_key", sharing_violation)
    settled_locked = capture_operation(ckpt, archive_path, rec._iter_archive_project_files)  # noqa: SLF001
    assert "Assets/BigModel.fbx" in settled_locked.get("afterStateSkippedFiles", [])
    assert "Assets/BigModel.fbx" not in settled_locked["fileChanges"]

    # 3. Non-NTFS (stable_key returns None) must still hash via shell_current_file and detect content edits.
    monkeypatch.setattr(operation_undo, "stable_key", lambda _path: None)
    (project / "Assets" / "Main.unity").write_text("edited-on-non-ntfs\n", encoding="utf-8")
    settled_non_ntfs = capture_operation(ckpt, archive_path, rec._iter_archive_project_files)  # noqa: SLF001
    assert "Assets/Main.unity" in settled_non_ntfs["fileChanges"]
    assert settled_non_ntfs["fileChanges"]["Assets/Main.unity"]["after"] is not None

    # 4. File replaced by directory must land in afterStateSkippedFiles (not treated as deletion).
    monkeypatch.setattr(operation_undo, "stable_key", real_stable_key)
    mat_path = project / "Assets" / "Materials" / "Shirt.mat"
    mat_path.unlink()
    mat_path.mkdir()
    settled_dir = capture_operation(ckpt, archive_path, rec._iter_archive_project_files)  # noqa: SLF001
    assert "Assets/Materials/Shirt.mat" in settled_dir.get("afterStateSkippedFiles", [])
    assert "Assets/Materials/Shirt.mat" not in settled_dir["fileChanges"]

