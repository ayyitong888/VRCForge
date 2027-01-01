"""Unity import and refresh job workflows."""

from __future__ import annotations

import os
import re
import shutil
import time
import zipfile
from pathlib import Path
from typing import Any, Callable, Mapping

from backend.common import values as backend_values
from backend.common.values import ensure_dict_payload, sanitize_artifact_name
from backend.diagnostics.dispatch_timing import included_cost, job_wait
from backend.tools.contracts import AgentGatewayError
from backend.workspace import selection as workspace_selection
from backend.workspace.connection import build_agent_connection_request
from backend.unity.scene import external_handler_argument_rejection
from backend.unity import asset_previews, job_status
from backend.unity.import_receipts import matches_refresh
from diagnostic_logging import parse_log_timestamp
from prepared_file_imports import capture_directory, verify_directory
from prepared_shader_tuning_writes import canonical_sha256 as shader_evidence_sha256
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
from outfit_package_inspector import is_safe_archive_path, normalize_archive_name
from unity_execution_plans_scene import build_instantiate_prefab_request, build_unpack_prefab_request
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp
from unity_mcp_core_client import UnityMcpCoreClient

load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]
UNITY_IMPORT_RECONNECT_SECONDS = 45.0
UNITY_ASYNC_JOB_POLL_SECONDS = 0.25
OUTFIT_IMPORT_MAX_NESTED_UNITYPACKAGE_RATIO = 100.0


def _project_safe_backup_verification(payload: dict[str, Any]) -> None:
    """Expose Core's copied-file hash readback as the standard write receipt.

    ConsoleTools computes the source and backup hashes after every copy.  The
    external approval lane consumes the common ``verified``/``readback``
    receipt fields, so preserve the domain payload while projecting those
    already-observed facts.  A receipt is only projected when every returned
    file has a successful, matching readback.
    """
    if str(payload.get("type") or "").strip() != "vrcforge_safe_backup":
        return
    files = payload.get("files")
    if not isinstance(files, list) or not files:
        return
    verified_files: list[dict[str, Any]] = []
    for item in files:
        if not isinstance(item, dict):
            return
        source_sha = str(item.get("sha256") or "").strip().casefold()
        after_sha = str(item.get("after_sha256") or "").strip().casefold()
        if (
            str(item.get("status") or "").strip().casefold() != "succeeded"
            or item.get("after_exists") is not True
            or not source_sha
            or source_sha != after_sha
        ):
            return
        verified_files.append(
            {
                "projectRelativePath": str(item.get("project_relative_path") or "")[:512],
                "backupRelativePath": str(item.get("backup_relative_path") or "")[:512],
                "sha256": source_sha,
                "byteCount": item.get("byte_count"),
            }
        )
    payload.update(
        {
            "schema": "vrcforge.safe_backup_receipt.v1",
            "verified": True,
            "readback": {
                "backupPath": str(payload.get("backup_path") or "")[:1024],
                "files": verified_files,
                "fileCount": len(verified_files),
            },
            "verification": {
                "state": "passed",
                "checks": [
                    {
                        "kind": "safe_backup_file_hash_readback",
                        "state": "passed",
                        "fileCount": len(verified_files),
                    }
                ],
            },
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "complete",
        }
    )


