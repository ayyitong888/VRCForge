"""Avatar protection research, compatibility, plans and previews."""

from __future__ import annotations

import copy
import json
import os
import urllib.error
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any, Callable

from backend.common.values import ensure_dict, ensure_dict_payload, ensure_list_payload
from backend.tools.contracts import AgentGatewayError
from backend.unity import shaders, tuning as avatar_tuning
from backend.unity.results import UnityOperationRejected
from dashboard_api_models import (
    AvatarEncryptionPlanRequest, AvatarEncryptionPreviewRequest, AvatarEncryptionResearchRequest,
    AvatarEncryptionScanRequest,
)
from shader_adapter_registry import (
    PRIMARY_AVATAR_ENCRYPTION_ADAPTER_IDS, normalize_shader_family_id, shader_adapter_definition, shader_family_label,
)
from vrchat_blendshape_agent import Settings, UnityMcpError


load_dashboard_settings: Callable[[Any], Settings]
emit_log: Callable[[str, str, str, dict[str, Any]], None]

AVATAR_ENCRYPTION_SCHEMA = "vrcforge.avatar_encryption.v1"
AVATAR_ENCRYPTION_ADDON_VERSION = "1.0.1"
AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES = PRIMARY_AVATAR_ENCRYPTION_ADAPTER_IDS
AVATAR_ENCRYPTION_RECOMMENDED_PROFILE = "standard"
AVATAR_ENCRYPTION_BENCHMARK_TRIANGLES = (50_000, 100_000, 200_000)
AVATAR_ENCRYPTION_ADDON_APPLY_TOOL = "vrcforge_avatar_encryption_addon_apply"
AVATAR_ENCRYPTION_ADDON_REMOVE_TOOL = "vrcforge_avatar_encryption_addon_remove"
AVATAR_ENCRYPTION_ADDON_URL_ENV = "VRCFORGE_AVATAR_ENCRYPTION_ADDON_URL"
AVATAR_ENCRYPTION_ADDON_TOKEN_ENV = "VRCFORGE_AVATAR_ENCRYPTION_ADDON_TOKEN"
AVATAR_ENCRYPTION_OUTPUT_ROOT = "Assets/VRCForgeGenerated/AvatarEncryption"
AVATAR_ENCRYPTION_PROFILES: dict[str, dict[str, Any]] = {
    "lite": {
        "id": "lite",
        "label": "Lite",
        "uiTitle": "轻量保护",
        "uiDescription": "最快，适合低端 Windows PC。",
        "icon": "shield",
        "recommended": False,
        "gpuCost": "lowest",
        "deviceFit": "Windows / low-end PC",
        "protectionLevel": "Low-overhead Avatar Encryption.",
        "plainProtection": "Low-overhead encryption.",
        "applyStatus": "available",
        "costWeight": 0.6,
    },
    "standard": {
        "id": "standard",
        "label": "Standard",
        "uiTitle": "标准保护",
        "uiDescription": "默认推荐，保护和流畅度平衡。",
        "icon": "shield",
        "recommended": True,
        "gpuCost": "balanced",
        "deviceFit": "PC default",
        "protectionLevel": "Recommended Avatar Encryption.",
        "plainProtection": "Recommended encryption.",
        "applyStatus": "available",
        "costWeight": 2.0,
    },
    "paranoid": {
        "id": "paranoid",
        "label": "Paranoid",
        "uiTitle": "最高保护",
        "uiDescription": "最强，适合高端 PC。",
        "icon": "shield",
        "recommended": False,
        "gpuCost": "highest",
        "deviceFit": "high-end PC",
        "protectionLevel": "Highest preview mode; additional proof is still required.",
        "plainProtection": "Highest preview mode.",
        "applyStatus": "blocked_until_blendshape_proof",
        "costWeight": 5.5,
    },
}


