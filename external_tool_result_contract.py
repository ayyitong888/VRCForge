from __future__ import annotations

from collections.abc import Mapping
from typing import Any
from backend.context.page_progress import INCOMPLETE_READ_FLAGS, PAGE_PROGRESS_FIELDS
from tool_failure_guidance import failure_guidance, instruction, search_error, warn_incomplete_tool_receipt


EXTERNAL_EXCEPTION_SCHEMA = "vrcforge.external_tool_exception.v1"
EXTERNAL_TOOL_ERROR_SCHEMA = "vrcforge.external_tool_error.v1"
WRITE_FAILURE_SCHEMA = "vrcforge.write_failure.v1"
_EXCEPTION_CHAIN_LIMIT = 6
_KNOWN_COMMIT_STATES = frozenset(
    {"not_started", "pending", "partial", "complete", "no_change", "rolled_back", "unknown"}
)
_UNSET = object()
WRITE_STATUSES = (
    "done",
    "partial",
    "pending",
    "unknown",
    "not_executed",
    "denied",
    "awaiting_approval",
    "rolled_back",
    "rollback_failed",
)
WRITE_STATUS_SET = frozenset(WRITE_STATUSES)
READ_STATUSES = ("ok", "empty", "truncated", "cancelled", "failed", "not_executed")
READ_STATUS_SET = frozenset(READ_STATUSES)
DELETED_STATUS_FIELDS = frozenset(
    {
        "ok",
        "success",
        "operationStatus",
        "commitState",
        "commitStateKnown",
        "targetEffectVerified",
        "consoleVerified",
        "readbackState",
    }
)
MCP_ERROR_STATUSES = frozenset(
    {"failed", "partial", "unknown", "not_executed", "denied", "rollback_failed"}
)
_FAILED_INPUT_TOKENS = frozenset(
    {"error", "failed", "failure", "timed_out", "timeout", "unavailable", "transport_error", "bridge_connection_error"}
)
_APPROVAL_WAIT_INPUT_TOKENS = frozenset(
    {
        "awaiting_approval",
        "needs_user_action",
        "user_confirmation_required",
        "approval_pending",
        "queued_for_approval",
        "pending_approval",
        "approval_required",
        "waiting_for_approval",
        "waiting_for_answer",
        "needs_input",
        "preview",
        "confirmation_required",
    }
)
_DENIED_INPUT_TOKENS = frozenset(
    {"denied", "rejected", "permission_denied", "forbidden", "invalid_confirmation"}
)
_DENIED_ERROR_CODES = frozenset(
    {"permission_denied", "forbidden", "approval_rejected", "invalid_confirmation", "policy_denied"}
)
_KNOWN_INPUT_STATUS_TOKENS = (
    WRITE_STATUS_SET
    | READ_STATUS_SET
    | _FAILED_INPUT_TOKENS
    | _APPROVAL_WAIT_INPUT_TOKENS
    | _DENIED_INPUT_TOKENS
    | frozenset(
        {
            "success",
            "executed",
            "completed",
            "complete",
            "applied",
            "no_change",
            "needs_repair",
            "loaded",
            "unloaded",
            "invoked",
            "scheduled",
            "queued",
            "delivered_to_active_turn",
            "started",
            "running",
            "in_progress",
            "incomplete",
            "interrupted",
            "cancelled",
            "canceled",
            "blocked",
            "expired",
            "not_found",
            "not_started",
            "tool_leaf_required",
            "gateway_http_rejection",
            "prompt_skill_provenance_mismatch",
            "revision_requested",
            "finished",
            "restored",
            "written",
            "reused",
            "initializing_sdk",
            "initializing",
            "starting",
        }
    )
)
_INTERRUPTION_SUBSTRINGS = (
    "timeout",
    "timed_out",
    "interrupted",
    "domain_reload",
    "assembly_reload",
    "disconnect",
    "connection_error",
    "connection_reset",
    "connection_lost",
    "bridge_error",
    "bridge_connection",
    "transport_error",
    "package_resolution_unverified",
    "running_write_without_job_handle",
)
_INTERRUPTION_LAYER_SUBSTRINGS = (
    "transport",
    "bridge",
    "ipc",
    "network",
)
_INTERRUPTION_EXCEPTION_TYPES = frozenset(
    {
        "timeouterror",
        "connectionerror",
        "connectionreseterror",
        "connectionabortederror",
        "brokenpipeerror",
        "eoferror",
        "readtimeout",
        "connecttimeout",
    }
)
INCOMPLETE_OPERATION_STATES = frozenset(
    {"partial", "interrupted", "cancelled", "canceled", "rolled_back", "rollback_failed", "unknown", "not_executed", "denied"}
)
OPERATION_PROGRESS_FIELDS = (
    "completionKnown",
    "persistenceState", "executionId", "checkpointId", "jobId", "jobStatus",
    "operationError", *PAGE_PROGRESS_FIELDS,
)


def is_mcp_error_status(status: Any) -> bool:
    token = str(status or "").strip().casefold().replace("-", "_")
    return token in MCP_ERROR_STATUSES


def strip_deleted_status_fields(mapping: dict[str, Any]) -> dict[str, Any]:
    for key in DELETED_STATUS_FIELDS:
        mapping.pop(key, None)
    return mapping


def _norm_token(value: Any) -> str:
    return str(value or "").strip().casefold().replace("-", "_")


def no_change_observation(view: Mapping[str, Any]) -> dict[str, Any]:
    if view.get("changed") is not False and _norm_token(view.get("commitState")) != "no_change":
        return {}
    if view.get("preview") is True or view.get("readbackVerified") is False or readback_error(view) is not None:
        return {}
    for key in ("readback", "after", "observed", "currentValue", "before", "beforeSources", "readbackSettings"):
        if key in view:
            return {key: view[key]}
    evidence = view.get("readbackEvidence")
    if isinstance(evidence, Mapping) and set(evidence) - {"readbackVerified", "persistedReadback", "inMemoryReadback", "truncated"}:
        return dict(evidence)
    return {}


def readback_error(view: Mapping[str, Any]) -> Any:
    for key in ("readback", "readbackEvidence"):
        value = view.get(key)
        rows = value if isinstance(value, list) else (value,)
        for row in rows:
            if isinstance(row, Mapping):
                if row.get("error"):
                    return row["error"]
                nested = row.get("readback")
                if isinstance(nested, Mapping) and nested.get("error"):
                    return nested["error"]
    return None


def read_page_views(receipt: Mapping[str, Any]):
    pending = [(receipt, "receipt")]
    seen = set()
    while pending:
        item, kind = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        yield item
        envelopes = ("structuredContent", "result", "rawResult", "entrypoint", "toolResult", "payload")
        keys = ()
        if kind == "receipt" or kind in envelopes:
            keys = (*envelopes, "text", "metaText", "preview", "objectListing", "rendererMaterialListing",
                    "importedTextSearch", "paging", "page", "resultPage", "resultContinuation", "modelInformationRead")
        elif kind in {"text", "metaText"}:
            keys = ("meta",)
        elif kind == "modelInformationRead":
            keys = ("page",)
        elif kind == "page":
            keys = ("detail",)
        children = [(item[key], key) for key in keys if isinstance(item.get(key), Mapping)]
        if (kind == "receipt" or kind in envelopes) and isinstance(item.get("pages"), (list, tuple)):
            children.extend((page, "page") for page in item["pages"] if isinstance(page, Mapping))
        pending.extend(reversed(children))


def _has_restored_incident(receipt: Mapping[str, Any]) -> bool:
    """A settled incident witnesses its restore, including receipts saved before typed readbacks."""
    checkpoint = receipt.get("checkpointId")
    rows = receipt.get("resolvedApplyRecoveries")
    if (not checkpoint or not isinstance(rows, list) or receipt.get("status") != "restored"
            or receipt.get("ok") is not True or receipt.get("committed") is not True
            or receipt.get("persistenceState") not in ("persisted", "in_memory")):
        return False
    return any(
        isinstance(row, Mapping) and row.get("id") and row.get("checkpointId") == checkpoint
        and row.get("status") == "restored" and row.get("resolution") == "checkpoint_restored"
        for row in rows
    )