def _project_safe_backup_restore_verification(payload: dict[str, Any]) -> None:
    """Project Core restore file readbacks as an explicit verified receipt."""
    if str(payload.get("type") or "").strip() != "vrcforge_safe_backup_restore":
        return
    if payload.get("confirmed") is not True or payload.get("ok") is not True:
        return
    planned = payload.get("planned")
    restored = payload.get("restored")
    skipped = payload.get("skipped")
    warnings = payload.get("warnings")
    if (
        not isinstance(planned, list)
        or not planned
        or not isinstance(restored, list)
        or len(planned) != len(restored)
        or not isinstance(skipped, list)
        or skipped
        or not isinstance(warnings, list)
        or warnings
        or str(payload.get("error") or "").strip()
    ):
        return

    def readback_rows(items: list[Any]) -> list[dict[str, Any]] | None:
        rows: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict):
                return None
            backup_sha = str(item.get("backup_sha256") or "").strip().casefold()
            after_sha = str(item.get("after_sha256") or "").strip().casefold()
            if (
                str(item.get("status") or "").strip().casefold() != "succeeded"
                or str(item.get("error") or "").strip()
                or item.get("after_exists") is not True
                or not backup_sha
                or backup_sha != after_sha
            ):
                return None
            rows.append(
                {
                    "projectRelativePath": str(item.get("project_relative_path") or "")[:512],
                    "backupRelativePath": str(item.get("backup_relative_path") or "")[:512],
                    "sha256": after_sha,
                }
            )
        return rows

    planned_rows = readback_rows(planned)
    restored_rows = readback_rows(restored)
    if planned_rows is None or restored_rows is None or planned_rows != restored_rows:
        return
    payload.update(
        {
            "schema": "vrcforge.safe_backup_restore_receipt.v1",
            "verified": True,
            "readback": {
                "backupPath": str(payload.get("backup_path") or "")[:1024],
                "files": restored_rows,
                "fileCount": len(restored_rows),
            },
            "verification": {
                "state": "passed",
                "checks": [
                    {
                        "kind": "safe_backup_restore_file_hash_readback",
                        "state": "passed",
                        "fileCount": len(restored_rows),
                    }
                ],
            },
            "mutationStarted": True,
            "mutationApplied": True,
            "committed": True,
            "commitState": "complete",
        }
    )


def instantiate_prefab_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = build_instantiate_prefab_request(params)
    asset_path, guid = request["assetPath"], request["guid"]
    if not asset_path and not guid:
        return external_handler_argument_rejection(
            tool="vrcforge_instantiate_prefab",
            operation_kind="write",
            error_code="prefab_asset_identity_required",
            error="assetPath or guid is required.",
        )
    parent_path, preview = request["parentPath"], request["preview"]
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_instantiate_prefab", request)),
        "instantiate prefab",
    )
    payload.setdefault("ok", True)
    if preview:
        payload.setdefault("status", "preview")
        payload.setdefault("mutationStarted", False)
        payload.setdefault("mutationApplied", False)
        payload.setdefault("committed", False)
        payload.setdefault("commitState", "not_started")
        payload.setdefault("persistenceState", "not_applicable")
        payload.setdefault("readbackState", "not_required")
    if not preview and payload.get("ok") is not False:
        if request.get("expectedResultPath"):
            payload["expectedResultPath"] = request["expectedResultPath"]
        emit_log("info", "prefab", "Prefab instantiated.", {"assetPath": asset_path or guid, "parentPath": parent_path})
    return payload



def prepare_unpack_prefab_request(params: dict[str, Any], _caller_preview: Any) -> tuple[dict[str, Any], Any]:
    from prefab_unpack_preview import PrefabUnpackPreviewError, prepare_unpack_prefab
    arguments = dict(params or {})
    try:
        return prepare_unpack_prefab(arguments, lambda request: asset_previews._invoke_authoritative_unity_preview(
            arguments, "vrc_unpack_prefab", request,
        ))
    except PrefabUnpackPreviewError as exc:
        error = AgentGatewayError(str(exc), status_code=409)
        if exc.raw_result is not None:
            error.raw_result = exc.raw_result
        raise error from exc



def preview_unpack_prefab_sync(params: dict[str, Any]) -> dict[str, Any]:
    _arguments, preview = prepare_unpack_prefab_request(params or {}, None)
    return {"ok": True, "preview": preview}



def unpack_prefab_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    request = build_unpack_prefab_request(params)
    go_path = request["gameObjectPath"]
    if not go_path:
        return external_handler_argument_rejection(
            tool="vrcforge_unpack_prefab",
            operation_kind="write",
            error_code="gameobject_path_required",
            error="gameObjectPath is required.",
        )
    mode, preview = request["mode"], request["preview"]
    settings = load_dashboard_settings(build_agent_connection_request(params))
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_unpack_prefab", request)),
        "unpack prefab",
    )
    payload.setdefault("ok", True)
    if not preview:
        emit_log("info", "prefab", "Prefab instance unpacked.", {"gameObjectPath": go_path, "mode": mode})
    return payload


