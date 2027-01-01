"""Small, transport-neutral result semantics for agent tool calls.

This module deliberately does not own execution, persistence, evidence storage,
or workflow state.  It only prevents an outer caller from turning a nested tool
failure or an unverified write into a successful completion claim.
"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
import math
from os.path import normcase, normpath
import re
from typing import Any
from backend.context.page_progress import INCOMPLETE_READ_FLAGS, page_progress, preferred_page
from tool_failure_guidance import failure_guidance, instruction, search_error, warn_incomplete_tool_receipt

from external_tool_result_contract import (
    INCOMPLETE_OPERATION_STATES,
    READ_STATUS_SET,
    WRITE_STATUS_SET,
    canonical_result_facts,
    classify_receipt_status,
    is_gesture_manager_entry_pending,
    prioritize_result_sources,
    no_change_observation,
    read_page_views,
    readback_error,
    receipt_operation_status,
    strip_deleted_status_fields,
)


TOOL_RESULT_SCHEMA = "vrcforge.tool_result.v1"
INTERNAL_TOOL_DIAGNOSTICS_SCHEMA = "vrcforge.internal_tool_diagnostics.v1"


_FAILED_STATUSES = frozenset(
    {"error", "failed", "failure", "timed_out", "timeout", "unavailable"}
)
_NEEDS_ACTION_STATUSES = frozenset(
    {
        "approval_required",
        "awaiting_approval",
        "blocked",
        "needs_input",
        "needs_user_action",
        "pending_approval",
        "user_confirmation_required",
        "waiting_for_answer",
        "waiting_for_approval",
    }
)
_TOP_LEVEL_PENDING_STATUSES = frozenset(
    {"pending", "approval_pending", "queued_for_approval"}
)
_SUCCESSFUL_EXECUTION_STATUSES = frozenset(
    {"ok", "success", "executed", "completed", "done", "passed"}
)
TERMINAL_JOB_STATUSES = _FAILED_STATUSES | _SUCCESSFUL_EXECUTION_STATUSES | {
    "done", "not_executed", "denied", "rollback_failed",
    "cancelled", "canceled", "expired", "interrupted", "not_found", "no_change", "not_started",
    "partial", "incomplete", "rolled_back",
}
_UNSUCCESSFUL_JOB_STATUSES = {"expired", "not_found", "not_started"}
UNSETTLED_RESULT_STATUSES = (_FAILED_STATUSES | _NEEDS_ACTION_STATUSES | _TOP_LEVEL_PENDING_STATUSES
                             | INCOMPLETE_OPERATION_STATES | _UNSUCCESSFUL_JOB_STATUSES)
_CARRIER_KEYS = (
    "structuredContent",
    "result",
    "rawResult",
    "entrypoint",
    "toolResult",
)
_KNOWN_NESTED_KEYS = (*_CARRIER_KEYS, "errorDetails")


def _status(value: Any) -> str:
    return str(value or "").strip().casefold().replace("-", "_")


def _views(value: Any, *, nested_keys: tuple[str, ...] = _KNOWN_NESTED_KEYS) -> list[Mapping[str, Any]]:
    if not isinstance(value, Mapping):
        return []
    pending: list[tuple[Mapping[str, Any], int]] = [(value, 0)]
    result: list[Mapping[str, Any]] = []
    seen: set[int] = set()
    while pending and len(result) < 12:
        current, depth = pending.pop(0)
        identity = id(current)
        if identity in seen:
            continue
        seen.add(identity)
        result.append(current)
        if depth >= 3:
            continue
        for key in nested_keys:
            nested = current.get(key)
            if isinstance(nested, Mapping):
                pending.append((nested, depth + 1))
    return result


def _first_text(views: list[Mapping[str, Any]], keys: tuple[str, ...]) -> str:
    for view in views:
        for key in keys:
            value = view.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()[:600]
    return ""


def _operation_owner(receipt: Mapping[str, Any]) -> Mapping[str, Any]:
    """Unwrap result carriers only; diagnostics and verification describe other scopes."""
    current = receipt
    for _ in range(4):
        if (current.get("operationStatus") or current.get("toolExecutionStatus")
                or "completionKnown" in current or current.get("partial") is True
                or current.get("commitState") in ("partial", "rolled_back")
                or _status(current.get("status")) in INCOMPLETE_OPERATION_STATES):
            return current
        child = next((current[k] for k in ("structuredContent", "result", "rawResult", "toolResult", "entrypoint")
                      if isinstance(current.get(k), Mapping)), None)
        if child is None:
            break
        current = child
    return receipt


def runtime_observation_receipt(value: Any) -> Mapping[str, Any] | None:
    """Find the domain receipt, never infer a job from generic pending status."""
    return next((view for view in _views(value)
        if view.get("schema") == "vrcforge.runtime_observation.v1"
        and re.fullmatch(r"[0-9a-f]{32}", str(view.get("jobId") or ""))
        and isinstance(view.get("avatarPath"), str) and view["avatarPath"]
        and isinstance(view.get("coreIdentity"), str) and view["coreIdentity"]), None)


def verified_observation_completion(observation: Mapping[str, Any]) -> bool:
    return (observation.get("status") == "completed" and observation.get("verified") is True
            and isinstance(observation.get("readback"), Mapping))


def paged_observation_status(arguments, result):
    """A page can prove the poll finished, without claiming it contains all frames."""
    observation = runtime_observation_receipt(result)
    if (not observation or observation.get("ok") is False or not verified_observation_completion(observation)
            or observation["jobId"] != arguments.get("jobId") or observation["avatarPath"] != arguments.get("avatarPath")):
        return None
    return {key: observation[key] for key in ("jobId", "avatarPath", "status", "verified")}


def job_receipt(value: Any) -> Mapping[str, Any] | None:
    """Find an existing job handle, without guessing its owning tool."""
    return next((view for view in _views(value)
        if isinstance(view.get("jobId", view.get("job_id")), str)
        and view.get("jobId", view.get("job_id")).strip()), None)


def job_poll_state(payload: Mapping[str, Any], job_id: str) -> str:
    receipt = job_receipt(payload)
    if not receipt or receipt.get("jobId", receipt.get("job_id")) != job_id:
        return ""
    if str(receipt.get("status") or "").casefold() in TERMINAL_JOB_STATUSES:
        return "terminal"
    return "pending" if pending_execution_receipt(payload) is not None else ""


def job_status_for_handoff(status: Any) -> str:
    """Only an observed outcome settles the existing job."""
    status = _status(status)
    if status in _SUCCESSFUL_EXECUTION_STATUSES:
        return "completed"
    if status in {"cancelled", "canceled", "interrupted"}:
        return "cancelled" if status != "interrupted" else status
    if status in TERMINAL_JOB_STATUSES - _UNSUCCESSFUL_JOB_STATUSES:
        return status
    return ""


def interrupted_import_poll(value: Any, project_path: str) -> dict[str, Any] | None:
    """Recover the existing job observation after an approved import's poll failed."""
    job = job_receipt(value)
    if (not isinstance(project_path, str) or not project_path or not job or job.get("kind") != "unitypackage_import"
            or job.get("failureLayer") != "unity_core_job_polling"
            or job.get("status") not in {"transport_error", "timeout"}
            or job.get("commitState") != "unknown" or job.get("safeToRetry") is not False
            or job.get("requestMayHaveCommitted") is not True):
        return None
    job_id, last = job.get("jobId"), job.get("unityJobState")
    if (not isinstance(job_id, str) or not re.fullmatch(r"[0-9a-f]{32}", job_id)
            or not isinstance(last, Mapping) or last.get("jobId") != job_id
            or last.get("status") not in {"pending", "queued", "running", "readback_pending"}):
        return None
    # Older receipts carried prose here. Resolve their arguments from the original
    # write and its validated Core receipt, never from the diagnostic text.
    route = job.get("nextAction")
    if isinstance(route, Mapping):
        args = route.get("arguments")
        if (route.get("tool") != "vrcforge_get_unitypackage_import_status"
                or not isinstance(args, Mapping) or args.get("jobId") != job_id
                or not isinstance(args.get("projectPath"), str)
                or normcase(normpath(args["projectPath"])) != normcase(normpath(project_path))):
            return None
        project_path = args["projectPath"]
    return {"tool": "vrcforge_get_unitypackage_import_status",
            "arguments": {"projectPath": project_path, "jobId": job_id}}


