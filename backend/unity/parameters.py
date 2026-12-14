"""Avatar parameter scans, optimization, snapshots and rollback."""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import vrcforge_runtime_paths as runtime_paths
from backend.common import values as backend_values
from backend.common.values import ensure_dict, ensure_dict_payload, sanitize_artifact_name
from backend.tools.catalog import build_tool_payload_preview
from backend.unity import outfits, results as unity_results, tuning as avatar_tuning
from dashboard_api_models import AvatarScopedConnectionRequest, ParameterApplyOptimizationRequest, ParameterRollbackRequest
from prepared_unity_execution import (
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    install_prepared_calls,
    prepared_call,
    prepared_evidence,
)
from vrchat_blendshape_agent import Settings, UnityMcpError, invoke_unity_mcp


load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]
to_http_exception: Callable[[Exception], Exception]
to_artifact_url: Callable[[str, Path], str]
PARAMETER_SNAPSHOT_DIR: Path


def scan_avatar_parameters_sync(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        avatar_path = request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        payload = outfits.scan_avatar_parameters_direct(
            settings, avatar_path, reconcile_suggestions=reconcile_parameter_optimization_suggestions_with_controls,
        )
        emit_log("info", "parameter", "Avatar parameter scan completed.", {"avatarPath": avatar_path})
        return {"ok": True, "avatarPath": avatar_path, "stats": payload}
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "parameter", "Failed to scan avatar parameters.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def optimize_avatar_parameters_sync(request: AvatarScopedConnectionRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        avatar_path = request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        stats = outfits.scan_avatar_parameters_direct(
            settings, avatar_path, reconcile_suggestions=reconcile_parameter_optimization_suggestions_with_controls,
        )
        suggestions = stats.get("suggestions") or []
        payload = {
            "suggestionCount": len(suggestions),
            "suggestions": suggestions,
            "note": stats.get("note") or "Suggestions are heuristic only. Review animator conditions and menu bindings before changing parameter types.",
        }
        emit_log("success", "parameter", "Avatar parameter optimization suggestions generated.", {"avatarPath": avatar_path})
        return {"ok": True, "avatarPath": avatar_path, "optimization": payload}
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "parameter", "Failed to build parameter optimization suggestions.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def parameter_optimization_proposal(avatar_path: str | None, suggestions: list[dict]) -> dict[str, Any]:
    if not suggestions:
        raise RuntimeError("No optimization suggestions provided. Run /api/parameters/optimize first.")
    return {
        "avatarPath": avatar_path,
        "applyPayload": build_parameter_apply_optimization_preview(avatar_path, suggestions),
        "diff": [
            {"name": s.get("name", ""), "from": s.get("currentType", "Int"), "to": s.get("suggestedType", "Bool")}
            for s in suggestions
        ],
    }


def preview_parameter_optimization(request: ParameterApplyOptimizationRequest) -> dict[str, Any]:
    avatar_path = request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
    return {"ok": True, "dryRun": True, "appliedCount": 0, "proposedCount": len(request.suggestions),
            **parameter_optimization_proposal(avatar_path, request.suggestions)}


