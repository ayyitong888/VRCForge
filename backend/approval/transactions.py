from __future__ import annotations

from backend import engram
from backend.diagnostics.dispatch_timing import dispatch_clock, included_cost, tool_interval

from backend.unity.results import confirmed_atomic_rollback_failure

import copy
import hmac
import math
import json
import os
import re
import secrets
import threading
import time
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext
from typing import TYPE_CHECKING, Any, Callable, Iterator, Mapping

from backend.external.config import AgentGatewayConfig, SHELL_PREFIX_APPROVAL_CATEGORY, normalize_execution_mode
from backend.approval.audit import apply_run_fields, iter_applied_events
from backend.tools.mcp_client.runtime import McpAgentTools
from backend.approval.review import (
    AssignmentReview, WriteReview, WriteReviewer, corrective_feedback, observed_assignment_target, project_review, review_decision,
)
from backend.approval.write_queue import ProjectWriteReservation, project_write_blockers
from backend.approval.write_jobs import WriteJobCheckpoints
from backend.common.atomic_io import atomic_write_durable_json as atomic_write_json, stable_hash
from backend.common.redaction import redact_sensitive, summarize_params
from backend.common.values import (
    ensure_dict,
    ensure_string_list,
    iter_param_leaf_values,
    summarize_text,
    utc_now_iso,
)
from backend.tools.contracts import (
    AgentGatewayError,
    AgentWriteHandler,
    PreparedWritePreview,
    ApprovedUnityExecutionPlanBuilder,
    CheckpointPrepareHandler,
    CompletionVerificationFinalizeHandler,
    CompletionVerificationPrepareHandler,
    ManualApprovalResolver,
    PreWriteCheckpointPolicy,
    RiskLevelResolver,
    ToolHandler,
    WriteRequestPreparer,
)
from agent_command_safety import is_path_within, looks_like_absolute_path, normalize_filesystem_path
from agent_task_loop import TASK_APPROVAL_CONTEXT_SCHEMA, approval_completion, approval_task_context
from agent_action_targets import action_target
from agent_tool_result_contract import normalize_agent_tool_result, pending_execution_receipt
from backend.unity.job_status import write_job_status
from execution_target import project_root_key
from external_tool_result_contract import (
    WRITE_STATUS_SET,
    build_external_tool_error,
    external_exception_details,
    external_exception_raw_result,
    external_write_failure_view,
    is_gesture_manager_entry_pending,
    is_mcp_error_status,
    strip_deleted_status_fields,
)
from material_shader_assignment import ASSIGNMENT_SCHEMA as MATERIAL_SHADER_ASSIGNMENT_SCHEMA
from prepared_file_imports import prepared_source_read_scope
from prepared_unity_execution import (
    PREPARED_EVIDENCE_KEY,
    PREPARED_UNITY_EXECUTION_ARGUMENT_KEY,
    prepared_call,
    prepared_evidence,
)
from apply_recovery_recheck import is_scene_save_recovery, scene_save_receipt
from backend.approval.recovery_targets import (
    _build_recovery_readback_hint, _extract_recovery_affected_targets, _extract_target_buckets_and_display, _norm_target_token,
)
from backend.approval import group_plan, group_execution, restore_authorization, transaction_dispatch, transaction_recovery as groups
from backend.workspace.projects import extract_project_root
from backend.external.catalog import external_mcp_typed_wrapper_allowed
from tool_usage_contract import tool_usage_description
from backend.tools.contracts import EXPOSURE_LAYER_EXECUTION, WRAPPER_ONLY_WRITE_TARGETS, normalize_exposure_layer
from backend.memory.instructions import UserConstraintsSnapshot
from backend.approval.checkpoints import (
    checkpoint_file_path, checkpoint_file_members,
    CHECKPOINT_RECORD_SCHEMA, LOCAL_STATE_CHECKPOINT_SCOPE, LOCAL_STATE_CHECKPOINT_TARGETS,
    PROJECT_CHAT_CHECKPOINT_MEMBER, PROJECT_CHAT_CHECKPOINT_TARGET, ROLLBACK_COVERAGE_AUDIT_SCHEMA,
    UNITY_PROJECT_CHECKPOINT_SCOPE, checkpoint_failure_result, import_progress_writer, is_unity_project_root,
)
from backend.approval.transaction_dispatch import _confirmed_no_write_failure
from backend.approval.transaction_steps import authorize_steps, bind_group, check_current_group, native_write_receipt
from backend.unity.batch_writes import supervised_group
from backend.approval.write_preparation import (
    _prepare_write_arguments, _write_policy, _write_preparation, _write_rejection, check_import_scope, check_write_input,
)
from backend.approval.policy import (
    AUTO_APPROVAL_MANUAL_WRITE_TOKENS, WRITE_PATH_KEY_MARKERS, _requires_pre_write_checkpoint,
    automatic_checkpoint, extract_approval_id, is_unity_undo_write, saves_scene, unity_undo_receipt,
    write_handler_allows_future_category,
)
from backend.approval.scene_precision import (
    attach_scene_undo_receipt_fields,
    collect_scene_journal_evidence,
    record_unity_undo_scene_precision,
    should_record_write_return_on_error,
)
from backend.approval.recovery_values import APPLY_RECOVERY_ACTIVE_STATUSES, APPLY_RECOVERY_EXEMPT_WRITE_TARGETS, APPLY_RECOVERY_SCHEMA, ROLLBACK_POLICY_SCHEMA
from approved_unity_execution import (
    bind_approved_unity_execution, build_approved_unity_execution_plan,
    create_approved_unity_execution_plan, validate_approved_unity_execution_plan,
)
from unity_mcp_core_client import capture_unity_mcp_core_call_audits
from agent_approval_policy import (
    CHECKPOINT_RESTORE_MANUAL_APPROVAL_REASON,
    OWNED_ROLLBACK_ARGUMENT,
    mandatory_write_confirmation,
    resolve_write_risk,
    strictest_step_policy,
)
from checkpoint_user_policy import bind_approved_write, bind_external_checkpoint_skip, checkpoint_skip_matches
from backend.workspace.package_progress import progress_scope
from operation_context import bind_operation_context
from unity_mcp_core_client import bind_runtime_core_write_settlement
from mcp_tool_descriptor import identity_scope
from backend.desktop.agent_shell_process_supervisor import uses_shell_session


if TYPE_CHECKING:
    from agent_shell_service import ShellApprovalRequest


def _noop_scan_invalidation(_project_root: str, _reason: str) -> None:
    return None


def _noop_scan_completion(
    _project_root: str,
    _reason: str,
    _outcome: Any,
    _marker: Any,
) -> None:
    return None


PATCH_SET_SCHEMA = "vrcforge.modular_patch_set.v1"
_OWNED_ROLLBACK_CATEGORY = "owned-rollback"
_LOCAL_PLAY_TOOLS = {
    "vrcforge_observe_world_batch",
    "vrcforge_set_play_mode", "vrcforge_gesture_manager_enter_play_mode",
    "vrcforge_gesture_manager_set_parameter", "vrcforge_start_runtime_observation",
}
_UNITY_SERIALIZED_SUFFIXES = frozenset({".unity", ".prefab", ".asset", ".mat", ".controller", ".overridecontroller", ".anim", ".playable", ".mask"})
# Scene-save checkpoint preparation is authoritative revalidation only. The
# actual handler retains the mutation fence; fencing this preflight would
# expire a prior scan before a verified no-change receipt can preserve it.
_READ_ONLY_CHECKPOINT_PREPARE_TARGETS = frozenset({"vrcforge_scene_save"})


def _checkpoint_archive_files_for_write(target_tool: str, arguments: Mapping[str, Any]) -> list[str]:
    """Return exact existing Unity assets needed by bounded batch writes."""
    nested = arguments.get("arguments")
    if not isinstance(nested, Mapping):
        nested = arguments.get("params")
    if not isinstance(nested, Mapping):
        nested = arguments
    paths: set[str] = set()
    if target_tool == "vrcforge_write_animation_curve":
        rows = nested.get("clips")
        if not isinstance(rows, list) or not rows:
            return []
        for row in rows:
            if not isinstance(row, Mapping) or not isinstance(row.get("clipPath"), str):
                return []
            paths.add(row["clipPath"])
    elif target_tool == "vrcforge_manage_fx_animator":
        edits = nested.get("edits")
        if "edits" not in nested:
            action = nested.get("action")
            if not isinstance(action, str) or not action.strip():
                return []
            edits = [nested]
        controller = nested.get("controllerPath")
        if not isinstance(edits, list) or not edits or not isinstance(controller, str):
            return []
        paths.add(controller)
        for row in edits:
            if not isinstance(row, Mapping):
                return []
            motion = row.get("motionClipPath")
            if motion is not None and not isinstance(motion, str):
                return []
            if isinstance(motion, str) and motion:
                paths.add(motion)
    elif target_tool in {"vrcforge_set_material_shader", "vrcforge_set_material_texture"}:
        rows = nested.get("assignments")
        if rows is not None:
            if not isinstance(rows, list) or not rows:
                return []
            for row in rows:
                if not isinstance(row, Mapping) or not isinstance(row.get("materialAssetPath"), str):
                    return []
                paths.add(row["materialAssetPath"])
        else:
            material_path = nested.get("materialAssetPath")
            if not isinstance(material_path, str) or not material_path:
                # Renderer selectors do not identify the material asset safely.
                return []
            paths.add(material_path)
    elif target_tool == "vrcforge_flatten_material_variant":
        asset_path = nested.get("assetPath")
        if not isinstance(asset_path, str) or not asset_path:
            return []
        paths.add(asset_path)
    elif target_tool == "vrcforge_set_texture_import_settings":
        texture_path = nested.get("textureAssetPath")
        if not isinstance(texture_path, str) or not texture_path:
            return []
        paths.add(texture_path)
    if not paths:
        return []
    valid = [path for path in paths if checkpoint_file_path(path)]
    return sorted(valid) if len(valid) == len(paths) else []


def feedback_write_target(task, tool, arguments):
    """Only reuse a correction on the same requested and prepared resources."""
    if not corrective_feedback(task) or not AssignmentReview.active_scope(task):
        return ()
    request = task.get("requestedArguments") or {}
    if tool == "vrcforge_write_animation_curve":
        from backend.unity.animation import curve_edit_target
        target = curve_edit_target(request)
        clips = arguments.get("previewClips") or ()
        if not target or not clips or not all(row.get("exists") for row in clips):
            return ()
        identities = tuple(sorted((row["clipPath"], row["assetGuid"]) for row in clips))
        execution = json.dumps(arguments.get("executionTarget"), sort_keys=True)
        return (tool, execution, identities, target) if target == curve_edit_target(arguments) else ()
    target = action_target(request)
    if (not target.keys() - {"projectRoot", "projectPath"} or target != action_target(arguments)
            or any(isinstance(v, (dict, list)) for v in (*request.values(), *arguments.values()))):
        return ()
    # Path alone cannot distinguish FX states, components or property selectors.
    return (tool, json.dumps((request, arguments), sort_keys=True))


def _assigned_asset_edit(task, arguments):
    """A custom answer cannot grant a new operation or extend the task to another asset."""
    current = task.get("currentWriteRequest") or {}
    if (current.get("revisionOf") or current.get("requestedRevision")
            or (current.get("answerAction") or current.get("selectedOptionId")) != "custom" or current.get("questionKind") != "decision"
            or current.get("answerTaskId") != task.get("taskId") or not AssignmentReview.active_scope(task)
            or not current["inputId"].startswith("question-answer:")):
        return False
    requested = task.get("requestedArguments") or {}
    target = action_target(requested)
    project = Path(task["projectRoot"])
    if (extract_project_root(arguments) != project or target != action_target(arguments)
            or any(isinstance(value, (dict, list)) for value in requested.values())):
        return False
    assets = {value for _, value in iter_param_leaf_values(arguments) if checkpoint_file_path(value)}
    if not assets or not assets.issubset(target.values()):
        return False
    observed = operated = False
    outputs = set()
    for action in task.get("priorActions", ()):
        prior = action.get("target") or {}
        if action.get("status") != "completed" or Path(prior.get("projectRoot") or prior.get("projectPath") or "") != project:
            continue
        observed |= prior == target
        outcome = action.get("outcome") or {}
        if action.get("kind") != "write" or outcome.get("status") != "done":
            continue
        if (action.get("tool") == task["tool"] and len(prior) > 1
                and all(target.get(key) == value for key, value in prior.items())):
            operated = True
        if ensure_dict(outcome.get("verification")).get("state") == "passed":
            outputs.update(value for value in action_target(outcome.get("references")).values() if checkpoint_file_path(value))
    return observed and operated and assets <= outputs


def _existing_checkpoint_archive_files(project_root: Path, target_tool: str, arguments: Mapping[str, Any]) -> list[str]:
    paths = _checkpoint_archive_files_for_write(target_tool, arguments)
    return paths if all(
        checkpoint_file_members(project_root, path)
        for path in paths
    ) else []


def validate_modular_patch_set(value: Any) -> dict[str, Any]:
    """Validate a bounded multi-file patch set before any handler is called."""
    if not isinstance(value, Mapping):
        raise AgentGatewayError("patchSet must be an object.", status_code=400)
    operation_id = str(value.get("operationId") or "").strip()
    files = value.get("files")
    if not operation_id or len(operation_id) > 160 or not isinstance(files, list) or not files:
        raise AgentGatewayError("patchSet requires one operationId and a non-empty files array.", status_code=400)
    registry: dict[str, dict[str, Any]] = {}
    normalized: list[dict[str, Any]] = []
    for item in files:
        if not isinstance(item, Mapping):
            raise AgentGatewayError("Each patchSet file must be an object.", status_code=400)
        root = str(item.get("root") or "").strip()
        relative = str(item.get("relativePath") or "").strip().replace("\\", "/")
        owner = str(item.get("owner") or "").strip()
        responsibility = str(item.get("responsibility") or "").strip()
        if not root or not relative or not owner or not responsibility:
            raise AgentGatewayError("Each patchSet file requires root, relativePath, owner, and responsibility.", status_code=400)
        rel_path = Path(relative)
        if rel_path.is_absolute() or relative.startswith(("/", "\\")) or any(part in {"", ".", ".."} for part in rel_path.parts):
            raise AgentGatewayError("patchSet relativePath must remain bounded under root.", status_code=400)
        suffix = rel_path.suffix.casefold()
        if suffix in _UNITY_SERIALIZED_SUFFIXES:
            raise AgentGatewayError("Generic patchSet writes cannot modify Unity YAML or serialized assets; use a Unity Core Tool.", status_code=403)
        if len(root) > 1024 or len(relative) > 512:
            raise AgentGatewayError("patchSet root or relativePath exceeds the bounded limit.", status_code=400)
        try:
            canonical = normalize_filesystem_path(str((Path(root).resolve(strict=False) / rel_path).resolve(strict=False))).casefold()
        except (OSError, RuntimeError, ValueError) as exc:
            raise AgentGatewayError("patchSet path could not be canonicalized.", status_code=400) from exc
        if canonical in registry:
            raise AgentGatewayError("patchSet contains duplicate canonical paths.", status_code=409, cause_code="duplicateRegistry")
        has_digest = bool(str(item.get("expectedBeforeDigest") or "").strip())
        must_not_exist = item.get("mustNotExist") is True
        if has_digest == must_not_exist:
            raise AgentGatewayError("Each patchSet file requires exactly one expectedBeforeDigest or mustNotExist=true.", status_code=400)
        entry = {"root": root, "relativePath": relative, "owner": owner, "responsibility": responsibility}
        if has_digest:
            entry["expectedBeforeDigest"] = str(item["expectedBeforeDigest"]).strip()
        else:
            entry["mustNotExist"] = True
        registry[canonical] = entry
        normalized.append(entry)
    return {"schema": PATCH_SET_SCHEMA, "operationId": operation_id, "files": normalized, "duplicateRegistry": registry}


def _unresolved_write_guidance(
    failure: Mapping[str, Any], recovery: Mapping[str, Any],
) -> dict[str, Any]:
    if (
        failure.get("commitState") != "partial"
        and not (failure.get("errorCode") == "unity_write_operation_unresolved"
                 and failure.get("commitState") == "unknown")
    ):
        return {}
    recovery_id = recovery.get("id")
    return {
        "recoveryAction": "query_receipt" if recovery_id else "read_live_target",
        "safeToRetry": False,
        "nextAction": (
            "Inspect the recorded interrupted write and its checkpoint, then read back the exact target. "
            "Do not submit the write again."
            if recovery_id else
            "The write receipt is unavailable. Inspect the exact target read-only and do not submit the write again."
        ),
        **({"recoveryToolCall": {
            "name": "vrcforge_preview_interrupted_apply_recovery",
            "arguments": {"recoveryId": recovery_id},
        }} if recovery_id else {}),
    }


def _write_result_error(result: Mapping[str, Any], fallback: str, layer: str) -> AgentGatewayError:
    error = result.get("error")
    detail = error if isinstance(error, Mapping) else {}
    message = (detail.get("message") or detail.get("summary") or (error if isinstance(error, str) else "")
               or result.get("summary") or result.get("message") or result.get("reason") or fallback)
    code = result.get("errorCode") or detail.get("code") or result.get("code") or "agent_gateway_rejected"
    return AgentGatewayError(str(message), cause_code=str(code), failure_layer=layer)


def _approval_preview(arguments, preview, facts):
    if not facts or isinstance(preview, PreparedWritePreview):
        return preview
    if preview is None:
        preview = summarize_params(arguments)
    return {**(preview if isinstance(preview, Mapping) else {"requestedPreview": preview}), "engramFacts": facts}


def _domain_write_receipt(value: Any) -> Mapping[str, Any] | Any:
    """Find the bounded Unity domain receipt inside transport wrappers."""

    if not isinstance(value, Mapping):
        return value
    pending: list[tuple[Mapping[str, Any], int, tuple[Mapping[str, Any], ...]]] = [(value, 0, ())]
    seen: set[int] = set()

    def _failed_view(view: Mapping[str, Any]) -> bool:
        status = str(view.get("status") or "").strip().casefold().replace("-", "_")
        return (
            view.get("ok") is False
            or view.get("success") is False
            or view.get("isError") is True
            or status in {"error", "failed", "failure", "timed_out", "timeout", "unavailable"}
            or (type(view.get("exitCode")) is int and view["exitCode"] != 0)
        )

    def _reject_domain_receipt(current: Mapping[str, Any], reason: str) -> dict[str, Any]:
        receipt = dict(current)
        receipt["ok"] = False
        receipt["verified"] = False
        receipt["status"] = "failed"
        if not str(receipt.get("error") or "").strip():
            receipt["error"] = reason
        changed = receipt.get("changed")
        if type(changed) is bool:
            receipt.setdefault("mutationStarted", changed)
            receipt.setdefault("mutationApplied", changed)
            receipt.setdefault("committed", False)
            receipt.setdefault("commitState", "committed" if receipt["committed"] is True else "unknown" if changed else "not_started")
        return receipt

    while pending:
        current, depth, ancestors = pending.pop(0)
        marker = id(current)
        if marker in seen:
            continue
        seen.add(marker)
        verified_changes = current.get("verifiedChanges")
        applied_adjustments = current.get("appliedAdjustments")
        transport_result = current.get("result")
        transport_payload = transport_result.get("payload") if isinstance(transport_result, Mapping) else None
        core_structured = transport_payload.get("structuredContent") if isinstance(transport_payload, Mapping) else None
        core_data = core_structured.get("data") if isinstance(core_structured, Mapping) else None
        core_applied = core_data.get("applied") if isinstance(core_data, Mapping) else None

        def _target(item: Mapping[str, Any]) -> tuple[Any, Any]:
            return (item.get("rendererPath"), item.get("blendshapeName"))

        adjustment_targets = [_target(item) for item in applied_adjustments] if isinstance(applied_adjustments, list) and all(isinstance(item, Mapping) for item in applied_adjustments) else []
        core_targets = [_target(item) for item in core_applied] if isinstance(core_applied, list) and all(isinstance(item, Mapping) for item in core_applied) else []
        verified_targets = [_target(item) for item in verified_changes] if isinstance(verified_changes, list) and all(isinstance(item, Mapping) for item in verified_changes) else []

        def _weights_match(a: Any, c: Any, v: Any) -> bool:
            try:
                tolerance = float(v.get("verificationTolerance", 0.25))
                return (
                    math.isfinite(tolerance) and tolerance >= 0
                    and math.isfinite(float(c.get("currentWeight")))
                    and math.isfinite(float(v.get("actualWeight")))
                    and math.isfinite(float(c.get("targetWeight")))
                    and math.isfinite(float(a.get("targetWeight")))
                    and abs(float(c["currentWeight"]) - float(v["actualWeight"])) <= tolerance
                    and abs(float(c["targetWeight"]) - float(a["targetWeight"])) <= tolerance
                    and abs(float(v["actualWeight"]) - float(a["targetWeight"])) <= tolerance
                )
            except (TypeError, ValueError):
                return False

        if (
            current.get("ok") is True
            and current.get("executionMode") == "live-unity"
            and isinstance(transport_result, Mapping)
            and transport_result.get("exitCode") == 0
            and isinstance(transport_payload, Mapping)
            and transport_payload.get("isError") is False
            and isinstance(core_structured, Mapping)
            and core_structured.get("success") is True
            and isinstance(applied_adjustments, list)
            and bool(applied_adjustments)
            and isinstance(verified_changes, list)
            and verified_changes
            and all(isinstance(part, str) and part.strip() for target in adjustment_targets for part in target)
            and len(set(adjustment_targets)) == len(adjustment_targets)
            and adjustment_targets == core_targets == verified_targets
            and isinstance(core_data, Mapping)
            and core_data.get("appliedCount") == len(applied_adjustments)
            and core_data.get("saved") is True
            and core_data.get("pending") is False
            and all(
                isinstance(item, Mapping) and item.get("verified") is True
                for item in verified_changes
            )
            and all(
                isinstance(item, Mapping)
                and isinstance(item.get("rendererPath"), str) and bool(item.get("rendererPath").strip())
                and isinstance(item.get("blendshapeName"), str) and bool(item.get("blendshapeName").strip())
                and item.get("targetWeight") == next(
                    a.get("targetWeight") for a in applied_adjustments
                    if _target(a) == _target(item)
                )
                for item in core_applied
            )
            and all(
                isinstance(a, Mapping) and isinstance(c, Mapping) and isinstance(v, Mapping)
                and _weights_match(a, c, v)
                for a, c, v in zip(applied_adjustments, core_applied, verified_changes)
            )
        ):
            # Blendshape Core receipts are nested in the external MCP transport
            # wrapper. Promote only the narrow, explicit per-target verification
            # shape; generic ok=true remains insufficient.
            receipt = dict(current)
            receipt.setdefault("schema", "vrcforge.blendshape.write.receipt.v1")
            receipt["verified"] = True
            receipt["mutationStarted"] = True
            receipt["mutationApplied"] = True
            receipt["committed"] = True
            receipt["commitState"] = "committed"
            receipt["readback"] = {"verifiedChanges": [dict(item) for item in verified_changes]}
            return receipt
        in_memory_verified = (
            current.get("sceneSaved") is False
            and current.get("inMemoryReadback") is True
            and current.get("readbackVerified") is True
        )
        if (
            current.get("preview") is not True
            and (
                (current.get("sceneSaved") is True and current.get("persistedReadback") is True)
                or in_memory_verified
            )
            and not any(_failed_view(view) for view in (*ancestors, current))
        ):
            # Scene writers already updated and read back their target.
            # Reuse those facts; no additional Core call or evidence check.
            current = dict(current)
            current.setdefault(
                "schema",
                "vrcforge.in_memory_scene_write.v1" if in_memory_verified else "vrcforge.persisted_scene_write.v1",
            )
            changed = current.get("changed")
            current.setdefault("mutationStarted", changed if isinstance(changed, bool) else True)
            current.setdefault("mutationApplied", current["mutationStarted"])
            current.setdefault("committed", True)
            current.setdefault("commitState", "no_change" if changed is False else "committed")
            if in_memory_verified:
                current.setdefault("persistenceState", "in_memory")
                current.setdefault("sceneSaveNotice", "改动在内存里，场景还没保存")
        if (
            isinstance(current.get("schema"), str)
            and str(current.get("schema") or "").startswith("vrcforge.")
            and any(
                key in current
                for key in (
                    "commitState",
                    "mutationStarted",
                    "mutationApplied",
                    "applied",
                    "committed",
                    "readback",
                    "persistedReadback",
                    "inMemoryReadback",
                )
            )
        ):
            if current.get("verified") is True and any(_failed_view(ancestor) for ancestor in ancestors):
                return _reject_domain_receipt(current, "A transport or Core wrapper reported failure around the domain write receipt.")
            receipt = dict(current)
            # Single Shader assignments report the persisted observation as after.
            # Batch assignments already carry their own per-material readbacks.
            if (
                current["schema"] == MATERIAL_SHADER_ASSIGNMENT_SCHEMA and "assignments" not in current
                and current.get("preview") is False and current.get("verified") is True
                and current.get("saved") is True and current.get("committed") is True
                and current.get("commitState") == "committed"
                and isinstance(current.get("after"), Mapping) and current["after"]
            ):
                receipt.setdefault("readback", current["after"])
            if not isinstance(receipt.get("mutationApplied"), bool) and isinstance(
                receipt.get("applied"), bool
            ):
                receipt["mutationApplied"] = receipt["applied"]
            if (
                not isinstance(receipt.get("mutationApplied"), bool)
                and receipt.get("mutationStarted") is True
                and receipt.get("committed") is True
            ):
                receipt["mutationApplied"] = True
            if not str(receipt.get("commitState") or "").strip():
                if receipt.get("committed") is True:
                    receipt["commitState"] = "committed"
                elif receipt.get("committed") is False and receipt.get("mutationStarted") is False:
                    receipt["commitState"] = "not_started"
            receipt_in_memory = (
                receipt.get("sceneSaved") is False
                and receipt.get("inMemoryReadback") is True
                and receipt.get("readbackVerified") is True
            )
            if receipt.get("persistedReadback") is True or receipt_in_memory:
                receipt["verified"] = True
                if receipt_in_memory:
                    receipt.setdefault("persistenceState", "in_memory")
                    receipt.setdefault("sceneSaveNotice", "改动在内存里，场景还没保存")
                if not isinstance(receipt.get("readback"), Mapping):
                    receipt["readback"] = {
                        "persisted": receipt.get("persistedReadback") is True,
                        "inMemory": receipt_in_memory,
                        **{
                            key: receipt[key]
                            for key in (
                                "scenePath",
                                "sceneGuid",
                                "sceneHandle",
                                "sceneFileDigest",
                                "rendererComponentId",
                                "slotIndex",
                                "newMaterialAssetPath",
                            )
                            if key in receipt
                        },
                    }
            return receipt
        has_domain_write_facts = (
            isinstance(current.get("schema"), str)
            and current["schema"].startswith("vrcforge.")
            and any(key in current for key in ("verified", "changed", "saved"))
        )
        if has_domain_write_facts:
            if any(_failed_view(ancestor) for ancestor in ancestors):
                return _reject_domain_receipt(
                    current,
                    "A transport or Core wrapper reported failure around the domain write receipt.",
                )
            if _failed_view(current):
                # Preserve explicit failure details and mutation facts without
                # allowing a contradictory nested verified=true to win.
                return _reject_domain_receipt(
                    current,
                    str(current.get("error") or current.get("message") or "Core reported a failed domain write."),
                )
            if (
                type(current.get("ok")) is not bool
                or type(current.get("verified")) is not bool
                or type(current.get("changed")) is not bool
                or type(current.get("saved")) is not bool
                or type(current.get("preview")) is not bool
            ):
                return _reject_domain_receipt(
                    current,
                    "The Core domain write receipt is incomplete; expected boolean ok, verified, changed, saved, and preview fields.",
                )
            if current.get("ok") is not True:
                return _reject_domain_receipt(current, "Core did not report the domain write as successful.")
            if current.get("verified") is not True:
                return _reject_domain_receipt(current, "Core did not verify the domain write result.")
            if current.get("preview") is not False:
                return _reject_domain_receipt(current, "Core returned a preview instead of applying the approved write.")
            changed = current["changed"]
            domain_in_memory = (
                current.get("sceneSaved") is False
                and current.get("inMemoryReadback") is True
                and current.get("readbackVerified") is True
            )
            if changed and current["saved"] is not True and not domain_in_memory:
                return _reject_domain_receipt(
                    current,
                    "Core reported changed data without saving or verifying in-memory readback; the write is not committed.",
                )
            receipt = dict(current)
            receipt["mutationStarted"] = changed
            receipt["mutationApplied"] = changed
            receipt["committed"] = True
            receipt["commitState"] = "committed" if changed else "no_change"
            receipt["commitStateKnown"] = True
            if domain_in_memory:
                receipt.setdefault("persistenceState", "in_memory")
                receipt.setdefault("sceneSaveNotice", "改动在内存里，场景还没保存")
            return receipt
        if depth >= 5:
            continue
        for key in ("structuredContent", "result", "payload", "data", "toolResult"):
            nested = current.get(key)
            if isinstance(nested, Mapping):
                pending.append((nested, depth + 1, (*ancestors, current)))
    return value


def _gesture_manager_entry_is_pending(tool_name: str, outcome: Mapping[str, Any]) -> bool:
    """Recognize Core's asynchronous GM entry receipt before transport status mapping."""
    return is_gesture_manager_entry_pending(tool_name, outcome)


PENDING_APPROVAL_SNAPSHOT_SCHEMA = "vrcforge.pending-approvals.v1"


def _checkpoint_scene_name(root: Path, approval: Mapping[str, Any], arguments: Mapping[str, Any]) -> str:
    avatar = ensure_dict(ensure_dict(arguments.get("executionTarget")).get("avatar"))
    avatar_path = str(arguments.get("avatarPath") or arguments.get("avatar_path") or "").strip("/")
    model = str(avatar.get("name") or avatar_path.rsplit("/", 1)[-1] or root.name)
    task = str(ensure_dict(approval.get("taskContext")).get("objective")
               or str(approval.get("targetTool") or "").removeprefix("vrcforge_"))
    # Bound UTF-16 units to fit the Core's single filename segment contract.
    def segment(value: str, limit: int, fallback: str) -> str:
        value = re.sub(r"[^\w-]+", "_", value).strip("_-")
        return value.encode("utf-16-le")[:limit * 2].decode("utf-16-le", errors="ignore") or fallback

    model_part = segment(model, 40, "Avatar")
    task_part = segment(task, 48, "Setup")
    return f"{model_part}_{task_part}"


def _write_failure_facts(
    failure_result: Any,
    *,
    failure_layer: str,
    verification_baseline: Mapping[str, Any],
    checkpoint: Mapping[str, Any],
    recovery: Mapping[str, Any],
    no_write_conflict: bool,
    exception: BaseException | None = None,
    core_call_audits: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compatibility projection from the one external error constructor."""

    result = dict(failure_result) if isinstance(failure_result, Mapping) else {}
    checkpoint_failed = checkpoint.get("ok") is False
    confirmed_prewrite_no_mutation = bool(
        result.get("mutationStarted") is False
        and result.get("committed") is False
        and result.get("commitState") == "not_started"
        and result.get("safeToRetry") is True
        and ("saved" not in result or result.get("saved") is False)
    )
    clean_pre_write_failure = bool(
        checkpoint_failed
        or no_write_conflict
        or confirmed_prewrite_no_mutation
        or (not checkpoint and failure_layer == "completion_verification_baseline")
    )
    after_console = result.get("consoleVerification")
    after_console = (
        redact_sensitive(dict(after_console)) if isinstance(after_console, Mapping) else {}
    )
    constructor_args: dict[str, Any] = {
        "failure_layer": str(failure_layer or "approved_write")[:80],
        "operation_kind": "write",
        "raw_result": result,
        "checkpoint_id": str(checkpoint.get("id") or "")[:180],
        "recovery_id": str(recovery.get("id") or "")[:180],
        "console_before": redact_sensitive(dict(verification_baseline)),
        "console_after": after_console,
        "exception": exception,
    }
    if clean_pre_write_failure:
        constructor_args.update(
            {
                "tool_routing_started": False,
                "mutation_started": False,
                "committed": False,
                "commit_state": "not_started",
                "checkpoint_recovery_required": False,
                "temporary_cleanup_required": False,
            }
        )
    elif (result.get("action") == "add_wardrobe_outfit" and result.get("preview") is False
          and result.get("menuToggleAdded") is True):
        # Older outfit receipts identify the applied menu change without a common mutation flag.
        constructor_args["mutation_started"] = True
    if confirmed_prewrite_no_mutation:
        # The handler supplied a complete, explicit retry-safe no-write tuple.
        # Keep that decision ahead of the generic wrapper exception's
        # retryable=False default in the canonical error projection.
        constructor_args["retryable"] = True
    error_object = build_external_tool_error(**constructor_args)
    if (
        core_call_audits
        and error_object.get("toolRoutingStarted") is False
        and error_object.get("mutationStarted") is False
        and error_object.get("committed") is False
        and (
            error_object.get("commitState") == "not_started"
            or error_object.get("status") in {"not_executed", "denied"}
        )
    ):
        # A rejected call proves nothing about earlier calls in this handler.
        # Preserve its cause, but report the enclosing operation conservatively.
        rejected_call = error_object
        error_object = build_external_tool_error(
            **{**constructor_args, "exception": None,
               "raw_result": {"status": "unknown", "executionInterrupted": True},
               "error": rejected_call["error"], "error_code": rejected_call["errorCode"],
               "tool_routing_started": True, "mutation_started": None, "committed": None,
               "commit_state": "unknown", "retryable": False,
               "checkpoint_recovery_required": bool(recovery)},
        )
        for key in ("failureCause", "rootCause", "causeChain", "exception"):
            if key in rejected_call:
                error_object[key] = rejected_call[key]
        error_object["recovery"] = {
            "required": bool(recovery),
            "reason": "Earlier Core calls prevent confirming that the operation made no changes.",
        }
    elif error_object.get("checkpointRecoveryRequired") is None:
        # A pre-created recovery record is only the fallback for unknown facts;
        # it must not overwrite an exception's explicit no-mutation evidence.
        error_object["checkpointRecoveryRequired"] = bool(recovery)
    failure = external_write_failure_view(error_object)
    if isinstance(result.get("writeOwner"), dict):
        failure["writeOwner"] = result["writeOwner"]
    return failure


def _extract_live_job_id(*mappings: Any) -> str:
    for item in mappings:
        if not isinstance(item, Mapping):
            continue
        for src in (
            item,
            item.get("result") if isinstance(item.get("result"), Mapping) else None,
            item.get("unityJobState") if isinstance(item.get("unityJobState"), Mapping) else None,
            item.get("outcome") if isinstance(item.get("outcome"), Mapping) else None,
            item.get("rawResult") if isinstance(item.get("rawResult"), Mapping) else None,
        ):
            if not isinstance(src, Mapping):
                continue
            raw_id = src.get("jobId") or src.get("job_id")
            if isinstance(raw_id, str) and raw_id.strip():
                return raw_id.strip()[:128]
    return ""


def _failure_has_active_job(failure_result: Any, write_failure: Mapping[str, Any]) -> str:
    job_id = _extract_live_job_id(failure_result, write_failure)
    if not job_id:
        return ""
    if write_failure.get("mutationStarted") is False:
        return ""
    if isinstance(failure_result, Mapping):
        status = str(failure_result.get("status") or "").strip().casefold()
        if status in {"cancelled", "rejected", "not_executed", "rolled_back"}:
            return ""
        job_state = failure_result.get("unityJobState")
        if isinstance(job_state, Mapping) and job_state.get("startedForThisJob") is False:
            return ""
    return job_id


def _temporary_cleanup_only_failure(facts: Mapping[str, Any]) -> bool:
    return bool(
        facts.get("committed") is True
        and (
            facts.get("status") in {"done", "pending", "partial"}
            or facts.get("commitState") == "complete"
        )
        and facts.get("checkpointRecoveryRequired") is False
        and facts.get("temporaryCleanupRequired") is True
    )


@dataclass(frozen=True, slots=True)
class ApprovalGoalPorts:
    """Goal resolution capabilities used by approval transactions."""

    deny_approval: Callable[..., dict[str, Any] | None]
    attach_terminal_resolution: Callable[[dict[str, Any], Mapping[str, Any]], dict[str, Any]]
    delivery_for_approval: Callable[[str], dict[str, Any] | None]
    reconcile_missing_approvals: Callable[[set[str]], list[dict[str, Any]]]


@dataclass(frozen=True, slots=True)
class ApprovalCheckpointRecoveryPorts:
    """Checkpoint capabilities consumed by approved-write transactions."""

    active_apply_recoveries: Callable[[], list[dict[str, Any]]]
    append_apply_recovery_entry: Callable[..., dict[str, Any] | None]
    append_checkpoint: Callable[[dict[str, Any]], None]
    build_checkpoint_rollback_coverage_audit: Callable[..., dict[str, Any]]
    classify_apply_recovery_incident: Callable[[str, str], str]
    settle_archive_checkpoint: Callable[[dict[str, Any]], dict[str, Any]]
    release_checkpoint: Callable[[str], None]
    create_archive_checkpoint: Callable[[Path, dict[str, Any]], dict[str, Any]]
    create_local_state_checkpoint: Callable[[dict[str, Any]], dict[str, Any]]
    create_project_chat_checkpoint: Callable[[Path, dict[str, Any]], dict[str, Any]]
    create_scene_precision_checkpoint: Callable[[Path, dict[str, Any]], dict[str, Any]]
    create_shell_operation_checkpoint: Callable[[Path, dict[str, Any]], dict[str, Any]]
    bind_shell_operation_checkpoint: Callable[[dict[str, Any], str], dict[str, Any]]
    settle_shell_operation_checkpoint: Callable[..., dict[str, Any]]
    stop_shell_operation_for_restore: Callable[[dict[str, Any]], dict[str, Any] | None]
    resolve_checkpoint_project_root: Callable[[dict[str, Any]], Path | None]
    prune_checkpoint_archives: Callable[..., dict[str, Any]]
    project_chat_checkpoint_lock: Callable[[], AbstractContextManager[object]]
    project_storage_scope: Callable[[str | Path | None], AbstractContextManager[object]]


@dataclass(frozen=True, slots=True)
class ApprovalSkillsPort:
    write_lock: AbstractContextManager[object]


@dataclass(frozen=True, slots=True)
class ApprovalTransactionState:
    shared_state_lock: AbstractContextManager[object]
    approvals: dict[str, dict[str, Any]]
    write_handlers: dict[str, AgentWriteHandler]
    in_flight_apply_writes: dict[str, dict[str, Any]]
    background_project_read_leases: set[str]
    checkpoint_storage_lock: AbstractContextManager[object]
    skill_package_write_lock: AbstractContextManager[object]
    skill_package_write_lock_bound: bool


@dataclass(frozen=True, slots=True)
class ApprovalTransactionPorts:
    """Exact state, callbacks, and peer capabilities required by approval flow."""

    state: ApprovalTransactionState
    checkpoint: ApprovalCheckpointRecoveryPorts
    audit_log_path: Callable[[], Path]
    skills: ApprovalSkillsPort
    shell_manual_approval_reason: Callable[[dict[str, Any]], str]
    shell_execute_payload: Callable[..., dict[str, Any]]
    normalize_project_category_allow_rules: Callable[[Any], list[dict[str, Any]]]
    signal_background_activity: Callable[[str], None]
    tool_params_audit: Callable[[str, dict[str, Any]], dict[str, Any]]
    validated_memory_evidence_for_applied_write: Callable[..., dict[str, Any] | None]
    with_user_constraints: Callable[..., Any]
    write_handler_visible: Callable[..., bool]
    append_audit: Callable[[dict[str, Any]], None]
    authenticate: Callable[..., AgentGatewayConfig]
    call_tool: Callable[..., dict[str, Any]]
    ensure_config: Callable[[], AgentGatewayConfig]
    read_user_constraints: Callable[[], UserConstraintsSnapshot]
    roslyn_available: Callable[[AgentGatewayConfig | None], bool]
    save_config: Callable[[AgentGatewayConfig], None]
    invalidate_scan_results: Callable[[str, str], Any] = _noop_scan_invalidation
    complete_scan_mutation: Callable[[str, str, Any, Any], None] = _noop_scan_completion
    freeze_native_history: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None
    native_result_observation: Callable[[dict[str, Any]], dict[str, Any]] | None = None
    transaction_step_allowed: Callable[[str, str], bool] | None = None
    session_checkpoint_choice: Callable[[str], dict[str, Any] | None] | None = None
    resource_context_for_approval: Callable[[Mapping[str, Any]], AbstractContextManager[object]] = lambda _approval: nullcontext()
    runtime_cancel_requested: Callable[..., bool] | None = None
    runtime_scene_save_deferred: Callable[[str, str], bool] = lambda _session, _project: False
    runtime_turn_context: Callable[[], dict[str, str]] = dict
    runtime_steer_pending: Callable[..., bool] = lambda **_scope: False
    owns_native_turn: Callable[[str, str, str], bool] | None = None
    mcp_tools: McpAgentTools | None = None


    # Read-only and recovery inspection hooks follow here; no global write block helper.


def _unify_write_payload(
    payload: dict[str, Any],
    outcome: Mapping[str, Any],
    *,
    pending_execution: Mapping[str, Any] | None = None,
    dispatch_invoked: bool = False,
    job_pending: bool = False,
    observation_pending: bool = False,
) -> dict[str, Any]:
    """Enforce the unified 9-write status envelope and strip deleted pass/fail keys."""
    outcome_status = str(outcome.get("status") or "").strip().casefold()
    if dispatch_invoked or job_pending or observation_pending:
        status = "pending"
    elif outcome_status in {"awaiting_approval", "needs_user_action"}:
        status = "awaiting_approval"
    elif outcome_status in WRITE_STATUS_SET:
        status = outcome_status
    else:
        status = "unknown"
    payload["status"] = status
    for key in (
        "persistenceState",
        "readback",
        "readbackEvidence",
        "consoleErrors",
        "changed",
        "affectedFiles",
        "reason",
        "approvalId",
        "what",
        "why",
        "next",
        "nextAction",
    ):
        if key in outcome and key not in payload:
            payload[key] = copy.deepcopy(outcome[key])
    if status == "awaiting_approval" and not payload.get("reason"):
        payload["reason"] = str(outcome.get("summary") or "User approval or verification is required.")
    if observation_pending:
        payload["persistenceState"] = "pending"
    elif pending_execution is not None and "persistenceState" in outcome:
        payload["persistenceState"] = outcome["persistenceState"]
    strip_deleted_status_fields(payload)
    if isinstance(payload.get("outcome"), dict):
        strip_deleted_status_fields(payload["outcome"])
    if isinstance(payload.get("errorDetails"), dict):
        strip_deleted_status_fields(payload["errorDetails"])
    if isinstance(payload.get("writeFailure"), dict):
        strip_deleted_status_fields(payload["writeFailure"])
    if status == "rollback_failed":
        ordered: dict[str, Any] = {"status": "rollback_failed"}
        if "affectedFiles" in payload:
            ordered["affectedFiles"] = payload["affectedFiles"]
        ordered.update(payload)
        return ordered
    return payload


def _reconcile_failure_outcome(
    failure_result: Any,
    write_failure: Mapping[str, Any],
    *,
    fallback_summary: str,
) -> dict[str, Any]:
    """Derive a normalized 9-write outcome dictionary for failed write execution."""
    completion_outcome = ensure_dict(
        redact_sensitive(
            normalize_agent_tool_result(
                failure_result,
                fallback_summary=fallback_summary,
                write=True,
            )
        )
    )
    wf_status = str(write_failure.get("status") or "").strip().casefold()
    if wf_status not in WRITE_STATUS_SET:
        wf_status = "unknown"
    outcome_status = str(completion_outcome.get("status") or "").strip().casefold()
    if outcome_status == "rollback_failed" or wf_status == "rollback_failed":
        final_status = "rollback_failed"
    elif wf_status in {"rolled_back", "denied", "not_executed", "awaiting_approval", "partial"}:
        final_status = wf_status
    elif wf_status == "unknown":
        final_status = (
            outcome_status
            if outcome_status in {"partial", "rolled_back", "denied", "awaiting_approval"}
            else "unknown"
        )
    elif outcome_status in {"partial", "rolled_back", "denied", "not_executed", "awaiting_approval"}:
        final_status = outcome_status
    else:
        final_status = wf_status
    completion_outcome["status"] = final_status
    if final_status in {"not_executed", "denied"} and _confirmed_no_write_failure(write_failure):
        for key in ("mutationStarted", "committed", "checkpointRecoveryRequired", "temporaryCleanupRequired",
                    "persistenceState", "safeToRetry"):
            if key in write_failure:
                completion_outcome[key] = write_failure[key]
    if (final_status == "partial" and isinstance(failure_result, Mapping)
            and failure_result.get("status") == "cancelled" and failure_result.get("finalPlayMode") is False
            and failure_result.get("jobId")):
        # The job stopped and Edit mode was observed. Neither fact verifies persistence.
        completion_outcome["readback"] = {k: failure_result[k] for k in (
            "finalPlayMode", "finalScenePath", "finalSceneDirty", "capturedCount"
        ) if k in failure_result}
    if not completion_outcome.get("summary"):
        completion_outcome["summary"] = fallback_summary
    for key in ("what", "why", "next"):
        if not completion_outcome.get(key) and write_failure.get(key):
            completion_outcome[key] = write_failure[key]
    if isinstance(write_failure.get("writeOwner"), dict):
        completion_outcome["writeOwner"] = write_failure["writeOwner"]
    if final_status in {"not_executed", "denied", "awaiting_approval"} and not completion_outcome.get("reason"):
        completion_outcome["reason"] = str(
            write_failure.get("reason") or write_failure.get("errorCode") or final_status
        )
    if (
        final_status == "rollback_failed"
        and "affectedFiles" not in completion_outcome
        and isinstance(write_failure.get("affectedFiles"), list)
    ):
        completion_outcome["affectedFiles"] = copy.deepcopy(write_failure["affectedFiles"])
    strip_deleted_status_fields(completion_outcome)
    return completion_outcome


class AgentApprovalTransactionService:
    """Own supervised write requests, approvals, apply, and recovery handoff.

    The gateway supplies its existing registries, state, locks, and narrow peer
    capabilities through typed ports. This owner keeps only the three app-level
    approval hooks that belong to its lifecycle. It creates no process, task,
    lock, file handle, authorization identity, or communication endpoint.
    """

    __slots__ = (
        "_apply_lifecycle_observer",
        "_checkpoint_prepare_handler",
        "checkpoint_scene_persist_handler",
        "shell_asset_refresh_handler",
        "_goal",
        "_ports",
        "_runtime_run_append",
        "_auto_approval_reviewer",
        "_scoped_approval_reviewer",
        "_reviewed_edits",
        "_recovery_readback_probe",
        "_on_recovery_changed",
        "_settled_recovery_notices",
        "_settled_recovery_notices_lock",
        "_project_write_locks",
        "_waiting_writes", "_scan_yields", "_external_call_stop",
        "_receipt_registry",
        "write_jobs",
    )

    def __init__(
        self,
        ports: ApprovalTransactionPorts,
        goal: ApprovalGoalPorts,
        *,
        runtime_run_append: Callable[[dict[str, Any]], None],
    ) -> None:
        self._ports = ports
        self._goal = goal
        self._runtime_run_append = runtime_run_append
        self._apply_lifecycle_observer: Callable[[str, dict[str, Any]], Any] | None = None
        self._checkpoint_prepare_handler: Callable[[Path], dict[str, Any]] | None = None
        self.checkpoint_scene_persist_handler: Callable[[Path, str], dict[str, Any]] | None = None
        self.shell_asset_refresh_handler: Callable[[Path, list[str]], dict[str, Any]] | None = None
        self._auto_approval_reviewer: WriteReviewer | None = None
        self._scoped_approval_reviewer: WriteReviewer | None = None
        self._reviewed_edits: dict[str, dict[tuple, tuple]] = {}
        self._recovery_readback_probe: Callable[[dict[str, Any]], dict[str, Any] | None] | None = None
        self._on_recovery_changed: Callable[[], Any] | None = None
        self._settled_recovery_notices: list[dict[str, Any]] = []
        self._settled_recovery_notices_lock = threading.Lock()
        self._project_write_locks: dict[str, threading.Lock] = {}
        self._waiting_writes: list[dict[str, Any]] = []
        self._external_call_stop: ContextVar[threading.Event | None] = ContextVar("external_mcp_call_stop", default=None)
        self._scan_yields: dict[str, threading.Event] = {}
        # One process-local receipt registry is shared by all modular patch
        # set operations; it is never split per file or per Agent surface.
        self._receipt_registry: dict[str, dict[str, Any]] = {}
        self.write_jobs = WriteJobCheckpoints(ports.state.shared_state_lock, ports.checkpoint)
        self._restore_pending_approvals()

    @property
    def audit_log_path(self) -> Path:
        return self._ports.audit_log_path()

    @contextmanager
    def _scan_mutation(
        self,
        project_root: Any,
        reason: str,
        recovery: dict[str, Any] | None = None,
    ) -> Iterator[dict[str, Any]]:
        root = str(project_root or "").strip()
        callback = self._ports.invalidate_scan_results
        marker = callback(root, f"{reason}:starting")
        state: dict[str, Any] = {}
        try:
            yield state
        finally:
            completion = self._ports.complete_scan_mutation
            if completion is _noop_scan_completion or marker is None:
                callback(root, f"{reason}:finished")
            else:
                completion(root, reason, state.get("outcome"), marker)

    def validate_patch_set(self, value: Any) -> dict[str, Any]:
        return validate_modular_patch_set(value)

    def register_patch_set_receipt(self, patch_set: Any, receipt: Mapping[str, Any]) -> dict[str, Any]:
        normalized = validate_modular_patch_set(patch_set)
        operation_id = normalized["operationId"]
        stored = {"operationId": operation_id, "patchSet": normalized, "receipt": dict(receipt)}
        with self._ports.state.shared_state_lock:
            self._receipt_registry[operation_id] = stored
        return stored

    def get_patch_set_receipt(self, operation_id: str) -> dict[str, Any] | None:
        with self._ports.state.shared_state_lock:
            value = self._receipt_registry.get(str(operation_id or "").strip())
            return dict(value) if value else None

    @staticmethod
    def _project_lock_key(project_root: Any) -> str:
        raw = str(project_root or "").strip()
        if not raw:
            return "__global__"
        try:
            return project_root_key(raw)
        except ValueError:
            return "__global__"

    def _try_acquire_project_write(self, project_root: Any) -> tuple[str, bool]:
        key = self._project_lock_key(project_root)
        with self._ports.state.shared_state_lock:
            lock = self._project_write_locks.setdefault(key, threading.Lock())
            return key, lock.acquire(blocking=False)

    def _release_project_write(self, key: str) -> None:
        with self._ports.state.shared_state_lock:
            lock = self._project_write_locks.get(key)
            if lock is not None and lock.locked():
                lock.release()
            self._wake_waiting_writes(project_key=key)

    def _wake_waiting_writes(self, *, project_key: str | None = None, operation_id: str | None = None) -> None:
        for ticket in self._waiting_writes:
            if (project_key is None or ticket["key"] == project_key) and (operation_id is None or ticket["id"] == operation_id):
                ticket["changed"].set()

    @contextmanager
    def external_call_cancellation(self, stop: threading.Event) -> Iterator[None]:
        token = self._external_call_stop.set(stop)
        try:
            yield
        finally:
            self._external_call_stop.reset(token)

    def stop_queued_external_call(self, stop: threading.Event) -> None:
        stop.set()

    @contextmanager
    def _project_write_lane(self, project_root: Path | None, parent_id: str = "", *,
                            operation_id: str, target_tool: str, session: Mapping[str, Any],
                            arguments: Mapping[str, Any], approval: Mapping[str, Any] | None = None,
                            external: bool = False) -> Iterator[ProjectWriteReservation]:
        if not project_root:
            yield ProjectWriteReservation()
            return
        key = os.path.normcase(str(project_root))
        changed = threading.Event()
        ticket = {"id": operation_id, "key": key, "projectRoot": str(project_root), "targetTool": target_tool,
                  "sessionId": session.get("sessionId"), "turnId": session.get("turnId"),
                  "clientTurnId": session.get("clientTurnId"), "external": external, "changed": changed}
        stop = self._external_call_stop.get() if external else None
        acquired = False
        joined = False
        with self._ports.state.shared_state_lock:
            self._waiting_writes.append(ticket)
        try:
            while True:
                with self._ports.state.shared_state_lock:
                    changed.clear()
                    if stop is not None and stop.is_set():
                        ticket.update(cancelled="not_executed", reason="request_stream_closed")
                    if (ticket["sessionId"] and self._ports.runtime_cancel_requested and self._ports.runtime_cancel_requested(
                        session_id=ticket["sessionId"], turn_id=ticket["turnId"] or "", client_turn_id=ticket["clientTurnId"] or "")):
                        ticket.update(cancelled="not_executed", reason="user_stop")
                    approval = self._ports.state.approvals.get(operation_id) or {}
                    if ticket.get("cancelled") or (not external and approval.get("status") not in {"approved", "partial", "applying"}):
                        break
                    parent = self.get_native_dialog_source_approval(parent_id) if parent_id else None
                    active = self._ports.state.in_flight_apply_writes
                    joined = bool(parent and active.get(parent_id, {}).get("projectLockKey") == key)
                    blockers = project_write_blockers(
                        ticket, self._waiting_writes, self._ports.state.background_project_read_leases,
                        self._scan_yields, active, parent_id if joined else "",
                    )
                    if not blockers:
                        if joined:
                            break
                        lock = self._project_write_locks.setdefault(key, threading.Lock())
                        acquired = lock.acquire(blocking=False)
                        if acquired:
                            break
                        blockers.append("project_write")
                    ticket["waitingFor"] = blockers
                with included_cost("writeQueueWait"):
                    changed.wait(0.1)
        finally:
            with self._ports.state.shared_state_lock:
                self._waiting_writes.remove(ticket)
                self._wake_waiting_writes(project_key=key)
        cancelled = None
        if ticket.get("cancelled"):
            cancelled = {"status": ticket["cancelled"], "reason": ticket["reason"], "why": ticket["reason"],
                         "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
                         "commitState": "not_started", "what": target_tool,
                         "next": {"action": "follow_instruction", "instruction": "The queued request will not execute."},
                         **({"operationId": operation_id} if external else {"approvalId": operation_id})}
        reservation = ProjectWriteReservation(key if acquired or joined else "", acquired, cancelled)
        try:
            # An earlier writer can leave an incident while this ticket is waiting.
            # Reject before transferring the lane or marking an approval as applying.
            if reservation.key and not cancelled:
                self._check_transaction_conflict(target_tool, arguments, project_root, approval=approval)
            yield reservation
        finally:
            if acquired and not reservation.transferred:
                self._release_project_write(key)

    def cancel_queued_session(self, session_id: str, turn_id: str, client_turn_id: str) -> None:
        with self._ports.state.shared_state_lock:
            for ticket in self._waiting_writes:
                if (ticket["sessionId"] == session_id and (not turn_id or not ticket["turnId"] or ticket["turnId"] == turn_id)
                        and (not client_turn_id or not ticket["clientTurnId"] or ticket["clientTurnId"] == client_turn_id)):
                    ticket.update(cancelled="not_executed", reason="user_stop")
                    ticket["changed"].set()

    def queued_external_approvals(self) -> list[dict[str, Any]]:
        with self._ports.state.shared_state_lock:
            return [{"id": t["id"], "targetTool": t["targetTool"], "projectRoot": t["projectRoot"],
                     "status": "approved", "approvalChannel": "external_mcp_confirmation",
                     "waitingFor": list(t.get("waitingFor", []))}
                    for t in self._waiting_writes if t["external"] and not t.get("cancelled")]

    def reject_queued_external(self, operation_id: str) -> None:
        with self._ports.state.shared_state_lock:
            for ticket in self._waiting_writes:
                if ticket["external"] and ticket["id"] == operation_id:
                    ticket.update(cancelled="denied", reason="user_rejected")
                    ticket["changed"].set()

    @staticmethod
    def _write_lane_root(tool: str, arguments: Mapping[str, Any]) -> Path | None:
        if tool in {"vrcforge_apply_unity_desktop_input", "vrcforge_agent_desktop_action"}:
            return None
        if tool == "vrcforge_shell_execute" and ensure_dict(arguments.get("classification_snapshot")).get("readOnly") is True:
            return None
        return extract_project_root(arguments)

    @staticmethod
    def _entry_project_key(entry: Mapping[str, Any]) -> str:
        return AgentApprovalTransactionService._project_lock_key(
            entry.get("projectRoot") or entry.get("projectPath")
        )

    def _project_has_in_flight_write(self, target: str) -> bool:
        return any(
            entry.get("projectLockKey") == target
            for entry in self._ports.state.in_flight_apply_writes.values()
            if isinstance(entry, Mapping)
        )

    def _project_has_background_read(self, target: str) -> bool:
        for raw in self._ports.state.background_project_read_leases:
            key = str(raw).split("\x00", 1)[0] if "\x00" in str(raw) else "__global__"
            if key == target:
                return True
        return False

    def _pending_approval_snapshot_path(self) -> Path:
        """Return the host-private, pending-only approval proposal snapshot.

        The file lives beside the existing approval audit under the backend's
        user-data directory.  It is owned by the backend process, contains no
        authorization token, and grants no execution capability: the existing
        authenticated approval endpoint and exact approval transaction remain
        the only way to move a restored proposal out of ``pending``.
        """

        return self._ports.audit_log_path().with_name("pending-approvals.json")

    def _canonicalize_approval_for_storage(self, approval: Mapping[str, Any]) -> dict[str, Any]:
        """Publish a compact continuation reference without changing callers."""
        result = dict(approval)
        context = approval.get("taskContext")
        if not isinstance(context, Mapping):
            return copy.deepcopy(result)
        compact_context = dict(context)
        native = compact_context.get("_nativeConversation")
        if isinstance(native, Mapping):
            freeze = self._ports.freeze_native_history
            session_id = str(compact_context.get("sessionId") or "").strip()
            if freeze is None or not session_id:
                return copy.deepcopy(result)
            compact_context["_nativeConversationRef"] = freeze(
                str(approval.get("id") or ""), session_id, dict(native)
            )
            compact_context.pop("_nativeConversation", None)
            compact_context.pop("history", None)
        elif "_nativeConversationRef" in compact_context and self._ports.freeze_native_history is not None:
            # A prior save already froze the native body; remove the duplicate
            # inline provider history on the next rewrite as well.
            compact_context.pop("history", None)
        result["taskContext"] = compact_context
        return copy.deepcopy(result)

    def _restore_pending_approvals(self) -> None:
        path = self._pending_approval_snapshot_path()
        if not path.exists():
            return
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("pending approval snapshot must be an object")
            if payload.get("schema") != PENDING_APPROVAL_SNAPSHOT_SCHEMA:
                raise ValueError("pending approval snapshot schema is invalid")
            stored = payload.get("approvals")
            if not isinstance(stored, list):
                raise ValueError("pending approval snapshot approvals must be a list")
            restored: dict[str, dict[str, Any]] = {}
            had_inline_history = False
            for raw in stored:
                if not isinstance(raw, dict):
                    raise ValueError("pending approval snapshot item must be an object")
                approval = dict(raw)
                approval_id = str(approval.get("id") or "").strip()
                target_tool = str(approval.get("targetTool") or "").strip()
                created_at = str(approval.get("createdAt") or "").strip()
                if (
                    not approval_id.startswith("appr_")
                    or len(approval_id) > 160
                    or not target_tool
                    or len(target_tool) > 160
                    or not created_at
                    or approval.get("status") != "pending"
                    or not isinstance(approval.get("arguments"), dict)
                    or approval_id in restored
                ):
                    raise ValueError("pending approval snapshot item is invalid")
                if any(
                    key in approval
                    for key in (
                        "approvedAt",
                        "appliedAt",
                        "applyingAt",
                        "failedAt",
                        "rejectedAt",
                    )
                ):
                    raise ValueError("pending approval snapshot contains a terminal field")
                approval.pop("expiresAt", None)
                had_inline_history |= "_nativeConversation" in ensure_dict(approval.get("taskContext"))
                restored[approval_id] = (
                    self._canonicalize_approval_for_storage(approval)
                    if self._ports.freeze_native_history is not None else approval
                )
            with self._ports.state.shared_state_lock:
                self._ports.state.approvals.update(restored)
                if had_inline_history and self._ports.freeze_native_history is not None:
                    self._persist_pending_approvals_locked()
            if restored:
                self._ports.append_audit(
                    {
                        "event": "pending_approvals_restored",
                        "approvalIds": sorted(restored),
                        "count": len(restored),
                    }
                )
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            # Corrupt or oversized state never becomes an executable proposal.
            # Preserve the file for Doctor/user inspection and keep startup live.
            self._ports.append_audit(
                {
                    "event": "pending_approval_snapshot_invalid",
                    "error": summarize_text(str(exc), 300),
                }
            )

    def _persist_pending_approvals_locked(self) -> None:
        self._wake_waiting_writes()
        pending = [dict(item) for item in self._ports.state.approvals.values() if item.get("status") == "pending"]
        pending.sort(key=lambda item: str(item.get("createdAt") or ""))
        snapshot = {
            "schema": PENDING_APPROVAL_SNAPSHOT_SCHEMA,
            "updatedAt": utc_now_iso(),
            "approvals": pending,
        }
        for approval in pending:
            if approval.pop("_savedRuleScope", None):
                approval.pop("allowFutureEligible", None)
        atomic_write_json(self._pending_approval_snapshot_path(), snapshot)

    @property
    def apply_lifecycle_observer(self) -> Callable[[str, dict[str, Any]], Any] | None:
        return self._apply_lifecycle_observer

    @apply_lifecycle_observer.setter
    def apply_lifecycle_observer(self, callback: Callable[[str, dict[str, Any]], Any] | None) -> None:
        self._apply_lifecycle_observer = callback

    @property
    def checkpoint_prepare_handler(self) -> Callable[[Path], dict[str, Any]] | None:
        return self._checkpoint_prepare_handler

    @checkpoint_prepare_handler.setter
    def checkpoint_prepare_handler(self, callback: Callable[[Path], dict[str, Any]] | None) -> None:
        self._checkpoint_prepare_handler = callback

    @property
    def scoped_approval_reviewer(self) -> WriteReviewer | None:
        return self._scoped_approval_reviewer

    @scoped_approval_reviewer.setter
    def scoped_approval_reviewer(self, callback: WriteReviewer | None) -> None:
        self._scoped_approval_reviewer = callback

    @property
    def auto_approval_reviewer(self) -> WriteReviewer | None:
        return self._auto_approval_reviewer

    @auto_approval_reviewer.setter
    def auto_approval_reviewer(self, callback: WriteReviewer | None) -> None:
        self._auto_approval_reviewer = callback

    @property
    def recovery_readback_probe(self) -> Callable[[dict[str, Any]], dict[str, Any] | None] | None:
        return self._recovery_readback_probe

    @recovery_readback_probe.setter
    def recovery_readback_probe(
        self, callback: Callable[[dict[str, Any]], dict[str, Any] | None] | None,
    ) -> None:
        self._recovery_readback_probe = callback

    @property
    def on_recovery_changed(self) -> Callable[[], Any] | None:
        return self._on_recovery_changed

    @on_recovery_changed.setter
    def on_recovery_changed(self, callback: Callable[[], Any] | None) -> None:
        self._on_recovery_changed = callback

    def _notify_recovery_changed(self) -> None:
        callback = self._on_recovery_changed
        if callback is None:
            return
        try:
            callback()
        except Exception:  # noqa: BLE001 - UI push notifications never break transaction paths.
            pass

    def _observe_apply_lifecycle(
        self,
        stage: str,
        approval: dict[str, Any],
        *,
        checkpoint: dict[str, Any] | None = None,
        result: Any = None,
        arguments_digest: str = "",
    ) -> None:
        callback = self._apply_lifecycle_observer
        if callback is None:
            return
        payload = {
            "approval": dict(approval),
            "checkpoint": dict(checkpoint) if isinstance(checkpoint, dict) else None,
            "result": result,
        }
        if arguments_digest:
            payload["argumentsDigest"] = arguments_digest
        try:
            callback(stage, payload)
        except Exception as exc:
            if stage not in {"checkpoint_created", "handler_starting"}:
                raise
            raise AgentGatewayError(
                str(exc), operation_kind="write", failure_layer="apply_lifecycle_observer",
                failure_phase=stage, tool_routing_started=False, mutation_started=False, committed=False,
            ) from exc

    def _authorize_steps(self, arguments, config, *, external=False, context=None):
        return authorize_steps(self._ports, arguments, config, external=external, context=context)

    def registered_write_handler(self, name: str) -> AgentWriteHandler | None:
        return self._ports.state.write_handlers.get(name)

    def register_write_handler(
        self,
        name: str,
        description: str,
        risk_level: str,
        handler: ToolHandler,
        advanced: bool = False,
        risk_level_resolver: RiskLevelResolver | None = None,
        request_preparer: WriteRequestPreparer | None = None,
        manual_approval_resolver: ManualApprovalResolver | None = None,
        checkpoint_prepare_handler: CheckpointPrepareHandler | None = None,
        verification_profile: str = "",
        verification_prepare_handler: CompletionVerificationPrepareHandler | None = None,
        verification_finalize_handler: CompletionVerificationFinalizeHandler | None = None,
        fresh_readback_required: bool = False,
        requires_approved_execution_context: bool = False,
        approved_execution_plan_builder: ApprovedUnityExecutionPlanBuilder | None = None,
        approval_category: str = "",
        allow_future_category: bool = False,
        external_mcp_capability: str = "",
        pre_write_checkpoint_required: PreWriteCheckpointPolicy = True,
        closed_project_archive_check: Callable[[Path], bool] | None = None,
        *,
        unity_undo_tool: str = "",
        effect_declared: bool = True,
        batch_member: Callable | None = None,
        batch_verify: Callable | None = None,
        batch_rebind: Callable | None = None,
        batch_boundary: str = "",
    ) -> None:
        bounded_verification_profile = str(verification_profile or "").strip()[:80]
        if bounded_verification_profile and verification_finalize_handler is None:
            raise ValueError("A declared write verification profile requires a finalize handler.")
        registered = AgentWriteHandler(
            name=name,
            description=description,
            risk_level=risk_level,
            handler=handler,
            advanced=advanced,
            risk_level_resolver=risk_level_resolver,
            request_preparer=request_preparer,
            manual_approval_resolver=manual_approval_resolver,
            checkpoint_prepare_handler=checkpoint_prepare_handler,
            verification_profile=bounded_verification_profile,
            verification_prepare_handler=verification_prepare_handler,
            verification_finalize_handler=verification_finalize_handler,
            fresh_readback_required=bool(fresh_readback_required),
            requires_approved_execution_context=requires_approved_execution_context,
            approved_execution_plan_builder=approved_execution_plan_builder,
            approval_category=str(approval_category or "").strip(),
            allow_future_category=bool(allow_future_category),
            external_mcp_capability=str(external_mcp_capability or "").strip(),
            unity_undo_tool=unity_undo_tool,
            pre_write_checkpoint_required=False if unity_undo_tool else pre_write_checkpoint_required,
            closed_project_archive_check=closed_project_archive_check,
            effect_declared=effect_declared,
            batch_member=batch_member,
            batch_verify=batch_verify,
            batch_rebind=batch_rebind,
            batch_boundary=batch_boundary,
        )
        with self._ports.state.shared_state_lock:
            self._ports.state.write_handlers[name] = registered

    def registered_write_target_names(self) -> set[str]:
        with self._ports.state.shared_state_lock:
            return set(self._ports.state.write_handlers)

    def authenticate_approval(
        self,
        headers: dict[str, str],
        query_params: dict[str, str],
        client_host: str | None,
    ) -> AgentGatewayConfig:
        config = self._ports.authenticate(headers, query_params, client_host, allow_disabled=False)
        supplied = (
            headers.get("x-vrcforge-approval-token")
            or headers.get("X-VRCForge-Approval-Token")
            or query_params.get("approval_token")
            or ""
        )
        if not supplied or not hmac.compare_digest(supplied, config.approval_token):
            raise AgentGatewayError("Approval token is missing or invalid.", status_code=401)
        return config

    def auto_approval_enabled(self, config: AgentGatewayConfig | None = None) -> bool:
        config = config or self._ports.ensure_config()
        return normalize_execution_mode(config.execution_mode) in {"auto", "roslyn_full_auto"}

    def permission_audit_context(self, config: AgentGatewayConfig | None = None) -> dict[str, Any]:
        config = config or self._ports.ensure_config()
        mode = normalize_execution_mode(config.execution_mode)
        full_permission = mode == "roslyn_full_auto"
        return {
            "permissionMode": mode,
            "fullPermission": full_permission,
            "permissionLabel": "full permission" if full_permission else ("auto approval" if mode == "auto" else "step approval"),
            "perActionApproval": mode == "approval",
            "autoApprove": mode in {"auto", "roslyn_full_auto"},
            "autoApproveDangerousRequiresApproval": mode == "auto",
        }

    def _auto_approval_block_reason(self, approval: dict[str, Any], config: AgentGatewayConfig | None = None) -> str:
        config = config or self._ports.ensure_config()
        approval = self._without_retired_scene_hold(approval, config)
        mode = normalize_execution_mode(config.execution_mode)
        explicit_reason = str(approval.get("explicitApprovalReason") or "").strip()
        if "writeAuthorization" in approval and approval.get("requiresExplicitApproval"):
            return explicit_reason or "This operation requires one user approval."
        if (approval.get("status") == "approved" and approval.get("requiresExplicitApproval") is not True
                and (approval.get("targetTool") in _LOCAL_PLAY_TOOLS
                     or ensure_dict(approval.get("arguments")).get(OWNED_ROLLBACK_ARGUMENT))):
            return ""
        if (
            str(approval.get("targetTool") or "") == "vrcforge_restore_checkpoint"
            and mode != "roslyn_full_auto"
        ):
            return explicit_reason or CHECKPOINT_RESTORE_MANUAL_APPROVAL_REASON
        if str(approval.get("targetTool") or "") == "vrcforge_shell_execute":
            arguments = ensure_dict(approval.get("arguments"))
            classification = ensure_dict(arguments.get("classification_snapshot") or approval.get("preview"))
            if classification.get("irreversible") and not (
                mode == "roslyn_full_auto"
                and classification.get("userRequestedIrreversible") is True
                and bool(str(classification.get("userRequestBasis") or "").strip())
            ):
                return (
                    str(classification.get("irreversibleReason") or "").strip()
                    or explicit_reason
                    or "该操作不可撤回，执行前需要单独确认。"
                )
        if mode == "roslyn_full_auto":
            return ""
        if approval.get("requiresExplicitApproval"):
            return explicit_reason or "This approval always requires manual confirmation."
        if mode != "auto":
            return "Current permission mode does not auto-approve."
        if str(approval.get("targetTool") or "") == "vrcforge_shell_execute":
            return self._ports.shell_manual_approval_reason(classification)
        return ""

    def permission_state(self, config: AgentGatewayConfig | None = None) -> dict[str, Any]:
        config = config or self._ports.ensure_config()
        mode = normalize_execution_mode(config.execution_mode)
        permission_context = self.permission_audit_context(config)
        return {
            "executionMode": mode,
            "perActionApproval": permission_context["perActionApproval"],
            "autoApprove": permission_context["autoApprove"],
            "autoApproveDangerousRequiresApproval": permission_context["autoApproveDangerousRequiresApproval"],
            "roslynFullAuto": mode == "roslyn_full_auto",
            "fullPermission": permission_context["fullPermission"],
            "permissionLabel": permission_context["permissionLabel"],
            "roslynRiskAcknowledged": bool(config.roslyn_risk_acknowledged),
            "roslynFullAutoEverEnabled": bool(config.roslyn_full_auto_ever_enabled),
            "allowRoslynAdvanced": self._ports.roslyn_available(config),
            "legacyRoslynEnvEnabled": False,
        }

    def update_permission_state(
        self,
        execution_mode: str,
        acknowledge_roslyn_risk: bool = False,
    ) -> dict[str, Any]:
        with self._ports.state.shared_state_lock:
            config = self._ports.ensure_config()
            mode = normalize_execution_mode(execution_mode)
            entering_full_permission = mode == "roslyn_full_auto"

            previous = self.permission_state(config)
            config.execution_mode = mode
            if entering_full_permission:
                config.roslyn_full_auto_ever_enabled = True
            if acknowledge_roslyn_risk and entering_full_permission:
                config.roslyn_risk_acknowledged = True
            config.allow_roslyn_advanced = False
            self._ports.save_config(config)
            updated = self.permission_state(config)
            self._ports.append_audit(
                {
                    "event": "permission_mode_updated",
                    "previous": previous,
                    "updated": updated,
                    **self.permission_audit_context(config),
                }
            )
            return {"ok": True, "permission": updated}

    def _execute_write_request(
        self,
        tool_name: str,
        params: dict[str, Any],
        agent_name: str,
        *,
        goal_delivery_id: str = "",
        task_context: Mapping[str, Any] | None = None,
        assignment_review=None,
    ) -> dict[str, Any]:
        """Route an avatar/Unity write through the supervised tool path.

        Write handlers enter the existing approval owner, which decides whether
        execution is immediate or requires an approval; approved execution creates
        the pre-write checkpoint and calls the registered handler.
        Direct tools remain supported for legacy request wrappers; write-handler ids
        must not be sent through `call_tool` because they are not direct tools.
        """
        if not tool_name:
            return {"status": "not_executed", "reason": "No write tool was resolved.", "tool": "", "error": "No write tool was resolved."}
        params_summary = self._ports.tool_params_audit(tool_name, params)
        try:
            remote = tool_name.startswith("mcp__") and self._ports.mcp_tools is not None
            if remote or tool_name in self._ports.state.write_handlers:
                # The runtime planner may route the explicitly typed chat-store
                # repair handler through this supervised path.  Keep the
                # wrapper-only boundary closed for every other handler.
                internal_wrapper = (
                    tool_name == PROJECT_CHAT_CHECKPOINT_TARGET
                    and external_mcp_typed_wrapper_allowed(
                        self._ports.state.write_handlers[tool_name]
                    )
                )
                outcome = self.create_apply_request(
                    {
                        "target_tool": tool_name,
                        "arguments": self._ports.mcp_tools.prepare_write(tool_name, params) if remote else params,
                        "reason": f"Agent proposed supervised write: {tool_name}",
                        "agent_name": agent_name,
                        "goalDeliveryId": goal_delivery_id,
                        "preview": {
                            "summary": f"Agent proposed {tool_name}.",
                            "paramsSummary": params_summary,
                        },
                    },
                    internal_wrapper=internal_wrapper,
                    task_context=task_context,
                    assignment_review=assignment_review,
                    internal_runtime=True,
                )
            else:
                mode = self.permission_audit_context()["permissionMode"]
                scoped = project_review(assignment_review, task_context, mode, extract_project_root(params))
                if (mode != "approval" and task_context and task_context.get("currentWriteRequest")
                        and not (scoped and scoped.covers(task_context))):
                    review = review_decision(self._auto_approval_reviewer,
                        {"targetTool": tool_name, "arguments": params, "taskContext": task_context,
                         "permissionMode": mode}, scoped)
                    if review.decision != "allow_auto":
                        raise _write_rejection(tool_name, review.scope_failure if mode == "roslyn_full_auto"
                                               else review.confirmation_reason, status_code=403)
                outcome = self._ports.call_tool(tool_name, params, agent_name=agent_name)
        except AgentGatewayError as exc:
            error_details = build_external_tool_error(
                error=str(exc), exception=exc, tool=tool_name, operation_kind="write", commit_state=exc.commit_state,
            )
            outcome = {
                "status": error_details["status"], "error": str(exc),
                "errorDetails": error_details,
                "writeFailure": external_write_failure_view(error_details),
            }
        outcome = ensure_dict(outcome)
        # The current owner's receipt is authoritative. Recursive extraction can
        # find an older approval inside continuation history or task context.
        approval_record = ensure_dict(outcome.get("approval"))
        if not approval_record:
            approval_record = ensure_dict(ensure_dict(outcome.get("result")).get("approval"))
        approval = str(approval_record.get("id") or "").strip() or extract_approval_id(outcome)
        approval_status = str(approval_record.get("status") or "").strip().casefold()
        approval_is_waiting = approval_status in {"pending", "applying"} or (
            approval_status == "approved" and outcome.get("ok") is not False and not is_mcp_error_status(outcome.get("status"))
        )
        nested_outcome = outcome.get("outcome")
        normalized_outcome = (
            dict(nested_outcome)
            if isinstance(nested_outcome, Mapping)
            and str(nested_outcome.get("status") or "") in WRITE_STATUS_SET
            and not (set(nested_outcome) & {"ok", "success", "operationStatus", "commitState", "targetEffectVerified", "readbackState"})
            else normalize_agent_tool_result(
                outcome,
                fallback_summary=f"{tool_name} did not complete.",
                write=True,
            )
        )
        if approval and approval_is_waiting:
            status = "awaiting_approval"
        elif str(outcome.get("status") or "").strip().casefold() in {
            "awaiting_approval", "needs_user_action",
        }:
            status = "awaiting_approval"
        elif _gesture_manager_entry_is_pending(tool_name, outcome):
            status = "pending"
        else:
            status = str(normalized_outcome.get("status") or "unknown")
            if status not in WRITE_STATUS_SET:
                status = "unknown"
        payload: dict[str, Any] = {
            "status": status,
            "tool": tool_name,
            "paramsSummary": params_summary,
            "result": outcome.get("result") if "result" in outcome else outcome,
            "outcome": normalized_outcome,
        }
        linked_task = ensure_dict(approval_record.get("taskContext"))
        task_completion = ensure_dict(outcome.get("taskCompletion"))
        if not task_completion:
            task_completion = ensure_dict(approval_record.get("taskCompletion"))
        if approval:
            payload["approval_id"] = approval
            payload["approvalId"] = approval
        if status == "awaiting_approval":
            payload["reason"] = str(
                outcome.get("reason")
                or approval_record.get("explicitApprovalReason")
                or normalized_outcome.get("reason")
                or approval_record.get("reason")
                or "Requires user approval."
            )
        if approval_status == "applied":
            checkpoint = ensure_dict(approval_record.get("checkpoint"))
            if checkpoint:
                # Preserve the existing transaction facts without copying the approval or archive.
                payload["approval"] = {
                    "id": approval,
                    "status": approval_status,
                    "targetTool": tool_name,
                    "checkpoint": {"id": checkpoint.get("id")},
                }
        if linked_task.get("actionId"):
            payload["taskActionId"] = str(linked_task.get("actionId"))
        if task_completion:
            payload["taskCompletion"] = task_completion
        if outcome.get("error"):
            payload["error"] = outcome["error"]
        return _unify_write_payload(payload, normalized_outcome, observation_pending=(status == "pending"))

    def _matching_restore_recovery(self, arguments: Mapping[str, Any]) -> dict[str, Any] | None:
        requested_recovery_id = str(
            arguments.get("recoveryId") or arguments.get("recovery_id") or ""
        ).strip()
        requested_checkpoint_id = str(
            arguments.get("checkpointId") or arguments.get("checkpoint_id") or ""
        ).strip()
        for recovery in self._ports.checkpoint.active_apply_recoveries():
            recovery_id = str(recovery.get("id") or "").strip()
            checkpoint_id = str(recovery.get("checkpointId") or "").strip()
            if requested_recovery_id:
                if recovery_id != requested_recovery_id:
                    continue
                return recovery if not requested_checkpoint_id or checkpoint_id == requested_checkpoint_id else None
            if requested_checkpoint_id and checkpoint_id == requested_checkpoint_id:
                return recovery
        return None

    def _same_approved_rollback_scope(
        self, original: Mapping[str, Any], current: Mapping[str, Any], project_root: str,
    ) -> bool:
        owner = ensure_dict(original.get("taskContext"))
        return bool(original.get("approvedAt") and project_root and owner.get("planMode") is not True
                    and all(current.get(key) and owner.get(key) == current.get(key) for key in ("taskId", "sessionId"))
                    and self._project_lock_key(owner.get("projectRoot")) == self._project_lock_key(project_root))

    def _owned_rollback(
        self, tool: str, arguments: dict[str, Any], current: Mapping[str, Any] | None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        if not current or current.get("planMode") is True or current.get("exposureLayer") != "execution":
            return None, None
        project = str(current.get("projectRoot") or "").strip()
        project_key = self._project_lock_key(project)
        if not project or any(
            arguments.get(key) and self._project_lock_key(arguments[key]) != project_key
            for key in ("projectRoot", "project_root", "projectPath", "project_path")
        ):
            return None, None
        if tool == "vrcforge_restore_checkpoint":
            if arguments.get("restoreMode") == "history" or arguments.get("restoreResume"):
                return None, None
            recovery = self._matching_restore_recovery(arguments)
            if (not recovery or groups.is_transaction(recovery) or recovery.get("status") in {"applying", "pending"}
                    or self._project_lock_key(recovery.get("projectRoot")) != self._project_lock_key(project)):
                return None, None
            checkpoint = ensure_dict(recovery.get("checkpoint"))
            if checkpoint.get("shellOperation"):
                has_exact_checkpoint = checkpoint.get("status") == "ready" and bool(
                    checkpoint.get("shellChanges")
                    or checkpoint.get("shellDirectories")
                    or checkpoint.get("shellGitChanged")
                    or checkpoint.get("shellGitIndexChanges")
                )
            elif checkpoint.get("strategy") == "scene_precision":
                has_exact_checkpoint = bool(checkpoint.get("sceneMutationJournalId") or checkpoint.get("sceneMutationJournalIds"))
            else:
                from backend.unity.footprint import has_valid_checkpoint_file_scope

                has_exact_checkpoint = has_valid_checkpoint_file_scope(checkpoint)
            if (checkpoint.get("ok") is not True or not checkpoint.get("id")
                    or checkpoint["id"] != recovery.get("checkpointId")
                    or not arguments.get("checkpointId", arguments.get("checkpoint_id"))
                    or not has_exact_checkpoint):
                return None, None
            approval_id = str(recovery.get("approvalId") or "")
            owner = ensure_dict(recovery.get("restoreOwner"))
            if not self._same_approved_rollback_scope(owner, current, project):
                return None, None
            if not approval_id or owner.get("checkpointId") != checkpoint["id"]:
                return None, None
            arguments["recoveryId"] = recovery["id"]
            arguments["projectRoot"] = project
            return {"approvalId": approval_id, "recoveryId": recovery["id"]}, recovery
        if tool != "vrcforge_rollback_parameters":
            return None, None
        try:
            evidence = prepared_evidence(arguments)
            core_tool, core_arguments = prepared_call(arguments)
        except ValueError:
            return None, None
        if core_tool != "vrc_rollback_avatar_parameters" or not isinstance(evidence, dict):
            return None, None
        with self._ports.state.shared_state_lock:
            for original in reversed(tuple(self._ports.state.approvals.values())):
                witness = ensure_dict(original.get("parameterRollbackWitness"))
                if (not witness or original.get("status") != "applied"
                        or not self._same_approved_rollback_scope(original, current, project)):
                    continue
                if witness.get("avatarPath") != core_arguments.get("avatarPath"):
                    continue
                if (witness.get("snapshotPath") == evidence.get("snapshotPath")
                        and witness.get("snapshotSha256") == evidence.get("snapshotSha256")
                        and self._project_lock_key(witness.get("projectRoot")) == project_key):
                    arguments["projectRoot"] = project
                    arguments["projectPath"] = project
                    return {**witness, "approvalId": original["id"], "projectRoot": project}, None
                # An older snapshot for this avatar would undo later task work.
                break
        return None, None

    def create_apply_request(
        self,
        params: dict[str, Any],
        *,
        internal_wrapper: bool = False,
        include_arguments_digest: bool = False,
        task_context: Mapping[str, Any] | None = None,
        internal_runtime: bool = False,
        assignment_review=None,
    ) -> dict[str, Any]:
        config = self._ports.ensure_config()
        target_tool = str(params.get("target_tool") or params.get("targetTool") or "").strip()
        if not target_tool:
            raise _write_rejection(target_tool, "target_tool is required.")
        if target_tool in WRAPPER_ONLY_WRITE_TARGETS and not internal_wrapper:
            raise _write_rejection(target_tool,
                f"{target_tool} can only be requested through its dedicated VRCForge request tool.",
                status_code=403,
            )

        write_handler = self._ports.state.write_handlers.get(target_tool)
        if internal_runtime and target_tool.startswith("mcp__") and self._ports.mcp_tools:
            write_handler = self._ports.mcp_tools.write_handler(target_tool)
        if not write_handler or not self._ports.write_handler_visible(write_handler, config):
            raise _write_rejection(target_tool, f"Unknown or unavailable write target: {target_tool}", status_code=404)

        arguments = ensure_dict(params.get("arguments") or params.get("params") or {})
        arguments.pop("_vrcforge_incident_restore_auto", None)
        arguments.pop(OWNED_ROLLBACK_ARGUMENT, None)
        arguments.pop("_restorePrepareForRecovery", None)
        arguments.pop("_batchWrites", None)
        arguments.pop("_batchReadReceipts", None)
        arguments.pop("_batchResume", None)
        if write_handler.requires_approved_execution_context and arguments.get("preview") is True:
            raise _write_rejection(target_tool,
                f"{target_tool} is an execution entry that performs the requested change; "
                "use the available read-only preview tool, or omit preview / set preview=false when executing.",
                status_code=400,
            )
        user_constraints = self._ports.read_user_constraints()
        arguments = self._inject_user_constraints_for_apply(arguments, user_constraints)
        settled_recoveries: list[dict[str, Any]] = []
        dry_run = write_handler.request_preparer is not None and (
            arguments.get("dry_run") is True or arguments.get("dryRun") is True)
        if target_tool not in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS:
            settled_recoveries = self.reconcile_apply_recoveries_for_target(
                project_root=extract_project_root(arguments),
                target_tool=target_tool,
                arguments=arguments,
                defer_transaction_check=dry_run,
            )
        steps = None
        composed = False
        if target_tool == groups.NAME:
            if "_batchWrites" in (task_context or {}) and not internal_runtime:
                raise _write_rejection(target_tool, "Batch context is internal.", 403)
            arguments.pop("_authoring", None)
            steps = self._authorize_steps(arguments, config, context=task_context)
            composed = supervised_group((task_context or {}).get("_batchWrites"))
        preview = params.get("preview")
        if composed:
            arguments, preview, steps = group_plan.prepare(arguments, steps, task_context, build_approved_unity_execution_plan)
        elif write_handler.request_preparer is not None:
            arguments, preview = _prepare_write_arguments(write_handler, arguments, preview)
            if isinstance(preview, PreparedWritePreview):
                self._ports.append_audit({"event": "write_preview_completed", "targetTool": target_tool})
                return {**preview.receipt(), **({"settledRecoveries": settled_recoveries} if settled_recoveries else {})}
            if dry_run:
                self._check_transaction_conflict(target_tool, arguments, extract_project_root(arguments))
            from renderer_material_slot_assignment import observed_no_change

            unchanged = observed_no_change(target_tool, arguments, preview)
            if unchanged is not None:
                self._ports.append_audit({"event": "renderer_material_slots_already_satisfied", "targetTool": target_tool})
                return {**unchanged, "result": unchanged, **({"settledRecoveries": settled_recoveries} if settled_recoveries else {})}
        execution_mode = normalize_execution_mode(config.execution_mode)
        full_permission_auto = execution_mode == "roslyn_full_auto"
        if steps:
            mandatory_manual_approval_reason, effective_risk_level, action_reason, always_manual_reason, elevation = strictest_step_policy(
                steps, full_permission_auto, self._write_auto_manual_approval_reason, preview,
            )
            auto_restore = False
        else:
            mandatory_manual_approval_reason, base, effective_risk_level = _write_policy(write_handler, arguments, preview)
            action_reason = self._write_auto_manual_approval_reason(target_tool, arguments, preview)
            elevation = (f"These arguments elevate the request from {base} to {effective_risk_level} risk "
                         "and require manual approval in Auto Approve mode." if effective_risk_level != base else "")
        auto_policy_reason = action_reason or (elevation if execution_mode == "auto" else "")
        requires_explicit_approval = bool(
            params.get("requires_explicit_approval")
            or params.get("requiresExplicitApproval")
            or params.get("disable_auto_approval")
            or params.get("disableAutoApproval")
        )
        never_auto_approve = bool(
            params.get("never_auto_approve")
            or params.get("neverAutoApprove")
            or mandatory_manual_approval_reason
        )
        permission_context = self.permission_audit_context(config)
        normalized_task_context = approval_task_context(task_context, tool=target_tool, arguments=arguments)
        if steps and "_batchWrites" in (task_context or {}):
            bind_group(normalized_task_context, task_context, arguments, preview, steps)
        if internal_runtime and (task_context or {}).get("currentWriteRequest") and not normalized_task_context:
            raise _write_rejection(target_tool, "Current request ownership could not be established.", status_code=409)
        owned_rollback, matching_recovery = (
            self._owned_rollback(target_tool, arguments, normalized_task_context)
            if internal_runtime and target_tool in {"vrcforge_restore_checkpoint", "vrcforge_rollback_parameters"}
            and not requires_explicit_approval and not never_auto_approve
            else (None, None)
        )
        if not steps:
            always_manual_reason, auto_restore = mandatory_write_confirmation(
                target_tool, full_permission_auto, mandatory_manual_approval_reason, matching_recovery,
                effect_declared=write_handler.effect_declared,
                owned_rollback=owned_rollback is not None,
                restore_mode=arguments.get("restoreMode"),
            )
            if target_tool == "vrcforge_resolve_interrupted_apply_recovery":
                selected = self._matching_restore_recovery({"recoveryId": arguments.get("id"), **arguments})
                if groups.missing_execution(selected):
                    always_manual_reason = "Resolving a transaction without a Core execution ID requires explicit approval."
        if owned_rollback and not always_manual_reason:
            arguments[OWNED_ROLLBACK_ARGUMENT] = owned_rollback
        if auto_restore and execution_mode != "approval":
            arguments["_vrcforge_incident_restore_auto"] = True
        if user_constraints.content and isinstance(preview, dict):
            preview = {
                **preview,
                "userConstraintsApplied": True,
                "userConstraintsPath": str(user_constraints.path),
            }
        approved_execution_plan: dict[str, Any] | None = None
        if write_handler.requires_approved_execution_context and not composed:
            with _write_preparation(target_tool, "approved_execution_plan_builder", "Could not prepare the Core execution plan", 409):
                if write_handler.approved_execution_plan_builder is None:
                    raise AgentGatewayError(
                        f"Unity write target is not yet bound to an exact Core execution plan: {target_tool}",
                        status_code=409,
                    )
                planned_calls = write_handler.approved_execution_plan_builder(dict(arguments))
                approved_execution_plan = build_approved_unity_execution_plan(planned_calls)
                check_import_scope(target_tool, approved_execution_plan)
        if normalized_task_context is not None and isinstance(
            normalized_task_context.get("checkpointUserPolicy"), Mapping
        ):
            normalized_task_context["operationId"] = task_context.get("operationId")
            bound_policy = bind_approved_write(
                normalized_task_context.get("checkpointUserPolicy"),
                normalized_task_context,
                target_tool=target_tool,
                requested_arguments=ensure_dict(normalized_task_context.get("requestedArguments")),
                approved_arguments=arguments,
                approved_project_root=str(extract_project_root(arguments) or ""),
            )
            if bound_policy is None:
                normalized_task_context.pop("checkpointUserPolicy", None)
            else:
                normalized_task_context["checkpointUserPolicy"] = bound_policy
        scene_save_deferred = self._scene_save_deferred(
            target_tool, arguments, normalized_task_context or self._ports.runtime_turn_context(), approved_execution_plan,
        )
        if scene_save_deferred:
            always_manual_reason = "Scene saving is deferred for this task. Approve this save only if it should proceed now."
        local_play = internal_runtime and target_tool in _LOCAL_PLAY_TOOLS
        task = normalized_task_context or {}
        current_scope = internal_runtime and not local_play and bool(task.get("currentWriteRequest"))
        if full_permission_auto and current_scope:
            # A continuation cannot extend consent to a destructive or out-of-project action.
            always_manual_reason = always_manual_reason or action_reason or (mandatory_manual_approval_reason if elevation else "")
        requires_explicit_for_mode = bool(always_manual_reason) or (
            False if full_permission_auto else (
                never_auto_approve
                or requires_explicit_approval
                or (execution_mode == "auto" and not local_play and bool(auto_policy_reason))
            )
        )
        project = extract_project_root(arguments)
        scoped = project_review(assignment_review, task, execution_mode, project)
        if internal_runtime and (session := task.get("sessionId")):
            # Retain only decisions for this input's still-open work across dispatchers.
            scope = AssignmentReview.active_scope(task) if full_permission_auto else ()
            with self._ports.state.shared_state_lock:
                grants = self._reviewed_edits.pop(session, {})
                live = {key: scope for key, old in grants.items() if AssignmentReview.includes(old, scope)}
                if live:
                    self._reviewed_edits[session] = live
        if current_scope and (elevation or target_tool == "vrcforge_import_outfit_package"):
            # Review this exact follow-up, even when a previous action resumed the assignment.
            # Only Auto Approve makes its risk policy a mandatory manual hold.
            scoped = None
        elif (current_scope and full_permission_auto and not requires_explicit_for_mode
              and project and project == Path(task.get("projectRoot") or "")):
            def covered_member(tool, requested, prepared):
                target = action_target(prepared.get("arguments") if prepared.get("toolName") else prepared)
                return (observed_assignment_target(task, action_target(requested), target)
                        or _assigned_asset_edit({**task, "tool": tool, "requestedArguments": requested}, prepared))

            if scoped and not steps and (target := feedback_write_target(task, target_tool, arguments)):
                with self._ports.state.shared_state_lock:
                    prior = self._reviewed_edits.get(task["sessionId"], {}).get(target, ())
                scoped = AssignmentReview(confirmed=prior, write_target=target)
            covered = scoped and scoped.covers(task)
            if not covered:
                covered = (all(covered_member(m["tool"], m["request"], m["arguments"])
                               for m in arguments["_authoring"]["members"]) if composed else
                           covered_member(target_tool, task.get("requestedArguments") or {}, arguments))
            current_scope = not covered
        directly_approved = (local_play or full_permission_auto or (owned_rollback and execution_mode != "approval")) and not (
            requires_explicit_for_mode or current_scope)
        saved_rule_scope = (
            {"category": _OWNED_ROLLBACK_CATEGORY}
            if owned_rollback and execution_mode == "approval" and not requires_explicit_for_mode and not current_scope
            and task_context and task_context.get("_interactiveApprovalRules") is True
            else None
        )
        review_before_publish = (execution_mode == "auto" or (current_scope and full_permission_auto)) and not (
            requires_explicit_for_mode or directly_approved)
        explicit_approval_reason = str(
            always_manual_reason
            or mandatory_manual_approval_reason
            or params.get("explicit_approval_reason")
            or params.get("explicitApprovalReason")
            or auto_policy_reason
            or "This write request requires explicit user approval."
        ).strip()
        facts = engram.active.warnings(project, arguments, tool=target_tool) if engram.active else []
        approval = self._new_approval(
            agent_name=str(params.get("agent_name") or params.get("agentName") or "external-agent"),
            target_tool=target_tool,
            arguments=arguments,
            reason=str(params.get("reason") or ""),
            preview=_approval_preview(arguments, preview, facts),
            risk_level=effective_risk_level,
            user_constraints=user_constraints,
            requires_explicit_approval=requires_explicit_for_mode,
            explicit_approval_reason=explicit_approval_reason,
            goal_delivery_id=str(params.get("goalDeliveryId") or params.get("goal_delivery_id") or "").strip(),
            approved_execution_plan=approved_execution_plan,
            allow_future_eligible=not scene_save_deferred and write_handler_allows_future_category(
                write_handler,
                {
                    "targetTool": target_tool,
                    "riskLevel": effective_risk_level,
                    "requiresExplicitApproval": requires_explicit_for_mode,
                },
            ),
            task_context=normalized_task_context,
            initial_status="approved" if directly_approved else "pending",
            permission_context=permission_context,
            review_before_publish=review_before_publish,
            assignment_review=scoped,
            saved_rule_scope=saved_rule_scope,
        )
        if facts:
            approval["engramFacts"] = facts
        if include_arguments_digest:
            approval["argumentsDigest"] = stable_hash(
                json.dumps(
                    arguments,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
        if full_permission_auto and approval["status"] == "approved" and (
            never_auto_approve
            or requires_explicit_approval
            or auto_policy_reason
        ):
            self._ports.append_audit(
                {
                    "event": "approval_explicit_requirement_overridden_by_full_permission",
                    "approvalId": approval.get("id"),
                    "mode": execution_mode,
                    **permission_context,
                    "reason": explicit_approval_reason,
                    "targetTool": target_tool,
                }
            )
        if (directly_approved or owned_rollback or self.auto_approval_enabled(config)) and not requires_explicit_for_mode:
            if approval["status"] == "approved":
                auto_payload = self._auto_execute_approval(approval, config)
                if auto_payload is not None:
                    if (scoped and scoped.write_target and scoped.confirmed
                            and auto_payload.get("status") in {"applied", "done"}):
                        with self._ports.state.shared_state_lock:
                            self._reviewed_edits.setdefault(task["sessionId"], {})[scoped.write_target] = scoped.confirmed
                    if settled_recoveries:
                        auto_payload["settledRecoveries"] = settled_recoveries
                    return auto_payload
                if approval["status"] == "approved":
                    raise AgentGatewayError("Automatic approval could not proceed.", status_code=409)
        if self.auto_approval_enabled(config) and requires_explicit_for_mode:
            self._ports.append_audit(
                {
                    "event": "approval_auto_approval_suppressed",
                    "approvalId": approval.get("id"),
                    "mode": execution_mode,
                    **permission_context,
                    "reason": explicit_approval_reason,
                    "targetTool": target_tool,
                }
            )
        if execution_mode == "approval" and not scene_save_deferred:
            if saved_rule_scope is not None:
                scoped_payload = self.apply_saved_scope(approval)
                if scoped_payload is not None:
                    if settled_recoveries:
                        scoped_payload["settledRecoveries"] = settled_recoveries
                    return scoped_payload
            stored_approval = self._ports.state.approvals.get(str(approval.get("id") or ""), approval)
            scoped_rule = self._matching_project_category_allow_rule(stored_approval, write_handler, config)
            if scoped_rule is not None:
                review = review_decision(self._scoped_approval_reviewer, stored_approval)
                if review.decision != "allow_auto":
                    with self._ports.state.shared_state_lock:
                        if stored_approval["status"] == "pending":
                            approval["explicitApprovalReason"] = stored_approval["explicitApprovalReason"] = review.confirmation_reason
                            self._persist_pending_approvals_locked()
                else:
                    auto_payload = self._scoped_rule_execute_approval(stored_approval, scoped_rule)
                    if auto_payload is not None:
                        if settled_recoveries:
                            auto_payload["settledRecoveries"] = settled_recoveries
                        return auto_payload
                self._ports.append_audit(
                    {
                        "event": "approval_scoped_rule_manual",
                        "approvalId": approval.get("id"),
                        "targetTool": target_tool,
                        "projectRoot": scoped_rule["projectRoot"],
                        "category": scoped_rule["category"],
                        "reviewerDecision": review.decision,
                        **({"reviewerReason": review.reason} if review.reason else {}),
                    }
                )
        result_payload: dict[str, Any] = {
            "ok": True,
            "status": "pending",
            "approval": approval,
            "message": approval.get("explicitApprovalReason") or "Apply request is waiting for user approval.",
        }
        if settled_recoveries:
            result_payload["settledRecoveries"] = settled_recoveries
        return result_payload

    def _scene_save_deferred(self, target, arguments, task, execution_plan) -> bool:
        if not task.get("sessionId") or not saves_scene(target, arguments, execution_plan):
            return False
        project = extract_project_root(arguments) or task.get("projectRoot") or ""
        return self._ports.runtime_scene_save_deferred(task["sessionId"], str(project))

    def _check_automatic_dispatch(self, target, arguments, approval, mode, config) -> None:
        # A user can change mode, steer, or defer a save while a write is queued.
        task = ensure_dict(approval.get("taskContext")) or self._ports.runtime_turn_context()
        if mode == "roslyn_full_auto" and normalize_execution_mode(config.execution_mode) != mode:
            code = "permission_changed"
            reason = "Full Permission changed before dispatch. Request this write under the current mode."
        elif self._scene_save_deferred(target, arguments, task, approval.get("approvedUnityExecutionPlan")):
            code = "scene_save_deferred"
            reason = "Scene saving was deferred before dispatch. Request approval for this save if it is still needed."
        else:
            return check_write_input(self._ports, target, task)
        raise AgentGatewayError(reason, cause_code=code, operation_kind="write", tool=target,
                                tool_routing_started=False, mutation_started=False, committed=False, commit_state="not_started")

    def _legacy_checkpoint_can_persist_scenes(
        self, target_tool: str, arguments: Mapping[str, Any], write_handler: AgentWriteHandler | None,
    ) -> bool:
        # A dedicated planner owns the affected files or scene journal. The
        # legacy whole-project checkpoint is the only one that saves open scenes.
        return (
            self.checkpoint_scene_persist_handler is not None
            and not saves_scene(target_tool, arguments)
            and (write_handler is None or write_handler.checkpoint_prepare_handler is None)
        )

    def _review_write_approval(self, approval: dict[str, Any], assignment_review=None) -> WriteReview:
        review = review_decision(self._auto_approval_reviewer, approval, assignment_review)
        self._ports.append_audit(review.audit_record(approval))
        return review

    def _auto_execute_approval(
        self, approval: dict[str, Any], config: AgentGatewayConfig | None = None,
    ) -> dict[str, Any] | None:
        """Auto-approve and apply an approval under the auto / full-permission tiers.

        Returns the execution payload, or None when auto-approval could not
        proceed (caller then falls back to the normal pending flow). The
        approval record and audit trail are still produced, so every auto
        decision stays reviewable.
        """
        approval_id = str(approval.get("id") or "").strip()
        if not approval_id:
            return None
        block_reason = self._auto_approval_block_reason(approval, config)
        permission_context = self.permission_audit_context(config)
        if block_reason:
            self._ports.append_audit(
                {
                    "event": "approval_auto_approval_suppressed",
                    "approvalId": approval_id,
                    "mode": permission_context["permissionMode"],
                    **permission_context,
                    "reason": block_reason,
                    "targetTool": approval.get("targetTool"),
                }
            )
            return None
        approved = self.approve(approval_id)
        if not approved.get("ok"):
            return None
        self._ports.append_audit(
            {
                "event": "approval_auto_approved",
                "approvalId": approval_id,
                "mode": permission_context["permissionMode"],
                **permission_context,
                "targetTool": approval.get("targetTool"),
                "agent": approval.get("agentName") or "",
                "projectRoot": ensure_dict(approval.get("arguments")).get("projectRoot") or "",
            }
        )
        applied = self.apply_approved({"approval_id": approval_id}, automatic_mode=permission_context["permissionMode"])
        applied_status = str(applied.get("status") or "").strip()
        if approval.get("targetTool") == "vrcforge_shell_execute":
            return {
                **applied, "autoApproved": True, **permission_context,
                "approval_id": approval_id, "approvalId": approval_id,
            }
        outcome_map = ensure_dict(applied.get("outcome"))
        unified_status = (
            "awaiting_approval"
            if applied_status in {"needs_user_action", "awaiting_approval"}
            else applied_status if applied_status in WRITE_STATUS_SET
            else str(outcome_map.get("status") or "unknown")
        )
        if unified_status not in WRITE_STATUS_SET:
            unified_status = "unknown"
        payload: dict[str, Any] = {
            "status": unified_status,
            "autoApproved": True,
            "fullPermission": permission_context["fullPermission"],
            "permissionMode": permission_context["permissionMode"],
            "permissionLabel": permission_context["permissionLabel"],
            "approval": applied.get("approval") or approved.get("approval") or approval,
            "approval_id": approval_id,
            "approvalId": approval_id,
            "message": "Approval was auto-approved by the current permission mode.",
        }
        if applied.get("result") is not None:
            payload["result"] = applied.get("result")
        if applied.get("outcome") is not None:
            payload["outcome"] = applied.get("outcome")
        if applied.get("settledRecoveries"):
            payload["settledRecoveries"] = applied["settledRecoveries"]
        if is_mcp_error_status(unified_status) or applied.get("error"):
            payload["error"] = str(applied.get("error") or "Auto-approved execution failed.")
        return _unify_write_payload(payload, ensure_dict(payload.get("outcome")))

    def _matching_project_category_allow_rule(
        self,
        approval: dict[str, Any],
        write_handler: AgentWriteHandler,
        config: AgentGatewayConfig | None = None,
    ) -> dict[str, str] | None:
        if not write_handler_allows_future_category(write_handler, approval):
            return None
        project_root = self._approval_project_root(approval)
        project_key = normalize_filesystem_path(project_root) if project_root else ""
        if not project_key:
            return None
        active = config or self._ports.ensure_config()
        for rule in active.project_category_allow_rules:
            if (
                rule.get("projectRoot") == project_key
                and rule.get("category") == write_handler.approval_category
            ):
                return {"projectRoot": project_key, "category": write_handler.approval_category}
        return None

    def apply_saved_scope(self, approval: dict[str, Any]) -> dict[str, Any] | None:
        config = self._ports.ensure_config()
        approval_id = str(approval.get("id") or "")
        with self._ports.state.shared_state_lock:
            stored = self._ports.state.approvals.get(approval_id) or {}
            scope = ensure_dict(stored.get("_savedRuleScope"))
            if not scope or config.execution_mode != "approval" or stored.get("status") != "pending":
                return None
            prefix = scope.get("prefix")
            project = normalize_filesystem_path(self._approval_project_root(stored))
            matched = next((
                rule for rule in config.project_category_allow_rules
                if rule.get("projectRoot") == project and rule.get("category") == scope.get("category")
                and (
                    (not prefix and scope.get("category") != "shell-prefix")
                    or (
                        isinstance(prefix, list)
                        and isinstance(rule.get("prefix"), list)
                        and len(rule["prefix"]) >= 4
                        and prefix[:len(rule["prefix"])] == rule["prefix"]
                    )
                )
            ), None)
        return self._scoped_rule_execute_approval(stored, matched) if matched is not None else None

    def _scoped_rule_execute_approval(
        self, approval: dict[str, Any], rule: dict[str, Any]
    ) -> dict[str, Any] | None:
        approval_id = str(approval.get("id") or "").strip()
        if not approval_id:
            return None
        approved = self.approve(approval_id)
        if not approved.get("ok"):
            return None
        self._ports.append_audit(
            {
                "event": "approval_scoped_rule_auto_approved",
                "approvalId": approval_id,
                "targetTool": approval.get("targetTool") or "",
                "projectRoot": rule["projectRoot"],
                "category": rule["category"],
            }
        )
        applied = self.apply_approved({"approval_id": approval_id}, automatic_mode="approval")
        if approval.get("targetTool") == "vrcforge_shell_execute":
            return {
                **applied,
                "scopedRuleAutoApproved": True,
                "approval_id": approval_id,
                "approvalId": approval_id,
            }
        applied_status = str(applied.get("status") or "").strip()
        outcome_map = ensure_dict(applied.get("outcome"))
        unified_status = (
            "awaiting_approval"
            if applied_status in {"needs_user_action", "awaiting_approval"}
            else applied_status if applied_status in WRITE_STATUS_SET
            else str(outcome_map.get("status") or "unknown")
        )
        if unified_status not in WRITE_STATUS_SET:
            unified_status = "unknown"
        payload: dict[str, Any] = {
            "status": unified_status,
            "scopedRuleAutoApproved": True,
            "approval": applied.get("approval") or approved.get("approval") or approval,
            "approval_id": approval_id,
            "approvalId": approval_id,
            "message": "Approval was auto-approved by the saved project category rule.",
        }
        if applied.get("result") is not None:
            payload["result"] = applied.get("result")
        if applied.get("outcome") is not None:
            payload["outcome"] = applied.get("outcome")
        if applied.get("settledRecoveries"):
            payload["settledRecoveries"] = applied["settledRecoveries"]
        if is_mcp_error_status(unified_status) or applied.get("error"):
            payload["error"] = str(applied.get("error") or "Scoped-rule execution failed.")
        return _unify_write_payload(payload, ensure_dict(payload.get("outcome")))

    def _partial_plan_result(
        self,
        *,
        approval: dict[str, Any],
        approval_id: str,
        execution_id: str,
        target_tool: str,
        plan_progress: Mapping[str, Any],
        checkpoint: dict[str, Any] | None,
        recovery: dict[str, Any] | None,
        raw_result: Any,
        error_message: str,
        request_trace: dict[str, Any] | None,
        call_trace: dict[str, Any],
        permission_context: dict[str, Any],
    ) -> dict[str, Any]:
        completed_count = int(plan_progress.get("completedCount") or 0)
        total_count = int(plan_progress.get("totalCount") or 0)
        step_names = list(plan_progress.get("stepNames") or [])
        completed_steps = step_names[:completed_count]
        remaining_steps = step_names[completed_count:]
        from unity_import_recovery import completed_import_readback_job

        readback_job = completed_import_readback_job(raw_result) if target_tool == "vrcforge_import_outfit_package" else ""
        failed_step = "import_asset_readback" if readback_job else next(iter(remaining_steps), "")
        progress_record = {
            "completedCount": completed_count,
            "totalCount": total_count,
            "nextStepIndex": completed_count,
            "completedSteps": completed_steps,
            "failedStep": failed_step,
            "remainingSteps": remaining_steps,
        }
        if "receipts" in plan_progress:
            progress_record["receipts"] = plan_progress["receipts"]
            if plan_progress.get("pendingSetup"):
                progress_record["pendingSetup"] = plan_progress["pendingSetup"]
        reason_text = str(error_message or f"Step {failed_step or completed_count + 1} failed.").strip()
        summary = (
            f"Stopped at step {completed_count + 1} of {total_count}"
            + (f" ({failed_step})" if failed_step else "")
            + f" after completing {completed_count} step(s)."
        )
        redacted_result = redact_sensitive(
            dict(raw_result) if isinstance(raw_result, Mapping) else {"error": reason_text}
        )
        outcome: dict[str, Any] = {
            "schema": "vrcforge.tool_outcome.v1",
            "tool": target_tool,
            "status": "partial",
            "summary": summary,
            "what": summary,
            "why": reason_text,
            "next": redacted_result.get("next") or (
                "Retry or trigger execution again to resume the remaining steps without repeating completed steps."
            ),
            "resumable": True,
            "completedCount": completed_count,
            "totalCount": total_count,
            "completedSteps": completed_steps,
            "failedStep": failed_step,
            "remainingSteps": remaining_steps,
            "executionId": execution_id,
            **({"checkpointId": checkpoint["id"]} if checkpoint and checkpoint.get("id") else {}),
        }
        job_state = ensure_dict(redacted_result.get("unityJobState"))
        failed_path = str(job_state.get("readbackFailurePath") or "").strip()
        failed_reason = str(
            job_state.get("readbackFailureReason") or redacted_result.get("why") or reason_text
        ).strip()
        if readback_job:
            detail = ensure_dict(job_state.get("decision")).get("summary") or failed_reason
            summary = f"Unity completed the import callback for job {readback_job}. Readback: {detail}"
            if remaining_steps:
                summary += f" The next step ({remaining_steps[0]}) was not started."
            outcome.update({key: job_state[key] for key in ("facts", "decision", "fullOutputPath", "archiveError")
                            if key in job_state})
            items = ensure_dict(job_state.get("facts")).get("exceptionItems") or []
            failed_paths = [path for item in items
                            if (path := ensure_dict(ensure_dict(item).get("facts")).get("assetPath"))]
            outcome.update(
                summary=summary,
                what=summary,
                resumable=False,
                mutationStarted=bool(redacted_result.get("mutationStarted", True)),
                importCompletedObserved=bool(job_state.get("importCompletedObserved", True)),
                jobId=readback_job,
                jobQueryAvailable=True,
                workflowComplete=False,
                unverifiedTargets=failed_paths or ([failed_path] if failed_path else []),
                readbackFailureReason=failed_reason,
                why=failed_reason,
                next={"action": "call_tool", "tool": "vrcforge_get_unitypackage_import_status",
                      "arguments": {"projectPath": (recovery or {}).get("projectRoot")
                                    or ensure_dict(approval.get("arguments")).get("projectPath")
                                    or ensure_dict(ensure_dict(redacted_result.get("next")).get("arguments")).get("projectPath"),
                                    "jobId": readback_job}},
            )
        with self._ports.state.shared_state_lock:
            approval["status"] = "partial"
            approval["partialAt"] = utc_now_iso()
            approval["error"] = reason_text
            approval["planProgress"] = progress_record
            approval["completionOutcome"] = outcome
            approval["resultSummary"] = summarize_params(redacted_result)
            if checkpoint:
                approval["checkpoint"] = checkpoint
            self._ports.state.approvals[approval_id] = approval
            partial_audit = {
                "event": "approval_partial",
                **call_trace,
                "endedAt": approval["partialAt"],
                "approval": approval,
                "planProgress": progress_record,
                **permission_context,
            }
            if request_trace is not None:
                partial_audit["requestTrace"] = request_trace
            self._ports.append_audit(partial_audit)
            self._runtime_run_append(
                {
                    "event": "approval_partial",
                    **apply_run_fields(approval, approval_id, target_tool, call_trace, permission_context),
                    "endedAt": approval["partialAt"],
                    "status": "partial",
                    "error": reason_text,
                    "planProgress": progress_record,
                }
            )
        if recovery:
            recovery_for_finish = (
                {**recovery, "unverifiedTargets": [failed_path]}
                if readback_job and failed_path
                else recovery
            )
            self._finish_apply_recovery(
                recovery_for_finish,
                status="partial",
                resolution="partial_step_stopped_resumable",
                error=reason_text,
                why=failed_reason if readback_job else "",
                result_summary=summarize_params(redacted_result),
                job_id=readback_job,
                needs_user_attention=False if readback_job else None,
            )
        clean_approval = redact_sensitive({k: v for k, v in dict(approval).items() if k != "lastExecutionReceipt"})
        payload: dict[str, Any] = {
            "status": "partial",
            "resumable": not bool(readback_job),
            "executionId": execution_id,
            "approval": clean_approval,
            "result": redacted_result,
            "error": reason_text,
            "completedCount": completed_count,
            "totalCount": total_count,
            "completedSteps": completed_steps,
            "failedStep": failed_step,
            "remainingSteps": remaining_steps,
            "planProgress": progress_record,
            "outcome": outcome,
        }
        if request_trace is not None:
            payload["requestTrace"] = request_trace
        if checkpoint:
            payload["checkpoint"] = checkpoint
        return _unify_write_payload(payload, outcome)

    @prepared_source_read_scope()
    @dispatch_clock()
    def apply_approved(self, params: dict[str, Any], *, automatic_mode: str = "") -> dict[str, Any]:
        approval_id = str(params.get("approval_id") or params.get("approvalId") or "").strip()
        if not approval_id:
            raise AgentGatewayError("approval_id is required.")
        self._ports.signal_background_activity("approved_write")
        project_lock_key = ""
        project_lock_acquired = False

        pre_target_tool = ""
        pre_project_root = ""
        pre_arguments: dict[str, Any] = {}
        pre_session: dict[str, Any] = {}
        pre_status = ""
        with self._ports.state.shared_state_lock:
            peek = self._ports.state.approvals.get(approval_id)
            if not peek:
                peek = self._load_approval_from_audit(approval_id)
            if isinstance(peek, Mapping):
                pre_status = str(peek.get("status") or "").strip().casefold()
                pre_target_tool = str(peek.get("targetTool") or "")
                pre_project_root = self._approval_project_root(dict(peek))
                pre_arguments = dict(ensure_dict(peek.get("arguments")))
                pre_session = dict(ensure_dict(peek.get("taskContext")) or peek)

        settled_recoveries: list[dict[str, Any]] = []
        ready_to_apply = pre_status in {"approved", "partial"}
        if ready_to_apply and pre_target_tool == "vrcforge_restore_checkpoint":
            stop_failure = self._ports.checkpoint.stop_shell_operation_for_restore(pre_arguments)
            if stop_failure:
                return stop_failure
        if ready_to_apply and pre_target_tool and pre_target_tool not in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS:
            settled_recoveries = self.reconcile_apply_recoveries_for_target(
                project_root=pre_project_root,
                target_tool=pre_target_tool,
                arguments=pre_arguments,
                exclude_approval_id=approval_id,
            )

        lane_root = self._write_lane_root(pre_target_tool, pre_arguments)
        source = ensure_dict(pre_arguments.get("expectedSource")) if pre_target_tool == "vrcforge_handle_unity_editor_dialog" else {}
        parent_id = str(source.get("sourceApprovalId") or "")
        with self._project_write_lane(
            lane_root, parent_id, operation_id=approval_id, target_tool=pre_target_tool, session=pre_session,
            arguments=pre_arguments, approval=peek,
        ) as reservation, self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(approval_id) or self._load_approval_from_audit(approval_id)
            if reservation.cancelled:
                if automatic_mode and approval and approval.get("status") == "approved":
                    stopped = self._set_approval_status(approval_id, "cancelled")
                    return {**reservation.cancelled, "outcome": reservation.cancelled, "approval": stopped["approval"]}
                return reservation.cancelled
            if not approval:
                if self._reconcile_unrecoverable_linked_approval(approval_id):
                    raise AgentGatewayError(
                        "Approval could not be recovered after the runtime restarted; the linked goal now needs review.",
                        status_code=409,
                    )
                raise AgentGatewayError(f"Approval was not found: {approval_id}", status_code=404)

            approval = self._refresh_approval_expiry(approval)
            approval_status = str(approval.get("status") or "").strip().casefold()
            if approval_status == "applied":
                cached_receipt = approval.get("lastExecutionReceipt")
                if isinstance(cached_receipt, Mapping):
                    return copy.deepcopy(dict(cached_receipt))
                prev_outcome = ensure_dict(approval.get("completionOutcome"))
                prev_status = str(prev_outcome.get("status") or "").strip().casefold()
                mapped_status = prev_status if prev_status in WRITE_STATUS_SET else "done"
                clean_approval = {k: v for k, v in approval.items() if k != "lastExecutionReceipt"}
                return {
                    "status": mapped_status,
                    "approval": clean_approval,
                    "outcome": prev_outcome,
                    **({"executionId": approval["executionId"]} if approval.get("executionId") else {}),
                }
            if approval_status not in {"approved", "partial"}:
                if approval_status == "rejected":
                    mapped_status = "denied"
                elif approval_status in {"pending", "awaiting_approval"}:
                    mapped_status = "awaiting_approval"
                else:
                    mapped_status = "not_executed"
                return {
                    "status": mapped_status,
                    "reason": f"approval_status_{approval_status or 'unknown'}",
                    "approval": approval,
                    "message": "Approval is not approved yet.",
                }
            resuming_partial = approval_status == "partial"
            if resuming_partial:
                from unity_import_recovery import completed_import_readback_job

                if completed_import_readback_job(approval.get("resultSummary")):
                    raise AgentGatewayError("Unity already completed this import. Recheck its existing job instead of retrying the import.",
                                            status_code=409)
            existing_checkpoint = (
                copy.deepcopy(approval["checkpoint"])
                if resuming_partial and isinstance(approval.get("checkpoint"), Mapping)
                else None
            )
            plan_start_index = (
                int(ensure_dict(approval.get("planProgress")).get("nextStepIndex") or 0)
                if resuming_partial
                else 0
            )

            target_tool = str(approval.get("targetTool") or "")
            if target_tool == "vrcforge_shell_execute":
                write_handler = AgentWriteHandler(
                    "vrcforge_shell_execute",
                    "Execute an approved high-risk shell command.",
                    "high",
                    self._ports.shell_execute_payload,
                )
            elif target_tool.startswith("mcp__") and self._ports.mcp_tools:
                write_handler = self._ports.mcp_tools.write_handler(target_tool, ensure_dict(approval.get("taskContext")))
            else:
                write_handler = self._ports.state.write_handlers.get(target_tool)
            if not write_handler:
                raise AgentGatewayError(f"Write target is no longer available: {target_tool}", status_code=404)

            if target_tool == "vrcforge_execute_transaction":
                steps = self._authorize_steps(approval["arguments"], self._ports.ensure_config(), context=approval.get("taskContext"))
                check_current_group(approval, steps)
            project_root = self._approval_project_root(approval)
            project_lock_key, project_lock_acquired = reservation.key, reservation.acquired
            if (lane_root and not project_lock_key or target_tool != pre_target_tool
                    or ensure_dict(approval.get("arguments")) != pre_arguments):
                raise AgentGatewayError("Approval changed before its project lane was acquired. Retry the approval.", status_code=409)

            execution_id = f"exec_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}"
            native_context = ensure_dict(approval.get("taskContext"))
            apply_started_at = utc_now_iso()
            call_trace = {
                "toolCallId": native_context.get("_nativeCallId") or None,
                "modelReplyOrdinal": native_context.get("modelTurnsUsed") or None,
                "effect": "write",
                "startedAt": apply_started_at,
            }
            self._ports.state.in_flight_apply_writes[approval_id] = {
                "approvalId": approval_id,
                "executionId": execution_id,
                "targetTool": target_tool,
                "projectRoot": project_root,
                "projectLockKey": project_lock_key,
                "startedAt": apply_started_at,
            }
            try:
                approval["status"] = "applying"
                approval["executionId"] = execution_id
                self._ports.state.approvals[approval_id] = approval
                permission_context = self.permission_audit_context()
                self._ports.append_audit({"event": "approval_applying", "approval": approval,
                                          **call_trace, **permission_context})
                self._runtime_run_append(
                    {
                        "event": "approval_applying",
                        **apply_run_fields(approval, approval_id, target_tool, call_trace, permission_context),
                        "status": "applying",
                        "executionId": execution_id,
                    }
                )
                self._observe_apply_lifecycle("approval_started", approval)
                reservation.transferred = True
            except Exception as exc:  # noqa: BLE001 - restore a retryable approval on transition I/O failure.
                approval["status"] = "partial" if resuming_partial else "approved"
                approval.pop("executionId", None)
                self._ports.state.approvals[approval_id] = approval
                self._ports.state.in_flight_apply_writes.pop(approval_id, None)
                self._wake_waiting_writes(project_key=project_lock_key)
                try:
                    self._ports.append_audit(
                        {
                            "event": "approval_apply_transition_failed",
                            "approval": approval,
                            "approvalId": approval_id,
                            "targetTool": target_tool,
                            "error": str(exc),
                        }
                    )
                except Exception:  # noqa: BLE001 - the original failure may be the audit sink itself.
                    pass
                raise AgentGatewayError(f"Could not start approved write: {exc}", status_code=500) from exc

        checkpoint: dict[str, Any] | None = existing_checkpoint
        skip_info: dict[str, Any] = {}
        recovery: dict[str, Any] | None = None
        plan_progress: dict[str, Any] = {}
        transaction_plan = None
        no_write_conflict = False
        core_call_audits: list[dict[str, Any]] = []
        request_trace: dict[str, Any] | None = None
        result: Any = None
        completion_outcome: dict[str, Any] = {}
        task_completion: dict[str, Any] | None = None
        verification_baseline: dict[str, Any] = {}
        failure_layer = "approval_transaction"
        shell_owns_lane = False
        capture_pending = False
        try:
            user_constraints = self._ports.read_user_constraints()
            arguments = self._inject_user_constraints_for_apply(
                ensure_dict(approval.get("arguments") or {}),
                user_constraints,
            )
            if not lane_root:
                self._check_transaction_conflict(target_tool, arguments, project_root, approval=approval)
            current_config = self._ports.ensure_config()
            if automatic_mode:
                self._check_automatic_dispatch(target_tool, arguments, approval, automatic_mode, current_config)
            if target_tool == groups.NAME and "members" in arguments["_authoring"]:
                group_plan.revalidate(self._ports, approval, build_approved_unity_execution_plan)
            handler_arguments_digest = stable_hash(
                json.dumps(
                    arguments,
                    ensure_ascii=True,
                    sort_keys=True,
                    separators=(",", ":"),
                )
            )
            if write_handler.verification_prepare_handler is not None:
                # The pre-write verifier must finish before a recovery record
                # claims that handler execution may have mutated the project.
                # A failed/unstable baseline is therefore a clean no-write
                # failure, not an interrupted apply that blocks later writes.
                failure_layer = "completion_verification_baseline"
                verification_baseline = transaction_dispatch.verify_before_write(
                    write_handler.verification_prepare_handler, arguments,
                )
            failure_layer = "checkpoint"
            classification = ensure_dict(arguments.get("classification_snapshot"))
            task_context = ensure_dict(approval.get("taskContext"))
            checkpoint_user_skip = checkpoint_skip_matches(
                task_context.get("checkpointUserPolicy"),
                {**task_context, "operationId": approval.get("operationId")},
                tool=target_tool,
                arguments=ensure_dict(approval.get("arguments")),
            )
            if checkpoint_user_skip and self._ports.session_checkpoint_choice is not None:
                current_choice = self._ports.session_checkpoint_choice(str(task_context.get("sessionId") or ""))
                if current_choice and current_choice.get("mode") == "require":
                    checkpoint_user_skip = False
                    task_context.pop("checkpointUserPolicy", None)
                    approval["taskContext"] = task_context
            if task_context.get("_batchWrites") and (checkpoint_user_skip or not current_config.auto_checkpoints_enabled):
                raise _write_rejection(target_tool, "The group cannot run without its checkpoint.", 409)
            if checkpoint_user_skip:
                task_context["checkpointSkipApplied"] = True
                approval["taskContext"] = task_context
                self._ports.append_audit({
                    "event": "approval_checkpoint_skipped_by_user",
                    "checkpointSkipped": True,
                    "status": "skipped_by_user",
                    "source": "user_message",
                    "sourceQuote": str(ensure_dict(task_context.get("checkpointUserPolicy")).get("sourceQuote") or ""),
                    "sessionId": str(task_context.get("sessionId") or ""),
                    "turnId": str(task_context.get("turnId") or ""),
                    "clientTurnId": str(task_context.get("clientTurnId") or ""),
                    "projectRoot": str(task_context.get("projectRoot") or ""),
                    "tool": target_tool,
                    "operationId": approval["operationId"],
                    "rollbackAvailable": False,
                })
            # A chat's project may differ from the actual command's protection scope.
            host_shell = target_tool == "vrcforge_shell_execute" and classification.get("projectRoot") == ""
            requires_checkpoint = checkpoint is not None
            if checkpoint is None and target_tool not in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS and not checkpoint_user_skip and not (
                target_tool == "vrcforge_shell_execute"
                and (classification.get("readOnly") is True or host_shell)
            ):
                requires_checkpoint, skip_info = automatic_checkpoint(
                    write_handler, arguments, ensure_dict(approval.get("approvedUnityExecutionPlan")),
                    self._ports.state.write_handlers, enabled=current_config.auto_checkpoints_enabled,
                )

            def handler_starting():
                self._observe_apply_lifecycle("handler_starting", approval, checkpoint=checkpoint,
                                              arguments_digest=handler_arguments_digest)
                # Input can arrive during verification or checkpoint I/O. Recheck before
                # starting recovery ownership or handing any operation to its writer.
                if automatic_mode:
                    check_write_input(self._ports, target_tool, task_context or self._ports.runtime_turn_context())

            # Chat repair and skill mutations need their writer locks even when
            # the user turns backups off. Other writes release storage before Core I/O.
            with ExitStack() as writers:
                if target_tool == PROJECT_CHAT_CHECKPOINT_TARGET:
                    writers.enter_context(self._ports.checkpoint.project_storage_scope(project_root))
                    writers.enter_context(self._ports.checkpoint.project_chat_checkpoint_lock())
                elif target_tool in LOCAL_STATE_CHECKPOINT_TARGETS:
                    if not self._ports.state.skill_package_write_lock_bound:
                        raise AgentGatewayError(
                            "Local-state approved writes require the shared skill-package lock.",
                            status_code=503, operation_kind="write", failure_layer="checkpoint",
                            failure_phase="before_write_handler", tool_routing_started=False,
                            mutation_started=False, committed=False,
                        )
                    writers.enter_context(self._ports.state.checkpoint_storage_lock)
                    writers.enter_context(self._ports.state.skill_package_write_lock)
                    writers.enter_context(self._ports.skills.write_lock)

                # Preparation failures must not recapture a previous attempt's checkpoint.
                capture_pending = True
                if requires_checkpoint:
                    storage = (nullcontext() if target_tool == PROJECT_CHAT_CHECKPOINT_TARGET
                               or target_tool in LOCAL_STATE_CHECKPOINT_TARGETS
                               else self._ports.checkpoint.project_storage_scope(project_root))
                    with storage:
                        if checkpoint is None:
                            checkpoint = self._create_pre_write_checkpoint(approval, arguments)
                        if checkpoint is None:
                            checkpoint = {"ok": False, "blocking": True, "code": "checkpoint_unavailable",
                                          "error": "No rollback checkpoint was created. The write was not started."}
                        if checkpoint.get("ok") is not True:
                            approval["checkpoint"] = checkpoint
                            checkpoint["blocking"] = True
                            raise AgentGatewayError(str(checkpoint.get("error") or "Pre-write checkpoint failed."))
                        if checkpoint.get("checkpointStrategy") == "unity_undo":
                            checkpoint, requires_checkpoint = None, False
                            skip_info = unity_undo_receipt()
                        else:
                            approval["checkpoint"] = checkpoint
                            self._observe_apply_lifecycle("checkpoint_created", approval, checkpoint=checkpoint)
                            handler_starting()
                            if target_tool == groups.NAME:
                                capture_pending = False
                                transaction_plan, recovery, _ = transaction_dispatch.register(
                                    approval, arguments, checkpoint, approval.get("approvedUnityExecutionPlan"),
                                    validate_approved_unity_execution_plan, create_approved_unity_execution_plan,
                                    self._start_apply_recovery, self._ports.checkpoint.release_checkpoint,
                                    start_index=plan_start_index,
                                )
                                capture_pending = True
                            else:
                                recovery = self._start_apply_recovery(approval, arguments, checkpoint)
                if not checkpoint:
                    approval.update(skip_info)
                    call_trace.update(skip_info)
                    handler_starting()
                failure_layer = "approved_write_execution"
                if target_tool == "vrcforge_shell_execute" and (
                    (project_root and not host_shell and classification.get("readOnly") is not True)
                    or uses_shell_session(arguments, arguments.get("timeout_seconds"))
                ):
                    result = self._launch_approved_shell(
                        approval, arguments, checkpoint, recovery, call_trace, project_lock_key,
                    )
                    shell_owns_lane = True
                    return result
                signatures = engram.active.signatures(project_root, arguments) if engram.active else {}
                with (self._ports.resource_context_for_approval(approval), bind_runtime_core_write_settlement(),
                      capture_unity_mcp_core_call_audits() as core_call_audits):
                    result = self._call_write_handler(
                        write_handler,
                        target_tool,
                        approval_id,
                        checkpoint,
                        arguments,
                        handler_arguments_digest,
                        ensure_dict(approval.get("approvedUnityExecutionPlan")),
                        verification_baseline,
                        ensure_dict(approval.get("taskContext")),
                        checkpoint_required=requires_checkpoint or bool(task_context.get("_batchWrites")),
                        recovery=recovery,
                        approval=approval,
                        plan_start_index=plan_start_index,
                        plan_progress=plan_progress,
                        execution_plan=transaction_plan,
                    )
                    capture_pending = False
                    checkpoint = self._record_write_return(
                        checkpoint, result, recovery, approval,
                        undo_ctx={"signatures": signatures, "skip_receipt": skip_info, "call_trace": call_trace, "target_tool": target_tool,
                                  "arguments": arguments, "execution_id": execution_id,
                                  "operation_id": str(approval.get("operationId") or approval_id),
                                  "approval_id": approval_id, "project_root": project_root, "plan_progress": plan_progress},
                    )
                    # The approved Unity handler verifies the Play Mode connection in its finalizer.
                    deferred_entry = (not write_handler.requires_approved_execution_context
                                      and is_gesture_manager_entry_pending(target_tool, result))
                    if (write_handler.verification_finalize_handler is not None
                            and not deferred_entry
                            and (pending_execution_receipt(result) is None or target_tool == "vrcforge_observe_world_batch")
                            and not (target_tool == "vrcforge_start_runtime_observation"
                                     and str(ensure_dict(result).get("status") or "").casefold() == "pending")):
                        verification_arguments = dict(arguments)
                        verification_arguments.pop("_vrcforge_approved_execution", None)
                        result = write_handler.verification_finalize_handler(
                            verification_arguments, dict(verification_baseline), result,
                        )
            if core_call_audits:
                request_trace = {
                    "approvalId": approval_id,
                    "targetTool": target_tool,
                    "executionId": execution_id,
                    "unityCoreCallAudits": [dict(audit) for audit in core_call_audits],
                }
            result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
            if (
                int(plan_progress.get("totalCount") or 0) > 1
                and 0 < int(plan_progress.get("completedCount") or 0) < int(plan_progress.get("totalCount") or 0)
                and (
                    result_status == "partial"
                    or (
                        isinstance(result, Mapping)
                        and (
                            result.get("ok") is False
                            or result.get("isError") is True
                            or result_status in {"failed", "denied", "rolled_back", "rollback_failed"}
                        )
                    )
                )
            ):
                err_msg = ""
                if isinstance(result, Mapping):
                    err_val = result.get("error")
                    if isinstance(err_val, Mapping):
                        err_msg = str(err_val.get("message") or err_val.get("summary") or "")
                    elif isinstance(err_val, str):
                        err_msg = err_val
                    if not err_msg:
                        err_msg = str(result.get("summary") or result.get("message") or result.get("reason") or "")
                return self._partial_plan_result(
                    approval=approval,
                    approval_id=approval_id,
                    execution_id=execution_id,
                    target_tool=target_tool,
                    plan_progress=plan_progress,
                    checkpoint=checkpoint,
                    recovery=recovery,
                    raw_result=result,
                    error_message=err_msg,
                    request_trace=request_trace,
                    call_trace=call_trace,
                    permission_context=self.permission_audit_context(),
                )
            result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
            if isinstance(result, Mapping) and (
                result.get("ok") is False
                or result.get("isError") is True
                or result_status == "failed"
                or (result.get("ok") is not True and result_status in {"denied", "rolled_back", "rollback_failed"})
            ):
                failure_layer = str(result.get("failureLayer") or "write_handler")[:80]
                no_write_conflict = bool(
                    target_tool == PROJECT_CHAT_CHECKPOINT_TARGET
                    and result.get("status") == "conflict"
                    and result.get("changed") is False
                )
                if target_tool == "vrcforge_write_udonsharp_source" and result.get("sourceWriteConfirmed"):
                    checkpoint = self._finish_created_asset_checkpoint(checkpoint, result)
                raise _write_result_error(result, f"{target_tool} returned failure.", failure_layer)
            observation_pending = (
                target_tool == "vrcforge_start_runtime_observation"
                and isinstance(result, Mapping)
                and str(result.get("status") or "").casefold() == "pending"
            )
            domain_receipt = _domain_write_receipt(result)
            completion_outcome = ensure_dict(
                redact_sensitive(
                    normalize_agent_tool_result(
                        domain_receipt,
                        tool_name=target_tool,
                        write=True,
                    )
                )
            )
            completion_outcome["executionId"] = execution_id
            receipt_checkpoint_id = ensure_dict(checkpoint).get("id") or (
                ensure_dict(result).get("checkpointId") if target_tool == "vrcforge_restore_checkpoint" else ""
            )
            if receipt_checkpoint_id:
                completion_outcome["checkpointId"] = receipt_checkpoint_id
            task_completion = approval_completion(
                ensure_dict(approval.get("taskContext")),
                raw_result=result,
                outcome=completion_outcome,
            )
            if task_completion is not None:
                completion_outcome = ensure_dict(task_completion.get("outcome"))
            irreversible_fields: dict[str, Any] = {}
            if target_tool == "vrcforge_shell_execute" and classification.get("irreversible"):
                raw_notice = str(
                    ensure_dict(result).get("irreversibleNotice")
                    or (f"该操作不可撤回：{classification.get('irreversibleReason')}" if classification.get("irreversibleReason") else "该操作不可撤回。")
                ).strip()
                user_req_basis = str(classification.get("userRequestBasis") or "").strip()
                irreversible_fields = {
                    "irreversible": True,
                    "rollbackAvailable": False,
                    "irreversibleNotice": raw_notice,
                    "userRequestedIrreversible": bool(classification.get("userRequestedIrreversible")),
                    **({"userRequestBasis": user_req_basis} if user_req_basis else {}),
                }
                completion_outcome.update(irreversible_fields)
                summary_text = str(completion_outcome.get("summary") or "").strip()
                if "不可撤回" not in summary_text:
                    completion_outcome["summary"] = f"{summary_text} ({raw_notice})".strip() if summary_text else raw_notice
            if observation_pending:
                completion_outcome.update({
                    "mutationStarted": True,
                    "mutationApplied": True,
                    "persistenceState": "pending",
                })
            completion_status = str(completion_outcome.get("status") or "").strip().casefold()
            if completion_status in {"not_executed", "denied", "rolled_back", "rollback_failed"} or (
                completion_status == "unknown" and completion_outcome.get("error")
            ):
                failure_layer = "result_verification"
                raise _write_result_error(completion_outcome, "Write failed.", failure_layer)
            pending_execution = pending_execution_receipt(result)
            dispatch_invoked = bool(pending_execution and pending_execution.get("triggered") is True)
            job_pending = pending_execution is not None and not dispatch_invoked
            failure_layer = "checkpoint_finalize"
            checkpoint = self._finish_created_asset_checkpoint(checkpoint, result, pending=observation_pending or job_pending)
            if checkpoint:
                approval["checkpoint"] = checkpoint
            if recovery is not None:
                recovery["checkpoint"] = checkpoint
            failure_layer = "apply_lifecycle_observer"
            self._observe_apply_lifecycle(
                "handler_returned", approval, checkpoint=checkpoint, result=result
            )
            failure_layer = "approval_transaction_commit"
            with self._ports.state.shared_state_lock:
                approval["status"] = "applied"
                approval["appliedAt"] = utc_now_iso()
                approval.pop("planProgress", None)
                approval.pop("partialAt", None)
                approval.pop("error", None)
                approval["completionOutcome"] = completion_outcome
                if task_completion is not None:
                    approval["taskCompletion"] = task_completion
                if target_tool == "vrcforge_apply_parameter_optimization" and checkpoint and checkpoint.get("ok") is True:
                    witness = ensure_dict(ensure_dict(result).get("parameterRollbackWitness"))
                    if completion_status in {"done", "applied", "ok"} and witness:
                        approval["parameterRollbackWitness"] = witness
                approval["resultSummary"] = summarize_params(result if isinstance(result, dict) else {"result": result})
                self._ports.state.approvals[approval_id] = approval
                permission_context = self.permission_audit_context()
                applied_audit = {
                    "event": "approval_applied",
                    **call_trace,
                    "endedAt": approval.get("appliedAt") or utc_now_iso(),
                    "approval": approval,
                    "completionStatus": completion_status,
                    **permission_context,
                }
                native_context = ensure_dict(approval.get("taskContext"))
                native_snapshot = ensure_dict(native_context.get("_nativeConversation"))
                if native_context.get("_nativeCallId") and self._ports.native_result_observation is not None:
                    job_status = write_job_status(write_handler, pending_execution if job_pending and not automatic_mode else None,
                                                  extract_project_root(arguments), native_context.get("sessionId"))
                    # Keep the recoverable model result in the existing applied
                    # record, before returning to the interruptible runtime loop.
                    observation = self._ports.native_result_observation({
                        "kind": "write", "status": "executed", "tool": target_tool,
                        "actionId": native_context.get("actionId") or "",
                        "executionId": execution_id,
                        "checkpointId": receipt_checkpoint_id or "",
                        "result": result, "outcome": completion_outcome,
                        "taskCompletion": task_completion,
                        **({"jobStatusReceipt": job_status} if job_status else {}),
                    })
                    applied_audit["nativeResult"] = {
                        "sessionId": native_context.get("sessionId"),
                        "binding": native_snapshot.get("binding") or ensure_dict(native_context.get("_nativeConversationRef")).get("binding"),
                        "turnId": native_context.get("turnId"),
                        "callId": native_context["_nativeCallId"],
                        "content": native_write_receipt(native_context, [observation]),
                    }
                memory_evidence = self._ports.validated_memory_evidence_for_applied_write(
                    approval,
                    arguments,
                    result,
                )
                if memory_evidence is not None:
                    applied_audit["memoryEvidence"] = memory_evidence
                if request_trace is not None:
                    applied_audit["requestTrace"] = request_trace
                self._ports.append_audit(applied_audit)
                self._runtime_run_append(
                    {
                        "event": "approval_applied",
                        **apply_run_fields(approval, approval_id, target_tool, call_trace, permission_context),
                        "endedAt": approval.get("appliedAt") or utc_now_iso(),
                        "status": (
                            "needs_user_action"
                            if completion_status in {"awaiting_approval", "needs_user_action"}
                            else "applied" if completion_status == "done" else completion_status
                        ),
                        "transactionStatus": "applied",
                        "completionStatus": completion_status,
                        "chatToolResult": result,
                        "checkpointId": receipt_checkpoint_id or "",
                        "checkpointIds": [receipt_checkpoint_id] if receipt_checkpoint_id else [],
                        "resultSummary": approval.get("resultSummary") or "",
                    }
                )
            if recovery:
                self._finish_recovery_after_success(
                    recovery,
                    result=result,
                    dispatch_invoked=dispatch_invoked,
                    job_pending=job_pending,
                    gm_entry_pending=is_gesture_manager_entry_pending(target_tool, result),
                    completion_outcome=completion_outcome,
                )
            payload: dict[str, Any] = {
                "status": completion_status,
                "executionId": execution_id,
                "approval": approval,
                "result": result,
                "outcome": completion_outcome,
            }
            if target_tool == "vrcforge_restore_checkpoint" and ensure_dict(result).get("unityReloadPending") and result.get("recoveryId"):
                payload["recoveryId"] = result["recoveryId"]
            if settled_recoveries:
                payload["settledRecoveries"] = settled_recoveries
            if observation_pending:
                payload.update({
                    "mutationStarted": True,
                    "mutationApplied": True,
                })
            if task_completion is not None:
                payload["taskCompletion"] = task_completion
            if irreversible_fields:
                payload.update(irreversible_fields)
            if request_trace is not None:
                payload["requestTrace"] = request_trace
            if checkpoint:
                payload["checkpoint"] = checkpoint
            attach_scene_undo_receipt_fields(payload, skip_info)
            payload = _unify_write_payload(
                payload,
                completion_outcome,
                pending_execution=pending_execution,
                dispatch_invoked=dispatch_invoked,
                job_pending=job_pending,
                observation_pending=observation_pending,
            )
            final_payload = self._goal.attach_terminal_resolution(payload, approval)
            with self._ports.state.shared_state_lock:
                stored = dict(self._ports.state.approvals.get(approval_id, approval))
                stored["lastExecutionReceipt"] = copy.deepcopy(final_payload)
                self._ports.state.approvals[approval_id] = stored
            return final_payload
        except Exception as exc:  # noqa: BLE001
            if capture_pending and should_record_write_return_on_error(checkpoint, skip_info):
                checkpoint = self._record_write_return(
                    checkpoint, getattr(exc, "raw_result", None), recovery, approval,
                    undo_ctx={"skip_receipt": skip_info, "call_trace": call_trace, "target_tool": target_tool,
                              "arguments": arguments, "execution_id": execution_id,
                              "operation_id": str(approval.get("operationId") or approval_id),
                              "approval_id": approval_id, "project_root": project_root, "plan_progress": plan_progress},
                )
            elif (checkpoint or {}).get("status") == "pending_shell":
                if approval.get("shellSessionId"):
                    # The exact process callback owns the after-state once bound.
                    self._ports.checkpoint.release_checkpoint(checkpoint["id"])
                else:
                    checkpoint = self._ports.checkpoint.settle_shell_operation_checkpoint(checkpoint, launch_failed=True)
                    approval["checkpoint"] = checkpoint
                    if recovery is not None:
                        recovery["checkpoint"] = checkpoint
                    result = {"ok": False, "status": "not_executed", "mutationStarted": False, "error": str(exc)}
            if core_call_audits and request_trace is None:
                request_trace = {
                    "approvalId": approval_id,
                    "targetTool": target_tool,
                    "executionId": execution_id,
                    "unityCoreCallAudits": [dict(audit) for audit in core_call_audits],
                }
            if int(plan_progress.get("totalCount") or 0) > 1 and 0 < int(plan_progress.get("completedCount") or 0) < int(plan_progress.get("totalCount") or 0):
                return self._partial_plan_result(
                    approval=approval,
                    approval_id=approval_id,
                    execution_id=execution_id,
                    target_tool=target_tool,
                    plan_progress=plan_progress,
                    checkpoint=checkpoint,
                    recovery=recovery,
                    raw_result=result,
                    error_message=str(exc),
                    request_trace=request_trace,
                    call_trace=call_trace,
                    permission_context=self.permission_audit_context(),
                )
            failure_result = result
            if failure_result is None:
                checkpoint_failure = ensure_dict(checkpoint)
                if checkpoint_failure.get("ok") is False:
                    failure_result = checkpoint_failure_result(checkpoint_failure)
                elif isinstance(getattr(exc, "raw_result", None), Mapping):
                    failure_result = dict(exc.raw_result)
                else:
                    failure_result = {
                        "ok": False,
                        "status": "failed",
                        "error": str(exc),
                    }
            write_failure = _write_failure_facts(
                failure_result,
                failure_layer=failure_layer,
                verification_baseline=verification_baseline,
                checkpoint=ensure_dict(checkpoint),
                recovery=ensure_dict(recovery),
                no_write_conflict=no_write_conflict or (
                    target_tool == groups.NAME and checkpoint is not None and recovery is None
                ),
                exception=exc,
                core_call_audits=core_call_audits,
            )
            redacted_failure_result = redact_sensitive(
                dict(failure_result)
                if isinstance(failure_result, Mapping)
                else {"error": str(exc)}
            )
            completion_outcome = _reconcile_failure_outcome(
                failure_result,
                write_failure,
                fallback_summary=f"{target_tool} failed.",
            )
            completion_outcome["executionId"] = execution_id
            if checkpoint and checkpoint.get("id"):
                completion_outcome["checkpointId"] = checkpoint["id"]
            task_completion = approval_completion(
                ensure_dict(approval.get("taskContext")),
                raw_result=failure_result,
                outcome=completion_outcome,
            )
            with self._ports.state.shared_state_lock:
                approval["status"] = "failed"
                approval["failedAt"] = utc_now_iso()
                approval["error"] = str(exc)
                approval["completionOutcome"] = completion_outcome
                approval["writeFailure"] = write_failure
                approval["resultSummary"] = summarize_params(redacted_failure_result)
                if task_completion is not None:
                    approval["taskCompletion"] = task_completion
                self._ports.state.approvals[approval_id] = approval
                permission_context = self.permission_audit_context()
                failed_audit = {
                    "event": "approval_failed",
                    **call_trace,
                    "endedAt": approval.get("failedAt") or utc_now_iso(),
                    "approval": approval,
                    "writeFailure": write_failure,
                    **permission_context,
                }
                if request_trace is not None:
                    failed_audit["requestTrace"] = request_trace
                self._ports.append_audit(failed_audit)
                self._runtime_run_append(
                    {
                        "event": "approval_failed",
                        **apply_run_fields(approval, approval_id, target_tool, call_trace, permission_context),
                        "endedAt": approval.get("failedAt") or utc_now_iso(),
                        "status": "failed",
                        "checkpointId": ensure_dict(checkpoint).get("id") if checkpoint else "",
                        "checkpointIds": [ensure_dict(checkpoint).get("id")] if checkpoint and ensure_dict(checkpoint).get("id") else [],
                        "error": str(exc),
                        "writeFailure": write_failure,
                    }
                )
            if recovery:
                recovery = self._finish_recovery_after_failure(
                    recovery,
                    exc_text=str(exc),
                    failure_result=failure_result,
                    write_failure=write_failure,
                    no_write_conflict=no_write_conflict,
                )
            payload = {
                "status": completion_outcome["status"],
                "executionId": execution_id,
                "approval": approval,
                "result": redacted_failure_result,
                "error": str(exc),
                "outcome": completion_outcome,
                "writeFailure": write_failure,
            }
            if settled_recoveries:
                payload["settledRecoveries"] = settled_recoveries
            guidance = _unresolved_write_guidance(write_failure, ensure_dict(recovery))
            if groups.is_transaction(recovery) and self._is_unsettled_apply_recovery(recovery):
                guidance.update(recoveryId=recovery["id"], safeToRetry=False, restoreRequiresApproval=True)
            payload.update(guidance)
            completion_outcome.update(guidance)
            if task_completion is not None:
                payload["taskCompletion"] = task_completion
            if request_trace is not None:
                payload["requestTrace"] = request_trace
            if checkpoint:
                payload["checkpoint"] = checkpoint
            attach_scene_undo_receipt_fields(payload, skip_info)
            payload = _unify_write_payload(payload, completion_outcome)
            return self._goal.attach_terminal_resolution(payload, approval)
        finally:
            self.write_jobs.finish_footprint(checkpoint)
            if not shell_owns_lane:
                self._release_apply_lane(approval_id, project_lock_key if project_lock_acquired else "")

    def _release_apply_lane(self, approval_id: str, project_lock_key: str) -> None:
        with self._ports.state.shared_state_lock:
            owned = self._ports.state.in_flight_apply_writes.pop(approval_id, None)
            if owned and project_lock_key:
                self._release_project_write(project_lock_key)
            self._wake_waiting_writes(project_key=project_lock_key or None)

    def _launch_approved_shell(
        self, approval: dict[str, Any], arguments: dict[str, Any], checkpoint: dict[str, Any] | None,
        recovery: dict[str, Any] | None, call_trace: dict[str, Any], project_lock_key: str,
    ) -> dict[str, Any]:
        approval_id = approval["id"]
        checkpoint_id = str((checkpoint or {}).get("id") or "")
        terminal_receipt: dict[str, Any] = {}

        def started(session_id: str) -> None:
            nonlocal checkpoint
            if checkpoint:
                checkpoint = self._ports.checkpoint.bind_shell_operation_checkpoint(checkpoint, session_id)
            with self._ports.state.shared_state_lock:
                approval["shellSessionId"] = session_id
                if checkpoint:
                    approval["checkpoint"] = checkpoint
                self._ports.append_audit({"event": "approval_shell_session_bound", "approval": approval})

        def settled(event: dict[str, Any]) -> dict[str, Any]:
            nonlocal checkpoint
            try:
                raw = ensure_dict(event.get("result"))
                if checkpoint:
                    exec_ms = event.get("executeElapsedMs")
                    duration_s = raw.get("durationSeconds")
                    if exec_ms is None and isinstance(duration_s, (int, float)) and not isinstance(duration_s, bool):
                        exec_ms = float(duration_s) * 1000.0
                    checkpoint = self._ports.checkpoint.settle_shell_operation_checkpoint(
                        checkpoint, refresh=self.shell_asset_refresh_handler, execute_elapsed_ms=exec_ms,
                    )
                after_known = checkpoint is None or checkpoint.get("status") == "ready"
                snapshot = checkpoint or {}
                changes = ensure_dict(snapshot.get("shellStepChanges", snapshot.get("shellChanges")))
                directories = ensure_dict(snapshot.get("shellDirectories"))
                git_changed = bool(snapshot.get("shellGitChanged"))
                git_index_changed = bool(snapshot.get("shellGitIndexChanges"))
                mutated = bool(changes or directories or git_changed or git_index_changed)
                refresh = (checkpoint or {}).get("shellUnityRefresh")
                ok = (after_known and event.get("status") == "finished"
                      and not (event.get("cancelled") or event.get("timedOut") or event.get("terminationFailed"))
                      and raw.get("exitCode", event.get("exitCode")) == 0
                      and (refresh is None or refresh.get("ok") is True))
                classification_snapshot = ensure_dict(arguments.get("classification_snapshot"))
                irreversible_fields: dict[str, Any] = {}
                if classification_snapshot.get("irreversible"):
                    irreversible_reason = str(classification_snapshot.get("irreversibleReason") or "").strip()
                    user_req_basis = str(classification_snapshot.get("userRequestBasis") or "").strip()
                    irreversible_fields = {
                        "irreversible": True,
                        "rollbackAvailable": False,
                        "irreversibleNotice": (
                            f"该操作不可撤回：{irreversible_reason}" if irreversible_reason else "该操作不可撤回。"
                        ),
                        "userRequestedIrreversible": bool(classification_snapshot.get("userRequestedIrreversible")),
                        **({"userRequestBasis": user_req_basis} if user_req_basis else {}),
                    }
                result = {
                    **raw, "ok": ok, "status": "done" if ok else "failed",
                    "approvalId": approval_id, "shellSessionId": event.get("shellSessionId"),
                    **({"checkpointId": checkpoint_id, "shellChanges": changes, "changedFiles": sorted(changes),
                        "changedDirectories": sorted(directories),
                        **({"gitRefsChanged": True} if git_changed else {}),
                        **({"gitIndexChanged": True} if git_index_changed else {}),
                        "commitState": "committed" if mutated else "no_change" if after_known else "unknown",
                        "mutationStarted": True, "mutationApplied": mutated,
                        "readbackVerified": after_known, "readbackScope": "project_files",
                        "persistenceState": "persisted" if mutated else "unchanged" if after_known else "unknown"}
                       if checkpoint else {}),
                    **({"unityRefresh": refresh} if refresh is not None else {}),
                    **irreversible_fields,
                }
                if checkpoint and after_known and not mutated:
                    result["readbackEvidence"] = {"changedFiles": result["changedFiles"],
                                                  "changedDirectories": result["changedDirectories"]}
                meta_warnings = list(dict.fromkeys([*ensure_string_list(raw.get("metaWarnings")),
                                                     *ensure_string_list((checkpoint or {}).get("shellMetaWarnings"))]))
                if meta_warnings:
                    result["metaWarnings"] = meta_warnings
                if not after_known:
                    result["error"] = checkpoint.get("error") or "Shell after-state could not be verified."
                elif refresh is not None and refresh.get("ok") is not True:
                    result["error"] = refresh.get("error") or "Unity did not confirm the asset refresh."
                elif not ok and not result.get("error"):
                    result["error"] = "The Shell process did not complete successfully. Inspect its output and actual file changes."
                if ok and checkpoint is None:
                    result.setdefault("persistenceState", "not_applicable")
                outcome = normalize_agent_tool_result(
                    result, fallback_summary="Shell finished.", write=classification_snapshot.get("readOnly") is not True,
                    tool_name=str(approval.get("targetTool") or "vrcforge_shell_execute"),
                )
                outcome.update(executionId=approval["executionId"], checkpointId=checkpoint_id)
                context = ensure_dict(approval.get("taskContext"))
                task_completion = approval_completion(context, raw_result=result, outcome=outcome)
                if task_completion is not None:
                    outcome = ensure_dict(task_completion.get("outcome"))
                if irreversible_fields:
                    outcome.update(irreversible_fields)
                    summary_text = str(outcome.get("summary") or "").strip()
                    notice = irreversible_fields["irreversibleNotice"]
                    if "不可撤回" not in summary_text:
                        outcome["summary"] = f"{summary_text} ({notice})".strip() if summary_text else notice
                if recovery:
                    recovery["checkpoint"] = checkpoint
                    self._finish_apply_recovery(
                        recovery, status="done" if after_known and (ok or not mutated) else "needs_recovery",
                        resolution="shell_tree_settled", error=str(result.get("error") or ""),
                        result_summary=summarize_params(result), readback=refresh,
                    )
                with self._ports.state.shared_state_lock:
                    approval.update(status="applied", appliedAt=utc_now_iso(), completionOutcome=outcome,
                                    resultSummary=summarize_params(result))
                    if checkpoint:
                        approval["checkpoint"] = checkpoint
                    audit = {"event": "approval_applied", **call_trace, "approval": approval}
                    if context.get("_nativeCallId") and self._ports.native_result_observation is not None:
                        observation = self._ports.native_result_observation({
                            "kind": "write", "status": "executed", "tool": approval["targetTool"],
                            "actionId": context.get("actionId") or "", "executionId": approval["executionId"],
                            "checkpointId": checkpoint_id, "result": result, "outcome": outcome,
                        })
                        audit["nativeResult"] = {
                            "sessionId": context.get("sessionId"), "turnId": context.get("turnId"),
                            "binding": ensure_dict(context.get("_nativeConversation")).get("binding")
                            or ensure_dict(context.get("_nativeConversationRef")).get("binding"),
                            "callId": context["_nativeCallId"], "content": {"observations": [observation]},
                        }
                    self._ports.append_audit(audit)
                    self._runtime_run_append({
                        "event": "approval_applied", **call_trace, "endedAt": approval["appliedAt"],
                        "status": "applied" if ok else "failed", "transactionStatus": "applied",
                        "approvalIds": [approval_id], "approvalId": approval_id, "executionId": approval["executionId"],
                        "targetTool": approval["targetTool"], "projectRoot": self._approval_project_root(approval),
                        "checkpointId": checkpoint_id, "resultSummary": approval["resultSummary"], "chatToolResult": result,
                    })
                    terminal_receipt.update(status=result["status"], executionId=approval["executionId"],
                                            approval=redact_sensitive(dict(approval)), result=result, outcome=outcome,
                                            sessionId=event.get("shellSessionId"), ok=ok,
                                            **irreversible_fields)
                    if task_completion is not None:
                        terminal_receipt["taskCompletion"] = task_completion
                        event["taskCompletion"] = task_completion
                        event["executionId"] = approval["executionId"]
                    if checkpoint:
                        terminal_receipt["checkpoint"] = checkpoint
                    approval["lastExecutionReceipt"] = copy.deepcopy(terminal_receipt)
                return {key: value for key, value in result.items()
                        if key not in raw or key in {"status", "ok", "error", "metaWarnings"}}
            finally:
                self._release_apply_lane(approval_id, project_lock_key)

        execution = self._ports.shell_execute_payload(
            arguments, checkpoint_id=checkpoint_id, on_started=started,
            settle=settled, task_context=ensure_dict(approval.get("taskContext")),
        )
        with self._ports.state.shared_state_lock:
            # A yielded session owns delivery even if settlement raced this return.
            if execution.get("status") != "running":
                if terminal_receipt:
                    return copy.deepcopy(terminal_receipt)
                raise AgentGatewayError(str(execution.get("error") or "Shell did not return a durable terminal receipt."))
            return {**execution, "ok": True, "status": "running", "approval": redact_sensitive(dict(approval)),
                    **({"checkpoint": checkpoint, "checkpointId": checkpoint_id} if checkpoint else {})}

    def list_approvals(
        self,
        include_expired: bool = True,
        project_root: str = "",
        global_only: bool = False,
    ) -> list[dict[str, Any]]:
        normalized_project_root = normalize_filesystem_path(project_root) if project_root else ""

        def project_matches(approval: dict[str, Any]) -> bool:
            candidate = self._approval_project_root(approval)
            if global_only and not normalized_project_root:
                return not candidate
            if not normalized_project_root:
                return True
            if not candidate:
                return True
            return normalize_filesystem_path(candidate) == normalized_project_root

        with self._ports.state.shared_state_lock:
            waits = {t["id"]: {"waitingFor": list(t.get("waitingFor", []))} for t in self._waiting_writes}
            approvals = [
                {**self._refresh_approval_expiry(dict(item)), **waits.get(item.get("id"), {})}
                for item in self._ports.state.approvals.values()
                if project_matches(dict(item))
            ]
            if include_expired:
                return [
                    redact_sensitive(item)
                    for item in sorted(approvals, key=lambda item: str(item.get("createdAt") or ""), reverse=True)
                ]
            filtered = [
                item
                for item in sorted(approvals, key=lambda approval: str(approval.get("createdAt") or ""), reverse=True)
                if item.get("status") != "expired"
            ]
            return [redact_sensitive(item) for item in filtered]

    def find_pending_shell_approval(self, session_id: str, turn_id: str) -> dict[str, Any] | None:
        with self._ports.state.shared_state_lock:
            return next(
                (
                    copy.deepcopy(approval)
                    for approval in self._ports.state.approvals.values()
                    if approval.get("status") == "pending"
                    and approval.get("targetTool") == "vrcforge_shell_execute"
                    and approval.get("sessionId") == session_id
                    and approval.get("turnId") == turn_id
                ),
                None,
            )

    def create_shell_approval(self, request: ShellApprovalRequest) -> dict[str, Any]:
        task_context = approval_task_context(
            request.task_context,
            tool=request.target_tool,
            arguments=request.arguments,
        )
        if task_context is not None and isinstance(
            task_context.get("checkpointUserPolicy"), Mapping
        ):
            task_context["operationId"] = request.task_context.get("operationId")
            bound_policy = bind_approved_write(
                task_context.get("checkpointUserPolicy"),
                task_context,
                target_tool=request.target_tool,
                requested_arguments=ensure_dict(task_context.get("requestedArguments")),
                approved_arguments=request.arguments,
                approved_project_root=str(extract_project_root(request.arguments) or ""),
            )
            if bound_policy is None:
                task_context.pop("checkpointUserPolicy", None)
            else:
                task_context["checkpointUserPolicy"] = bound_policy
        return self._new_approval(
            agent_name=request.agent_name,
            target_tool=request.target_tool,
            arguments=request.arguments,
            reason=request.reason,
            preview=request.preview,
            risk_level=request.risk_level,
            user_constraints=request.user_constraints,
            requires_explicit_approval=request.requires_explicit_approval,
            explicit_approval_reason=request.explicit_approval_reason,
            goal_delivery_id=request.goal_delivery_id,
            task_context=task_context,
            saved_rule_scope=(
                {"category": SHELL_PREFIX_APPROVAL_CATEGORY, "prefix": list(request.saved_rule_scope)}
                if request.saved_rule_scope else None
            ),
        )

    def update_shell_approval_metadata(self, approval_id: str, metadata: dict[str, Any]) -> None:
        with self._ports.state.shared_state_lock:
            stored = self._ports.state.approvals.get(approval_id)
            if stored is not None:
                stored.update(metadata)

    def find_shell_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(approval_id)
            if approval:
                return copy.deepcopy(approval)
        return self._load_approval_from_audit(approval_id)

    def shell_completion_outcomes(
        self, session_id: str, task_id: str, pending: dict[str, tuple[str, str, str]], *, recover: bool = False,
    ) -> dict[str, dict[str, Any]]:
        """Read only the matching outcomes, never restore approvals or execution rights."""
        results = {}
        missing = set()

        def matched_outcome(approval_id, approval):
            context = ensure_dict(approval.get("taskContext"))
            outcome = ensure_dict(approval.get("completionOutcome"))
            action_id, execution_id, process_id = pending[approval_id]
            if (approval.get("status") != "applied" or approval.get("sessionId") != session_id
                    or approval.get("targetTool") != "vrcforge_shell_execute" or context.get("taskId") != task_id
                    or approval.get("id") != approval_id or context.get("actionId") != action_id
                    or not approval.get("executionId") or outcome.get("executionId") != approval["executionId"]):
                return None
            if execution_id or process_id:
                if (execution_id, process_id) == (approval["executionId"], approval.get("shellSessionId")):
                    return outcome
                return None
            # For a pre-dispatch approval only its final execution can identify the process.
            result = ensure_dict(approval.get("resultSummary"))
            if (not approval.get("shellSessionId") or result.get("shellSessionId") != approval["shellSessionId"]
                    or result.get("approvalId") != approval_id):
                return None
            if outcome.get("status") not in {"done", "ok"}:
                return outcome
            if (result.get("ok") is True and type(result.get("exitCode")) is int and result["exitCode"] == 0
                    and result.get("processTreeIdle") is True and result.get("readbackVerified") is True
                    and ensure_dict(outcome.get("verification")).get("state") == "passed"):
                changes = ensure_dict(ensure_dict(approval.get("checkpoint")).get("shellChanges"))
                created = [path for path, item in changes.items() if isinstance(item, dict)
                           and item.get("after") and "before" in item and item["before"] is None]
                references = {**ensure_dict(outcome.get("references")), "createdFiles": created}
                return {**outcome, "exitCode": result["exitCode"], "references": references}

        with self._ports.state.shared_state_lock:
            for approval_id, (action_id, _, _) in pending.items():
                approval = self._ports.state.approvals.get(approval_id)
                if approval is None:
                    missing.add(approval_id)
                elif outcome := matched_outcome(approval_id, approval):
                    results[action_id] = copy.deepcopy(outcome)
        if recover and missing:
            for event in iter_applied_events(self._ports.audit_log_path(), "vrcforge_shell_execute", session_id, task_id):
                approval = ensure_dict(event.get("approval"))
                approval_id = approval.get("id")
                if approval_id in missing and (outcome := matched_outcome(approval_id, approval)):
                    results[pending[approval_id][0]] = outcome
                    missing.remove(approval_id)
                    if not missing:
                        break
        return results

    def get_native_dialog_source_approval(self, approval_id: str) -> dict[str, Any] | None:
        """Return the active parent operation's existing checkpoint, never an old approval."""
        with self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(str(approval_id or ""))
            in_flight = self._ports.state.in_flight_apply_writes.get(str(approval_id or ""))
            if not isinstance(approval, Mapping) or approval.get("status") != "applying" or not isinstance(in_flight, Mapping):
                return None
            checkpoint = ensure_dict(approval.get("checkpoint"))
            # The approved parent may be blocked on this very dialog. Its archive is
            # durable, but its after-state cannot exist until the parent returns.
            if (not checkpoint.get("id") or not checkpoint.get("ok")
                    or checkpoint.get("status") not in {"ready", "pending_operation"}):
                return None
            return {
                "approved": True, "sourceApprovalId": str(approval_id),
                "projectPath": self._approval_project_root(dict(approval)),
                "checkpointReady": True, "checkpointId": str(checkpoint["id"]),
                "sourceTool": str(approval.get("targetTool") or ""),
                "operationId": str(in_flight.get("operationId") or approval_id),
            }

    def get_trusted_task_context(self, approval_id: str) -> dict[str, Any] | None:
        """Read one approval's persisted task context under the shared lock."""
        key = str(approval_id or "").strip()
        if not key:
            return None
        with self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(key)
            if not isinstance(approval, Mapping):
                return None
            task_context = approval.get("taskContext")
            if not isinstance(task_context, Mapping):
                return None
            return copy.deepcopy(dict(task_context))

    def approve(
        self,
        approval_id: str,
        *,
        expected_project_root: str = "",
        global_only: bool = False,
    ) -> dict[str, Any]:
        return self._set_approval_status(
            approval_id,
            "approved",
            expected_project_root=expected_project_root,
            global_only=global_only,
        )

    def approve_with_project_category_rule(
        self,
        approval_id: str,
        *,
        expected_project_root: str = "",
        global_only: bool = False,
    ) -> dict[str, Any]:
        """Persist one eligible project/category rule, then approve this item.

        The rule is intentionally created only through the human approval
        endpoint.  Automatic executions never create or widen remembered
        permissions, and every unsuitable write remains a normal pending item.
        """
        with self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(approval_id)
            if not approval:
                raise AgentGatewayError(f"Approval was not found: {approval_id}", status_code=404)
            self._ensure_approval_scope(
                approval,
                expected_project_root=expected_project_root,
                global_only=global_only,
            )
            approval = self._refresh_approval_expiry(approval)
            if approval.get("status") != "pending":
                return {"ok": False, "approval": redact_sensitive(dict(approval)), "message": f"Approval is {approval.get('status')}."}
            target_tool = str(approval.get("targetTool") or "")
            write_handler = self._ports.state.write_handlers.get(target_tool)
            config = self._ports.ensure_config()
            scope = ensure_dict(approval.get("_savedRuleScope")) if config.execution_mode == "approval" else {}
            if not scope and (write_handler is None or not write_handler_allows_future_category(write_handler, approval)):
                raise AgentGatewayError("This write target cannot be remembered for future approvals.", status_code=409)
            project_root = self._approval_project_root(approval)
            project_key = normalize_filesystem_path(project_root) if project_root else ""
            if not project_key:
                raise AgentGatewayError("A saved approval category requires an exact project root.", status_code=409)
            rule = {"projectRoot": project_key, **(scope or {"category": write_handler.approval_category})}
            if rule not in config.project_category_allow_rules:
                config.project_category_allow_rules.append(
                    rule
                )
                config.project_category_allow_rules = self._ports.normalize_project_category_allow_rules(
                    config.project_category_allow_rules
                )
                self._ports.save_config(config)
                self._ports.append_audit(
                    {
                        "event": "approval_scoped_rule_granted",
                        "approvalId": approval_id,
                        "targetTool": target_tool,
                        "projectRoot": project_key,
                        "category": rule["category"],
                    }
                )
            return self._set_approval_status(
                approval_id,
                "approved",
                expected_project_root=expected_project_root,
                global_only=global_only,
            )

    def reject(
        self,
        approval_id: str,
        *,
        expected_project_root: str = "",
        global_only: bool = False,
    ) -> dict[str, Any]:
        return self._set_approval_status(
            approval_id,
            "rejected",
            expected_project_root=expected_project_root,
            global_only=global_only,
        )

    @tool_interval("execute")
    def _call_write_handler(
        self,
        write_handler: AgentWriteHandler,
        target_tool: str,
        approval_id: str,
        checkpoint: dict[str, Any] | None,
        arguments: dict[str, Any],
        handler_arguments_digest: str,
        frozen_execution_plan: dict[str, Any],
        verification_baseline: dict[str, Any],
        task_context: dict[str, Any],
        recovery: dict[str, Any] | None = None,
        approval: Mapping[str, Any] | None = None,
        plan_start_index: int = 0,
        plan_progress: dict[str, Any] | None = None,
        checkpoint_required: bool = True,
        execution_plan=None,
    ) -> Any:
        if target_tool == groups.NAME and (recovery or {}).get("transactionOperation", {}).get("kind") == "supervised":
            return group_execution.dispatch(
                self._ports, approval, recovery, self._call_write_handler, _domain_write_receipt,
                build_approved_unity_execution_plan, validate_approved_unity_execution_plan, create_approved_unity_execution_plan,
            )
        handler_arguments = dict(arguments)
        handler_arguments.pop("_vrcforge_approved_execution", None)
        if not write_handler.requires_approved_execution_context:
            with progress_scope(target_tool, approval_id, approval, task_context), self._scan_mutation(
                extract_project_root(handler_arguments), target_tool, recovery
            ) as mutation:
                if target_tool == "vrcforge_restore_checkpoint":
                    with restore_authorization.applying(approval):
                        result = write_handler.handler(handler_arguments)
                else:
                    result = write_handler.handler(handler_arguments)
                mutation["outcome"] = _domain_write_receipt(result)
            return result
        if execution_plan is None:
            context = transaction_dispatch.approved_context(
                target_tool, approval_id, checkpoint, checkpoint_required, handler_arguments, task_context,
            )
            pending_setup = (target_tool == "vrcforge_add_outfit" and plan_start_index
                             and ensure_dict((approval or {}).get("planProgress")).get("pendingSetup"))
            execution_plan = transaction_dispatch.execution_plan(
                context, frozen_execution_plan, validate_approved_unity_execution_plan,
                create_approved_unity_execution_plan, start_index=plan_start_index + int(bool(pending_setup)),
            )
            project_root = context["projectRoot"]
        else:
            project_root = execution_plan.project_root
        if plan_start_index and target_tool == "vrcforge_add_outfit":
            execution_plan.pending_setup = copy.deepcopy(ensure_dict(ensure_dict((approval or {}).get("planProgress")).get("pendingSetup")))
            execution_plan.completed_receipts = copy.deepcopy(ensure_dict((approval or {}).get("planProgress")).get("receipts") or [])
        result: Any = None
        try:
            from prepared_outfit_import_workflow_service import bind_import_operation_journal
            journal_writer = self._prepare_import_operation_journal(
                recovery, {"id": approval_id, "targetTool": target_tool,
                           "taskContext": task_context, "approvedUnityExecutionPlan": frozen_execution_plan},
                handler_arguments, checkpoint=checkpoint,
            )
            with bind_approved_unity_execution(execution_plan), bind_import_operation_journal(journal_writer):
                with self._scan_mutation(project_root, target_tool, recovery) as mutation:
                    result = transaction_dispatch.dispatch(
                        target_tool, write_handler.handler, handler_arguments, execution_plan,
                        recovery, self._ports.checkpoint, journal_writer,
                    )
                    mutation["outcome"] = _domain_write_receipt(result)
        finally:
            if plan_progress is not None:
                plan_progress["completedCount"] = execution_plan.next_index
                if target_tool == "vrcforge_add_outfit" and isinstance(result, dict) and isinstance(result.get("steps"), list):
                    plan_progress["pendingSetup"] = ensure_dict(result.get("pendingSetup"))
                    plan_progress["receipts"] = result["steps"]
                    plan_progress["completedCount"] = len(result["steps"])
                if (target_tool == "vrcforge_import_outfit_package" and isinstance(result, dict)
                        and result.get("failureLayer") == "unitypackage_archive_preparation"):
                    # A terminal RPC can consume its transport claim even if staging
                    # failed before Unity received the package. Count settled imports.
                    plan_progress["completedCount"] = max(plan_start_index, len(result["unityImports"]))
                plan_progress["totalCount"] = execution_plan.call_count
                plan_progress["stepNames"] = [call.tool_name for call in execution_plan.calls]
        result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
        partial_stop = (
            execution_plan.call_count > 1
            and 0 < execution_plan.next_index < execution_plan.call_count
        )
        if (
            not execution_plan.consumed
            and not partial_stop
            and not (isinstance(result, Mapping) and (
                result.get("ok") is False
                or result_status in {"partial", "failed", "not_executed", "unknown", "denied"}
            ))
        ):
            raise AgentGatewayError(
                "The approved Unity execution plan was not consumed exactly.",
                status_code=409,
            )
        return result

    def _finish_created_asset_checkpoint(self, checkpoint: Any, result: Any, *, pending: bool = False) -> Any:
        if not isinstance(checkpoint, dict) or not checkpoint.get("assetFootprint"):
            return checkpoint
        receipt = _domain_write_receipt(result)
        console = result.get("consoleVerification") if isinstance(result, Mapping) else None
        verified = isinstance(receipt, Mapping) and receipt.get("verified") is True
        verified = verified or (isinstance(console, Mapping) and console.get("status") in {"passed", "verified"})
        # Script publication is complete even when compilation fails or is still pending.
        if (checkpoint.get("targetTool") == "vrcforge_write_udonsharp_source"
                and isinstance(receipt, Mapping) and receipt.get("sourceWriteConfirmed") is True):
            verified, pending = True, False
        elif (isinstance(receipt, Mapping) and receipt.get("schema") == "vrcforge.udonsharp.v1"
                and receipt.get("status") == "pending" and receipt.get("waitEnded")):
            # A stopped observer must not claim ownership of unfinished SDK output.
            return {**checkpoint, "postStatePending": True, "sdkOperationId": receipt["operationId"]}
        if pending and self.write_jobs.is_pending(checkpoint):
            return checkpoint
        if pending or not verified:
            raise AgentGatewayError("Created-asset checkpoint requires verified terminal write completion.", status_code=409)
        if "createdAssetPostState" in checkpoint or "afterStateError" in checkpoint:
            return checkpoint
        return self.write_jobs.capture(checkpoint, {"verified": True})

    def _record_write_return(self, checkpoint, result, recovery, approval=None, *, undo_ctx: Mapping[str, Any] | None = None):
        if ensure_dict((recovery or {}).get("checkpoint")).get("partialImportOwnership"):
            checkpoint = recovery["checkpoint"]
        ctx = undo_ctx or {}
        if engram.active is not None and ctx.get("signatures"):
            record = approval or {}
            arguments = ctx.get("arguments") or record.get("arguments") or {}
            engram.active.outcome(extract_project_root(arguments), record.get("targetTool") or ctx.get("target_tool"),
                                  arguments, _domain_write_receipt(result), ctx["signatures"])
        plan_progress = ctx.get("plan_progress")
        extra_sources = (
            plan_progress.get("receipts")
            if isinstance(plan_progress, Mapping) and isinstance(plan_progress.get("receipts"), list)
            else ()
        )
        if not checkpoint:
            skip_receipt = ctx.get("skip_receipt")
            if not isinstance(skip_receipt, dict) or skip_receipt.get("checkpointSkipReason") != "unity_undo":
                return checkpoint
            return record_unity_undo_scene_precision(
                result=result,
                domain_receipt=_domain_write_receipt(result),
                pending_receipt=pending_execution_receipt(result),
                skip_receipt=skip_receipt,
                approval=approval,
                call_trace=ctx.get("call_trace"),
                target_tool=str(ctx.get("target_tool") or ""),
                arguments=ctx.get("arguments"),
                execution_id=str(ctx.get("execution_id") or ""),
                operation_id=str(ctx.get("operation_id") or ""),
                approval_id=str(ctx.get("approval_id") or ""),
                project_root=ctx.get("project_root"),
                extra_sources=extra_sources,
                resolve_project_root=self._ports.checkpoint.resolve_checkpoint_project_root,
                create_checkpoint=self._ports.checkpoint.create_scene_precision_checkpoint,
                append_audit=self._ports.append_audit,
            )
        if recovery and recovery.get("transactionOperation"):
            # A timeout, cancellation or failed edit cannot confer ownership of current bytes.
            if checkpoint.get("status") == "pending_operation":
                self._ports.checkpoint.release_checkpoint(checkpoint["id"])
            if approval is not None:
                approval["checkpoint"] = recovery["checkpoint"]
            return recovery["checkpoint"]
        try:
            checkpoint = self._finish_operation_checkpoint(checkpoint, result, extra_sources=extra_sources)
        except Exception as exc:
            # Observation cannot change the writer's receipt or justify retrying the write.
            if checkpoint.get("status") == "pending_operation" and not self.write_jobs.is_pending(checkpoint):
                self._ports.checkpoint.release_checkpoint(checkpoint["id"])
            checkpoint = {**checkpoint, "afterStateError": str(exc)}
        if checkpoint:
            if recovery is not None:
                recovery["checkpoint"] = checkpoint
            if approval is not None:
                approval["checkpoint"] = checkpoint
        return checkpoint

    def _finish_operation_checkpoint(self, checkpoint: Any, result: Any, *, extra_sources: Any = ()) -> Any:
        if isinstance(checkpoint, dict) and (checkpoint.get("restoreMode") == "operation" or checkpoint.get("assetFootprint")):
            receipt = ensure_dict(_domain_write_receipt(result))
            if checkpoint.get("postStatePending") or (receipt.get("schema") == "vrcforge.udonsharp.v1"
                    and receipt.get("status") == "pending" and receipt.get("waitEnded")
                    and not receipt.get("sourceWriteConfirmed")):
                return checkpoint
            writer = self._ports.state.write_handlers.get(checkpoint.get("targetTool"))
            if not receipt.get("sourceWriteConfirmed") and self.write_jobs.defer(checkpoint, result, writer):
                return checkpoint
            return self.write_jobs.capture(checkpoint, receipt)
        if not isinstance(checkpoint, dict) or checkpoint.get("strategy") != "scene_precision":
            return checkpoint
        from unity_mcp_core_client import get_cached_session_token

        fallback_token = str(
            checkpoint.get("sessionToken")
            or checkpoint.get("coreInstanceId")
            or get_cached_session_token(str(checkpoint.get("projectRoot") or ""))
            or ""
        ).strip()
        evidence = collect_scene_journal_evidence(
            result,
            fallback_session_token=fallback_token,
            fallback_scene_path=str(checkpoint.get("scenePath") or ""),
            fallback_scene_guid=str(checkpoint.get("sceneGuid") or ""),
            extra_sources=extra_sources,
        )
        if evidence["journalIds"]:
            updated = {
                **checkpoint,
                "status": "ready",
                "journalBound": True,
                "sceneMutationJournalId": evidence["journalIds"][-1],
                "sceneMutationJournalIds": evidence["journalIds"],
                "sessionToken": evidence["sessionToken"],
                "coreInstanceId": evidence["sessionToken"],
                "scenePath": evidence["scenePath"],
                "boundAt": utc_now_iso(),
            }
            if evidence["sceneGuid"] and not updated.get("sceneGuid"):
                updated["sceneGuid"] = evidence["sceneGuid"]
            updated.pop("expiresAt", None)
            self._ports.checkpoint.append_checkpoint(updated)
            return updated
        receipt = _domain_write_receipt(result)
        if (
            isinstance(receipt, Mapping)
            and receipt.get("changed") is False
            and receipt.get("mutationStarted") is False
            and pending_execution_receipt(result) is None
        ):
            updated = {
                **checkpoint,
                "status": "ready",
                "noOp": True,
                "journalBound": False,
                "boundAt": utc_now_iso(),
            }
            updated.pop("expiresAt", None)
            self._ports.checkpoint.append_checkpoint(updated)
            return updated
        return checkpoint

    @tool_interval("checkpoint")
    def _create_pre_write_checkpoint(self, approval: dict[str, Any], arguments: dict[str, Any]) -> dict[str, Any] | None:
        root = None if approval.get("targetTool") in LOCAL_STATE_CHECKPOINT_TARGETS else self._ports.checkpoint.resolve_checkpoint_project_root(arguments)
        from backend.approval.snapshot_store import snapshot_cancellation

        context = approval.get("taskContext") or self._ports.runtime_turn_context() or {}
        cancelled = self._ports.runtime_cancel_requested

        def stopped():
            return cancelled and context.get("sessionId") and cancelled(
                session_id=context["sessionId"], turn_id=context.get("turnId") or "",
                client_turn_id=context.get("clientTurnId") or "",
            )

        with self._ports.checkpoint.project_storage_scope(root), snapshot_cancellation(stopped):
            return self._create_pre_write_checkpoint_locked(approval, arguments)

    def create_manual_project_checkpoint(self, arguments: dict[str, Any], *, desktop_action_id: str = "") -> dict[str, Any]:
        """Create an explicitly requested full project archive through the existing store."""

        values = arguments if isinstance(arguments, dict) else {}
        raw_root = str(values.get("projectPath") or values.get("projectRoot") or "").strip()
        if not raw_root:
            return {"ok": False, "status": "failed", "error": "projectPath is required to create a project checkpoint."}
        try:
            project_root = Path(raw_root).expanduser().resolve()
        except (OSError, RuntimeError) as exc:
            return {"ok": False, "status": "failed", "error": f"Project path could not be resolved: {exc}"}

        target_tool = "vrcforge_create_project_checkpoint"
        record = {
            "schema": CHECKPOINT_RECORD_SCHEMA,
            "id": f"ckpt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}",
            "createdAt": utc_now_iso(),
            "targetTool": target_tool,
            "status": "unavailable",
            "projectRoot": str(project_root),
            "manual": not desktop_action_id,
        }
        if desktop_action_id:
            record.update(targetTool="vrcforge_agent_desktop_action", operationId=desktop_action_id,
                          executionId=desktop_action_id, restoreMode="operation")
        with self._ports.checkpoint.project_storage_scope(project_root):
            if not is_unity_project_root(project_root):
                record.update(
                    ok=False,
                    blocking=True,
                    status="failed",
                    error="Resolved checkpoint root is not a Unity project.",
                )
                self._ports.checkpoint.append_checkpoint(record)
                return record
            # An explicit backup request always creates a checkpoint, independent
            # of the session's automatic pre-write checkpoint choice. It uses
            # the existing disk archive/restore implementation and needs no
            # synthetic approval, live Editor binding, or second checkpoint.
            archive = self._ports.checkpoint.create_archive_checkpoint(project_root, record)
            if archive.get("ok") is True:
                if desktop_action_id:
                    return {**archive, "checkpointId": archive["id"]}
                return {
                    **archive, "checkpointId": archive["id"], "committed": True,
                    "status": "done", "checkpointStatus": archive["status"],
                    "commitState": "committed", "persistenceState": "persisted",
                    "readback": {"checkpointId": archive["id"], "archiveBytes": archive["archiveBytes"]},
                }
            return archive

    def _create_pre_write_checkpoint_locked(
        self,
        approval: dict[str, Any],
        arguments: dict[str, Any],
    ) -> dict[str, Any] | None:
        target_tool = str(approval.get("targetTool") or "")
        if not target_tool or target_tool in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS:
            return None
        checkpoint_id = f"ckpt_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
        base_record = {
            "schema": CHECKPOINT_RECORD_SCHEMA,
            "id": checkpoint_id,
            "createdAt": utc_now_iso(),
            "approvalId": str(approval.get("id") or ""),
            "operationId": str(approval.get("operationId") or approval.get("id") or ""),
            **({"executionId": approval["executionId"]} if approval.get("executionId") else {}),
            "executionTarget": ensure_dict(arguments.get("executionTarget")),
            "targetTool": target_tool,
            "status": "unavailable",
        }
        for key in (
            "operationId",
            "executionTargetDigest",
            "toolDefinitionDigest",
        ):
            value = str(approval.get(key) or "").strip()
            if value:
                base_record[key] = value
        if target_tool in LOCAL_STATE_CHECKPOINT_TARGETS:
            return self._ports.checkpoint.create_local_state_checkpoint(base_record)
        project_root = self._ports.checkpoint.resolve_checkpoint_project_root(arguments)
        if project_root is None:
            record = {
                **base_record,
                "ok": False,
                "blocking": True,
                "status": "failed",
                "error": "No Unity project root was available for checkpointing.",
            }
            self._ports.checkpoint.append_checkpoint(record)
            return record
        project_root = project_root.resolve()
        record = {**base_record, "projectRoot": str(project_root)}
        archive_files = _existing_checkpoint_archive_files(project_root, target_tool, arguments)
        if not is_unity_project_root(project_root):
            record.update(
                {
                    "ok": False,
                    "blocking": True,
                    "status": "failed",
                    "error": "Resolved checkpoint root is not a Unity project.",
                }
            )
            self._ports.checkpoint.append_checkpoint(record)
            return record
        if target_tool == PROJECT_CHAT_CHECKPOINT_TARGET:
            record["expectedSourceDigest"] = str(arguments.get("expectedDigest") or "").strip().lower()
            return self._ports.checkpoint.create_project_chat_checkpoint(project_root, record)
        if target_tool == "vrcforge_shell_execute":
            return self._ports.checkpoint.create_shell_operation_checkpoint(project_root, record)

        write_handler = self._ports.state.write_handlers.get(target_tool)
        dedicated_checkpoint_prepare = write_handler.checkpoint_prepare_handler if write_handler is not None else None
        closed_project_check = write_handler.closed_project_archive_check if write_handler else None
        if closed_project_check and closed_project_check(project_root):
            # Package resolution can replace ignored or untracked embedded packages and legacy Assets.
            # Capture the whole disk scope even when the enclosing Git worktree appears clean.
            record["restoreMode"] = "operation"
            record["archiveScopeReason"] = "host_write_to_closed_project"
            return self._ports.checkpoint.create_archive_checkpoint(project_root, record)
        persist_scenes = self.checkpoint_scene_persist_handler
        # Previously prepared approvals retain the checkpoint side effects they disclosed.
        task_scope = (
            ensure_dict(approval.get("taskContext"))
            or ensure_dict(approval.get("writeAuthorization"))
            or self._ports.runtime_turn_context()
        )
        persists_whole_scene_baseline = (
            approval.get("executionId") and not archive_files
            and self._legacy_checkpoint_can_persist_scenes(target_tool, arguments, write_handler)
            and ("writeAuthorization" not in approval or approval["writeAuthorization"].get("checkpointSaveQuote")
                 or approval["writeAuthorization"].get("checkpointSaveOnApproval"))
            and not self._ports.runtime_scene_save_deferred(str(task_scope.get("sessionId") or ""), str(project_root))
        )
        if persists_whole_scene_baseline:
            cancel_requested = self._ports.runtime_cancel_requested

            def stopped() -> bool:
                return bool(cancel_requested and task_scope.get("sessionId") and cancel_requested(
                    session_id=task_scope["sessionId"], turn_id=task_scope.get("turnId") or "",
                    client_turn_id=task_scope.get("clientTurnId") or "",
                ))

            baseline: dict[str, Any] = {}
            was_stopped = stopped()
            if not was_stopped:
                try:
                    baseline = ensure_dict(persist_scenes(project_root, _checkpoint_scene_name(project_root, approval, arguments)))
                except Exception as exc:  # Preserve the Core/transport cause at the checkpoint gate.
                    baseline = {"ok": False, "code": "checkpoint_scene_save_failed", "error": str(exc)}
            record["unitySceneBaseline"] = baseline
            failure = baseline if baseline.get("ok") is not True else None
            if was_stopped or stopped():
                failure = {"code": "user_stop", "error": "The write was stopped before a checkpoint was created."}
            if failure is None:
                old_guid = ensure_dict(ensure_dict(arguments.get("executionTarget")).get("scene")).get("guid")
                for row in baseline.get("savedScenes") or []:
                    row = ensure_dict(row)
                    if old_guid and not row.get("oldPath") and row.get("oldGuid") == old_guid:
                        failure = {"code": "checkpoint_scene_preview_stale",
                                   "error": f"Saved the scene to '{row['path']}'. Preview the write again using this saved scene; the approved Untitled identity has changed."}
                        break
            if failure is not None:
                code = failure.get("code") or "checkpoint_scene_save_failed"
                error = failure.get("error") or "Unity could not save the open scenes for a rollback checkpoint."
                # Saving the baseline is separate from dispatching the requested tool.
                scene_evidence = {key: baseline[key] for key in (
                    "saved", "savedScenes", "failedScenePath", "mutationStarted",
                ) if key in baseline}
                record.update(ok=False, blocking=True, status="failed", code=code, error=error, unityPrepare={
                    "ok": False, "blocking": True, "code": code, "error": error,
                    "toolRoutingStarted": False, "mutationStarted": False,
                    "sceneBaseline": scene_evidence,
                })
                self._ports.checkpoint.append_checkpoint(record)
                return record
        if dedicated_checkpoint_prepare is not None:
            # Checkpoint preparation inspects state; it must never save editor changes.
            checkpoint_mutation = nullcontext({})
            with checkpoint_mutation as mutation:
                try:
                    prepare_result = ensure_dict(
                        dedicated_checkpoint_prepare(
                            project_root,
                            {
                                **dict(arguments),
                                "_checkpointTargetTool": target_tool,
                                **({"_checkpointApprovalPreview": {k: v for k, v in approval["preview"].items()
                                                                    if k != "engramFacts"}}
                                   if isinstance(approval.get("preview"), Mapping) else {}),
                            },
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - preserve the bounded cause for agent correction.
                    try:
                        import sys
                        import traceback
                        from diagnostic_privacy import redact_public_evidence

                        print(
                            "ERROR: checkpoint_preflight_exception " + json.dumps({
                                "exceptionType": type(exc).__name__,
                                "traceback": [redact_public_evidence(line) for line in traceback.format_exception(exc)],
                            }, ensure_ascii=True),
                            file=sys.stderr, flush=True,
                        )
                    except Exception:  # noqa: BLE001 - diagnostics must not alter the failed preflight.
                        pass
                    prepare_result = ensure_dict(redact_sensitive({
                        "ok": False,
                        **build_external_tool_error(
                            error=f"Checkpoint preflight raised {type(exc).__name__}: {exc}",
                            error_code=str(getattr(exc, "cause_code", "") or "checkpoint_preflight_exception"),
                            failure_layer="checkpoint_preflight",
                            failure_phase="prepare",
                            operation_kind="write", tool=target_tool,
                            tool_routing_started=False, mutation_started=False,
                            committed=False, commit_state="not_started", exception=exc,
                        ),
                        "diagnostics": {"exceptionType": type(exc).__name__, "message": str(exc)[:800]},
                        "nextAction": "Inspect the reported checkpoint preflight exception and correct its cause before retrying; the write handler has not run.",
                    }))
                mutation["outcome"] = prepare_result
            record["unityPrepare"] = prepare_result
            if not prepare_result.get("ok"):
                record.update(
                    {
                        "ok": False,
                        "blocking": True,
                        "status": "failed",
                        "error": str(
                            prepare_result.get("error")
                            or "The dedicated checkpoint preflight rejected the write."
                        ),
                    }
                )
                self._ports.checkpoint.append_checkpoint(record)
                return record
            if prepare_result.get("checkpointStrategy") == "unity_undo":
                # Core proved this specific edit only changes undoable scene state.
                # The preparation is not a checkpoint and has no recovery record.
                return prepare_result
            if "assetFootprint" in prepare_result:
                footprint = prepare_result.get("assetFootprint")
                if not isinstance(footprint, dict) or footprint.get("schema") != "vrcforge.asset_checkpoint_footprint.v1":
                    record.update(ok=False, blocking=True, status="failed", error="The prepared write has no authoritative asset footprint.")
                    self._ports.checkpoint.append_checkpoint(record)
                    return record
                for key in ("archiveFiles", "archiveAbsentFiles", "archiveAbsentDirectories"):
                    record[key] = footprint.get(key)
                record["assetFootprint"] = footprint
                record["archiveScopeReason"] = prepare_result.get("archiveScopeReason")
                return self._ports.checkpoint.create_archive_checkpoint(project_root, record)
            if prepare_result.get("checkpointStrategy") == "scene_precision":
                from unity_mcp_core_client import get_cached_session_token

                session_token = str(
                    prepare_result.get("sessionToken")
                    or get_cached_session_token(project_root)
                    or prepare_result.get("coreInstanceId")
                    or ensure_dict(ensure_dict(arguments.get("executionTarget")).get("editor")).get("coreInstanceId")
                    or ""
                ).strip()
                record["scenePath"] = str(prepare_result.get("scenePath") or "")
                record["sceneGuid"] = str(prepare_result.get("sceneGuid") or "")
                record["sessionToken"] = session_token
                record["coreInstanceId"] = session_token
                if "archiveScopeReason" in prepare_result:
                    record["archiveScopeReason"] = prepare_result.get("archiveScopeReason")
                return self._ports.checkpoint.create_scene_precision_checkpoint(project_root, record)
            if "archiveAssetPaths" in prepare_result:
                # Never accept an archive scope directly from caller arguments.
                archive_files = prepare_result.get("archiveAssetPaths")
                record["archiveScopeReason"] = prepare_result.get(
                    "archiveScopeReason", "full_project_prepared_scope_not_proven"
                )
        elif self._checkpoint_prepare_handler is not None:
            # Disk snapshot preparation never persists unsaved editor state.
            with nullcontext({}) as mutation:
                try:
                    prepare_result = ensure_dict(self._checkpoint_prepare_handler(project_root, checkpoint_files=archive_files) if archive_files else self._checkpoint_prepare_handler(project_root))
                except Exception as exc:  # noqa: BLE001
                    prepare_result = {"ok": False, "blocking": True, "error": str(exc)}
                mutation["outcome"] = prepare_result
            record["unityPrepare"] = prepare_result
            if not prepare_result.get("ok"):
                warning = str(prepare_result.get("error") or "Unity could not prepare a rollback checkpoint.")
                if prepare_result.get("blocking") is True or persists_whole_scene_baseline:
                    record.update(
                        {
                            "ok": False,
                            "blocking": True,
                            "status": "failed",
                            "code": str(
                                prepare_result.get("code")
                                or "unity_checkpoint_prepare_blocked"
                            ),
                            "error": warning,
                        }
                    )
                    self._ports.checkpoint.append_checkpoint(record)
                    return record
                record["unityPrepareWarning"] = warning
                record["warnings"] = [
                    *ensure_string_list(record.get("warnings")),
                    "Unity prepare checkpoint failed; using file-level checkpoint fallback.",
                ]

        if isinstance(archive_files, list) and archive_files and all(
            checkpoint_file_members(project_root, path)
            for path in archive_files
        ):
            record["archiveFiles"] = archive_files
        elif target_tool in {"vrcforge_manage_expression_menu", "vrcforge_set_renderer_material_slot"} and archive_files is not None:
            record["archiveScopeReason"] = "full_project_prepared_asset_scope_invalid"

        if archive_files and (dedicated_checkpoint_prepare is None or target_tool == "vrcforge_save_asset") and not record.get("archiveFiles"):
            record.update(ok=False, blocking=True, status="failed", error=(
                f"Cannot save the requested asset: its file or Unity .meta is missing or outside the project: {archive_files[0]}. Provide an existing Assets/... asset path."
                if target_tool == "vrcforge_save_asset" else "Exact checkpoint files changed after preparation."
            ))
            self._ports.checkpoint.append_checkpoint(record)
            return record
        if target_tool == "vrcforge_manual_adjustment_checkpoint":
            record.update(restoreMode="history", manual=True)
        else:
            record["restoreMode"] = "operation"
        return self._ports.checkpoint.create_archive_checkpoint(project_root, record)

    def has_in_flight_project_write(self) -> bool:
        """Return whether an approved project write is currently applying."""

        with self._ports.state.shared_state_lock:
            if self._ports.state.in_flight_apply_writes:
                return True
            return any(
                str(approval.get("status") or "").strip().casefold() == "applying"
                for approval in self._ports.state.approvals.values()
                if isinstance(approval, dict)
            )

    def next_checkpoint_job_poll(self):
        job = self.write_jobs.next_job()
        if job is None:
            return None

        def poll():
            token = job.checkpoint["id"]
            project_root = job.checkpoint["projectRoot"]
            if not self.try_acquire_background_project_read(token, project_root):
                return
            try:
                self.write_jobs.poll(job, self._recovery_readback_probe)
            except Exception as exc:  # A transient Unity disconnect cannot stop connection monitoring.
                self._ports.append_audit({"event": "checkpoint_job_read_failed", "checkpointId": token,
                                          "error": str(exc)})
            finally:
                self.release_background_project_read(token, project_root)
        return poll

    def try_acquire_background_project_read(self, token: str, project_root: str = "", yield_signal: threading.Event | None = None) -> bool:
        normalized = str(token or "").strip()
        if not normalized:
            return False
        key = self._project_lock_key(project_root)
        stored = f"{key}\x00{normalized}" if project_root else normalized
        with self._ports.state.shared_state_lock:
            lane = self._project_write_locks.get(key)
            if ((lane is not None and lane.locked()) or any(t["key"] == key for t in self._waiting_writes)
                    or self._project_has_in_flight_write(key) or self._project_has_background_read(key)):
                return False
            if yield_signal is not None:
                self._scan_yields[stored] = yield_signal
            self._ports.state.background_project_read_leases.add(stored)
            return True

    def release_background_project_read(self, token: str, project_root: str = "") -> bool:
        normalized = str(token or "").strip()
        if not normalized:
            return False
        stored = f"{self._project_lock_key(project_root)}\x00{normalized}" if project_root else normalized
        with self._ports.state.shared_state_lock:
            if stored not in self._ports.state.background_project_read_leases:
                return False
            self._scan_yields.pop(stored, None)
            self._ports.state.background_project_read_leases.remove(stored)
            self._wake_waiting_writes(project_key=stored.partition("\x00")[0] if project_root else "__global__")
            return True

    def _apply_recovery_blocks_writes(self, recovery: dict[str, Any]) -> bool:
        return False

    def _is_unsettled_apply_recovery(self, recovery: Mapping[str, Any]) -> bool:
        status = recovery.get("status")
        if (status == "partial" and recovery.get("resolution") == "partial_step_stopped_resumable"
                and recovery.get("importOperation")):
            from unity_import_recovery import completed_import_readback_job, import_readback_job_unavailable

            return (
                bool(completed_import_readback_job(recovery.get("resultSummary")))
                and not import_readback_job_unavailable(dict(recovery))
            )
        return status in APPLY_RECOVERY_ACTIVE_STATUSES or (
            status == "partial" and recovery.get("resolution") == "write_partial_failure"
        )

    def _enqueue_recovery_notice(self, recovery: Mapping[str, Any]) -> None:
        summary: dict[str, Any] = {
            "id": str(recovery.get("id") or ""),
            "targetTool": str(recovery.get("targetTool") or ""),
            "projectRoot": str(recovery.get("projectRoot") or ""),
            "status": str(recovery.get("status") or ""),
            "resolution": str(recovery.get("resolution") or ""),
            "affectedTargets": list(ensure_string_list(recovery.get("affectedTargets"))),
            "needsUserAttention": bool(recovery.get("needsUserAttention")),
        }
        for key in ("sessionId", "executionId", "what", "why", "next", "autoReconcileStatus", "autoReconcileReason", "readback", "unverifiedTargets"):
            if recovery.get(key) not in (None, "", []):
                summary[key] = copy.deepcopy(recovery[key])
        with self._settled_recovery_notices_lock:
            self._settled_recovery_notices.append(summary)
            if len(self._settled_recovery_notices) > 64:
                self._settled_recovery_notices = self._settled_recovery_notices[-64:]

    def peek_settled_recovery_notices(
        self,
        *,
        project_root: str = "",
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        project_key = self._project_lock_key(project_root) if project_root else ""
        with self._settled_recovery_notices_lock:
            return [
                copy.deepcopy(item)
                for item in self._settled_recovery_notices
                if (
                    not project_key
                    or self._entry_project_key(item) in {project_key, "__global__"}
                )
                and (
                    not session_id
                    or not item.get("sessionId")
                    or item.get("sessionId") == session_id
                )
            ]

    def consume_settled_recovery_notices(
        self,
        *,
        project_root: str = "",
        session_id: str = "",
    ) -> list[dict[str, Any]]:
        project_key = self._project_lock_key(project_root) if project_root else ""
        matched: list[dict[str, Any]] = []
        remaining: list[dict[str, Any]] = []
        with self._settled_recovery_notices_lock:
            for item in self._settled_recovery_notices:
                matches_project = not project_key or self._entry_project_key(item) in {project_key, "__global__"}
                matches_session = not session_id or not item.get("sessionId") or item.get("sessionId") == session_id
                if matches_project and matches_session:
                    matched.append(copy.deepcopy(item))
                else:
                    remaining.append(item)
            self._settled_recovery_notices = remaining
        return matched

    def _prepare_import_operation_journal(self, recovery, owner, arguments, *, checkpoint):
        """Persist one import's existing host-owned seal before either lane dispatches."""
        from unity_import_recovery import make_import_operation_journal, import_operation_journal_path
        if not isinstance(recovery, dict):
            return None
        journal = make_import_operation_journal(recovery, owner, arguments)
        if journal is None:
            return None
        journal_path = import_operation_journal_path(owner["id"], self._ports.audit_log_path())
        atomic_write_json(journal_path, journal)
        recovery["importOperation"] = {
            "schema": journal["schema"], "journalFile": journal_path.name,
        }
        recovery.update(self._ports.checkpoint.append_apply_recovery_entry(recovery))
        return import_progress_writer(journal_path, journal, checkpoint, recovery, self._ports.checkpoint.append_checkpoint)

    def _start_apply_recovery(
        self,
        approval: dict[str, Any],
        arguments: dict[str, Any],
        checkpoint: dict[str, Any],
        *,
        transaction_operation: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        target_tool = str(approval.get("targetTool") or "")
        recovery_id = f"recovery_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
        error_text = " ".join(
            str(value or "")
            for value in (
                approval.get("reason"),
                checkpoint.get("error"),
                arguments.get("error"),
                arguments.get("message"),
            )
        )
        task_ctx = ensure_dict(approval.get("taskContext"))
        session_id = str(task_ctx.get("sessionId") or approval.get("sessionId") or "").strip()
        project_root = str(checkpoint.get("projectRoot") or arguments.get("projectRoot") or arguments.get("project_root") or "")
        from project_lifecycle_service import read_project_creation_marker
        project_receipt_id, _ = read_project_creation_marker(project_root) if project_root else ("", "")
        restore_owner = (
            {"approvedAt": approval["approvedAt"], "checkpointId": checkpoint["id"],
             "taskContext": {key: task_ctx[key] for key in ("taskId", "sessionId", "projectRoot")}}
            if checkpoint.get("ok") is True and checkpoint.get("id") and target_tool != groups.NAME
            and self._same_approved_rollback_scope(approval, task_ctx, project_root) else None
        )
        readback_hint = _build_recovery_readback_hint(target_tool, arguments)
        affected_targets = _extract_recovery_affected_targets(target_tool, arguments)
        job_id = _extract_live_job_id(arguments, readback_hint)
        record = {
            "id": recovery_id,
            "status": "applying",
            "resolution": "",
            "createdAt": utc_now_iso(),
            "approvalId": str(approval.get("id") or ""),
            "operationId": str(approval.get("operationId") or approval.get("id") or ""),
            **({"executionId": approval["executionId"]} if approval.get("executionId") else {}),
            **({"sessionId": session_id} if session_id else {}),
            **({"jobId": job_id} if job_id else {}),
            "executionTarget": ensure_dict(arguments.get("executionTarget")),
            "targetTool": target_tool,
            "target": action_target(arguments),
            "affectedTargets": affected_targets,
            "readbackHint": readback_hint,
            "riskLevel": str(approval.get("riskLevel") or ""),
            "projectRoot": project_root,
            **({"projectReceiptId": project_receipt_id} if project_receipt_id else {}),
            "avatarPath": str(arguments.get("avatarPath") or arguments.get("avatar_path") or ""),
            "checkpointId": str(checkpoint.get("id") or ""),
            "checkpoint": checkpoint,
            **({"transactionOperation": transaction_operation} if transaction_operation is not None else {}),
            **({"restoreOwner": restore_owner} if restore_owner is not None else {}),
            "argumentsSummary": summarize_params(arguments),
            "incidentKind": self._ports.checkpoint.classify_apply_recovery_incident(error_text, target_tool),
            "restoreTool": "vrcforge_restore_checkpoint",
            "resolveTool": "vrcforge_resolve_interrupted_apply_recovery",
            "blockingWrites": False,
            "needsUserAttention": False,
            "restoreAttemptCount": 0,
            "restoreSafetyCheckpointId": "",
            "restoreSafetyCheckpointIds": [],
        }
        saved = self._ports.checkpoint.append_apply_recovery_entry(record)
        self._ports.append_audit({"event": "apply_recovery_started", "recovery": saved})
        self._notify_recovery_changed()
        return saved

    def _finish_apply_recovery(
        self,
        recovery: dict[str, Any],
        *,
        status: str,
        resolution: str,
        error: str = "",
        note: str = "",
        result_summary: dict[str, Any] | None = None,
        write_failure: dict[str, Any] | None = None,
        readback: dict[str, Any] | None = None,
        what: str = "",
        why: str = "",
        next_step: Any = "",
        needs_user_attention: bool | None = None,
        auto_reconcile_status: str = "",
        auto_reconcile_reason: str | None = None,
        job_id: str = "",
        expected: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        if status == "dismissed" and groups.is_transaction(recovery) and not groups.terminal(recovery):
            raise _write_rejection(recovery["targetTool"], groups.block_reason(recovery), 409)
        text = " ".join([str(error or ""), str(note or ""), str(recovery.get("targetTool") or "")])
        # incidentKind is the immutable first-failure classification.  Completion
        # and manual-resolution notes are state transitions, not new evidence;
        # never let them reclassify the original incident.
        incident_kind = str(recovery.get("incidentKind") or "").strip()
        if not incident_kind:
            incident_kind = self._ports.checkpoint.classify_apply_recovery_incident(
                text,
                str(recovery.get("targetTool") or ""),
            )
        record: dict[str, Any] = {
            "id": str(recovery.get("id") or ""),
            "createdAt": recovery.get("createdAt"),
            "status": status,
            "resolution": resolution,
            "approvalId": str(recovery.get("approvalId") or ""),
            "operationId": str(recovery.get("operationId") or recovery.get("approvalId") or ""),
            **({"executionId": recovery["executionId"]} if recovery.get("executionId") else {}),
            "executionTarget": ensure_dict(recovery.get("executionTarget")),
            "targetTool": str(recovery.get("targetTool") or ""),
            "projectRoot": str(recovery.get("projectRoot") or ""),
            "avatarPath": str(recovery.get("avatarPath") or ""),
            "checkpointId": str(recovery.get("checkpointId") or ""),
            "checkpoint": ensure_dict(recovery.get("checkpoint")),
            "incidentKind": incident_kind,
            "restoreTool": "vrcforge_restore_checkpoint",
            "resolveTool": "vrcforge_resolve_interrupted_apply_recovery",
            "blockingWrites": False,
        }
        for key in (
            "sessionId",
            "jobId",
            "target",
            # Keep the original bounded receipt on terminal/uncertain records.
            # A process restart must be able to re-probe an old recovery even
            # when the final append only carries status and readback fields.
            "argumentsSummary",
            "affectedTargets",
            "unverifiedTargets",
            "lastRecheck",
            "sceneSaveEvidence",
            "sceneSaved",
            "sceneVerified",
            "readbackHint",
            "restoreAttemptCount",
            "restoreSafetyCheckpointId",
            "restoreSafetyCheckpointIds",
            "restoreSafetyCheckpoint",
            "recoveryIncidentKey",
            "unityEvidenceReferences",
            "unityEvidenceWarnings",
            "importOperation",
            "transactionOperation",
            "projectReceiptId",
            "reminderDismissed",
            "reminderDismissedAt",
            "reminderDismissedNote",
            "importJobUnavailable",
            "needsUserAttention",
            "autoReconcileStatus",
            "autoReconcileReason",
            "readback",
            "what",
            "why",
            "next",
        ):
            if key in recovery:
                record[key] = recovery[key]
        latest_evidence = next((item for item in self._ports.checkpoint.active_apply_recoveries()
                                if item.get("id") == record["id"]), {})
        for key in ("unityEvidenceReferences", "unityEvidenceWarnings"):
            if key in latest_evidence:
                record[key] = latest_evidence[key]
        if job_id:
            record["jobId"] = job_id
        if result_summary is not None:
            record["resultSummary"] = result_summary
        unsettled = self._is_unsettled_apply_recovery(record)
        if not unsettled and recovery.get("unityReloadPending"):
            record["unityReloadPending"] = False
        if not unsettled and groups.is_transaction(record) and record.get("transactionOperation"):
            record["transactionOperation"] = dict(record["transactionOperation"])
            record["transactionOperation"].pop("restoreReadbackPending", None)
            if record.get("lastRecheck"):
                record["transactionObservation"] = record["lastRecheck"]
        record["resolvedAt"] = "" if unsettled else utc_now_iso()
        if needs_user_attention is not None:
            record["needsUserAttention"] = bool(needs_user_attention)
        elif not unsettled:
            record["needsUserAttention"] = False
        if record.get("reminderDismissed") is True or record.get("importJobUnavailable") is True:
            record["needsUserAttention"] = False
        if auto_reconcile_status:
            record["autoReconcileStatus"] = auto_reconcile_status
        if auto_reconcile_reason is not None:
            record["autoReconcileReason"] = auto_reconcile_reason
        if readback is not None:
            record["readback"] = readback
        if what:
            record["what"] = what
        if why:
            record["why"] = why
        if next_step:
            record["next"] = next_step
        if error:
            record["error"] = error
        if note:
            record["note"] = note
        if write_failure is not None:
            record["writeFailure"] = write_failure
        if auto_reconcile_status:
            self.write_jobs.reconcile(record, readback or {}, auto_reconcile_status)
        saved = (self._ports.checkpoint.append_apply_recovery_entry(record, expected=expected) if expected is not None
                 else self._ports.checkpoint.append_apply_recovery_entry(record))
        if saved is None:
            return None
        if not unsettled and saved.get("unityEvidenceReferences"):
            from checkpoint_unity_evidence import cleanup_recovery_evidence
            saved = self._ports.checkpoint.append_apply_recovery_entry({
                **saved,
                "unityEvidenceCleanup": cleanup_recovery_evidence(saved),
            })
        if saved.get("importOperation") and (
            status == "restored"
            or (status == "done" and resolution in {"write_completed", "write_completed_cleanup_pending"})
            or (status == "not_executed" and resolution == "confirmed_no_write")
        ):
            from unity_import_recovery import release_settled_outfit_sources

            try:
                source_cleanup = release_settled_outfit_sources(saved, self._ports.audit_log_path())
            except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
                source_cleanup = {"performed": False, "required": True, "errors": [str(exc)[:400]]}
            if source_cleanup is not None:
                saved = self._ports.checkpoint.append_apply_recovery_entry({**saved, "sourceCleanup": source_cleanup})
        elif saved.get("importOperation") and resolution == "verified_partial_import":
            from unity_import_recovery import release_verified_import_sources
            import tarfile

            try:
                source_cleanup = release_verified_import_sources(saved, self._ports.audit_log_path())
            except (OSError, ValueError, TypeError, KeyError, RuntimeError, tarfile.TarError) as exc:
                source_cleanup = {"performed": False, "required": True, "errors": [str(exc)[:400]]}
            saved = self._ports.checkpoint.append_apply_recovery_entry({**saved, "sourceCleanup": source_cleanup})
        self._ports.append_audit({"event": "apply_recovery_updated", "recovery": saved})
        self._notify_recovery_changed()
        return saved

    def _finish_recovery_after_success(
        self,
        recovery: dict[str, Any],
        *,
        result: Any,
        dispatch_invoked: bool = False,
        job_pending: bool = False,
        gm_entry_pending: bool = False,
        completion_outcome: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        status = (completion_outcome or {}).get("status") or "unknown"
        if gm_entry_pending:
            status, resolution = "pending", "write_pending"
        elif dispatch_invoked:
            status, resolution = "done", "dispatch_completed"
        elif job_pending:
            status, resolution = "done", "job_scheduled"
        else:
            resolution = {"done": "write_completed", "pending": "write_pending",
                          "partial": "write_partial_failure"}.get(status, "write_outcome_unconfirmed")
        summary_source = dict(completion_outcome) if isinstance(completion_outcome, Mapping) else (result if isinstance(result, dict) else {"result": result})
        return self._finish_apply_recovery(
            recovery,
            status=status,
            resolution=resolution,
            result_summary=summarize_params(summary_source),
            readback=ensure_dict(completion_outcome.get("readback")) if isinstance(completion_outcome, Mapping) and isinstance(completion_outcome.get("readback"), Mapping) else None,
            needs_user_attention=False,
        )

    def _finish_recovery_after_failure(
        self,
        recovery: dict[str, Any],
        *,
        exc_text: str,
        failure_result: Any,
        write_failure: Mapping[str, Any],
        no_write_conflict: bool = False,
    ) -> dict[str, Any]:
        confirmed_no_write = _confirmed_no_write_failure(write_failure)
        confirmed_rollback = confirmed_atomic_rollback_failure(failure_result, write_failure)
        cleanup_only = _temporary_cleanup_only_failure(write_failure)
        active_job_id = _failure_has_active_job(failure_result, write_failure)
        wf_status = str(write_failure.get("status") or "").strip().lower()
        if not wf_status and isinstance(failure_result, Mapping):
            wf_status = str(failure_result.get("status") or "").strip().lower()
        needs_user_attention = False
        if confirmed_no_write or wf_status == "not_executed":
            status = "not_executed"
            resolution = "no_write_snapshot_conflict" if no_write_conflict else "confirmed_no_write"
        elif wf_status == "denied":
            status = "denied"
            resolution = "write_denied"
        elif confirmed_rollback or wf_status == "rolled_back":
            status = "rolled_back"
            resolution = "confirmed_atomic_rollback"
        elif wf_status == "rollback_failed":
            status = "rollback_failed"
            resolution = "rollback_failed"
            needs_user_attention = True
        elif cleanup_only:
            status = "done"
            resolution = "write_completed_cleanup_pending"
        elif active_job_id or wf_status == "pending":
            status = "pending"
            resolution = "write_pending"
        elif wf_status == "partial":
            status = "partial"
            resolution = "write_partial_failure"
            failures = failure_result.get("assetSaveErrors") if isinstance(failure_result, Mapping) else None
            unattempted = failure_result.get("unattemptedAssets") if isinstance(failure_result, Mapping) else None
            rows = list(failures) if isinstance(failures, list) else []
            if isinstance(unattempted, list):
                rows.extend(row for row in unattempted if isinstance(row, Mapping)
                            and row.get("status") != "not_dirty")
            if rows:
                unverified = list(dict.fromkeys(
                    item["path"].strip() for item in rows if isinstance(item, Mapping)
                    and isinstance(item.get("path"), str) and item["path"].strip()
                ))
                if unverified:
                    recovery = {**recovery, "unverifiedTargets": unverified}
            scene_evidence = scene_save_receipt(failure_result)
            if scene_evidence:
                recovery = {**recovery, "sceneSaveEvidence": scene_evidence}
            if is_scene_save_recovery(recovery) and isinstance(failure_result, Mapping):
                for key in ("sceneSaved", "sceneVerified"):
                    if isinstance(failure_result.get(key), bool):
                        recovery = {**recovery, key: failure_result[key]}
        else:
            status = "unknown"
            resolution = "write_failed_after_checkpoint"
        return self._finish_apply_recovery(
            recovery,
            status=status,
            resolution=resolution,
            error=exc_text,
            result_summary=summarize_params(redact_sensitive(dict(failure_result) if isinstance(failure_result, Mapping) else {"error": exc_text})),
            write_failure=dict(write_failure),
            job_id=active_job_id,
            needs_user_attention=needs_user_attention,
        )

    def _resolve_apply_recoveries_for_checkpoint(
        self,
        checkpoint_id: str,
        *,
        resolution: str,
        restore_payload: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if not checkpoint_id:
            return []
        resolved: list[dict[str, Any]] = []
        payload = restore_payload if restore_payload is not None else {}
        checkpoint = ensure_dict(payload.get("checkpoint"))
        matching = [entry for entry in self._ports.checkpoint.active_apply_recoveries()
                    if entry.get("checkpointId") == checkpoint_id]
        if not matching and checkpoint.get("id") == checkpoint_id and checkpoint.get("transactionOperation"):
            matching.append(None)
        for recovery in matching:
            if payload.get("unityReloadPending") and recovery and not groups.is_transaction(recovery):
                pending = groups.pending_disk_restore(recovery, payload)
                self._ports.checkpoint.append_apply_recovery_entry(pending, expected=recovery)
                self._notify_recovery_changed()
                continue
            if recovery is None or groups.is_transaction(recovery):
                observation = groups.restore_observation(checkpoint, recovery, payload)
                if not payload.get("recoveryVerified"):
                    self._ports.checkpoint.append_apply_recovery_entry(observation, expected=recovery)
                    self._notify_recovery_changed()
                    continue
                if recovery is None:
                    continue
                recovery = observation
            resolved.append(
                self._finish_apply_recovery(
                    recovery,
                    status="restored",
                    resolution=resolution,
                    result_summary=summarize_params(restore_payload or {}),
                )
            )
        return resolved

    def reconcile_unitypackage_import_recovery(
        self, arguments: Mapping[str, Any], status: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Resolve only a host-witnessed, independently read-back single import."""
        from unity_import_recovery import verify_interrupted_package_import
        import tarfile

        project_root = extract_project_root(arguments)
        if (not project_root or str(arguments.get("jobId", arguments.get("job_id")) or "").strip().lower() != status.get("jobId")
                or status.get("ok") is not True or status.get("status") != "completed"):
            return []
        key, acquired = self._try_acquire_project_write(project_root)
        if not acquired:
            return []
        try:
            with self._ports.state.shared_state_lock:
                if self._project_has_in_flight_write(key):
                    return []
            resolved = []
            for recovery in self._ports.checkpoint.active_apply_recoveries():
                if (not recovery.get("importOperation") and recovery.get("targetTool") != "vrcforge_import_outfit_package"
                        or self._entry_project_key(recovery) != key):
                    continue
                job_id = _extract_live_job_id(recovery, recovery.get("resultSummary"))
                if job_id and job_id != status.get("jobId"):
                    continue
                try:
                    proof = verify_interrupted_package_import(
                        recovery, dict(status), audit_path=self._ports.audit_log_path(),
                        runtime_path=self._ports.audit_log_path().with_name("runtime-runs.jsonl"),
                    )
                except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError, tarfile.TarError) as exc:
                    self._ports.append_audit({"event": "unitypackage_import_recovery_not_reconciled",
                                              "recoveryId": recovery.get("id"), "reason": str(exc)[:400]})
                    continue
                saved = self._finish_apply_recovery(
                    recovery, status="partial", resolution="verified_partial_import", result_summary=proof, job_id=proof["jobId"],
                    note="The single package commit was independently verified. The original execution remains incomplete; refresh requires normal approval.",
                    readback=proof,
                    what="Verified partial UnityPackage import after interruption.",
                    why="Package assets were imported and verified on disk/Unity, while post-import workflow steps did not finish.",
                    next_step="Continue with refresh or remaining workflow steps if needed.",
                    needs_user_attention=False,
                    auto_reconcile_status="partial",
                    auto_reconcile_reason="",
                    expected=recovery,
                )
                if saved is None:
                    continue
                self._enqueue_recovery_notice(saved)
                resolved.append(saved)
            return resolved
        finally:
            self._release_project_write(key)

    def reconcile_gesture_manager_pending_recovery(
        self,
        arguments: Mapping[str, Any],
        status: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        """Close a scheduled GM entry recovery after an exact connected readback."""

        if (
            status.get("ok") is not True
            or status.get("error")
            or status.get("errorCode")
            or status.get("isPlayMode") is not True
            or status.get("enterPlayModePending") is not False
            or status.get("enterPlayModeErrorCode")
            or status.get("enterPlayModeError")
            or not isinstance(status.get("managers"), list)
        ):
            return []
        project_root = extract_project_root(arguments)
        execution_target = arguments.get("executionTarget")
        project_key = self._project_lock_key(project_root)
        avatar_path = str(
            arguments.get("avatar_path") or arguments.get("avatarPath") or ""
        ).strip("/")
        transition = status.get("playModeTransition")
        completed_target = (
            transition.get("completedExecutionTarget") if isinstance(transition, Mapping) else None
        )
        if not project_root or not avatar_path:
            return []
        if not any(
            isinstance(manager, Mapping)
            and str(manager.get("avatarPath") or "").strip("/") == avatar_path
            and manager.get("moduleConnected") is True
            for manager in status["managers"]
        ):
            return []
        resolved: list[dict[str, Any]] = []
        for recovery in self._ports.checkpoint.active_apply_recoveries():
            if str(recovery.get("targetTool") or "") != "vrcforge_gesture_manager_enter_play_mode":
                continue
            if str(recovery.get("status") or "") not in {"applying", "pending", "unknown"} or str(recovery.get("resolution") or "") != "write_pending":
                continue
            if self._entry_project_key(recovery) != project_key:
                continue
            recovery_avatar = str(recovery.get("avatarPath") or "").strip("/")
            if not recovery_avatar or recovery_avatar != avatar_path:
                continue
            pending_summary = recovery.get("resultSummary")
            if not isinstance(pending_summary, Mapping) or not (
                pending_summary.get("enterPlayModePending") is True
                and pending_summary.get("isPlayMode") is False
                and pending_summary.get("moduleConnected") is False
            ):
                continue
            if isinstance(transition, Mapping):
                source = transition.get("sourceExecutionTarget")
                if (
                    transition.get("status") != "completed"
                    or not transition.get("id")
                    or transition.get("id") != pending_summary.get("playModeTransitionId")
                    or transition.get("avatarPath") != avatar_path
                ):
                    continue
                if isinstance(source, Mapping) and isinstance(completed_target, Mapping) and (
                    source.get("project") != completed_target.get("project")
                    or any(ensure_dict(source.get("editor")).get(key) != ensure_dict(completed_target.get("editor")).get(key)
                           for key in ("unityPid", "processStartTime"))
                    or ensure_dict(source.get("avatar")).get("exactHierarchyPath") != avatar_path
                    or ensure_dict(completed_target.get("avatar")).get("exactHierarchyPath") != avatar_path
                ):
                    continue
                managers = [item for item in status["managers"] if isinstance(item, Mapping)]
                if len(managers) != 1 or not (
                    managers[0].get("moduleConnected") is True
                    and managers[0].get("managerPath") == transition.get("managerPath")
                ):
                    continue
            elif not status.get("isPlayMode"):
                continue
            settled_gm = self._finish_apply_recovery(
                recovery,
                status="done",
                resolution="write_completed_readback",
                result_summary=summarize_params(dict(status)),
                readback=dict(status),
                what="Gesture Manager Play Mode entry completed after domain reload.",
                needs_user_attention=False,
                auto_reconcile_status="done",
                auto_reconcile_reason="",
            )
            enqueue = getattr(self, "_enqueue_recovery_notice", None)
            if callable(enqueue):
                enqueue(settled_gm)
            resolved.append(settled_gm)
        return resolved

    def _transaction_conflicts(self, entry, tool, arguments, key, approval=None):
        owner = self._entry_project_key(entry)
        overlap = "__global__" in (key, owner) and self._recovery_matches_write_target(entry, key, tool, arguments)
        return groups.conflict(entry, tool, arguments, key, owner, overlap=overlap, approval=approval)

    def _check_transaction_conflict(self, tool, arguments, project, *, approval=None):
        key = self._project_lock_key(project or extract_project_root(arguments))
        for entry in self._ports.checkpoint.active_apply_recoveries():
            if groups.is_transaction(entry) and self._transaction_conflicts(entry, tool, arguments, key, approval):
                raise _write_rejection(tool, groups.block_reason(entry), 409)

    def _recheck_transaction(self, recovery, *, manual=False):
        project = recovery.get("projectRoot")
        key, acquired = self._try_acquire_project_write(project)
        saved = None
        settled = False
        check = {"status": "unavailable", "reason": "The project is busy."}
        try:
            if acquired and not self._recovery_in_flight(recovery):
                proof = groups.readback(recovery, ports=self._ports.checkpoint, manual=manual)
                checkpoint = proof.pop("checkpoint", recovery.get("checkpoint"))
                status = proof["status"]
                check = {"checkedAt": utc_now_iso(), **proof}
                terminal = status in {"done", "not_executed", "rolled_back"}
                if terminal:
                    saved = self._finish_apply_recovery(
                        {**recovery, "checkpoint": checkpoint, "lastRecheck": check,
                         "transactionOperation": groups.stopped_operation(recovery, proof["readback"])},
                        status=status, resolution="transaction_readback",
                        readback=proof["readback"], result_summary=summarize_params(proof["readback"]),
                        needs_user_attention=False, expected=recovery,
                    )
                    settled = saved is not None
                    if settled:
                        self._enqueue_recovery_notice(saved)
                elif manual or proof != recovery.get("transactionObservation"):
                    update = {"id": recovery["id"], "createdAt": recovery.get("createdAt"),
                              "lastRecheck": check, "transactionObservation": proof, "needsUserAttention": True}
                    if proof["readback"].get("terminal"):
                        update["transactionOperation"] = groups.stopped_operation(recovery, proof["readback"])
                    saved = self._ports.checkpoint.append_apply_recovery_entry(update, expected=recovery)
                    if saved:
                        saved = {**recovery, **saved}
                        self._notify_recovery_changed()
                if manual or saved:
                    self._ports.append_audit({"event": "apply_recovery_rechecked", "recoveryId": recovery["id"],
                                              "projectRoot": project, "settled": settled, "recheck": check})
        finally:
            if acquired:
                self._release_project_write(key)
        if manual:
            return {"ok": True, "settled": settled, "recheck": check, **({"recovery": saved} if saved else {})}
        return saved

    def _recovery_in_flight(self, recovery: Mapping[str, Any]) -> bool:
        approval_id = str(recovery.get("approvalId") or "").strip()
        operation_id = str(recovery.get("operationId") or "").strip()
        with self._ports.state.shared_state_lock:
            keys = set(self._ports.state.in_flight_apply_writes.keys())
        return bool((approval_id and approval_id in keys) or (operation_id and operation_id in keys))

    def _recovery_target_buckets(self, recovery: Mapping[str, Any]) -> dict[str, set[str]]:
        hint = recovery.get("readbackHint") if isinstance(recovery.get("readbackHint"), Mapping) else {}
        target = recovery.get("target") if isinstance(recovery.get("target"), Mapping) else {}
        merged: dict[str, Any] = {
            **dict(target),
            **dict(hint),
        }
        if recovery.get("executionTarget") and "executionTarget" not in merged:
            merged["executionTarget"] = recovery["executionTarget"]
        if recovery.get("avatarPath") and "avatarPath" not in merged:
            merged["avatarPath"] = recovery["avatarPath"]
        if recovery.get("jobId") and "jobId" not in merged:
            merged["jobId"] = recovery["jobId"]
        if groups.is_transaction(recovery):
            merged["transactionOperation"] = recovery.get("transactionOperation")
        buckets, _ = _extract_target_buckets_and_display(merged)
        checkpoint = recovery.get("checkpoint")
        if isinstance(checkpoint, Mapping):
            archive_files = checkpoint.get("archiveFiles")
            if isinstance(archive_files, list) and len(archive_files) <= 20:
                for item in archive_files:
                    if isinstance(item, str) and not item.endswith(".meta"):
                        tok = _norm_target_token(item)
                        if tok:
                            buckets["assets"].add(tok)
        return buckets

    def _recovery_matches_write_target(
        self,
        recovery: Mapping[str, Any],
        project_lock_key: str,
        target_tool: str,
        arguments: Mapping[str, Any],
    ) -> bool:
        recovery_project = self._entry_project_key(recovery)
        if recovery_project != project_lock_key and recovery_project != "__global__" and project_lock_key != "__global__":
            return False
        rec_buckets = self._recovery_target_buckets(recovery)
        new_buckets, _ = _extract_target_buckets_and_display(arguments)
        if any(rec_buckets[k] & new_buckets[k] for k in ("assets", "objects", "jobs")):
            return True
        rec_has_keys = any(rec_buckets.values())
        new_has_keys = any(new_buckets.values())
        if not rec_has_keys and not new_has_keys:
            return str(recovery.get("targetTool") or "") == str(target_tool or "")
        return False

    def reconcile_apply_recovery(
        self,
        recovery: dict[str, Any],
        *,
        probe_result: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        from backend.approval.import_recovery_reconcile import applying_import, submitted_import
        from unity_import_recovery import import_readback_job_unavailable

        if not isinstance(recovery, Mapping) or not recovery.get("id"):
            return None
        recovery = dict(recovery)
        if not self._is_unsettled_apply_recovery(recovery) or recovery.get("unityReloadPending"):
            return None
        if import_readback_job_unavailable(recovery):
            return None
        if self._recovery_in_flight(recovery):
            return None
        status_now = str(recovery.get("status") or "").strip().casefold()
        if groups.is_transaction(recovery):
            return self._recheck_transaction(recovery)
        if status_now in {"rollback_failed", "restore_failed"}:
            return None

        probe: Mapping[str, Any] | None = probe_result
        if probe is None and self._recovery_readback_probe is not None:
            try:
                probe = self._recovery_readback_probe(copy.deepcopy(recovery))
            except Exception as exc:  # noqa: BLE001 - failed readback flags undetermined attention rather than locking writes.
                if is_scene_save_recovery(recovery):
                    probe = {"status": "unavailable", "reason": "Unity could not read the recorded scene state."}
                else:
                    probe = {"status": "unknown", "needsUserAttention": True, "reason": str(exc)}
        if probe is None:
            return None

        probe_status = str(probe.get("status") or "unknown").strip().casefold()
        readback_payload = (
            dict(probe["readback"])
            if isinstance(probe.get("readback"), Mapping)
            else None
        )
        # Preserve the original dispatch/failure witness through an inconclusive poll.
        if (probe_status in {"unavailable", "unverified"} or (probe_status == "failed" and is_scene_save_recovery(recovery))
                or (probe_status == "unknown" and submitted_import(recovery))):
            update: dict[str, Any] = {
                "autoReconcileStatus": probe_status,
                "autoReconcileReason": str(probe.get("reason") or ""),
                "autoReconcileReadback": readback_payload,
            }
            if recovery.get("importOperation") and probe.get("jobId"):
                update["jobId"] = probe["jobId"]
            if probe_status in {"failed", "unknown"} and recovery.get("reminderDismissed") is not True:
                update["needsUserAttention"] = True
            if all(recovery.get(key) == value for key, value in update.items()):
                return None
            saved = self._ports.checkpoint.append_apply_recovery_entry(
                {"id": recovery["id"], "createdAt": recovery.get("createdAt"), **update}, expected=recovery,
            )
            if saved is None:
                return None
            observed = {**recovery, **saved}
            self._ports.append_audit({"event": "apply_recovery_auto_observed", "recovery": observed})
            self._notify_recovery_changed()
            return observed

        affected = list(
            ensure_string_list(probe.get("affectedTargets"))
            or ensure_string_list(recovery.get("affectedTargets"))
        )
        unverified = ensure_string_list(recovery.get("unverifiedTargets"))
        label_targets = unverified if status_now == "partial" else affected
        target_label = ", ".join(label_targets[:3]) if label_targets else str(recovery.get("targetTool") or "target")

        if probe_status in {"done", "partial", "not_executed", "rolled_back"}:
            saved = self._finish_apply_recovery(
                {**recovery, **({"affectedTargets": affected} if affected else {})},
                status=probe_status,
                resolution=str(probe.get("resolution") or f"auto_readback_{probe_status}"),
                error="",
                note=str(probe.get("note") or ""),
                result_summary=summarize_params(readback_payload or dict(probe)),
                job_id=readback_payload["jobId"] if probe.get("resolution") == "verified_partial_import" else "",
                readback=readback_payload,
                what=str(probe.get("what") or f"Auto-readback confirmed '{probe_status}' for {target_label}."),
                why=str(probe.get("why") or "Unity reconnected and readback matched a terminal state."),
                next_step=probe.get("next") or "No further recovery action is required.",
                needs_user_attention=False,
                auto_reconcile_status=probe_status,
                auto_reconcile_reason="",
                expected=recovery,
            )
            if saved is None:
                return None
            self._ports.append_audit({"event": "apply_recovery_auto_reconciled", "recovery": saved})
            self._enqueue_recovery_notice(saved)
            return saved

        if probe_status == "pending":
            new_job = str(probe.get("jobId") or recovery.get("jobId") or "").strip()
            if status_now == "pending" and (not readback_payload or readback_payload == recovery.get("readback")):
                return None
            return self._finish_apply_recovery(
                {**recovery, **({"affectedTargets": affected} if affected else {})},
                status="pending",
                resolution="import_receipt_pending" if recovery.get("importOperation") and applying_import(recovery) else "write_pending",
                error=str(recovery.get("error") or ""),
                result_summary=(recovery["resultSummary"] if recovery.get("importOperation") and recovery.get("writeFailure")
                                and recovery.get("resultSummary") else summarize_params(readback_payload or dict(probe))),
                readback=readback_payload,
                job_id=new_job,
                needs_user_attention=False,
                auto_reconcile_status="pending",
                expected=recovery,
            )

        if probe_status == "job_unavailable":
            reason = str(probe.get("reason") or "unitypackage_import_job_not_found").strip()
            partial = status_now == "partial"
            saved = self._finish_apply_recovery(
                {**recovery, "importJobUnavailable": True, **({"affectedTargets": affected} if affected else {})},
                status="partial" if partial else "unknown",
                resolution=recovery["resolution"] if partial else str(probe.get("resolution") or "import_job_unavailable"),
                error=str(recovery.get("error") or reason),
                note=reason,
                result_summary=ensure_dict(recovery.get("resultSummary")) if partial else summarize_params(readback_payload or dict(probe)),
                write_failure=ensure_dict(recovery.get("writeFailure")) if partial else None,
                readback=readback_payload,
                what=str(probe.get("what") or "The original UnityPackage import job is no longer available in this Unity Editor session."),
                why=str(probe.get("why") or reason),
                next_step=probe.get("next") or "Inspect the affected project assets directly if verification is still needed.",
                needs_user_attention=False,
                auto_reconcile_status="job_unavailable",
                auto_reconcile_reason=reason,
                expected=recovery,
            )
            if saved is None:
                return None
            self._ports.append_audit({"event": "apply_recovery_auto_reconcile_job_unavailable", "recovery": saved})
            return saved

        reason = str(
            probe.get("reason")
            or probe.get("error")
            or f"Auto-readback could not confirm the state of {target_label}."
        ).strip()
        # A probe can be inconclusive about the remaining work even when the
        # write receipt already proved a partial commit.
        partial = status_now == "partial"
        is_partial_import_readback = (
            partial
            and recovery.get("resolution") == "partial_step_stopped_resumable"
            and bool(recovery.get("importOperation"))
        )
        needs_attention = (
            False
            if (recovery.get("reminderDismissed") is True or is_partial_import_readback)
            else bool(probe.get("needsUserAttention", True))
        )
        if (
            status_now in {"unknown", "partial"}
            and bool(recovery.get("needsUserAttention")) is needs_attention
            and str(recovery.get("autoReconcileReason") or "") == reason
        ):
            return None
        saved = self._finish_apply_recovery(
            {**recovery, **({"affectedTargets": affected} if affected else {})},
            status="partial" if partial else "unknown",
            resolution=recovery["resolution"] if partial else str(probe.get("resolution") or "auto_readback_undetermined"),
            error=str(recovery.get("error") or reason),
            note=reason,
            result_summary=ensure_dict(recovery.get("resultSummary")) if partial else summarize_params(readback_payload or dict(probe)),
            write_failure=ensure_dict(recovery.get("writeFailure")) if partial else None,
            readback=readback_payload,
            what=str(probe.get("what") or ("The write was partially completed." if partial
                                         else f"Could not determine result of interrupted write on {target_label}.")),
            why=str(probe.get("why") or reason),
            next_step=probe.get("next") or "Inspect the affected target(s) in Unity and restore checkpoint or mark resolved. Other writes can proceed normally.",
            needs_user_attention=needs_attention,
            auto_reconcile_status="undetermined",
            auto_reconcile_reason=reason,
            expected=recovery,
        )
        if saved is None:
            return None
        self._ports.append_audit({"event": "apply_recovery_auto_reconcile_undetermined", "recovery": saved})
        self._enqueue_recovery_notice(saved)
        return saved

    def reconcile_unsettled_apply_recoveries(self, *, project_root: str = "") -> list[dict[str, Any]]:
        project_key = self._project_lock_key(project_root) if project_root else ""
        updated: list[dict[str, Any]] = []
        for recovery in self._ports.checkpoint.active_apply_recoveries():
            if project_key and self._entry_project_key(recovery) not in {project_key, "__global__"}:
                continue
            reconciled = self.reconcile_apply_recovery(recovery)
            if reconciled is not None:
                updated.append(reconciled)
        return updated

    def recheck_apply_recovery(
        self, recovery_id: str, probe: Callable[[dict[str, Any]], dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Read one incident under its project write lane and record the evidence."""
        from backend.approval.import_recovery_reconcile import submitted_import
        recovery = next((item for item in self._ports.checkpoint.active_apply_recoveries()
                         if item.get("id") == recovery_id), None)
        if recovery is None:
            return None
        if groups.is_transaction(recovery):
            return self._recheck_transaction(recovery, manual=True)
        project = str(recovery.get("projectRoot") or "").strip()
        result: dict[str, Any] = {
            "status": "unavailable",
            "reason": "The project has a write in progress. Recheck after the operation settles.",
        }
        key, acquired = self._try_acquire_project_write(project)
        try:
            if not project:
                result["reason"] = "This recovery has no recorded Unity project."
            elif acquired and (recovery.get("status") not in {"applying", "pending"} or submitted_import(recovery)):
                with self._ports.state.shared_state_lock:
                    in_flight = self._project_has_in_flight_write(key)
                if not in_flight:
                    try:
                        result = probe(recovery)
                    except Exception as exc:  # noqa: BLE001
                        result = {"status": "unavailable", "reason": str(exc)[:1000] or "Readback failed."}
            checked_at = utc_now_iso()
            verified = result.get("status") == "verified" and bool(result.get("evidence"))
            preserve_scene_history = is_scene_save_recovery(recovery) and recovery.get("status") in {"partial", "unknown"}
            check = {"checkedAt": checked_at, **result}
            update = {"id": recovery_id, "createdAt": recovery.get("createdAt"), "lastRecheck": check}
            proof = ensure_dict(result.get("evidence"))
            if verified and proof.get("schema") == "vrcforge.verified_partial_import.v1":
                saved = self._finish_apply_recovery(
                    {**recovery, "lastRecheck": check}, status="partial", resolution="verified_partial_import",
                    result_summary=proof, readback=proof, job_id=proof["jobId"], needs_user_attention=False,
                    auto_reconcile_status="partial", auto_reconcile_reason="", expected=recovery,
                )
            else:
                if result.get("importJobUnavailable") is True or result.get("reason") == "unitypackage_import_job_not_found":
                    update.update(importJobUnavailable=True, needsUserAttention=False)
                if verified and preserve_scene_history:
                    update["needsUserAttention"] = False
                    if recovery.get("autoReconcileStatus") == "failed":
                        update.update(autoReconcileStatus="", autoReconcileReason="", autoReconcileReadback=None)
                elif verified:
                    update.update(status="resolved", resolution="manual_recheck_verified",
                                  needsUserAttention=False, resolvedAt=checked_at)
                saved = self._ports.checkpoint.append_apply_recovery_entry(update, expected=recovery)
        finally:
            if acquired:
                self._release_project_write(key)
        if saved is None:
            check = {"checkedAt": checked_at, "status": "unavailable",
                     "reason": "The recovery changed during readback. Refresh its current state."}
        settled = bool(saved and verified and not preserve_scene_history)
        self._ports.append_audit({"event": "apply_recovery_rechecked", "recoveryId": recovery_id,
                                  "projectRoot": project, "settled": settled, "recheck": check})
        if saved is not None:
            self._notify_recovery_changed()
        return {
            "ok": True, "settled": settled, "recheck": check,
            **({"recovery": {**recovery, **saved}} if saved is not None else {}),
        }

    def reconcile_apply_recoveries_for_target(
        self,
        *,
        project_root: Any,
        target_tool: str,
        arguments: Mapping[str, Any],
        exclude_approval_id: str = "",
        defer_transaction_check: bool = False,
    ) -> list[dict[str, Any]]:
        project_key = self._project_lock_key(project_root or extract_project_root(arguments))
        settled: list[dict[str, Any]] = []
        for recovery in self._ports.checkpoint.active_apply_recoveries():
            if groups.is_transaction(recovery):
                if not defer_transaction_check and self._transaction_conflicts(recovery, target_tool, arguments, project_key):
                    observed = None if groups.terminal(recovery) else self.reconcile_apply_recovery(recovery)
                    if observed and observed.get("status") == "not_executed":
                        settled.append(observed)
                        continue
                    raise _write_rejection(target_tool, groups.block_reason(observed or recovery), 409)
                continue
            if exclude_approval_id and str(recovery.get("approvalId") or "") == exclude_approval_id:
                continue
            if not self._recovery_matches_write_target(recovery, project_key, target_tool, arguments):
                continue
            reconciled = self.reconcile_apply_recovery(recovery)
            if reconciled is not None:
                settled.append(reconciled)
        return settled

    def visible_write_targets(
        self,
        config: AgentGatewayConfig | None = None,
        exposure_layer: str = EXPOSURE_LAYER_EXECUTION,
    ) -> list[dict[str, Any]]:
        config = config or self._ports.ensure_config()
        exposure_layer = normalize_exposure_layer(exposure_layer)
        return [
            {
                "name": handler.name,
                "description": tool_usage_description(handler.name, handler.description, write=True),
                "riskLevel": handler.risk_level,
                "advanced": handler.advanced,
                "rollbackPolicy": self._write_handler_rollback_policy(handler, config.auto_checkpoints_enabled),
            }
            for handler in self._ports.state.write_handlers.values()
            if self._ports.write_handler_visible(handler, config, exposure_layer)
            and handler.name not in WRAPPER_ONLY_WRITE_TARGETS
        ]

    def _write_handler_rollback_policy(self, handler: AgentWriteHandler, auto_enabled: bool = True) -> dict[str, Any]:
        if handler.unity_undo_tool or (not auto_enabled and handler.pre_write_checkpoint_required
                                       and handler.name not in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS):
            undo = bool(handler.unity_undo_tool)
            return {
                "schema": ROLLBACK_POLICY_SCHEMA, "required": undo, "approvalRequired": True,
                "kind": "unity_undo" if undo else "disabled_in_settings",
                "preWriteCheckpointRequired": False, "checkpointScope": [], "restoreTool": "",
                "note": "Unity Undo in the open scene. No scene save or disk checkpoint."
                if undo else "Automatic checkpoints are disabled in Settings.",
            }
        if handler.name in {"vrcforge_create_project", "vrcforge_register_project"}:
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "handler_managed_atomic_receipt",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "vrcforge_rollback_project_lifecycle",
                "coverageAudit": "vrcforge.project_lifecycle_receipt.v1",
                "postRestoreValidationRequired": True,
                "note": (
                    "This handler writes only an absent project path or the VRCForge project "
                    "catalogue, publishes atomically, and returns a bound rollback receipt."
                ),
            }
        if handler.name == "vrcforge_register_project_catalog":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "manager_catalog_snapshot_receipt",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "vrcforge_rollback_project_catalog_registration",
                "coverageAudit": "vrcforge.project_catalog_registration_receipt.v1",
                "postRestoreValidationRequired": True,
                "note": "The exact VCC, ALCOM, or Unity Hub catalogue bytes are receipt-bound before registration.",
            }
        if handler.name in {"vrcforge_create_safe_backup", "vrcforge_create_project_checkpoint"}:
            note = (
                "Creates a new VRCForge-managed checkpoint archive of the project's Assets, Packages, and ProjectSettings "
                "without changing those source files. Failed archive creation removes its partial archive; "
                "a completed checkpoint is retained, and restoring it is a separate approved write."
                if handler.name == "vrcforge_create_project_checkpoint"
                else "Creates a new project-owned backup directory and manifest without changing source assets. "
                "Unsaved editor memory is not captured. Failed creation cleans its own unchanged partial files; "
                "a completed backup is retained, and restoring source assets is a separate approved write."
            )
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": False,
                "kind": "create_new_backup_artifact",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "",
                "coverageAudit": "",
                "postRestoreValidationRequired": False,
                "note": note,
            }
        if handler.name == "vrcforge_install_unity_core":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "retained_core_tree_receipt",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "vrcforge_restore_unity_core",
                "coverageAudit": "vrcforge.unity_core_install.v1",
                "postRestoreValidationRequired": True,
                "note": (
                    "The previous Core tree is retained under the exact project backup root. "
                    "Restore is a separate receipt-bound high-risk write and is never automatic."
                ),
            }
        if handler.name == "vrcforge_restore_unity_core":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": False,
                "kind": "explicit_receipt_bound_rollback",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "",
                "coverageAudit": "vrcforge.unity_core_restore.v1",
                "postRestoreValidationRequired": True,
                "note": (
                    "This is itself an explicitly approved Core restore. The tool retains a pre-restore safety copy; "
                    "no automatic user-level rollback is advertised."
                ),
            }
        if handler.name == "vrcforge_open_unity_project":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA, "kind": "editor_process_launch",
                "required": False, "approvalRequired": True, "preWriteCheckpointRequired": False,
                "checkpointScope": [], "restoreTool": "", "postRestoreValidationRequired": False,
                "note": "Opens the interactive Editor under the current user. Unity owns its process and normal project import; the user can close it from the Editor.",
            }
        if handler.name == "vrcforge_select_project":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "active_project_selection",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "vrcforge_select_project",
                "coverageAudit": "vrcforge.project_select_result.v1",
                "postRestoreValidationRequired": True,
                "note": "The result returns previousProjectPath; reselect that validated project to reverse the selection.",
            }
        if handler.name in _LOCAL_PLAY_TOOLS or handler.name == "vrcforge_select_scene_object":
            restore_tool = (
                "vrcforge_set_play_mode"
                if handler.name in {"vrcforge_gesture_manager_enter_play_mode", "vrcforge_observe_world_batch"}
                else "vrcforge_gesture_manager_set_parameter"
                if handler.name == "vrcforge_start_runtime_observation"
                else handler.name
            )
            checkpoint_required = _requires_pre_write_checkpoint(handler, {})
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "ephemeral_editor_state_inverse",
                "approvalRequired": True,
                "preWriteCheckpointRequired": checkpoint_required,
                "checkpointScope": [*UNITY_PROJECT_CHECKPOINT_SCOPE] if checkpoint_required else [],
                "restoreTool": restore_tool,
                "coverageAudit": "vrcforge.ephemeral_editor_state_result.v1",
                "postRestoreValidationRequired": True,
                "note": (
                    "This operation changes transient Unity Editor or Play Mode state. "
                    "Play transitions use their explicit inverse/readback path without saving or claiming an asset checkpoint. "
                    "Project Play callbacks may save or generate persistent assets; the inverse transition does not undo those writes. "
                    "Runtime observation additionally creates bounded managed artifacts with create-new semantics; "
                    "only stateBatch restores touched GM parameters automatically. Partial artifacts are retained as evidence."
                ),
            }
        if handler.name == "vrcforge_cancel_lightmap_bake":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA, "kind": "cancel_running_job",
                "required": False, "approvalRequired": True, "preWriteCheckpointRequired": False,
                "checkpointScope": [], "restoreTool": "", "postRestoreValidationRequired": False,
                "note": "Stops the named bake. Poll the original job until it stops. To undo baked files, restore the original bake checkpoint if available.",
            }
        if handler.name == "vrcforge_restore_scene_view_shaded":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA, "kind": "editor_view_state",
                "required": False, "approvalRequired": True, "preWriteCheckpointRequired": False,
                "checkpointScope": [], "restoreTool": "", "postRestoreValidationRequired": False,
                "note": "Changes the active Scene View camera mode and lighting in editor memory.",
            }
        if handler.name == "vrcforge_handle_unity_editor_dialog":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA, "required": False,
                "kind": "native_dialog_optional_operation_continuation", "approvalRequired": True,
                "preWriteCheckpointRequired": False, "checkpointScope": [],
                "restoreTool": "", "postRestoreValidationRequired": False,
                "coverageAudit": "vrcforge.unity_editor_dialog_action.v1",
                "note": "Dismiss requests native close/cancel without a confirmation click. Press may continue only the supplied active approved operation under its existing lock and checkpoint; without one, the UI click itself has no checkpoint or rollback. Actual asset writes remain subject to their existing authorization and checkpoint rules. Reload may discard unsaved in-memory scene or Editor changes, which cannot be restored; dialog closure does not verify asset success.",
            }
        if handler.name in {
            "vrcforge_capture_screenshot",
            "vrcforge_capture_multi_screenshot",
        }:
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": False,
                "kind": "local_artifact_overwrite",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "",
                "coverageAudit": "vrcforge.visual_capture_artifact.v1",
                "artifactRoots": ["dashboard/latest"],
                "postRestoreValidationRequired": False,
                "note": (
                    "This operation overwrites only VRCForge-managed dashboard screenshot PNG artifacts under "
                    "dashboard/latest. It does not mutate Assets, Packages, or ProjectSettings and does not claim "
                    "a Unity-project checkpoint or rollback."
                ),
            }
        if handler.name in {
            "vrcforge_rollback_project_lifecycle",
            "vrcforge_rollback_project_catalog_registration",
        }:
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": False,
                "kind": "explicit_receipt_bound_rollback",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "",
                "coverageAudit": (
                    "vrcforge.project_lifecycle_rollback_result.v1"
                    if handler.name == "vrcforge_rollback_project_lifecycle"
                    else "vrcforge.project_catalog_registration_rollback_result.v1"
                ),
                "postRestoreValidationRequired": True,
                "note": (
                    "This is itself an explicitly approved rollback. Created projects are moved to a visible recovery directory; "
                    "no automatic inverse rollback is advertised."
                ),
            }
        if handler.name in {
            "vrcforge_edit_file",
            "vrcforge_write_file",
            "vrcforge_delete_path",
            "vrcforge_move_path",
            "vrcforge_apply_patch",
        }:
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": False,
                "kind": "general_host_file_write",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "",
                "coverageAudit": "",
                "postRestoreValidationRequired": False,
                "note": (
                    "Approved host-file operations retain path guards excluding Unity projects. "
                    "No Unity checkpoint or automatic rollback is provided."
                ),
            }
        if handler.name == "vrcforge_doctor_safe_fix":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": False,
                "kind": "doctor_safe_repair",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "",
                "coverageAudit": "",
                "postRestoreValidationRequired": False,
                "note": (
                    "Runs one bounded Doctor mode='safe' repair on local runtime, bridge, or store state "
                    "without modifying Unity user assets."
                ),
            }
        if handler.name == "vrcforge_refresh_asset_database":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "conditional_refresh_checkpoint",
                "approvalRequired": True,
                "preWriteCheckpointRequired": True,
                "preWriteCheckpointConditional": True,
                "checkpointScope": [*UNITY_PROJECT_CHECKPOINT_SCOPE],
                "restoreTool": "vrcforge_restore_checkpoint",
                "coverageAudit": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
                "postRestoreValidationRequired": True,
                "note": (
                    "Package resolution and importer-reference restoration retain a project checkpoint. "
                    "Schema-valid refresh or exact reimport without package resolution or metadata restoration does not save dirty "
                    "scenes/assets and requires no checkpoint. The execution receipt reports whether a checkpoint "
                    "was actually created; reimport completion does not claim a global backup or persistence proof."
                ),
            }
        if not handler.pre_write_checkpoint_required:
            raise ValueError(f"Write handler {handler.name!r} has no truthful rollback policy.")
        if handler.name == "vrcforge_restore_checkpoint":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "checkpoint_restore",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [*UNITY_PROJECT_CHECKPOINT_SCOPE, *LOCAL_STATE_CHECKPOINT_SCOPE, PROJECT_CHAT_CHECKPOINT_MEMBER],
                "restoreTool": "vrcforge_restore_checkpoint",
                "coverageAudit": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
                "postRestoreValidationRequired": True,
                "note": "Restores a previously captured Unity project or VRCForge local-state checkpoint.",
            }
        if handler.name == "vrcforge_resolve_interrupted_apply_recovery":
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "interrupted_apply_recovery_resolution",
                "approvalRequired": True,
                "preWriteCheckpointRequired": False,
                "checkpointScope": [],
                "restoreTool": "vrcforge_restore_checkpoint",
                "coverageAudit": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
                "recoveryLedger": APPLY_RECOVERY_SCHEMA,
                "postRestoreValidationRequired": False,
                "note": "Marks a persisted interrupted-write recovery resolved from the supplied confirmation note; this operation does not assert an independent readback.",
            }
        if handler.name in LOCAL_STATE_CHECKPOINT_TARGETS:
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "local_state_archive",
                "approvalRequired": True,
                "preWriteCheckpointRequired": True,
                "checkpointScope": list(LOCAL_STATE_CHECKPOINT_SCOPE),
                "restoreTool": "vrcforge_restore_checkpoint",
                "coverageAudit": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
                "stateRoots": ["VRCForge skill package store", "projected user skills"],
                "postRestoreValidationRequired": True,
                "note": "Community skill package writes are checkpointed as VRCForge local app state before mutation.",
            }
        if handler.name == PROJECT_CHAT_CHECKPOINT_TARGET:
            return {
                "schema": ROLLBACK_POLICY_SCHEMA,
                "required": True,
                "kind": "project_chat_archive",
                "approvalRequired": True,
                "preWriteCheckpointRequired": True,
                "checkpointScope": [PROJECT_CHAT_CHECKPOINT_MEMBER],
                "restoreTool": "vrcforge_restore_checkpoint",
                "coverageAudit": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
                "postRestoreValidationRequired": True,
                "note": "Project chat repair snapshots only the exact transcript file and never adds hidden chat data to Git.",
            }
        return {
            "schema": ROLLBACK_POLICY_SCHEMA,
            "required": True,
            "kind": "unity_project_checkpoint",
            "approvalRequired": True,
            "preWriteCheckpointRequired": True,
            "checkpointScope": list(UNITY_PROJECT_CHECKPOINT_SCOPE),
            "restoreTool": "vrcforge_restore_checkpoint",
            "coverageAudit": ROLLBACK_COVERAGE_AUDIT_SCHEMA,
            "postRestoreValidationRequired": True,
            "generatedResidueAuditRequired": True,
            "ecosystemCoverageRequired": ["Modular Avatar", "VRCFury", "NDMF", "MA2BT-Pro"],
            "note": "Automatic project checkpoints follow the user setting and the approved operation's rollback policy.",
        }

    def _inject_user_constraints_for_apply(
        self,
        params: dict[str, Any],
        snapshot: UserConstraintsSnapshot,
    ) -> dict[str, Any]:
        if not snapshot.content:
            return dict(params)
        return self._ports.with_user_constraints(params, snapshot, include_content=False, append_instruction=False)

    def _write_auto_manual_approval_reason(self, target_tool: str, arguments: dict[str, Any], preview: Any = None) -> str:
        target_lower = str(target_tool or "").lower()

        def is_read_source_path(key_lower: str) -> bool:
            if target_lower == "vrcforge_import_outfit_package":
                leaf = key_lower.split(".")[-1].replace("_", "")
                return (
                    leaf in {"packagepath", "unitypackagepath", "actualpackagepath"}
                    or ".source." in key_lower
                    or ".queue." in key_lower
                    or ".materializations." in key_lower
                )
            if target_lower == "vrcforge_install_vpm_package":
                sealed_cli_identity_path = (
                    f"{PREPARED_UNITY_EXECUTION_ARGUMENT_KEY}."
                    f"{PREPARED_EVIDENCE_KEY}.binary.identity.path"
                ).lower()
                # The fixed CLI executable is a hash-bound read source created
                # by the trusted VPM preparer. It is not a project write target.
                sealed_baseline_identity_path = (
                    f"{PREPARED_UNITY_EXECUTION_ARGUMENT_KEY}."
                    f"{PREPARED_EVIDENCE_KEY}.legacyBaseline.archive.identity.path"
                ).lower()
                return key_lower in {
                    sealed_cli_identity_path,
                    sealed_baseline_identity_path,
                    "legacybaselinearchive",
                    "legacy_baseline_archive",
                }
            return False

        if target_lower == "vrcforge_export_vrm":
            return "VRM export requires manual confirmation of content rights."
        if any(token in target_lower for token in AUTO_APPROVAL_MANUAL_WRITE_TOKENS):
            return "Delete, remove, restore, reset, or uninstall write requests require manual approval."

        for key, value in iter_param_leaf_values(arguments):
            key_lower = key.lower()
            text_value = str(value or "").strip()
            value_lower = text_value.lower()
            if any(token in key_lower for token in AUTO_APPROVAL_MANUAL_WRITE_TOKENS) and value not in {False, None, "", 0, "false", "False"}:
                return "Delete, remove, restore, reset, or uninstall write requests require manual approval."
            if key_lower.split(".")[-1] in {"action", "operation", "mode"} and value_lower in AUTO_APPROVAL_MANUAL_WRITE_TOKENS:
                return "Delete, remove, restore, reset, or uninstall write requests require manual approval."

        project_root = extract_project_root(arguments)
        sources = [(arguments, project_root)]
        if isinstance(preview, dict):
            # Only the host-generated top-level paramsSummary is lossy.
            sources.append(({key: value for key, value in preview.items() if key != "paramsSummary"},
                            project_root or extract_project_root(preview)))
        for payload, root in sources:
            if not root:
                continue
            for key, value in iter_param_leaf_values(payload):
                key_lower = key.lower()
                if not any(marker in key_lower for marker in WRITE_PATH_KEY_MARKERS):
                    continue
                if (target_lower == "vrcforge_create_project"
                        and key_lower.split(".")[-1].replace("_", "") == "templatepath"):
                    # The explicit template is a frozen read source.
                    continue
                if is_read_source_path(key_lower):
                    continue
                text = str(value or "").strip()
                if (looks_like_absolute_path(text) or ".." in Path(text).parts) and not is_path_within(root / text, root):
                    return "Write requests that reference paths outside the selected project require manual approval."
        return ""

    def _prior_target_write_history(
        self, arguments: Mapping[str, Any], task_context: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        context = task_context or {}
        session_id = str(context.get("sessionId") or "")
        target = action_target(arguments)
        if not session_id or not target:
            return {}
        matches = []
        with self._ports.state.shared_state_lock:
            for prior in self._ports.state.approvals.values():
                if (ensure_dict(prior.get("taskContext")).get("sessionId") == session_id
                        and prior.get("status") in {"rejected", "failed"}
                        and action_target(prior.get("arguments")) == target):
                    matches.append({
                        "approvalId": prior.get("id"), "tool": prior.get("targetTool"),
                        "status": prior.get("status"),
                        "error": prior.get("error") or "",
                    })
        for prior in context.get("priorActions") or []:
            if (isinstance(prior, Mapping) and prior.get("kind") == "write"
                    and prior.get("status") in {"failed", "needs_user_action"}
                    and prior.get("target") == target):
                matches.append({
                    "actionId": prior.get("actionId"), "tool": prior.get("tool"),
                    "status": prior.get("status"),
                    "outcome": copy.deepcopy(prior.get("outcome") or {}),
                })
        return {"target": target, "totalMatches": len(matches), "entries": matches} if matches else {}

    def _new_approval(
        self,
        agent_name: str,
        target_tool: str,
        arguments: dict[str, Any],
        reason: str,
        preview: Any,
        risk_level: str,
        user_constraints: UserConstraintsSnapshot | None = None,
        requires_explicit_approval: bool = False,
        explicit_approval_reason: str = "",
        goal_delivery_id: str = "",
        approved_execution_plan: dict[str, Any] | None = None,
        allow_future_eligible: bool = False,
        task_context: Mapping[str, Any] | None = None,
        initial_status: str = "pending",
        approval_channel: str = "internal",
        permission_context: dict[str, Any] | None = None,
        review_before_publish: bool = False,
        assignment_review=None,
        saved_rule_scope: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        normalized_status = str(initial_status or "pending").strip().casefold()
        if normalized_status not in {"pending", "approved"}:
            raise ValueError("initial approval status must be pending or approved")
        normalized_channel = str(approval_channel or "internal").strip().casefold()
        external_mcp = normalized_channel == "external_mcp"
        now = datetime.now(timezone.utc)
        permission_context = permission_context or self.permission_audit_context()
        prior_history = self._prior_target_write_history(arguments, task_context)
        if isinstance(preview, dict):
            preview = dict(preview)
            preview.pop("priorTargetWrites", None)
        if prior_history:
            preview = {**(preview if isinstance(preview, dict) else {"requestedPreview": preview}),
                       "priorTargetWrites": prior_history}
        approval = {
            "id": f"appr_{now.strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}",
            "createdAt": now.isoformat(),
            "agentName": agent_name,
            "targetTool": target_tool,
            "reason": reason,
            "riskLevel": risk_level,
            "status": normalized_status,
            "arguments": arguments,
            "paramsSummary": summarize_params(arguments),
            "preview": preview if preview is not None else summarize_params(arguments),
        }
        if external_mcp:
            approval["approvalChannel"] = "external_mcp"
        else:
            approval.update(
                {
                    "permissionMode": permission_context["permissionMode"],
                    "fullPermission": permission_context["fullPermission"],
                    "permissionLabel": permission_context["permissionLabel"],
                }
            )
        if requires_explicit_approval:
            approval["requiresExplicitApproval"] = True
            approval["autoApprovalBlocked"] = True
            approval["explicitApprovalReason"] = explicit_approval_reason or "This write request requires explicit user approval."
        if goal_delivery_id:
            approval["goalDeliveryId"] = goal_delivery_id
        if approved_execution_plan is not None:
            approval["approvedUnityExecutionPlan"] = approved_execution_plan
        if isinstance(task_context, Mapping) and task_context:
            approval["taskContext"] = dict(task_context)
            if task_context.get("operationId"):
                approval["operationId"] = task_context["operationId"]
        project_root = self._approval_project_root(approval)
        if project_root:
            approval["projectRoot"] = project_root
        if saved_rule_scope and project_root:
            approval["_savedRuleScope"] = saved_rule_scope
        if (allow_future_eligible or saved_rule_scope) and project_root:
            approval["allowFutureEligible"] = True
        if user_constraints and user_constraints.content:
            approval["userConstraintsApplied"] = True
            approval["userConstraintsPath"] = str(user_constraints.path)
        if review_before_publish:
            review = self._review_write_approval(approval, assignment_review)
            if review.decision != "allow_auto":
                if permission_context["fullPermission"]:
                    raise _write_rejection(target_tool, review.scope_failure, status_code=403)
                approval.update(
                    requiresExplicitApproval=True, autoApprovalBlocked=True,
                    explicitApprovalReason=review.confirmation_reason,
                )
                approval.pop("allowFutureEligible", None)
            else:
                current_config = self._ports.ensure_config()
                current_mode = normalize_execution_mode(current_config.execution_mode)
                if current_mode != permission_context["permissionMode"]:
                    raise _write_rejection(target_tool, "Permission mode changed before dispatch.", status_code=409)
                normalized_status = approval["status"] = "approved"
        if normalized_status == "approved":
            approval["approvedAt"] = utc_now_iso()
        if external_mcp or normalized_status == "pending":
            self._ports.signal_background_activity(
                "external_mcp_write" if external_mcp else "pending_approval"
            )
        with self._ports.state.shared_state_lock:
            try:
                approval = self._canonicalize_approval_for_storage(approval)
                self._ports.state.approvals[approval["id"]] = approval
                if normalized_status == "approved" and not external_mcp:
                    return redact_sensitive(dict(approval))
                self._persist_pending_approvals_locked()
            except (OSError, UnicodeError, TypeError, ValueError) as exc:
                self._ports.state.approvals.pop(approval["id"], None)
                raise AgentGatewayError(
                    "Approval context could not be saved. The tool has not started.",
                    status_code=500, operation_kind="write", tool=target_tool,
                    failure_layer="write_request_preparation", failure_phase="approval_persistence",
                    tool_routing_started=False, mutation_started=False, committed=False,
                    commit_state="not_started",
                ) from exc
            audit = {
                "event": (
                    "external_mcp_write_authorized"
                    if external_mcp
                    else "approval_requested"
                ),
                "approval": approval,
            }
            if not external_mcp:
                audit.update(permission_context)
            self._ports.append_audit(audit)
        return redact_sensitive(dict(approval))

    def prepare_external_mcp_write(
        self,
        target_tool: str,
        params: Mapping[str, Any] | None,
        *,
        external_session_id: str = "",
    ) -> dict[str, Any]:
        """Prepare one real MCP write under the user's selected permission policy."""

        config = self._ports.ensure_config()
        normalized_target = str(target_tool or "").strip()
        if not normalized_target:
            raise _write_rejection(normalized_target, "A write target is required.")
        write_handler = self._ports.state.write_handlers.get(normalized_target)
        if write_handler is None:
            raise _write_rejection(normalized_target,
                f"Unknown or unavailable write target: {normalized_target}",
                status_code=404,
            )
        if (
            normalized_target in WRAPPER_ONLY_WRITE_TARGETS
            and not external_mcp_typed_wrapper_allowed(write_handler)
        ):
            raise _write_rejection(normalized_target,
                f"{normalized_target} is not exposed as an external MCP write tool.",
                status_code=403,
            )

        arguments = dict(params or {})
        has_checkpoint_choice = "checkpointChoice" in arguments
        forbidden_skip_fields = {
            "skipCheckpoint", "skipCheckpoints", "skip_checkpoint", "checkpointSkipped",
            "checkpointUserPolicy", "_checkpointUserPolicy", "checkpointSkipAuthority",
        }
        if forbidden_skip_fields.intersection(arguments):
            raise _write_rejection(normalized_target,
                "Use checkpointChoice with the user's explicit opt-out quote; private checkpoint flags are not accepted.",
                status_code=400,
            )
        checkpoint_choice = arguments.pop("checkpointChoice", None)
        if has_checkpoint_choice and checkpoint_choice is None:
            raise _write_rejection(normalized_target, "checkpointChoice must contain mode=skip and the user's quote.", status_code=400)
        arguments.pop("_vrcforge_incident_restore_auto", None)
        arguments.pop(OWNED_ROLLBACK_ARGUMENT, None)
        arguments.pop("_restorePrepareForRecovery", None)
        caller_requested_preview = arguments.get("preview") is True
        preview_candidate = write_handler.request_preparer is not None and (
            caller_requested_preview or arguments.get("dry_run") is True or arguments.get("dryRun") is True)
        user_constraints = self._ports.read_user_constraints()
        arguments = self._inject_user_constraints_for_apply(arguments, user_constraints)
        settled_recoveries: list[dict[str, Any]] = []
        if normalized_target not in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS:
            settled_recoveries = self.reconcile_apply_recoveries_for_target(
                project_root=extract_project_root(arguments),
                target_tool=normalized_target,
                arguments=arguments,
                defer_transaction_check=preview_candidate,
            )
        steps = None
        if normalized_target == "vrcforge_execute_transaction":
            steps = self._authorize_steps(arguments, config, external=True)
        preview: Any = None
        if write_handler.request_preparer is not None:
            arguments, preview = _prepare_write_arguments(write_handler, arguments, None, external=True)

        authoritative_preview_only = isinstance(preview, PreparedWritePreview) or bool(
            caller_requested_preview and write_handler.request_preparer is not None and preview is not None
        )
        from renderer_material_slot_assignment import observed_no_change

        authoritative_no_change = None if authoritative_preview_only else observed_no_change(normalized_target, arguments, preview)
        observation_only = authoritative_preview_only or authoritative_no_change is not None
        if preview_candidate and not observation_only:
            self._check_transaction_conflict(normalized_target, arguments, extract_project_root(arguments))

        execution_mode = normalize_execution_mode(config.execution_mode)
        full_permission = execution_mode == "roslyn_full_auto"
        if steps:
            manual, effective_risk_level, destructive_reason, confirmation_reason, elevation = strictest_step_policy(
                steps, full_permission, self._write_auto_manual_approval_reason, preview,
            )
            destructive_reason = destructive_reason or elevation
        else:
            manual, base, effective_risk_level = _write_policy(write_handler, arguments, preview, external=True)
            destructive_reason = self._write_auto_manual_approval_reason(normalized_target, arguments, preview)
            confirmation_reason, _ = mandatory_write_confirmation(
                normalized_target, full_permission, manual, effect_declared=write_handler.effect_declared,
                restore_mode=arguments.get("restoreMode"),
            )
        if not confirmation_reason and effective_risk_level in {"high", "critical"} and not full_permission:
            confirmation_reason = (manual or destructive_reason
                                   or "This external MCP tool is declared high risk and requires user confirmation.")
        if execution_mode == "approval" and not confirmation_reason:
            confirmation_reason = "Current permission mode requires user confirmation for each write."
        elif execution_mode == "auto" and not confirmation_reason:
            confirmation_reason = manual or destructive_reason
            if not steps and effective_risk_level != base and not confirmation_reason:
                confirmation_reason = "These arguments elevate the write risk and require manual approval."
        if normalized_target == PROJECT_CHAT_CHECKPOINT_TARGET and not confirmation_reason:
            confirmation_reason = "Project chat repair requires explicit confirmation in VRCForge."
        if observation_only:
            confirmation_reason = ""

        approved_execution_plan: dict[str, Any] | None = None
        if (
            write_handler.requires_approved_execution_context
            and not observation_only
        ):
            with _write_preparation(normalized_target, "approved_execution_plan_builder", "Could not prepare the Core execution plan", 409, external=True):
                approved_execution_plan = build_approved_unity_execution_plan(
                    self._external_mcp_planned_calls(write_handler, arguments)
                )
                check_import_scope(normalized_target, approved_execution_plan)

        facts = engram.active.warnings(extract_project_root(arguments), arguments, tool=normalized_target) if engram.active else []
        preview = _approval_preview(arguments, preview, facts)
        operation_id = f"mcpwrite_{secrets.token_hex(16)}"
        prepared = {
            **({"engramFacts": facts} if facts else {}),
            "_externalOperationId": operation_id,
            "targetTool": normalized_target,
            "arguments": arguments,
            "preview": preview if preview is not None else summarize_params(arguments),
            "riskLevel": effective_risk_level,
            "permissionMode": execution_mode,
            "requiresUserConfirmation": bool(confirmation_reason),
            "confirmationReason": confirmation_reason,
            "approvedUnityExecutionPlan": approved_execution_plan,
            "authoritativePreviewOnly": authoritative_preview_only,
            **({"authoritativeNoChange": authoritative_no_change} if authoritative_no_change is not None else {}),
            "userConstraints": user_constraints,
            **({"settledRecoveries": settled_recoveries} if settled_recoveries else {}),
        }
        if checkpoint_choice is not None:
            try:
                checkpoint_policy = bind_external_checkpoint_skip(
                    checkpoint_choice, session_id=external_session_id,
                    project_root=str(extract_project_root(arguments) or ""),
                    tool=normalized_target, operation_id=operation_id,
                )
            except ValueError as exc:
                raise _write_rejection(normalized_target, str(exc)) from exc
            if (
                _requires_pre_write_checkpoint(write_handler, arguments)
                or is_unity_undo_write(write_handler, prepared.get("approvedUnityExecutionPlan"), self._ports.state.write_handlers)
            ) and not observation_only:
                prepared["checkpointUserPolicy"] = checkpoint_policy
        if execution_mode == "auto" and not confirmation_reason and not observation_only:
            review = self._review_write_approval({
                "id": operation_id,
                "source": "external_mcp",
                "targetTool": normalized_target,
                "arguments": copy.deepcopy(arguments),
                "preview": copy.deepcopy(prepared["preview"]),
                "riskLevel": effective_risk_level,
            })
            if review.decision != "allow_auto":
                prepared["requiresUserConfirmation"] = True
                prepared["confirmationReason"] = review.confirmation_reason
        return prepared

    def _external_mcp_planned_calls(
        self,
        write_handler: AgentWriteHandler,
        arguments: Mapping[str, Any],
    ) -> list[tuple[str, dict[str, Any]]]:
        """Build the exact Core calls for the external handler invocation.

        Internal approved-write builders intentionally canonicalize their plan
        to the apply form (``preview=false``). External MCP may legitimately
        invoke the same atomic tool with ``preview=true``. Preserve that
        caller-selected no-write form without widening any other Core argument.
        """

        if write_handler.approved_execution_plan_builder is None:
            raise AgentGatewayError(
                f"Unity write target is not yet bound to an exact Core execution plan: {write_handler.name}",
                status_code=409,
                cause_code="external_mcp_execution_plan_missing",
                failure_layer="external_mcp_write_preparation",
                failure_phase="execution_plan_binding",
                operation_kind="write",
                tool=write_handler.name,
                tool_routing_started=False,
                mutation_started=False,
                committed=False,
                commit_state="not_started",
            )
        plan_arguments = dict(arguments)
        plan_arguments.pop("executionTarget", None)
        planned_calls = list(
            write_handler.approved_execution_plan_builder(plan_arguments)
        )
        if arguments.get("preview") is True:
            adjusted_calls: list[tuple[str, dict[str, Any]]] = []
            for tool_name, core_arguments in planned_calls:
                adjusted_arguments = dict(core_arguments)
                if "preview" in adjusted_arguments:
                    adjusted_arguments["preview"] = True
                adjusted_calls.append((tool_name, adjusted_arguments))
            planned_calls = adjusted_calls
        return planned_calls

    def _call_external_mcp_write_handler(
        self,
        write_handler: AgentWriteHandler,
        target_tool: str,
        operation_id: str,
        arguments: dict[str, Any],
        frozen_execution_plan: Mapping[str, Any],
        recovery: dict[str, Any] | None = None,
        execution_plan=None,
    ) -> Any:
        """Run one external handler with only the shared exact Core authority."""

        handler_arguments = dict(arguments)
        handler_arguments.pop("_vrcforge_approved_execution", None)
        execution_target = handler_arguments.pop("executionTarget", None)
        if not write_handler.requires_approved_execution_context:
            with bind_operation_context(operation_id, execution_target if isinstance(execution_target, Mapping) else None):
                preview = arguments.get("preview") is True and write_handler.effect_declared
                with (nullcontext() if preview else self._scan_mutation(
                    extract_project_root(handler_arguments), target_tool, recovery
                )):
                    return write_handler.handler(handler_arguments)

        if execution_plan is None:
            context = transaction_dispatch.external_context(target_tool, operation_id, arguments)
            execution_plan = transaction_dispatch.execution_plan(
                context, frozen_execution_plan, validate_approved_unity_execution_plan, create_approved_unity_execution_plan,
            )
            project_root = context["projectRoot"]
        else:
            project_root = execution_plan.project_root
        result: Any = None
        from prepared_outfit_import_workflow_service import bind_import_operation_journal
        journal_writer = self._prepare_import_operation_journal(
            recovery, {"id": operation_id, "targetTool": target_tool,
                       "approvedUnityExecutionPlan": frozen_execution_plan,
                       "executionLane": "external_mcp_write", "authorizedAt": utc_now_iso()},
            handler_arguments, checkpoint=(recovery or {}).get("checkpoint"),
        )
        with bind_approved_unity_execution(execution_plan), bind_import_operation_journal(journal_writer):
            with bind_operation_context(operation_id, execution_target if isinstance(execution_target, Mapping) else None):
                with (nullcontext() if arguments.get("preview") is True else self._scan_mutation(
                    project_root, target_tool, recovery
                )) as mutation:
                    result = transaction_dispatch.dispatch(
                        target_tool, write_handler.handler, handler_arguments, execution_plan,
                        recovery, self._ports.checkpoint, journal_writer,
                    )
                    if isinstance(mutation, dict):
                        mutation["outcome"] = _domain_write_receipt(result)
        result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
        if (
            not execution_plan.consumed
            and not (isinstance(result, Mapping) and (
                result.get("ok") is False
                or result_status in {"partial", "failed", "not_executed", "unknown", "denied"}
            ))
        ):
            raise AgentGatewayError(
                "The external Unity execution plan was not consumed exactly.",
                status_code=409,
            )
        return result

    @prepared_source_read_scope()
    def execute_prepared_external_mcp_write(
        self,
        prepared: Mapping[str, Any],
        *,
        agent_name: str = "mcp-agent",
        external_session_id: str = "",
    ) -> dict[str, Any]:
        """Execute one prepared MCP operation without the internal Agent loop."""

        request_started_at = utc_now_iso()
        target_tool = str(prepared.get("targetTool") or "").strip()
        arguments = ensure_dict(prepared.get("arguments"))
        if not target_tool or target_tool not in self._ports.state.write_handlers:
            raise AgentGatewayError("The prepared external MCP write target is unavailable.", status_code=404)

        unchanged = ensure_dict(prepared.get("authoritativeNoChange"))
        if unchanged:
            self._ports.append_audit({"event": "renderer_material_slots_already_satisfied", "targetTool": target_tool,
                                      "agent": str(agent_name or "mcp-agent")[:120]})
            return {**unchanged, "operationId": prepared.get("_externalOperationId"), "result": unchanged}

        if prepared.get("authoritativePreviewOnly") is True:
            operation_id = (
                f"mcppreview_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
                f"{secrets.token_hex(4)}"
            )
            self._ports.append_audit(
                {
                    "event": "external_mcp_preview_completed",
                    "targetTool": target_tool,
                    "agent": str(agent_name or "mcp-agent")[:120],
                    "projectRoot": str(extract_project_root(arguments) or ""),
                }
            )
            preview_value = prepared.get("preview")
            if isinstance(preview_value, PreparedWritePreview):
                return {**preview_value.receipt(), "operationId": operation_id, "result": redact_sensitive(preview_value.result)}
            preview_result = (
                dict(preview_value)
                if isinstance(preview_value, Mapping)
                else {"data": preview_value}
            )
            preview_result.setdefault("ok", True)
            preview_result.setdefault("preview", True)
            return {
                "ok": True,
                "status": "preview",
                "operationId": operation_id,
                "result": redact_sensitive(preview_result),
            }

        write_handler = self._ports.state.write_handlers[target_tool]
        if target_tool == "vrcforge_execute_transaction":
            self._authorize_steps(arguments, self._ports.ensure_config(), external=True)
        frozen_execution_plan = ensure_dict(prepared.get("approvedUnityExecutionPlan"))
        operation_id = str(prepared.get("_externalOperationId") or "").strip() or (
            f"mcpwrite_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_"
            f"{secrets.token_hex(4)}"
        )
        execution_id = f"exec_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(4)}"
        checkpoint_policy = prepared.get("checkpointUserPolicy")
        if checkpoint_policy is not None:
            try:
                expected_policy = bind_external_checkpoint_skip(
                    {"mode": "skip", "quote": ensure_dict(checkpoint_policy).get("sourceQuote")},
                    session_id=external_session_id,
                    project_root=str(extract_project_root(arguments) or ""),
                    tool=target_tool, operation_id=operation_id,
                )
            except ValueError as exc:
                raise AgentGatewayError(str(exc), status_code=409) from exc
            if checkpoint_policy != expected_policy:
                raise AgentGatewayError("Checkpoint choice does not match this MCP session and prepared write.", status_code=409)
        checkpoint_skip_receipt: dict[str, Any] = {}
        patch_set = arguments.get("patchSet")
        if patch_set is not None:
            patch_set = dict(validate_modular_patch_set(patch_set))
            patch_set["operationId"] = operation_id
            arguments["patchSet"] = patch_set
        self._ports.signal_background_activity("external_mcp_write")
        project_root = extract_project_root(arguments)
        project_lock_key = ""
        project_lock_acquired = False

        settled_recoveries: list[dict[str, Any]] = []
        if target_tool not in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS:
            settled_recoveries = self.reconcile_apply_recoveries_for_target(
                project_root=project_root,
                target_tool=target_tool,
                arguments=arguments,
            )

        lane_root = self._write_lane_root(target_tool, arguments)
        with self._project_write_lane(
            lane_root, operation_id=operation_id, target_tool=target_tool,
            session={"sessionId": external_session_id}, arguments=arguments, external=True,
        ) as reservation, self._ports.state.shared_state_lock:
            if reservation.cancelled:
                return reservation.cancelled
            current_config = self._ports.ensure_config()
            current_mode = normalize_execution_mode(current_config.execution_mode)
            if (
                not prepared.get("requiresUserConfirmation")
                and (current_mode == "approval" or (
                    current_mode == "auto" and prepared.get("permissionMode") != "auto"
                ))
            ):
                raise AgentGatewayError(
                    "Permission changed after write preparation. Prepare this operation again under the current permission mode.",
                    status_code=409,
                    cause_code="external_mcp_permission_changed",
                    failure_layer="transaction_start",
                    failure_phase="before_write_handler",
                    operation_kind="write", tool=target_tool,
                    tool_routing_started=False, mutation_started=False,
                    committed=False, commit_state="not_started",
                )
            project_lock_key, project_lock_acquired = reservation.key, reservation.acquired
            self._ports.state.in_flight_apply_writes[operation_id] = {
                "operationId": operation_id,
                "executionId": execution_id,
                "targetTool": target_tool,
                "projectRoot": str(project_root or ""),
                "projectLockKey": project_lock_key,
                "startedAt": utc_now_iso(),
                "source": "external_mcp",
            }
            reservation.transferred = True

        result: Any = None
        source_tool_result: Any = None
        verification_baseline: dict[str, Any] = {}
        completion_outcome: dict[str, Any] = {}
        request_trace: dict[str, Any] | None = None
        core_call_audits: list[dict[str, Any]] = []
        failure_layer = "external_mcp_transaction"
        handler_started = False
        transaction_plan = None
        capture_started = False
        checkpoint: dict[str, Any] | None = None
        recovery: dict[str, Any] | None = None
        try:
            if not lane_root:
                self._check_transaction_conflict(target_tool, arguments, project_root)
            if not write_handler.effect_declared and (
                project_root is None or not is_unity_project_root(project_root)
            ):
                raise AgentGatewayError(
                    "Provide the exact existing Unity project root as projectPath.",
                    status_code=409,
                    cause_code="external_mcp_project_binding_missing",
                )
            requires_checkpoint = False
            if ((not write_handler.effect_declared or write_handler.requires_approved_execution_context
                 or write_handler.external_mcp_capability) and checkpoint_policy is None
                    and (arguments.get("preview") is not True or not write_handler.effect_declared)
                    and project_root is not None and project_root.is_dir()):
                requires_checkpoint, checkpoint_skip_receipt = automatic_checkpoint(
                    write_handler, arguments, frozen_execution_plan, self._ports.state.write_handlers,
                    enabled=current_config.auto_checkpoints_enabled,
                )
            if requires_checkpoint:
                failure_layer = "checkpoint"
                with self._ports.checkpoint.project_storage_scope(project_root):
                    checkpoint = self._create_pre_write_checkpoint(
                        {
                            "id": operation_id,
                            "targetTool": target_tool,
                            "executionId": execution_id,
                            "agentName": str(agent_name or "mcp-agent")[:120],
                            "arguments": arguments,
                            "operationId": operation_id,
                            "executionTarget": arguments.get("executionTarget"),
                            **({"writeAuthorization": {"checkpointSaveOnApproval": prepared.get("checkpointSaveOnApproval")}}
                               if prepared.get("permissionMode") == "roslyn_full_auto" and "checkpointSaveOnApproval" in prepared else {}),
                        },
                        arguments,
                    )
                    if not checkpoint or checkpoint.get("ok") is not True:
                        raise AgentGatewayError(
                            str((checkpoint or {}).get("error") or "Pre-write checkpoint failed."),
                            status_code=409,
                        )
                    if checkpoint.get("checkpointStrategy") == "unity_undo":
                        checkpoint = None
                        checkpoint_skip_receipt = unity_undo_receipt()
                    else:
                        owner = {
                            "id": operation_id, "executionId": execution_id, "operationId": operation_id,
                            "targetTool": target_tool, "executionTarget": arguments.get("executionTarget"),
                            "riskLevel": (prepared["riskLevel"] if target_tool == groups.NAME
                                          else str(write_handler.risk_level or "")),
                        }
                        if target_tool == groups.NAME:
                            transaction_plan, recovery, verification_baseline = transaction_dispatch.register(
                                owner, arguments, checkpoint, frozen_execution_plan,
                                validate_approved_unity_execution_plan, create_approved_unity_execution_plan,
                                self._start_apply_recovery, self._ports.checkpoint.release_checkpoint,
                                external=True, verify=write_handler.verification_prepare_handler,
                            )
                        else:
                            recovery = self._start_apply_recovery(owner, arguments, checkpoint)
            if checkpoint_policy is not None and (arguments.get("preview") is not True or not write_handler.effect_declared):
                checkpoint_skip_receipt = {
                    "checkpointSkipped": True,
                    "sourceQuote": checkpoint_policy["sourceQuote"],
                    "rollbackAvailable": False,
                }
                self._ports.append_audit({
                    "event": "external_mcp_checkpoint_skipped_by_user",
                    "operationId": operation_id,
                    **checkpoint_policy,
                    **checkpoint_skip_receipt,
                })
            if transaction_plan is None and write_handler.verification_prepare_handler is not None:
                failure_layer = "completion_verification_baseline"
                verification_baseline = transaction_dispatch.verify_before_write(
                    write_handler.verification_prepare_handler, arguments,
                )

            failure_layer = "external_mcp_write_execution"
            handler_started = True
            signatures = engram.active.signatures(project_root, arguments) if engram.active else {}
            with self._ports.resource_context_for_approval(prepared), capture_unity_mcp_core_call_audits() as core_call_audits:
                result = self._call_external_mcp_write_handler(
                    write_handler,
                    target_tool,
                    operation_id,
                    arguments,
                    frozen_execution_plan,
                    recovery=recovery,
                    **({"execution_plan": transaction_plan} if transaction_plan is not None else {}),
                )
            source_tool_result = result
            capture_started = True
            checkpoint = self._record_write_return(
                checkpoint, result, recovery,
                undo_ctx={"signatures": signatures, "skip_receipt": checkpoint_skip_receipt, "target_tool": target_tool,
                          "arguments": arguments, "execution_id": execution_id,
                          "operation_id": operation_id, "approval_id": operation_id, "project_root": project_root},
            )
            # Runtime observation owns a finite Unity sampling job.  Its start
            # call has already verified the target and trigger readback; keep
            # the explicit project lock only for this short start transaction
            # and let the read-only status tool verify the eventual artifacts.
            observation_pending = (
                target_tool == "vrcforge_start_runtime_observation"
                and isinstance(result, Mapping)
                and str(result.get("status") or "").casefold() == "pending"
            )
            gm_entry_pending = is_gesture_manager_entry_pending(target_tool, result)
            pending_execution = pending_execution_receipt(result)
            operation_pending = observation_pending or gm_entry_pending or (pending_execution is not None and target_tool != "vrcforge_observe_world_batch")
            if write_handler.verification_finalize_handler is not None and not operation_pending:
                failure_layer = "completion_verification_finalize"
                verification_arguments = dict(arguments)
                verification_arguments.pop("_vrcforge_approved_execution", None)
                with self._ports.resource_context_for_approval(prepared):
                    result = write_handler.verification_finalize_handler(
                        verification_arguments, dict(verification_baseline), result,
                    )
                if target_tool == "vrcforge_observe_world_batch":
                    source_tool_result = result
            if core_call_audits:
                request_trace = {
                    "operationId": operation_id,
                    "targetTool": target_tool,
                    "unityCoreCallAudits": [dict(audit) for audit in core_call_audits],
                }
            result_status = str(result.get("status") or "").strip().casefold() if isinstance(result, Mapping) else ""
            if isinstance(result, Mapping) and (
                result.get("ok") is False
                or result.get("isError") is True
                or result_status == "failed"
                or (result.get("ok") is not True and result_status in {"denied", "rolled_back", "rollback_failed"})
            ):
                failure_layer = str(result.get("failureLayer") or "write_handler")[:80]
                if target_tool == "vrcforge_write_udonsharp_source" and result.get("sourceWriteConfirmed"):
                    checkpoint = self._finish_created_asset_checkpoint(checkpoint, result)
                raise _write_result_error(result, f"{target_tool} returned failure.", failure_layer)

            domain_receipt = _domain_write_receipt(result)
            completion_outcome = ensure_dict(
                redact_sensitive(
                    normalize_agent_tool_result(
                        domain_receipt,
                        tool_name=target_tool,
                        write=True,
                    )
                )
            )
            completion_status = completion_outcome.get("status")
            if completion_status in {"not_executed", "denied", "rolled_back", "rollback_failed"} or (
                completion_status == "unknown" and completion_outcome.get("error")
            ):
                failure_layer = "result_verification"
                raise _write_result_error(completion_outcome, "Write failed.", failure_layer)
            pending_execution = pending_execution_receipt(result)
            dispatch_invoked = bool(pending_execution and pending_execution.get("triggered") is True)
            job_pending = pending_execution is not None and not dispatch_invoked

            if gm_entry_pending:
                # Core has only scheduled entry into Play Mode.  The status
                # query owns the eventual connection/readback, so never run
                # the completion finalizer or claim a connected runtime here.
                completion_outcome["status"] = "pending"
                completion_outcome["summary"] = (
                    "Gesture Manager Play Mode entry was requested and is pending."
                )
                if isinstance(result, Mapping):
                    for key in (
                        "isPlayMode",
                        "moduleConnected",
                        "enterPlayModePending",
                        "playModeTransitionId",
                    ):
                        if key in result:
                            completion_outcome[key] = result[key]
                if recovery is not None:
                    recovery = self._finish_recovery_after_success(
                        recovery,
                        result=result,
                        gm_entry_pending=True,
                        completion_outcome=completion_outcome,
                    )

            receipt = dict(domain_receipt) if isinstance(domain_receipt, Mapping) else {}
            receipt_verified = receipt.get("verified") is True
            receipt_readback = receipt.get("readback")
            if write_handler.fresh_readback_required and not (
                receipt_verified and isinstance(receipt_readback, Mapping)
            ):
                failure_layer = "fresh_readback"
                failed_readback = (
                    dict(result) if isinstance(result, Mapping) else {"result": result}
                )
                failed_readback.update(
                    {
                        "ok": False,
                        "status": "failed",
                        "readbackState": "failed",
                        "error": (
                            "The write may have been applied, but the required exact fresh "
                            "readback was not verified."
                        ),
                    }
                )
                result = failed_readback
                raise AgentGatewayError(str(failed_readback["error"]))
            # Use the shared normalized facts as the settlement source. Raw
            # handler aliases remain available for details, but cannot override
            # a canonical unknown/no-write/pending result.
            mutation_started = completion_outcome.get("mutationStarted")
            if not isinstance(mutation_started, bool):
                mutation_started = receipt.get("mutationStarted")
            mutation_applied = completion_outcome.get("mutationApplied")
            if not isinstance(mutation_applied, bool):
                mutation_applied = receipt.get("mutationApplied")
            if not isinstance(mutation_applied, bool) and isinstance(receipt.get("changed"), bool):
                mutation_applied = receipt["changed"]
            persistence_state = (
                "pending" if operation_pending
                else str(completion_outcome.get("persistenceState") or "not_applicable")
            )
            completion_outcome.update(
                {
                    "operationId": operation_id,
                    "mutationStarted": mutation_started,
                    "mutationApplied": mutation_applied,
                    "persistenceState": persistence_state,
                }
            )
            strip_deleted_status_fields(completion_outcome)
            checkpoint = self._finish_created_asset_checkpoint(checkpoint, result, pending=operation_pending)
            if recovery is not None:
                recovery["checkpoint"] = checkpoint
                if not gm_entry_pending:
                    recovery = self._finish_recovery_after_success(
                        recovery,
                        result=result,
                        dispatch_invoked=dispatch_invoked,
                        job_pending=job_pending,
                        gm_entry_pending=False,
                        completion_outcome=completion_outcome,
                    )
            payload: dict[str, Any] = {
                "operationId": operation_id,
                "executionId": execution_id,
                "tool": target_tool,
                **checkpoint_skip_receipt,
                "status": str(completion_outcome.get("status") or "unknown"),
                "result": redact_sensitive(source_tool_result),
                "outcome": completion_outcome,
                "mutationStarted": mutation_started,
                "mutationApplied": mutation_applied,
                "persistenceState": persistence_state,
                "cleanupState": completion_outcome.get("cleanupState") or "not_applicable",
                "retryable": bool(completion_outcome.get("retryable", False)),
                "nextAction": completion_outcome.get("nextAction"),
            }
            if (
                write_handler.verification_finalize_handler is not None
                and receipt.get("schema") == "vrcforge.editor_state_completion.v1"
                and receipt_verified
                and isinstance(receipt_readback, Mapping)
                and not gm_entry_pending
            ):
                # Preserve the Core scheduling result and expose the independently
                # observed completion alongside it, including in operation resources.
                payload["completionVerification"] = redact_sensitive(result)
            if isinstance(result, Mapping) and isinstance(
                result.get("consoleVerification"), Mapping
            ):
                payload["consoleVerification"] = redact_sensitive(
                    dict(result["consoleVerification"])
                )
            if request_trace is not None:
                payload["requestTrace"] = request_trace
            if checkpoint is not None:
                payload["checkpoint"] = checkpoint
                if checkpoint.get("id"):
                    completion_outcome["checkpointId"] = checkpoint["id"]
            if recovery is not None:
                payload["recovery"] = recovery
            if settled_recoveries:
                payload["settledRecoveries"] = settled_recoveries
            payload = _unify_write_payload(
                payload,
                completion_outcome,
                pending_execution=pending_execution,
                dispatch_invoked=dispatch_invoked,
                job_pending=job_pending,
                observation_pending=operation_pending,
            )
            if patch_set is not None:
                payload["patchSet"] = patch_set
                self.register_patch_set_receipt(patch_set, payload)
            self._ports.append_audit(
                {
                    "event": "external_mcp_write_completed",
                    "modelReplyOrdinal": None,
                    "effect": "write",
                    "startedAt": request_started_at,
                    "endedAt": utc_now_iso(),
                    "dispatchStarted": handler_started,
                    **checkpoint_skip_receipt,
                    "operationId": operation_id,
                    "targetTool": target_tool,
                    "agent": str(agent_name or "mcp-agent")[:120],
                    "projectRoot": str(project_root or ""),
                    "resultSummary": summarize_params(
                        result if isinstance(result, dict) else {"result": result}
                    ),
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                }
            )
            return payload
        except Exception as exc:  # noqa: BLE001 - return facts; the external Agent owns replanning.
            if core_call_audits and request_trace is None:
                request_trace = {
                    "operationId": operation_id,
                    "targetTool": target_tool,
                    "unityCoreCallAudits": [dict(audit) for audit in core_call_audits],
                }
            exception_text = str(exc)
            legacy_exception_details = external_exception_details(exc)
            exception_raw_result = external_exception_raw_result(legacy_exception_details)
            if (not capture_started and (target_tool != groups.NAME or handler_started)
                    and should_record_write_return_on_error(checkpoint, checkpoint_skip_receipt, started=handler_started)):
                checkpoint = self._record_write_return(
                    checkpoint, exception_raw_result, recovery,
                    undo_ctx={"skip_receipt": checkpoint_skip_receipt, "target_tool": target_tool,
                              "arguments": arguments, "execution_id": execution_id,
                              "operation_id": operation_id, "approval_id": operation_id, "project_root": project_root},
                )
            if not handler_started and isinstance(checkpoint, Mapping) and checkpoint.get("ok") is False:
                source_failure_result = checkpoint_failure_result(checkpoint)
                failure_result = dict(source_failure_result)
            elif isinstance(source_tool_result, Mapping):
                # Preserve the Unity Core result as the external Agent's
                # authoritative failure object.  The Gateway may derive an
                # adjacent writeFailure/Console envelope, but must never
                # rewrite the lower-level code, reason, or payload.
                source_failure_result: dict[str, Any] = dict(source_tool_result)
                failure_result: dict[str, Any] = (
                    dict(result) if isinstance(result, Mapping) else dict(source_failure_result)
                )
                failure_result.setdefault("ok", False)
                failure_result.setdefault("status", "failed")
                failure_result.setdefault("error", exception_text)
                if handler_started and not any(
                    key in failure_result
                    for key in ("commitState", "committed", "mutationStarted")
                ):
                    failure_result["commitState"] = "unknown"
            elif isinstance(exception_raw_result, Mapping):
                source_failure_result = dict(exception_raw_result)
                failure_result = dict(source_failure_result)
                failure_result.setdefault("ok", False)
                failure_result.setdefault("status", "failed")
                failure_result.setdefault("error", exception_text)
                if handler_started and not any(
                    key in failure_result
                    for key in ("commitState", "committed", "mutationStarted")
                ):
                    failure_result["commitState"] = "unknown"
            elif isinstance(result, Mapping):
                source_failure_result = dict(result)
                failure_result = dict(source_failure_result)
                failure_result.setdefault("ok", False)
                failure_result.setdefault("status", "failed")
                failure_result.setdefault("error", exception_text)
                if handler_started and not any(
                    key in failure_result
                    for key in ("commitState", "committed", "mutationStarted")
                ):
                    failure_result["commitState"] = "unknown"
            else:
                failure_result = {
                    "ok": False,
                    "status": "failed",
                    "error": exception_text,
                    "mutationStarted": False if not handler_started else None,
                    "committed": False if not handler_started else None,
                    "commitState": "not_started" if not handler_started else "unknown",
                    "checkpointRecoveryRequired": False,
                }
                source_failure_result = dict(failure_result)
            if (
                write_handler.verification_finalize_handler is not None
                and not isinstance(failure_result.get("consoleVerification"), Mapping)
            ):
                verification_arguments = dict(arguments)
                verification_arguments.pop("_vrcforge_approved_execution", None)
                try:
                    with self._ports.resource_context_for_approval(prepared):
                        failure_result = ensure_dict(write_handler.verification_finalize_handler(
                            verification_arguments, dict(verification_baseline), failure_result,
                        ))
                except Exception as verification_exc:  # noqa: BLE001 - preserve the primary write failure.
                    failure_result["consoleVerification"] = {
                        "schema": "vrcforge.unity_console_verification.v1",
                        "status": "failed",
                        "code": "unity_console_after_capture_failed",
                        "summary": str(verification_exc)[:400],
                    }
            console_after = failure_result.get("consoleVerification")
            error_constructor_args: dict[str, Any] = {
                "error": failure_result.get("error") or exception_text,
                "failure_layer": failure_layer,
                "failure_phase": "before_write_handler" if not handler_started else "",
                "operation_kind": "write",
                "tool": target_tool,
                "tool_routing_started": False if not handler_started else None,
                "raw_result": failure_result,
                "exception": exc,
                "console_before": verification_baseline,
                "console_after": (
                    console_after if isinstance(console_after, Mapping) else {}
                ),
            }
            if not handler_started:
                error_constructor_args.update(
                    {
                        "mutation_started": False,
                        "committed": False,
                        "commit_state": "not_started",
                        "checkpoint_recovery_required": False,
                        "temporary_cleanup_required": False,
                    }
                )
            error_object = build_external_tool_error(**error_constructor_args)
            # Verification adds facts after dispatch; keep those in the failure
            # projection while preserving the original Core receipt verbatim.
            error_object["rawResult"] = source_failure_result
            write_failure = external_write_failure_view(error_object)
            if recovery is not None:
                recovery = self._finish_recovery_after_failure(
                    recovery,
                    exc_text=exception_text,
                    failure_result=failure_result,
                    write_failure=write_failure,
                )
            completion_outcome = _reconcile_failure_outcome(
                failure_result,
                write_failure,
                fallback_summary=f"{target_tool} failed.",
            )
            completion_outcome["operationId"] = operation_id
            payload = {
                "operationId": operation_id,
                **checkpoint_skip_receipt,
                "status": completion_outcome["status"],
                "result": redact_sensitive(source_failure_result),
                "error": str(source_failure_result.get("error") or exception_text),
                "outcome": completion_outcome,
                "writeFailure": write_failure,
                "errorDetails": redact_sensitive(error_object),
                "mutationStarted": completion_outcome.get("mutationStarted"),
                "mutationApplied": completion_outcome.get("mutationApplied"),
                "persistenceState": completion_outcome.get("persistenceState") or "unknown",
                "cleanupState": "complete" if confirmed_atomic_rollback_failure(failure_result, write_failure) else "unknown" if handler_started else "not_applicable",
                "retryable": False,
                "nextAction": completion_outcome.get("nextAction"),
            }
            guidance = _unresolved_write_guidance(error_object, ensure_dict(recovery))
            if groups.is_transaction(recovery) and self._is_unsettled_apply_recovery(recovery):
                guidance.update(recoveryId=recovery["id"], safeToRetry=False, restoreRequiresApproval=True)
            payload.update(guidance)
            payload["errorDetails"].update(guidance)
            if isinstance(failure_result.get("consoleVerification"), Mapping):
                payload["consoleVerification"] = redact_sensitive(
                    dict(failure_result["consoleVerification"])
                )
            if request_trace is not None:
                payload["requestTrace"] = request_trace
            if checkpoint is not None:
                payload["checkpoint"] = checkpoint
                if checkpoint.get("id"):
                    completion_outcome["checkpointId"] = checkpoint["id"]
            if recovery is not None:
                payload["recovery"] = recovery
            if settled_recoveries:
                payload["settledRecoveries"] = settled_recoveries
            payload = _unify_write_payload(payload, completion_outcome)
            self._ports.append_audit(
                {
                    "event": "external_mcp_write_failed",
                    "modelReplyOrdinal": None,
                    "effect": "write",
                    "startedAt": request_started_at,
                    "endedAt": utc_now_iso(),
                    "dispatchStarted": handler_started,
                    **checkpoint_skip_receipt,
                    "operationId": operation_id,
                    "targetTool": target_tool,
                    "agent": str(agent_name or "mcp-agent")[:120],
                    "projectRoot": str(project_root or ""),
                    "writeFailure": write_failure,
                    **({"requestTrace": request_trace} if request_trace is not None else {}),
                }
            )
            return payload
        finally:
            self.write_jobs.finish_footprint(checkpoint)
            with self._ports.state.shared_state_lock:
                self._ports.state.in_flight_apply_writes.pop(operation_id, None)
                self._wake_waiting_writes(project_key=project_lock_key or None)
            if project_lock_acquired:
                self._release_project_write(project_lock_key)

        return ""

    def _approval_project_root(self, approval: dict[str, Any]) -> str:
        arguments = ensure_dict(approval.get("arguments"))
        task_context = ensure_dict(approval.get("taskContext"))
        for key in ("projectRoot", "project_root", "projectPath", "project_path"):
            value = str(
                arguments.get(key)
                or approval.get(key)
                or task_context.get(key)
                or ""
            ).strip()
            if value:
                return value
        return ""

    def _ensure_approval_scope(
        self,
        approval: dict[str, Any],
        *,
        expected_project_root: str = "",
        global_only: bool = False,
    ) -> None:
        candidate = self._approval_project_root(approval)
        if global_only and candidate:
            raise AgentGatewayError("Approval does not belong to the current no-project context.", status_code=409)
        expected_key = normalize_filesystem_path(expected_project_root) if expected_project_root else ""
        if expected_key and candidate and normalize_filesystem_path(candidate) != expected_key:
            raise AgentGatewayError("Approval belongs to a different project.", status_code=409)

    def _set_approval_status(
        self,
        approval_id: str,
        status: str,
        *,
        expected_project_root: str = "",
        global_only: bool = False,
    ) -> dict[str, Any]:
        self._ports.signal_background_activity("approval_transition")
        with self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(approval_id)
            if not approval:
                approval = self._load_approval_from_audit(approval_id)
            if not approval:
                if self._reconcile_unrecoverable_linked_approval(approval_id):
                    raise AgentGatewayError(
                        "Approval could not be recovered after the runtime restarted; the linked goal now needs review.",
                        status_code=409,
                    )
                raise AgentGatewayError(f"Approval was not found: {approval_id}", status_code=404)
            self._ensure_approval_scope(
                approval,
                expected_project_root=expected_project_root,
                global_only=global_only,
            )
            approval = self._refresh_approval_expiry(approval)
            if status == "approved" and approval.get("status") == "applied":
                cached_receipt = approval.get("lastExecutionReceipt")
                clean_approval = redact_sensitive({k: v for k, v in approval.items() if k != "lastExecutionReceipt"})
                return {
                    "ok": True,
                    "alreadyApplied": True,
                    "approval": clean_approval,
                    **({"execution": copy.deepcopy(dict(cached_receipt))} if isinstance(cached_receipt, Mapping) else {}),
                }
            if status == "approved" and approval.get("status") == "partial":
                clean_approval = redact_sensitive({k: v for k, v in approval.items() if k != "lastExecutionReceipt"})
                return {"ok": True, "resumable": True, "approval": clean_approval}
            if approval.get("status") not in {"pending", "approved"} and status == "approved":
                return {"ok": False, "approval": redact_sensitive(dict(approval)), "message": f"Approval is {approval.get('status')}."}
            queued_partial = approval.get("status") == "partial" and any(t["id"] == approval_id for t in self._waiting_writes)
            if approval.get("status") not in {"pending", "approved"} and status == "rejected" and not queued_partial:
                return {"ok": False, "approval": redact_sensitive(dict(approval)), "message": f"Approval is {approval.get('status')}."}
            previous = dict(approval)
            approval["status"] = status
            approval[f"{status}At"] = utc_now_iso()
            self._ports.state.approvals[approval_id] = approval
            try:
                self._persist_pending_approvals_locked()
            except (OSError, UnicodeError, TypeError, ValueError) as exc:
                self._ports.state.approvals[approval_id] = previous
                raise AgentGatewayError(
                    "Approval decision could not be persisted safely.",
                    status_code=500,
                ) from exc
            permission_context = self.permission_audit_context()
            self._ports.append_audit({"event": f"approval_{status}", "approval": approval, **permission_context})
            self._runtime_run_append(
                {
                    "event": f"approval_{status}",
                    "status": status,
                    "approvalId": approval_id,
                    "approvalIds": [approval_id],
                    **permission_context,
                    "targetTool": approval.get("targetTool") or "",
                    "agent": approval.get("agentName") or "",
                    "projectRoot": self._approval_project_root(approval),
                    "messageSummary": summarize_text(str(approval.get("reason") or "")),
                }
            )
            payload: dict[str, Any] = {"ok": True, "approval": redact_sensitive(dict(approval))}
            if status == "rejected" and str(approval.get("goalDeliveryId") or "").strip():
                denied = self._goal.deny_approval(approval_id, reason="approval_denied")
                if denied is not None:
                    payload["goalDelivery"] = denied
            return payload

    def request_approval_revision(
        self,
        approval_id: str,
        *,
        reason: str = "",
        deny_reason_code: str = "",
        note: str = "",
        expected_project_root: str = "",
        global_only: bool = False,
    ) -> dict[str, Any]:
        self._ports.signal_background_activity("approval_transition")
        with self._ports.state.shared_state_lock:
            approval = self._ports.state.approvals.get(approval_id)
            if not approval:
                approval = self._load_approval_from_audit(approval_id)
            if not approval:
                raise AgentGatewayError(f"Approval was not found: {approval_id}", status_code=404)
            self._ensure_approval_scope(
                approval,
                expected_project_root=expected_project_root,
                global_only=global_only,
            )
            approval = self._refresh_approval_expiry(approval)
            status = str(approval.get("status") or "")
            if status != "pending" and not (status in {"approved", "partial"} and any(t["id"] == approval_id for t in self._waiting_writes)):
                return {"ok": False, "approval": redact_sensitive(dict(approval)), "message": f"Approval is {status}."}
            task_context = ensure_dict(approval.get("taskContext"))
            goal_delivery_id = str(approval.get("goalDeliveryId") or "").strip()
            if not goal_delivery_id and task_context.get("schema") != TASK_APPROVAL_CONTEXT_SCHEMA:
                return {
                    "ok": False,
                    "approval": redact_sensitive(dict(approval)),
                    "message": "Request Changes is available only for an approval linked to an active Agent task.",
                }
            if task_context.get("approvalRevisionUsed") is True:
                return {
                    "ok": False,
                    "approval": redact_sensitive(dict(approval)),
                    "message": "This Agent task already used its single approval revision.",
                }
            if not str(reason or "").strip():
                return {
                    "ok": False,
                    "approval": redact_sensitive(dict(approval)),
                    "message": "A change reason is required.",
                }
            if str(approval.get("revisionRequestedAt") or "").strip():
                return {"ok": False, "approval": redact_sensitive(dict(approval)), "message": "Revision already requested for this approval; exactly one revision is allowed."}
            previous = dict(approval)
            approval["status"] = "revision_requested"
            approval["revisionRequestedAt"] = utc_now_iso()
            approval["revisionReason"] = reason.strip()
            approval["denyReasonCode"] = deny_reason_code.strip()
            approval["revisionNote"] = note.strip()
            self._ports.state.approvals[approval_id] = approval
            try:
                self._persist_pending_approvals_locked()
            except (OSError, UnicodeError, TypeError, ValueError) as exc:
                self._ports.state.approvals[approval_id] = previous
                raise AgentGatewayError(
                    "Approval revision could not be persisted safely.",
                    status_code=500,
                ) from exc
            self._ports.append_audit({"event": "approval_revision_requested", "approval": approval})
            self._runtime_run_append(
                {
                    "event": "approval_revision_requested",
                    "status": "revision_requested",
                    "approvalId": approval_id,
                    "approvalIds": [approval_id],
                    "targetTool": approval.get("targetTool") or "",
                    "agent": approval.get("agentName") or "",
                    "projectRoot": self._approval_project_root(approval),
                    "messageSummary": summarize_text(note or reason),
                }
            )
            payload: dict[str, Any] = {"ok": True, "approval": redact_sensitive(dict(approval))}
            if str(approval.get("goalDeliveryId") or "").strip():
                denied = self._goal.deny_approval(approval_id, reason="approval_recovery_required")
                if denied is not None:
                    payload["goalDelivery"] = denied
            return payload

    def _refresh_approval_expiry(self, approval: dict[str, Any]) -> dict[str, Any]:
        approval = self._without_retired_scene_hold(approval)
        if approval.get("status") == "pending" and "expiresAt" in approval:
            # Pending approval is a durable user decision point.  Legacy
            # records may still carry the old ten-minute deadline; remove it
            # instead of silently turning the visible card into an expiry.
            legacy_expiry = approval.get("expiresAt")
            approval.pop("expiresAt", None)
            self._ports.state.approvals[str(approval.get("id"))] = approval
            try:
                self._persist_pending_approvals_locked()
            except (OSError, UnicodeError, TypeError, ValueError) as exc:
                approval["expiresAt"] = legacy_expiry
                self._ports.state.approvals[str(approval.get("id"))] = approval
                raise AgentGatewayError(
                    "Pending approval migration could not be persisted safely.",
                    status_code=500,
                ) from exc
        return approval

    def _without_retired_scene_hold(
        self, approval: dict[str, Any], config: AgentGatewayConfig | None = None,
    ) -> dict[str, Any]:
        """Interpret old pending records using the current handler's approval policy."""
        if not approval.get("scenePersistenceConfirmationRequired"):
            return approval
        target = str(approval.get("targetTool") or "")
        handler = self._ports.state.write_handlers.get(target)
        if handler is None:
            return approval
        approval = dict(approval)
        approval.pop("scenePersistenceConfirmationRequired", None)
        reason = str(approval.get("explicitApprovalReason") or "").strip()
        if reason.startswith((
            "Saving was deferred in this conversation. Explicitly approve this operation to write the scene to disk.",
            "Saving was deferred for the current task. Explicitly approve this operation to write the scene to disk.",
            "Visual feedback remains unresolved. Explicitly approve this operation if the scene may be saved now.",
        )) or not reason:
            # The old hold replaced the reason on runtime proposals. Reuse the
            # handler and permission decisions that produced an ordinary proposal.
            args, preview = ensure_dict(approval.get("arguments")), approval.get("preview")
            mode = normalize_execution_mode((config or self._ports.ensure_config()).execution_mode)
            manual_reason = ""
            if handler.manual_approval_resolver is not None:
                try:
                    manual_reason = str(handler.manual_approval_resolver(dict(args), preview) or "").strip()
                except Exception:
                    manual_reason = "The write handler's approval policy requires review."
            reason, _ = mandatory_write_confirmation(
                target, mode == "roslyn_full_auto", manual_reason, effect_declared=handler.effect_declared,
                restore_mode=args.get("restoreMode"),
            )
            if not reason and mode != "roslyn_full_auto":
                reason = manual_reason
                if not reason and mode == "auto":
                    reason = self._write_auto_manual_approval_reason(target, args, preview)
                    base, effective = resolve_write_risk(handler, args)
                    if not reason and base != effective:
                        reason = f"These arguments elevate the request from {base} to {effective} risk and require manual approval in Auto Approve mode."
            for key in ("requiresExplicitApproval", "autoApprovalBlocked", "explicitApprovalReason"):
                approval.pop(key, None)
            if reason:
                approval.update(requiresExplicitApproval=True, autoApprovalBlocked=True, explicitApprovalReason=reason)
        if self._approval_project_root(approval) and write_handler_allows_future_category(handler, approval):
            approval["allowFutureEligible"] = True
        else:
            approval.pop("allowFutureEligible", None)
        return approval

    def _load_approval_from_audit(self, approval_id: str) -> dict[str, Any] | None:
        return None

    def recover_native_results(self, session_id: str, snapshot: dict[str, Any], pending: set[str]) -> dict[str, str]:
        """Read applied results and live approval dispositions without executing them."""
        if not pending:
            return {}
        binding, turn_id = snapshot["binding"], snapshot["turnId"]
        recovered: dict[str, str] = {}
        for approval in self._ports.state.approvals.copy().values():
            context = ensure_dict(approval.get("taskContext"))
            owner = ensure_dict(context.get("_nativeConversation"))
            ref = ensure_dict(context.get("_nativeConversationRef"))
            call_id = context.get("_nativeCallId")
            if (
                approval.get("status") in {"pending", "approved"}
                and isinstance(call_id, str) and call_id in pending
                and context.get("sessionId") == session_id
                and (owner.get("turnId") or context.get("turnId")) == turn_id
                and (owner.get("binding") or ref.get("binding")) == binding
            ):
                recovered[call_id] = json.dumps({
                    "status": "approval_pending",
                    "reason": "awaiting_approval_decision",
                    "observations": [],
                })
        for event in iter_applied_events(self._ports.audit_log_path(), "nativeResult", session_id, binding, turn_id):
            result = event.get("nativeResult")
            if not isinstance(result, dict):
                continue
            call_id = result.get("callId")
            if (isinstance(call_id, str) and call_id in pending and result.get("sessionId") == session_id
                    and result.get("binding") == binding and result.get("turnId") == turn_id
                    and isinstance(result.get("content"), dict)):
                recovered[call_id] = json.dumps(result["content"], ensure_ascii=False)
        return recovered

    def _reconcile_unrecoverable_linked_approval(self, approval_id: str) -> bool:
        linked = self._goal.delivery_for_approval(approval_id)
        if linked is None:
            return False
        self._goal.reconcile_missing_approvals(set(self._ports.state.approvals))
        return True