def build_avatar_encryption_research_report_sync(request: AvatarEncryptionResearchRequest | None = None) -> dict[str, Any]:
    include_refs = True if request is None else bool(request.include_external_references)
    references = []
    if include_refs:
        references = [
            {
                "id": "liltoon",
                "label": "lilToon",
                "role": "primary open shader base for the first fork/prototype",
                "reusePolicy": "inspect and pin before any fork; keep restore patch minimal",
            },
            {
                "id": "avacrypt-v2-liltoon",
                "label": "AvaCrypt V2 lilToon fork",
                "role": "research reference for optional Anti-Rip compatibility",
                "reusePolicy": "research only until license, trust, and code review are complete",
            },
            {
                "id": "poiyomi-toon",
                "label": "Poiyomi Toon Shader",
                "role": "second first-class shader family after lilToon proves the abstraction",
                "reusePolicy": "public Toon line first; private/Pro modules out of scope until cleared",
            },
        ]

    return {
        "ok": True,
        "schema": AVATAR_ENCRYPTION_SCHEMA,
        "addonVersion": AVATAR_ENCRYPTION_ADDON_VERSION,
        "phase": "M0/M4",
        "track": "avatar-encryption-addon",
        "readOnly": True,
        "writeStatus": "private_addon_connector_required",
        "writeBoundary": "Apply/remove are exposed only as dedicated approval requests that hand off to a configured private addon connector.",
        "firstClassShaderFamilies": ["lilToon", "Poiyomi"],
        "compatibilityPolicy": {
            "genericSemantic": "scan-only until validated support exists",
            "standardOrUnknown": "compatibility report only; never auto-convert",
            "otherShaderFamilies": "collect family/material evidence and keep apply blocked by default",
        },
        "securityPrinciples": [
            "Opt-in only; never run as part of normal optimization/import flows.",
            "Creator-owned local assets only.",
            "Generated encrypted copies preserve originals and must use checkpointed apply/remove requests.",
            "Describe protection claims as Avatar Encryption / Anti-Rip hardening with proof gates.",
            "Do not write secrets, paid asset payloads, or private addon outputs into .vsk packages.",
        ],
        "keyModel": [
            {
                "id": "internal",
                "status": "managed_by_vrcforge",
                "security": "mvp",
                "notes": "Implementation details are intentionally omitted from public reports.",
            },
        ],
        "layers": [
            {"id": "lite", "status": "available", "default": False},
            {"id": "standard", "status": "available", "default": True},
            {"id": "paranoid", "status": "proof_gated", "default": False},
        ],
        "milestones": [
            "M0 research packet",
            "M1 local disposable lilToon prototype",
            "M2 VRCForge scan/plan/preview skill",
            "M3 lilToon apply/remove request with checkpointed generated copies",
            "M4 Poiyomi apply/remove request through the shared restore abstraction",
            "M5 governed .vsk addon packaging",
        ],
        "externalReferences": references,
    }


def avatar_encryption_addon_status_sync() -> dict[str, Any]:
    base_url = os.environ.get(AVATAR_ENCRYPTION_ADDON_URL_ENV, "").strip().rstrip("/")
    token_present = bool(os.environ.get(AVATAR_ENCRYPTION_ADDON_TOKEN_ENV, "").strip())
    return {
        "ok": True,
        "schema": AVATAR_ENCRYPTION_SCHEMA,
        "addonVersion": AVATAR_ENCRYPTION_ADDON_VERSION,
        "connector": {
            "configured": bool(base_url),
            "baseUrlConfigured": bool(base_url),
            "tokenPresent": token_present,
            "applyTool": AVATAR_ENCRYPTION_ADDON_APPLY_TOOL,
            "removeTool": AVATAR_ENCRYPTION_ADDON_REMOVE_TOOL,
            "contract": "private-addon-rest-v1",
            "publicRepoImplementation": False,
            "status": "configured" if base_url else "private_addon_not_configured",
            "blocker": "" if base_url else "Set VRCFORGE_AVATAR_ENCRYPTION_ADDON_URL to a trusted private addon endpoint before apply/remove.",
        },
    }