def confirmed_not_executed(item: Mapping[str, Any]) -> bool:
    return (
        _norm_token(item.get("status")) == "not_executed"
        and item.get("toolRoutingStarted") is False
        and item.get("mutationStarted") is False
        and item.get("committed") is False
    )


def classify_receipt_status(
    receipt: Mapping[str, Any],
    *,
    write: bool,
    views: list[Mapping[str, Any]] | None = None,
    verification_needs_action: bool = False,
    visual_required: bool = False,
    gm_entry_pending: bool = False,
    pending_execution: Mapping[str, Any] | None = None,
    running_write_without_job: bool = False,
) -> tuple[str, bool]:
    """Map an input/handler receipt strictly onto the 9 write or 4 read statuses.

    Returns ``(status, invalid_explicit_status)`` where ``invalid_explicit_status``
    indicates an unrecognised explicit status that requires emitting
    ``IncompleteToolReceiptWarning`` and falling back to ``"unknown"``.
    """

    candidates = [item for item in (views if views is not None else [receipt]) if isinstance(item, Mapping)]
    if not candidates:
        candidates = [receipt]

    explicit_raw = (
        _norm_token(receipt.get("operationStatus"))
        or _norm_token(receipt.get("toolExecutionStatus"))
        or _norm_token(receipt.get("status"))
    )
    direct_status = _norm_token(receipt.get("status"))
    execution_status = _norm_token(receipt.get("toolExecutionStatus"))
    schema = str(receipt.get("schema") or "").strip()

    error_codes = {
        _norm_token(item.get(key))
        for item in candidates
        for key in ("errorCode", "causeCode", "code")
        if item.get(key) not in (None, "")
    }
    nested_err = next((item.get("error") for item in candidates if isinstance(item.get("error"), Mapping)), None)
    if isinstance(nested_err, Mapping):
        for key in ("code", "errorCode", "causeCode", "type"):
            if nested_err.get(key):
                error_codes.add(_norm_token(nested_err.get(key)))
    failure_phases = {
        _norm_token(item.get("failurePhase") or item.get("phase"))
        for item in candidates
        if item.get("failurePhase") or item.get("phase")
    }

    has_error_structure = any(
        item.get("ok") is False
        or item.get("success") is False
        or item.get("isError") is True
        or bool(error_codes)
        or (isinstance(item.get("error"), str) and bool(item["error"].strip()))
        or isinstance(item.get("error"), Mapping)
        or isinstance(item.get("errorDetails"), Mapping)
        for item in candidates
    )

    invalid_explicit_status = False
    if schema in {"vrcforge.tool_result.v1", EXTERNAL_TOOL_ERROR_SCHEMA, WRITE_FAILURE_SCHEMA} and direct_status:
        allowed_schema_statuses = WRITE_STATUS_SET if write else READ_STATUS_SET
        if direct_status not in allowed_schema_statuses:
            invalid_explicit_status = True
    elif explicit_raw and explicit_raw not in _KNOWN_INPUT_STATUS_TOKENS and not has_error_structure:
        # A read reporting ok=true may name its finding in its own words, such as
        # "warnings_found". That word is result data, not a failed call.
        invalid_explicit_status = write or receipt.get("ok") is not True

    if invalid_explicit_status:
        return ("unknown" if write else "failed"), True

    readback_failed = any(
        readback_error(item) is not None
        or item.get("readbackVerified") is False
        or _norm_token(item.get("readbackState")) in _FAILED_INPUT_TOKENS
        for item in candidates
    )
    persistence_failed = any(
        _norm_token(item.get("persistenceState")) in _FAILED_INPUT_TOKENS
        for item in candidates
    )

    if not write:
        if any(confirmed_not_executed(item) for item in candidates):
            return "not_executed", False
        if (not readback_failed and not verification_needs_action
                and not any(item.get("isError") is True for item in candidates)
                and (explicit_raw in {"cancelled", "canceled"} or any(
                    _norm_token(item.get("status")) in {"cancelled", "canceled"}
                    or _norm_token(item.get("readbackState")) in {"cancelled", "canceled"}
                    or item.get("cancelled") is True for item in candidates))):
            return "cancelled", False
        has_explicit_failure = any(
            item.get("ok") is False or item.get("success") is False or item.get("isError") is True
            for item in candidates
        )
        if (
            not has_explicit_failure
            and not verification_needs_action
            and not readback_failed
            and (
                any(
                    isinstance(item.get("question"), Mapping)
                    and item["question"].get("blocking") is not False
                    and item.get("needsUserAction") is not False
                    for item in candidates
                )
                or (
                    any(isinstance(item.get("approval"), Mapping) for item in candidates)
                    and direct_status in {"pending", "awaiting_approval", "needs_user_action", "approval_required"}
                )
                or (
                    direct_status in {"awaiting_approval", "needs_user_action"}
                    and not any(isinstance(item.get("question"), Mapping) and item["question"].get("blocking") is False for item in candidates)
                )
            )
        ):
            return "failed", False
        is_empty_search = (
            not has_explicit_failure
            and any(
                isinstance(item.get("matches"), list)
                and len(item["matches"]) == 0
                and item.get("ok") is not False
                for item in candidates
            )
        )
        successful_exec = execution_status in {"ok", "success", "executed", "completed", "passed"}
        read_failed = (
            not is_empty_search
            and (
                any(item.get("isError") is True for item in candidates)
                or readback_failed
                or verification_needs_action
                or direct_status == "failed"
                or (
                    not successful_exec
                    and (
                        any(item.get("ok") is False or item.get("success") is False for item in candidates)
                        or explicit_raw in (
                            _FAILED_INPUT_TOKENS
                            | _APPROVAL_WAIT_INPUT_TOKENS
                            | _DENIED_INPUT_TOKENS
                            | {"not_executed", "unknown", "interrupted", "cancelled", "canceled", "blocked", "expired", "not_found"}
                        )
                        or any(
                            _norm_token(item.get("status")) in (_FAILED_INPUT_TOKENS | {"expired", "not_found", "cancelled", "canceled", "interrupted"})
                            or (
                                (isinstance(item.get("error"), Mapping) or (isinstance(item.get("error"), str) and bool(item["error"].strip())))
                                and not any(key in item for key in ("connected", "executionReady", "readiness", "instances", "tools"))
                            )
                            for item in candidates
                        )
                    )
                )
            )
        )
        if read_failed:
            return "failed", False
        if (
            any(
                _norm_token(item.get("readbackState")) == "partial"
                for item in candidates
            )
            or any(page.get(flag) is True for page in read_page_views(receipt)
                   for flag in INCOMPLETE_READ_FLAGS)
            or explicit_raw in {"truncated", "partial", "incomplete"}
        ):
            return "truncated", False
        if any(item.get("empty") is True for item in candidates) or explicit_raw == "empty" or is_empty_search:
            return "empty", False
        return "ok", False

    # Write tools (strictly 9 statuses)
    mutation_started = next(
        (item.get("mutationStarted") for item in candidates if isinstance(item.get("mutationStarted"), bool)),
        None,
    )
    mutation_applied = next(
        (item.get("mutationApplied") for item in candidates if isinstance(item.get("mutationApplied"), bool)),
        None,
    )
    committed = next(
        (item.get("committed") for item in candidates if isinstance(item.get("committed"), bool)),
        None,
    )
    changed = next(
        (item.get("changed") for item in candidates if isinstance(item.get("changed"), bool)),
        None,
    )
    request_sent = next(
        (item.get("requestSent") for item in candidates if isinstance(item.get("requestSent"), bool)),
        None,
    )
    tool_routing_started = next(
        (item.get("toolRoutingStarted") for item in candidates if isinstance(item.get("toolRoutingStarted"), bool)),
        None,
    )
    commit_state = next(
        (
            _norm_token(item.get("commitState"))
            for item in candidates
            if item.get("commitState") not in (None, "")
        ),
        "",
    )
    if commit_state == "committed":
        commit_state = "complete"
    ok_flag = next((item.get("ok") for item in candidates if isinstance(item.get("ok"), bool)), None)
    success_flag = next((item.get("success") for item in candidates if isinstance(item.get("success"), bool)), None)

    has_failure = bool(
        any(
            item.get("isError") is True
            or item.get("ok") is False
            or item.get("success") is False
            for item in candidates
        )
        or readback_failed
        or persistence_failed
        or explicit_raw in (_FAILED_INPUT_TOKENS | {"interrupted", "cancelled", "canceled", "expired", "not_found"})
        or any(
            _norm_token(item.get("status")) in _FAILED_INPUT_TOKENS
            or _norm_token(item.get("toolExecutionStatus")) in _FAILED_INPUT_TOKENS
            for item in candidates
        )
    )

    rollback_context = bool(
        error_codes & {"rollback_failed", "restore_failed", "checkpoint_restore_failed"}
        or any("rollback" in phase or "restore" in phase for phase in failure_phases)
    )
    if (
        explicit_raw == "rollback_failed"
        or direct_status == "rollback_failed"
        or any(item.get("partialRestore") is True
               and not (item.get("status") == "partial" and item.get("ok") is True)
               for item in candidates)
        or (rollback_context and has_failure and mutation_started is True)
    ):
        return "rollback_failed", False

    if (
        explicit_raw == "rolled_back"
        or direct_status == "rolled_back"
        or commit_state == "rolled_back"
        or (
            any(item.get("rollbackCompleted") is True or item.get("atomicRollbackCompleted") is True for item in candidates)
            and has_failure
        )
    ):
        return "rolled_back", False

    verification_block = receipt.get("verification")
    verification_state = _norm_token(verification_block.get("state")) if isinstance(verification_block, Mapping) else ""
    if (
        explicit_raw in _APPROVAL_WAIT_INPUT_TOKENS
        or direct_status in _APPROVAL_WAIT_INPUT_TOKENS
        or (not has_failure and any(item.get("preview") is True for item in candidates))
        or (
            explicit_raw == "pending"
            and any(receipt.get(key) not in (None, "") for key in ("approval", "approvalId", "questionId"))
        )
        or (verification_needs_action and visual_required)
        or (verification_state == "needs_user_action" and not has_failure)
    ):
        return "awaiting_approval", False

    if (
        explicit_raw in _DENIED_INPUT_TOKENS
        or direct_status in _DENIED_INPUT_TOKENS
        or bool(error_codes & _DENIED_ERROR_CODES)
    ):
        return "denied", False

    is_no_change_success = bool(
        not has_failure
        and ok_flag is not False
        and success_flag is not False
        and (
            commit_state == "no_change"
            or (
                changed is False
                and explicit_raw in {"done", "ok", "success", "completed", "executed", "no_change", "applied", "written", "restored", "finished", ""}
            )
        )
    )
    if explicit_raw == "not_executed" or direct_status == "not_executed" or (
        not is_no_change_success
        and (
            request_sent is False
            or (tool_routing_started is False and mutation_started is not True and committed is not True and mutation_applied is not True)
            or (
                mutation_started is False
                and committed is not True
                and mutation_applied is not True
                and (has_failure or (pending_execution is None and not gm_entry_pending))
                and (has_failure or commit_state == "not_started" or explicit_raw in {"not_started", "cancelled", "canceled", "interrupted", "expired", "not_found"})
            )
        )
    ):
        return "not_executed", False

    if (
        explicit_raw in {"partial", "incomplete"}
        or direct_status in {"partial", "incomplete"}
        or any(item.get("partial") is True for item in candidates)
        or commit_state == "partial"
        or any(_norm_token(item.get("readbackState")) == "partial" for item in candidates)
        or (explicit_raw in {"interrupted", "cancelled", "canceled"} and mutation_started is True)
    ):
        return "partial", False

    has_readback_evidence = any(
        item.get("readbackVerified") is True
        or item.get("persistedReadback") is True
        or (item.get("inMemoryReadback") is True and item.get("readbackVerified") is True)
        or _norm_token(item.get("readbackState")) in {"verified", "complete"}
        or (item.get("verified") is True and isinstance(item.get("readback"), (Mapping, list)) and bool(item.get("readback")))
        or (isinstance(item.get("readback"), Mapping) and bool(item.get("readback")))
        or (isinstance(item.get("readbackEvidence"), Mapping) and bool(item.get("readbackEvidence")))
        for item in candidates
    )
    if direct_status == "unknown" or explicit_raw == "unknown":
        if committed is True or mutation_applied is True or changed is True or commit_state in {"complete", "applied"}:
            if readback_failed or persistence_failed:
                return "partial", False
            return ("done" if has_readback_evidence else "pending"), False
        return "unknown", False

    if (running_write_without_job or "running_write_without_job_handle" in error_codes) and (
        committed is not True and changed is not True and mutation_applied is not True
    ):
        return "unknown", False
    if ((readback_failed or persistence_failed) and mutation_started is not False
        or has_failure and (mutation_applied is True or mutation_started is True or committed is True)):
        return "partial", False

    is_interrupted = bool(
        running_write_without_job
        or explicit_raw in {"timed_out", "timeout", "transport_error", "bridge_connection_error", "interrupted", "cancelled", "canceled"}
        or any(any(sub in code for sub in _INTERRUPTION_SUBSTRINGS) for code in error_codes)
        or any(any(sub in _norm_token(item.get("failureLayer")) for sub in _INTERRUPTION_LAYER_SUBSTRINGS) for item in candidates)
        or any(_norm_token(item.get("type")) in _INTERRUPTION_EXCEPTION_TYPES for item in candidates)
        or any(
            isinstance(item.get("exception"), Mapping)
            and _norm_token(item["exception"].get("type")) in _INTERRUPTION_EXCEPTION_TYPES
            for item in candidates
        )
        or any(item.get("executionInterrupted") is True for item in candidates)
        or (
            receipt.get("completionKnown") is False
            and not gm_entry_pending
            and pending_execution is None
            and explicit_raw not in {"pending", "invoked", "scheduled", "queued", "started", "running", "in_progress", "initializing_sdk", "initializing", "starting"}
        )
        or (
            has_failure
            and commit_state == "unknown"
            and mutation_started is None
            and committed is None
            and (
                tool_routing_started is True
                or request_sent is True
                or any(item.get("commitStateKnown") is False for item in candidates)
            )
        )
        or (
            has_error_structure
            and ok_flag is not False
            and success_flag is not False
            and any("committed" in item and item.get("committed") is None for item in candidates)
        )
    )
    if is_interrupted:
        return "unknown", False

    if has_failure:
        if (
            (tool_routing_started is True or commit_state == "unknown" or direct_status == "failed")
            and mutation_started is None and mutation_applied is None and committed is None
        ):
            return "unknown", False
        return "not_executed", False

    if (
        gm_entry_pending
        or pending_execution is not None
        or (
            explicit_raw in {"pending", "invoked", "scheduled", "queued", "started", "running", "in_progress", "initializing_sdk", "initializing", "starting"}
            and receipt.get("completionKnown") is not False
        )
    ):
        return "pending", False

    is_runtime_non_persistent = any(
        item.get("persistent") is False
        or _norm_token(item.get("persistenceState")) == "not_applicable"
        or _norm_token(item.get("effect")) == "session"
        or item.get("nonWrite") is True
        or item.get("toolActivated") is True
        for item in candidates
    )
    if is_runtime_non_persistent and (
        ok_flag is True
        or success_flag is True
        or explicit_raw in {"done", "ok", "success", "completed", "executed", "applied", "written", "restored", "finished", "loaded", "unloaded", "reused"}
    ):
        return "done", False

    if is_no_change_success:
        return ("done" if any(no_change_observation(view) for view in candidates) else "pending"), False

    if (
        "done" in {explicit_raw, direct_status}
        and ok_flag is True
        and committed is True
        and mutation_applied is True
        and receipt.get("completionKnown") is not False
    ):
        return "done", False

    if (has_readback_evidence or _has_restored_incident(receipt)) and (
        ok_flag is not False
        and success_flag is not False
        and explicit_raw in {"done", "ok", "success", "completed", "executed", "applied", "written", "restored", "finished", ""}
    ):
        return "done", False

    if (
        receipt.get("completionKnown") is not False
        and (
            ok_flag is True
            or success_flag is True
            or committed is True
            or mutation_applied is True
            or changed is True
            or commit_state in {"complete", "committed", "applied"}
            or explicit_raw in {"done", "ok", "success", "complete", "applied", "executed", "completed", "written", "restored", "finished"}
            or execution_status in {"executed", "completed"}
        )
    ):
        return "pending", False

    return "unknown", False


