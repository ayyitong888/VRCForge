"""Approved Unity write execution and request preparation."""
from __future__ import annotations

import copy
from collections.abc import Callable
from functools import partial
from pathlib import Path
from typing import Any, Mapping

from agent_completion_verifier import UnityConsoleCompletionVerifier
from atomic_reference_rename import TOOL_NAME as ATOMIC_REFERENCE_RENAME_TOOL
from authoritative_unity_writes import (
    AuthoritativeUnityWriteError,
    authoritative_unity_write_has_strict_result,
    prepare_authoritative_unity_write,
    validate_authoritative_unity_write_result,
    validated_unity_write_receipt_fields,
)
from backend.common import values as backend_values
from backend.common.redaction import _safe_transport_result
from backend.common.values import McpResult
from backend.tools.contracts import AgentGatewayError
from backend.unity import asset_previews as unity_asset_previews
from backend.unity.results import (
    checkpoint_result_cause,
    confirmed_atomic_rollback_failure,
    mcp_transport_failure_cause,
)
from backend.unity.write_contract import VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST
from backend.workspace.connection import build_agent_connection_request
from dashboard_api_models import ConnectionRequest
from parameter_bit_packing import TOOL_NAME as PARAMETER_BIT_PACKING_TOOL
from scene_asset_save import (
    TOOL_NAME as SAVE_NEW_SCENE_TOOL,
    build_wrapper_arguments as build_scene_asset_save_wrapper_arguments,
)
from scene_asset_save_current import (
    TOOL_NAME as SAVE_CURRENT_SCENE_TOOL,
    build_wrapper_arguments as build_current_scene_save_wrapper_arguments,
)
from stage1_atomic_writes import (
    SCENE_SAVE_TOOL,
    build_wrapper_arguments as build_stage1_atomic_wrapper_arguments,
)
from unity_asset_move import TOOL_NAME as ASSET_MOVE_CORE_TOOL
from unity_execution_plans_scene import ASSET_SAVE_CORE_TOOL, build_save_asset_core_arguments
from vrchat_blendshape_agent import Settings, invoke_unity_mcp


UNITY_CONSOLE_COMPLETION_VERIFIER: UnityConsoleCompletionVerifier
load_dashboard_settings: Callable[[ConnectionRequest], Settings]


def normalize_unity_checkpoint_result(
    result: McpResult,
    project_root: Path,
) -> dict[str, Any]:
    envelope = result.payload if isinstance(result.payload, dict) else {}
    structured = envelope.get("structuredContent")
    structured = structured if isinstance(structured, dict) else {}
    data = structured.get("data")
    data = dict(data) if isinstance(data, dict) else {}
    rejected = bool(
        result.exit_code != 0
        or envelope.get("isError") is True
        or structured.get("success") is False
    )
    if rejected:
        code = str(structured.get("code") or "unity_checkpoint_prepare_failed")
        default_message = {
            "managed_peer_ineligible": (
                "Unity rejected the safety request because the connected backend is not the "
                "matching packaged VRCForge App. Restart the packaged App and confirm that its "
                "version matches the imported Unity package before retrying."
            ),
            "app_process_binding_invalid": (
                "Unity rejected the safety request because the packaged App process identity "
                "changed. Restart the matching packaged VRCForge App before retrying."
            ),
        }.get(code, "Unity rejected checkpoint preparation.")
        message = str(
            data.get("message")
            or structured.get("error")
            or default_message
        )
        return {
            **data,
            **({"writeOwner": structured["writeOwner"]} if isinstance(structured.get("writeOwner"), dict) else {}),
            "ok": False,
            "blocking": bool(data.get("blocking", True)),
            "code": code,
            "error": message,
            "projectPath": str(project_root),
            "result": backend_values.serialize_result(result),
            "failureCause": checkpoint_result_cause(result, code, message),
            "commitState": str(data.get("commitState") or "unknown"),
            "mutationStarted": data.get("mutationStarted") if isinstance(data.get("mutationStarted"), bool) else None,
            "committed": data.get("committed") if isinstance(data.get("committed"), bool) else None,
        }
    return {
        **data,
        "ok": True,
        "projectPath": str(project_root),
        "result": backend_values.serialize_result(result),
    }