def call_avatar_encryption_addon(endpoint: str, params: dict[str, Any]) -> dict[str, Any]:
    status = avatar_encryption_addon_status_sync()
    connector = ensure_dict(status.get("connector"))
    base_url = os.environ.get(AVATAR_ENCRYPTION_ADDON_URL_ENV, "").strip().rstrip("/")
    if not base_url:
        return {
            "ok": False,
            "status": "blocked",
            "schema": AVATAR_ENCRYPTION_SCHEMA,
            "error": str(connector.get("blocker") or "Private Avatar Encryption addon is not configured."),
            "connector": connector,
        }
    url = f"{base_url}/api/v1/avatar-encryption/{endpoint.lstrip('/')}"
    body = json.dumps({"schema": AVATAR_ENCRYPTION_SCHEMA, "params": params}, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = os.environ.get(AVATAR_ENCRYPTION_ADDON_TOKEN_ENV, "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310 - configured trusted local/private addon endpoint.
            payload = json.loads(response.read().decode("utf-8") or "{}")
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as exc:
        return {
            "ok": False,
            "status": "failed",
            "schema": AVATAR_ENCRYPTION_SCHEMA,
            "error": f"Private Avatar Encryption addon call failed: {exc}",
            "connector": connector,
        }
    result = ensure_dict_payload(payload, "avatar encryption private addon response")
    result.setdefault("schema", AVATAR_ENCRYPTION_SCHEMA)
    result.setdefault("connector", connector)
    return result


def scan_avatar_encryption_sync(request: AvatarEncryptionScanRequest) -> dict[str, Any]:
    try:
        avatar_path = request.avatar_path or avatar_tuning.DASHBOARD_RUNTIME.current_avatar_path
        if request.inventory is not None:
            inventory = copy.deepcopy(request.inventory)
        else:
            settings = load_dashboard_settings(request)
            inventory = shaders.scan_shader_materials_direct(settings, avatar_path)
        scan = build_avatar_encryption_scan_payload(
            inventory=inventory,
            avatar_path=avatar_path,
            include_compatibility=bool(request.include_compatibility),
        )
        emit_log(
            "info",
            "avatar-encryption",
            "Avatar encryption compatibility scanned.",
            {
                "avatarPath": avatar_path,
                "candidateCount": scan["summary"]["candidateCount"],
                "compatibilityOnlyCount": scan["summary"]["compatibilityOnlyCount"],
            },
        )
        return scan
    except (RuntimeError, UnityMcpError) as exc:
        emit_log("error", "avatar-encryption", "Failed to scan avatar encryption compatibility.", {"error": str(exc)})
        raise UnityOperationRejected(exc) from exc


def plan_avatar_encryption_sync(request: AvatarEncryptionPlanRequest) -> dict[str, Any]:
    profile = avatar_encryption_request_profile(request)
    scan = scan_avatar_encryption_sync(
        AvatarEncryptionScanRequest(
            settings_path=request.settings_path,
            unity_host=request.unity_host,
            unity_port=request.unity_port,
            unity_instance=request.unity_instance,
            avatar_path=request.avatar_path,
            inventory=request.inventory,
            include_compatibility=request.include_compatibility,
        )
    )
    target_families = normalize_avatar_encryption_target_families(request.target_shader_families)
    unsupported_target_families = [family for family in target_families if family not in AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES]
    selected_candidates = [
        item for item in scan["targets"]
        if item.get("status") == "candidate" and item.get("shaderFamilyId") in target_families
    ]
    requested_target_filter_active = has_avatar_encryption_target_filter(request)
    if requested_target_filter_active:
        selected_candidates = filter_avatar_encryption_requested_targets(selected_candidates, request)
    platform = normalize_avatar_encryption_platform(request.target_platform or request.platform)
    addon_status = avatar_encryption_addon_status_sync()
    warnings: list[str] = []
    blocking_ids: list[str] = []

    if not request.confirm_creator_owned_assets:
        warnings.append("Creator-owned asset confirmation is required before any future apply/remove request.")
    if not selected_candidates:
        blocking_ids.append("shader_family.no_liltoon_or_poiyomi_candidate")
        if requested_target_filter_active:
            blocking_ids.append("targets.requested_targets_not_found")
    if unsupported_target_families:
        blocking_ids.append("shader_family.requested_restore_adapter_missing")
    if platform["status"] != "supported":
        blocking_ids.append("platform.windows_only")
    if not addon_status["connector"]["configured"]:
        blocking_ids.append("addon.private_module_not_configured")
    if profile.get("applyStatus") != "available":
        blocking_ids.append("profile.paranoid_blendshape_proof_required")

    plan_status = "blocked" if blocking_ids else "request_ready"
    plan = {
        "schema": AVATAR_ENCRYPTION_SCHEMA,
        "addonVersion": AVATAR_ENCRYPTION_ADDON_VERSION,
        "phase": "M3/M4-apply-request",
        "status": plan_status,
        "readOnly": True,
        "writeStatus": "blocked" if blocking_ids else "approval_request_available",
        "writeBlockReason": (
            "; ".join(blocking_ids)
            if blocking_ids
            else "Direct apply remains blocked. Use the dedicated request tools; approved execution is handed to the configured private addon after checkpoint."
        ),
        "profile": profile,
        "recommendedProfile": AVATAR_ENCRYPTION_RECOMMENDED_PROFILE,
        "profileCards": avatar_encryption_profile_cards(),
        "benchmarkTable": avatar_encryption_benchmark_table(),
        "benchmarkAssumptions": {
            "kind": "estimated_static_profile_budget",
            "baselineFps": 90,
            "avatarScales": list(AVATAR_ENCRYPTION_BENCHMARK_TRIANGLES),
            "note": "Deterministic planning estimate for profile comparison; replace with captured GPU data when project-specific benchmark evidence exists.",
        },
        "avatarPath": scan.get("avatarPath") or request.avatar_path or "",
        "targetShaderFamilies": list(target_families),
        "unsupportedTargetFamilies": unsupported_target_families,
        "priorityOrder": ["liltoon", "poiyomi", "compatibility-only"],
        "selectedCandidateCount": len(selected_candidates),
        "selectedCandidates": selected_candidates,
        "compatibilityTargets": scan["compatibilityTargets"],
        "externalAddon": addon_status["connector"],
        "platform": platform,
        "layers": [{"id": "profile_managed", "label": str(profile.get("label") or "Profile"), "status": "managed_by_private_addon"}],
        "hardGate": {
            "status": "blocked" if blocking_ids else "request_ready",
            "blockingIds": blocking_ids,
            "warnings": warnings,
        },
        "ownershipGate": {
            "status": "confirmed" if request.confirm_creator_owned_assets else "required_before_write",
            "confirmed": bool(request.confirm_creator_owned_assets),
            "requiredBeforeWrite": True,
        },
        "proofRequirements": avatar_encryption_proof_requirements(),
        "dynamicTimePolicy": {"mode": "private_addon_managed", "details": "Implementation details are intentionally omitted from public reports."},
        "futureRequestTools": {
            "liltoonApplyRequest": "vrcforge_avatar_encryption_liltoon_apply_request",
            "poiyomiApplyRequest": "vrcforge_avatar_encryption_poiyomi_apply_request",
            "removeRequest": "vrcforge_avatar_encryption_remove_request",
            "status": "registered_request_only_private_addon_connector",
        },
        "futureCapabilities": [
            {"id": "liltoon.apply_request", "tool": "vrcforge_avatar_encryption_liltoon_apply_request", "registered": True},
            {"id": "poiyomi.apply_request", "tool": "vrcforge_avatar_encryption_poiyomi_apply_request", "registered": True},
            {"id": "remove.restore_originals", "tool": "vrcforge_avatar_encryption_remove_request", "registered": True},
        ],
        "nextSteps": [
            "Run apply requests on creator-owned disposable copies before using them on production avatars.",
            "Capture before/apply/remove/rollback visual evidence for each real project proof.",
            "Use remove request first for normal cleanup; use checkpoint rollback when remove cannot resolve an original asset.",
            "Keep Generic/Standard/unknown shader families as compatibility-only until a restore adapter exists.",
            "Configure the private Avatar Encryption addon before any apply/remove request can execute.",
        ],
    }
    return {"ok": True, "schema": AVATAR_ENCRYPTION_SCHEMA, "scan": scan, "plan": plan}


def preview_avatar_encryption_sync(request: AvatarEncryptionPreviewRequest) -> dict[str, Any]:
    if request.plan and request.inventory is None and not request.avatar_path:
        plan_payload = copy.deepcopy(request.plan)
        plan = ensure_dict(plan_payload)
        hard_gate = ensure_dict(plan.get("hardGate"))
        blocking_ids = [
            str(item)
            for item in ensure_list_payload(hard_gate.get("blockingIds") or [], "avatar encryption hard gate blockers")
        ]
        if "plan.untrusted_external_plan" not in blocking_ids:
            blocking_ids.append("plan.untrusted_external_plan")
        hard_gate["status"] = "blocked"
        hard_gate["blockingIds"] = blocking_ids
        plan["status"] = "blocked"
        plan["writeStatus"] = "blocked"
        plan["writeBlockReason"] = "; ".join(blocking_ids)
        plan["selectedCandidates"] = []
        plan["hardGate"] = hard_gate
    else:
        plan_payload = plan_avatar_encryption_sync(request).get("plan")
        plan = ensure_dict(plan_payload)
    candidates = ensure_list_payload(plan.get("selectedCandidates") or [], "avatar encryption selected candidates")
    eligible_candidates, blocked_candidates = filter_avatar_encryption_preview_candidates(candidates)
    write_targets = [
        {
            "materialId": item.get("materialId") or "",
            "rendererId": item.get("rendererId") or "",
            "rendererPath": item.get("rendererPath") or "",
            "slotIndex": item.get("slotIndex", 0),
            "materialName": item.get("materialName") or "",
            "shaderFamily": item.get("shaderFamily") or "",
            "shaderFamilyId": normalize_avatar_encryption_shader_family(item.get("shaderFamilyId") or item.get("shaderFamily")),
            "adapterId": normalize_avatar_encryption_shader_family(item.get("shaderFamilyId") or item.get("shaderFamily")),
            "targetResolutionStatus": "resolved" if item.get("rendererPath") and item.get("materialId") else "needs_resolution",
            "wouldCreate": [
                "private addon output under the configured VRCForge output folder",
                "approval audit entry",
                "private addon rollback manifest",
            ],
            "wouldModifyOriginalAsset": False,
        }
        for item in eligible_candidates
        if isinstance(item, dict)
    ]
    return {
        "ok": True,
        "schema": AVATAR_ENCRYPTION_SCHEMA,
        "addonVersion": AVATAR_ENCRYPTION_ADDON_VERSION,
        "previewOnly": True,
        "writeAllowed": False,
        "wouldWrite": False,
        "applyRequestReady": bool(write_targets) and ensure_dict(plan.get("hardGate")).get("status") == "request_ready",
        "blockedApply": {
            "status": "approval_required" if write_targets and ensure_dict(plan.get("hardGate")).get("status") == "request_ready" else "blocked",
            "reason": (
                "Direct apply is unavailable. Use lilToon/Poiyomi apply-request; approved execution creates a pre-write checkpoint."
                if write_targets and ensure_dict(plan.get("hardGate")).get("status") == "request_ready"
                else "Avatar-encryption apply request is blocked by the hard gate or has no eligible lilToon/Poiyomi targets."
            ),
        },
        "plan": plan,
        "writeTargetsPreview": write_targets,
        "blockedTargetsPreview": blocked_candidates,
        "rollbackPolicyPreview": {
            "futureScope": ["Assets", "Packages", "ProjectSettings"],
            "requiresCheckpoint": True,
            "removeMustRestoreOriginalMeshesAndMaterials": True,
            "normalCleanupTool": "vrcforge_avatar_encryption_remove_request",
            "checkpointRollbackTool": "vrcforge_restore_checkpoint",
            "supportBundlesMustRedactSecrets": True,
        },
    }


def build_avatar_encryption_scan_payload(
    inventory: dict[str, Any],
    avatar_path: str | None,
    include_compatibility: bool,
) -> dict[str, Any]:
    materials = ensure_list_payload(inventory.get("materials") or [], "shader material inventory")
    targets = [build_avatar_encryption_target(material) for material in materials if isinstance(material, dict)]
    if not include_compatibility:
        targets = [target for target in targets if target["supportLevel"] == "first_class"]
    targets.sort(key=lambda item: (int(item.get("priority") or 99), str(item.get("materialName") or "")))
    compatibility_targets = [target for target in targets if target["supportLevel"] != "first_class"]
    first_class_targets = [target for target in targets if target["supportLevel"] == "first_class"]
    summary = {
        "materialCount": len(materials),
        "targetCount": len(targets),
        "candidateCount": sum(1 for target in targets if target["status"] == "candidate"),
        "lilToonCandidateCount": sum(1 for target in targets if target["shaderFamilyId"] == "liltoon" and target["status"] == "candidate"),
        "poiyomiCandidateCount": sum(1 for target in targets if target["shaderFamilyId"] == "poiyomi" and target["status"] == "candidate"),
        "compatibilityOnlyCount": len(compatibility_targets),
        "blockedCount": sum(1 for target in targets if target["status"] == "blocked"),
    }
    return {
        "ok": True,
        "schema": AVATAR_ENCRYPTION_SCHEMA,
        "addonVersion": AVATAR_ENCRYPTION_ADDON_VERSION,
        "phase": "M2-preview",
        "readOnly": True,
        "avatarPath": avatar_path or infer_avatar_path_from_inventory(inventory),
        "inventorySummary": inventory.get("summary") or {},
        "summary": summary,
        "firstClassTargets": first_class_targets,
        "compatibilityTargets": compatibility_targets,
        "targets": targets,
        "policy": {
            "primaryFamilies": ["lilToon", "Poiyomi"],
            "otherFamilies": "compatibility-only blocked preview",
            "applyAvailable": True,
            "applyMode": "dedicated_request_tool_only",
        },
    }


def build_avatar_encryption_target(material: dict[str, Any]) -> dict[str, Any]:
    family_id = normalize_avatar_encryption_shader_family(material.get("shader_family") or material.get("shader_name"))
    first_class = family_id in AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES
    blockers: list[str] = []
    warnings: list[str] = []
    if not first_class:
        blockers.append("shader_family.restore_adapter_missing")
    if family_id == "generic":
        warnings.append("Generic semantic shader support can report compatibility but has no restore fork.")
    if not str(material.get("renderer_path") or ""):
        warnings.append("Renderer path is missing; future apply would require a concrete renderer/material slot.")
    return {
        "materialId": str(material.get("material_id") or ""),
        "materialName": str(material.get("material_name") or ""),
        "rendererPath": str(material.get("renderer_path") or material.get("item_path") or ""),
        "rendererId": str(material.get("renderer_id") or ""),
        "slotIndex": material.get("slot_index", 0),
        "meshName": str(material.get("mesh_name") or ""),
        "shaderName": str(material.get("shader_name") or ""),
        **({"renderMode": material["render_mode"]} if "render_mode" in material else {}),
        "shaderFamily": avatar_encryption_shader_family_label(family_id),
        "shaderFamilyId": family_id,
        "priority": 1 if family_id == "liltoon" else 2 if family_id == "poiyomi" else 50,
        "supportLevel": "first_class" if first_class else "compatibility_only",
        "status": "candidate" if first_class else "blocked",
        "recommendedAdapter": f"{family_id}_restore_adapter" if first_class else "",
        "adapterDecision": shader_adapter_definition(family_id),
        "blockers": blockers,
        "warnings": warnings,
    }


def normalize_avatar_encryption_shader_family(value: Any) -> str:
    family = normalize_shader_family_id(value)
    return "generic" if family == "generic-semantic" else family


def avatar_encryption_shader_family_label(family_id: str) -> str:
    return "Generic" if family_id == "generic" else shader_family_label(family_id)


def normalize_avatar_encryption_target_families(values: list[str] | None) -> tuple[str, ...]:
    families = []
    requested_values = values if values else list(AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES)
    for value in requested_values:
        family = normalize_avatar_encryption_shader_family(value)
        if family not in families:
            families.append(family)
    return tuple(families or AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES)


def normalize_avatar_encryption_profile(value: Any) -> str:
    profile = str(value or AVATAR_ENCRYPTION_RECOMMENDED_PROFILE).strip().lower().replace("-", "_").replace(" ", "_")
    aliases = {
        "low": "lite",
        "light": "lite",
        "balanced": "standard",
        "default": "standard",
        "normal": "standard",
        "high": "paranoid",
        "max": "paranoid",
        "maximum": "paranoid",
    }
    profile = aliases.get(profile, profile)
    return profile if profile in AVATAR_ENCRYPTION_PROFILES else AVATAR_ENCRYPTION_RECOMMENDED_PROFILE


def avatar_encryption_profile_definition(profile_id: str) -> dict[str, Any]:
    profile = copy.deepcopy(AVATAR_ENCRYPTION_PROFILES.get(profile_id) or AVATAR_ENCRYPTION_PROFILES[AVATAR_ENCRYPTION_RECOMMENDED_PROFILE])
    return profile


def avatar_encryption_request_profile(request: AvatarEncryptionPlanRequest) -> dict[str, Any]:
    profile_id = normalize_avatar_encryption_profile(request.protection_profile or request.profile)
    return avatar_encryption_profile_definition(profile_id)


def avatar_encryption_profile_cards() -> list[dict[str, Any]]:
    cards: list[dict[str, Any]] = []
    for profile_id in ("lite", "standard", "paranoid"):
        profile = avatar_encryption_profile_definition(profile_id)
        cards.append({
            "id": profile["id"],
            "icon": profile["icon"],
            "title": profile["uiTitle"],
            "label": profile["label"],
            "description": profile["uiDescription"],
            "recommended": bool(profile.get("recommended")),
            "cost": profile["gpuCost"],
            "deviceFit": profile["deviceFit"],
            "protection": profile["plainProtection"],
            "applyStatus": profile["applyStatus"],
        })
    return cards


def avatar_encryption_benchmark_table() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    baseline_fps = 90.0
    baseline_frame_ms = 1000.0 / baseline_fps
    for triangles in AVATAR_ENCRYPTION_BENCHMARK_TRIANGLES:
        scale = (triangles / 50_000.0) ** 0.85
        for profile_id in ("lite", "standard", "paranoid"):
            profile = AVATAR_ENCRYPTION_PROFILES[profile_id]
            impact_percent = round(float(profile["costWeight"]) * scale, 1)
            estimated_fps = round(baseline_fps * (1.0 - impact_percent / 100.0), 1)
            frame_ms = 1000.0 / max(estimated_fps, 1.0)
            rows.append({
                "profile": profile_id,
                "label": profile["label"],
                "triangles": triangles,
                "avatarScale": f"{triangles // 1000}k triangles",
                "baselineFps": int(baseline_fps),
                "estimatedFps": estimated_fps,
                "estimatedFpsLoss": round(baseline_fps - estimated_fps, 1),
                "estimatedFrameTimeAddedMs": round(frame_ms - baseline_frame_ms, 2),
                "estimatedImpactPercent": impact_percent,
                "gpuCost": profile["gpuCost"],
            })
    return rows


def filter_avatar_encryption_preview_candidates(candidates: list[Any]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    eligible: list[dict[str, Any]] = []
    blocked: list[dict[str, Any]] = []
    for candidate in candidates:
        if not isinstance(candidate, dict):
            continue
        family_id = normalize_avatar_encryption_shader_family(candidate.get("shaderFamilyId") or candidate.get("shaderFamily"))
        is_candidate = candidate.get("status") == "candidate"
        if is_candidate and family_id in AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES:
            eligible.append(candidate)
            continue
        blocked.append(
            {
                "materialId": candidate.get("materialId") or "",
                "rendererId": candidate.get("rendererId") or "",
                "rendererPath": candidate.get("rendererPath") or "",
                "slotIndex": candidate.get("slotIndex", 0),
                "materialName": candidate.get("materialName") or "",
                "shaderFamily": candidate.get("shaderFamily") or avatar_encryption_shader_family_label(family_id),
                "shaderFamilyId": family_id,
                "status": "blocked",
                "reason": "Only lilToon and Poiyomi first-class candidates may appear in writeTargetsPreview.",
            }
        )
    return eligible, blocked


def has_avatar_encryption_target_filter(request: AvatarEncryptionPlanRequest) -> bool:
    return bool(request.material_ids or request.renderer_paths or request.targets)


def filter_avatar_encryption_requested_targets(
    candidates: list[dict[str, Any]],
    request: AvatarEncryptionPlanRequest,
) -> list[dict[str, Any]]:
    material_ids = {str(value or "").strip() for value in request.material_ids}
    renderer_paths = {str(value or "").strip() for value in request.renderer_paths}
    renderer_ids: set[str] = set()
    for target in request.targets:
        if not isinstance(target, dict):
            continue
        material_id = str(target.get("materialId") or target.get("material_id") or "").strip()
        renderer_path = str(target.get("rendererPath") or target.get("renderer_path") or "").strip()
        renderer_id = str(target.get("rendererId") or target.get("renderer_id") or "").strip()
        if material_id:
            material_ids.add(material_id)
        if renderer_path:
            renderer_paths.add(renderer_path)
        if renderer_id:
            renderer_ids.add(renderer_id)

    material_ids.discard("")
    renderer_paths.discard("")
    renderer_ids.discard("")
    if not (material_ids or renderer_paths or renderer_ids):
        return candidates

    selected: list[dict[str, Any]] = []
    for candidate in candidates:
        material_id = str(candidate.get("materialId") or "").strip()
        renderer_path = str(candidate.get("rendererPath") or "").strip()
        renderer_id = str(candidate.get("rendererId") or "").strip()
        if material_id in material_ids or renderer_path in renderer_paths or renderer_id in renderer_ids:
            selected.append(candidate)
    return selected


def normalize_avatar_encryption_platform(value: Any) -> dict[str, Any]:
    platform = str(value or "pc").strip().lower()
    if platform in {"pc", "windows"}:
        return {"id": "pc", "label": "PC", "status": "supported"}
    if platform in {"quest", "android"}:
        return {
            "id": "quest_android",
            "label": "Quest/Android",
            "status": "blocked",
            "reason": "Avatar Encryption is Windows PC-only; Quest/Android requests are blocked for this feature.",
        }
    return {"id": platform or "unknown", "label": platform or "unknown", "status": "blocked", "reason": "Unknown platform."}


def avatar_encryption_proof_requirements() -> list[str]:
    return [
        "Disposable avatar proof is required before using this on a production avatar.",
        "Source assets are preserved; private addon output is checkpointed.",
        "Unity compile errors remain zero.",
        "Build/Test readiness or explainable blocker is recorded.",
        "Visual proof includes before, applied, removed, and rollback screenshots.",
        "Remove operation restores the original avatar state.",
        "Support bundles redact secrets and private project details.",
    ]


def _safe_unity_asset_relative_path(value: str, *, label: str) -> str:
    text = str(value or "").replace("\\", "/").strip().strip("/")
    path = PurePosixPath(text)
    parts = path.parts
    if (
        not parts
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in parts)
        or parts[0] != "Assets"
    ):
        raise AgentGatewayError(f"{label} must be a safe Unity asset-relative path under Assets/.", status_code=400)
    return path.as_posix()


def _normalize_avatar_encryption_managed_asset_path(
    value: str,
    *,
    project_path: str,
    label: str,
    default_value: str = "",
) -> str:
    raw = str(value or default_value or "").strip()
    if not raw:
        raise AgentGatewayError(f"{label} is required.", status_code=400)

    candidate = Path(raw)
    if candidate.is_absolute():
        project_text = str(project_path or "").strip()
        if not project_text:
            raise AgentGatewayError(f"{label} absolute paths require projectPath.", status_code=400)
        project_root = Path(project_text)
        if not project_root.is_absolute():
            raise AgentGatewayError(f"{label} absolute paths require an absolute projectPath.", status_code=400)
        try:
            relative = candidate.resolve().relative_to(project_root.resolve()).as_posix()
        except ValueError as exc:
            raise AgentGatewayError(f"{label} must stay inside projectPath.", status_code=400) from exc
    else:
        relative = raw

    normalized = _safe_unity_asset_relative_path(relative, label=label)
    allowed_root = PurePosixPath(AVATAR_ENCRYPTION_OUTPUT_ROOT).as_posix()
    if normalized != allowed_root and not normalized.startswith(allowed_root + "/"):
        raise AgentGatewayError(f"{label} must stay under {AVATAR_ENCRYPTION_OUTPUT_ROOT}.", status_code=400)
    return normalized


def normalize_avatar_encryption_output_folder(value: str, project_path: str) -> str:
    return _normalize_avatar_encryption_managed_asset_path(
        value,
        project_path=project_path,
        label="outputFolder",
        default_value=AVATAR_ENCRYPTION_OUTPUT_ROOT,
    )


def normalize_avatar_encryption_manifest_path(value: str | None, project_path: str) -> str:
    raw = str(value or "").strip()
    if not raw:
        return ""
    manifest_path = _normalize_avatar_encryption_managed_asset_path(
        raw,
        project_path=project_path,
        label="manifestPath",
    )
    if PurePosixPath(manifest_path).suffix.lower() != ".json":
        raise AgentGatewayError("manifestPath must point to a JSON manifest.", status_code=400)
    return manifest_path


def infer_avatar_path_from_inventory(inventory: dict[str, Any]) -> str:
    for material in ensure_list_payload(inventory.get("materials") or [], "shader material inventory"):
        if isinstance(material, dict) and material.get("avatar_path"):
            return str(material.get("avatar_path") or "")
    return ""


def apply_avatar_encryption_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = dict(params or {})
    return call_avatar_encryption_addon("apply", params)


def remove_avatar_encryption_sync(params: dict[str, Any]) -> dict[str, Any]:
    params = dict(params or {})
    return call_avatar_encryption_addon("remove", params)