def _prepared_import_project_identity(project_root: Path) -> dict[str, Any]:
    candidate = Path(os.path.abspath(project_root.expanduser()))
    if not _is_unity_project_root(candidate):
        raise RuntimeError("Prepared outfit import project/Assets identity is invalid.")
    try:
        project = capture_directory(candidate, label="Prepared outfit Unity project")
        assets = capture_directory(candidate / "Assets", label="Prepared outfit Unity Assets")
        packages = capture_directory(candidate / "Packages", label="Prepared outfit Unity Packages")
        project_settings = capture_directory(
            candidate / "ProjectSettings",
            label="Prepared outfit Unity ProjectSettings",
        )
    except ValueError as exc:
        raise RuntimeError(str(exc)) from exc
    return {
        "projectPath": project["path"],
        "project": project,
        "assets": assets,
        "packages": packages,
        "projectSettings": project_settings,
    }


def _require_prepared_import_evidence(expected: Any, actual: Any, label: str) -> None:
    if shader_evidence_sha256(expected) != shader_evidence_sha256(actual):
        raise RuntimeError(f"Prepared outfit import {label} drifted after approval.")


def _verify_prepared_import_project_identity(project_identity: dict[str, Any]) -> Path:
    try:
        project_root = verify_directory(project_identity["project"], label="Prepared outfit Unity project")
        verify_directory(project_identity["assets"], label="Prepared outfit Unity Assets")
        verify_directory(project_identity["packages"], label="Prepared outfit Unity Packages")
        verify_directory(project_identity["projectSettings"], label="Prepared outfit Unity ProjectSettings")
    except (KeyError, TypeError, ValueError) as exc:
        raise RuntimeError("Prepared outfit import project identity drifted after approval.") from exc
    if str(project_root) != str(project_identity.get("projectPath") or ""):
        raise RuntimeError("Prepared outfit import project path drifted after approval.")
    return project_root


def import_outfit_package_sync(params: dict[str, Any]) -> dict[str, Any]:
    del params
    raise RuntimeError(
        "Direct outfit import is disabled. Create and approve a vrcforge_import_outfit_package request so exact source, target, checkpoint, and Core calls are sealed."
    )


def _extract_unitypackage_from_zip(container_path: Path, entry_path: str, temp_root: Path) -> Path:
    if not container_path.is_file() or container_path.suffix.lower() != ".zip":
        raise AgentGatewayError(f"ZIP container does not exist: {container_path}", status_code=400)
    normalized_entry = normalize_archive_name(entry_path)
    if not normalized_entry.lower().endswith(".unitypackage") or not is_safe_archive_path(normalized_entry):
        raise AgentGatewayError("ZIP import queue entry is not a safe UnityPackage path.", status_code=400)
    with zipfile.ZipFile(container_path) as archive:
        names = {normalize_archive_name(name): name for name in archive.namelist()}
        raw_name = names.get(normalized_entry)
        if raw_name is None:
            raise AgentGatewayError(f"UnityPackage entry was not found in ZIP: {normalized_entry}", status_code=400)
        info = archive.getinfo(raw_name)
        if info.file_size > shutil.disk_usage(temp_root).free:
            raise AgentGatewayError(
                "Insufficient free space for nested UnityPackage temporary materialization.",
                status_code=507,
            )
        compression_ratio = float(info.file_size) / float(max(1, info.compress_size))
        if compression_ratio > OUTFIT_IMPORT_MAX_NESTED_UNITYPACKAGE_RATIO:
            raise AgentGatewayError("Nested UnityPackage compression ratio exceeds the import limit.", status_code=400)
        safe_name = sanitize_artifact_name(Path(normalized_entry).stem) or "package"
        target = (temp_root / f"{safe_name}_{int(time.time() * 1000)}.unitypackage").resolve()
        try:
            written = 0
            with archive.open(info) as source, target.open("wb") as destination:
                while True:
                    chunk = source.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > int(info.file_size):
                        raise AgentGatewayError(
                            "Nested UnityPackage exceeded its declared ZIP member size.",
                            status_code=400,
                        )
                    destination.write(chunk)
            if written != int(info.file_size):
                raise AgentGatewayError(
                    "Nested UnityPackage size did not match its ZIP central-directory record.",
                    status_code=400,
                )
        except Exception:
            target.unlink(missing_ok=True)
            raise
    return target