def unity_mcp_write_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = dict(params or {})
    tool_name = str(params.get("tool_name") or params.get("toolName") or "").strip()
    if not tool_name:
        return {"ok": False, "error": "toolName is required."}
    if tool_name in {"vrc_prepare_checkpoint", "vrc_reload_after_checkpoint_restore"}:
        return {"ok": False, "error": f"Internal checkpoint tool cannot be invoked through the generic write wrapper: {tool_name}"}
    if tool_name in {"vrc_execute_roslyn", "execute_code"}:
        return {"ok": False, "error": f"Dynamic code execution is not supported by VRCForge static Unity tools: {tool_name}"}
    if tool_name not in VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST:
        return {"ok": False, "error": f"Unity MCP write tool is not in the VRCForge static write allowlist: {tool_name}"}
    arguments = params.get("arguments") if isinstance(params.get("arguments"), dict) else params.get("params")
    if not isinstance(arguments, dict):
        arguments = {}
    strict_result = authoritative_unity_write_has_strict_result(params)
    settings = load_dashboard_settings(build_agent_connection_request(params))
    if tool_name == "vrc_set_material_shader" and "propertyChanges" in arguments:
        # Scalar writes inspect shared impact before mutation and after persisted readback.
        settings = copy.copy(settings)
        settings.unity_mcp_timeout_seconds = max(int(settings.unity_mcp_timeout_seconds or 30), 120)
    result = invoke_unity_mcp(
        settings,
        tool_name,
        arguments,
        preserve_tool_error=True,
    )
    payload = backend_values.extract_tool_result_payload(result)
    envelope = result.payload if isinstance(result.payload, dict) else {}
    structured = envelope.get("structuredContent")
    warning_source = structured if isinstance(structured, dict) else payload
    journal_warnings = warning_source.get("journalWarnings") if isinstance(warning_source, dict) else None
    warning_fields = {"journalWarnings": journal_warnings} if isinstance(journal_warnings, list) and journal_warnings else {}
    if warning_fields and isinstance(payload, dict) and "journalWarnings" in payload:
        payload = dict(payload)
        payload.pop("journalWarnings")
    scene_save = tool_name in {SAVE_NEW_SCENE_TOOL, SAVE_CURRENT_SCENE_TOOL, SCENE_SAVE_TOOL}
    if (
        scene_save and isinstance(payload, dict) and payload.get("status") == "partial"
        and isinstance(payload.get("remainingDirtyAssets"), list)
        and (payload.get("changed") is True or payload.get("sceneVerified") is True)
    ):
        return {**_scene_save_receipt(params, payload), **warning_fields}
    if result.exit_code != 0:
        if isinstance(payload, dict) and (
            envelope.get("isError") is True
            or payload.get("ok") is False
            or payload.get("success") is False
        ):
            error = str(
                payload.get("message")
                or payload.get("error")
                or "The authoritative Unity write failed."
            ).strip()
            commit_state = str(payload.get("commitState") or "unknown").strip()
            rollback_claimed = commit_state == "rolled_back"
            rollback_proven = confirmed_atomic_rollback_failure(payload)
            if commit_state not in {"not_started", "not_committed", "committed", "unknown"} and not rollback_proven:
                commit_state = "unknown"
            failure: dict[str, Any] = {
                "ok": False,
                "toolName": tool_name,
                **warning_fields,
            }
            for key in ("schema", "operation", "failureLayer", "failurePhase"):
                value = payload.get(key)
                if isinstance(value, str) and value.strip():
                    failure[key] = value.strip()
            failure.update(
                {
                    "errorCode": str(
                        payload.get("errorCode")
                        or payload.get("code")
                        or "unity_tool_failed"
                    ).strip(),
                    "error": error,
                    "mutationStarted": (
                        payload.get("mutationStarted")
                        if isinstance(payload.get("mutationStarted"), bool)
                        else None
                    ),
                    "writeOccurred": (
                        payload.get("writeOccurred")
                        if isinstance(payload.get("writeOccurred"), bool)
                        else None
                    ),
                    "committed": (
                        payload.get("committed")
                        if isinstance(payload.get("committed"), bool)
                        else None
                    ),
                    "commitState": commit_state,
                    "requestMayHaveCommitted": bool(payload.get("requestMayHaveCommitted")),
                    "cleanupRequired": bool(payload.get("cleanupRequired")),
                    "checkpointRecoveryRequired": bool(payload.get("checkpointRecoveryRequired")),
                    "failureCause": {
                        "kind": "unity_tool_rejection",
                        "code": str(payload.get("errorCode") or payload.get("code") or "unity_tool_failed")[:120],
                        "message": error[:500],
                        "failureLayer": str(payload.get("failureLayer") or "")[:120],
                        "failurePhase": str(payload.get("failurePhase") or "")[:120],
                    },
                }
            )
            # Retain the exact structured Core evidence, not raw transport output.
            if rollback_claimed or any(key in payload for key in ("restored", "commitStateKnown", "attemptedPaths")):
                failure["coreFailureEvidence"] = copy.deepcopy(payload)
                for key in ("restored", "commitStateKnown", "saved", "verified", "attemptedPaths", "failureContext", "failureDetails"):
                    if key in payload:
                        failure[key] = copy.deepcopy(payload[key])
            if rollback_claimed and not rollback_proven:
                failure["commitStateKnown"] = False
                failure["checkpointRecoveryRequired"] = True
                failure["requestMayHaveCommitted"] = True
            return failure
        if strict_result:
            return {
                "ok": False,
                "toolName": tool_name,
                **warning_fields,
                "error": "The authoritative Unity write transport failed.",
                "errorCode": "unity_tool_transport_failed",
                "failureCause": mcp_transport_failure_cause(result),
                "commitState": "unknown",
                "mutationStarted": None,
                "committed": None,
                "requestMayHaveCommitted": True,
                "checkpointRecoveryRequired": True,
                "result": _safe_transport_result(result),
            }
    if result.exit_code == 0:
        try:
            validated_payload = validate_authoritative_unity_write_result(
                params,
                payload,
            )
        except AuthoritativeUnityWriteError as exc:
            return {"ok": False, "toolName": tool_name, "error": str(exc), **warning_fields}
        if scene_save and isinstance(validated_payload, dict) and isinstance(validated_payload.get("remainingDirtyAssets"), list):
            return {**_scene_save_receipt(params, validated_payload), **warning_fields}
        if (
            tool_name == ASSET_SAVE_CORE_TOOL and isinstance(validated_payload, dict)
            and validated_payload.get("schema") == "vrcforge.asset_save.v1"
            and validated_payload.get("assetPath") == arguments.get("assetPath")
            and validated_payload.get("ok") is True and validated_payload.get("preview") is False
            and validated_payload.get("verified") is True and validated_payload.get("committed") is True
            and (
                (validated_payload.get("saved") is True and validated_payload.get("verification") == "asset_is_clean_after_save")
                or (validated_payload.get("noChange") is True and validated_payload.get("verification") == "asset_is_clean")
            )
        ):
            return {
                **validated_payload, "toolName": tool_name, "result": backend_values.serialize_result(result),
                **warning_fields,
                "readbackVerified": True,
                "readback": {"assetPath": validated_payload["assetPath"], "dirty": False},
            }
        if strict_result:
            receipt = {
                **validated_unity_write_receipt_fields(validated_payload),
                **warning_fields,
                "ok": True,
                "toolName": tool_name,
                "result": {
                    "exitCode": 0,
                    "stdout": "",
                    "stderr": "",
                    "payload": {"data": validated_payload},
                },
            }
            if tool_name == ASSET_MOVE_CORE_TOOL:
                return UNITY_CONSOLE_COMPLETION_VERIFIER.finalize("unity_asset_write_console", params, {}, receipt)
            return receipt
    return {"ok": result.exit_code == 0, "toolName": tool_name, "result": backend_values.serialize_result(result), **warning_fields}


