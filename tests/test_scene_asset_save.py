from __future__ import annotations

import json
from pathlib import Path

import pytest

import dashboard_server
from scene_asset_save import (
    APPROVAL_SCHEMA,
    OPERATION,
    RESULT_SCHEMA,
    TOOL_NAME,
    SceneAssetSaveError,
    bind_authoritative_preview,
    build_wrapper_arguments,
    compute_preview_digest,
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
        "sceneHierarchyDigest": "a" * 64,
        "dirtyAssetCount": 1,
        "dirtyAssetPaths": ["Assets/Dirty.asset"],
        "dirtyAssetDigest": "1" * 64,
        "saveScope": "scene_and_approved_assets",
        "targetExists": False,
        "targetMetaExists": False,
    }
    payload["previewDigest"] = compute_preview_digest(payload)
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
        "sceneHierarchyDigest": "a" * 64,
        "dirtyAssetCount": 1,
        "dirtyAssetPaths": ["Assets/Dirty.asset"],
        "dirtyAssetDigest": "1" * 64,
        "saveScope": "scene_and_approved_assets",
        "sceneFileDigest": "c" * 64,
        "sceneFileIdentity": "d" * 64,
        "sceneMetaDigest": "e" * 64,
        "sceneMetaIdentity": "f" * 64,
        "previewDigest": "2" * 64,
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
    }
    assert approval["schema"] == APPROVAL_SCHEMA
    assert approval["createNew"] is True
    assert approval["overwrite"] is False


def test_remaining_assets_identified_only_by_writes_in_current_project_and_session(tmp_path, monkeypatch):
    from agent_tool_result_contract import normalize_agent_tool_result
    from approved_unity_execution import bind_approved_unity_execution, create_approved_unity_execution_plan

    (tmp_path / "Assets").mkdir()
    prepared, _ = prepared_request(tmp_path)
    payload = apply_payload(prepared)
    guids = {k: str(i) * 32 for i, k in enumerate(
        ("agent", "otherSession", "otherProject", "replacement", "requested", "unchanged", "dependency"), 1
    )}
    payload["remainingDirtyAssets"] = [
        {"path": f"Assets/{name}.asset", "guid": guid, "attribution": "未确认"} for name, guid in guids.items()
    ]
    audit = tmp_path / "approvals.jsonl"
    rows = []
    for name, guid in guids.items():
        observed = {"assetGuid": "a" * 32 if name == "replacement" else guid,
                    "controllerPath": f"Assets/{name}.asset"}
        if name == "dependency":
            observed = {"assetGuid": "a" * 32, "controllerPath": "Assets/Owner.asset", "reference": observed}
        outcome = normalize_agent_tool_result(
            {"ok": True, "changed": name != "unchanged", "verified": True, "committed": True,
             "mutationApplied": name != "unchanged", "readbackVerified": True, "readback": observed},
            write=True, fallback_summary="Controller edited",
        )
        rows.append({"event": "approval_created" if name == "requested" else "approval_applied", "approval": {
            "projectRoot": str(tmp_path / "elsewhere" if name == "otherProject" else tmp_path),
            "taskContext": {"sessionId": "elsewhere" if name == "otherSession" else "this-session"},
            "status": "applied", "executionId": "exec-" + name,
            "completionOutcome": outcome,
        }})
    audit.write_text("\n".join(json.dumps(row) for row in rows), encoding="utf-8")
    monkeypatch.setattr(dashboard_server.AGENT_GATEWAY, "audit_dir", tmp_path)
    facts = preview_payload(tmp_path)
    facts["dirtyAssets"] = payload["remainingDirtyAssets"]
    monkeypatch.setattr(dashboard_server, "_invoke_authoritative_unity_preview", lambda *args: facts)
    wrapper = build_wrapper_arguments({"projectPath": str(tmp_path), "scenePath": facts["scenePath"]})
    wrapper["arguments"]["targetAssetGuids"] = [guids["otherSession"]]
    with dashboard_server.AGENT_GATEWAY.resource_context("runtime:this-session"):
        bound, card = dashboard_server.prepare_unity_mcp_write_request(wrapper, None)
        assert bound["arguments"]["targetAssetGuids"] == [guids["agent"]]
        assert card["assetsToSave"][0]["receiptIds"] == ["exec-agent"]
        assert {row["guid"] for row in card["assetsLeftUnsaved"]} == set(guids.values()) - {guids["agent"]}
        facts["dirtyAssets"] = []
        check = dashboard_server.prepare_authoritative_unity_checkpoint_sync(tmp_path, bound)
        assert check["ok"] is True
        assert bound["arguments"]["targetAssetGuids"] == [guids["agent"]]
    replay = dashboard_server.McpResult(exit_code=0, stdout="", stderr="", payload={"data": payload})
    monkeypatch.setattr(dashboard_server, "invoke_unity_mcp", lambda *args, **kwargs: replay)
    plan = create_approved_unity_execution_plan(
        {"lane": "approved_write", "projectRoot": str(tmp_path), "sessionId": "this-session",
         "targetTool": "vrcforge_save_new_scene", "approvalId": "current", "checkpointId": "current"},
        [(TOOL_NAME, prepared["arguments"])],
    )
    with bind_approved_unity_execution(plan):
        result = dashboard_server.unity_mcp_write_sync(prepared)
    assets = result["remainingDirtyAssets"]
    assert assets == result["readback"]["remainingDirtyAssets"]
    assert assets == result["result"]["payload"]["data"]["remainingDirtyAssets"]
    assert assets[0] == {**payload["remainingDirtyAssets"][0], "attribution": "本会话 agent 改过", "receiptIds": ["exec-agent"]}
    assert assets[1:] == payload["remainingDirtyAssets"][1:]
    assert result["readback"]["agentModifiedRemainingCount"] == 1
    assert result["readback"]["remainingDirtyAssetCount"] == len(guids)
    assert "未落盘" in result["summary"]