def import_unitypackage_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = params or {}
    package_path = str(params.get("unityPackagePath") or params.get("unity_package_path") or "").strip()
    if not package_path:
        return {"ok": False, "error": "unityPackagePath is required."}
    settings = load_dashboard_settings(build_agent_connection_request(params))
    settings.unity_mcp_timeout_seconds = max(int(settings.unity_mcp_timeout_seconds or 30), 300)
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_import_unitypackage", {
            "projectPath": str(params.get("projectPath") or params.get("project_path") or ""),
            "unityPackagePath": package_path,
            "interactive": False,
        })),
        "import unitypackage",
    )
    payload.setdefault("ok", True)
    return payload


def _refresh_asset_database_checkpoint_required(arguments: Mapping[str, Any]) -> bool:
    """Refresh/import discovery never implicitly saves unrelated dirty assets."""
    from jsonschema import Draft202012Validator

    schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS["vrcforge_refresh_asset_database"]
    request = {key: value for key, value in arguments.items()
               if key != "executionTarget" and not key.startswith("_vrcforge_")}
    if not Draft202012Validator(schema).is_valid(request):
        return True
    items = request.get("reimportAssets")
    if request.get("resolvePackages", False) is not False:
        return True
    return any("restoreScriptedImporterReference" in item for item in (items or []))


def build_refresh_asset_database_execution_plan(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    request = dict(params or {})
    package_resolve_timeout = max(
        5,
        min(int(request.get("packageResolveTimeoutSeconds") or 120), 300),
    )
    return [
        (
            "vrc_refresh_asset_database",
            {
                "projectPath": str(
                    request.get("projectPath") or request.get("project_path") or ""
                ),
                "resolvePackages": bool(
                    request.get("resolvePackages") or request.get("resolve_packages")
                ),
                "packageResolveTimeoutSeconds": package_resolve_timeout,
                **({"reimportAssets": request["reimportAssets"]} if "reimportAssets" in request else {}),
            },
        )
    ]


def _wait_out_unity_core_reload(call, *, write=False, ready=None):
    """Retry a project-bound read, or a refresh whose dispatch never started."""
    deadline = time.monotonic() + UNITY_IMPORT_RECONNECT_SECONDS
    while True:
        try:
            result = call()
        except UnityMcpError as exc:
            cause = exc.cause_code
            if (
                cause not in {"unity_core_starting", "unity_core_unavailable", "unity_core_connection_failed"}
                or not exc.retryable
                or (write and cause != "unity_core_starting" and exc.external_error.get("toolRoutingStarted") is not False)
                or time.monotonic() >= deadline
            ):
                raise
        else:
            if ready is None or ready(result) or time.monotonic() >= deadline:
                return result
        time.sleep(min(0.5, max(0.0, deadline - time.monotonic())))


def _refresh_assets_after_outfit_import(
    settings: Settings, arguments: dict[str, Any], progress: Callable | None = None,
) -> dict[str, Any]:
    initial = ensure_dict_payload(
        backend_values.extract_tool_result_payload(_wait_out_unity_core_reload(
            lambda: invoke_unity_mcp(settings, "vrc_refresh_asset_database", arguments),
            write=True,
        )),
        "prepared outfit import refresh",
    )
    if progress and initial.get("job_id"):
        progress(refreshJobId=initial["job_id"])
    result = poll_unity_async_job_sync(
        settings, initial, label="refresh asset database", timeout_seconds=180.0,
    )
    return _verified_refresh_job_outcome(settings, result, wait_for_reload=True)


def _read_unity_refresh_job(settings: Settings, job_id: str, *, issued_here: bool) -> dict[str, Any]:
    snapshot = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(
            settings, "vrc_poll_job", {"job_id": job_id}, preserve_tool_error=True,
        )),
        "refresh asset database job status",
    )
    job_status._require_unity_job_identity(snapshot, job_id, "vrc_poll_job", key="job_id")
    tool = snapshot.get("tool")
    error = snapshot.get("error")
    missing = isinstance(error, dict) and error.get("code") == "job_not_found"
    # Older Cores returned the typed before-snapshot without the tool name.
    before = snapshot.get("before")
    legacy_refresh = isinstance(before, dict) and isinstance(before.get("asset_path_count"), int) and bool(
        re.fullmatch(r"[0-9a-f]{64}", str(before.get("asset_path_digest") or ""))
    )
    if tool != "vrc_refresh_asset_database" and not (not tool and (issued_here or missing or legacy_refresh)):
        raise UnityMcpError("This job does not belong to the requested AssetDatabase refresh.",
                            cause_code="async_job_tool_mismatch", core_tool="vrc_poll_job")
    return snapshot


