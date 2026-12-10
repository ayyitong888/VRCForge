from __future__ import annotations
from backend.unity import write_contract
from backend.unity import approved_writes, checkpoint_footprint

from backend.unity import asset_previews

import json
from pathlib import Path

import pytest

from backend.common import values as backend_values
from backend.host import composition
from scene_asset_save import (
    APPROVAL_SCHEMA,
    OPERATION,
    RESULT_SCHEMA,
    TOOL_NAME,
    SceneAssetSaveError,
    bind_authoritative_preview,
    build_wrapper_arguments,
    validate_apply_result,
)
from authoritative_unity_writes import (
    AuthoritativeUnityWriteError,
    prepare_authoritative_unity_write,
)


def preview_payload(project: Path) -> dict[str, object]:
    payload: dict[str, object] = {
        "schema": RESULT_SCHEMA,
        "operation": OPERATION,
        "ok": True,
        "preview": True,
        "verified": True,
        "changed": False,
        "saved": False,
        "mutationCount": 0,
        "mutationStarted": False,
        "commitState": "not_started",
        "checkpointRestoreRequired": False,
        "projectPath": project.as_posix(),
        "scenePath": "Assets/AvatarAssembly.unity",
        "sceneHandle": 7,
        "sceneName": "Untitled",
        "sceneWasDirty": True,
        "rootObjectCount": 2,
        "sceneRevision": 3,
        "sceneRevisionEpoch": "e" * 32,
        "sceneLifetime": "l" * 32,
        "saveScope": "scene_and_approved_assets",
        "targetExists": False,
        "targetMetaExists": False,
    }
    return payload


def prepared_request(project: Path) -> tuple[dict, dict]:
    wrapper = build_wrapper_arguments(
        {
            "projectPath": str(project),
            "scenePath": "Assets/AvatarAssembly.unity",
        }
    )
    return bind_authoritative_preview(wrapper, preview_payload(project))


def apply_payload(prepared: dict) -> dict[str, object]:
    arguments = prepared["arguments"]
    return {
        "schema": RESULT_SCHEMA,
        "operation": OPERATION,
        "ok": True,
        "preview": False,
        "verified": True,
        "changed": True,
        "saved": True,
        "mutationCount": 1,
        "mutationStarted": True,
        "commitState": "committed",
        "checkpointRestoreRequired": False,
        "scenePath": arguments["scenePath"],
        "sceneGuid": "b" * 32,
        "sceneHandle": 7,
        "sceneRevision": arguments["expectedSceneRevision"],
        "sceneRevisionEpoch": arguments["expectedSceneRevisionEpoch"],
        "sceneLifetime": arguments["expectedSceneLifetime"],
        "saveScope": "scene_and_approved_assets",
        "sceneFileIdentity": "d" * 64,
        "sceneFileDigest": "e" * 64,
        "sceneMetaIdentity": "f" * 64,
    }