def receipt_operation_status(receipt: Mapping[str, Any], *, write: bool) -> str:
    """Classify this operation strictly onto the unified 9-write or 4-read status."""
    status, _ = classify_receipt_status(receipt, write=write)
    return status


_GENERIC_ERROR_CODES = frozenset(
    {
        "agent_gateway_rejected",
        "external_tool_rejected",
        "external_bridge_error",
        "unity_core_tool_rejected",
        "wrapper_unknown",
    }
)


def is_gesture_manager_entry_pending(tool_name: str, value: Any) -> bool:
    """Recognize the exact Core receipt for an asynchronous GM Play entry."""

    if str(tool_name or "").strip() != "vrcforge_gesture_manager_enter_play_mode":
        return False
    completion = value.get("completionVerification") if isinstance(value, Mapping) else None
    pending: list[tuple[Mapping[str, Any], int]] = []
    if isinstance(value, Mapping):
        pending.append((value, 0))
    seen: set[int] = set()
    while pending:
        candidate, depth = pending.pop(0)
        if id(candidate) in seen:
            continue
        seen.add(id(candidate))
        if (
            candidate.get("enterPlayModePending") is True
            and candidate.get("isPlayMode") is False
            and candidate.get("moduleConnected") is False
            and candidate.get("commitState") == "enter_play_mode_requested"
        ):
            # The original scheduling receipt remains public alongside its own verified readback.
            return not (
                isinstance(completion, Mapping) and completion.get("schema") == "vrcforge.editor_state_completion.v1"
                and completion.get("verified") is True and completion.get("moduleConnected") is True
                and completion.get("isPlayMode") is True
                and all(not candidate.get(key) or candidate[key] == completion.get(key)
                        for key in ("playModeTransitionId", "avatarPath", "managerPath"))
            )
        if depth >= 2:
            continue
        for key in ("structuredContent", "result", "payload", "data"):
            nested = candidate.get(key)
            if isinstance(nested, Mapping):
                pending.append((nested, depth + 1))
    return False