def observed_import_job_status(value: Any, tool: str, arguments: Any, route: Any) -> str:
    """Match the terminal package receipt to the read requested by the interrupted write."""
    if (tool != "vrcforge_get_unitypackage_import_status" or not isinstance(route, Mapping)
            or route.get("tool") != tool or not isinstance(expected := route.get("arguments"), Mapping)
            or not isinstance(arguments, Mapping) or arguments.get("jobId") != expected.get("jobId")):
        return ""
    project = expected.get("projectPath")
    if not isinstance(project, str) or not project:
        return ""
    project = normcase(normpath(project))
    def same_project(path: Any) -> bool:
        return isinstance(path, str) and normcase(normpath(path)) == project
    if not same_project(arguments.get("projectPath")):
        return ""
    return next((_status(view["status"]) for view in _views(value, nested_keys=_CARRIER_KEYS)
                 if view.get("jobId") == expected.get("jobId") and view.get("pending") is False
                 and _status(view.get("status")) in TERMINAL_JOB_STATUSES
                 and (same_project(view.get("projectPath"))
                      or "projectPath" not in view and view.get("ok") is False)), "")


def pending_execution_receipt(value: Any) -> Mapping[str, Any] | None:
    """Recognize accepted work whose callback or job has not finished."""
    for view in _views(value):
        if (view.get("triggered") is True and view.get("state") == "invoked"
                and view.get("resultVerification") == "pending"):
            return view
    job = job_receipt(value)
    if job is None or job.get("completedAt"):
        return None
    status = _status(job.get("status"))
    if status and status not in TERMINAL_JOB_STATUSES | _NEEDS_ACTION_STATUSES | {"unknown"}:
        return job
    return None


def _bounded_text_list(value: Any, *, limit: int = 6) -> list[str]:
    if not isinstance(value, (list, tuple)):
        return []
    result: list[str] = []
    for item in value[:limit]:
        text = str(item or "").strip()
        if text and text[:240] not in result:
            result.append(text[:240])
    return result


def _structured_error(views: list[Mapping[str, Any]]) -> dict[str, Any]:
    """Project only the bounded error fields that tools deliberately expose."""

    source: Mapping[str, Any] | None = None
    for view in views:
        candidate = view.get("error")
        if isinstance(candidate, Mapping):
            source = candidate
            break
    source = source or {}
    error_type = str(source.get("type") or "").strip()[:80]
    code = str(
        source.get("code")
        or source.get("causeCode")
        or source.get("errorCode")
        or _first_text(views, ("causeCode", "code", "errorCode"))
        or ""
    ).strip()[:120]
    retryable_value = source.get("retryable")
    if not isinstance(retryable_value, bool):
        retryable_value = next(
            (
                view.get("retryable")
                for view in views
                if isinstance(view.get("retryable"), bool)
            ),
            None,
        )
    # Use the same action aliases and source priority as the public result.
    # Structured tool requests stay intact in nextAction; this human-readable
    # error list contains only instructions that the tool actually supplied.
    next_actions = canonical_result_facts([source, *views]).get("nextAction")
    if isinstance(next_actions, str):
        next_actions = [next_actions]
    elif isinstance(next_actions, (list, tuple)):
        next_actions = [item for item in next_actions if isinstance(item, str)]
    projected = {
        "type": error_type,
        "code": code,
        "likelyCauses": _bounded_text_list(source.get("likelyCauses")),
        "nextActions": _bounded_text_list(next_actions),
        "retryable": retryable_value,
        "summary": _first_text([source], ("summary", "message", "reason")),
    }
    for key, limit in (
        ("provider", 80),
        ("providerLabel", 120),
        ("model", 180),
        ("source", 40),
        ("disposition", 80),
    ):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            projected[key] = value.strip()[:limit]
    retain_images = source.get("retainImages")
    if isinstance(retain_images, bool):
        projected["retainImages"] = retain_images
    return projected


