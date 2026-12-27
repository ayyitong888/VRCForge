"""Unity shader/material inspection, tuning, saved presets and Undo readback."""

from __future__ import annotations

import copy
import json
import math
import re
from pathlib import Path
from typing import Any, Callable, Literal, Mapping

from backend.common import values as backend_values
from backend.common.values import dedupe_strings, ensure_dict_payload, ensure_list_payload, normalize_string_list
from backend.tools.contracts import AgentGatewayError
from backend.unity import editor, results as unity_results, scene, tuning as avatar_tuning, vision_audit
from backend.unity.results import UnityOperationRejected
from dashboard_api_models import (
    ShaderMaterialApplyRequest,
    ShaderMaterialPlanRequest,
    ShaderMaterialRestoreRequest,
    ShaderMaterialScanRequest,
    ShaderTuningLocksUpdateRequest,
    ShaderTuningPresetCreateRequest,
    ShaderTuningPresetDuplicateRequest,
    ShaderTuningPresetRenameRequest,
    ShaderVisionReviewRequest,
)
from prepared_shader_tuning_writes import (
    SHADER_UNDO_LOCK,
    canonical_storage_value as shader_storage_value,
    require_avatar_material_scope,
    require_exact_evidence as require_exact_shader_evidence,
    require_shader_receipt_avatar,
    shader_scope_scan_arguments,
)
from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, install_prepared_calls, prepared_call, prepared_evidence
from shader_material_inventory import project_selected_material_summary, require_material_inventory
from vrchat_blendshape_agent import (
    Settings, UnityMcpError, create_material_tuning_plan, create_shader_visual_review,
    invoke_unity_mcp, provider_display_name,
)

map_write_error: Callable[[Exception], Exception]


load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]
capture_material_scan_result: Callable[[object], bool | None]
SHADER_TUNING_HISTORY_PATH: Path
SHADER_TUNING_PRESETS_PATH: Path
SHADER_TUNING_LOCKS_PATH: Path

MATERIAL_SEMANTIC_PROPERTIES = {
    "base_color",
    "main_saturation",
    "shade_color",
    "shadow_strength",
    "shadow_softness",
    "shadow_border",
    "smoothness",
    "specular_strength",
    "rim_color",
    "rim_strength",
    "emission_color",
    "emission_strength",
    "matcap_strength",
    "outline_color",
    "outline_width",
    "normal_strength",
    "dissolve_mode",
    "dissolve_shape",
    "dissolve_border",
    "dissolve_blur",
    "dissolve_direction_x",
    "dissolve_direction_y",
    "dissolve_direction_z",
}
MATERIAL_COLOR_PROPERTIES = {
    "base_color",
    "shade_color",
    "rim_color",
    "emission_color",
    "outline_color",
}
MATERIAL_NUMERIC_RANGES = {
    "outline_width": (0.0, 0.25),
    "normal_strength": (0.0, 2.0),
    "emission_strength": (0.0, 2.0),
    "dissolve_mode": (0.0, 3.0),
    "dissolve_shape": (0.0, 1.0),
    "dissolve_border": (-3.4028234663852886e38, 3.4028234663852886e38),
    "dissolve_blur": (0.0001, 3.4028234663852886e38),
    "dissolve_direction_x": (-1.0, 1.0),
    "dissolve_direction_y": (-1.0, 1.0),
    "dissolve_direction_z": (-1.0, 1.0),
}


def load_shader_tuning_history_store() -> dict[str, Any]:
    return avatar_tuning.load_tuning_store(
        SHADER_TUNING_HISTORY_PATH,
        {
            "type": "shader_tuning_history",
            "version": "0.2",
            "records": [],
        },
    )


def load_shader_tuning_preset_store() -> dict[str, Any]:
    return avatar_tuning.load_tuning_store(
        SHADER_TUNING_PRESETS_PATH,
        {
            "type": "shader_tuning_presets",
            "version": "0.2",
            "presets": [],
        },
    )


def load_shader_tuning_locks_store() -> dict[str, Any]:
    return avatar_tuning.load_tuning_store(
        SHADER_TUNING_LOCKS_PATH,
        {
            "type": "shader_tuning_locks",
            "version": "0.2",
            "avatars": {},
        },
    )


def load_shader_tuning_locks(avatar_path: str | None) -> dict[str, Any]:
    if not avatar_path:
        return {"lockedMaterials": [], "lockedProperties": []}
    store = load_shader_tuning_locks_store()
    avatars = store.get("avatars") if isinstance(store.get("avatars"), dict) else {}
    payload = avatars.get(avatar_path) if isinstance(avatars.get(avatar_path), dict) else {}
    return {
        "lockedMaterials": normalize_string_list(payload.get("lockedMaterials") or payload.get("locked_materials") or []),
        "lockedProperties": normalize_string_list(payload.get("lockedProperties") or payload.get("locked_properties") or []),
    }


def update_shader_tuning_locks_sync(request: ShaderTuningLocksUpdateRequest) -> dict[str, Any]:
    avatar_path = (request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path or "").strip()
    if not avatar_path:
        raise UnityOperationRejected(RuntimeError("avatar_path is required before updating shader locks."))

    locked_materials = normalize_string_list(request.locked_materials)
    locked_properties = normalize_string_list(request.locked_properties)
    store = load_shader_tuning_locks_store()
    avatars = store.get("avatars") if isinstance(store.get("avatars"), dict) else {}
    avatars[avatar_path] = {
        "lockedMaterials": locked_materials,
        "lockedProperties": locked_properties,
    }
    store["avatars"] = avatars
    avatar_tuning.save_tuning_store(SHADER_TUNING_LOCKS_PATH, store)
    emit_log(
        "info",
        "shader",
        "Shader material lock list updated.",
        {"avatarPath": avatar_path, "materials": len(locked_materials), "properties": len(locked_properties)},
    )
    return {
        "ok": True,
        "avatarPath": avatar_path,
        "lockedMaterials": locked_materials,
        "lockedProperties": locked_properties,
    }


