"""Build avatar protection previews and submit explicit approval requests."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from backend.approval.transactions import AgentApprovalTransactionService
from backend.common.values import ensure_dict, ensure_list_payload, normalize_path_string
from backend.tools.contracts import AgentGatewayError
from backend.unity import protection as unity_protection
from dashboard_api_models import AvatarEncryptionApplyRequest, AvatarEncryptionRemoveRequest


def request_avatar_encryption_apply_sync(
    params: dict[str, Any],
    target_family: str | None = None,
    agent_name: str = "external-agent",
    *,
    approvals: AgentApprovalTransactionService,
    preview_protection: Callable[[AvatarEncryptionApplyRequest], dict[str, Any]],
) -> dict[str, Any]:
    params = dict(params or {})
    family = unity_protection.normalize_avatar_encryption_shader_family(target_family or params.get("targetShaderFamily") or params.get("target_shader_family") or "")
    if family not in unity_protection.AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES:
        families = unity_protection.normalize_avatar_encryption_target_families(params.get("targetShaderFamilies") or params.get("target_shader_families"))
        family = families[0] if families and families[0] in unity_protection.AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES else ""
    if family not in unity_protection.AVATAR_ENCRYPTION_PRIMARY_SHADER_FAMILIES:
        return {"ok": False, "status": "blocked", "error": "targetShaderFamily must be lilToon or Poiyomi for avatar-encryption apply requests."}

    params["targetShaderFamilies"] = [family]
    request = AvatarEncryptionApplyRequest(**params)
    preview = preview_protection(request)
    plan = ensure_dict(preview.get("plan"))
    hard_gate = ensure_dict(plan.get("hardGate"))
    write_targets = ensure_list_payload(preview.get("writeTargetsPreview") or [], "avatar encryption write target preview")
    blocked_reasons: list[str] = []
    if hard_gate.get("status") != "request_ready":
        blocked_reasons.extend(str(item) for item in ensure_list_payload(hard_gate.get("blockingIds") or [], "avatar encryption hard gate blockers"))
    if not request.confirm_creator_owned_assets:
        blocked_reasons.append("ownership.confirm_creator_owned_assets_required")
    if not write_targets:
        blocked_reasons.append("targets.no_liltoon_or_poiyomi_targets")

    if blocked_reasons:
        return {
            "ok": False,
            "status": "blocked",
            "error": "; ".join(blocked_reasons),
            "preview": preview,
        }

    avatar_path = str(plan.get("avatarPath") or request.avatar_path or "").strip()
    project_path = normalize_path_string(request.project_path or "")
    try:
        output_folder = unity_protection.normalize_avatar_encryption_output_folder(request.output_folder, project_path)
    except AgentGatewayError as exc:
        return {"ok": False, "status": "blocked", "error": str(exc), "preview": preview}
    profile = ensure_dict(plan.get("profile"))
    apply_arguments = {
        "avatarPath": avatar_path,
        "projectPath": project_path,
        "profile": str(profile.get("id") or unity_protection.AVATAR_ENCRYPTION_RECOMMENDED_PROFILE),
        "protectionProfile": str(profile.get("id") or unity_protection.AVATAR_ENCRYPTION_RECOMMENDED_PROFILE),
        "targetShaderFamily": family,
        "targets": write_targets,
        "outputFolder": output_folder,
        "platform": str(ensure_dict(plan.get("platform")).get("id") or request.target_platform or request.platform or "pc"),
        "targetPlatform": str(ensure_dict(plan.get("platform")).get("id") or request.target_platform or request.platform or "pc"),
        "connectorContract": "private-addon-rest-v1",
        "preview": bool(request.preview_unity_write),
        "confirmCreatorOwnedAssets": True,
        "saveAssets": bool(request.save_assets),
    }
    request_preview = {
        **preview,
        "readyToRequest": True,
        "targetTool": unity_protection.AVATAR_ENCRYPTION_ADDON_APPLY_TOOL,
        "targetShaderFamily": family,
        "applyArguments": {
            **apply_arguments,
            "targets": write_targets,
        },
        "directApplyVisible": False,
        "requiresExplicitApproval": True,
        "checkpointRequired": True,
        "rollback": {
            "removeRequestTool": "vrcforge_avatar_encryption_remove_request",
            "checkpointRestoreTool": "vrcforge_restore_checkpoint",
            "manifestRequired": True,
        },
        "limitations": [
            "MVP blocks targets that still need additional validation.",
            "The public repository provides only the connector and supervised request path.",
            "Lite/Standard are available request profiles; Paranoid is blocked until additional proof is complete.",
            "A configured private Avatar Encryption addon is required for execution.",
        ],
    }
    return approvals.create_apply_request(
        {
            "target_tool": unity_protection.AVATAR_ENCRYPTION_ADDON_APPLY_TOOL,
            "arguments": apply_arguments,
            "reason": f"Request supervised Avatar Encryption apply for {unity_protection.avatar_encryption_shader_family_label(family)}.",
            "preview": request_preview,
            "agent_name": agent_name,
            "requires_explicit_approval": True,
            "explicit_approval_reason": "Avatar Encryption apply changes selected avatar assets; explicit approval is required even when global auto mode is enabled.",
        },
        internal_wrapper=True,
    )


def request_avatar_encryption_remove_sync(
    params: dict[str, Any], agent_name: str = "external-agent", *, approvals: AgentApprovalTransactionService,
) -> dict[str, Any]:
    params = dict(params or {})
    request = AvatarEncryptionRemoveRequest(**params)
    if not request.confirm_remove:
        return {
            "ok": False,
            "status": "blocked",
            "error": "confirmRemove=true is required before creating an avatar-encryption remove request.",
        }
    if not str(request.manifest_path or "").strip() and not str(request.avatar_path or "").strip():
        return {
            "ok": False,
            "status": "blocked",
            "error": "manifestPath or avatarPath is required before creating an avatar-encryption remove request.",
        }
    addon_status = unity_protection.avatar_encryption_addon_status_sync()
    if not addon_status["connector"]["configured"]:
        return {
            "ok": False,
            "status": "blocked",
            "error": "addon.private_module_not_configured",
            "connector": addon_status["connector"],
        }
    project_path = normalize_path_string(request.project_path or "")
    try:
        output_folder = unity_protection.normalize_avatar_encryption_output_folder(request.output_folder, project_path)
        manifest_path = unity_protection.normalize_avatar_encryption_manifest_path(request.manifest_path, project_path)
    except AgentGatewayError as exc:
        return {"ok": False, "status": "blocked", "error": str(exc), "connector": addon_status["connector"]}
    arguments = {
        "avatarPath": request.avatar_path or "",
        "projectPath": project_path,
        "manifestPath": manifest_path,
        "outputFolder": output_folder,
        "deleteGeneratedAssets": bool(request.delete_generated_assets),
        "preview": bool(request.preview_unity_write),
        "confirmRemove": True,
        "saveAssets": bool(request.save_assets),
    }
    preview = {
        "ok": True,
        "schema": unity_protection.AVATAR_ENCRYPTION_SCHEMA,
        "addonVersion": unity_protection.AVATAR_ENCRYPTION_ADDON_VERSION,
        "previewOnly": True,
        "readyToRequest": True,
        "targetTool": unity_protection.AVATAR_ENCRYPTION_ADDON_REMOVE_TOOL,
        "directApplyVisible": False,
        "requiresExplicitApproval": True,
        "checkpointRequired": True,
        "avatarPath": request.avatar_path or "",
        "manifestPath": manifest_path,
        "outputFolder": output_folder,
        "deleteGeneratedAssets": bool(request.delete_generated_assets),
        "rollback": {
            "checkpointRestoreTool": "vrcforge_restore_checkpoint",
            "checkpointStillAvailable": True,
        },
    }
    return approvals.create_apply_request(
        {
            "target_tool": unity_protection.AVATAR_ENCRYPTION_ADDON_REMOVE_TOOL,
            "arguments": arguments,
            "reason": "Request supervised Avatar Encryption remove/restore.",
            "preview": preview,
            "agent_name": agent_name,
            "requires_explicit_approval": True,
            "explicit_approval_reason": "Avatar Encryption remove restores renderer mesh/material references and may delete generated assets; explicit approval is required.",
        },
        internal_wrapper=True,
    )
