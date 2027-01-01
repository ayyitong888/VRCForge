"""Unity checkpoint preparation, reload and scene rollback."""
from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from agent_completion_verifier import UnityConsoleCompletionVerifier
from backend.common.redaction import _bounded_dashboard_cause
from backend.common.values import ensure_dict, normalize_string_list
from backend.unity import backup, core_install, editor as unity_editor
from backend.unity.approved_writes import normalize_unity_checkpoint_result
from backend.workspace import processes as workspace_processes
from backend.workspace.connection import build_agent_connection_request
from dashboard_api_models import ConnectionRequest
from unity_mcp_core_client import (
    UnityMcpCoreClient,
    UnityMcpCoreError,
    get_cached_session_token,
    load_unity_mcp_core_connection,
)
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp
from wardrobe_outfit_workflow_service import finalize_add_modular_avatar_component_verification


UNITY_CONSOLE_COMPLETION_VERIFIER: UnityConsoleCompletionVerifier
load_dashboard_settings: Callable[[ConnectionRequest], Settings]


CHECKPOINT_RELOAD_CALL_TIMEOUT_SECONDS = 20
CHECKPOINT_RELOAD_READY_TIMEOUT_SECONDS = 70
CHECKPOINT_RELOAD_READY_POLL_SECONDS = 0.5
CHECKPOINT_RELOAD_CONNECTION_CLOSED_ERROR = "Unity MCP Core connection closed unexpectedly."


def prepare_persisted_scene_console_verification(arguments: dict[str, Any]) -> dict[str, Any]:
    return UNITY_CONSOLE_COMPLETION_VERIFIER.capture_baseline(
        "persisted_scene_write_console",
        arguments,
    )


def finalize_persisted_scene_console_verification(
    arguments: dict[str, Any],
    baseline: dict[str, Any],
    result: Any,
) -> dict[str, Any]:
    return UNITY_CONSOLE_COMPLETION_VERIFIER.finalize(
        "persisted_scene_write_console",
        arguments,
        baseline,
        result,
    )


def finalize_add_modular_avatar_component_verification_sync(
    arguments: dict[str, Any],
    _baseline: dict[str, Any],
    result: Any,
) -> dict[str, Any]:
    return finalize_add_modular_avatar_component_verification(
        arguments,
        result,
        backup.inspect_modular_avatar_component_sync,
        unity_editor.read_component_property_sync,
    )


def prepare_unity_checkpoint_sync(project_root: Path, checkpoint_asset_paths: list[str] | None = None, *, checkpoint_files: list[str] | None = None) -> dict[str, Any]:
    # None is an explicit request for the Core's established full-project
    # snapshot mode. An empty list remains an invalid exact-file scope.
    if checkpoint_files is not None and not checkpoint_files:
        return {"ok": False, "blocking": True, "code": "checkpoint_scope_unresolved",
                "error": "The approved write did not establish an exact checkpoint file scope.",
                "mutationStarted": False, "saved": False}
    try:
        core_info = UnityMcpCoreClient(project_root, timeout_seconds=3.0).core_info()
    except Exception as exc:
        return {"ok": False, "blocking": True, "code": "checkpoint_core_capability_unavailable",
                "error": str(exc), "mutationStarted": False, "saved": False}
    if core_info.get("checkpointPrepareSavesDirtyAssets") is not False:
        return {"ok": False, "blocking": True, "code": "checkpoint_core_upgrade_required",
                "error": "Install and load the current Core before preparing a non-saving checkpoint.",
                "mutationStarted": False, "saved": False}
    settings = load_dashboard_settings(build_agent_connection_request({}))
    settings.unity_mcp_timeout_seconds = max(int(settings.unity_mcp_timeout_seconds or 30), 180)
    result = invoke_unity_mcp(
        settings,
        "vrc_prepare_checkpoint",
        {"projectPath": str(project_root), **({"checkpointAssetPaths": checkpoint_asset_paths} if checkpoint_asset_paths is not None else {}), **({"checkpointFiles": checkpoint_files} if checkpoint_files is not None else {})},
        execution_context={"lane": "app_safety_control"},
        preserve_tool_error=True,
    )
    return normalize_unity_checkpoint_result(result, project_root)