def _scene_save_receipt(params, payload):
    assets = payload["remainingDirtyAssets"]
    saved = payload.get("savedAssets", [])
    errors = payload.get("assetSaveErrors") or []
    unattempted = payload.get("unattemptedAssets") or []
    protected = payload.get("skippedProtectedAssets")
    if protected is None:
        attempted = [*saved, *errors]
        attempted_guids = {row["guid"] for row in attempted if row.get("guid")}
        attempted_paths = {row["path"] for row in attempted if row.get("path")}
        protected = [row for row in assets if row.get("reason")
                     and row.get("guid") not in attempted_guids and row.get("path") not in attempted_paths]
    readback = dict(payload.get("readback") or {})
    scene_path = readback.get("path") or payload.get("scenePath")
    scene_guid = readback.get("guid") or payload.get("sceneGuid")
    scene_verified = payload.get("sceneVerified")
    if scene_verified is None:
        # Older Core receipts enter the asset-saving loop only after scene readback.
        scene_verified = payload.get("verified") is True or bool(scene_path and scene_guid and errors)
    scene_saved = payload.get("sceneSaved", payload.get("saved"))
    facts = {"sceneVerified": scene_verified, "savedAssets": saved, "assetSaveErrors": errors,
             "skippedProtectedAssets": protected, "unattemptedAssets": unattempted}
    if isinstance(scene_saved, bool):
        facts["sceneSaved"] = scene_saved
    data = {**payload, **facts}
    readback.update(**facts, scenePath=scene_path, sceneGuid=scene_guid,
                    remainingDirtyAssetCount=len(assets), remainingDirtyAssets=assets)
    partial = payload.get("status") == "partial"
    changed = payload["changed"]
    # The native success receipt keeps only the first sentence. Include the
    # separate asset outcomes there, even when the scene itself is clean.
    if scene_saved:
        summary = "场景已保存并核实" if scene_verified else "场景已写入但未能核实"
    else:
        summary = "场景状态已核实" if scene_verified else "场景保存未能核实"
        if scene_saved is False:
            summary += "，本次未写入场景"
    if saved:
        summary += f"，已核实保存 {len(saved)} 个资产"
    if assets:
        summary += f"，内存中仍有 {len(assets)} 个脏资产"
    if protected:
        summary += f"，已跳过 {len(protected)} 个受保护资产"
    if errors:
        summary += f"，已尝试保存 {len(errors)} 个资产但未能核实"
    if unattempted:
        summary += f"，{len(unattempted)} 个获批资产未尝试保存"
    summary += "。"
    if partial and payload.get("why"):
        summary += str(payload["why"])
    may_have_written = payload.get("requestMayHaveCommitted") is True
    write_occurred = True if changed else None if may_have_written else False
    return {**data, "ok": not partial, "toolName": params.get("toolName") or params.get("tool_name"),
            "summary": summary, "mutationApplied": changed, "writeOccurred": payload.get("writeOccurred", write_occurred),
            "committed": payload.get("committed", write_occurred),
            "verified": not partial, "readbackVerified": not partial, "readback": readback,
            "result": {"exitCode": 1 if partial else 0, "stdout": "", "stderr": "", "payload": {"data": data}}}