def apply_parameter_optimization_sync(request: ParameterApplyOptimizationRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        avatar_path = request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        suggestions = request.suggestions
        if request.dry_run:
            preview = preview_parameter_optimization(request)
            emit_log("info", "parameter", "Parameter optimization payload generated (dry-run).", {"avatarPath": avatar_path, "count": len(suggestions)})
            return preview

        proposal = parameter_optimization_proposal(avatar_path, suggestions)
        snapshot_payload = outfits.scan_avatar_parameters_direct(
            settings, avatar_path, reconcile_suggestions=reconcile_parameter_optimization_suggestions_with_controls,
        )
        snapshot_info = save_parameter_snapshot_payload(snapshot_payload, avatar_path)
        try:
            snapshot_digest = hashlib.sha256(Path(snapshot_info["snapshotPath"]).read_bytes()).hexdigest()
        except OSError:
            snapshot_digest = ""
        emit_log(
            "info",
            "parameter",
            "Parameter snapshot saved before optimization.",
            {"avatarPath": avatar_path, "snapshotPath": snapshot_info["snapshotPath"]},
        )

        payload = apply_parameter_optimization_direct(settings, avatar_path, suggestions)
        nested_result = payload.get("result")
        if payload.get("ok") is False or (isinstance(nested_result, dict) and nested_result.get("ok") is False):
            error = payload.get("error") or (nested_result.get("error") if isinstance(nested_result, dict) else None)
            raise UnityMcpError(error or "Parameter optimization was rejected by Unity Core.")
        applied_count = payload.get("appliedCount")
        if not isinstance(applied_count, int) or isinstance(applied_count, bool) or applied_count < 0:
            raise UnityMcpError("Parameter optimization response omitted a valid appliedCount.")
        if applied_count != len(suggestions):
            raise UnityMcpError(
                f"Parameter optimization appliedCount mismatch: requested {len(suggestions)}, Core reported {applied_count}."
            )
        persistence = ensure_dict(payload.get("persistence"))
        writes = persistence.get("assets")
        asset = writes[0] if isinstance(writes, list) and len(writes) == 1 and isinstance(writes[0], dict) else {}
        canonical_avatar = str(snapshot_payload.get("avatarPath") or "").strip()
        snapshot_rows = _parameter_snapshot_rows(snapshot_payload)
        names = {suggestion.get("name") for suggestion in suggestions}
        before = payload.get("before")
        after = payload.get("after")
        changed_rows = [row for row in snapshot_rows if row.get("name") in names] if snapshot_rows else []
        after_valid = (
            isinstance(after, list)
            and len(after) == len(changed_rows)
            and all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in after)
        )
        witness = {
            "projectRoot": str(getattr(settings, "unity_project_path", "") or "").strip(),
            "avatarPath": canonical_avatar,
            "assetPath": asset.get("path"),
            "assetGuid": asset.get("assetGuid"),
            "parameterName": suggestions[0].get("name"),
            "snapshotPath": snapshot_info["snapshotPath"],
            "snapshotSha256": snapshot_digest,
        }
        witnessed = (persistence.get("persisted") is True and asset.get("path") == payload.get("assetPath")
                     and len(changed_rows) == len(suggestions) and changed_rows == before and after_valid
                     and all(isinstance(value, str) and value for value in witness.values()))
        witness["changedParameterNames"] = [row["name"] for row in changed_rows]
        if after_valid:
            witness["afterRows"] = after
        emit_log("success", "parameter", "Parameter optimization applied in Unity.", {"avatarPath": avatar_path, "count": len(suggestions)})
        return {
            "ok": True,
            **proposal,
            "dryRun": False,
            "appliedCount": applied_count,
            "snapshotPath": snapshot_info["snapshotPath"],
            "snapshotUrl": snapshot_info["snapshotUrl"],
            "result": payload,
            **({"parameterRollbackWitness": witness, "committed": True, "commitState": "committed",
                "persistedReadback": True, "targetEffectVerified": True, "readback": persistence} if witnessed else {}),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "parameter", "Failed to apply parameter optimization.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def prepare_rollback_parameter_optimization_request(
    arguments: dict[str, Any], preview: Any,
) -> tuple[dict[str, Any], Any]:
    """Freeze one bounded parameter rollback before user approval."""
    if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
        raise ValueError("Caller may not provide the reserved prepared Unity execution key.")
    request = ParameterRollbackRequest(**arguments)
    snapshot_path = resolve_parameter_snapshot_path(request.snapshot_path)
    raw_snapshot = snapshot_path.read_bytes()
    try:
        snapshot_payload = json.loads(raw_snapshot.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Parameter snapshot is not valid JSON: {snapshot_path}") from exc
    if not isinstance(snapshot_payload, dict):
        raise RuntimeError(f"Parameter snapshot is not a JSON object: {snapshot_path}")
    raw_parameters = (
        snapshot_payload["parameterNames"]
        if "parameterNames" in snapshot_payload
        else snapshot_payload.get("parameters")
    )
    if not isinstance(raw_parameters, list):
        raise RuntimeError(f"Parameter snapshot parameter names are invalid: {snapshot_path}")
    parameter_names: list[dict[str, Any]] = []
    for index, item in enumerate(raw_parameters):
        if not isinstance(item, dict):
            raise RuntimeError(
                f"Parameter snapshot item {index} is not an object: {snapshot_path}"
            )
        name = item.get("name")
        value_type = item.get("valueType")
        default_value = item.get("defaultValue", 0.0)
        saved = item.get("saved", True)
        network_synced = item.get("networkSynced", True)
        if not isinstance(name, str) or not name.strip() or len(name.strip()) > 256:
            raise RuntimeError(
                f"Parameter snapshot item {index} has an invalid name: {snapshot_path}"
            )
        if value_type not in {"Bool", "Int", "Float"}:
            raise RuntimeError(
                f"Parameter snapshot item {index} has an invalid valueType: {snapshot_path}"
            )
        if (
            isinstance(default_value, bool)
            or not isinstance(default_value, (int, float))
            or not math.isfinite(float(default_value))
        ):
            raise RuntimeError(
                f"Parameter snapshot item {index} has an invalid defaultValue: {snapshot_path}"
            )
        if not isinstance(saved, bool) or not isinstance(network_synced, bool):
            raise RuntimeError(
                f"Parameter snapshot item {index} has invalid flags: {snapshot_path}"
            )
        parameter_names.append(
            {
                "name": name.strip(),
                "valueType": value_type,
                "defaultValue": float(default_value),
                "saved": saved,
                "networkSynced": network_synced,
            }
        )
    avatar_path = request.avatar_path or snapshot_payload.get("avatarPath") or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
    call = (
        "vrc_rollback_avatar_parameters",
        {"avatarPath": str(avatar_path or ""), "parameterNames": parameter_names},
    )
    prepared = dict(arguments)
    prepared["snapshot_path"] = str(snapshot_path)
    return install_prepared_calls(
        prepared,
        [call],
        {
            "snapshotPath": str(snapshot_path),
            "snapshotSha256": hashlib.sha256(raw_snapshot).hexdigest(),
            "snapshotParameterCount": snapshot_payload.get("parameterCount", 0),
        },
    ), preview


def rollback_parameter_optimization_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        request = ParameterRollbackRequest(**arguments)
        settings = load_dashboard_settings(request)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict):
            raise RuntimeError("Prepared parameter rollback evidence is invalid.")
        expected_path = evidence.get("snapshotPath")
        expected_sha256 = evidence.get("snapshotSha256")
        if not isinstance(expected_path, str) or not isinstance(expected_sha256, str):
            raise RuntimeError("Prepared parameter rollback evidence is invalid.")
        snapshot_path = resolve_parameter_snapshot_path(expected_path)
        if str(snapshot_path) != expected_path:
            raise RuntimeError("Prepared parameter rollback snapshot path drifted.")
        raw_snapshot = snapshot_path.read_bytes()
        if hashlib.sha256(raw_snapshot).hexdigest() != expected_sha256:
            raise RuntimeError("Prepared parameter rollback snapshot drifted.")
        tool_name, tool_arguments = prepared_call(arguments)
        if tool_name != "vrc_rollback_avatar_parameters":
            raise RuntimeError("Prepared parameter rollback Core call is invalid.")
        from agent_approval_policy import OWNED_ROLLBACK_ARGUMENT

        witness = ensure_dict(arguments.get(OWNED_ROLLBACK_ARGUMENT))
        if witness and not _parameter_rollback_target_matches(settings, arguments, tool_arguments, witness):
            return {"ok": False, "status": "not_executed", "errorCode": "parameter_rollback_state_changed",
                    "error": "The avatar's parameter asset no longer matches the task's post-write receipt. Read back its current state before restoring.",
                    "mutationStarted": False, "committed": False, "commitState": "not_started"}
        apply_payload = build_tool_payload_preview(tool_name, tool_arguments)
        payload = ensure_dict_payload(
            backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, tool_name, tool_arguments)),
            "parameter rollback",
        )
        avatar_path = str(tool_arguments["avatarPath"])
        restored_count = payload.get("restoredCount", evidence.get("snapshotParameterCount", 0))
        if witness and (payload.get("ok") is not True or payload.get("assetPath") != witness.get("assetPath")
                        or ensure_dict(payload.get("persistence")).get("persisted") is not True
                        or payload.get("after") != tool_arguments["parameterNames"]):
            return {"ok": False, "status": "failed", "errorCode": "parameter_rollback_readback_unverified",
                    "error": "The parameter restore did not report verified persisted readback.", "result": payload}
        if witness:
            restored_count = len(payload["after"])
        emit_log(
            "success",
            "parameter",
            "Parameter snapshot restored in Unity.",
            {"avatarPath": avatar_path, "snapshotPath": str(snapshot_path), "restoredCount": restored_count},
        )
        return {
            "ok": True,
            "avatarPath": avatar_path,
            "snapshotPath": str(snapshot_path),
            "snapshotUrl": to_artifact_url(str(snapshot_path), unity_results.DASHBOARD_ARTIFACTS_DIR),
            "applyPayload": apply_payload,
            "restoredCount": restored_count,
            "result": payload,
            **({"committed": True, "commitState": "committed", "persistedReadback": True,
                "targetEffectVerified": True, "readback": payload["persistence"]} if witness else {}),
        }
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        emit_log("error", "parameter", "Failed to rollback parameter optimization.", {"error": str(exc)})
        raise to_http_exception(exc) from exc


