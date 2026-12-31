from __future__ import annotations

import re
from typing import Any, Mapping


class PackageContractError(ValueError):
    pass


_AGENTIC_WRITE_PERMISSIONS = frozenset({
    "unity_modify_materials", "unity_modify_prefab", "unity_modify_components",
    "write_project_files", "delete_files", "write_outside_project",
    "execute_shell", "run_editor_script",
})


def has_agentic_write_permission(manifest: Mapping[str, Any]) -> bool:
    return bool(_AGENTIC_WRITE_PERMISSIONS.intersection(manifest.get("permissions") or []))


def validate_agentic_skill_contract(
    manifest: Mapping[str, Any], metadata: Mapping[str, Any] | None
) -> dict[str, Any]:
    has_write_permission = has_agentic_write_permission(manifest)
    safety = manifest.get("safety")
    mode = metadata.get("permissionMode") if metadata is not None else None
    required_safety = {
        "runtimeApprovalRequired": True,
        "checkpointRequired": True,
        "rollbackRequiresSeparateApproval": True,
    }
    if mode == "read_only" and has_write_permission:
        raise PackageContractError("A read_only Skill cannot declare write-capable package permissions.")
    if (has_write_permission or mode == "approval_required") and safety != required_safety:
        raise PackageContractError(
            "A signed agentic Skill must declare runtime approval, checkpoint, and separate rollback safety."
        )
    if metadata is None:
        raise PackageContractError("Agentic Skill entrypoint must be readable UTF-8 text.")
    if mode not in {"read_only", "approval_required", "advanced_power_mode", "preview", "instruction_only"}:
        raise PackageContractError("A signed agentic Skill requires an explicit supported permission-mode.")
    if has_write_permission and mode != "approval_required":
        raise PackageContractError("A write-capable agentic Skill must use approval_required permission mode.")
    if mode != "approval_required" and safety is not None:
        raise PackageContractError("Read-only or instruction-only agentic Skills cannot declare write safety.")
    return {"readOnly": mode == "read_only", "safety": dict(safety or {})}


def validate_deterministic_plan(document: Any) -> tuple[list[dict[str, Any]], bool]:
    if not isinstance(document, dict):
        raise PackageContractError("A deterministic workflow must contain a JSON object.")
    if document.get("schema") != "vrcforge.deterministic_execution_plan.v1":
        raise PackageContractError(
            "A deterministic execution plan requires the vrcforge.deterministic_execution_plan.v1 schema."
        )
    dynamic_fields = {
        "branch", "branches", "branchSelector", "loop", "loops", "dynamicTools", "toolSelector",
    }
    if dynamic_fields.intersection(document):
        raise PackageContractError("A deterministic workflow cannot branch, loop, or select tools dynamically.")
    steps = document.get("steps")
    if not isinstance(steps, list) or not steps or len(steps) > 256:
        raise PackageContractError("A deterministic workflow requires 1 to 256 fixed ordered atomic steps.")
    blocked_tools = {
        "vrcforge_request_apply", "vrcforge_apply_approved", "vrcforge_restore_checkpoint",
        "vrcforge_restore_last_backup",
    }
    normalized_steps: list[dict[str, Any]] = []
    contains_write = False
    for index, step in enumerate(steps):
        if not isinstance(step, dict):
            raise PackageContractError(f"Deterministic workflow step {index} must be an object.")
        tool = step.get("tool")
        if not isinstance(tool, str) or re.fullmatch(r"vrcforge_[a-z][a-z0-9_]{0,120}", tool) is None:
            raise PackageContractError(
                f"Deterministic workflow step {index} requires one fixed VRCForge atomic tool."
            )
        if (
            tool in blocked_tools
            or tool.startswith("vrcforge_rollback_")
            or {"tools", "conditional", "conditionalRoutes", "branch", "branches", "loop", "when"}.intersection(step)
        ):
            raise PackageContractError(
                f"Deterministic workflow step {index} cannot branch or bypass supervised approval."
            )
        arguments = step.get("arguments", {})
        if not isinstance(arguments, dict):
            raise PackageContractError(f"Deterministic workflow step {index} arguments must be an object.")
        writes = step.get("writes", False)
        if not isinstance(writes, bool):
            raise PackageContractError(f"Deterministic workflow step {index} writes must be a boolean.")
        if writes and (
            step.get("runtimeApprovalRequired") is not True
            and step.get("runtimePermissionGateRequired") is not True
        ):
            raise PackageContractError(
                f"Deterministic workflow write step {index} requires runtime approval or permission gating."
            )
        contains_write = contains_write or writes
        normalized_steps.append(dict(step))
    if contains_write:
        approval = document.get("approval")
        checkpoint = document.get("checkpoint")
        rollback = document.get("rollback")
        if (
            not isinstance(approval, dict) or approval.get("required") is not True
            or not isinstance(checkpoint, dict) or checkpoint.get("required") is not True
            or not isinstance(rollback, dict)
            or rollback.get("required") is not True
            or rollback.get("requiresSeparateApproval") is not True
        ):
            raise PackageContractError(
                "Deterministic write workflows require approval, checkpoint, and separately approved rollback."
            )
    return normalized_steps, contains_write