def persist_checkpoint_open_scenes_sync(project_root: Path, scene_name_stem: str) -> dict[str, Any]:
    """Persist the open scene baseline for a write already admitted by the Gateway."""
    if workspace_processes._unity_editor_process_state(project_root) == "closed":
        return {"ok": True, "phase": "no_open_editor", "savedScenes": []}
    settings = load_dashboard_settings(build_agent_connection_request({}))
    settings.unity_mcp_timeout_seconds = max(int(settings.unity_mcp_timeout_seconds or 30), 180)
    try:
        result = invoke_unity_mcp(
            settings, "vrc_prepare_checkpoint",
            {"projectPath": str(project_root), "persistOpenScenes": True, "sceneNameStem": scene_name_stem},
            execution_context={"lane": "app_safety_control"},
            preserve_tool_error=True,
        )
        prepared = normalize_unity_checkpoint_result(result, project_root)
    except Exception as exc:
        prepared = {"ok": False, "code": "checkpoint_scene_save_failed", "error": str(exc)}
    if prepared.get("ok") is True:
        if prepared.get("phase") == "persist_open_scenes" and isinstance(prepared.get("savedScenes"), list):
            return prepared
        return {"ok": False, "code": "checkpoint_scene_persist_core_upgrade_required",
                "error": "Unity Core did not confirm it saved the open scene baseline. Load the current Core and retry."}
    return prepared


def _checkpoint_restore_editor_is_definitely_closed(project_root: Path) -> bool:
    return workspace_processes._unity_editor_process_state(project_root) == "closed"


def prepare_unity_checkpoint_restore_sync(project_root: Path, *, checkpoint_files: list[str] | None = None, **recovery_options: Any) -> dict[str, Any]:
    capture_evidence_only = recovery_options.pop("capture_evidence_only", False)
    if recovery_options or type(capture_evidence_only) is not bool:
        raise TypeError("Unsupported checkpoint recovery evidence options.")
    if capture_evidence_only:
        if not checkpoint_files:
            return {"ok": False, "error": "Exact checkpoint files are required for recovery evidence.",
                    "code": "recovery_evidence_scope_missing", "mutationStarted": False}
        settings = load_dashboard_settings(build_agent_connection_request({}))
        settings.unity_mcp_timeout_seconds = CHECKPOINT_RELOAD_CALL_TIMEOUT_SECONDS
        settings.unity_mcp_retries = 0
        result = invoke_unity_mcp(
            settings,
            "vrc_prepare_checkpoint",
            {"projectPath": str(project_root), "checkpointFiles": checkpoint_files,
             "recoveryEvidenceOnly": True},
            execution_context={"lane": "app_safety_control"},
            preserve_tool_error=True,
        )
        return normalize_unity_checkpoint_result(result, project_root)

    def disk_only_result() -> dict[str, Any]:
        return {"ok": True, "projectPath": str(project_root),
                "status": "editor_closed_disk_only", "restoreMode": "disk_only",
                "scenes": [], "activeScenePath": "", "editorReloaded": False,
                "readbackVerified": False, "editorReopenRequired": True,
                "message": "No Unity Editor process is using this project; restore can proceed on disk. Reopen Unity afterward to reimport and verify."}

    settings = load_dashboard_settings(build_agent_connection_request({}))
    settings.unity_mcp_timeout_seconds = min(
        max(int(settings.unity_mcp_timeout_seconds or 30), 1),
        CHECKPOINT_RELOAD_CALL_TIMEOUT_SECONDS,
    )
    settings.unity_mcp_retries = 1
    try:
        result = invoke_unity_mcp(
            settings,
            "vrc_reload_after_checkpoint_restore",
            {
                "projectPath": str(project_root),
                "phase": "prepare_restore",
                **({"checkpointFiles": checkpoint_files} if checkpoint_files is not None else {}),
            },
            execution_context={"lane": "app_safety_control"},
            preserve_tool_error=True,
        )
    except Exception:
        if _checkpoint_restore_editor_is_definitely_closed(project_root):
            return disk_only_result()
        raise
    normalized = normalize_unity_checkpoint_result(result, project_root)
    if normalized.get("ok") is True or not _checkpoint_restore_editor_is_definitely_closed(project_root):
        return normalized
    return disk_only_result()