def _structured_error_route_fields(projected_error: Mapping[str, Any]) -> dict[str, Any]:
    route: dict[str, Any] = {}
    for key in (
        "provider",
        "providerLabel",
        "model",
        "source",
        "retainImages",
        "disposition",
    ):
        value = projected_error.get(key)
        if value not in (None, ""):
            route[key] = value
    return route


def _verification(
    views: list[Mapping[str, Any]],
    *,
    write: bool,
) -> tuple[dict[str, Any], bool, bool]:
    checks: list[dict[str, Any]] = []
    needs_user_action = False
    explicit_state = ""
    visual_required = any(
        view.get("visualRequired") is True
        or (
            isinstance(view.get("verification"), Mapping)
            and "visual"
            in {
                str(item).strip().casefold()
                for item in (
                    view["verification"].get("required")
                    if isinstance(view["verification"].get("required"), (list, tuple, set))
                    else [view["verification"].get("required")]
                )
                if item is not None
            }
        )
        for view in views
    )
    for view in views:
        if view.get("readbackVerified") is True and readback_error(view) is None:
            check = {"kind": "readback", "state": "passed"}
            if check not in checks:
                checks.append(check)
        elif view.get("readbackVerified") is False or readback_error(view) is not None:
            check = {"kind": "readback", "state": "failed"}
            if check not in checks:
                checks.append(check)
            needs_user_action = True

        verification = view.get("verification")
        if isinstance(verification, Mapping):
            state = _status(verification.get("state"))
            if state:
                explicit_state = state
            if state in {"failed", "needs_user_action", "awaiting_approval", "pending"}:
                needs_user_action = True

        visual = view.get("visualProof")
        if isinstance(visual, Mapping):
            visual_state = _status(visual.get("status"))
            if visual_state in {"failed", "missing", "unavailable"}:
                check = {"kind": "visual", "state": visual_state}
                if check not in checks:
                    checks.append(check)
                if write and visual_required:
                    needs_user_action = True
            elif visual_state in {"ok", "passed", "verified"}:
                check = {"kind": "visual", "state": "passed"}
                if check not in checks:
                    checks.append(check)

    if any(check["state"] == "failed" and (check["kind"] == "console" or not write) for check in checks):
        state = "failed"
    elif needs_user_action:
        state = "needs_user_action"
    elif explicit_state in {"ok", "passed", "verified"} or checks:
        state = "passed"
    elif explicit_state:
        state = explicit_state
    else:
        state = "not_required"
    return {"state": state, "checks": checks}, needs_user_action, visual_required


def _evidence_refs(views: list[Mapping[str, Any]]) -> list[dict[str, str]]:
    refs: list[dict[str, str]] = []
    for view in views:
        evidence = view.get("evidence")
        if not isinstance(evidence, list):
            continue
        for item in evidence[:12]:
            if not isinstance(item, Mapping):
                continue
            ref = str(item.get("ref") or "").strip()
            if not ref:
                continue
            row = {"ref": ref[:160]}
            for key in ("kind", "sha256"):
                text = str(item.get(key) or "").strip()
                if text:
                    row[key] = text[:160]
            if row not in refs:
                refs.append(row)
    return refs


def _bounded_value(value: Any, *, depth: int = 0, seen: set[int] | None = None) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, str):
        return value[:600]
    if depth >= 3:
        return "[bounded]"
    active = seen if seen is not None else set()
    marker = id(value)
    if marker in active:
        return "[cycle]"
    active.add(marker)
    if isinstance(value, Mapping):
        bounded: dict[str, Any] = {}
        for key, item in list(value.items())[:24]:
            bounded[str(key)[:120]] = _bounded_value(item, depth=depth + 1, seen=active)
        active.discard(marker)
        return bounded
    if isinstance(value, (list, tuple)):
        bounded_list = [_bounded_value(item, depth=depth + 1, seen=active) for item in value[:24]]
        active.discard(marker)
        return bounded_list
    active.discard(marker)
    return str(value)[:600]


