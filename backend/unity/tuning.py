"""Avatar and Blendshape tuning, local history, presets and undo state."""

from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from difflib import get_close_matches
from pathlib import Path
from threading import Lock
from typing import Any, Callable, Mapping

from avatar_tuning_workflow_service import (
    AvatarTuningError,
    AvatarTuningLiveContext,
    AvatarTuningStoreService,
    AvatarTuningUndoStore,
    AvatarTuningWorkflowService,
    PreparedFaceTuningState,
)
from backend.common import values as backend_values
from backend.common.values import McpResult, extract_json_block, resolve_local_path
from backend.tools.avatar_arguments import observed_avatar_identity
from backend.workspace import selection as workspace_selection
from backend.workspace.connection import build_agent_dashboard_request
from backend.unity import blendshape_diagnostics, results as unity_results, vision_audit
from dashboard_api_models import (
    AvatarBlendshapeListRequest,
    AvatarSceneScanRequest,
    DashboardRequest,
    ManualBlendshapeApplyRequest,
    TuningLocksAiSelectRequest,
)
from prepared_blendshape_writes import BLENDSHAPE_UNDO_LOCK
from vrchat_blendshape_agent import (
    BlendshapePlan,
    SelectedAvatar,
    Settings,
    UnityMcpError,
    build_planning_payload,
    create_blendshape_plan,
    export_blendshapes,
    filter_planning_payload_to_face_blendshapes,
    invoke_unity_mcp,
    is_face_related_blendshape,
    mock_execute_payload,
    provider_display_name,
    provider_requires_api_key,
    read_plan_json,
    render_apply_payload_json,
    render_preview,
    render_summary,
    request_llm_plan,
    resolve_avatar_selection,
    save_plan,
    save_result,
    save_text,
    validate_plan,
)


@dataclass
class DashboardRuntimeState:
    current_avatar_name: str = ""
    current_avatar_path: str = ""
    scene_avatars: list[dict[str, Any]] = field(default_factory=list)
    manual_undo_stack: dict[str, list[list[dict[str, Any]]]] = field(default_factory=dict)
    shader_undo_stack: dict[str, list[list[dict[str, Any]]]] = field(default_factory=dict)
    latest_parameter_snapshot_path: str = ""
    latest_screenshot_path: str = ""
    latest_screenshot_url: str = ""


DASHBOARD_RUNTIME = DashboardRuntimeState()
TUNING_STORE_LOCK = Lock()
AVATAR_TUNING_UNDO = AvatarTuningUndoStore(DASHBOARD_RUNTIME.manual_undo_stack, BLENDSHAPE_UNDO_LOCK)

# Bound by the host to the active workspace, logs and persistent stores.
load_dashboard_settings: Callable[[DashboardRequest], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]
TUNING_HISTORY_PATH: Path
TUNING_PRESETS_PATH: Path
TUNING_LOCKS_PATH: Path
AVATAR_TUNING_STORES: AvatarTuningStoreService
AVATAR_TUNING_WORKFLOWS: AvatarTuningWorkflowService