def _checkpoint_reload_connection_closed(error: BaseException) -> bool:
    current: BaseException | None = error
    visited: set[int] = set()
    while current is not None and id(current) not in visited:
        visited.add(id(current))
        if (
            isinstance(current, UnityMcpCoreError)
            and str(current) == CHECKPOINT_RELOAD_CONNECTION_CLOSED_ERROR
        ):
            return True
        current = current.__cause__ or current.__context__
    return False


def _wait_for_checkpoint_reload_ready(
    project_root: Path,
    previous_connection: Any,
    *,
    require_new_instance: bool,
    timeout_seconds: float = CHECKPOINT_RELOAD_READY_TIMEOUT_SECONDS,
    poll_seconds: float = CHECKPOINT_RELOAD_READY_POLL_SECONDS,
) -> dict[str, Any]:
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    while time.monotonic() < deadline:
        try:
            current = load_unity_mcp_core_connection(project_root)
            same_process = previous_connection is None or (
                current.process_id == previous_connection.process_id
                and current.project_id == previous_connection.project_id
            )
            domain_reload_observed = bool(
                previous_connection is not None
                and current.instance_id != previous_connection.instance_id
            )
            if same_process and (domain_reload_observed or not require_new_instance):
                remaining = max(1.0, deadline - time.monotonic())
                core_client = UnityMcpCoreClient(
                    project_root,
                    timeout_seconds=min(3.0, remaining),
                )
                core_client.core_info()
                main_thread_read = core_client.call_tool(
                    "vrc_get_compile_errors",
                    {"maxErrors": 1},
                )
                if not isinstance(main_thread_read, dict) or main_thread_read.get("isError") is True:
                    raise UnityMcpCoreError("Unity MCP Core main-thread read is not ready.")
                compile_diagnostics = core_install._compile_snapshot_payload(main_thread_read)
                if compile_diagnostics and compile_diagnostics.get("isCompiling") is True:
                    raise UnityMcpCoreError("Unity Editor compilation is still running.")
                return {
                    "ok": True,
                    "projectPath": str(project_root),
                    "coreReady": True,
                    "mainThreadReadVerified": True,
                    "domainReloadObserved": domain_reload_observed,
                    **({"compileDiagnostics": compile_diagnostics} if compile_diagnostics else {}),
                }
        except (OSError, UnityMcpCoreError):
            pass
        remaining = deadline - time.monotonic()
        if remaining > 0:
            time.sleep(min(max(0.0, poll_seconds), remaining))
    return {
        "ok": False,
        "error": "Unity MCP Core did not become ready after checkpoint restore.",
    }


def _wait_for_reloaded_unity_core(
    project_root: Path,
    previous_connection: Any,
    *,
    timeout_seconds: float = CHECKPOINT_RELOAD_READY_TIMEOUT_SECONDS,
    poll_seconds: float = CHECKPOINT_RELOAD_READY_POLL_SECONDS,
) -> dict[str, Any]:
    return _wait_for_checkpoint_reload_ready(
        project_root,
        previous_connection,
        require_new_instance=True,
        timeout_seconds=timeout_seconds,
        poll_seconds=poll_seconds,
    )