def _source_error_code(source: Mapping[str, Any]) -> str:
    return str(
        source.get("errorCode")
        or source.get("causeCode")
        or source.get("code")
        or ""
    ).strip()


def _source_error_message(source: Mapping[str, Any]) -> str:
    for key in ("error", "message", "reason"):
        value = source.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _result_source_priority(source: Mapping[str, Any]) -> int:
    """Rank exact domain errors ahead of generic transport/wrapper summaries."""

    code = _source_error_code(source).casefold()
    layer = str(source.get("failureLayer") or "").strip().casefold()
    phase = str(source.get("failurePhase") or "").strip().casefold()
    schema = str(source.get("schema") or "").strip()
    precise_code = bool(code and code not in _GENERIC_ERROR_CODES)
    precise_layer = bool(layer and layer != "unknown")
    precise_cause = False
    for key in ("failureCause", "rootCause"):
        nested_cause = source.get(key)
        if isinstance(nested_cause, Mapping):
            nested_code = _source_error_code(nested_cause).casefold()
            nested_layer = str(
                nested_cause.get("failureLayer")
                or nested_cause.get("layer")
                or ""
            ).strip().casefold()
            nested_phase = str(
                nested_cause.get("failurePhase")
                or nested_cause.get("phase")
                or ""
            ).strip().casefold()
            if (
                (nested_code and nested_code not in _GENERIC_ERROR_CODES)
                or (nested_layer and nested_layer != "unknown")
                or (nested_phase and "wrapper" not in nested_phase)
            ):
                precise_cause = True
                break
        elif nested_cause not in (None, "", [], {}):
            precise_cause = True
            break
    if schema == EXTERNAL_TOOL_ERROR_SCHEMA and (precise_code or precise_layer or precise_cause):
        return 0
    if precise_code or precise_layer or precise_cause:
        return 1
    if code or layer == "unknown" or "wrapper" in phase:
        return 3
    return 2