def test_preview_accepts_unity_owned_signed_scene_handle(tmp_path: Path) -> None:
    (tmp_path / "Assets").mkdir()
    wrapper = build_wrapper_arguments(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}
    )
    payload = preview_payload(tmp_path)
    payload["sceneHandle"] = -1
    payload["previewDigest"] = compute_preview_digest(payload)

    _prepared, approval = bind_authoritative_preview(wrapper, payload)

    assert approval["sceneHandle"] == -1


def test_gateway_retains_partial_scene_save_and_failed_asset(tmp_path, monkeypatch):
    from agent_tool_result_contract import normalize_agent_tool_result
    from external_tool_result_contract import build_external_tool_error

    (tmp_path / "Assets").mkdir()
    prepared, _ = prepared_request(tmp_path)
    data = apply_payload(prepared)
    failed_asset = {"path": "Assets/Locked.mat", "guid": "c" * 32, "error": "file could not be written"}
    data.update(status="partial", verified=False, assetSaveErrors=[failed_asset], savedAssets=[], remainingDirtyAssets=[])
    response = dashboard_server.McpResult(exit_code=1, stdout="", stderr="", payload={"isError": True,
        "structuredContent": {"success": False, "code": "asset_save_unverified", "data": data}})
    monkeypatch.setattr(dashboard_server, "invoke_unity_mcp", lambda *args, **kwargs: response)
    result = dashboard_server.unity_mcp_write_sync(prepared)
    assert result["assetSaveErrors"] == [failed_asset]
    assert result["readback"]["sceneGuid"] == data["sceneGuid"]
    assert result["writeOccurred"] is True and result["verified"] is False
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
    response = dashboard_server.McpResult(exit_code=1, stdout="", stderr="", payload={"isError": True,
        "structuredContent": {"success": False, "code": "scene_readback_failed", "data": raw}})
    monkeypatch.setattr(dashboard_server, "invoke_unity_mcp", lambda *args, **kwargs: response)
    result = dashboard_server.unity_mcp_write_sync(prepared)
    assert result["writeOccurred"] is True and result["readbackVerified"] is False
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
    from agent_approval_transactions import _checkpoint_failure_result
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

    monkeypatch.setattr(dashboard_server, "_invoke_authoritative_unity_preview", replay_core)
    prepared, _ = dashboard_server.prepare_save_new_scene_request(
        {"projectPath": str(tmp_path), "scenePath": "Assets/AvatarAssembly.unity"}, None
    )
    result = dashboard_server.prepare_authoritative_unity_checkpoint_sync(tmp_path, prepared)
    assert len(calls) == 2
    assert calls[0][0] == calls[1][0] == TOOL_NAME
    assert "previewSceneHandle" not in calls[0][1]
    assert calls[1][1]["previewSceneHandle"] == 7
    assert result["status"] == "not_executed"
    assert result["reason"] == "target_changed"
    assert result["mutationStarted"] is False
    receipt = build_external_tool_error(
        operation_kind="write", raw_result=_checkpoint_failure_result({"unityPrepare": result})
    )
    assert receipt["status"] == "not_executed"
    assert receipt["errorCode"] == "target_changed"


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
    handler = dashboard_server.AGENT_GATEWAY._write_handlers["vrcforge_save_new_scene"]
    assert handler.risk_level == "medium"
    assert handler.request_preparer is dashboard_server.prepare_save_new_scene_request
    assert handler.checkpoint_prepare_handler is dashboard_server.prepare_authoritative_unity_checkpoint_sync
    assert handler.requires_approved_execution_context is True
    assert handler.approved_execution_plan_builder is dashboard_server.build_unity_mcp_write_execution_plan
    assert "when-to-use:" in handler.description
    assert "when-NOT-to-use:" in handler.description
    assert "Negative example:" in handler.description
    assert "vrcforge_save_new_scene" in dashboard_server.VRCFORGE_UNITY_MCP_BACKED_WRITE_TARGETS
    assert TOOL_NAME in dashboard_server.VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST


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