def test_preview_binds_exact_unsaved_scene_and_create_new_destination(tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    prepared, approval = prepared_request(tmp_path)

    assert prepared["toolName"] == TOOL_NAME
    assert prepared["arguments"] == {
        "scenePath": "Assets/AvatarAssembly.unity",
        "preview": False,
        "previewSceneHandle": 7,
        "expectedProjectPath": str(tmp_path.resolve()),
        "expectedSceneHandle": 7,
        "expectedSceneRevision": 3,
        "expectedSceneRevisionEpoch": "e" * 32,
        "expectedSceneLifetime": "l" * 32,
    }
    assert approval["schema"] == APPROVAL_SCHEMA
    assert "previewDigest" not in approval and "dirtyAssetPaths" not in approval
    assert approval["createNew"] is True
    assert approval["overwrite"] is False


@pytest.mark.parametrize("save_all", [False, True])
def test_scene_save_uses_approved_dirty_assets_without_audit(tmp_path, monkeypatch, save_all):
    from approved_unity_execution import bind_approved_unity_execution, create_approved_unity_execution_plan

    (tmp_path / "Assets").mkdir()
    prepared, _ = prepared_request(tmp_path)
    payload = apply_payload(prepared)
    rows = [
        {"guid": "a" * 32, "path": "Assets/example.asset"},
        {"guid": "b" * 32, "path": "Packages/example.local/editable.asset"},
        {"guid": "c" * 32, "path": "Packages/example.embedded/editable.asset"},
        {"guid": "d" * 32, "path": "Packages/example.managed/protected.asset", "reason": "VPM"},
        {"guid": "e" * 32, "path": "Packages/example.registry/protected.asset", "reason": "Registry"},
    ]
    facts = {**preview_payload(tmp_path), "dirtyAssets": rows}
    payload["remainingDirtyAssets"] = rows[-2:]
    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", lambda *args: facts)
    wrapper = build_wrapper_arguments({"projectPath": str(tmp_path), "scenePath": facts["scenePath"],
                                       "saveProjectAssets": save_all, "targetAssetGuids": [rows[1]["guid"], rows[-1]["guid"]]})
    bound, card = approved_writes.prepare_unity_mcp_write_request(wrapper, None)
    selected = rows[:3] if save_all else rows[1:2]
    assert card["assetsToSave"] == selected
    assert card["assetsLeftUnsaved"] == [row for row in rows if row not in selected]
    assert card["skippedProtectedAssets"] == rows[-2:]
    guids = [row["guid"] for row in selected]
    assert bound["arguments"]["targetAssetGuids"] == guids
    facts["dirtyAssets"] = []
    assert checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, bound)["ok"]
    assert bound["arguments"]["targetAssetGuids"] == guids
    replay = backend_values.McpResult(exit_code=0, stdout="", stderr="", payload={"data": payload})
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", lambda *args, **kwargs: replay)
    plan = create_approved_unity_execution_plan(
        {"lane": "approved_write", "projectRoot": str(tmp_path), "sessionId": "this-session",
         "targetTool": "vrcforge_save_new_scene", "approvalId": "current", "checkpointId": "current"},
        [(TOOL_NAME, prepared["arguments"])],
    )
    with bind_approved_unity_execution(plan):
        result = approved_writes.unity_mcp_write_sync(prepared)
    assets = result["remainingDirtyAssets"]
    assert assets == result["readback"]["remainingDirtyAssets"]
    assert assets == result["result"]["payload"]["data"]["remainingDirtyAssets"]
    assert assets == payload["remainingDirtyAssets"]
    assert result["readback"]["remainingDirtyAssetCount"] == 2
    assert result["ok"] is True and result["sceneVerified"] is True
    assert result["skippedProtectedAssets"] == rows[-2:]
    assert "受保护资产" in result["summary"]
    assert "未落盘" not in result["summary"]


def test_preview_accepts_unity_owned_signed_scene_handle(tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    wrapper = build_wrapper_arguments(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}
    )
    payload = preview_payload(tmp_path)
    payload["sceneHandle"] = -1

    _prepared, approval = bind_authoritative_preview(wrapper, payload)

    assert approval["sceneHandle"] == -1


@pytest.mark.parametrize("field", ["sceneRevision", "sceneRevisionEpoch", "sceneLifetime"])
def test_new_scene_preview_requires_event_revision_binding(tmp_path: Path, field: str) -> None:
    (tmp_path / "Assets").mkdir()
    wrapper = build_wrapper_arguments(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}
    )
    payload = preview_payload(tmp_path)
    payload[field] = None
    with pytest.raises(SceneAssetSaveError):
        bind_authoritative_preview(wrapper, payload)


@pytest.mark.parametrize("legacy", [False, True])
def test_gateway_retains_partial_scene_save_and_failed_asset(tmp_path, monkeypatch, legacy):
    from agent_tool_result_contract import normalize_agent_tool_result
    from external_tool_result_contract import build_external_tool_error

    (tmp_path / "Assets").mkdir()
    prepared, _ = prepared_request(tmp_path)
    data = apply_payload(prepared)
    failed_asset = {"path": "Packages/example.registry/failed.aar", "guid": "c" * 32, "error": "file could not be written"}
    protected_asset = {"path": "Packages/example.managed/protected.asset", "guid": "d" * 32, "reason": "VPM"}
    unattempted = {"path": "Assets/after.asset", "guid": "e" * 32, "status": "stopped_after_error", "reason": "stopped after error"}
    failed_dirty = {"path": failed_asset["path"], "guid": failed_asset["guid"]}
    if legacy:
        failed_asset.pop("guid")
        failed_dirty["reason"] = "current package protection"
    data.update(status="partial", verified=False, assetSaveErrors=[failed_asset], savedAssets=[],
                remainingDirtyAssets=[failed_dirty, protected_asset])
    if not legacy:
        data.update(changed=False, mutationStarted=True, requestMayHaveCommitted=True, commitState="unknown",
                    sceneSaved=False, sceneVerified=True, skippedProtectedAssets=[protected_asset],
                    unattemptedAssets=[unattempted])
    response = backend_values.McpResult(exit_code=1, stdout="", stderr="", payload={"isError": True,
        "structuredContent": {"success": False, "code": "asset_save_unverified", "data": data}})
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", lambda *args, **kwargs: response)
    result = approved_writes.unity_mcp_write_sync(prepared)
    assert result["assetSaveErrors"] == [failed_asset]
    assert result["skippedProtectedAssets"] == [protected_asset]
    assert result["unattemptedAssets"] == ([] if legacy else [unattempted])
    assert result["readback"]["sceneGuid"] == data["sceneGuid"]
    assert result["readback"]["sceneVerified"] is True
    assert result["writeOccurred"] is (True if legacy else None) and result["verified"] is False
    assert normalize_agent_tool_result(result, write=True, fallback_summary="save")["status"] == "partial"
    assert build_external_tool_error(raw_result=result, operation_kind="write")["status"] == "partial"