def export_vrm_sync(params: dict[str, Any]) -> dict[str, Any]:
    export_arguments = dict(params or {})
    payload = {"toolName": "vrc_export_vrm", "arguments": export_arguments}
    return unity_mcp_write_sync(payload)


def build_unity_mcp_write_execution_plan(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    request = dict(params or {})
    request.pop("_vrcforge_approved_execution", None)
    tool_name = str(request.get("tool_name") or request.get("toolName") or "").strip()
    if not tool_name or tool_name not in VRCFORGE_UNITY_MCP_WRITE_ALLOWLIST:
        raise ValueError("Unity MCP write tool is not in the static write allowlist.")
    arguments = request.get("arguments") if isinstance(request.get("arguments"), dict) else request.get("params")
    return [(tool_name, dict(arguments) if isinstance(arguments, dict) else {})]


def build_export_vrm_execution_plan(
    params: dict[str, Any],
) -> list[tuple[str, dict[str, Any]]]:
    arguments = dict(params or {})
    arguments.pop("_vrcforge_approved_execution", None)
    return [("vrc_export_vrm", arguments)]


def prepare_unity_mcp_write_request(
    params: dict[str, Any],
    caller_preview: Any,
    *,
    checkpoint_preview_fields: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Any]:
    try:
        prepared, card = prepare_authoritative_unity_write(
            params or {},
            caller_preview,
            lambda tool_name, preview_arguments: unity_asset_previews._invoke_authoritative_unity_preview(
                params or {},
                tool_name,
                {**preview_arguments, **(checkpoint_preview_fields or {})},
            ),
        )
        if prepared.get("toolName") in {SAVE_NEW_SCENE_TOOL, SAVE_CURRENT_SCENE_TOOL, SCENE_SAVE_TOOL}:
            requested = params.get("arguments", params.get("params", {}))
            requested_guids = set(requested.get("targetAssetGuids") or [])
            save_all = requested.get("saveProjectAssets") is True
            assets = card.pop("dirtyAssets")
            to_save = [row for row in assets if not row.get("reason") and (save_all or row["guid"] in requested_guids)]
            bound_guids = {row["guid"] for row in to_save}
            card["assetsToSave"] = to_save
            card["assetsLeftUnsaved"] = [row for row in assets if row["guid"] not in bound_guids]
            card["skippedProtectedAssets"] = [row for row in assets if row.get("reason")]
            card["saveScopeNote"] = "保存目标场景和上列资产的当前完整内容。"
            prepared["arguments"]["targetAssetGuids"] = [row["guid"] for row in to_save]
        return prepared, card
    except AuthoritativeUnityWriteError as exc:
        error = AgentGatewayError(str(exc), status_code=exc.status_code)
        error.details = dict(getattr(exc, "details", {}) or {})
        raw_result = getattr(exc, "raw_result", None)
        if isinstance(raw_result, Mapping):
            error.raw_result = dict(raw_result)
        raise error from exc


def prepare_save_new_scene_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    try:
        wrapper = build_scene_asset_save_wrapper_arguments(params or {})
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    return prepare_unity_mcp_write_request(wrapper, caller_preview)


def prepare_save_current_scene_request(
    params: dict[str, Any],
    caller_preview: Any,
) -> tuple[dict[str, Any], Any]:
    try:
        wrapper = build_current_scene_save_wrapper_arguments(params or {})
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    return prepare_unity_mcp_write_request(wrapper, caller_preview)


def save_asset_sync(params: dict[str, Any], *, preview: bool = False) -> dict[str, Any]:
    """Call Core for one exact asset, returning its authoritative payload."""
    request = dict(params or {})
    arguments = build_save_asset_core_arguments(request, preview=preview)
    settings = load_dashboard_settings(build_agent_connection_request(request))
    result = invoke_unity_mcp(
        settings,
        ASSET_SAVE_CORE_TOOL,
        arguments,
        execution_context={"lane": "app_preview"} if preview else None,
        preserve_tool_error=True,
    )
    payload = backend_values.extract_tool_result_payload(result)
    if isinstance(payload, dict):
        if result.exit_code != 0:
            return {
                **payload,
                "ok": False,
                "error": str(payload.get("error") or payload.get("message")
                             or "Unity Core rejected the single-asset preview."),
            }
        return payload
    return {
        "ok": False,
        "preview": preview,
        "assetPath": arguments["assetPath"],
        "error": "Unity Core returned no structured single-asset save result.",
    }


def preview_save_asset_sync(params: dict[str, Any]) -> dict[str, Any]:
    return save_asset_sync(params or {}, preview=True)


def prepare_stage1_atomic_request(
    params: dict[str, Any],
    caller_preview: Any,
    tool_name: str,
) -> tuple[dict[str, Any], Any]:
    try:
        wrapper = build_stage1_atomic_wrapper_arguments(params or {}, tool_name)
    except ValueError as exc:
        raise AgentGatewayError(str(exc), status_code=400) from exc
    return prepare_unity_mcp_write_request(wrapper, caller_preview)


def unity_mcp_manual_approval_reason(arguments: dict[str, Any], _preview: Any) -> str:
    nested_tool = str(arguments.get("toolName") or arguments.get("tool_name") or "").strip()
    if nested_tool in {PARAMETER_BIT_PACKING_TOOL, "vrc_apply_parameter_optimization", ATOMIC_REFERENCE_RENAME_TOOL}:
        return "This operation requires explicit user approval in every permission mode."
    return ""