def _parameter_snapshot_rows(payload: dict[str, Any]) -> list[dict[str, Any]] | None:
    rows = ensure_dict(payload.get("sourceDescriptorUsage")).get("parameterNames", payload.get("parameterNames"))
    if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
        return rows
    return None


def _parameter_rollback_target_matches(
    settings: Settings, _arguments: dict[str, Any], call: dict[str, Any], witness: dict[str, Any],
) -> bool:
    from project_memory_index import read_meta_guid

    root_text = str(witness.get("projectRoot") or "").strip()
    asset = str(witness.get("assetPath") or "").strip()
    asset_guid = str(witness.get("assetGuid") or "").strip()
    after_rows = witness.get("afterRows")
    if (
        not root_text or not asset or not asset_guid
        or not isinstance(after_rows, list) or not after_rows
        or not all(isinstance(row, dict) and isinstance(row.get("name"), str) for row in after_rows)
    ):
        return False
    after_by_name = {row["name"]: row for row in after_rows}
    expected = [after_by_name.get(row["name"], row) for row in call["parameterNames"]]
    try:
        live = ensure_dict_payload(backend_values.extract_tool_result_payload(invoke_unity_mcp(settings, "vrc_scan_avatar_parameters", {
            "avatarPath": call.get("avatarPath"), "outputPath": "",
        })), "parameter readback")
        if live.get("avatarPath") != witness.get("avatarPath") or _parameter_snapshot_rows(live) != expected:
            return False
        return read_meta_guid(Path(root_text) / (asset + ".meta")) == asset_guid
    except (OSError, RuntimeError, UnityMcpError, ValueError):
        return False