def _refresh_job_next_action(project_path: str, job_id: str) -> dict[str, Any]:
    return {"tool": "vrcforge_get_refresh_asset_database_status",
            "arguments": {"projectPath": project_path, "jobId": job_id}}


def await_import_observation(initial, read, wait, *, timeout, poll):
    """Observe a late job outside the write lane. A job alone does not verify the whole import."""
    route = initial.get("nextAction")
    if not isinstance(route, dict) or not wait(0):
        return
    args = route.get("arguments") or {}
    refresh = initial.get("assetDatabaseRefresh") or {}
    job = refresh.get("job_id") or initial.get("jobId")
    if not job or job != args.get("jobId"):
        return

    def matches(result):
        if refresh:
            return matches_refresh(result, job, args["projectPath"])
        return (result.get("jobId") == job
                and Path(result.get("projectPath") or args["projectPath"]) == Path(args["projectPath"]))

    def pending(payload):
        result = payload.get("result") or {}
        return matches(result) and (result.get("pending") is True or result.get("status") in {"queued", "running", "pending"})

    payload, expired = poll(lambda: read(route), wait, timeout=timeout, interval=UNITY_ASYNC_JOB_POLL_SECONDS,
                            is_pending=pending)
    result = payload.get("result") or {}
    if not matches(result):
        state = "unavailable"
    elif expired or pending(payload):
        state = "pending" if wait(0) else "cancelled"
    elif result.get("ok") is True and result.get("status") in {"completed", "done"}:
        state = "partial"
    else:
        state = "failed" if result.get("status") in {"failed", "error"} else "unavailable"
    yield route, payload, state


def get_refresh_asset_database_status_sync(params: dict[str, Any]) -> dict[str, Any]:
    project_path = str(params.get("projectPath") or "").strip()
    job_id = str(params.get("jobId") or "").strip().lower()
    if not project_path or not re.fullmatch(r"[0-9a-f]{32}", job_id):
        raise AgentGatewayError("The original projectPath and a 32-character hexadecimal jobId are required.", status_code=400)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    snapshot = _read_unity_refresh_job(settings, job_id, issued_here=False)
    return _verified_refresh_job_outcome(settings, snapshot)