def _canonical_cause(views: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    """Project the exact bounded failure cause shared by every transport."""
    source: Mapping[str, Any] | None = None
    for view in views:
        for key in ("failureCause", "cause"):
            candidate = view.get(key)
            if isinstance(candidate, Mapping):
                source = candidate
                break
        if source is None and (
            any(
                view.get(key) not in (None, "")
                for key in (
                    "failureLayer",
                    "failurePhase",
                    "category",
                    "code",
                    "causeCode",
                    "errorCode",
                    "reason",
                )
            )
            or (
                isinstance(view.get("error"), str)
                and bool(str(view.get("error") or "").strip())
            )
        ):
            source = view
        if source is None:
            for key in ("errorDetails", "exception", "error"):
                candidate = view.get(key)
                if isinstance(candidate, Mapping):
                    source = candidate
                    break
        if source is not None:
            break
    if source is None:
        source = next(
            (
                view
                for view in views
                if any(
                    view.get(key) not in (None, "")
                    for key in (
                        "failureLayer",
                        "failurePhase",
                        "category",
                        "code",
                        "causeCode",
                        "errorCode",
                        "error",
                        "reason",
                    )
                )
            ),
            None,
        )
    if source is None:
        return None
    nested_details = source.get("details")
    nested_details = nested_details if isinstance(nested_details, Mapping) else {}
    fields = {
        "layer": source.get("failureLayer") or source.get("layer") or nested_details.get("failureLayer") or nested_details.get("layer"),
        "phase": source.get("failurePhase") or source.get("phase") or nested_details.get("failurePhase") or nested_details.get("phase"),
        "category": source.get("category") or source.get("type") or nested_details.get("category") or nested_details.get("type"),
        "code": source.get("errorCode") or source.get("causeCode") or source.get("code") or nested_details.get("errorCode") or nested_details.get("causeCode") or nested_details.get("code"),
        "message": source.get("message") or source.get("error") or source.get("reason") or nested_details.get("message") or nested_details.get("error") or nested_details.get("reason"),
    }
    if isinstance(fields["message"], Mapping):
        fields["message"] = _first_text([fields["message"]], ("summary", "message", "reason"))
    cause = {
        key: str(value).strip()[:600]
        for key, value in fields.items()
        if value not in (None, "")
    }
    for key in ("mutationStarted", "committed"):
        value = source.get(key)
        if isinstance(value, (bool, str)):
            cause[key] = str(value).strip()[:80] if isinstance(value, str) else value
    nested = source.get("causes")
    if isinstance(nested, (list, tuple)):
        cause["causes"] = _bounded_value(nested)[:6]
    return cause or None


def _internal_failure_diagnostics(views: list[Mapping[str, Any]]) -> dict[str, Any] | None:
    # A domain result may already carry the authoritative diagnostics (for
    # example Unity exception type/message/innerChain).  Preserve that exact
    # projection across transports instead of replacing it with a wrapper
    # error snapshot merely because one boundary also emits errorDetails.
    for view in views:
        explicit = view.get("diagnostics")
        if isinstance(explicit, Mapping):
            bounded = _bounded_value(explicit)
            if isinstance(bounded, dict) and isinstance(explicit.get("editorWait"), dict):
                bounded["editorWait"] = deepcopy(explicit["editorWait"])
            return bounded if isinstance(bounded, dict) else None
    source: Mapping[str, Any] | None = None
    for view in views:
        candidate = view.get("errorDetails")
        if isinstance(candidate, Mapping) and str(candidate.get("schema") or "") == "vrcforge.external_tool_error.v1":
            source = candidate
            break
        if str(view.get("schema") or "") == "vrcforge.external_tool_error.v1":
            source = view
            break
    if source is None:
        return None
    bounded = _bounded_value(source)
    details = source.get("details")
    editor_wait = details.get("editorDiagnostics") if isinstance(details, Mapping) else None
    return {
        "schema": INTERNAL_TOOL_DIAGNOSTICS_SCHEMA,
        "sourceError": bounded if isinstance(bounded, dict) else {},
        **({"editorWait": deepcopy(editor_wait)} if isinstance(editor_wait, dict) else {}),
    }


def _receipt_text(value: object, limit: int | None) -> str:
    """Scrub credentials while preserving exact local executable selectors."""
    from credential_redaction import redact_credential_text

    text = redact_credential_text(str(value or ""))
    return text[:limit] if limit is not None else text


def _one_line_success_summary(text: str) -> str:
    line = next((line.strip() for line in text.splitlines() if line.strip()), "Tool completed.")
    return re.split(r"(?<=[.!?])\s|(?<=[。！？])", line, maxsplit=1)[0][:240]


def _console_errors_from_views(views: list[Mapping[str, Any]]) -> list[Any]:
    errors: list[Any] = []
    for view in views:
        direct = view.get("consoleErrors")
        if isinstance(direct, list):
            for item in direct:
                if item not in errors and len(errors) < 20:
                    errors.append(_bounded_value(item))
        console = view.get("consoleVerification")
        if isinstance(console, Mapping) and isinstance(console.get("errors"), list):
            for item in console["errors"]:
                if item not in errors and len(errors) < 20:
                    errors.append(_bounded_value(item))
    return errors


def _success_receipt_fields(
    value: Any, outcome: Mapping[str, Any], *, write: bool,
) -> dict[str, Any]:
    outcome_status = str(outcome.get("status") or "")
    if outcome_status not in {"done", "ok", "empty", "truncated"}:
        return {}
    from planner_structured_tool_evidence import project_structured_tool_evidence, project_tool_references

    result: dict[str, Any] = {"summary": _one_line_success_summary(_receipt_text(outcome.get("summary"), None))}
    references = project_tool_references(value, sanitize_text=_receipt_text)
    if references["data"]:
        result["references"] = references["data"]
    if references["truncated"]:
        result["referencesTruncated"] = True
    if not write or outcome_status != "done":
        return result

    # An observed readback is owned by the receipt that reports verification.
    # Approval/request parameters and an unrelated nested payload cannot be it.
    for view in _views(value, nested_keys=(*_CARRIER_KEYS, "payload", "completionVerification")):
        observation = no_change_observation(view)
        if observation:
            result["readbackEvidence"] = _bounded_value(observation)
            if "readback" in observation:
                result["readback"] = deepcopy(result["readbackEvidence"]["readback"])
            break
        in_memory_attested = (
            view.get("persistedReadback") is False
            and view.get("inMemoryReadback") is True
            and view.get("readbackVerified") is True
        )
        if (view.get("verified") is False or view.get("readbackVerified") is False
                or (view.get("persistedReadback") is False and not in_memory_attested)
                or view.get("preview") is True):
            continue
        attested = view.get("persistedReadback") is True or view.get("readbackVerified") is True or in_memory_attested
        readback = view.get("readback")
        if isinstance(readback, (Mapping, list)) and readback and (attested or view.get("verified") is True or outcome_status == "done"):
            evidence = project_structured_tool_evidence(
                {"readback": readback}, sanitize_text=_receipt_text, max_chars=2000)
            if evidence["data"].get("readback"):
                result["readbackEvidence"] = evidence["data"]
                result["readback"] = deepcopy(evidence["data"]["readback"])
                if evidence["truncated"]:
                    result["readbackEvidence"]["truncated"] = True
                break
        if attested and "readbackEvidence" not in result:
            # Older producers recorded the fact of readback without its body.
            # Preserve the attestation as stated, and keep looking for details.
            result["readbackEvidence"] = {
                key: True for key in ("readbackVerified", "persistedReadback", "inMemoryReadback") if view.get(key) is True
            }
    return result


def native_success_receipt(step: Mapping[str, Any]) -> dict[str, Any]:
    """Add structured, bounded success fields to the model's native receipt."""
    outcome = step.get("outcome")
    if not isinstance(outcome, Mapping) or outcome.get("status") not in {"done", "ok", "empty", "truncated"}:
        return {}
    source = step.get("result")
    # Retained old/replayed results can precede the shared receipt projection.
    fields = _success_receipt_fields(
        source,
        outcome,
        write=step.get("kind") in {"write", "shell"} or outcome.get("status") == "done" or "persistenceState" in outcome,
    )
    for key in ("references", "referencesTruncated", "readbackEvidence", "readback", "changed", "consoleVerification"):
        if key in outcome:
            fields[key] = deepcopy(outcome[key])
    data = outcome.get("data")
    if isinstance(data, Mapping) and data.get("journalWarnings"):
        fields["journalWarnings"] = deepcopy(data["journalWarnings"])
    return fields


def _readback_target(views: list[Mapping[str, Any]], *, fallback: str = "") -> str:
    """Return the most specific readback target named by the receipt or its tool fallback."""
    keys = (
        "readbackTarget",
        "targetPath",
        "assetPath",
        "scenePath",
        "prefabPath",
        "controllerPath",
        "materialPath",
        "objectPath",
        "gameObjectPath",
        "avatarPath",
        "path",
        "target",
        "targetName",
        "targetTool",
        "tool",
        "toolName",
    )
    for view in views:
        for key in keys:
            val = view.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:240]
        for list_key in ("affectedTargets", "affectedFiles", "paths"):
            items = view.get(list_key)
            if isinstance(items, (list, tuple)):
                for item in items:
                    if isinstance(item, str) and item.strip():
                        return item.strip()[:240]
    return fallback.strip()[:240] if fallback else ""