def reconcile_parameter_optimization_suggestions_with_controls(
    parameter_payload: dict[str, Any],
    controls_payload: dict[str, Any],
) -> dict[str, Any]:
    """Remove Int-to-Bool suggestions contradicted by the avatar menu.

    The Core scanner intentionally reports heuristic candidates.  Before those
    candidates reach either agent lane, the Python validation layer must reject
    a candidate when one Int parameter selects more than one named menu state.
    """

    raw_suggestions = parameter_payload.get("suggestions")
    if not isinstance(raw_suggestions, list) or not raw_suggestions:
        return parameter_payload

    raw_items = controls_payload.get("items")
    control_items = raw_items if isinstance(raw_items, list) else []
    retained: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for raw_suggestion in raw_suggestions:
        if not isinstance(raw_suggestion, dict):
            retained.append(raw_suggestion)
            continue
        name = str(raw_suggestion.get("name") or "").strip()
        current_type = str(raw_suggestion.get("currentType") or "").strip().lower()
        suggested_type = str(raw_suggestion.get("suggestedType") or "").strip().lower()
        menu_references = [
            item
            for item in control_items
            if isinstance(item, dict)
            and str(item.get("source") or "") == "menu_control"
            and str(item.get("parameterName") or "").strip() == name
        ]
        distinct_menu_paths = sorted(
            {
                str(item.get("menuPath") or item.get("displayName") or item.get("name") or "").strip()
                for item in menu_references
                if str(item.get("menuPath") or item.get("displayName") or item.get("name") or "").strip()
            }
        )
        if current_type == "int" and suggested_type == "bool" and len(distinct_menu_paths) > 1:
            skipped.append(
                {
                    **raw_suggestion,
                    "skipReason": "multi_state_menu_parameter",
                    "menuControlCount": len(distinct_menu_paths),
                    "menuPaths": distinct_menu_paths,
                }
            )
            continue
        retained.append(raw_suggestion)

    parameter_payload["suggestions"] = retained
    parameter_payload["suggestionCount"] = len(retained)
    if skipped:
        existing_skipped = parameter_payload.get("skippedSuggestions")
        parameter_payload["skippedSuggestions"] = [
            *(existing_skipped if isinstance(existing_skipped, list) else []),
            *skipped,
        ]
    return parameter_payload