def poll_unity_async_job_sync(
    settings: Settings,
    initial: dict[str, Any],
    *,
    label: str,
    timeout_seconds: float,
) -> dict[str, Any]:
    current = dict(initial)
    status = str(current.get("status") or "").strip().lower()
    if status not in {"queued", "running"}:
        return current
    job_id = str(current.get("job_id") or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{32}", job_id):
        return {
            **current,
            "ok": False,
            "status": "failed",
            "error": {
                "code": "async_job_id_missing",
                "message": f"{label} returned no valid job_id.",
                "retryable": False,
            },
        }

    with job_wait("assetRefresh", job_id):
        return _await_refresh(settings, current, job_id, label, timeout_seconds)


def _await_refresh(settings, current, job_id, label, timeout_seconds):
    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    last = current
    observation_error: dict[str, Any] | None = None
    while time.monotonic() <= deadline:
        try:
            with included_cost("refreshReadback"):
                polled = _read_unity_refresh_job(settings, job_id, issued_here=True)
        except UnityMcpError as exc:
            cause_code = str(getattr(exc, "cause_code", "") or "").strip()
            observation_error = {
                "code": cause_code or "async_job_poll_failed",
                "message": str(exc),
                "retryable": bool(getattr(exc, "retryable", False)),
            }
            if not observation_error["retryable"]:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(UNITY_ASYNC_JOB_POLL_SECONDS)
            continue
        observation_error = None
        last = {**current, **polled}
        status = str(last.get("status") or "").strip().lower()
        if status not in {"queued", "running"}:
            last["ok"] = status == "done"
            return last
        time.sleep(UNITY_ASYNC_JOB_POLL_SECONDS)

    observation_error = observation_error or {
        "code": "async_job_poll_timeout",
        "message": "The bounded status wait expired before a terminal reply was observed.",
        "retryable": True,
    }
    return {
        **last,
        "ok": False,
        "status": "pending",
        "pending": True,
        "lastKnownStatus": str(last.get("status") or ""),
        "operationStatus": "pending",
        "completionKnown": False,
        "readbackState": "unknown",
        "mutationStarted": True if last.get("mutationStarted") is True else None,
        "committed": True if last.get("committed") is True else None,
        "commitState": str(last.get("commitState") or "full") if last.get("committed") is True else "unknown",
        "commitStateKnown": last.get("committed") is True,
        "safeToRetry": False,
        "retryable": False,
        "error": {
            **observation_error,
            "message": f"The {label} job {job_id} was already submitted; its final result is not known. "
                + observation_error["message"],
        },
        "nextAction": _refresh_job_next_action(str(getattr(settings, "unity_project_path", "")), job_id),
    }


def normalize_refresh_asset_database_outcome(result: dict[str, Any]) -> dict[str, Any]:
    """Project the refresh job and its post-refresh compile snapshot into a truthful outcome."""
    normalized = dict(result or {})
    raw_status = str(normalized.get("status") or "").strip().lower()
    after = normalized.get("after") if isinstance(normalized.get("after"), dict) else {}
    compile_snapshot = after.get("compile") if isinstance(after.get("compile"), dict) else None
    # Refresh does not save dirty assets. Job/compile completion still does not
    # prove persistence; preserve explicit write facts and leave missing facts unknown.
    normalized.setdefault("mutationStarted", None)
    normalized.setdefault("committed", None)
    normalized.setdefault("commitState", "unknown")
    normalized.setdefault("commitStateKnown", normalized["commitState"] != "unknown")

    if raw_status in {"queued", "running", "pending", "scheduled"}:
        if raw_status != "pending" or not normalized.get("lastKnownStatus"):
            normalized["lastKnownStatus"] = raw_status
        normalized.update(
            {
                "ok": False,
                "status": "pending",
                "operationStatus": "pending",
                "readbackState": "pending",
                "completionKnown": False,
                "verification": {"state": "pending", "tool": "vrc_get_compile_errors"},
            }
        )
        return normalized

    error = normalized.get("error")
    resolve_unverified = isinstance(error, dict) and error.get("code") == "package_resolution_unverified"
    if raw_status == "done" or resolve_unverified:
        package_resolve = after.get("packageResolve") or normalized.get("packageResolve")
        if isinstance(package_resolve, dict) and package_resolve.get("requested") is True:
            normalized["packageResolve"] = package_resolve
            if package_resolve.get("completed") is not True:
                # Older Cores have no further resolver readback once this job
                # ends. Polling that terminal job cannot provide new evidence.
                normalized.update(
                    ok=False, status="unknown", operationStatus="unknown",
                    readbackState="unknown", completionKnown=False, safeToRetry=False,
                    retryable=False, verification={"state": "unknown", "packageResolve": package_resolve},
                    error={"code": "package_resolution_unverified", "message":
                           "Asset refresh finished. Package dependency registration remains unverified. Inspect the project's registered packages and Editor log before any further write."},
                )
                return normalized
    if raw_status == "done":
        error_count = None
        if compile_snapshot is not None:
            for key in ("errorCount", "error_count", "errors"):
                value = compile_snapshot.get(key)
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)):
                    error_count = int(value)
                    break
                if isinstance(value, list):
                    error_count = len(value)
                    break
        compile_snapshot = compile_snapshot or {}
        compiling = compile_snapshot.get("isCompiling") is True or after.get("is_compiling") is True
        capture_complete = compile_snapshot.get("captureComplete")
        stale = compile_snapshot.get("isStale") is True or compile_snapshot.get("stale") is True
        staleness = str(compile_snapshot.get("staleness") or "").strip().casefold()
        if compiling or after.get("is_updating") is True:
            normalized.update(
                {
                    "ok": False,
                    "status": "pending",
                    "operationStatus": "pending",
                    "readbackState": "pending",
                    "completionKnown": False,
                    "verification": {"state": "pending", "tool": "vrc_get_compile_errors", "compile": compile_snapshot},
                }
            )
            return normalized
        before = normalized.get("before") if isinstance(normalized.get("before"), dict) else {}
        before_compile = before.get("compile") if isinstance(before.get("compile"), dict) else {}
        baseline = parse_log_timestamp(before.get("observedAtUtc")) or parse_log_timestamp(before_compile.get("capturedAt"))
        capture = parse_log_timestamp(compile_snapshot.get("capturedAt"))
        fresh_compile = (compile_snapshot.get("source") == "compilation_pipeline"
                         and baseline is not None and capture is not None and capture > baseline
                         and capture_complete is True and not stale and staleness not in {"stale", "unknown", "pending"})
        if fresh_compile and error_count is not None and error_count > 0:
            normalized.update(
                {
                    "ok": False,
                    "status": "failed",
                    "operationStatus": "failed",
                    "readbackState": "failed",
                    "completionKnown": True,
                    "verification": {"state": "failed", "tool": "vrc_get_compile_errors", "errorCount": error_count, "compile": compile_snapshot},
                    "error": {"code": "unity_compile_failed", "message": f"Unity refresh completed but reported {error_count} compile error(s).", "errorCount": error_count},
                }
            )
            return normalized
        if error_count is None or not fresh_compile:
            # A completed asset refresh need not run C# compilation. The Core
            # job is authoritative for execution; the existing Console verifier
            # checks current diagnostics without inventing a compilation pass.
            normalized.update(
                {
                    "ok": True,
                    "status": "done",
                    "operationStatus": "success",
                    "readbackState": "complete",
                    "completionKnown": True,
                    "verification": {"state": "unknown", "tool": "vrc_get_compile_errors", "compile": compile_snapshot},
                    "verificationWarning": "Asset refresh completed. No fresh, complete compilation snapshot was observed for this operation.",
                }
            )
            return normalized
        normalized.update(
            {
                "ok": True,
                "status": "done",
                "operationStatus": "success",
                "readbackState": "complete",
                "completionKnown": True,
                "verification": {"state": "passed", "tool": "vrc_get_compile_errors", "errorCount": 0, "compile": compile_snapshot},
            }
        )
        return normalized

    if raw_status in {"failed", "expired", "error"}:
        normalized["ok"] = False
        normalized["status"] = "failed"
        normalized["operationStatus"] = "failed"
        normalized["readbackState"] = "failed"
        normalized.setdefault("verification", {"state": "failed", "tool": "vrc_get_compile_errors"})
        return normalized

    normalized.update(
        {
            "ok": False,
            "status": "failed",
            "operationStatus": "failed",
            "readbackState": "failed",
            "verification": {"state": "unknown", "tool": "vrc_get_compile_errors"},
            "error": {"code": "refresh_status_unknown", "message": f"Refresh returned unknown status: {raw_status or '<empty>'}."},
        }
    )
    return normalized


