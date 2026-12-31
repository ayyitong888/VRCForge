"""Risk and mandatory confirmation rules for both write entry points."""

from __future__ import annotations

from typing import Any, Mapping

from backend.common.values import normalize_risk_level
from backend.tools.contracts import AgentGatewayError, AgentWriteHandler



CHECKPOINT_RESTORE_MANUAL_APPROVAL_REASON = (
    "Checkpoint restore always requires manual user approval outside the approved task's exact recovery scope."
)
OWNED_ROLLBACK_ARGUMENT = "_vrcforge_owned_rollback"
_AVATAR_UPLOAD_MANUAL_APPROVAL_REASON = (
    "VRChat avatar upload always requires one exact user confirmation because remote metadata, "
    "visibility, thumbnail, or bundle changes cannot be undone by a local checkpoint."
)
_ALWAYS_MANUAL_APPROVAL_TOOLS = frozenset({
    "vrcforge_rollback_parameters",
    "vrcforge_rollback_project_lifecycle",
    "vrcforge_rollback_project_catalog_registration",
    "vrcforge_save_personal_skill_fusion",
    "vrcforge_rollback_personal_skill_version",
})
_RISK_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


def resolve_write_risk(
    handler: AgentWriteHandler, arguments: Mapping[str, Any],
) -> tuple[str, str]:
    """Return declared and effective risk. A classifier may only increase it."""
    base = normalize_risk_level(handler.risk_level)
    if handler.risk_level_resolver is None:
        return base, base
    try:
        resolved = str(handler.risk_level_resolver(dict(arguments)) or "").strip().lower()
    except AgentGatewayError:
        raise
    except Exception as exc:
        raise AgentGatewayError(
            f"{type(exc).__name__}: {exc} "
            f"(Could not determine write risk for {handler.name}.)",
            status_code=500,
        ) from exc
    if resolved not in _RISK_RANK:
        raise AgentGatewayError(
            f"Write risk resolver returned an invalid level for {handler.name}.",
            status_code=500,
        )
    return base, resolved if _RISK_RANK[resolved] > _RISK_RANK[base] else base


def mandatory_write_confirmation(
    target: str,
    full_permission: bool,
    handler_reason: str,
    matched_restore_recovery: Mapping[str, Any] | None = None,
    *,
    effect_declared: bool = True,
    owned_rollback: bool = False,
    restore_mode: str | None = None,
) -> tuple[str, bool]:
    """Return the mandatory reason and whether a matching recovery permits auto restore."""
    if full_permission:
        # A recovery match controls restoration mechanics, never the permission tier.
        return "", bool(target == "vrcforge_restore_checkpoint" and restore_mode != "history"
                        and owned_rollback and matched_restore_recovery is not None)
    if not effect_declared:
        return "This tool has not declared its effects and requires approval as a write.", False
    if target in {"vrcforge_apply_unity_desktop_input", "vrcforge_install_user_unity_tools"}:
        return handler_reason, False
    if target == "vrcforge_restore_checkpoint":
        if restore_mode == "history":
            return ("Full restore will overwrite later edits and delete files added after this checkpoint "
                    "within the selected scope. Explicit user approval is required."), False
        if not owned_rollback or matched_restore_recovery is None:
            return CHECKPOINT_RESTORE_MANUAL_APPROVAL_REASON, False
        return "", True
    if target == "vrcforge_rollback_parameters" and owned_rollback:
        return "", False
    if target in _ALWAYS_MANUAL_APPROVAL_TOOLS:
        reason = (
            "A proposed personal Skill fusion always requires explicit manual user confirmation."
            if target == "vrcforge_save_personal_skill_fusion"
            else "Restoring an archived personal Skill version always requires explicit manual user confirmation."
            if target == "vrcforge_rollback_personal_skill_version"
            else "Rollback operations always require explicit manual user confirmation."
        )
        return reason, False
    if target == "vrcforge_build_and_upload_avatar":
        return _AVATAR_UPLOAD_MANUAL_APPROVAL_REASON, False
    return "", False


def strictest_step_policy(steps, full_permission, auto_reason, preview):
    """A higher declared risk must not hide another step's escalation or manual policy."""
    manual = mandatory = action = elevation = ""
    risk = "low"
    for handler, arguments, (reason, base, effective) in steps:
        risk = max(risk, effective, key=_RISK_RANK.__getitem__)
        manual = manual or reason
        required, _ = mandatory_write_confirmation(
            handler.name, full_permission, reason, effect_declared=handler.effect_declared,
        )
        mandatory = mandatory or required
        if effective != base and not elevation:
            elevation = (f"These arguments elevate {handler.name} from {base} to {effective} risk "
                         "and require manual approval in Auto Approve mode.")
        action = action or auto_reason(handler.name, arguments, preview)
        preview = None  # The authoritative preview covers the entire group.
    return manual, risk, action, mandatory, elevation