def reload_unity_checkpoint_sync(
    project_root: Path,
    restore_prepare: dict[str, Any] | None = None,
) -> dict[str, Any]:
    def disk_only_result() -> dict[str, Any]:
        return {"ok": True, "projectPath": str(project_root),
                "status": "editor_closed_disk_only", "editorReloaded": False,
                "readbackVerified": False, "editorReopenRequired": True,
                "message": "The Unity Editor remains closed; no Core reload or readback was attempted. Reopen this project to reimport and verify the restored files."}

    try:
        previous_connection = load_unity_mcp_core_connection(project_root)
    except UnityMcpCoreError:
        previous_connection = None
    settings = load_dashboard_settings(build_agent_connection_request({}))
    settings.unity_mcp_timeout_seconds = min(
        max(int(settings.unity_mcp_timeout_seconds or 30), 1),
        CHECKPOINT_RELOAD_CALL_TIMEOUT_SECONDS,
    )
    settings.unity_mcp_retries = 1

    def with_asset_identities(reload: dict[str, Any]) -> dict[str, Any]:
        paths = ensure_dict(restore_prepare).get("restoreAssetPaths")
        if not paths or not reload.get("coreReady") or not reload.get("mainThreadReadVerified"):
            return reload
        # Refresh can replace the Core. Read from the ready editor, never from the pre-reload session.
        try:
            observed = invoke_unity_mcp(
                settings, "vrc_prepare_checkpoint",
                {"projectPath": str(project_root), "checkpointFiles": paths, "readAssetIdentitiesOnly": True},
                execution_context={"lane": "app_safety_control"}, preserve_tool_error=True,
            )
            receipt = normalize_unity_checkpoint_result(observed, project_root)
            if receipt.get("ok") and isinstance(receipt.get("assetIdentities"), dict):
                return {**reload, "assetIdentities": receipt["assetIdentities"]}
            reason = receipt.get("error") or "Unity did not return asset identities."
        except (UnityMcpError, UnityMcpCoreError, OSError) as exc:
            reason = str(exc)
        return {**reload, "assetIdentityReadError": reason}

    try:
        prepared_scenes_raw = ensure_dict(restore_prepare).get("scenes")
        prepared_scenes = normalize_string_list(
            prepared_scenes_raw if isinstance(prepared_scenes_raw, list) else []
        )
        active_scene_path = str(ensure_dict(restore_prepare).get("activeScenePath") or "").strip()
        changed_restore_files = [
            *normalize_string_list(ensure_dict(restore_prepare).get("restoredFiles")),
            *normalize_string_list(ensure_dict(restore_prepare).get("deletedFiles")),
        ]
        refresh_assets = ensure_dict(restore_prepare).get("refreshAssets") is True or any(
            not str(path).replace("\\", "/").lower().endswith(".unity")
            for path in changed_restore_files
        )
        result = invoke_unity_mcp(
            settings,
            "vrc_reload_after_checkpoint_restore",
            {
                "projectPath": str(project_root),
                "phase": "reload",
                "scenePaths": prepared_scenes,
                "activeScenePath": active_scene_path,
                "refreshAssets": refresh_assets,
                **({"restoredAssetPaths": normalize_string_list(ensure_dict(restore_prepare).get("restoredFiles"))} if ensure_dict(restore_prepare).get("checkpointFiles") and not ensure_dict(restore_prepare).get("deletedFiles") else {}),
                **({"assetBaseline": ensure_dict(restore_prepare)["assetBaseline"]} if "assetBaseline" in ensure_dict(restore_prepare) else {}),
            },
            execution_context={"lane": "app_safety_control"},
            preserve_tool_error=True,
        )
    except UnityMcpError as exc:
        if previous_connection is not None and _checkpoint_reload_connection_closed(exc):
            readiness = _wait_for_reloaded_unity_core(project_root, previous_connection)
            if readiness.get("ok") is True:
                return with_asset_identities(readiness)
            if _checkpoint_restore_editor_is_definitely_closed(project_root):
                return disk_only_result()
            return readiness
        if _checkpoint_restore_editor_is_definitely_closed(project_root):
            return disk_only_result()
        return {
            "ok": False,
            "error": "Unity did not confirm the checkpoint reload command.",
            "failureCause": _bounded_dashboard_cause("checkpoint_reload_transport", exc),
            "commitState": "unknown",
            "checkpointRecoveryRequired": True,
        }
    normalized = normalize_unity_checkpoint_result(result, project_root)
    if normalized.get("ok") is not True:
        return normalized if not _checkpoint_restore_editor_is_definitely_closed(project_root) else disk_only_result()
    readiness = _wait_for_checkpoint_reload_ready(
        project_root,
        previous_connection,
        require_new_instance=False,
    )
    if readiness.get("ok") is not True:
        if _checkpoint_restore_editor_is_definitely_closed(project_root):
            return disk_only_result()
        return {
            **normalized,
            **readiness,
            "ok": False,
            "checkpointRecoveryRequired": True,
        }
    return with_asset_identities({**normalized, **readiness})