def normalize_agent_tool_result(
    value: Any,
    *,
    fallback_summary: str = "",
    write: bool,
    surface: str = "internal",
    tool_name: str = "",
) -> dict[str, Any]:
    """Return one bounded semantic envelope without copying arbitrary dumps."""

    views = _views(value)
    causal_views = prioritize_result_sources(views)
    verification, verification_needs_action, visual_required = _verification(views, write=write)
    gm_entry_pending = any(
        is_gesture_manager_entry_pending(str(view.get("tool") or ""), view)
        for view in views
    )
    pending_execution = pending_execution_receipt(value)
    job = job_receipt(value)
    receipt = views[0] if views else {}
    if not views and not write and value is not None:
        receipt = {"ok": True}
    owner = _operation_owner(receipt)
    running_write_without_job = (
        write
        and pending_execution is None
        and not gm_entry_pending
        and any(
            _status(view.get("status")) == "running"
            and view.get("mutationStarted") is True
            and _status(view.get("commitState")) == "unknown"
            for view in views
        )
    )
    ordered_status_views = [owner, *[view for view in causal_views if view is not owner]]
    status, invalid_explicit_status = classify_receipt_status(
        owner,
        write=write,
        views=ordered_status_views,
        verification_needs_action=verification_needs_action,
        visual_required=visual_required,
        gm_entry_pending=gm_entry_pending,
        pending_execution=pending_execution,
        running_write_without_job=running_write_without_job,
    )
    if (status == "done" and write and receipt.get("committed") is False
            and receipt.get("persistent") is not False and receipt.get("persistenceState") != "not_applicable"
            and owner is not receipt and owner.get("persistent") is False):
        # A verified session action cannot establish that the enclosing asset write completed.
        status, invalid_explicit_status = classify_receipt_status(receipt, write=True)
        verification, _, _ = _verification([receipt], write=True)
    if invalid_explicit_status:
        warn_incomplete_tool_receipt(
            f"Unrecognized tool receipt status {owner.get('status')!r}; falling back to {status!r}."
        )

    failed_view: Mapping[str, Any] | None = None
    for view in views:
        if (
            view.get("isError") is True
            or view.get("ok") is False
            or view.get("success") is False
            or (view is job and _status(view.get("status")) in _UNSUCCESSFUL_JOB_STATUSES)
            or _status(view.get("persistenceState")) in _FAILED_STATUSES
            or _status(view.get("readbackState")) in _FAILED_STATUSES
            or view.get("readbackVerified") is False
            or _status(view.get("toolExecutionStatus")) in _FAILED_STATUSES
            or _status(view.get("status")) in (_FAILED_STATUSES | {"not_executed", "denied", "rollback_failed", "partial", "rolled_back"})
        ):
            failed_view = view
            break

    is_incomplete_or_error = status in {
        "failed",
        "partial",
        "unknown",
        "not_executed",
        "denied",
        "rollback_failed",
        "rolled_back",
        "awaiting_approval",
    }
    pending_readback_target = (
        _readback_target(causal_views, fallback=str(tool_name or "").strip())
        if write and status == "pending" and not pending_execution
        else ""
    )
    error: dict[str, Any] | None = None
    missing_read_cause = False
    if running_write_without_job:
        summary = "The write is still reported as running but has no job handle; completion is unknown."
        error = {
            "type": "execution",
            "code": "running_write_without_job_handle",
            "retryable": False,
            "likelyCauses": [],
            "nextActions": ["Inspect the exact target before retrying; do not repeat the write."],
        }
    elif gm_entry_pending:
        summary = "Gesture Manager Play Mode entry was requested and is pending."
    elif pending_execution and not (status in {"unknown", "partial"} and failed_view is not None):
        dispatch = pending_execution if pending_execution.get("triggered") is True else None
        summary = (
            "The command was invoked; inspect its actual result without repeating the dispatch."
            if dispatch else (
                f"Last reported job state: {pending_execution.get('lastKnownStatus') or pending_execution.get('status')}. "
                "Poll the existing job for its result."
            )
        )
        verification = {"state": "pending", "checks": []}
    elif status == "awaiting_approval":
        projected_error = _structured_error(causal_views)
        if verification_needs_action and not any(view.get("question") for view in views):
            summary = (
                "The tool action was not accepted as complete because required verification "
                "did not pass; inspect the result and choose the next action."
            )
        else:
            summary = (
                _first_text(causal_views, ("error", "reason", "message", "summary"))
                or projected_error["summary"]
                or "The tool action needs user approval or input before it can continue."
            )
        if projected_error["code"] or projected_error["type"] or projected_error["summary"] or verification_needs_action:
            error = {
                "type": projected_error["type"] or ("validation" if verification_needs_action else "user_action"),
                "code": projected_error["code"] or ("verification_required" if verification_needs_action else "user_action_required"),
                "likelyCauses": projected_error["likelyCauses"],
                "nextActions": projected_error["nextActions"] or [
                    "Inspect the tool result and complete the required verification or approval."
                ],
                "retryable": projected_error["retryable"] if isinstance(projected_error["retryable"], bool) else False,
                **_structured_error_route_fields(projected_error),
            }
    elif is_incomplete_or_error and (failed_view is not None or status in {"failed", "denied", "not_executed", "rollback_failed", "partial"}):
        failure_views = prioritize_result_sources(([failed_view] if failed_view is not None else []) + causal_views)
        reported_incomplete = status == "unknown" and (
            owner.get("completionKnown") is False or _status(owner.get("status")) == "unknown"
        )
        if reported_incomplete and isinstance(owner.get("error"), Mapping):
            failed_checks = [
                view for view in failure_views
                if view is not owner and _status(view.get("status")) in _FAILED_STATUSES
                and (view.get("code") or view.get("errorCode") or view.get("causeCode"))
            ]
            if failed_checks:
                failure_views = failed_checks
        projected_error = _structured_error(failure_views)
        summary = (_first_text(failure_views, ("error", "message")) or projected_error["summary"]
                   or _first_text(failure_views, ("reason",)))
        if failed_view is not None and failed_view.get("isError") is True and not summary:
            content = failed_view.get("content")
            if isinstance(content, (list, tuple)):
                for item in content[:6]:
                    if isinstance(item, Mapping) and isinstance(item.get("text"), str) and item["text"].strip():
                        summary = item["text"].strip()[:600]
                        break
        summary = summary or _first_text(views, ("summary",))
        # A generated display label is not a diagnosis or a catalogue query.
        missing_read_cause = not write and status == "failed" and not summary
        summary = summary or str(fallback_summary or f"{tool_name or 'Tool operation'}: {status}.").strip()
        code = projected_error["code"] or _first_text(failure_views, ("code", "errorCode", "reason"))
        if not code and verification["state"] == "failed":
            code = "verification_failed"
        if not code and job is not None and failed_view is job and (job_status := _status(job.get("status"))) in _UNSUCCESSFUL_JOB_STATUSES:
            code = f"job_{job_status}"
        if (
            failed_view is not None
            or projected_error["code"]
            or projected_error["summary"]
            or status in {"failed", "denied", "rollback_failed"}
        ):
            error = {
                "type": projected_error["type"] or "tool",
                "code": code or "tool_failed",
                "likelyCauses": projected_error["likelyCauses"],
                "nextActions": projected_error["nextActions"],
                "retryable": (
                    projected_error["retryable"]
                    if isinstance(projected_error["retryable"], bool)
                    else False
                ),
                **_structured_error_route_fields(projected_error),
            }
    elif status == "pending":
        summary = _first_text(views, ("summary", "message")) or (
            f"Write executed for {pending_readback_target}; read back to verify the result."
            if pending_readback_target
            else "Operation is pending; read back the target or poll job status."
        )
    elif status == "unknown":
        summary = _first_text(views, ("reason", "error", "summary", "message")) or (
            "Handler returned. The resulting change is unconfirmed."
            if write else "Operation status is unknown."
        )
        projected_error = _structured_error(causal_views)
        if projected_error["code"] or projected_error["summary"]:
            error = {
                "type": projected_error["type"] or "tool",
                "code": projected_error["code"] or "unknown",
                "likelyCauses": projected_error["likelyCauses"],
                "nextActions": projected_error["nextActions"],
                "retryable": False,
                **_structured_error_route_fields(projected_error),
            }
    elif status == "rolled_back":
        summary = _first_text(views, ("summary", "message", "reason", "error")) or "Changes were rolled back to the checkpoint."
    elif status == "cancelled":
        summary = _first_text(views, ("reason", "error", "summary", "message")) or "Operation was cancelled."
    elif status == "empty":
        summary = _first_text(views, ("summary", "message")) or str(fallback_summary or "No matching items found.").strip()
    elif status == "truncated":
        summary = _first_text(views, ("summary", "message")) or str(fallback_summary or "Partial results returned.").strip()
    else:
        summary = _first_text(views, ("summary", "message")) or str(fallback_summary or "Tool execution completed.").strip()

    data: dict[str, Any] = {}
    for view in views:
        candidate = view.get("data")
        if isinstance(candidate, Mapping):
            bounded = _bounded_value(candidate)
            data = bounded if isinstance(bounded, dict) else {}
            break
    if write:
        for view in views:
            warnings = view.get("journalWarnings")
            if isinstance(warnings, list) and warnings:
                data["journalWarnings"] = [_receipt_text(note, None) for note in warnings if isinstance(note, str)]
                break

    result: dict[str, Any] = {}
    if status == "rollback_failed":
        result["status"] = status
        affected = next((view.get("affectedFiles") for view in ordered_status_views if isinstance(view.get("affectedFiles"), list)), None)
        if affected is not None:
            result["affectedFiles"] = _bounded_value(affected)
    result.update({
        "schema": TOOL_RESULT_SCHEMA,
        "status": status,
        "summary": summary[:600],
        "data": data,
        "error": error,
        "evidence": _evidence_refs(views),
        "verification": verification,
    })
    if status == "partial":
        for view in causal_views:
            failure = readback_error(view)
            if failure is not None:
                result["readbackError"] = _bounded_value(failure)
                break
    execution_pending = bool(pending_execution and status == "pending")
    gateway_outcome = views[0].get("outcome") if views else None
    if (
        isinstance(gateway_outcome, Mapping)
        and gateway_outcome.get("schema") == TOOL_RESULT_SCHEMA
        and gateway_outcome.get("status") == status
        and isinstance(views[0].get("result"), Mapping)
        and (
            isinstance(views[0].get("approvalId"), str)
            or (isinstance(views[0].get("requestId"), str) and isinstance(views[0].get("tool"), str))
        )
    ):
        causal_views = [gateway_outcome, *causal_views]
    runtime_effect = write and status == "done" and (
        (owner is receipt and receipt.get("persistent") is False)
        or (receipt.get("persistenceState") == "not_applicable")
    )
    canonical_facts = canonical_result_facts(
        causal_views,
        success=(status in {"done", "ok", "empty", "truncated"}) if status not in {"pending", "awaiting_approval"} else None,
        status=status,
        write=write,
        persistent=not runtime_effect,
    )
    canonical_facts.pop("status", None)
    result.update(canonical_facts)

    if write and status in {"done", "pending"}:
        if any(view.get("changed") is False or _status(view.get("commitState")) == "no_change" for view in ordered_status_views):
            result["changed"] = False

    if status in {"not_executed", "denied", "awaiting_approval", "cancelled"}:
        reason = _first_text(ordered_status_views, ("reason", "errorCode", "code", "error", "summary", "message"))
        result["reason"] = reason or result["summary"]
    if status == "awaiting_approval":
        approval_id = _first_text(ordered_status_views, ("approvalId", "approval_id"))
        if not approval_id:
            for view in ordered_status_views:
                if isinstance(view.get("approval"), Mapping) and view["approval"].get("id"):
                    approval_id = str(view["approval"]["id"]).strip()
                    break
        if approval_id:
            result["approvalId"] = approval_id
    if status == "rolled_back":
        checkpoint_id = _first_text(ordered_status_views, ("rolledBackToCheckpointId", "checkpointId"))
        if checkpoint_id:
            result["checkpointId"] = checkpoint_id

    if status == "pending" and pending_readback_target:
        result["readbackTarget"] = pending_readback_target
        if result.get("nextAction") == "Read back the exact target state before retrying the write.":
            result["nextAction"] = (
                f"Wait for or poll job '{job.get('jobId') or job.get('job_id')}' until it reaches a terminal state; do not repeat the write."
                if job and (job.get("jobId") or job.get("job_id"))
                else f"Read back '{pending_readback_target}' to verify the write took effect; do not repeat the write."
            )
    console_errors = _console_errors_from_views(views)
    if console_errors:
        result["consoleErrors"] = console_errors
    console = next((v["consoleVerification"] for v in views if isinstance(v.get("consoleVerification"), Mapping)), None)
    if console:
        result["consoleVerification"] = {key: _bounded_value(console[key]) for key in
                                         ("status", "code", "summary", "readable", "isCompiling", "observedErrorCount")
                                         if key in console}

    for key in ("completionKnown", "lastKnownStatus"):
        if key in owner:
            result[key] = _bounded_value(owner[key])
    pages = list(read_page_views(receipt)) if not write else _views(value, nested_keys=_CARRIER_KEYS)
    page = preferred_page(pages)
    if page is not None:
        for key, value_at_key in page_progress(page).items():
            if key != "nextRequest":
                result[key] = _bounded_value(value_at_key)
    else:
        for key in ("nextCursor", "remainingCount"):
            if key in owner:
                result[key] = _bounded_value(owner[key])
    if not write:
        if status == "truncated":
            result["truncated"] = True
        for flag in INCOMPLETE_READ_FLAGS:
            if any(view.get(flag) is True for view in pages):
                result[flag] = True
    request_owner = next((view for view in pages if "nextRequest" in view), owner)
    if "nextRequest" in request_owner:
        result["nextRequest"] = deepcopy(request_owner["nextRequest"])
    if job:
        result["jobId"] = job.get("jobId") or job.get("job_id")
        result["jobStatus"] = job.get("lastKnownStatus") or job.get("status")
    if status in {"ok", "empty", "truncated", "done"} and not _first_text(views, ("summary", "message")) and not fallback_summary:
        from planner_structured_tool_evidence import result_fact_summary

        result["summary"] = result_fact_summary(page or owner, status)
    if write:
        for key in ("executionId", "checkpointId"):
            identity = _first_text(causal_views, (key,))
            if identity:
                result[key] = identity
    if (execution_pending or (status == "unknown" and owner.get("completionKnown") is False)) and isinstance(owner.get("error"), Mapping):
        observation_error = _structured_error([owner])
        if error and error["code"] != observation_error["code"]:
            result["operationError"] = observation_error
            result["summary"] = " ".join(filter(None, (result["summary"], observation_error["summary"])))[:600]
        else:
            result["summary"] = observation_error["summary"] or result["summary"]
            result["error"] = error = observation_error
    if error is not None and isinstance(result.get("safeToRetry"), bool):
        error["retryable"] = result["safeToRetry"]
    if execution_pending:
        result["persistenceState"] = owner.get("persistenceState") or "pending"
    if execution_pending and pending_execution and pending_execution.get("triggered") is True:
        result.update({
            "triggered": True,
            "dispatchState": "invoked",
            "resultVerification": "pending",
            "mutationMayHaveStarted": pending_execution.get("mutationMayHaveStarted"),
            "nextAction": "Inspect the actual objects, assets or window. Do not repeat the dispatch to verify it.",
        })
    elif execution_pending and pending_execution:
        job_id = pending_execution.get("jobId", pending_execution.get("job_id"))
        result.update({
            "jobId": job_id,
            "jobStatus": pending_execution.get("lastKnownStatus") or pending_execution.get("status"),
            "nextAction": pending_execution.get("nextAction") or
                f"Poll the existing job {job_id} until it reaches a terminal state. Do not start it again.",
        })
    for key in ("failedStep", "diagnostics"):
        for view in causal_views:
            if key in view and view[key] not in (None, ""):
                bounded_diag = _bounded_value(view[key])
                if key == "diagnostics" and isinstance(bounded_diag, dict):
                    strip_deleted_status_fields(bounded_diag)
                    if isinstance(bounded_diag.get("sourceError"), dict):
                        strip_deleted_status_fields(bounded_diag["sourceError"])
                result[key] = bounded_diag
                break
    cause = _canonical_cause(causal_views) if status in {"failed", "partial", "unknown", "not_executed", "denied", "rollback_failed", "rolled_back"} else None
    if cause is not None:
        for key in ("mutationStarted", "committed"):
            val = result.get(key)
            if key not in cause and isinstance(val, (bool, str)):
                cause[key] = val
        result["cause"] = cause
    diagnostics = _internal_failure_diagnostics(views) if status in {"failed", "partial", "unknown", "not_executed", "denied", "rollback_failed", "rolled_back"} else None
    if diagnostics is not None:
        if isinstance(diagnostics.get("sourceError"), dict):
            strip_deleted_status_fields(diagnostics["sourceError"])
        result["diagnostics"] = diagnostics
    needs_guidance = (write and status != "done") or (not write and status not in {"ok", "empty"})
    if needs_guidance or error is not None:
        diagnosis = _first_text([cause or {}], ("message",)) or ("" if missing_read_cause else result["summary"])
        if status == "awaiting_approval":
            route = instruction("Resolve the outstanding approval, input or verification recorded in the receipt.")
        elif status == "rollback_failed":
            route = instruction("STOP writes immediately, inspect affectedFiles on disk and in Unity, and guide manual recovery.")
        elif status in {"partial", "unknown", "rolled_back"} or (write and status not in {"not_executed", "denied", "pending"}):
            route = instruction("Read back the affected target before taking any further write action.")
        elif status == "pending":
            pending_job_id = result.get("jobId")
            if pending_job_id:
                route = instruction(f"Wait for or poll job '{pending_job_id}' until it reaches a terminal state; do not repeat the write.")
            elif pending_readback_target:
                route = instruction(f"Read back '{pending_readback_target}' to verify the write took effect; do not repeat the write.")
            else:
                route = instruction("Read back the affected target to verify the write took effect; do not repeat the write.")
        elif status == "cancelled":
            route = instruction("Operation was cancelled; inspect any partial results or restoration returned before deciding whether to start a new job.")
        elif status == "truncated":
            req = result.get("nextRequest")
            if isinstance(req, Mapping) and isinstance(req.get("tool"), str) and isinstance(req.get("arguments"), Mapping):
                route = {"action": "call_tool", "tool": str(req["tool"]), "arguments": dict(req["arguments"])}
            elif result.get("previewTruncated"):
                route = instruction("For omitted values, use the needed item's nextRequest if available.")
            else:
                route = instruction("If more is needed, check the source's read options or report the gap.")
        elif verification["state"] == "failed":
            route = instruction("Inspect the failed verification checks and their evidence, then repeat the check after correcting the cause.")
        else:
            route = search_error(diagnosis, surface)
        tool = _first_text(causal_views, ("tool", "toolName")) or tool_name
        guidance_sources = [*causal_views, result]
        guidance_sources.extend(v["unitySceneRollback"] for v in causal_views if isinstance(v.get("unitySceneRollback"), Mapping))
        if error:
            guidance_sources.append(error)
        result.update(failure_guidance(
            guidance_sources, what=f"{tool or 'Tool operation'}: {status}.", why=diagnosis,
            default_next=route, surface=surface, declared=receipt if receipt.get("schema") == TOOL_RESULT_SCHEMA else None,
        ))
    result.update(_success_receipt_fields(value, result, write=write))

    expected_set = WRITE_STATUS_SET if write else (READ_STATUS_SET | {"awaiting_approval"})
    if result.get("status") not in expected_set:
        if result.get("status") != "unknown" or not invalid_explicit_status:
            warn_incomplete_tool_receipt(
                f"Normalized receipt status {result.get('status')!r} is invalid for write={write}; downgrading to 'unknown'."
            )
            result["status"] = "unknown"
            result.setdefault("what", "Tool receipt status was invalid.")
            result.setdefault("why", result.get("summary") or "Tool returned an unsupported status.")
            result.setdefault("next", search_error(str(result.get("why") or ""), surface))
    strip_deleted_status_fields(result)
    return result