def apply_parameter_optimization_direct(
    settings: Settings,
    avatar_path: str | None,
    suggestions: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = backend_values.extract_tool_result_payload(
        invoke_unity_mcp(
            settings,
            "vrc_apply_parameter_optimization",
            {
                "avatarPath": avatar_path or "",
                "suggestions": suggestions,
            },
        )
    )
    return ensure_dict_payload(payload, "parameter optimization apply")


def save_parameter_snapshot_payload(snapshot_payload: dict[str, Any], avatar_path: str | None) -> dict[str, str]:
    payload = dict(snapshot_payload)
    payload.setdefault("avatarPath", avatar_path or "")
    payload.setdefault("capturedBy", "dashboard")
    if "parameters" not in payload:
        names = payload.get("parameterNames")
        if not isinstance(names, list):
            names = ensure_dict(payload.get("sourceDescriptorUsage")).get("parameterNames")
        if isinstance(names, list):
            payload["parameters"] = names

    PARAMETER_SNAPSHOT_DIR.mkdir(parents=True, exist_ok=True)
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    safe_avatar = sanitize_artifact_name(str(payload.get("avatarPath") or avatar_path or "avatar"))
    snapshot_path = PARAMETER_SNAPSHOT_DIR / f"{timestamp}_{safe_avatar}.json"
    latest_path = PARAMETER_SNAPSHOT_DIR / "latest.json"
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    snapshot_path.write_text(text, encoding="utf-8")
    latest_path.write_text(text, encoding="utf-8")

    avatar_tuning.DASHBOARD_RUNTIME.latest_parameter_snapshot_path = str(snapshot_path)
    return {
        "snapshotPath": str(snapshot_path),
        "snapshotUrl": to_artifact_url(str(snapshot_path), unity_results.DASHBOARD_ARTIFACTS_DIR),
        "latestSnapshotPath": str(latest_path),
        "latestSnapshotUrl": to_artifact_url(str(latest_path), unity_results.DASHBOARD_ARTIFACTS_DIR),
    }


def resolve_parameter_snapshot_path(snapshot_path: str | None) -> Path:
    if snapshot_path:
        candidate = Path(snapshot_path)
        if not candidate.is_absolute():
            candidate = (runtime_paths.ROOT_DIR / candidate).resolve()
        else:
            candidate = candidate.resolve()
    elif avatar_tuning.DASHBOARD_RUNTIME.latest_parameter_snapshot_path:
        candidate = Path(avatar_tuning.DASHBOARD_RUNTIME.latest_parameter_snapshot_path).resolve()
    else:
        candidates = [
            path for path in PARAMETER_SNAPSHOT_DIR.glob("*.json")
            if path.name.lower() != "latest.json"
        ]
        if not candidates:
            raise RuntimeError("No parameter snapshot is available for rollback.")
        candidate = max(candidates, key=lambda path: path.stat().st_mtime).resolve()

    snapshot_root = PARAMETER_SNAPSHOT_DIR.resolve()
    try:
        candidate.relative_to(snapshot_root)
    except ValueError as exc:
        raise RuntimeError("Parameter snapshot path must be under artifacts/dashboard/parameter_snapshots.") from exc

    if not candidate.exists() or not candidate.is_file():
        raise RuntimeError(f"Parameter snapshot does not exist: {candidate}")

    return candidate


def build_parameter_apply_optimization_preview(avatar_path: str | None, suggestions: list[dict[str, Any]]) -> str:
    return build_tool_payload_preview(
        "vrc_apply_parameter_optimization",
        {"avatarPath": avatar_path or "", "suggestions": suggestions},
    )


def build_parameter_rollback_preview(avatar_path: str | None, snapshot_payload: dict[str, Any]) -> str:
    parameter_names = snapshot_payload.get("parameters") or snapshot_payload.get("parameterNames") or []
    return build_tool_payload_preview(
        "vrc_rollback_avatar_parameters",
        {"avatarPath": avatar_path or "", "parameterNames": parameter_names},
    )
