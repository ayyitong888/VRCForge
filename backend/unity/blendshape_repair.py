"""Run one approved Edit write and observe its existing Core receipt through Play."""

from __future__ import annotations

import contextvars
import os
import time
from uuid import uuid4

from backend.common.values import ensure_dict, extract_tool_result_payload
from backend.unity import editor as unity_editor
from editor_state_completion import bound_editor_readback, fresh_play_mode_readback_arguments
from unity_mcp_core_client import WRITE_TIMEOUT_RECOVERY_META

SCHEMA = "vrcforge.blendshape_repair.v1"
_STATUS_TOOL = "vrc_get_runtime_observation"
_STATUS_TIMEOUT_SECONDS = 40
_STATUS_INTERVAL_SECONDS = 0.25


def repair_requested(arguments):
    enabled = os.environ.get("VRCFORGE_BLENDSHAPE_REPAIR_TRANSACTION", "1").strip().lower()
    return arguments.get("verifyInPlayMode") is True and enabled not in {"0", "false", "off", "no"}


def _separate_receipt_enabled():
    return os.environ.get("VRCFORGE_BLENDSHAPE_TIMEOUT_RECEIPT", "1").strip().lower() not in {"0", "false", "off", "no"}


def _confirmed_edit(receipt):
    edit = ensure_dict(receipt.get("editReceipt"))
    applied = edit.get("applied")
    return (receipt.get("initialEditSucceeded") is True and edit.get("readbackVerified") is True
            and isinstance(applied, list) and bool(applied))


def _read(invoke, settings, tool, arguments):
    result = invoke(settings, tool, arguments)
    payload = ensure_dict(extract_tool_result_payload(result))
    meta = ensure_dict(ensure_dict(result.payload).get("_meta"))
    if meta.get(WRITE_TIMEOUT_RECOVERY_META) == "recovered":
        return {**payload, "writeTimeoutRecovery": "recovered"}
    return payload


def prepare_repair(invoke, context, adjustments):
    """Capture the initial Edit scope before the user approves this explicit write."""
    captured = _read(invoke, context.settings, "vrc_capture_scan_scope", {
        "blendshapeRepair": {"avatarPath": context.avatar_path, "adjustments": adjustments},
    })
    token = captured.get("token")
    if captured.get("verified") is not True or not isinstance(token, str) or not token:
        raise RuntimeError("Could not capture the approved Edit scope: "
                           + str(captured.get("reason") or captured.get("error") or "scope unavailable"))
    return {"jobId": uuid4().hex, "scopeToken": token}


def _status(invoke, context, connection, request):
    with bound_editor_readback(connection):
        return _read(invoke, context.settings, _STATUS_TOOL, request)


def _receipt_matches(receipt, request):
    return (receipt.get("schema") == SCHEMA and receipt.get("jobId") == request["jobId"]
            and receipt.get("avatarPath") == request["avatarPath"])


def _wait_for_repair(invoke, context, connection, request, initial):
    deadline = time.monotonic() + _STATUS_TIMEOUT_SECONDS
    latest = initial if _receipt_matches(initial, request) else {}
    while time.monotonic() < deadline:
        try:
            result = _status(invoke, context, connection, request)
        except (RuntimeError, OSError, TimeoutError, ValueError):
            result = {}
        if _receipt_matches(result, request):
            latest = result
            if result.get("status") in {"completed", "failed", "cancelled"}:
                return latest
        elif "executionTarget" in connection:
            # An expected Edit/Play reload can replace the Core instance in the
            # same process. The shared binder admits only the same project/PID.
            connection = fresh_play_mode_readback_arguments(connection, unity_editor.list_execution_targets_sync)
        time.sleep(_STATUS_INTERVAL_SECONDS)
    return latest