def test_gateway_projects_scene_readback_failure_after_a_known_write(tmp_path, monkeypatch):
    from agent_tool_result_contract import normalize_agent_tool_result
    from external_tool_result_contract import build_external_tool_error

    (tmp_path / "Assets").mkdir()
    prepared, _ = prepared_request(tmp_path)
    raw = {"status": "partial", "changed": True, "mutationStarted": True, "committed": True,
           "writeOccurred": True, "commitState": "committed", "verified": False,
           "what": "保存场景后未能完成验证。", "why": "场景已写入，保存后的场景读回失败。",
           "next": {"action": "follow_instruction", "instruction": "读取当前打开场景的路径和层级。"},
           "scenePath": prepared["arguments"]["scenePath"], "remainingDirtyAssets": [], "savedAssets": []}
    response = backend_values.McpResult(exit_code=1, stdout="", stderr="", payload={"isError": True,
        "structuredContent": {"success": False, "code": "scene_readback_failed", "data": raw}})
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", lambda *args, **kwargs: response)
    result = approved_writes.unity_mcp_write_sync(prepared)
    assert result["writeOccurred"] is True and result["readbackVerified"] is False
    assert result["sceneVerified"] is False
    for receipt in (result, normalize_agent_tool_result(result, write=True, fallback_summary="save"),
                    build_external_tool_error(raw_result=result, operation_kind="write")):
        assert receipt["status"] == "partial"
        assert "读回失败" in receipt["why"]
        assert receipt["next"]


def test_authoritative_preview_failure_reports_exact_contract_reason(tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    wrapper = build_wrapper_arguments(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}
    )
    payload = preview_payload(tmp_path)
    payload["targetExists"] = True

    with pytest.raises(
        AuthoritativeUnityWriteError,
        match="Reason: New scene preview did not prove CreateNew destination absence",
    ):
        prepare_authoritative_unity_write(wrapper, None, lambda _tool, _args: payload)


def test_checkpoint_keeps_approved_scene_handle_and_reports_target_change(tmp_path: Path, monkeypatch) -> None:
    from backend.approval.transactions import _checkpoint_failure_result
    from external_tool_result_contract import build_external_tool_error

    (tmp_path / "Assets").mkdir()
    calls = []
    replies = iter([
        preview_payload(tmp_path),
        {"isError": True, "structuredContent": {
            "code": "target_changed", "success": False, "message": "The active scene changed.",
            "data": {"status": "not_executed", "reason": "target_changed", "mutationStarted": False},
        }},
    ])

    def replay_core(_params, tool, arguments):
        calls.append((tool, dict(arguments)))
        return next(replies)

    monkeypatch.setattr(asset_previews, "_invoke_authoritative_unity_preview", replay_core)
    prepared, _ = approved_writes.prepare_save_new_scene_request(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}, None
    )
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, prepared)
    assert len(calls) == 1 and calls[0][0] == TOOL_NAME
    assert "previewSceneHandle" not in calls[0][1]
    assert prepared["arguments"]["previewSceneHandle"] == 7
    assert result["ok"] is True and result["mode"] == "approved_checkpoint_scope"


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("targetExists", True),
        ("targetMetaExists", True),
        ("scenePath", "Assets/Changed.unity"),
    ],
)
def test_preview_rejects_destination_or_scene_drift(
    tmp_path: Path,
    field: str,
    value: object,
) -> None:
    (tmp_path / "Assets").mkdir()
    wrapper = build_wrapper_arguments(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}
    )
    payload = preview_payload(tmp_path)
    payload[field] = value
    with pytest.raises(SceneAssetSaveError):
        bind_authoritative_preview(wrapper, payload)