def scan_shader_materials_sync(request: ShaderMaterialScanRequest) -> dict[str, Any]:
    if request.renderer_paths is not None:
        from renderer_material_slot_read import read_renderer_material_slots

        if request.material_ids or request.index_only or request.offset or request.limit or request.category_overrides:
            return {"ok": False, "error": "Remove materialIds, indexOnly, offset, limit and categoryOverrides to read exact rendererPaths."}
        return read_renderer_material_slots(
            request.project_path, request.avatar_path, request.renderer_paths,
            read_object=scene.get_gameobject_sync, read_property=editor.read_component_property_sync,
            inspect_material=editor.inspect_material_properties_sync,
        )
    try:
        settings = load_dashboard_settings(request)
        avatar_path = request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        inventory = scan_shader_materials_direct(
            settings,
            avatar_path,
            material_ids=list(request.material_ids or []) or None,
            include_textures=request.include_textures,
        )
        materials = ensure_list_payload(inventory.get("materials") or [], "shader material inventory")
        overrides = dict(request.category_overrides or {})
        if overrides:
            ambiguous_material_ids = find_ambiguous_shader_material_ids(inventory)
            for material in materials:
                if not isinstance(material, dict):
                    continue
                material_id = str(material.get("material_id") or "")
                override = overrides.get(material_id)
                if (
                    material_id not in ambiguous_material_ids
                    and override in {"skin", "eyes", "hair", "clothes", "accessory", "unknown"}
                ):
                    material["category"] = override

        emit_log(
            "info",
            "shader",
            "Shader material inventory scanned.",
            {"avatarPath": avatar_path, "materialCount": len(materials), "jsonPath": inventory.get("jsonPath")},
        )
        summary = inventory.get("summary") or {}
        source_summary = None
        projected_inventory = inventory
        if request.material_ids is not None:
            summary, source_summary = project_selected_material_summary(inventory, materials)
            projected_inventory = {
                **inventory,
                "summary": summary,
                "sourceSummary": source_summary,
                "sourceSummaryScope": "unity_reported_mixed",
                "summaryScope": "material_selection",
            }
        if request.index_only or request.limit is not None or request.offset > 0:
            limit = request.limit or 25
            rows = materials[request.offset:request.offset + limit]
            byte_limited = False
            material_capture_status: bool | None = None
            if request.index_only:
                full_index: list[dict[str, Any]] | None = []
                for material in materials:
                    if not isinstance(material, Mapping):
                        full_index = None
                        break
                    full_index.append({key: material[key] for key in (
                        "material_id", "material_name", "renderer_path", "mesh_name", "shader_name", "render_mode",
                        "material_id_ambiguous", "renderer_id_ambiguous",
                    ) if key in material})
                material_capture_status = capture_material_scan_result({
                    "ok": True,
                    "avatarPath": avatar_path,
                    "index": full_index,
                    "totalItems": len(materials),
                })
                index = []
                for material in rows:
                    row = {key: material[key] for key in (
                        "material_id", "material_name", "renderer_path", "mesh_name", "shader_name", "render_mode",
                        "material_id_ambiguous", "renderer_id_ambiguous",
                    ) if key in material}
                    # Keep the actual index inside the existing compact-result inline budget.
                    if len(json.dumps(index + [row], ensure_ascii=False).encode("utf-8")) > 8000:
                        if not index:
                            return {
                                "ok": False,
                                "errorCode": "material_index_row_too_large",
                                "error": "A material index row exceeds the inline byte budget; this page cannot be returned. Narrow the scan using known materialIds or a more specific avatarPath.",
                                "paging": {"total": len(materials), "offset": request.offset, "returned": 0, "nextOffset": None, "hasMore": bool(rows)},
                            }
                        byte_limited = True
                        break
                    index.append(row)
                rows = index
            next_offset = request.offset + len(rows)
            paging = {
                "total": len(materials), "offset": request.offset, "limit": limit,
                "returned": len(rows), "byteLimited": byte_limited,
                "nextOffset": next_offset if next_offset < len(materials) else None,
                "hasMore": next_offset < len(materials),
            }
            read_hints = {
                "discovery": "Use indexOnly=true and follow paging.nextOffset until null; keep avatar and filters unchanged. Each call performs a fresh scan.",
                "details": "Pass exact material_id values from the index as materialIds for full details. Use a smaller selection if the host truncates a large detail response.",
            }
            if material_capture_status is not None:
                paging.pop("nextOffset", None)
                if material_capture_status is True:
                    read_hints["discovery"] = (
                        "The full index is being retained with this result. Use the exact resultContinuation "
                        "reader request in paging.nextRequest; do not call the source scan for later offsets."
                    )
                else:
                    read_hints["discovery"] = (
                        "The complete index could not be retained with this result. Only the returned page "
                        "is available; start a fresh scan to obtain more rows."
                    )
            return {
                "ok": True,
                "avatarPath": avatar_path,
                "index" if request.index_only else "materials": rows,
                "summary": summary,
                "summaryScope": "material_selection",
                "paging": paging,
                "readHints": read_hints,
            }
        return {
            "ok": True,
            "avatarPath": avatar_path,
            "inventory": projected_inventory,
            "materials": materials,
            "summary": summary,
            **({"summaryScope": "material_selection"} if source_summary is not None else {}),
            **({"sourceSummaryScope": "unity_reported_mixed"} if source_summary is not None else {}),
            **({"sourceSummary": source_summary} if source_summary is not None else {}),
            "jsonPath": inventory.get("jsonPath") or inventory.get("absoluteOutputPath"),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "shader", "Failed to scan shader materials.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def generate_shader_material_plan_sync(request: ShaderMaterialPlanRequest) -> dict[str, Any]:
    try:
        if not (request.instruction or "").strip():
            raise RuntimeError("Shader tuning instruction is empty.")

        settings = load_dashboard_settings(request)
        avatar_path = request.avatar_path or request.avatar or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        inventory = copy.deepcopy(request.inventory) if request.inventory else scan_shader_materials_direct(settings, avatar_path)
        require_material_inventory(inventory)
        inventory = apply_shader_category_overrides(inventory, request.category_overrides)
        reference_context = vision_audit.build_reference_image_context(request)
        reference_image_paths = [image["imagePath"] for image in (reference_context or {}).get("images", [])]
        reference_image_labels = [image["label"] for image in (reference_context or {}).get("images", [])]

        plan = create_material_tuning_plan(
            settings=settings,
            material_inventory=inventory,
            instruction=request.instruction or "",
            reference_image_paths=reference_image_paths,
            reference_image_labels=reference_image_labels,
        )
        locks = load_shader_tuning_locks(avatar_path)
        locked_materials = set(locks.get("lockedMaterials") or []) | set(request.locked_materials or [])
        locked_properties = set(locks.get("lockedProperties") or []) | set(request.locked_properties or [])
        validation = validate_shader_material_tuning_plan(
            plan=plan,
            inventory=inventory,
            locked_materials=locked_materials,
            locked_properties=locked_properties,
        )
        history_record = save_shader_tuning_history_record(
            request=request,
            settings=settings,
            avatar_path=avatar_path,
            inventory=inventory,
            plan=validation["plan"],
            reference_context=reference_context,
            locked_materials=sorted(locked_materials),
            locked_properties=sorted(locked_properties),
            applied=False,
        )
        emit_log(
            "success",
            "shader",
            "Shader material tuning plan generated.",
            {
                "avatarPath": avatar_path,
                "validChangeCount": len(validation["validatedChanges"]),
                "skippedChangeCount": len(validation["skippedChanges"]),
            },
        )
        return {
            "ok": True,
            "avatarPath": avatar_path,
            "inventory": inventory,
            "plan": validation["plan"],
            "changePreview": validation["validatedChanges"],
            "validatedChanges": validation["validatedChanges"],
            "skippedChanges": validation["skippedChanges"],
            "warnings": validation["warnings"],
            "referenceImage": reference_context,
            "historyRecord": history_record,
            "lockedMaterials": sorted(locked_materials),
            "lockedProperties": sorted(locked_properties),
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "shader", "Failed to generate shader tuning plan.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def _prepare_shader_tuning_apply_state(
    request: ShaderMaterialApplyRequest,
    *,
    allow_empty: bool = False,
) -> dict[str, Any]:
    """Read current shader facts and derive the one Core call an approval may bind.

    Deliberately ignores request.inventory: that object is display/planning input
    and cannot authorize a later material write.
    """
    settings = load_dashboard_settings(request)
    avatar_path = request.avatar_path or request.avatar or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
    if not avatar_path:
        raise RuntimeError("The exact avatar path must be known before approval.")
    if not request.changes:
        raise RuntimeError("No shader material changes were provided.")
    material_ids = dedupe_strings(
        str(change.get("material_id") or "").strip()
        for change in request.changes
        if isinstance(change, dict)
    )
    inventory = apply_shader_category_overrides(
        scan_shader_materials_direct(
            settings,
            avatar_path,
            material_ids=material_ids,
            include_textures=False,
        ),
        request.category_overrides,
    )
    stored_locks = load_shader_tuning_locks(avatar_path)
    locked_materials = set(stored_locks.get("lockedMaterials") or []) | set(request.locked_materials or [])
    locked_properties = set(stored_locks.get("lockedProperties") or []) | set(request.locked_properties or [])
    validation = validate_shader_material_tuning_plan(
        plan={"type": "material_tuning_plan", "version": "0.2", "changes": request.changes, "warnings": []},
        inventory=inventory,
        locked_materials=locked_materials,
        locked_properties=locked_properties,
    )
    changes = validation["validatedChanges"]
    if not changes and not allow_empty:
        skipped_reasons = dedupe_strings(
            str(change.get("warning") or "").strip()
            for change in validation["skippedChanges"]
            if isinstance(change, dict) and str(change.get("warning") or "").strip()
        )
        detail = f" Rejected changes: {'; '.join(skipped_reasons)}" if skipped_reasons else ""
        raise RuntimeError(f"No valid shader material changes remained after validation.{detail}")
    scan_arguments = {
        "avatarPath": avatar_path,
        "outputPath": "",
        "refreshAssets": False,
        "materialIds": material_ids,
        "includeTextures": False,
    }
    core_arguments = {"avatarPath": avatar_path, "changes": changes, "saveAssets": True}
    return {
        "settings": settings,
        "scopeInventory": inventory,
        "avatarPath": avatar_path,
        "scanArguments": scan_arguments,
        "coreArguments": core_arguments,
        "validatedChanges": changes,
        "skippedChanges": validation["skippedChanges"],
        "warnings": validation["warnings"],
        "effectiveLocks": {
            "lockedMaterials": sorted(locked_materials),
            "lockedProperties": sorted(locked_properties),
        },
    }


def _shader_change_targets(changes):
    return [(row.get("material_id"), row.get("semantic_property"), row.get("before"), row.get("after"))
            for row in changes]


def prepare_shader_material_apply_request(
    arguments: dict[str, Any], preview: Any,
) -> tuple[dict[str, Any], Any]:
    if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
        raise RuntimeError("Caller may not provide the reserved prepared Unity execution key.")
    request = ShaderMaterialApplyRequest(**arguments)
    state = _prepare_shader_tuning_apply_state(request)
    scope_facts = require_avatar_material_scope(arguments, state["avatarPath"], state.get("scopeInventory"), state["validatedChanges"])
    evidence = {
        "avatarPath": state["avatarPath"],
        "scopeFacts": scope_facts,
        "historyId": request.history_id or "",
    }
    prepared = install_prepared_calls(
        arguments,
        [
            ("vrc_scan_avatar_materials", state["scanArguments"]),
            ("vrc_apply_material_tuning", state["coreArguments"]),
        ],
        evidence,
    )
    return prepared, {
        "ok": True,
        "targetTool": "vrcforge_apply_shader_tuning",
        "avatarPath": state["avatarPath"],
        "changeCount": len(state["validatedChanges"]),
        "skippedChanges": state["skippedChanges"],
        "warnings": state["warnings"],
    }


def prepare_shader_material_restore_request(
    arguments: dict[str, Any], preview: Any,
) -> tuple[dict[str, Any], Any]:
    if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
        raise RuntimeError("Caller may not provide the reserved prepared Unity execution key.")
    request = ShaderMaterialRestoreRequest(**arguments)
    avatar_path = (request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path or "").strip()
    if not avatar_path:
        raise RuntimeError("avatar_path is required for shader restore.")
    with SHADER_UNDO_LOCK:
        stack = avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(avatar_path) or []
        if not stack:
            raise RuntimeError("No shader material restore point is available.")
        restore_changes = copy.deepcopy(stack[-1])
        evidence = {"avatarPath": avatar_path}
    require_avatar_material_scope(arguments, avatar_path)
    scan_arguments = shader_scope_scan_arguments(avatar_path, restore_changes)
    scope_facts = None
    if arguments.get("executionTarget") is not None:
        inventory = scan_shader_materials_direct(load_dashboard_settings(request), avatar_path,
            material_ids=scan_arguments["materialIds"], include_textures=False)
        scope_facts = require_avatar_material_scope(arguments, avatar_path, inventory, restore_changes)
    evidence["scopeFacts"] = scope_facts
    prepared = install_prepared_calls(
        arguments,
        ([("vrc_scan_avatar_materials", scan_arguments)] if scope_facts is not None else []) +
        [("vrc_apply_material_tuning", {"avatarPath": avatar_path, "changes": restore_changes, "saveAssets": True})],
        evidence,
    )
    return prepared, {"ok": True, "targetTool": "vrcforge_restore_shader_tuning", "avatarPath": avatar_path, "restoreCount": len(restore_changes)}


def build_shader_restore_changes(applied_changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    restore: list[dict[str, Any]] = []
    for change in applied_changes:
        if not isinstance(change, dict):
            continue
        material_id = str(change.get("material_id") or "")
        semantic = str(change.get("semantic_property") or "")
        if not material_id or not semantic or "before" not in change:
            continue
        restore.append(
            {
                "material_id": material_id,
                "material_name": change.get("material_name") or "",
                "semantic_property": semantic,
                "after": change.get("before"),
                "reason": "Restore previous material value.",
            }
        )
    return restore


def normalize_shader_applied_changes(result: dict[str, Any], requested_changes: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_applied = result.get("applied") or result.get("appliedChanges") or []
    if isinstance(raw_applied, list):
        return [item for item in raw_applied if isinstance(item, dict)]
    return []


def require_shader_apply_readback(
    result: dict[str, Any], requested_changes: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Require one exact Core result row for every approved shader change."""
    applied = normalize_shader_applied_changes(result, requested_changes)
    if len(applied) != len(requested_changes):
        raise RuntimeError("Unity Core reported a partial shader material write; checkpoint recovery is required.")
    for index, (expected, actual) in enumerate(zip(requested_changes, applied, strict=True)):
        if not isinstance(expected, dict) or not isinstance(actual, dict):
            raise RuntimeError(f"Unity Core returned an invalid shader readback row at index {index}.")
        expected_identity = {
            "material_id": expected.get("material_id", expected.get("materialId")),
            "semantic_property": expected.get("semantic_property", expected.get("semanticProperty")),
            "after": shader_storage_value(expected.get("after", expected.get("target", expected.get("value")))),
        }
        actual_identity = {
            "material_id": actual.get("material_id", actual.get("materialId")),
            "semantic_property": actual.get("semantic_property", actual.get("semanticProperty")),
            "after": shader_storage_value(actual.get("after", actual.get("target", actual.get("value")))),
        }
        require_exact_shader_evidence(expected_identity, actual_identity, f"Core readback row {index}")
        if "before" in expected:
            require_exact_shader_evidence(
                shader_storage_value(expected.get("before")),
                shader_storage_value(actual.get("before")),
                f"Core before-value row {index}",
            )
    required_flags = {"ok": True, "verified": True, "persistedReadback": True, "saved": True,
                      "pending": False, "committed": True, "commitStateKnown": True}
    if (result.get("schema") != "vrcforge.material_tuning_write.v1"
            or result.get("commitState") != "committed"
            or any(result.get(key) is not value for key, value in required_flags.items())
            or result.get("appliedCount") != len(applied)
            or result.get("skippedCount") != 0 or result.get("skipped") != []):
        raise RuntimeError("Unity Core did not provide a complete persisted shader receipt; checkpoint recovery may be required.")
    readback = result.get("readback")
    if not isinstance(readback, list) or len(readback) != len(applied):
        raise RuntimeError("Unity Core persisted shader readback is incomplete.")
    for index, (actual, persisted) in enumerate(zip(applied, readback, strict=True)):
        if (not isinstance(persisted, dict)
                or not str(persisted.get("assetPath") or "").startswith("Assets/")
                or re.fullmatch(r"[0-9a-fA-F]{32}", str(persisted.get("assetGuid") or "")) is None):
            raise RuntimeError("Unity Core persisted material identity is invalid.")
        require_exact_shader_evidence(
            {key: shader_storage_value(actual.get(key)) if key in {"before", "after"} else actual.get(key)
             for key in ("material_id", "semantic_property", "before", "after")},
            {key: shader_storage_value(persisted.get(key)) if key in {"before", "after"} else persisted.get(key)
             for key in ("material_id", "semantic_property", "before", "after")},
            f"persisted shader row {index}",
        )
    return applied


def shader_verified_receipt_fields(result: dict[str, Any]) -> dict[str, Any]:
    """Forward only after require_shader_apply_readback validated the complete receipt."""
    return {key: result[key] for key in ("schema", "verified", "persistedReadback", "readback", "saved",
                                       "committed", "commitState", "commitStateKnown")}


def save_shader_tuning_history_record(
    request: ShaderMaterialPlanRequest,
    settings: Settings,
    avatar_path: str | None,
    inventory: dict[str, Any],
    plan: dict[str, Any],
    reference_context: dict[str, Any] | None,
    locked_materials: list[str],
    locked_properties: list[str],
    applied: bool,
) -> dict[str, Any]:
    materials = inventory.get("materials") or []
    avatar_name = ""
    if materials and isinstance(materials[0], dict):
        avatar_name = str(materials[0].get("avatar_name") or "")
    record = {
        "id": avatar_tuning.make_tuning_id("shader_hist"),
        "created_at": avatar_tuning.tuning_timestamp(),
        "avatar_name": avatar_name,
        "avatar_path": avatar_path or "",
        "user_instruction": request.instruction or "",
        "provider": provider_display_name(settings.llm_provider),
        "model": settings.llm_model,
        "reference_image_count": len((reference_context or {}).get("images", []) or []),
        "changes": list(plan.get("changes") or []),
        "warnings": list(plan.get("warnings") or []),
        "visual_analysis": plan.get("visual_analysis") or {},
        "applied": applied,
        "locked_materials": locked_materials,
        "locked_properties": locked_properties,
    }
    store = load_shader_tuning_history_store()
    records = list(store.get("records") or [])
    records.append(record)
    store["records"] = records[-100:]
    avatar_tuning.save_tuning_store(SHADER_TUNING_HISTORY_PATH, store)
    return record


def mark_shader_tuning_history_applied(history_id: str) -> None:
    store = load_shader_tuning_history_store()
    records = list(store.get("records") or [])
    for record in records:
        if record.get("id") == history_id:
            record["applied"] = True
            record["last_applied_at"] = avatar_tuning.tuning_timestamp()
            break
    store["records"] = records
    avatar_tuning.save_tuning_store(SHADER_TUNING_HISTORY_PATH, store)


def _find_saved_shader_record(store: dict[str, Any], collection: str, record_id: str, label: str) -> dict[str, Any]:
    record = next(
        (item for item in store.get(collection) or [] if isinstance(item, dict) and item.get("id") == record_id),
        None,
    )
    if not isinstance(record, dict):
        raise RuntimeError(f"Saved shader {label} was not found: {record_id}")
    return copy.deepcopy(record)


def _saved_shader_source_from_arguments(arguments: dict[str, Any], source_type: str) -> tuple[str, dict[str, Any]]:
    if source_type == "history":
        source_id = str(arguments.get("historyId", arguments.get("history_id", "")) or "").strip()
        if not source_id:
            raise RuntimeError("historyId is required for saved shader history reapply.")
        return source_id, _find_saved_shader_record(load_shader_tuning_history_store(), "records", source_id, "history record")
    source_id = str(arguments.get("presetId", arguments.get("preset_id", "")) or "").strip()
    if not source_id:
        raise RuntimeError("presetId is required for saved shader preset apply.")
    return source_id, _find_saved_shader_record(load_shader_tuning_preset_store(), "presets", source_id, "preset")


def _prepare_saved_shader_tuning_state(
    request: ShaderMaterialPlanRequest,
    saved_payload: dict[str, Any],
    source_type: str,
) -> dict[str, Any]:
    """Revalidate a saved replay against current Unity facts without replanning."""
    settings = load_dashboard_settings(request)
    avatar_path = (
        request.avatar_path
        or saved_payload.get("avatar_path")
        or request.avatar
        or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        or ""
    ).strip()
    if not avatar_path:
        raise RuntimeError("The exact avatar path must be known before approval.")
    replay_changes = [
        {
            **change,
            "after": change.get("after"),
            "reason": change.get("reason") or f"Reapply saved shader {source_type}.",
        }
        for change in saved_payload.get("changes") or []
        if isinstance(change, dict) and "after" in change
    ]
    if not replay_changes:
        raise RuntimeError("Saved shader record contains no replayable changes.")
    inventory = apply_shader_category_overrides(
        scan_shader_materials_direct(settings, avatar_path), request.category_overrides
    )
    stored_locks = load_shader_tuning_locks(avatar_path)
    locked_materials = set(stored_locks.get("lockedMaterials") or []) | set(request.locked_materials or [])
    locked_properties = set(stored_locks.get("lockedProperties") or []) | set(request.locked_properties or [])
    validation = validate_shader_material_tuning_plan(
        plan={"type": "material_tuning_plan", "version": "0.2", "changes": replay_changes, "warnings": []},
        inventory=inventory,
        locked_materials=locked_materials,
        locked_properties=locked_properties,
    )
    validated_changes = validation["validatedChanges"]
    if not validated_changes:
        raise RuntimeError("No valid shader material changes remain after saved-record validation.")
    core_arguments = {"avatarPath": avatar_path, "changes": validated_changes, "saveAssets": True}
    return {
        "settings": settings,
        "scopeInventory": inventory,
        "avatarPath": avatar_path,
        "coreArguments": core_arguments,
        "validatedChanges": validated_changes,
        "skippedChanges": validation["skippedChanges"],
        "warnings": validation["warnings"],
        "effectiveLocks": {
            "lockedMaterials": sorted(locked_materials),
            "lockedProperties": sorted(locked_properties),
        },
    }


def _prepare_saved_shader_tuning_request(
    arguments: dict[str, Any], preview: Any, source_type: str,
) -> tuple[dict[str, Any], Any]:
    if PREPARED_UNITY_EXECUTION_ARGUMENT_KEY in arguments:
        raise RuntimeError("Caller may not provide the reserved prepared Unity execution key.")
    request = ShaderMaterialPlanRequest(**arguments)
    source_id, saved_payload = _saved_shader_source_from_arguments(arguments, source_type)
    state = _prepare_saved_shader_tuning_state(request, saved_payload, source_type)
    scope_facts = require_avatar_material_scope(arguments, state["avatarPath"], state.get("scopeInventory"), state["validatedChanges"])
    linked_history_id = str(saved_payload.get("source_history_id") or "") if source_type == "preset" else source_id
    evidence = {
        "sourceType": source_type,
        "sourceId": source_id,
        "linkedHistoryId": linked_history_id,
        "avatarPath": state["avatarPath"],
        "scopeFacts": scope_facts,
    }
    prepared = install_prepared_calls(
        arguments,
        [("vrc_apply_material_tuning", state["coreArguments"])],
        evidence,
    )
    return prepared, {
        "ok": True,
        "targetTool": "vrcforge_reapply_shader_tuning_history" if source_type == "history" else "vrcforge_apply_shader_tuning_preset",
        "avatarPath": state["avatarPath"],
        "changeCount": len(state["validatedChanges"]),
        "skippedChanges": state["skippedChanges"],
        "warnings": state["warnings"],
    }


def prepare_reapply_shader_tuning_history_request(arguments: dict[str, Any], preview: Any) -> tuple[dict[str, Any], Any]:
    return _prepare_saved_shader_tuning_request(arguments, preview, "history")


def prepare_apply_shader_tuning_preset_request(arguments: dict[str, Any], preview: Any) -> tuple[dict[str, Any], Any]:
    return _prepare_saved_shader_tuning_request(arguments, preview, "preset")


def _mark_saved_shader_metadata(source_type: str, source_id: str, linked_history_id: str) -> str:
    """Perform metadata only after Core commit; failures are a non-retry warning."""
    try:
        if linked_history_id:
            mark_shader_tuning_history_applied(linked_history_id)
        if source_type == "preset":
            mark_shader_tuning_preset_applied(source_id)
        return ""
    except Exception as exc:  # The Core write has already committed.
        return f"Unity changes committed, but saved shader metadata was not updated: {exc}"


def create_shader_tuning_preset_sync(request: ShaderTuningPresetCreateRequest) -> dict[str, Any]:
    history_store = load_shader_tuning_history_store()
    history = next((item for item in history_store.get("records") or [] if item.get("id") == request.history_id), None)
    if not history:
        raise UnityOperationRejected(RuntimeError(f"Shader tuning history record was not found: {request.history_id}"))
    preset = {
        "id": avatar_tuning.make_tuning_id("shader_preset"),
        "name": request.name.strip(),
        "created_at": avatar_tuning.tuning_timestamp(),
        "avatar_name": history.get("avatar_name") or "",
        "avatar_path": history.get("avatar_path") or "",
        "source_history_id": history.get("id"),
        "user_instruction": history.get("user_instruction") or "",
        "provider": history.get("provider") or "",
        "model": history.get("model") or "",
        "tags": request.tags,
        "description": request.description,
        "apply_mode": "after_values",
        "changes": list(history.get("changes") or []),
        "warnings": list(history.get("warnings") or []),
    }
    store = load_shader_tuning_preset_store()
    presets = list(store.get("presets") or [])
    presets.append(preset)
    presets = avatar_tuning.trim_presets_for_avatar(presets, request.max_presets)
    store["presets"] = presets
    avatar_tuning.save_tuning_store(SHADER_TUNING_PRESETS_PATH, store)
    return {"ok": True, "preset": preset, "presets": presets}


def rename_shader_tuning_preset_sync(preset_id: str, request: ShaderTuningPresetRenameRequest) -> dict[str, Any]:
    store = load_shader_tuning_preset_store()
    presets = list(store.get("presets") or [])
    preset = None
    for item in presets:
        if item.get("id") == preset_id:
            item["name"] = request.name.strip()
            item["updated_at"] = avatar_tuning.tuning_timestamp()
            preset = item
            break
    if not preset:
        raise UnityOperationRejected(RuntimeError(f"Shader tuning preset was not found: {preset_id}"))
    store["presets"] = presets
    avatar_tuning.save_tuning_store(SHADER_TUNING_PRESETS_PATH, store)
    return {"ok": True, "preset": preset, "presets": presets}


def duplicate_shader_tuning_preset_sync(preset_id: str, request: ShaderTuningPresetDuplicateRequest) -> dict[str, Any]:
    store = load_shader_tuning_preset_store()
    presets = list(store.get("presets") or [])
    source = next((item for item in presets if item.get("id") == preset_id), None)
    if not source:
        raise UnityOperationRejected(RuntimeError(f"Shader tuning preset was not found: {preset_id}"))
    duplicate = copy.deepcopy(source)
    duplicate["id"] = avatar_tuning.make_tuning_id("shader_preset")
    duplicate["name"] = (request.name or f"{source.get('name') or 'shader_preset'}_copy").strip()
    duplicate["created_at"] = avatar_tuning.tuning_timestamp()
    duplicate.pop("last_applied_at", None)
    duplicate["apply_count"] = 0
    presets.append(duplicate)
    presets = avatar_tuning.trim_presets_for_avatar(presets, request.max_presets)
    store["presets"] = presets
    avatar_tuning.save_tuning_store(SHADER_TUNING_PRESETS_PATH, store)
    return {"ok": True, "preset": duplicate, "presets": presets}


def delete_shader_tuning_preset_sync(preset_id: str) -> dict[str, Any]:
    store = load_shader_tuning_preset_store()
    presets = [item for item in store.get("presets") or [] if item.get("id") != preset_id]
    store["presets"] = presets
    avatar_tuning.save_tuning_store(SHADER_TUNING_PRESETS_PATH, store)
    return {"ok": True, "presets": presets}


def mark_shader_tuning_preset_applied(preset_id: str) -> None:
    store = load_shader_tuning_preset_store()
    presets = list(store.get("presets") or [])
    for preset in presets:
        if preset.get("id") == preset_id:
            preset["last_applied_at"] = avatar_tuning.tuning_timestamp()
            preset["apply_count"] = int(preset.get("apply_count") or 0) + 1
            break
    store["presets"] = presets
    avatar_tuning.save_tuning_store(SHADER_TUNING_PRESETS_PATH, store)


def review_shader_material_vision_sync(request: ShaderVisionReviewRequest) -> dict[str, Any]:
    try:
        settings = load_dashboard_settings(request)
        goal = (request.goal or request.instruction or "").strip()
        if not goal:
            raise RuntimeError("Shader vision review goal is empty.")

        before_paths = [str(vision_audit.resolve_reference_image_path_value(path)) for path in request.before_image_paths if path]
        after_paths = [str(vision_audit.resolve_reference_image_path_value(path)) for path in request.after_image_paths if path]
        if not before_paths and not after_paths:
            raise RuntimeError("Shader vision review needs at least one before or after screenshot.")

        review = create_shader_visual_review(
            settings=settings,
            goal=goal,
            before_image_paths=before_paths,
            after_image_paths=after_paths,
        )
        vision_audit.save_vision_audit_artifact(
            "shader_visual_review.json",
            {
                "goal": goal,
                "beforeImagePaths": before_paths,
                "afterImagePaths": after_paths,
                "review": review,
            },
        )
        emit_log(
            "success",
            "shader",
            "Shader vision review completed.",
            {"beforeCount": len(before_paths), "afterCount": len(after_paths), "improved": review.get("improved")},
        )
        return {
            "ok": True,
            "goal": goal,
            "beforeImagePaths": before_paths,
            "afterImagePaths": after_paths,
            "review": review,
        }
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "shader", "Failed to run shader vision review.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def apply_shader_category_overrides(inventory: dict[str, Any], overrides: dict[str, str] | None) -> dict[str, Any]:
    valid_categories = {"skin", "eyes", "hair", "clothes", "accessory", "unknown"}
    ambiguous_material_ids = find_ambiguous_shader_material_ids(inventory)
    for material in inventory.get("materials") or []:
        if not isinstance(material, dict):
            continue
        material_id = str(material.get("material_id") or "")
        override = (overrides or {}).get(material_id)
        if material_id not in ambiguous_material_ids and override in valid_categories:
            material["category"] = override
    return inventory


def find_ambiguous_shader_material_ids(inventory: dict[str, Any]) -> set[str]:
    counts: dict[str, int] = {}
    ambiguous: set[str] = set()
    for material in inventory.get("materials") or []:
        if not isinstance(material, dict):
            continue
        material_id = str(material.get("material_id") or "").strip()
        if not material_id:
            continue
        counts[material_id] = counts.get(material_id, 0) + 1
        if material.get("material_id_ambiguous") is True:
            ambiguous.add(material_id)
    ambiguous.update(material_id for material_id, count in counts.items() if count > 1)
    return ambiguous


def build_shader_material_index(inventory: dict[str, Any]) -> dict[str, dict[str, Any]]:
    index: dict[str, dict[str, Any]] = {}
    ambiguous_material_ids = find_ambiguous_shader_material_ids(inventory)
    for material in inventory.get("materials") or []:
        if not isinstance(material, dict):
            continue
        material_id = str(material.get("material_id") or "")
        if material_id and material_id not in ambiguous_material_ids:
            index[material_id] = material
    return index


def validate_shader_material_tuning_plan(
    plan: dict[str, Any],
    inventory: dict[str, Any],
    locked_materials: set[str] | None = None,
    locked_properties: set[str] | None = None,
) -> dict[str, Any]:
    require_material_inventory(inventory)
    material_index = build_shader_material_index(inventory)
    ambiguous_material_ids = find_ambiguous_shader_material_ids(inventory)
    locked_materials = locked_materials or set()
    locked_properties = locked_properties or set()
    warnings = list(plan.get("warnings") or [])
    validated: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []

    for raw_change in plan.get("changes") or []:
        if not isinstance(raw_change, dict):
            skipped.append({"validation_status": "skipped", "warning": "Change is not a JSON object.", "change": raw_change})
            continue

        change = dict(raw_change)
        material_id = str(change.get("material_id") or "")
        semantic = str(change.get("semantic_property") or "").strip()
        skip_reason = ""

        if any(key in change for key in ("shader_property", "property_name", "real_property")):
            skip_reason = "Real shader property names are not accepted; use semantic_property only."
        elif material_id in ambiguous_material_ids:
            skip_reason = f"Ambiguous material_id: {material_id}"
        elif not material_id or material_id not in material_index:
            skip_reason = f"Unknown material_id: {material_id}"
        elif material_id in locked_materials:
            skip_reason = f"Material is locked: {material_id}"
        elif semantic in locked_properties or f"{material_id}::{semantic}" in locked_properties:
            skip_reason = f"Semantic property is locked: {semantic}"
        elif semantic not in MATERIAL_SEMANTIC_PROPERTIES:
            skip_reason = f"Unsupported semantic_property: {semantic}"

        material = material_index.get(material_id) or {}
        if not skip_reason:
            shader_family = str(material.get("shader_family") or "")
            if shader_family not in {"lilToon", "Poiyomi", "Generic"}:
                skip_reason = f"Unsupported shader family: {shader_family or 'Unknown'}"
            elif semantic.startswith("dissolve_"):
                if shader_family != "lilToon":
                    skip_reason = "Dissolve tuning requires a supported lilToon material."
                elif material.get("dissolve_readiness") in {"needs_preparation", "unsupported"}:
                    skip_reason = str(material.get("dissolve_preparation") or "Prepare a supported dissolve material variant before tuning.")

        supported_properties = material.get("supported_properties") or {}
        if not skip_reason and semantic not in supported_properties:
            skip_reason = f"Material does not expose semantic_property: {semantic}"

        normalized_after: Any = None
        if not skip_reason:
            normalized_after, normalized_warning = normalize_shader_material_value(semantic, change.get("after"))
            if normalized_warning:
                skip_reason = normalized_warning

        if skip_reason:
            change["validation_status"] = "skipped"
            change["warning"] = skip_reason
            skipped.append(change)
            warnings.append(skip_reason)
            continue

        current_value = supported_properties.get(semantic, {}).get("value")
        change["material_name"] = change.get("material_name") or material.get("material_name") or ""
        change["shader_family"] = material.get("shader_family") or change.get("shader_family") or ""
        change["category"] = material.get("category") or change.get("category") or "unknown"
        change["before"] = current_value if current_value is not None else change.get("before")
        change["after"] = normalized_after
        change["validation_status"] = "valid"
        validated.append(change)

    normalized_plan = dict(plan)
    normalized_plan["warnings"] = dedupe_strings(warnings)
    normalized_plan["changes"] = validated
    normalized_plan["skipped_changes"] = skipped
    return {
        "plan": normalized_plan,
        "validatedChanges": validated,
        "skippedChanges": skipped,
        "warnings": normalized_plan["warnings"],
    }


def normalize_shader_material_value(semantic: str, value: Any) -> tuple[Any, str]:
    if semantic in MATERIAL_COLOR_PROPERTIES:
        text = str(value or "").strip()
        if not text:
            return None, f"Missing color value for {semantic}"
        if not text.startswith("#"):
            text = "#" + text
        digits = text[1:]
        if len(digits) not in {6, 8} or any(ch not in "0123456789abcdefABCDEF" for ch in digits):
            return None, f"Invalid color value for {semantic}: {value}"
        if len(digits) == 6:
            text = "#" + digits.upper() + "FF"
        else:
            text = "#" + digits.upper()
        return text, ""

    try:
        number = float(value)
    except (TypeError, ValueError):
        return None, f"Invalid numeric value for {semantic}: {value}"
    if not math.isfinite(number):
        return None, f"Invalid numeric value for {semantic}: {value}"

    min_value, max_value = MATERIAL_NUMERIC_RANGES.get(semantic, (0.0, 1.0))
    if semantic in {"dissolve_mode", "dissolve_shape"} and not number.is_integer():
        return None, f"{semantic} must be an integer."
    if semantic.startswith("dissolve_") and not min_value <= number <= max_value:
        return None, f"{semantic} must be between {min_value} and {max_value}."
    return min(max(number, min_value), max_value), ""


def capture_scene_view_status_direct(
    settings: Settings,
    require_play_mode: bool = False,
    capture_mode: Literal["auto", "scene_view", "game_view"] = "auto",
) -> dict[str, Any]:
    result = invoke_unity_mcp(
        settings,
        "vrc_capture_scene_view",
        {
            "statusOnly": True,
            "requirePlayMode": require_play_mode,
            "captureMode": capture_mode,
        },
    )
    payload = backend_values.extract_tool_result_payload(result)
    return ensure_dict_payload(payload, "vision capture status")


def scan_shader_materials_direct(
    settings: Settings,
    avatar_path: str | None,
    *,
    material_ids: list[str] | None = None,
    include_textures: bool = True,
) -> dict[str, Any]:
    output_path = unity_results.build_dashboard_artifact_path("shader_material_inventory", avatar_path, "json")
    output_path.unlink(missing_ok=True)
    original_timeout = int(settings.unity_mcp_timeout_seconds or 30)
    settings.unity_mcp_timeout_seconds = max(original_timeout, 120)
    try:
        result = invoke_unity_mcp(
            settings,
            "vrc_scan_avatar_materials",
            {
                "avatarPath": avatar_path or "",
                "outputPath": "",
                "refreshAssets": False,
                **({"materialIds": material_ids} if material_ids is not None else {}),
                "includeTextures": include_textures,
            },
        )
    finally:
        settings.unity_mcp_timeout_seconds = original_timeout
    if output_path.exists():
        payload = json.loads(output_path.read_text(encoding="utf-8-sig"))
        payload.setdefault("jsonPath", str(output_path))
        return require_material_inventory(payload)

    payload = backend_values.extract_tool_result_payload(result)
    payload = require_material_inventory(payload)
    unity_results.write_dashboard_json_artifact(output_path, payload)
    return payload


def apply_shader_material_tuning_direct(
    settings: Settings,
    avatar_path: str | None,
    changes: list[dict[str, Any]],
) -> dict[str, Any]:
    payload = backend_values.extract_tool_result_payload(
        invoke_unity_mcp(
            settings,
            "vrc_apply_material_tuning",
            {
                "avatarPath": avatar_path or "",
                "changes": changes,
                "saveAssets": True,
            },
        )
    )
    return ensure_dict_payload(payload, "shader material apply")


def preview_agent_shader_apply(params: dict[str, Any]) -> dict[str, Any]:
    request = ShaderMaterialApplyRequest(**dict(params or {}))
    state = _prepare_shader_tuning_apply_state(request, allow_empty=True)
    changes = state["validatedChanges"]
    valid = bool(changes)
    return {
        "ok": valid,
        "targetTool": "vrcforge_apply_shader_tuning",
        "avatarPath": state["avatarPath"],
        "requestedChangeCount": len(request.changes),
        "changeCount": len(changes),
        "skippedChanges": state["skippedChanges"],
        "warnings": state["warnings"],
        **(
            {}
            if valid
            else {
                "errorCode": "shader_changes_invalid",
                "error": "No valid shader material changes remained after validation.",
            }
        ),
        "applyPayload": {
            "tool": "vrc_apply_material_tuning",
            "params": state["coreArguments"],
        },
    }


def apply_shader_material_plan_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    """Execute only the approval-sealed shader call after a fresh fact scan."""
    core_write_started = False
    try:
        request = ShaderMaterialApplyRequest(**arguments)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict):
            raise RuntimeError("Prepared shader evidence is invalid.")
        state = _prepare_shader_tuning_apply_state(request)
        scope_facts = require_avatar_material_scope(arguments, state["avatarPath"], state.get("scopeInventory"), state["validatedChanges"])
        if evidence.get("avatarPath") != state["avatarPath"]:
            raise RuntimeError("Prepared shader avatar selection drifted after approval.")
        if evidence.get("historyId") != (request.history_id or ""):
            raise RuntimeError("Prepared shader history target drifted after approval.")
        require_exact_shader_evidence(evidence.get("scopeFacts"), scope_facts, "selected material scope")
        tool_name, tool_arguments = prepared_call(arguments, 1)
        if tool_name != "vrc_apply_material_tuning":
            raise RuntimeError("Prepared shader Core call is invalid.")
        if _shader_change_targets(tool_arguments["changes"]) != _shader_change_targets(state["validatedChanges"]):
            raise RuntimeError("Prepared shader target values drifted after approval.")
        core_write_started = True
        result = apply_shader_material_tuning_direct(state["settings"], state["avatarPath"], tool_arguments["changes"])
        if result.get("ok") is False:
            raise RuntimeError(result.get("error") or "Shader material apply was rejected by Unity Core.")
        require_shader_receipt_avatar(arguments, state["avatarPath"], result)
        applied = require_shader_apply_readback(result, tool_arguments["changes"])
        skipped = [*state["skippedChanges"], *list(result.get("skipped") or [])]
        backup_changes = build_shader_restore_changes(applied)
        if backup_changes:
            with SHADER_UNDO_LOCK:
                avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.setdefault(state["avatarPath"], []).append(backup_changes)
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        else:
            with SHADER_UNDO_LOCK:
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        committed_warning = ""
        if request.history_id:
            try:
                mark_shader_tuning_history_applied(request.history_id)
            except Exception as exc:  # Core already committed; do not make retry appear safe.
                committed_warning = f"Unity changes committed, but history metadata was not updated: {exc}"
        response = {
            **shader_verified_receipt_fields(result),
            "ok": True,
            "avatarPath": state["avatarPath"],
            "result": result,
            "appliedChanges": applied,
            "skippedChanges": skipped,
            "warnings": state["warnings"],
            "undoDepth": undo_depth,
        }
        if committed_warning:
            response.update({"committed": True, "committedWithWarning": True, "warning": committed_warning})
        return response
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        emit_log("error", "shader", "Failed to apply shader material tuning.", {"error": str(exc)})
        if not core_write_started:
            exc = AgentGatewayError(
                str(exc),
                cause_code="prepared_shader_prewrite_rejected",
                failure_layer="external_mcp_write_execution",
                failure_phase="before_unity_core_call",
                operation_kind="write",
                tool="vrcforge_apply_shader_tuning",
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        raise map_write_error(exc) from exc


def restore_shader_material_plan_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    try:
        from prepared_shader_tuning_writes import _arguments_with_effective_target
        arguments = _arguments_with_effective_target(arguments)
        request = ShaderMaterialRestoreRequest(**arguments)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict):
            raise RuntimeError("Prepared shader restore evidence is invalid.")
        avatar_path = (request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path or "").strip()
        if avatar_path != evidence.get("avatarPath"):
            raise RuntimeError("Prepared shader restore avatar drifted after approval.")
        with SHADER_UNDO_LOCK:
            stack = avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(avatar_path) or []
            has_scope = arguments.get("executionTarget") is not None
            tool_name, tool_arguments = prepared_call(arguments, 1 if has_scope else 0)
            if tool_name != "vrc_apply_material_tuning" or tool_arguments.get("avatarPath") != avatar_path:
                raise RuntimeError("Prepared shader restore Core call is invalid.")
            restore_changes = tool_arguments["changes"]
            require_avatar_material_scope(arguments, avatar_path)
            scope_facts = None
            if arguments.get("executionTarget") is not None:
                scan_arguments = shader_scope_scan_arguments(avatar_path, restore_changes)
                scan_tool, sealed_scan = prepared_call(arguments, 0)
                if scan_tool != "vrc_scan_avatar_materials":
                    raise RuntimeError("Prepared shader restore scope scan is invalid.")
                require_exact_shader_evidence(sealed_scan, scan_arguments, "restore scope scan")
                inventory = scan_shader_materials_direct(load_dashboard_settings(request), avatar_path,
                    material_ids=scan_arguments["materialIds"], include_textures=False)
                scope_facts = require_avatar_material_scope(arguments, avatar_path, inventory, restore_changes)
            settings = load_dashboard_settings(request)
            result = apply_shader_material_tuning_direct(settings, avatar_path, restore_changes)
            if result.get("ok") is False:
                raise RuntimeError(result.get("error") or "Shader material restore was rejected by Unity Core.")
            require_shader_receipt_avatar(arguments, avatar_path, result)
            applied = require_shader_apply_readback(result, restore_changes)
            skipped = list(result.get("skipped") or [])
            # A failed Core call leaves the undo point intact.  Only success consumes it.
            for index in range(len(stack) - 1, -1, -1):
                if stack[index] == restore_changes:
                    del stack[index]
                    break
            undo_depth = len(stack)
        return {**shader_verified_receipt_fields(result), "ok": True, "avatarPath": avatar_path, "result": result, "restoredChanges": applied, "skippedChanges": skipped, "undoDepth": undo_depth}
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        emit_log("error", "shader", "Failed to restore shader material tuning.", {"error": str(exc)})
        raise map_write_error(exc) from exc


def _apply_saved_shader_tuning_approved_sync(arguments: dict[str, Any], source_type: str) -> dict[str, Any]:
    try:
        request = ShaderMaterialPlanRequest(**arguments)
        evidence = prepared_evidence(arguments)
        if not isinstance(evidence, dict) or evidence.get("sourceType") != source_type:
            raise RuntimeError("Prepared saved shader evidence is invalid.")
        source_id, saved_payload = _saved_shader_source_from_arguments(arguments, source_type)
        if source_id != evidence.get("sourceId"):
            raise RuntimeError("Prepared saved shader source record drifted after approval.")
        linked_history_id = str(evidence.get("linkedHistoryId") or "")
        state = _prepare_saved_shader_tuning_state(request, saved_payload, source_type)
        scope_facts = require_avatar_material_scope(arguments, state["avatarPath"], state.get("scopeInventory"), state["validatedChanges"])
        if state["avatarPath"] != evidence.get("avatarPath"):
            raise RuntimeError("Prepared saved shader avatar selection drifted after approval.")
        require_exact_shader_evidence(evidence.get("scopeFacts"), scope_facts, "selected material scope")
        tool_name, tool_arguments = prepared_call(arguments)
        if tool_name != "vrc_apply_material_tuning":
            raise RuntimeError("Prepared saved shader Core call is invalid.")
        if _shader_change_targets(tool_arguments["changes"]) != _shader_change_targets(state["validatedChanges"]):
            raise RuntimeError("Prepared shader target values drifted after approval.")
        result = apply_shader_material_tuning_direct(state["settings"], state["avatarPath"], tool_arguments["changes"])
        if result.get("ok") is False:
            raise RuntimeError(result.get("error") or "Saved shader replay was rejected by Unity Core.")
        require_shader_receipt_avatar(arguments, state["avatarPath"], result)
        applied = require_shader_apply_readback(result, tool_arguments["changes"])
        restore_changes = build_shader_restore_changes(applied)
        if restore_changes:
            with SHADER_UNDO_LOCK:
                avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.setdefault(state["avatarPath"], []).append(restore_changes)
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        else:
            with SHADER_UNDO_LOCK:
                undo_depth = len(avatar_tuning.DASHBOARD_RUNTIME.shader_undo_stack.get(state["avatarPath"], []))
        metadata_warning = _mark_saved_shader_metadata(source_type, source_id, linked_history_id)
        response = {
            **shader_verified_receipt_fields(result),
            "ok": True,
            "sourceType": source_type,
            "avatarPath": state["avatarPath"],
            "result": result,
            "appliedChanges": applied,
            "skippedChanges": [*state["skippedChanges"], *list(result.get("skipped") or [])],
            "warnings": state["warnings"],
            "undoDepth": undo_depth,
        }
        if metadata_warning:
            response.update({"committed": True, "committedWithWarning": True, "warning": metadata_warning})
        return response
    except (RuntimeError, UnityMcpError, ValueError) as exc:
        emit_log("error", "shader", "Failed to apply saved shader tuning.", {"error": str(exc)})
        raise map_write_error(exc) from exc


def reapply_shader_tuning_history_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    return _apply_saved_shader_tuning_approved_sync(arguments, "history")


def apply_shader_tuning_preset_approved_sync(arguments: dict[str, Any]) -> dict[str, Any]:
    return _apply_saved_shader_tuning_approved_sync(arguments, "preset")