def run_repair(invoke, context, arguments, tool_name, tool_arguments, recover_readback):
    """Submit once. A lost write response only permits polling and direct reads."""
    connection = {**arguments, "projectPath": str(context.settings.unity_project_path),
                  "avatarPath": context.avatar_path}
    request = {"jobId": tool_arguments["repair"]["jobId"], "avatarPath": context.avatar_path, "detailPage": 0}
    try:
        initial = _read(invoke, context.settings, tool_name, tool_arguments)
    except (RuntimeError, OSError) as exc:
        initial = {"error": str(exc), "commitState": "unknown"}
        details = ensure_dict(ensure_dict(getattr(exc, "external_error", None)).get("details"))
        if isinstance(exc, TimeoutError) or details.get("writeTimeoutRecovery") == "unresolved":
            initial["writeTimeoutRecovery"] = "unresolved"
    if (initial.get("ok") is False and initial.get("commitState") == "not_started"
            and initial.get("mutationStarted") is False):
        return {**initial, "ok": False, "retryable": False, "safeToRetry": False}
    receipt = contextvars.Context().run(_wait_for_repair, invoke, context, connection, request, initial)
    next_read = {"tool": "vrcforge_get_runtime_observation", "arguments": {
        "projectPath": connection["projectPath"], "jobId": request["jobId"], "avatarPath": request["avatarPath"],
    }}
    separate_receipt = _separate_receipt_enabled()
    known_edit = _confirmed_edit(receipt) if separate_receipt else receipt.get("initialEditSucceeded") is True
    timeout_recovery = initial.pop("writeTimeoutRecovery", None)
    timeout_field = {"writeTimeoutRecovery": timeout_recovery} if separate_receipt and timeout_recovery else {}
    if receipt.get("status") in {"completed", "failed", "cancelled"}:
        result = _final_result(receipt, initial, known_edit, separate_receipt=separate_receipt)
        if separate_receipt:
            if known_edit:
                result["editOutcome"] = "confirmed_after_timeout" if timeout_recovery else "confirmed"
                result["editMessage"] = "超时但已确认写入" if timeout_recovery else "编辑模式已确认写入"
            else:
                result["editOutcome"] = "unconfirmed"
            if receipt.get("runtimeFinding") == "overwritten":
                result["playMessage"] = "未改住：播放时被动画写回"
        return {**result, **timeout_field, "observationReadCall": next_read}

    # A missing receipt cannot make a matching value proof that this write ran.
    # Keep the independent current values alongside the original submission.
    try:
        readback = contextvars.Context().run(recover_readback)
    except (RuntimeError, OSError, TimeoutError):
        readback = None
    confirmed_after_timeout = separate_receipt and known_edit
    return {"ok": False, "status": "partial" if confirmed_after_timeout else "unknown",
            "errorCode": "blendshape_repair_timeout_edit_confirmed" if confirmed_after_timeout
            else "blendshape_repair_receipt_timeout",
            "error": "超时但已确认写入。播放验证尚无最终回执。" if confirmed_after_timeout
            else "No terminal repair receipt was observed. The approved write was not sent again.",
            "schema": SCHEMA, "jobId": request["jobId"], "avatarPath": request["avatarPath"],
            "mutationStarted": True if known_edit else None, "committed": True if known_edit else None,
            "commitState": "complete" if known_edit else "unknown", "readbackVerified": False,
            "retryable": False, "safeToRetry": False,
            "initialReceipt": initial, "latestReceipt": receipt, "currentReadback": readback,
            **timeout_field,
            **({"editReceipt": receipt["editReceipt"]} if known_edit and "editReceipt" in receipt else {}),
            **({"editOutcome": "confirmed_after_timeout" if known_edit else "unconfirmed",
                "editMessage": "超时但已确认写入" if known_edit else "超时，写入尚无原回执证据",
                "playMessage": "播放验证尚无最终回执"} if separate_receipt else {}),
            "nextAction": next_read}


def _final_result(receipt, initial, edited, *, separate_receipt):
    stable = (receipt.get("status") == "completed" and receipt.get("runtimeFinding") == "stable"
              and edited and receipt.get("returnedToEdit") is True)
    flags = {"mutationStarted": True, "committed": True, "commitState": "complete"} if edited else {
        key: receipt[key] for key in ("mutationStarted", "committed", "commitState") if key in receipt
    }
    if separate_receipt and not edited:
        if flags.get("committed") is True or flags.get("commitState") == "complete":
            flags.update(committed=None, commitState="unknown")
        if receipt.get("status") == "completed":
            flags["status"] = "unknown"
    return {**receipt, **flags, "ok": stable, "readbackVerified": stable,
            "retryable": False, "safeToRetry": False, "initialReceipt": initial,
            **({"errorCode": "blendshape_repair_overwritten",
                "error": "Animation overwrote the Edit value in Play Mode."}
               if receipt.get("runtimeFinding") == "overwritten" else
               {"error": receipt.get("error") or receipt.get("errorMessage") or "The repair could not be verified."}
               if not stable else {}),
            "readback": {"runtimeFinding": receipt.get("runtimeFinding"), "frames": receipt.get("frames", []),
                         "restarts": receipt.get("restarts", ensure_dict(receipt.get("editReceipt")).get("restarts")),
                         "returnedToEdit": receipt.get("returnedToEdit")}}