def _read_avatars_tuning_adapter(request: DashboardRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(settings, request)
        avatars = serialize_avatar_list(export_payload)
        emit_log("info", "avatar", "Blendshape avatar export loaded.", {"count": len(avatars), "source": export_source})
        return {
            "ok": True,
            "executed": not using_mock_execute,
            "exportSource": export_source,
            "executionMode": "mock" if using_mock_execute else "live-unity",
            "summary": export_payload.get("summary", {}),
            "avatars": avatars,
            "avatarCount": len(avatars),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "avatar", "Failed to load avatar export.", {"error": str(exc)})
        raise


def _scan_scene_avatars_tuning_adapter(request: AvatarSceneScanRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        export_payload = export_blendshapes(settings)
        avatars = serialize_avatar_list(export_payload)
        vrchat_avatars = [avatar for avatar in avatars if avatar.get("isVrChatAvatar")]
        avatars = vrchat_avatars or avatars
        DASHBOARD_RUNTIME.scene_avatars = avatars
        emit_log(
            "info",
            "avatar",
            "Scene avatar scan completed from blendshape export.",
            {"count": len(avatars), "summary": export_payload.get("summary", {})},
        )
        return {
            "ok": True,
            "avatars": avatars,
            "avatarCount": len(avatars),
            "summary": export_payload.get("summary", {}),
            "exportSource": "unity-mcp export",
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "avatar", "Failed to scan scene avatars.", {"error": str(exc)})
        raise


def _blendshape_selection_summary(payload: dict[str, Any]) -> dict[str, int]:
    """Count only the avatars/renderers/shapes present in the returned selection."""
    avatars = payload.get("avatars") or []
    renderers = [
        renderer
        for avatar in avatars
        for renderer in (avatar.get("renderers") or [])
    ]
    return {
        "avatarCount": len(avatars),
        "rendererCount": len(renderers),
        "blendshapeCount": sum(len(renderer.get("blendshapes") or []) for renderer in renderers),
    }


def _read_avatar_blendshapes_tuning_adapter(request: AvatarBlendshapeListRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(settings, request)
        selected_avatar = resolve_avatar_selection(export_payload, request.avatar)
        remember_loaded_avatar(selected_avatar.avatar_name, selected_avatar.avatar_path)
        filter_scope = "all" if request.non_zero_only else resolve_blendshape_filter_scope(request)
        scoped_export = export_payload
        avatar_payload = next(avatar for avatar in export_payload.get("avatars") or [] if avatar.get("avatarPath") == selected_avatar.avatar_path)
        if request.renderer_paths is not None:
            renderers = avatar_payload.get("renderers") or []
            known_paths = {renderer.get("rendererPath") for renderer in renderers}
            missing = [path for path in request.renderer_paths if path not in known_paths]
            excluded = avatar_payload.get("excludedRenderers")
            reasons = {row["rendererPath"]: row["status"] for row in excluded or []}
            candidates = sorted(path for path in known_paths if isinstance(path, str) and path)
            renderer_issues = []
            for path in missing:
                status = reasons.get(path, "not_found" if isinstance(excluded, list) else "not_exported")
                issue = {"rendererPath": path, "status": status}
                if path not in reasons:
                    issue["suggestions"] = get_close_matches(path, candidates, n=3)
                renderer_issues.append(issue)
            avatar_payload = {key: value for key, value in avatar_payload.items() if key != "excludedRenderers"}
            selected_paths = set(request.renderer_paths)
            scoped_export = {**export_payload, "avatars": [{**avatar_payload, "renderers": [
                renderer for renderer in renderers if renderer.get("rendererPath") in selected_paths
            ]}]}
        classification_summary = None
        unknown_blendshapes = None
        unknown_preview = None
        candidate_avatar_payload = None
        name_selection = set(request.blendshape_names or ()) if not request.non_zero_only else set()
        if filter_scope in {"face_static", "face_unknown"}:
            classified_rows, classification_summary = classify_face_blendshape_details(
                scoped_export, selected_avatar
            )
            if name_selection:
                # Classify before filtering so preceding authored markers still apply.
                classified_rows = [row for row in classified_rows if row["blendshapeName"] in name_selection]
                classification_summary = dict.fromkeys(classification_summary, 0)
                for row in classified_rows:
                    classification_summary[row["usageCategory"]] += 1
            all_unknown_blendshapes = [
                row for row in classified_rows if row["usageCategory"] == "unknown"
            ]
            unknown_total = len(all_unknown_blendshapes)
            if filter_scope == "face_static":
                unknown_blendshapes = all_unknown_blendshapes[:10]
            else:
                unknown_blendshapes = all_unknown_blendshapes
            unknown_preview = {
                "total": unknown_total,
                "returned": len(unknown_blendshapes),
                "hasMore": len(unknown_blendshapes) < unknown_total,
                "nextRequest": {
                    "scope": "face_unknown",
                    **({"blendshapeNames": request.blendshape_names} if name_selection else {}),
                    **({"rendererPaths": request.renderer_paths} if name_selection and request.renderer_paths else {}),
                }
                if filter_scope == "face_static" and len(unknown_blendshapes) < unknown_total
                else None,
            }
            selected_category = "static_shape" if filter_scope == "face_static" else "unknown"
            blendshapes = [row for row in classified_rows if row["usageCategory"] == selected_category]
        else:
            blendshapes = serialize_blendshape_details(scoped_export, selected_avatar, filter_scope)
            if name_selection:
                blendshapes = [row for row in blendshapes if row["blendshapeName"] in name_selection]
        non_zero_fields: dict[str, Any] = {}
        if request.non_zero_only:
            non_zero_fields, blendshapes = blendshape_diagnostics.build_non_zero_blendshape_report(
                export_payload, selected_avatar.avatar_path, rows=blendshapes, requested_renderer_paths=request.renderer_paths,
            )
        if name_selection or classification_summary is not None or request.non_zero_only:
            candidate_avatar_payload = filter_avatar_to_blendshape_rows(
                scoped_export,
                selected_avatar.avatar_path,
                blendshapes,
            )
        avatars = [candidate_avatar_payload] if candidate_avatar_payload is not None else scoped_export.get("avatars", [])
        explicit_selection = request.renderer_paths is not None or bool(name_selection) or request.non_zero_only
        source_summary = export_payload.get("summary", {})
        selection_summary = (
            _blendshape_selection_summary({"avatars": avatars} if (name_selection or request.non_zero_only) else scoped_export)
            if explicit_selection
            else source_summary
        )
        selected_avatar_payload = {**serialize_selected_avatar(selected_avatar), **observed_avatar_identity(avatar_payload)}
        playing = export_payload.get("isPlaying")
        source_selected_avatar = None
        summary_scope = "source_inventory"
        if explicit_selection:
            source_selected_avatar = {
                **selected_avatar_payload,
                "scope": "avatar_inventory",
            }
            selected_avatar_payload = {
                **selected_avatar_payload,
                "rendererCount": selection_summary["rendererCount"],
                "blendshapeCount": selection_summary["blendshapeCount"],
                "scope": "blendshape_selection_inventory" if name_selection else "renderer_selection_inventory",
            }
            summary_scope = "selection_inventory"
        filtered_diag = {}
        if not request.non_zero_only and (request.renderer_paths is not None or name_selection):
            filtered_diag = blendshape_diagnostics.build_filtered_scan_diagnostics(
                export_payload, selected_avatar.avatar_path, returned_rows=blendshapes,
                requested_renderer_paths=request.renderer_paths, requested_blendshape_names=request.blendshape_names,
            )
        emit_log(
            "info",
            "blendshape",
            "Avatar blendshape list loaded.",
            {"avatarPath": selected_avatar.avatar_path, "count": len(blendshapes), "filterScope": filter_scope},
        )
        return {
            "ok": True,
            "exportSource": export_source,
            "executionMode": "mock" if using_mock_execute else "live-unity",
            "generatedAtUtc": export_payload.get("generatedAtUtc"),
            "weightSource": ("runtime" if playing is True else "editor_scene" if playing is False
                             else "scene_play_state_unknown"),
            "summary": selection_summary,
            **({"sourceSummary": source_summary} if explicit_selection else {}),
            "avatars": avatars,
            "selectedAvatar": selected_avatar_payload,
            **({"sourceSelectedAvatar": source_selected_avatar} if source_selected_avatar is not None else {}),
            "blendshapes": blendshapes,
            "filterScope": filter_scope,
            "summaryScope": summary_scope,
            **({"rendererPaths": request.renderer_paths, "rendererIssues": renderer_issues}
               if request.renderer_paths is not None else {}),
            **({"blendshapeNames": request.blendshape_names, "matchStatus": "matched" if blendshapes else "no_matches"}
               if name_selection else {}),
            "filterNote": (
                f"Only non-zero static blendshapes are shown. {blendshape_diagnostics.STATIC_SCOPE_NOTICE}"
                if request.non_zero_only
                else "Face-related is broader than static sculpting and can include preset expressions. face_static returns all classified static candidates plus a bounded unknown preview; use face_unknown to inspect the full ambiguous set."
                if filter_scope == "face_static"
                else "Only ambiguous face-related shapes are shown. They were withheld from static sculpt candidates because their use could not be established from names or authored sections."
                if filter_scope == "face_unknown"
                else "Face-related blendshapes are shown; this includes expression controls and is not a static sculpt filter."
                if filter_scope == "face"
                else "All blendshapes from the selected avatar renderers are shown."
            ),
            **filtered_diag,
            **non_zero_fields,
            **({"classificationSummary": classification_summary, "unknownBlendshapes": unknown_blendshapes,
                "unknownPreview": unknown_preview,
                "candidateSummary": {"blendshapeCount": len(blendshapes)}} if classification_summary is not None else {}),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "blendshape", "Failed to load blendshape list.", {"error": str(exc)})
        raise


def _target_renderer_paths(adjustments: list[Any]) -> list[str]:
    return sorted({
        path for row in adjustments if isinstance(row, dict)
        if (path := str(row.get("rendererPath") or row.get("renderer_path") or "").strip())
    })


def _preview_manual_blendshapes_adapter(request: ManualBlendshapeApplyRequest) -> dict[str, Any]:
    try:
        if not request.adjustments:
            raise RuntimeError("No blendshape adjustments were provided.")

        settings = load_dashboard_settings(request)
        export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(
            settings, request, renderer_paths=sorted({item.renderer_path for item in request.adjustments}) if request.avatar else None
        )
        selected_avatar = resolve_avatar_selection(export_payload, request.avatar)
        remember_loaded_avatar(selected_avatar.avatar_name, selected_avatar.avatar_path)

        validated_adjustments = []
        skipped_adjustments: list[dict[str, Any]] = []
        undo_items: list[dict[str, Any]] = []
        allowed_targets = build_allowed_blendshape_index(export_payload, selected_avatar.avatar_path)
        locked_targets = build_locked_blendshape_set(
            AVATAR_TUNING_STORES.load_locked_blendshapes(selected_avatar.avatar_path)
        )
        for item in request.adjustments:
            key = (item.renderer_path, item.blendshape_name)
            if key not in allowed_targets:
                skipped_adjustments.append(
                    {
                        "rendererPath": item.renderer_path,
                        "blendshapeName": item.blendshape_name,
                        "reason": "missing_blendshape",
                    }
                )
                continue
            if is_blendshape_locked(item.renderer_path, item.blendshape_name, locked_targets):
                skipped_adjustments.append(
                    {
                        "rendererPath": item.renderer_path,
                        "blendshapeName": item.blendshape_name,
                        "reason": "locked",
                    }
                )
                continue

            current_weight = allowed_targets[key]["currentWeight"]
            previous_weight = current_weight if item.previous_weight is None else item.previous_weight
            validated_adjustments.append(
                {
                    "rendererPath": item.renderer_path,
                    "blendshapeName": item.blendshape_name,
                    "targetWeight": vision_audit.clamp_blendshape_weight(item.target_weight),
                }
            )
            undo_items.append(
                {
                    "rendererPath": item.renderer_path,
                    "blendshapeName": item.blendshape_name,
                    "targetWeight": previous_weight,
                }
            )

        if not validated_adjustments:
            emit_log(
                "warning",
                "blendshape",
                "No manual blendshape adjustments were applied after lock/missing-target filtering.",
                {"avatarPath": selected_avatar.avatar_path, "skippedCount": len(skipped_adjustments)},
            )
            return {
                "ok": True,
                "selectedAvatar": serialize_selected_avatar(selected_avatar),
                "executionMode": "mock" if using_mock_execute else "live-unity",
                "result": None,
                "appliedAdjustments": [],
                "skippedAdjustments": skipped_adjustments,
                "undoDepth": AVATAR_TUNING_UNDO.depth(selected_avatar.avatar_path),
            }

        if using_mock_execute:
            apply_payload = render_manual_blendshape_payload_json(selected_avatar.avatar_path, validated_adjustments)
            result = mock_execute_payload(apply_payload, selected_avatar, export_source)
        else:
            result = apply_blendshapes_direct(settings, selected_avatar.avatar_path, validated_adjustments)

        undo_depth = AVATAR_TUNING_UNDO.push(selected_avatar.avatar_path, undo_items)
        emit_log(
            "success",
            "blendshape",
            "Manual blendshape adjustments applied.",
            {"avatarPath": selected_avatar.avatar_path, "count": len(validated_adjustments)},
        )
        return {
            "ok": True,
            "selectedAvatar": serialize_selected_avatar(selected_avatar),
            "executionMode": "mock" if using_mock_execute else "live-unity",
            "result": backend_values.serialize_result(result),
            "appliedAdjustments": validated_adjustments,
            "skippedAdjustments": skipped_adjustments,
            "undoDepth": undo_depth,
            **blendshape_diagnostics.build_co_active_diagnostics_from_targets(allowed_targets, validated_adjustments),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "blendshape", "Failed to apply manual blendshape adjustments.", {"error": str(exc)})
        raise


def load_tuning_store(path: Path, default_payload: dict[str, Any]) -> dict[str, Any]:
    if not path.exists():
        return json.loads(json.dumps(default_payload))

    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"Tuning store is not valid JSON: {path}") from exc

    if not isinstance(payload, dict):
        raise RuntimeError(f"Tuning store must be a JSON object: {path}")

    merged = json.loads(json.dumps(default_payload))
    merged.update(payload)
    return merged


def save_tuning_store(path: Path, payload: dict[str, Any]) -> None:
    with TUNING_STORE_LOCK:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_suffix(path.suffix + ".tmp")
        temp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp_path.replace(path)


def tuning_timestamp() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def make_tuning_id(prefix: str) -> str:
    return f"{prefix}_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}"


normalize_locked_blendshape_item = AvatarTuningStoreService.normalize_locked_item
trim_presets_for_avatar = AvatarTuningStoreService.trim_presets_for_avatar


def normalize_locked_blendshape_list(items: list[dict[str, Any]] | list[Any]) -> list[dict[str, str]]:
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in items or []:
        normalized_item = normalize_locked_blendshape_item(item)
        if normalized_item is None:
            continue
        key = (normalized_item["rendererPath"], normalized_item["blendshapeName"])
        if key in seen:
            continue
        seen.add(key)
        normalized.append(normalized_item)
    return normalized


def _ai_select_tuning_locks_adapter(request: TuningLocksAiSelectRequest) -> dict[str, Any]:
    instruction = request.selection_instruction.strip()
    if not instruction:
        raise AvatarTuningError("selection_instruction is required for AI lock selection.")

    settings = load_dashboard_settings(request)
    if provider_requires_api_key(settings.llm_provider) and not settings.llm_api_key:
        raise AvatarTuningError(f"{provider_display_name(settings.llm_provider)} API key is empty.")

    candidates = normalize_ai_lock_candidates(request.candidate_blendshapes)
    if not candidates:
        raise AvatarTuningError("No candidate Blendshapes were provided for AI lock selection.")

    current_locked = normalize_locked_blendshape_list(request.current_locked_blendshapes)
    prompt = build_ai_lock_selection_prompt(
        action=request.action,
        instruction=instruction,
        candidates=candidates,
        current_locked=current_locked,
    )
    try:
        raw_response = request_llm_plan(settings, prompt)
        raw_json = extract_json_block(raw_response)
        payload = json.loads(raw_json) if raw_json else {}
    except Exception as exc:  # noqa: BLE001
        raise AvatarTuningError(f"AI lock selection failed: {exc}") from exc

    selected = validate_ai_lock_selection(payload, candidates)
    if request.action == "unlock":
        locked_keys = {
            (item["rendererPath"], item["blendshapeName"])
            for item in current_locked
        }
        selected = [
            item
            for item in selected
            if (item["rendererPath"], item["blendshapeName"]) in locked_keys
        ]
    emit_log(
        "info",
        "blendshape",
        "AI lock selection completed.",
        {"action": request.action, "instruction": instruction, "selectedCount": len(selected)},
    )
    return {
        "ok": True,
        "action": request.action,
        "instruction": instruction,
        "selectedBlendshapes": selected,
        "warnings": payload.get("warnings") if isinstance(payload.get("warnings"), list) else [],
        "rawSummary": str(payload.get("summary") or ""),
    }


def normalize_ai_lock_candidates(items: list[dict[str, Any]] | list[Any]) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        renderer_path = str(item.get("rendererPath") or item.get("renderer_path") or "").strip()
        blendshape_name = str(item.get("blendshapeName") or item.get("blendshape_name") or item.get("blendshape") or "").strip()
        if not blendshape_name:
            continue
        key = (renderer_path, blendshape_name)
        if key in seen:
            continue
        seen.add(key)
        candidates.append(
            {
                "rendererPath": renderer_path,
                "blendshapeName": blendshape_name,
                "currentWeight": item.get("currentWeight", item.get("current_weight", 0)),
                "rendererName": item.get("rendererName", item.get("renderer_name", "")),
            }
        )
    return candidates[:400]


def build_ai_lock_selection_prompt(
    action: str,
    instruction: str,
    candidates: list[dict[str, Any]],
    current_locked: list[dict[str, str]],
) -> str:
    schema = {
        "summary": "Selected eye and mouth-corner blendshapes.",
        "selected": [
            {
                "rendererPath": "Avatar/Body",
                "blendshapeName": "eye_smile_L",
                "reason": "Matches the requested eye area.",
            }
        ],
        "warnings": [],
    }
    return (
        "You are helping a VRChat avatar editor choose which face Blendshapes should be locked or unlocked.\n"
        "Return JSON only. Do not output Markdown.\n"
        "Only select exact rendererPath and blendshapeName pairs from the candidate list.\n"
        "If the action is unlock, only select candidates that are already listed in Current locked Blendshapes.\n"
        "Prefer conservative, semantically relevant selections. If the user asks for eyes, choose eye/eyelid/pupil-related names; "
        "if mouth or smile, choose mouth/lip/corner/smile-related names; if brows, choose brow/eyebrow-related names.\n"
        "Do not select unrelated body, clothing, hair, or accessory blendshapes.\n"
        f"Requested action: {action}.\n"
        f"User selection instruction: {instruction}\n"
        f"Current locked Blendshapes: {json.dumps(current_locked, ensure_ascii=False)}\n"
        f"Output JSON shape example: {json.dumps(schema, ensure_ascii=False)}\n\n"
        f"Candidate Blendshapes:\n{json.dumps(candidates, ensure_ascii=False, indent=2)}"
    )


def validate_ai_lock_selection(payload: Any, candidates: list[dict[str, Any]]) -> list[dict[str, str]]:
    if not isinstance(payload, dict):
        return []
    allowed = {
        (str(item.get("rendererPath") or ""), str(item.get("blendshapeName") or ""))
        for item in candidates
    }
    selected = payload.get("selected") or payload.get("selectedBlendshapes") or payload.get("blendshapes") or []
    if not isinstance(selected, list):
        return []
    normalized: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in selected:
        candidate = normalize_locked_blendshape_item(item)
        if candidate is None:
            continue
        key = (candidate["rendererPath"], candidate["blendshapeName"])
        if key not in allowed or key in seen:
            continue
        seen.add(key)
        normalized.append(candidate)
    return normalized


def build_locked_blendshape_set(locked_blendshapes: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {
        (
            str(item.get("rendererPath") or item.get("renderer_path") or ""),
            str(item.get("blendshapeName") or item.get("blendshape_name") or item.get("blendshape") or ""),
        )
        for item in normalize_locked_blendshape_list(locked_blendshapes)
    }


def is_blendshape_locked(renderer_path: str, blendshape_name: str, locked_targets: set[tuple[str, str]]) -> bool:
    return (renderer_path, blendshape_name) in locked_targets or ("", blendshape_name) in locked_targets


def filter_plan_locked_blendshapes(plan: Any, locked_blendshapes: list[dict[str, Any]]) -> Any:
    locked_targets = build_locked_blendshape_set(locked_blendshapes)
    if not locked_targets:
        return plan

    kept = []
    dropped = []
    for adjustment in plan.adjustments:
        if is_blendshape_locked(adjustment.renderer_path, adjustment.blendshape_name, locked_targets):
            dropped.append(adjustment)
            continue
        kept.append(adjustment)

    if not dropped:
        return plan

    warnings = list(getattr(plan, "warnings", []) or [])
    warnings.append(
        "Skipped locked Blendshape adjustments: "
        + ", ".join(f"{item.renderer_path}::{item.blendshape_name}" for item in dropped[:8])
    )
    return plan.__class__(summary=plan.summary, warnings=warnings, adjustments=kept)


def filter_planning_payload_locked_blendshapes(payload: dict[str, Any], locked_blendshapes: list[dict[str, Any]]) -> dict[str, Any]:
    locked_targets = build_locked_blendshape_set(locked_blendshapes)
    if not locked_targets:
        return payload

    filtered_payload = json.loads(json.dumps(payload))
    renderer_count = 0
    blendshape_count = 0
    filtered_avatars: list[dict[str, Any]] = []

    for avatar in filtered_payload.get("avatars") or []:
        filtered_renderers: list[dict[str, Any]] = []
        for renderer in avatar.get("renderers") or []:
            renderer_path = str(renderer.get("rendererPath") or renderer.get("path") or "")
            kept_blendshapes = []
            for blendshape in renderer.get("blendshapes") or []:
                blendshape_name = str(blendshape.get("name") or blendshape.get("blendshapeName") or "")
                if is_blendshape_locked(renderer_path, blendshape_name, locked_targets):
                    continue
                kept_blendshapes.append(blendshape)
            if not kept_blendshapes:
                continue
            renderer["blendshapes"] = kept_blendshapes
            renderer["blendshapeCount"] = len(kept_blendshapes)
            filtered_renderers.append(renderer)
            blendshape_count += len(kept_blendshapes)

        if filtered_renderers:
            avatar["renderers"] = filtered_renderers
            filtered_avatars.append(avatar)
            renderer_count += len(filtered_renderers)

    filtered_payload["avatars"] = filtered_avatars
    summary = dict(filtered_payload.get("summary") or {})
    summary["avatarCount"] = len(filtered_avatars)
    summary["rendererCount"] = renderer_count
    summary["blendshapeCount"] = blendshape_count
    filtered_payload["summary"] = summary
    filtered_payload["lockedBlendshapeFilter"] = {
        "scope": "unlocked_blendshapes_only",
        "lockedCount": len(locked_targets),
        "note": "Locked Blendshapes are hidden from planning and also blocked during apply.",
    }
    return filtered_payload


def build_tuning_history_record(
    *,
    request: DashboardRequest,
    settings: Settings,
    selected_avatar: SelectedAvatar,
    plan: Any,
    change_preview: list[dict[str, Any]],
    reference_context: dict[str, Any] | None,
    locked_blendshapes: list[dict[str, Any]],
    applied: bool,
    visual_proof: dict[str, Any] | None,
    artifacts: dict[str, Any] | None,
) -> dict[str, Any]:
    return {
        "id": make_tuning_id("hist"),
        "created_at": tuning_timestamp(),
        "avatar_name": selected_avatar.avatar_name,
        "avatar_path": selected_avatar.avatar_path,
        "user_prompt": request.instruction or "",
        "provider": provider_display_name(settings.llm_provider),
        "provider_id": settings.llm_provider,
        "model": settings.llm_model,
        "reference_image_count": int((reference_context or {}).get("count") or 0),
        "applied": bool(applied),
        "changes": tuning_changes_from_preview(change_preview),
        "locked_blendshapes": normalize_locked_blendshape_list(locked_blendshapes),
        "notes": "",
        "label": "",
        "thumbnail_paths": extract_tuning_thumbnail_paths(visual_proof),
        "artifacts": artifacts or {},
        "summary": getattr(plan, "summary", "") or "",
        "warnings": list(getattr(plan, "warnings", []) or []),
    }


def tuning_changes_from_preview(change_preview: list[dict[str, Any]]) -> list[dict[str, Any]]:
    changes: list[dict[str, Any]] = []
    for item in change_preview or []:
        before = vision_audit.clamp_blendshape_weight(item.get("previousWeight", 0.0))
        after = vision_audit.clamp_blendshape_weight(item.get("targetWeight", before))
        changes.append(
            {
                "avatar_path": str(item.get("avatarPath") or ""),
                "renderer_path": str(item.get("rendererPath") or ""),
                "blendshape": str(item.get("blendshapeName") or ""),
                "before": before,
                "after": after,
                "delta": after - before,
                "reason": str(item.get("reason") or ""),
                "confidence": vision_audit.clamp01(item.get("confidence", 0.0)),
            }
        )
    return changes


def extract_tuning_thumbnail_paths(visual_proof: dict[str, Any] | None) -> dict[str, str]:
    if not isinstance(visual_proof, dict):
        return {}
    thumbnails: dict[str, str] = {}
    for key in ("before", "after"):
        image_path = (visual_proof.get(key) or {}).get("imagePath") if isinstance(visual_proof.get(key), dict) else None
        if image_path:
            thumbnails[key] = str(image_path)
    return thumbnails


def _preview_saved_tuning_history_adapter(history_id: str, request: DashboardRequest) -> dict[str, Any]:
    try:
        record = AVATAR_TUNING_STORES.find_history(history_id)
        payload = apply_saved_tuning_payload(record, request, source_type="history")
        AVATAR_TUNING_STORES.mark_history_applied(history_id)
        payload["historyRecord"] = AVATAR_TUNING_STORES.find_history(history_id)
        return payload
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "preset", "Failed to reapply tuning history.", {"historyId": history_id, "error": str(exc)})
        raise


def _preview_saved_tuning_preset_adapter(preset_id: str, request: DashboardRequest) -> dict[str, Any]:
    try:
        preset = AVATAR_TUNING_STORES.find_preset(preset_id)
        payload = apply_saved_tuning_payload(preset, request, source_type="preset")
        AVATAR_TUNING_STORES.mark_preset_applied(preset_id)
        payload["preset"] = AVATAR_TUNING_STORES.find_preset(preset_id)
        return payload
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "preset", "Failed to apply tuning preset.", {"presetId": preset_id, "error": str(exc)})
        raise


def apply_saved_tuning_payload(saved_payload: dict[str, Any], request: DashboardRequest, source_type: str) -> dict[str, Any]:
    settings = load_dashboard_settings(request)
    export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(settings, request)
    avatar_hint = request.avatar or saved_payload.get("avatar_path") or saved_payload.get("avatar_name")
    selected_avatar = resolve_avatar_selection(export_payload, avatar_hint)
    remember_loaded_avatar(selected_avatar.avatar_name, selected_avatar.avatar_path)

    allowed_targets = build_allowed_blendshape_index(export_payload, selected_avatar.avatar_path)
    locked_blendshapes = AVATAR_TUNING_STORES.load_locked_blendshapes(
        selected_avatar.avatar_path
    )
    locked_targets = build_locked_blendshape_set(locked_blendshapes)
    direct_adjustments: list[dict[str, Any]] = []
    undo_items: list[dict[str, Any]] = []
    change_preview: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for change in saved_payload.get("changes") or []:
        renderer_path = str(change.get("renderer_path") or change.get("rendererPath") or "")
        blendshape_name = str(change.get("blendshape") or change.get("blendshapeName") or change.get("blendshape_name") or "")
        key = (renderer_path, blendshape_name)
        if key not in allowed_targets:
            skipped.append({"rendererPath": renderer_path, "blendshapeName": blendshape_name, "reason": "missing_blendshape"})
            continue
        if is_blendshape_locked(renderer_path, blendshape_name, locked_targets):
            skipped.append({"rendererPath": renderer_path, "blendshapeName": blendshape_name, "reason": "locked"})
            continue

        current_weight = vision_audit.clamp_blendshape_weight(allowed_targets[key].get("currentWeight", 0.0))
        target_weight = vision_audit.clamp_blendshape_weight(change.get("after", change.get("targetWeight", current_weight)))
        direct_adjustments.append(
            {
                "rendererPath": renderer_path,
                "blendshapeName": blendshape_name,
                "targetWeight": target_weight,
            }
        )
        undo_items.append(
            {
                "rendererPath": renderer_path,
                "blendshapeName": blendshape_name,
                "targetWeight": current_weight,
            }
        )
        change_preview.append(
            {
                "avatarPath": selected_avatar.avatar_path,
                "rendererPath": renderer_path,
                "blendshapeName": blendshape_name,
                "previousWeight": current_weight,
                "targetWeight": target_weight,
                "delta": target_weight - current_weight,
                "reason": str(change.get("reason") or f"Reapply saved {source_type} after value."),
                "confidence": vision_audit.clamp01(change.get("confidence", 1.0)),
            }
        )

    result: McpResult | None = None
    if direct_adjustments:
        if using_mock_execute:
            apply_payload = render_manual_blendshape_payload_json(selected_avatar.avatar_path, direct_adjustments)
            result = mock_execute_payload(apply_payload, selected_avatar, export_source)
        else:
            result = apply_blendshapes_direct(settings, selected_avatar.avatar_path, direct_adjustments)
        AVATAR_TUNING_UNDO.push(selected_avatar.avatar_path, undo_items)

    emit_log(
        "success" if direct_adjustments else "warning",
        "preset",
        f"Applied saved tuning {source_type}." if direct_adjustments else f"No saved tuning {source_type} changes were applied.",
        {"avatarPath": selected_avatar.avatar_path, "appliedCount": len(direct_adjustments), "skippedCount": len(skipped)},
    )
    return {
        "ok": True,
        "sourceType": source_type,
        "selectedAvatar": serialize_selected_avatar(selected_avatar),
        "executionMode": "mock" if using_mock_execute else "live-unity",
        "result": backend_values.serialize_result(result),
        "appliedAdjustments": direct_adjustments,
        "skippedAdjustments": skipped,
        "changePreview": change_preview,
        "lockedBlendshapes": locked_blendshapes,
        "undoDepth": AVATAR_TUNING_UNDO.depth(selected_avatar.avatar_path),
    }


def _resolve_avatar_tuning_live_context(
    arguments: dict[str, Any],
    avatar_hint: str | None,
) -> AvatarTuningLiveContext:
    request = build_agent_dashboard_request(arguments)
    settings = load_dashboard_settings(request)
    export_payload, _export_source, using_mock_execute = unity_results.load_dashboard_export_payload(
        settings,
        request,
        renderer_paths=_target_renderer_paths(arguments["adjustments"])
        if avatar_hint and arguments.get("adjustments") else None,
    )
    selected_avatar = resolve_avatar_selection(
        export_payload,
        avatar_hint or request.avatar,
    )
    return AvatarTuningLiveContext(
        settings=settings,
        avatar_name=selected_avatar.avatar_name,
        avatar_path=selected_avatar.avatar_path,
        allowed_targets=build_allowed_blendshape_index(
            export_payload,
            selected_avatar.avatar_path,
        ),
        locked_blendshapes=AVATAR_TUNING_STORES.load_locked_blendshapes(
            selected_avatar.avatar_path
        ),
        using_mock_execute=using_mock_execute,
        selected_avatar=selected_avatar,
    )


def _prepare_face_tuning_state(arguments: dict[str, Any]) -> PreparedFaceTuningState:
    """Generate and validate a face plan before, never during, approval execution."""
    request = build_agent_dashboard_request(arguments)
    settings = load_dashboard_settings(request)
    export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(settings, request)
    selected_avatar = resolve_avatar_selection(export_payload, request.avatar)
    remember_loaded_avatar(selected_avatar.avatar_name, selected_avatar.avatar_path)
    locked_blendshapes = AVATAR_TUNING_STORES.load_locked_blendshapes(
        selected_avatar.avatar_path
    )
    planning_payload = filter_planning_payload_to_face_blendshapes(
        build_planning_payload(export_payload, selected_avatar),
        scope=resolve_blendshape_filter_scope(request),
    )
    planning_payload = filter_planning_payload_locked_blendshapes(planning_payload, locked_blendshapes)
    if int((planning_payload.get("summary") or {}).get("blendshapeCount", 0) or 0) == 0:
        raise RuntimeError("No unlocked face-related Blendshapes are available for the selected avatar.")
    reference_context: dict[str, Any] | None = None
    if request.plan_json:
        plan = read_plan_json(resolve_local_path(request.plan_json))
    else:
        if not request.instruction:
            raise RuntimeError("instruction is required unless a local plan_json path is provided.")
        reference_context = vision_audit.build_reference_image_context(request)
        plan = create_blendshape_plan(
            settings,
            planning_payload,
            request.instruction,
            reference_image_paths=reference_context.get("imagePaths") if reference_context else None,
            reference_image_labels=reference_context.get("imageLabels") if reference_context else None,
        )
    min_confidence = request.min_confidence if request.min_confidence is not None else settings.min_confidence
    plan = validate_plan(plan, planning_payload, selected_avatar, min_confidence, request.allow_low_confidence)
    plan = filter_plan_locked_blendshapes(plan, locked_blendshapes)
    direct_adjustments = build_direct_blendshape_adjustments_from_plan(plan)
    if not direct_adjustments:
        raise RuntimeError("The prepared face-tuning plan contains no writable Blendshape adjustments.")
    change_preview = build_plan_change_preview(plan, export_payload, selected_avatar)
    return PreparedFaceTuningState(
        context=AvatarTuningLiveContext(
            settings=settings,
            avatar_name=selected_avatar.avatar_name,
            avatar_path=selected_avatar.avatar_path,
            allowed_targets=build_allowed_blendshape_index(
                export_payload,
                selected_avatar.avatar_path,
            ),
            locked_blendshapes=locked_blendshapes,
            using_mock_execute=using_mock_execute,
            selected_avatar=selected_avatar,
        ),
        plan=plan.model_dump(),
        direct_adjustments=direct_adjustments,
        change_preview=change_preview,
        undo_items=build_undo_items_from_change_preview(change_preview),
        reference_context=reference_context,
        preview=render_preview(selected_avatar, plan, export_source, using_mock_execute),
        apply_payload=render_apply_payload_json(selected_avatar, plan),
        export_source=export_source,
    )


def _avatar_tuning_face_adjustments(
    plan_payload: dict[str, Any],
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    plan = BlendshapePlan(**plan_payload)
    return plan.model_dump(), build_direct_blendshape_adjustments_from_plan(plan)


def _render_avatar_tuning_face_summary(
    _arguments: dict[str, Any],
    context: AvatarTuningLiveContext,
    _evidence: dict[str, Any],
    result: Any,
    normalized_plan: dict[str, Any],
) -> Any:
    return render_summary(
        context.selected_avatar,
        BlendshapePlan(**normalized_plan),
        result,
        False,
    )


def _save_avatar_tuning_face_artifacts(
    arguments: dict[str, Any],
    _context: AvatarTuningLiveContext,
    evidence: dict[str, Any],
    result: Any,
    normalized_plan: dict[str, Any],
    summary: Any,
) -> Any:
    request = build_agent_dashboard_request(arguments)
    if not request.save_artifacts:
        return None
    return save_dashboard_artifacts(
        BlendshapePlan(**normalized_plan),
        str(evidence.get("applyPayload") or ""),
        evidence.get("preview") or {},
        result,
        summary,
    )


def _save_avatar_tuning_face_history(
    arguments: dict[str, Any],
    context: AvatarTuningLiveContext,
    evidence: dict[str, Any],
    _result: Any,
    normalized_plan: dict[str, Any],
    _summary: Any,
    artifacts: Any,
) -> Any:
    request = build_agent_dashboard_request(arguments)
    return AVATAR_TUNING_STORES.save_history_record(
        build_tuning_history_record(
            request=request,
            settings=context.settings,
            selected_avatar=context.selected_avatar,
            plan=BlendshapePlan(**normalized_plan),
            change_preview=list(evidence.get("changePreview") or []),
            reference_context=evidence.get("referenceContext"),
            locked_blendshapes=list(evidence.get("lockedBlendshapes") or []),
            applied=True,
            visual_proof={
                "status": "unavailable",
                "reason": (
                    "Capture is deferred to a separately approved screenshot write."
                ),
            },
            artifacts=artifacts,
        )
    )


def _run_face_tuning_adapter(request: DashboardRequest, execute: bool) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(settings, request)
        selected_avatar = resolve_avatar_selection(export_payload, request.avatar)
        remember_loaded_avatar(selected_avatar.avatar_name, selected_avatar.avatar_path)
        locked_blendshapes = AVATAR_TUNING_STORES.load_locked_blendshapes(
            selected_avatar.avatar_path
        )
        planning_payload = filter_planning_payload_to_face_blendshapes(
            build_planning_payload(export_payload, selected_avatar),
            scope=resolve_blendshape_filter_scope(request),
        )
        planning_payload = filter_planning_payload_locked_blendshapes(planning_payload, locked_blendshapes)
        face_blendshape_count = int((planning_payload.get("summary") or {}).get("blendshapeCount", 0) or 0)
        if face_blendshape_count == 0:
            if locked_blendshapes:
                raise RuntimeError("All available face-related Blendshapes are currently locked. Unlock at least one Blendshape before rerolling.")
            raise RuntimeError(
                "No face-related blendshapes were found for the selected avatar. "
                "The natural-language face editor only exposes eye, brow, mouth, jaw/face, nose, tongue, teeth, ear, and VRC viseme blendshapes."
            )

        emit_log(
            "info",
            "pipeline",
            "Pipeline started.",
            {
                "avatarPath": selected_avatar.avatar_path,
                "mode": "execute" if execute else "plan",
                "executionMode": "mock" if using_mock_execute else "live-unity",
                "source": export_source,
                "faceBlendshapeCount": face_blendshape_count,
                "lockedBlendshapeCount": len(locked_blendshapes),
            },
        )

        reference_context: dict[str, Any] | None = None
        if request.plan_json:
            plan = read_plan_json(resolve_local_path(request.plan_json))
            emit_log("info", "pipeline", "Loaded local plan JSON.", {"planJson": request.plan_json})
        else:
            if not request.instruction:
                raise RuntimeError("instruction is required unless a local plan_json path is provided.")
            reference_context = vision_audit.build_reference_image_context(request)
            plan = create_blendshape_plan(
                settings,
                planning_payload,
                request.instruction,
                reference_image_paths=reference_context.get("imagePaths") if reference_context else None,
                reference_image_labels=reference_context.get("imageLabels") if reference_context else None,
            )
            emit_log(
                "info",
                "pipeline",
                "LLM plan generated.",
                {
                    "instruction": request.instruction,
                    "provider": settings.llm_provider,
                    "model": settings.llm_model,
                    "referenceImageCount": reference_context.get("count") if reference_context else 0,
                },
            )

        min_confidence = request.min_confidence if request.min_confidence is not None else settings.min_confidence
        plan = validate_plan(
            plan=plan,
            export_payload=planning_payload,
            selected_avatar=selected_avatar,
            min_confidence=min_confidence,
            allow_low_confidence=request.allow_low_confidence,
        )
        plan = filter_plan_locked_blendshapes(plan, locked_blendshapes)

        for adjustment in plan.adjustments:
            emit_log(
                "info",
                "blendshape",
                f"{adjustment.blendshape_name} -> {adjustment.target_weight:.2f}",
                {
                    "avatarPath": adjustment.avatar_path,
                    "rendererPath": adjustment.renderer_path,
                    "confidence": adjustment.confidence,
                },
            )

        preview = render_preview(selected_avatar, plan, export_source, using_mock_execute)
        apply_payload_json = render_apply_payload_json(selected_avatar, plan)
        change_preview = build_plan_change_preview(plan, export_payload, selected_avatar)
        visual_proof: dict[str, Any] | None = None
        verified_changes: list[dict[str, Any]] = []

        result: McpResult | None = None
        summary: str | None = None
        if execute:
            emit_log("info", "pipeline", "Executing blendshape plan.", {"executionMode": "mock" if using_mock_execute else "live-unity"})
            if not plan.adjustments:
                emit_log("info", "pipeline", "Plan contains no blendshape adjustments; execution skipped.", {})
            elif using_mock_execute:
                result = mock_execute_payload(apply_payload_json, selected_avatar, export_source)
            else:
                visual_proof = {
                    "status": "unavailable",
                    "reason": "Capture is deferred to a separately approved screenshot write.",
                }
                direct_adjustments = build_direct_blendshape_adjustments_from_plan(plan)
                undo_items = build_undo_items_from_change_preview(change_preview)
                result = apply_blendshapes_direct(settings, selected_avatar.avatar_path, direct_adjustments)
                AVATAR_TUNING_UNDO.push(selected_avatar.avatar_path, undo_items)
                time.sleep(0.15)
                verified_changes = verify_live_blendshape_changes(
                    settings=settings,
                    selected_avatar=selected_avatar,
                    change_preview=change_preview,
                )
            summary = render_summary(selected_avatar, plan, result, using_mock_execute)
            emit_log(
                "success",
                "pipeline",
                "Pipeline execution finished.",
                {
                    "avatarPath": selected_avatar.avatar_path,
                    "adjustmentCount": len(plan.adjustments),
                    "executionMode": "mock" if using_mock_execute else "live-unity",
                },
            )
        else:
            emit_log("success", "pipeline", "Plan generated successfully.", {"adjustmentCount": len(plan.adjustments)})

        artifacts = None
        if request.save_artifacts:
            artifacts = save_dashboard_artifacts(plan, apply_payload_json, preview, result, summary)
            emit_log("info", "artifact", "Dashboard artifacts saved.", {"runDirectory": artifacts["runDirectory"]})

        history_record = AVATAR_TUNING_STORES.save_history_record(
            build_tuning_history_record(
                request=request,
                settings=settings,
                selected_avatar=selected_avatar,
                plan=plan,
                change_preview=change_preview,
                reference_context=reference_context,
                locked_blendshapes=locked_blendshapes,
                applied=execute,
                visual_proof=visual_proof,
                artifacts=artifacts,
            )
        )

        return {
            "exportSource": export_source,
            "executionMode": "mock" if using_mock_execute else "live-unity",
            "selectedAvatar": serialize_selected_avatar(selected_avatar),
            "availableAvatars": serialize_avatar_list(export_payload),
            "plan": plan.model_dump(),
            "changePreview": change_preview,
            "verifiedChanges": verified_changes,
            "visualProof": visual_proof,
            "referenceImage": reference_context,
            "preview": preview,
            "applyPayload": apply_payload_json,
            "result": backend_values.serialize_result(result),
            "summary": summary,
            "artifacts": artifacts,
            "historyRecord": history_record,
            "lockedBlendshapes": locked_blendshapes,
            "undoDepth": len(DASHBOARD_RUNTIME.manual_undo_stack.get(selected_avatar.avatar_path, [])),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "pipeline", "Pipeline failed.", {"error": str(exc)})
        raise


def serialize_avatar_list(export_payload: dict[str, Any]) -> list[dict[str, Any]]:
    avatars: list[dict[str, Any]] = []
    for avatar in export_payload.get("avatars") or []:
        renderers = avatar.get("renderers") or []
        blendshape_count = sum(len(renderer.get("blendshapes") or []) for renderer in renderers)
        avatars.append(
            {
                "avatarName": avatar.get("avatarName", "<unknown>"),
                "avatarPath": avatar.get("avatarPath", "<unknown path>"),
                "sceneName": avatar.get("sceneName", "<unknown scene>"),
                **observed_avatar_identity(avatar),
                "rendererCount": len(renderers),
                "blendshapeCount": blendshape_count,
                "isVrChatAvatar": avatar.get("isVrChatAvatar", False),
            }
        )

    return avatars


def resolve_blendshape_filter_scope(request: DashboardRequest) -> str:
    values = [
        str(value).strip().lower()
        for value in (request.scope, request.filter_scope)
        if value is not None and str(value).strip()
    ]
    if len(values) == 2 and values[0] != values[1]:
        raise RuntimeError("Conflicting scope and filterScope values.")
    scope = values[0] if values else "face"
    if scope not in {"face", "face_static", "face_unknown", "all"}:
        raise RuntimeError("scope/filterScope must be one of 'face', 'face_static', 'face_unknown', or 'all'.")
    return scope


def classify_face_blendshape_details(
    export_payload: dict[str, Any],
    selected_avatar: SelectedAvatar,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Classify face rows using their ordered authored section markers and names."""
    from vrchat_blendshape_agent import classify_face_blendshape_usage, parse_blendshape_section_marker

    avatar = next(
        avatar for avatar in export_payload.get("avatars") or []
        if avatar.get("avatarPath") == selected_avatar.avatar_path
    )
    rows: list[dict[str, Any]] = []
    counts: dict[str, int] = {"static_shape": 0, "expression": 0, "tracking": 0, "unknown": 0}
    for renderer in avatar.get("renderers") or []:
        author_section = None
        for blendshape in renderer.get("blendshapes") or []:
            marker = parse_blendshape_section_marker(blendshape.get("name", ""))
            if marker:
                author_section = marker
                continue
            classification = classify_face_blendshape_usage(
                renderer, blendshape, author_section,
                avatar_path=selected_avatar.avatar_path,
            )
            category = classification["usageCategory"]
            if category not in counts:
                continue
            counts[category] += 1
            rows.append({
                "avatarPath": selected_avatar.avatar_path,
                "avatarName": selected_avatar.avatar_name,
                "rendererName": renderer.get("rendererName", ""),
                "rendererPath": renderer.get("rendererPath", ""),
                "meshName": renderer.get("meshName", ""),
                "blendshapeName": blendshape.get("name", ""),
                "currentWeight": float(blendshape.get("currentWeight", 0.0) or 0.0),
                "normalizedWeight": float(blendshape.get("normalizedWeight", 0.0) or 0.0),
                **({"frameWeights": blendshape["frameWeights"]} if "frameWeights" in blendshape else {}),
                "index": int(blendshape.get("index", 0) or 0),
                "authorSection": author_section or "",
                **classification,
            })
    return rows, counts


def filter_avatar_to_blendshape_rows(
    export_payload: dict[str, Any],
    avatar_path: str,
    rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Return a copied avatar inventory containing only explicitly selected candidates."""
    avatar = next(
        avatar for avatar in export_payload.get("avatars") or []
        if avatar.get("avatarPath") == avatar_path
    )
    selected = {(row["rendererPath"], row["index"]) for row in rows}
    renderers = []
    for renderer in avatar.get("renderers") or []:
        path = renderer.get("rendererPath", "")
        blendshapes = [
            shape for shape in renderer.get("blendshapes") or []
            if (path, int(shape.get("index", 0) or 0)) in selected
        ]
        if not blendshapes:
            continue
        renderer_copy = dict(renderer)
        renderer_copy["blendshapes"] = blendshapes
        renderer_copy["blendshapeCount"] = len(blendshapes)
        renderers.append(renderer_copy)
    return {**avatar, "renderers": renderers}


def serialize_blendshape_details(
    export_payload: dict[str, Any],
    selected_avatar: SelectedAvatar,
    filter_scope: str = "face",
) -> list[dict[str, Any]]:
    avatar_payload = next(
        avatar for avatar in export_payload.get("avatars") or [] if avatar.get("avatarPath") == selected_avatar.avatar_path
    )
    details: list[dict[str, Any]] = []
    for renderer in avatar_payload.get("renderers") or []:
        renderer_path = renderer.get("rendererPath", "")
        renderer_name = renderer.get("rendererName", "")
        mesh_name = renderer.get("meshName", "")
        for blendshape in renderer.get("blendshapes") or []:
            if filter_scope == "face" and not is_face_related_blendshape(
                renderer, blendshape, avatar_path=selected_avatar.avatar_path
            ):
                continue
            details.append(
                {
                    "avatarPath": selected_avatar.avatar_path,
                    "avatarName": selected_avatar.avatar_name,
                    "rendererName": renderer_name,
                    "rendererPath": renderer_path,
                    "meshName": mesh_name,
                    "blendshapeName": blendshape.get("name", ""),
                    "currentWeight": float(blendshape.get("currentWeight", 0.0) or 0.0),
                    "normalizedWeight": float(blendshape.get("normalizedWeight", 0.0) or 0.0),
                    **({"frameWeights": blendshape["frameWeights"]} if "frameWeights" in blendshape else {}),
                    "index": int(blendshape.get("index", 0) or 0),
                }
            )
    return details


def build_allowed_blendshape_index(
    export_payload: dict[str, Any],
    avatar_path: str,
) -> dict[tuple[str, str], dict[str, Any]]:
    allowed: dict[tuple[str, str], dict[str, Any]] = {}
    for avatar in export_payload.get("avatars") or []:
        if avatar.get("avatarPath") != avatar_path:
            continue
        for renderer in avatar.get("renderers") or []:
            renderer_path = renderer.get("rendererPath", "")
            for blendshape in renderer.get("blendshapes") or []:
                allowed[(renderer_path, blendshape.get("name", ""))] = {
                    "currentWeight": float(blendshape.get("currentWeight", 0.0) or 0.0),
                }
    return allowed


def serialize_selected_avatar(selected_avatar: SelectedAvatar) -> dict[str, Any]:
    return {
        "avatarName": selected_avatar.avatar_name,
        "avatarPath": selected_avatar.avatar_path,
        "sceneName": selected_avatar.scene_name,
        "rendererCount": selected_avatar.renderer_count,
        "blendshapeCount": selected_avatar.blendshape_count,
    }


def render_manual_blendshape_payload_json(avatar_path: str, adjustments: list[dict[str, Any]]) -> str:
    payload = {
        "tool": "vrc_apply_blendshapes",
        "params": {
            "avatarPath": avatar_path,
            "adjustments": adjustments,
            "saveAssets": True,
        },
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def apply_blendshapes_direct(
    settings: Settings,
    avatar_path: str,
    adjustments: list[dict[str, Any]],
) -> McpResult:
    return invoke_unity_mcp(
        settings,
        "vrc_apply_blendshapes",
        {
            "avatarPath": avatar_path,
            "adjustments": adjustments,
            "saveAssets": True,
        },
    )


def build_direct_blendshape_adjustments_from_plan(plan: Any) -> list[dict[str, Any]]:
    return [
        {
            "rendererPath": adjustment.renderer_path,
            "blendshapeName": adjustment.blendshape_name,
            "targetWeight": adjustment.target_weight,
        }
        for adjustment in plan.adjustments
    ]


def build_plan_change_preview(
    plan: Any,
    export_payload: dict[str, Any],
    selected_avatar: SelectedAvatar,
) -> list[dict[str, Any]]:
    allowed_targets = build_allowed_blendshape_index(export_payload, selected_avatar.avatar_path)
    changes: list[dict[str, Any]] = []
    for adjustment in plan.adjustments:
        current_weight = allowed_targets.get(
            (adjustment.renderer_path, adjustment.blendshape_name),
            {},
        ).get("currentWeight", 0.0)
        target_weight = float(adjustment.target_weight)
        previous_weight = float(current_weight)
        changes.append(
            {
                "avatarPath": adjustment.avatar_path,
                "rendererPath": adjustment.renderer_path,
                "blendshapeName": adjustment.blendshape_name,
                "previousWeight": previous_weight,
                "targetWeight": target_weight,
                "delta": target_weight - previous_weight,
                "reason": adjustment.reason,
                "confidence": adjustment.confidence,
            }
        )
    return changes


def verify_live_blendshape_changes(
    settings: Settings,
    selected_avatar: SelectedAvatar | Mapping[str, Any],
    change_preview: list[dict[str, Any]],
    tolerance: float = 0.25,
) -> list[dict[str, Any]]:
    if not change_preview:
        return []

    try:
        # AvatarTuningLiveContext crosses a serialization boundary before the
        # post-write verifier runs.  Accept the serialized form while keeping
        # the selected avatar path explicit; do not fall back to another
        # avatar or to the current Unity selection.
        if isinstance(selected_avatar, Mapping):
            avatar_path = str(
                selected_avatar.get("avatarPath")
                or selected_avatar.get("avatar_path")
                or ""
            )
        else:
            avatar_path = str(getattr(selected_avatar, "avatar_path", "") or "")
        if not avatar_path:
            raise ValueError("Selected avatar path is missing for live verification.")
        export_payload = export_blendshapes(settings, renderer_paths=_target_renderer_paths(change_preview))
        live_index = build_allowed_blendshape_index(export_payload, avatar_path)
    except Exception as exc:
        emit_log("warning", "pipeline", "Failed to re-read blendshape export for verification.", {"error": str(exc)})
        return [
            {
                **item,
                "verified": False,
                "verificationStatus": "unreadable",
                "verificationError": str(exc),
            }
            for item in change_preview
        ]

    verified: list[dict[str, Any]] = []
    for item in change_preview:
        renderer_path = str(item.get("rendererPath") or "")
        blendshape_name = str(item.get("blendshapeName") or "")
        live_entry = live_index.get((renderer_path, blendshape_name))
        target_weight = float(item.get("targetWeight", 0.0) or 0.0)
        actual_weight = None
        if live_entry is not None:
            actual_weight = float(live_entry.get("currentWeight", 0.0) or 0.0)

        if actual_weight is None:
            status = "missing"
            verified_item = False
            difference = None
        else:
            difference = abs(actual_weight - target_weight)
            verified_item = difference <= tolerance
            status = "verified" if verified_item else "mismatch"

        verified.append(
            {
                **item,
                "actualWeight": actual_weight,
                "difference": difference,
                "verified": verified_item,
                "verificationStatus": status,
                "verificationTolerance": tolerance,
            }
        )

    emit_log(
        "info",
        "pipeline",
        "Blendshape live values re-read after execution.",
        {"verified": sum(1 for item in verified if item.get("verified")), "count": len(verified)},
    )
    return verified


def build_undo_items_from_change_preview(changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "rendererPath": str(item.get("rendererPath") or ""),
            "blendshapeName": str(item.get("blendshapeName") or ""),
            "targetWeight": float(item.get("previousWeight", 0.0) or 0.0),
        }
        for item in changes
    ]


def remember_loaded_avatar(avatar_name: str, avatar_path: str) -> None:
    DASHBOARD_RUNTIME.current_avatar_name = avatar_name
    DASHBOARD_RUNTIME.current_avatar_path = avatar_path


def save_dashboard_artifacts(
    plan: Any,
    apply_payload_json: str,
    preview: str,
    result: McpResult | None,
    summary: str | None,
) -> dict[str, Any]:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    run_dir = unity_results.DASHBOARD_ARTIFACTS_DIR / "runs" / timestamp
    latest_dir = unity_results.DASHBOARD_ARTIFACTS_DIR / "latest"

    run_dir.mkdir(parents=True, exist_ok=True)
    latest_dir.mkdir(parents=True, exist_ok=True)

    run_plan_path = run_dir / "plan.json"
    run_apply_payload_path = run_dir / "apply_payload.json"
    run_preview_path = run_dir / "preview.txt"
    run_summary_path = run_dir / "summary.txt"
    run_result_path = run_dir / "result.json"

    latest_plan_path = latest_dir / "plan.json"
    latest_apply_payload_path = latest_dir / "apply_payload.json"
    latest_preview_path = latest_dir / "preview.txt"
    latest_summary_path = latest_dir / "summary.txt"
    latest_result_path = latest_dir / "result.json"

    save_plan(run_plan_path, plan)
    save_plan(latest_plan_path, plan)
    save_text(run_apply_payload_path, apply_payload_json)
    save_text(latest_apply_payload_path, apply_payload_json)
    save_text(run_preview_path, preview)
    save_text(latest_preview_path, preview)

    if summary:
        save_text(run_summary_path, summary)
        save_text(latest_summary_path, summary)

    if result:
        save_result(run_result_path, result)
        save_result(latest_result_path, result)

    return {
        "runDirectory": str(run_dir),
        "latestDirectory": str(latest_dir),
        "files": {
            "plan": str(run_plan_path),
            "applyPayload": str(run_apply_payload_path),
            "preview": str(run_preview_path),
            "summary": str(run_summary_path) if summary else None,
            "result": str(run_result_path) if result else None,
        },
    }


def _preview_agent_blendshape_adapter(params: dict[str, Any]) -> dict[str, Any]:
    params = dict(params or {})
    avatar_path = str(params.get("avatar_path") or params.get("avatarPath") or params.get("avatar") or "").strip()
    if not avatar_path:
        raise RuntimeError("avatar_path is required for blendshape apply preview.")
    adjustments = params.get("adjustments")
    if not isinstance(adjustments, list):
        raise RuntimeError("adjustments must be a list.")
    if not adjustments:
        raise RuntimeError("No blendshape adjustments were provided.")

    # The agent preview is deliberately read-only, but it still needs the same
    # project-scoped export used by the manual editor.  Rendering JSON alone
    # made a typo in a renderer or BlendShape look like a successful preview.
    # Keep the old payload-only compatibility path for callers that provide no
    # project context at all; there is no live avatar against which such a
    # request could truthfully be checked.  Agent calls with a projectPath (the
    # normal path) always take the strict live-export path below.
    has_project_context = any(
        str(params.get(key) or "").strip()
        for key in ("projectPath", "project_path", "projectRoot", "project_root", "unityInstance", "unity_instance")
    ) or bool(str(getattr(workspace_selection.DASHBOARD_STATE, "selected_project_path", "") or "").strip())
    request = build_agent_dashboard_request(params)
    selected_avatar = None
    export_source = "payload-only-compatibility"
    using_mock_execute = False
    allowed_targets: dict[tuple[str, str], dict[str, Any]] = {}
    if has_project_context:
        settings = load_dashboard_settings(request)
        export_payload, export_source, using_mock_execute = unity_results.load_dashboard_export_payload(
            settings, request, renderer_paths=_target_renderer_paths(adjustments)
        )
        selected_avatar = resolve_avatar_selection(export_payload, request.avatar)
        allowed_targets = build_allowed_blendshape_index(export_payload, selected_avatar.avatar_path)

    normalized: list[dict[str, Any]] = []
    change_preview: list[dict[str, Any]] = []
    invalid: list[str] = []
    for index, raw_item in enumerate(adjustments):
        if not isinstance(raw_item, dict):
            invalid.append(f"adjustments[{index}] must be an object")
            continue
        renderer_path = str(raw_item.get("rendererPath") or raw_item.get("renderer_path") or "").strip()
        blendshape_name = str(raw_item.get("blendshapeName") or raw_item.get("blendshape_name") or "").strip()
        if not renderer_path or not blendshape_name:
            invalid.append(f"adjustments[{index}] requires rendererPath and blendshapeName")
            continue
        if has_project_context and (renderer_path, blendshape_name) not in allowed_targets:
            invalid.append(
                f"adjustments[{index}] target not found: rendererPath={renderer_path!r}, "
                f"blendshapeName={blendshape_name!r}"
            )
            continue
        target_value = raw_item.get("targetWeight", raw_item.get("target_weight"))
        try:
            target_weight = float(target_value)
        except (TypeError, ValueError):
            invalid.append(f"adjustments[{index}].targetWeight must be a number")
            continue
        if not 0.0 <= target_weight <= 100.0:
            invalid.append(f"adjustments[{index}].targetWeight must be between 0 and 100")
            continue
        normalized.append(
            {
                "rendererPath": renderer_path,
                "blendshapeName": blendshape_name,
                "targetWeight": target_weight,
            }
        )
        if has_project_context:
            previous_weight = allowed_targets[(renderer_path, blendshape_name)]["currentWeight"]
            change_preview.append(
                {
                    "avatarPath": selected_avatar.avatar_path,
                    "rendererPath": renderer_path,
                    "blendshapeName": blendshape_name,
                    "previousWeight": previous_weight,
                    "targetWeight": target_weight,
                    "delta": target_weight - previous_weight,
                }
            )

    if invalid:
        raise RuntimeError("Invalid blendshape preview adjustments: " + "; ".join(invalid))

    output_avatar_path = selected_avatar.avatar_path if selected_avatar is not None else avatar_path
    payload = render_manual_blendshape_payload_json(output_avatar_path, normalized)
    return {
        "ok": True,
        "targetTool": "vrcforge_apply_blendshapes",
        "avatarPath": output_avatar_path,
        "adjustmentCount": len(normalized),
        "exportSource": export_source,
        "executionMode": "mock" if using_mock_execute else "live-unity",
        "applyPayload": payload,
        **({"changePreview": change_preview} if has_project_context else {}),
        **(blendshape_diagnostics.build_co_active_diagnostics(export_payload, output_avatar_path, normalized) if has_project_context else {}),
    }