def rollback_unity_scene_precision_sync(
    project_root: Path,
    checkpoint: dict[str, Any],
) -> dict[str, Any]:
    """Roll back pure in-memory scene mutations via Unity SceneMutationJournal."""
    def snapshot_lost_result(message: str, *, error_code: str = "scene_snapshot_lost") -> dict[str, Any]:
        reason = "该一次性场景回滚点已被使用" if error_code == "scene_rollback_already_consumed" else "快照已丢失"
        return {
            "ok": False,
            "phase": "rollback_scene",
            "status": "not_executed",
            "reason": reason,
            "errorCode": error_code,
            "code": error_code,
            "error": message,
            "message": message,
            "what": "场景内存回滚未执行。",
            "why": message,
            "next": {"action": "follow_instruction", "instruction": "请先读回当前场景状态确认对象与属性，再决定是否重新调整。"},
            "snapshotLost": error_code == "scene_snapshot_lost",
            "partialRestore": False,
            "mutationStarted": False,
            "sceneSaved": False,
            "saved": False,
            "projectPath": str(project_root),
        }

    journal_ids = normalize_string_list(checkpoint.get("sceneMutationJournalIds"))
    single_id = str(checkpoint.get("sceneMutationJournalId") or "").strip()
    if single_id and single_id not in journal_ids:
        journal_ids.append(single_id)
    if not journal_ids:
        return snapshot_lost_result(
            "not_executed / 快照已丢失：检查点未绑定任何内存场景回滚记录，未执行回滚。"
        )
    from unity_mcp_core_client import get_cached_session_token

    expected_session_token = str(
        checkpoint.get("sessionToken")
        or checkpoint.get("coreInstanceId")
        or ensure_dict(checkpoint.get("unityPrepare")).get("sessionToken")
        or get_cached_session_token(project_root)
        or ensure_dict(checkpoint.get("unityPrepare")).get("coreInstanceId")
        or ensure_dict(ensure_dict(checkpoint.get("executionTarget")).get("editor")).get("coreInstanceId")
        or ""
    ).strip()
    request: dict[str, Any] = {
        "projectPath": str(project_root),
        "phase": "rollback_scene",
        "checkpointId": str(checkpoint.get("id") or ""),
        "expectedSessionToken": expected_session_token,
    }
    if len(journal_ids) == 1:
        request["journalEntryId"] = journal_ids[0]
    else:
        request["journalEntryIds"] = journal_ids

    if _checkpoint_restore_editor_is_definitely_closed(project_root):
        return snapshot_lost_result(
            "rollback_failed / 快照已丢失：Unity Editor 已关闭或重启，内存场景快照已丢失，未执行部分恢复。"
        )

    settings = load_dashboard_settings(build_agent_connection_request({}))
    settings.unity_mcp_timeout_seconds = min(
        max(int(settings.unity_mcp_timeout_seconds or 30), 1),
        CHECKPOINT_RELOAD_CALL_TIMEOUT_SECONDS,
    )
    settings.unity_mcp_retries = 1
    try:
        result = invoke_unity_mcp(
            settings,
            "vrc_reload_after_checkpoint_restore",
            request,
            execution_context={"lane": "app_safety_control"},
            preserve_tool_error=True,
        )
    except Exception as exc:  # noqa: BLE001
        if _checkpoint_restore_editor_is_definitely_closed(project_root):
            return snapshot_lost_result(
                "rollback_failed / 快照已丢失：Unity Editor 已关闭或重启，内存场景快照已丢失，未执行部分恢复。"
            )
        return snapshot_lost_result(
            f"rollback_failed / 快照已丢失：无法连接 Unity 内存回滚通道（{exc}），未执行部分恢复。"
        )
    normalized = normalize_unity_checkpoint_result(result, project_root)
    if normalized.get("ok") is True:
        normalized.setdefault("phase", "rollback_scene")
        normalized.setdefault("partialRestore", False)
        normalized.setdefault("snapshotLost", False)
        normalized.setdefault("sceneSaved", False)
        normalized.setdefault("saved", False)
        normalized.setdefault("persistenceState", "in_memory")
        normalized.setdefault("sceneSaveNotice", "改动在内存里，场景还没保存")
        return normalized
    if _checkpoint_restore_editor_is_definitely_closed(project_root):
        return snapshot_lost_result(
            "not_executed / 快照已丢失：Unity Editor 已关闭或重启，内存场景快照已丢失，未执行回滚。"
        )
    error_code = str(normalized.get("errorCode") or normalized.get("code") or "scene_snapshot_lost")
    partial_restore = bool(normalized.get("partialRestore", False))
    mutation_started = bool(normalized.get("mutationStarted", False))
    rollback_started = partial_restore or mutation_started
    status = "rollback_failed" if rollback_started else "not_executed"
    reason = str(
        normalized.get("reason")
        or (
            "回滚中途异常，场景状态不确定"
            if rollback_started
            else "该一次性场景回滚点已被使用"
            if error_code == "scene_rollback_already_consumed"
            else "快照已丢失"
        )
    )
    message = str(normalized.get("error") or normalized.get("message") or f"{status} / {reason}")
    if not rollback_started and error_code == "scene_snapshot_lost" and "快照已丢失" not in message:
        message = f"not_executed / 快照已丢失：{message}"
    return {
        **normalized,
        "ok": False,
        "phase": "rollback_scene",
        "status": status,
        "reason": reason,
        "errorCode": error_code,
        "code": error_code,
        "error": message,
        "message": message,
        "what": str(normalized.get("what") or ("场景内存回滚中途失败。" if rollback_started else "场景内存回滚未执行。")),
        "why": str(normalized.get("why") or message),
        "next": normalized.get("next") or {
            "action": "follow_instruction",
            "instruction": "请先读回当前场景状态确认对象与属性，再决定后续操作。",
        },
        "snapshotLost": bool(normalized.get("snapshotLost", not rollback_started and error_code == "scene_snapshot_lost")),
        "partialRestore": partial_restore,
        "mutationStarted": mutation_started,
        "sceneSaved": False,
        "saved": False,
    }


def _resolve_scene_precision_session_token(
    project_root: Path,
    editor: dict[str, Any] | None = None,
    prepared: dict[str, Any] | None = None,
) -> str:
    editor_map = ensure_dict(editor)
    prepared_map = ensure_dict(prepared)
    return str(
        editor_map.get("sessionToken")
        or prepared_map.get("sessionToken")
        or get_cached_session_token(project_root)
        or editor_map.get("coreInstanceId")
        or ""
    )