def test_apply_receipt_requires_exact_committed_readback(tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    prepared, _approval = prepared_request(tmp_path)
    payload = apply_payload(prepared)
    assert validate_apply_result(prepared["arguments"], payload) == payload

    changed = dict(payload)
    changed["commitState"] = "unknown"
    with pytest.raises(SceneAssetSaveError):
        validate_apply_result(prepared["arguments"], changed)


def test_external_facade_is_medium_risk_checkpointed_and_uses_one_core_write() -> None:
    handler = composition.AGENT_GATEWAY._write_handlers["vrcforge_save_new_scene"]
    assert handler.risk_level == "medium"
    assert handler.request_preparer is approved_writes.prepare_save_new_scene_request
    assert handler.checkpoint_prepare_handler is checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is approved_writes.build_unity_mcp_write_execution_plan
    assert "when-to-use:" in handler.description
    assert "when-NOT-to-use:" in handler.description
    assert "Negative example:" in handler.description
    assert "vrcforge_save_new_scene" in write_contract.VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS
    assert TOOL_NAME in write_contract.VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST


def test_unity_source_saves_existing_unsaved_scene_without_replacing_it() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "SaveNewSceneTool.cs"
    ).read_text(encoding="utf-8-sig")
    assert 'toolId: "vrc_save_new_scene"' in source
    assert "NewSceneSaveAssets.SaveScene(snapshot.Scene, snapshot.ScenePath)" in source
    assert "EditorSceneManager.SaveScene(scene, path, false)" in source
    first_tool = source[source.index("public static class SaveNewSceneTool"):source.index("public static class SaveCurrentSceneTool")]
    assert "AssetDatabase.SaveAssets();" not in first_tool
    assert 'saveScope = "scene_and_approved_assets"' in first_tool
    assert "NewScene(" not in source
    assert "AssetDatabase.DeleteAsset" not in source
    assert "AssetOrMetaExists" in source
    assert "Exactly one active project scene" in source
    assert "checkpointRestoreRequired" in source
    assert "ObjectChangeEvents.changesPublished" in source
    assert "Undo.postprocessModifications" in source
    assert "Undo.undoRedoPerformed" in source
    assert "sceneDirtied" not in source


def test_scene_save_as_rejects_missing_parent_before_mutation_and_rechecks_apply() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "Stage1SceneTools.cs"
    ).read_text(encoding="utf-8-sig")
    save_tool = source[
        source.index("public static class SceneSaveTool"):
        source.index("public static class SceneTransitionTool")
    ]
    preview_boundary = save_tool.index('if (preview)')
    apply_mutation = save_tool.index("mutationStarted = true;")
    scene_save_call = save_tool.index("NewSceneSaveAssets.SaveScene(scene,")
    parent_checks = [
        index for index in range(len(save_tool))
        if save_tool.startswith("RequireDestinationParentExists(destination, action)", index)
    ]

    assert parent_checks, "save_as must reject an absent destination parent"
    assert parent_checks[0] < preview_boundary, "preview must report the missing parent"
    assert any(index > preview_boundary and index < apply_mutation for index in parent_checks), (
        "apply must recheck that the destination parent still exists before mutation"
    )
    assert "Directory.Exists(parent)" in source
    assert apply_mutation < scene_save_call, "the write must remain inside the unknown-after-mutation boundary"
    assert "UnknownAfterMutation" in save_tool, "post-write failures must continue to require recovery"


def test_checkpoint_restore_refuses_to_discard_dirty_scenes() -> None:
    source = (
        Path(__file__).resolve().parents[1]
        / "Assets"
        / "VRCForge"
        / "Editor"
        / "CheckpointRecoveryTool.cs"
    ).read_text(encoding="utf-8-sig")
    start = source.index('if (string.Equals(phase, "prepare_restore"')
    end = source.index('if (!string.Equals(phase, "reload"', start)
    prepare_restore = source[start:end]
    assert ".Where(scene => scene.isDirty)" in prepare_restore
    assert "Checkpoint restore cannot discard dirty scenes." in prepare_restore