def refresh_asset_database_sync(params: dict[str, Any], *, wait_for_reload: bool = False) -> dict[str, Any]:
    tool_name, arguments = build_refresh_asset_database_execution_plan(params)[0]
    package_resolve_timeout = int(arguments["packageResolveTimeoutSeconds"])
    settings = load_dashboard_settings(build_agent_connection_request(params or {}))
    settings.unity_mcp_timeout_seconds = max(int(settings.unity_mcp_timeout_seconds or 30), 120, package_resolve_timeout + 30)
    if "reimportAssets" not in arguments:
        core_info = UnityMcpCoreClient(
            Path(settings.unity_project_path), timeout_seconds=3.0,
        ).core_info()
        if core_info.get("assetDatabaseRefreshSavesDirtyAssets") is not False:
            raise AgentGatewayError(
                "Loaded Unity Core does not provide non-saving refresh; install and load the current Core before refreshing.",
                status_code=409,
            )
    payload = ensure_dict_payload(
        backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, tool_name, arguments)),
        "refresh asset database",
    )
    result = poll_unity_async_job_sync(
        settings,
        payload,
        label="refresh asset database",
        timeout_seconds=300.0,
    )
    return _verified_refresh_job_outcome(settings, result, wait_for_reload=wait_for_reload)


def _verified_refresh_job_outcome(settings: Settings, result: dict[str, Any], *, wait_for_reload: bool = False) -> dict[str, Any]:
    # AssetDatabase refreshes do not necessarily trigger a C# compilation pass
    # (for example, a shader include import).  The Core job snapshot therefore
    # may be terminal while its compilation-pipeline capture is incomplete.
    # Reuse the existing read-only compile tool, whose console fallback covers
    # that case, and keep the normalizer as the single strict success gate.
    outcome = normalize_refresh_asset_database_outcome(result)
    if str(result.get("status") or "").strip().lower() == "done" and outcome.get("status") != "failed":
        after = result.get("after") if isinstance(result.get("after"), dict) else {}
        compile_snapshot = after.get("compile") if isinstance(after.get("compile"), dict) else None
        if wait_for_reload or not isinstance(compile_snapshot, dict) or compile_snapshot.get("captureComplete") is not True:
            def read_compile():
                return ensure_dict_payload(
                    backend_values.extract_tool_result_payload(invoke_unity_mcp(
                        settings, "vrc_get_compile_errors",
                        {"includeConsoleFallback": True, "maxErrors": 200},
                        preserve_tool_error=True,
                    )),
                    "refresh compile verification",
                )
            compile_result = _wait_out_unity_core_reload(
                read_compile,
                ready=lambda facts: facts.get("isCompiling") is not True and facts.get("isUpdating") is not True,
            ) if wait_for_reload else read_compile()
            refreshed_after = dict(after)
            refreshed_after["compile"] = compile_result
            if wait_for_reload:
                refreshed_after["is_compiling"] = compile_result.get("isCompiling")
                refreshed_after["is_updating"] = compile_result.get("isUpdating")
            outcome = normalize_refresh_asset_database_outcome({**result, "after": refreshed_after})
    if outcome.get("status") == "pending" and outcome.get("job_id"):
        outcome["nextAction"] = _refresh_job_next_action(str(settings.unity_project_path), outcome["job_id"])
    return outcome


def _resolve_unity_project_root_for_import(params: dict[str, Any], plan_payload: dict[str, Any]) -> Path:
    value = str(params.get("projectPath") or params.get("project_path") or plan_payload.get("projectPath") or workspace_selection.DASHBOARD_STATE.selected_project_path or "").strip()
    if not value:
        raise AgentGatewayError("projectPath is required for outfit import.", status_code=400)
    project_root = Path(value).expanduser().resolve()
    if not _is_unity_project_root(project_root):
        raise AgentGatewayError("projectPath must point to a Unity project root.", status_code=400)
    return project_root


def _is_unity_project_root(path: Path) -> bool:
    return (path / "Assets").is_dir() and (path / "Packages").is_dir() and (path / "ProjectSettings").is_dir()