def prioritize_result_sources(sources: list[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return a stable exact-cause-first view without discarding wrappers."""

    return sorted(sources, key=_result_source_priority)


def _bounded_contract_value(value: Any, *, depth: int = 0) -> Any:
    """Keep shared result facts structured without copying arbitrary dumps."""

    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, str):
        return value.strip()[:600]
    if depth >= 3:
        return "[bounded]"
    if isinstance(value, Mapping):
        return {
            str(key)[:120]: _bounded_contract_value(item, depth=depth + 1)
            for key, item in list(value.items())[:24]
        }
    if isinstance(value, (list, tuple)):
        return [_bounded_contract_value(item, depth=depth + 1) for item in value[:24]]
    return str(value)[:600]


def canonical_result_facts(
    sources: list[Mapping[str, Any]], *, success: bool | None = None, status: str | None = None,
    write: bool = False, persistent: bool = True,
) -> dict[str, Any]:
    """Project the shared result/cause fields for internal and external agents."""

    expanded_sources: list[Mapping[str, Any]] = []
    for source in sources:
        expanded_sources.append(source)
        details = source.get("details")
        if isinstance(details, Mapping):
            expanded_sources.append(details)
    expanded_sources = prioritize_result_sources(expanded_sources)

    def first(*names: str) -> Any:
        for source in expanded_sources:
            for name in names:
                if name not in source:
                    continue
                value = source[name]
                # An unknown alias at a higher-priority boundary must not
                # hide an exact sibling fact from the structured domain result.
                if value in (None, ""):
                    continue
                return _bounded_contract_value(value)
        return None

    failed = success is False or is_mcp_error_status(status) or status == "rolled_back"
    readiness_blocked = first("ready") is False
    cause_relevant = failed or readiness_blocked
    cause = first("failureCause", "cause") if cause_relevant else None
    if isinstance(cause, Mapping):
        cause = {
            key: _bounded_contract_value(cause[key])
            for key in (
                "code", "errorCode", "causeCode", "message", "error", "reason",
                "failureLayer", "layer", "failurePhase", "phase", "category", "type",
                "rootCause", "causes",
            )
            if key in cause and cause[key] not in (None, "")
        }
    if cause_relevant and cause is None:
        cause_fields = {
            key: first(*names)
            for key, names in {
                "code": ("errorCode", "causeCode", "code"),
                "message": ("error", "message", "reason"),
                # Generic Unity payloads legitimately use `layer` for a
                # GameObject layer and `phase` for domain state. Only the
                # explicit failure names are safe at the shared top level.
                "failureLayer": ("failureLayer",),
                "failurePhase": ("failurePhase",),
            }.items()
        }
        cause_fields = {
            key: value
            for key, value in cause_fields.items()
            if value not in (None, "") and not isinstance(value, Mapping)
        }
        cause = {key: value for key, value in cause_fields.items() if value not in (None, "")}
    elif cause_relevant and not isinstance(cause, Mapping):
        cause = {"message": cause}

    from backend.unity.package_receipts import package_state

    facts: dict[str, Any] = {}
    if package := package_state(expanded_sources):
        facts["unityPackage"] = package
    cause_only_keys = {
        "errorCode",
        "failureLayer",
        "failurePhase",
        "failureCause",
        "rootCause",
        "causeChain",
    }
    for key, names in (
        ("ready", ("ready",)),
        ("blockingReasons", ("blockingReasons", "blocking_reasons")),
        ("errorCode", ("errorCode", "causeCode", "code")),
        ("failureLayer", ("failureLayer",)),
        ("failurePhase", ("failurePhase",)),
        ("failureCause", ("failureCause", "cause")),
        ("rootCause", ("rootCause", "root_cause")),
        ("observed", ("observed",)),
        ("expected", ("expected",)),
        ("delta", ("delta",)),
        ("evidence", ("evidence",)),
        ("causeChain", ("causeChain", "causes")),
        ("nextAction", ("nextAction", "nextActions", "recommendedAction")),
        ("recoveryAction", ("recoveryAction",)),
        ("recoveryToolCall", ("recoveryToolCall",)),
        ("recoveryBindingTool", ("recoveryBindingTool",)),
        ("recovery", ("recovery", "recoveryRequired", "checkpointRecoveryRequired")),
    ):
        if (
            key in cause_only_keys and not cause_relevant
        ):
            continue
        # Keep a structured recovery explanation ahead of a boolean alias
        # carried by an earlier wrapper projection.
        value = first("recovery") if key == "recovery" else first(*names)
        if key == "recovery" and value is None:
            value = first(*names)
        if value not in (None, "", [], {}) and value != "unknown":
            facts[key] = value
    if cause and "failureCause" not in facts:
        facts["failureCause"] = _bounded_contract_value(cause)
    if cause and "rootCause" not in facts:
        root = cause.get("rootCause") if isinstance(cause, Mapping) else None
        facts["rootCause"] = root if root not in (None, "") else _bounded_contract_value(cause)
    if isinstance(cause, Mapping):
        for target, names in (
            ("errorCode", ("code", "errorCode", "causeCode")),
            ("failureLayer", ("failureLayer", "layer")),
            ("failurePhase", ("failurePhase", "phase")),
        ):
            if target in facts:
                continue
            for name in names:
                value = cause.get(name)
                if (
                    value not in (None, "")
                    and str(value).strip().casefold() != "unknown"
                ):
                    facts[target] = _bounded_contract_value(value)
                    break

    for key, names in (
        ("toolRoutingStarted", ("toolRoutingStarted",)),
        ("mutationStarted", ("mutationStarted",)),
        ("mutationApplied", ("mutationApplied",)),
        ("committed", ("committed",)),
    ):
        raw_value = _first_present(expanded_sources, *names)
        if raw_value is not _UNSET and (raw_value is None or isinstance(raw_value, bool)):
            facts[key] = raw_value

    for key in (
        "retryable",
        "recoveryRequired",
        "checkpointRecoveryRequired",
        "temporaryCleanupRequired",
    ):
        raw_value = _first_present(expanded_sources, key)
        if isinstance(raw_value, bool):
            facts[key] = raw_value

    raw_commit_state = _first_present(expanded_sources, "commitState")
    commit_state = ""
    if raw_commit_state is not _UNSET:
        commit_state = str(raw_commit_state or "").strip().casefold()
        if commit_state == "committed":
            commit_state = "complete"
        if commit_state not in _KNOWN_COMMIT_STATES:
            commit_state = ""
    if persistent and not commit_state and (
        "mutationStarted" in facts
        or "committed" in facts
        or (write and status is not None)
    ):
        # A read that changed nothing has no commit to recover.
        if facts.get("mutationStarted") is False and (facts.get("committed") is False or not write):
            commit_state = "not_started"
        elif facts.get("committed") is True:
            commit_state = "complete"
        elif status == "partial":
            commit_state = "partial"
        elif status in {"not_executed", "denied", "awaiting_approval"}:
            commit_state = "not_started"
        elif status == "rolled_back":
            commit_state = "rolled_back"
        else:
            commit_state = "unknown"
    raw_persistence = _first_present(expanded_sources, "persistenceState")
    if write and persistent and not commit_state:
        commit_state = "unknown"
    if (
        commit_state == "not_started"
        and facts.get("mutationStarted") is False
        and facts.get("committed") is False
    ):
        # A wrapper may carry a stale recovery projection from an unknown
        # commit-state path. Explicit no-write facts are authoritative.
        recovery = facts.get("recovery")
        explicit_recovery = (
            facts.get("recoveryRequired") is True
            or facts.get("checkpointRecoveryRequired") is True
            or facts.get("temporaryCleanupRequired") is True
        )
        automatic_unknown_recovery = recovery in (
            {"required": True, "reason": "Commit state is unknown; preserve the current state."},
            {"required": True, "reason": (
                "Commit state is unknown; preserve the current state and read back "
                "the exact target before any retry."
            )},
        )
        if not explicit_recovery and (
            not isinstance(recovery, Mapping) or automatic_unknown_recovery
        ):
            facts["recovery"] = {
                "required": False,
                "reason": "No mutation started.",
            }
        if facts.get("nextAction") == "Read back the exact target state before retrying the write.":
            facts.pop("nextAction")
    raw_safe_to_retry = _first_bool(expanded_sources, "safeToRetry")
    retryable = facts.get("retryable")
    if isinstance(raw_safe_to_retry, bool):
        retryable = raw_safe_to_retry and retryable is not False
    if (commit_state == "unknown" and status != "done") or (
        failed and write and (
            commit_state in {"partial", "complete"}
            or any(facts.get(key) is True for key in (
                "committed", "recoveryRequired", "checkpointRecoveryRequired", "temporaryCleanupRequired",
            ))
        )
    ):
        retryable = False
    if isinstance(retryable, bool):
        facts["retryable"] = facts["safeToRetry"] = retryable
    if commit_state == "unknown" and status not in {"done", "not_executed", "denied", "rolled_back"}:
        # A completed job (for example a non-saving AssetDatabase refresh)
        # need not establish asset persistence. Do not invent recovery work
        # from that missing fact; explicit recovery instructions stay intact.
        execution_complete = (
            success is True
            and (
                status == "done"
                or (
                    first("completionKnown") is True
                    and (first("operationStatus") == "success" or first("status") == "done")
                )
            )
        )
        if not execution_complete:
            facts.setdefault(
                "nextAction",
                "Read back the exact target state before retrying the write.",
            )
            facts.setdefault(
                "recovery",
                {
                    "required": True,
                    "reason": (
                        "Commit state is unknown; preserve the current state and read back "
                        "the exact target before any retry."
                    ),
                },
            )

    if write and not persistent:
        facts["persistenceState"] = "not_applicable"
    elif write:
        persistence_state = str(raw_persistence).strip().casefold() if isinstance(raw_persistence, str) else ""
        saved_false = any(source.get("saved") is False or source.get("sceneSaved") is False for source in expanded_sources)
        saved_true = any(source.get("saved") is True or source.get("sceneSaved") is True or source.get("persistedReadback") is True for source in expanded_sources)
        in_memory_ok = any(
            source.get("persistenceState") == "in_memory"
            or (source.get("inMemoryReadback") is True and source.get("readbackVerified") is True)
            for source in expanded_sources
        )
        committed = facts.get("committed") is True and commit_state in {"complete", "no_change"}
        facts["persistenceState"] = persistence_state or (
            "in_memory" if committed and in_memory_ok and not saved_true
            else "persisted" if committed and saved_true and not saved_false
            else commit_state if commit_state in {"not_started", "pending", "unknown"}
            else "handler_reported"
        )

    precise_present = cause_relevant and any(
        _result_source_priority(source) <= 1 for source in expanded_sources
    )
    wrapper_traces: list[dict[str, Any]] = []
    if precise_present:
        for source in expanded_sources:
            code = _source_error_code(source)
            layer = str(source.get("failureLayer") or "").strip()
            phase = str(source.get("failurePhase") or "").strip()
            message = _source_error_message(source)
            is_wrapper = (
                code.casefold() in _GENERIC_ERROR_CODES
                or layer.casefold() == "unknown"
                or "wrapper" in phase.casefold()
            )
            if not is_wrapper or not any((code, layer, phase, message)):
                continue
            trace = {
                key: value
                for key, value in (
                    ("kind", "wrapper"),
                    ("code", code),
                    ("message", message),
                    ("failureLayer", layer),
                    ("failurePhase", phase),
                )
                if value
            }
            if trace not in wrapper_traces:
                wrapper_traces.append(trace)
    if wrapper_traces:
        existing_chain = facts.get("causeChain")
        chain = list(existing_chain) if isinstance(existing_chain, list) else []
        for trace in wrapper_traces:
            if trace not in chain:
                chain.append(trace)
        facts["causeChain"] = chain
    return facts


def _bounded_cause_message(value: str, limit: int = 300) -> str:
    if len(value) <= limit:
        return value
    window = value[:limit]
    for separator in (". ", "。"):
        cut = window.rfind(separator)
        if cut >= limit // 2:
            return window[: cut + 1].rstrip() + " …"
    return window.rstrip() + " …"


def external_exception_details(exc: BaseException) -> dict[str, Any]:
    """Serialize a bounded exception chain without inventing a new reason."""

    chain: list[dict[str, Any]] = []
    seen: set[int] = set()
    current: BaseException | None = exc
    raw_result: dict[str, Any] | None = None

    while current is not None and len(chain) < _EXCEPTION_CHAIN_LIMIT:
        identity = id(current)
        if identity in seen:
            break
        seen.add(identity)

        entry: dict[str, Any] = {
            "type": type(current).__name__,
            # Cause chains repeat the boundary message; keep each entry
            # bounded so one verbose exception cannot dominate the object.
            "message": _bounded_cause_message(str(current)),
        }
        for source_name, target_name in (
            ("cause_code", "errorCode"),
            ("error_code", "errorCode"),
            ("code", "errorCode"),
            ("core_tool", "coreTool"),
            ("failure_layer", "failureLayer"),
            ("failure_phase", "failurePhase"),
        ):
            value = getattr(current, source_name, None)
            if value not in (None, "") and target_name not in entry:
                entry[target_name] = value
        retryable = getattr(current, "retryable", None)
        if isinstance(retryable, bool):
            entry["retryable"] = retryable
        details = getattr(current, "details", None)
        if isinstance(details, Mapping) and details:
            entry["details"] = dict(details)
        candidate_result = getattr(current, "raw_result", None)
        if raw_result is None and isinstance(candidate_result, Mapping):
            raw_result = dict(candidate_result)
        chain.append(entry)
        current = current.__cause__ or current.__context__

    primary = dict(chain[0]) if chain else {"type": type(exc).__name__, "message": str(exc)}
    result: dict[str, Any] = {
        "schema": EXTERNAL_EXCEPTION_SCHEMA,
        **primary,
        "causes": chain[1:],
    }
    if raw_result is not None:
        result["rawResult"] = raw_result
    return result


def external_exception_raw_result(details: Mapping[str, Any]) -> dict[str, Any] | None:
    value = details.get("rawResult")
    return dict(value) if isinstance(value, Mapping) else None


def _first_present(sources: list[Mapping[str, Any]], *names: str) -> Any:
    for source in sources:
        for name in names:
            if name in source:
                return source[name]
    return _UNSET


def _optional_bool(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def _first_bool(sources: list[Mapping[str, Any]], *names: str) -> Any:
    for source in sources:
        for name in names:
            value = source.get(name)
            if isinstance(value, bool):
                return value
    return _UNSET


def _first_commit_state(sources: list[Mapping[str, Any]]) -> str:
    saw_unknown = False
    for source in sources:
        value = str(source.get("commitState") or "").strip().casefold()
        if value == "committed":
            value = "complete"
        if value in _KNOWN_COMMIT_STATES:
            if value != "unknown":
                return value
            saw_unknown = True
    return "unknown" if saw_unknown else ""


def tool_argument_recovery(issues: list) -> dict[str, Any]:
    """Describe a schema rejection before any tool is dispatched."""
    return {
        "status": "not_executed",
        "reason": "invalid_arguments",
        "recoveryAction": "fix_and_retry",
        "issues": issues,
        "toolRoutingStarted": False,
        "mutationStarted": False,
        "committed": False,
        "retryable": True,
    }


def external_jsonrpc_error(raw: Mapping[str, Any] | None) -> tuple[Mapping[str, Any], Mapping[str, Any]]:
    error = raw.get("error") if isinstance(raw, Mapping) and raw.get("jsonrpc") == "2.0" else None
    if (
        not isinstance(error, Mapping)
        or type(error.get("code")) is not int
        or not isinstance(error.get("message"), str)
    ):
        return {}, {}
    data = error.get("data")
    return error, data if isinstance(data, Mapping) else {}


def build_external_tool_error(
    *,
    error: Any = "",
    error_code: str = "",
    failure_layer: str = "",
    failure_phase: str = "",
    operation_kind: str = "unknown",
    tool: str = "",
    tool_routing_started: bool | None = None,
    mutation_started: Any = _UNSET,
    committed: Any = _UNSET,
    commit_state: str = "",
    retryable: Any = _UNSET,
    checkpoint_recovery_required: Any = _UNSET,
    temporary_cleanup_required: Any = _UNSET,
    checkpoint_id: str = "",
    recovery_id: str = "",
    console_before: Mapping[str, Any] | None = None,
    console_after: Mapping[str, Any] | None = None,
    raw_result: Mapping[str, Any] | None = None,
    exception: BaseException | None = None,
    details: Mapping[str, Any] | None = None,
    surface: str = "internal",
) -> dict[str, Any]:
    """Build the one lossless external rejection object.

    Callers must supply facts known at the rejection point.  This function
    never classifies failures from message text or from an error-code allowlist.
    Missing write facts remain unknown instead of being guessed.
    """

    exception_error = getattr(exception, "external_error", None)
    exception_raw_result = (
        exception_error.get("rawResult")
        if isinstance(exception_error, Mapping)
        and isinstance(exception_error.get("rawResult"), Mapping)
        else None
    )
    direct_exception_raw_result = getattr(exception, "raw_result", None)
    raw = (
        dict(raw_result)
        if isinstance(raw_result, Mapping)
        else dict(direct_exception_raw_result)
        if isinstance(direct_exception_raw_result, Mapping)
        else dict(exception_raw_result)
        if isinstance(exception_raw_result, Mapping)
        else {}
    )
    original_raw = raw
    rpc_error, rpc_data = external_jsonrpc_error(raw)
    if rpc_error:
        raw = dict(rpc_data)
        raw["errorCode"] = _source_error_code(raw) or str(rpc_error["code"])
        if not raw.get("error") and not raw.get("message"):
            raw["message"] = rpc_error["message"]
    nested_error = raw.get("errorDetails")
    nested_write_failure = raw.get("writeFailure")
    nested_details = raw.get("details")
    nested_structured = raw.get("structuredContent")
    nested_result = raw.get("result")
    nested_raw_result = raw.get("rawResult")
    nested_result_structured = (
        nested_result.get("structuredContent")
        if isinstance(nested_result, Mapping)
        else None
    )
    nested_result_details = (
        nested_result.get("details")
        if isinstance(nested_result, Mapping)
        else None
    )
    # A failed Core call can be wrapped once by MCP and once by the gateway.
    # Only accept the bounded domain data from those two known shapes; never
    # search arbitrary data recursively or infer state from an error message.
    nested_core_data: list[Mapping[str, Any]] = []
    for transport, structured in (
        (raw, nested_structured),
        (nested_result, nested_result_structured),
    ):
        if not isinstance(transport, Mapping) or not isinstance(structured, Mapping):
            continue
        data = structured.get("data")
        if (
            transport.get("isError") is not True
            or (
                structured.get("success") is not False
                and not is_mcp_error_status(structured.get("status"))
                and _norm_token(structured.get("status")) != "failed"
            )
            or not isinstance(data, Mapping)
            or str(data.get("schema") or "").casefold().startswith("vrcforge.") is False
            or (data.get("ok") is not False and not is_mcp_error_status(data.get("status")) and _norm_token(data.get("status")) != "failed")
            or type(data.get("mutationStarted")) is not bool
            or type(data.get("committed")) is not bool
            or (
                data.get("commitState") is not None
                and str(data.get("commitState") or "").casefold() not in _KNOWN_COMMIT_STATES
            )
        ):
            continue
        operation_ids = [
            str(value).strip()
            for value in (
                raw.get("operationId"),
                transport.get("operationId"),
                structured.get("operationId"),
                data.get("operationId"),
            )
            if value not in (None, "")
        ]
        if len(set(operation_ids)) > 1:
            continue
        if (
            raw.get("commitState") not in (None, "", "unknown")
            and str(raw.get("commitState")).casefold() != str(data.get("commitState")).casefold()
        ):
            continue
        if (
            type(raw.get("mutationStarted")) is bool
            and raw.get("mutationStarted") is not data.get("mutationStarted")
        ):
            continue
        if (
            type(raw.get("committed")) is bool
            and raw.get("committed") is not data.get("committed")
        ):
            continue
        nested_core_data.append(data)
    sources = [
        source
        for source in (
            nested_error if isinstance(nested_error, Mapping) else None,
            nested_write_failure if isinstance(nested_write_failure, Mapping) else None,
            raw,
            exception_error if isinstance(exception_error, Mapping) else None,
            nested_details if isinstance(nested_details, Mapping) else None,
            nested_structured if isinstance(nested_structured, Mapping) else None,
            nested_result if isinstance(nested_result, Mapping) else None,
            nested_raw_result if isinstance(nested_raw_result, Mapping) else None,
            nested_result_details if isinstance(nested_result_details, Mapping) else None,
            nested_result_structured if isinstance(nested_result_structured, Mapping) else None,
            *nested_core_data,
        )
        if isinstance(source, Mapping)
    ]
    # Facts established by the current boundary must remain an authoritative
    # cause source even when an exception carries an older generic
    # agent_gateway_rejected external_error projection.
    boundary_source = {
        key: value
        for key, value in (
            ("errorCode", error_code),
            ("failureLayer", failure_layer),
            ("failurePhase", failure_phase),
            ("error", error),
        )
        if value not in (None, "")
    }
    # A boundary without an explicit code is only a transport fallback; do
    # not let its generic layer/message outrank an exact raw Core result.
    if error_code and failure_phase == "before_write_handler" and boundary_source:
        boundary_cause = {
            key: value
            for key, value in (
                ("code", error_code),
                ("message", error),
                ("failureLayer", failure_layer),
                ("failurePhase", failure_phase),
            )
            if value not in (None, "")
        }
        if boundary_cause:
            boundary_source["failureCause"] = boundary_cause
            boundary_source["rootCause"] = boundary_cause
        sources.append(boundary_source)

    exception_details = external_exception_details(exception) if exception is not None else None
    if isinstance(exception_details, dict):
        # Native authorization failures need a stable machine-readable class
        # at every transport boundary. Preserve an explicitly supplied code
        # on richer exceptions, but classify a plain PermissionError here.
        if isinstance(exception, PermissionError):
            exception_details.setdefault("errorCode", "permission_denied")
            exception_details.setdefault("retryable", False)
        # rawResult is preserved once at the canonical object root.
        exception_details.pop("rawResult", None)
        # The transport exception is a traceable source, but an exact
        # structured Core rejection remains the authoritative domain cause.
        sources.append(exception_details)
    sources = prioritize_result_sources(sources)
    exception_code = (
        str(exception_details.get("errorCode") or "")
        if isinstance(exception_details, Mapping)
        else ""
    )

    source_error = _first_present(sources, "error", "message", "reason")
    error_value = source_error if source_error is not _UNSET else error
    if error_value is _UNSET or error_value in (None, ""):
        error_value = str(exception or "External tool request was rejected.")

    source_code = _first_present(sources, "errorCode", "code")
    source_code_value = "" if source_code is _UNSET else str(source_code)
    if source_code_value in {"external_tool_rejected", "agent_gateway_rejected"}:
        source_code_value = ""
    resolved_code = str(
        source_code_value
        or error_code
        or exception_code
        or "external_tool_rejected"
    )
    source_layer = _first_present(sources, "failureLayer")
    source_phase = _first_present(sources, "failurePhase", "phase")
    source_routing = _first_bool(sources, "toolRoutingStarted")

    resolved_mutation = (
        _first_bool(sources, "mutationStarted")
        if mutation_started is _UNSET
        else mutation_started
    )
    resolved_committed = (
        _first_bool(sources, "committed") if committed is _UNSET else committed
    )
    resolved_retryable = (
        _first_bool(sources, "retryable") if retryable is _UNSET else retryable
    )
    resolved_checkpoint_recovery = (
        _first_bool(sources, "checkpointRecoveryRequired")
        if checkpoint_recovery_required is _UNSET
        else checkpoint_recovery_required
    )
    resolved_temporary_cleanup = (
        _first_bool(sources, "temporaryCleanupRequired")
        if temporary_cleanup_required is _UNSET
        else temporary_cleanup_required
    )

    source_commit_state = _first_commit_state(sources)
    resolved_commit_state = str(
        commit_state or source_commit_state
    ).strip().casefold()
    if resolved_commit_state == "committed":
        resolved_commit_state = "complete"
    resolved_mutation_bool = _optional_bool(resolved_mutation)
    resolved_committed_bool = _optional_bool(resolved_committed)
    if (operation_kind == "write" and raw.get("state") == "not_invoked"
            and raw.get("triggered") is False and raw.get("mutationMayHaveStarted") is False
            and resolved_mutation_bool is None and resolved_committed_bool is None):
        resolved_mutation_bool = resolved_committed_bool = False
        resolved_commit_state = "not_started"
    if resolved_commit_state not in _KNOWN_COMMIT_STATES:
        resolved_commit_state = (
            "not_started"
            if resolved_mutation_bool is False and resolved_committed_bool is False
            else "unknown"
        )
    if (
        operation_kind == "read"
        and mutation_started is False
        and committed is False
        and resolved_commit_state == "unknown"
    ):
        # The registered read boundary knows this attempt cannot mutate. A
        # mixed-capability Core tool's earlier unknown wrapper is not stronger
        # evidence than these explicit facts. Do not infer reads for writes or
        # unknown operations, or erase a known committed/partial result.
        resolved_commit_state = "not_started"

    source_console = _first_present(sources, "console")
    source_console = source_console if isinstance(source_console, Mapping) else {}
    before = (
        dict(console_before)
        if isinstance(console_before, Mapping)
        else dict(source_console.get("before"))
        if isinstance(source_console.get("before"), Mapping)
        else {}
    )
    after = (
        dict(console_after)
        if isinstance(console_after, Mapping)
        else dict(source_console.get("after"))
        if isinstance(source_console.get("after"), Mapping)
        else {}
    )

    source_tool = _first_present(sources, "tool", "toolName")
    source_checkpoint_id = _first_present(sources, "checkpointId")
    source_recovery_id = _first_present(sources, "recoveryId")
    source_details = _first_present(sources, "details")
    merged_details = dict(source_details) if isinstance(source_details, Mapping) else {}
    if rpc_error:
        merged_details["jsonRpcErrorCode"] = rpc_error["code"]
        for key in ("connectedProjects", "knownProjectPaths"):
            if key in raw:
                merged_details.setdefault(key, raw[key])
    if isinstance(details, Mapping):
        merged_details.update(details)

    source_layer_value = "" if source_layer is _UNSET else str(source_layer)
    if source_layer_value == "unknown":
        source_layer_value = ""
    is_write_op = operation_kind.casefold() == "write" or (
        operation_kind.casefold() == "unknown"
        and (
            resolved_mutation_bool is True
            or resolved_committed_bool is True
            or resolved_commit_state in {"partial", "rolled_back"}
        )
    )
    resolved_routing_bool = (
        tool_routing_started
        if isinstance(tool_routing_started, bool)
        else _optional_bool(source_routing)
    )
    raw_status_token = _norm_token(raw.get("status"))
    is_legacy_write_failed = bool(
        is_write_op
        and raw_status_token == "failed"
        and str(raw.get("schema") or "") != EXTERNAL_TOOL_ERROR_SCHEMA
    )
    phase_value = str(("" if source_phase is _UNSET else source_phase) or failure_phase)
    execution_interrupted = bool(
        is_write_op
        and exception is not None
        and resolved_mutation_bool is None
        and resolved_committed_bool is None
        and resolved_commit_state == "unknown"
        and resolved_routing_bool is not False
        and phase_value not in {
            "before_write_handler",
            "write_preparation",
            "tool_catalogue_lookup",
            "argument_validation",
            "selection",
        }
    )
    error_status_probe: dict[str, Any] = {
        "schema": "" if is_legacy_write_failed else (raw.get("schema") or ""),
        "status": "" if is_legacy_write_failed else (raw.get("status") or ("failed" if not is_write_op else "")),
        "ok": False,
        "error": dict(error_value) if isinstance(error_value, Mapping) else str(error_value),
        "errorCode": resolved_code,
        "failureLayer": str(source_layer_value or failure_layer or "unknown"),
        "failurePhase": phase_value,
        "toolRoutingStarted": resolved_routing_bool,
        "mutationStarted": resolved_mutation_bool,
        "committed": resolved_committed_bool,
        "commitState": resolved_commit_state,
        "isError": True,
        **({"executionInterrupted": True} if execution_interrupted else {}),
    }
    resolved_status, invalid_explicit = classify_receipt_status(
        error_status_probe,
        write=is_write_op,
        views=[error_status_probe, raw, *sources],
    )
    if invalid_explicit:
        warn_incomplete_tool_receipt(f"Invalid explicit status on error receipt: {raw.get('status')!r}")
    result: dict[str, Any] = {
        **({"status": resolved_status} if resolved_status == "rollback_failed" else {}),
        **(
            {"affectedFiles": _bounded_contract_value(raw["affectedFiles"])}
            if resolved_status == "rollback_failed" and isinstance(raw.get("affectedFiles"), list)
            else {}
        ),
        "schema": EXTERNAL_TOOL_ERROR_SCHEMA,
        "status": resolved_status,
        "tool": str(tool or ("" if source_tool is _UNSET else source_tool) or ""),
        "operationKind": str(operation_kind or "unknown"),
        "errorCode": resolved_code,
        "error": dict(error_value) if isinstance(error_value, Mapping) else str(error_value),
        "failureLayer": str(
            source_layer_value or failure_layer
            or "unknown"
        ),
        "failurePhase": str(
            ("" if source_phase is _UNSET else source_phase) or failure_phase
        ),
        "toolRoutingStarted": resolved_routing_bool,
        "mutationStarted": resolved_mutation_bool,
        "committed": resolved_committed_bool,
        "retryable": _optional_bool(resolved_retryable),
        "checkpointRecoveryRequired": (
            _optional_bool(resolved_checkpoint_recovery)
            if resolved_checkpoint_recovery is not _UNSET
            else None
        ),
        "temporaryCleanupRequired": (
            _optional_bool(resolved_temporary_cleanup)
            if resolved_temporary_cleanup is not _UNSET
            else None
        ),
        "checkpointId": str(
            checkpoint_id
            or ("" if source_checkpoint_id is _UNSET else source_checkpoint_id)
            or ""
        ),
        "recoveryId": str(
            recovery_id
            or ("" if source_recovery_id is _UNSET else source_recovery_id)
            or ""
        ),
        "console": {"before": before, "after": after},
        "details": merged_details,
    }
    source_reason = _first_present(sources, "reason")
    if source_reason is not _UNSET and source_reason not in (None, ""):
        result["reason"] = source_reason
    elif resolved_status in {"not_executed", "denied", "awaiting_approval"}:
        result["reason"] = (
            (error_value if isinstance(error_value, str) else "")
            or resolved_code
        )
    resolved_contract_source: dict[str, Any] = {
        "mutationStarted": resolved_mutation_bool,
        "committed": resolved_committed_bool,
        "commitState": resolved_commit_state,
    }
    if isinstance(resolved_retryable, bool):
        resolved_contract_source["retryable"] = resolved_retryable
    source_safe_to_retry = _first_bool(sources, "safeToRetry")
    if isinstance(source_safe_to_retry, bool):
        resolved_contract_source["safeToRetry"] = source_safe_to_retry
    for key in ("checkpointRecoveryRequired", "temporaryCleanupRequired"):
        if isinstance(result[key], bool):
            resolved_contract_source[key] = result[key]
    if _first_bool(sources, "recoveryRequired") is True:
        resolved_contract_source["recoveryRequired"] = True
    # Facts explicitly known by this boundary (for example
    # write_preparation/before_write_handler) participate in the same cause
    # ordering as nested payloads. This prevents an exception's generic
    # default from overwriting a more exact boundary diagnosis.
    shared_facts = canonical_result_facts(
        [result, {"commitState": resolved_commit_state}, *sources],
        success=False,
        status=resolved_status,
        write=is_write_op,
    )
    resolved_write_facts = canonical_result_facts(
        [resolved_contract_source],
        success=False,
        status=resolved_status,
        write=is_write_op,
    )
    for key in (
        "mutationStarted",
        "committed",
        "retryable",
        "safeToRetry",
        "persistenceState",
    ):
        if key in resolved_write_facts and (
            key != "persistenceState" or key not in shared_facts
        ):
            shared_facts[key] = resolved_write_facts[key]
    if resolved_commit_state == "unknown":
        shared_facts.setdefault("nextAction", resolved_write_facts.get("nextAction"))
        shared_facts.setdefault("recovery", resolved_write_facts.get("recovery"))
    shared_facts.pop("status", None)
    result.update(shared_facts)
    if isinstance(result.get("error"), dict) and isinstance(result.get("retryable"), bool):
        result["error"]["retryable"] = result["retryable"]
    if exception_details is not None:
        # The exception chain repeats the boundary message; the type and code
        # stay traceable without restating it a third time.
        if str(exception_details.get("message") or "") == str(result.get("error")):
            exception_details = {k: v for k, v in exception_details.items() if k != "message"}
        result["exception"] = exception_details
    if original_raw:
        result["rawResult"] = original_raw
    cause = result.get("failureCause") or {}
    diagnosis = _source_error_message(cause) if isinstance(cause, Mapping) else ""
    diagnosis = diagnosis or _source_error_message(result) or resolved_code
    if operation_kind == "protocol":
        route = instruction("Check the MCP request method, parameters and negotiated protocol version against the server response.")
    elif result["toolRoutingStarted"] is False:
        route = instruction("Check the rejected request against the tool's current schema and access requirements before submitting a corrected call.")
    elif is_write_op and resolved_status in {"not_executed", "denied"}:
        route = instruction("Inspect the reported precondition and correct it before submitting a new write request.")
    elif is_write_op:
        route = instruction("Inspect the checkpoint and read back the affected target before making another write.")
    else:
        route = search_error(diagnosis, surface)
    # A wrapper created before the handler's no-write evidence was available
    # cannot prescribe recovery for an unknown commit after the fact.
    guidance_sources = [source for source in sources if not (
        source is exception_error
        and (
            source.get("commitState") == "unknown"
            or source.get("status") == "unknown"
            or source.get("mutationStarted") is None
        )
        and resolved_commit_state == "not_started"
        and result["mutationStarted"] is False
    )]
    result.update(failure_guidance([*guidance_sources, merged_details, result],
        what=f"{result['tool'] or operation_kind.capitalize()} request failed.", why=diagnosis,
        default_next=route, surface=surface,
        declared=raw if raw.get("schema") == EXTERNAL_TOOL_ERROR_SCHEMA else None))
    strip_deleted_status_fields(result)
    return result


def external_write_failure_view(error_object: Mapping[str, Any]) -> dict[str, Any]:
    """Compatibility view derived from the canonical external error object."""

    keys = (
        "what", "why", "next",
        "status",
        "reason",
        "affectedFiles",
        "persistenceState",
        "failureLayer",
        "failurePhase",
        "failureCause",
        "rootCause",
        "observed",
        "expected",
        "delta",
        "evidence",
        "causeChain",
        "nextAction",
        "recovery",
        "errorCode",
        "error",
        "toolRoutingStarted",
        "mutationStarted",
        "committed",
        "checkpointRecoveryRequired",
        "temporaryCleanupRequired",
        "checkpointId",
        "recoveryId",
        "console",
    )
    result = {
        "schema": WRITE_FAILURE_SCHEMA,
        **{key: error_object.get(key) for key in keys if key not in {"affectedFiles", "reason"} or key in error_object},
    }
    retryable = error_object.get("retryable")
    if isinstance(retryable, bool):
        result["retryable"] = retryable
    safe_to_retry = error_object.get("safeToRetry")
    if isinstance(safe_to_retry, bool):
        result["safeToRetry"] = safe_to_retry
    return strip_deleted_status_fields(result)