def completion_gate_plan(
    plan: Mapping[str, Any],
    outcome: Mapping[str, Any],
) -> dict[str, Any] | None:
    """Record the deterministic completion state without editing model dialogue."""

    outcome_status = _status(outcome.get("status"))
    awaiting_statuses = {"awaiting_approval", "needs_user_action"}
    incomplete_failure_statuses = {
        "failed",
        "partial",
        "unknown",
        "not_executed",
        "denied",
        "rollback_failed",
        "rolled_back",
    }
    if outcome_status not in (awaiting_statuses | incomplete_failure_statuses):
        return None
    is_awaiting = outcome_status in awaiting_statuses
    default_summary = (
        "Required verification or user approval is pending."
        if is_awaiting
        else "Tool execution failed or did not confirm completion."
    )
    summary = str(outcome.get("summary") or default_summary).strip()
    next_step = "needs_user_action" if is_awaiting else "tool_failed"
    gated = dict(plan)
    error = outcome.get("error")
    reason = ("verification_required" if is_awaiting else "verification_failed"
              if isinstance(error, Mapping) and error.get("code") == "verification_failed" else "tool_failed")
    next_action = outcome.get("nextAction")
    guidance = outcome.get("next")
    gated.update(
        {
            "businessStatus": {
                "code": reason, "message": summary,
                **({"next": guidance} if guidance else {}),
                **({"pollTarget": dict(next_action)} if isinstance(next_action, Mapping) else {}),
            },
            "continueLoop": False,
            "nextStep": next_step,
            "completionGate": {"status": outcome_status, "reason": reason},
        }
    )
    if isinstance(error, Mapping):
        gated["error"] = dict(error)
    completion_claim = gated.get("completionClaim") or gated.get("completion_claim")
    if (isinstance(completion_claim, Mapping) and completion_claim.get("satisfied") is False
            and isinstance(gated.get("reply"), str) and gated["reply"].strip()):
        gated["completionGate"]["modelFailureReplyPreserved"] = True
    return gated
