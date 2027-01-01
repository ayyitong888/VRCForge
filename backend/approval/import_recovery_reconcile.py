"""Ownership evidence for a submitted import interrupted before host settlement."""
from datetime import datetime
from pathlib import Path

from backend.approval.import_scope import journal_import_call, require_journal_job
from backend.approval.restore_readback import bound_checkpoint
from backend.common.values import ensure_dict
from backend.unity.import_receipts import completed_import, matches_refresh, require_matching_observation


def applying_import(recovery):
    return (recovery.get("status"), recovery.get("resolution")) in {
        ("applying", ""), ("pending", "import_receipt_pending"),
    }


def awaiting_refresh(recovery):
    failure = ensure_dict(recovery.get("writeFailure"))
    return (bool(recovery.get("importOperation"))
            and failure.get("failureLayer") == "unity_asset_database_refresh"
            and failure.get("committed") is True and recovery.get("status") == "partial")


def submitted_import(recovery):
    return bool(recovery.get("importOperation")) and (
        applying_import(recovery) or awaiting_refresh(recovery) or recovery.get("resolution") == "write_pending")


def completed_before_refresh(journal):
    """Use only the terminal import already witnessed before this refresh was submitted."""
    result = journal["handlerResult"]
    terminal = journal["jobTerminal"]
    refresh = result["assetDatabaseRefresh"]
    imported, = result["unityImports"]
    _require(result.get("failureLayer") == "unity_asset_database_refresh" and result.get("committed") is True
             and result.get("completedImportJobIds") == [terminal["jobId"]]
             and imported.get("unityImport") == terminal and completed_import(terminal)
             and journal.get("refreshRequested") and journal.get("refreshJobId")
             and matches_refresh(refresh, journal["refreshJobId"], journal["projectRoot"]),
             "The submitted refresh and its completed import disagree.")
    return terminal


def require_failed_import(journal, job_id, partial_readback, readback_job):
    initial, result = journal["jobReceipt"], journal["handlerResult"]
    _require(result.get("jobId") == job_id and result.get("ok") is False
             and result.get("failureLayer") == "unity_core_job_polling" and not result.get("unityImports"),
             "Journal does not witness this interrupted single import.")
    if partial_readback:
        state = result.get("unityJobState") or {}
        _require(readback_job(result) == job_id and initial.get("startedForThisJob") is True
                 and state.get("jobId") == job_id and state.get("startedForThisJob") is True,
                 "The recovered receipt does not match the journaled import.")


def _require(condition, reason):
    if not condition:
        raise ValueError(reason)


def _time(value):
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def submitted_call(recovery, journal, evidence, validate_receipt):
    """Bind the initial receipt even when the host died before validating it."""
    call = journal_import_call(journal)
    initial = journal["jobReceipt"]
    job = validate_receipt(initial, call, {"path": call["unityPackagePath"]}, call["expectedAssetPaths"])
    require_journal_job(journal, call, job)
    _require(recovery.get("approvalId") and recovery["approvalId"] == recovery.get("operationId")
             and journal["executionLane"] in {"approved_write", "external_mcp_write"}
             and not any(recovery.get(key) for key in (
                 "restoreAttemptCount", "restoreSafetyCheckpointId", "restoreSafetyCheckpointIds",
                 "diskRestored", "unityReloadPending", "restorePublication")),
             "Import owner is missing or recovery has entered restoration.")
    for item in (recovery, ensure_dict(recovery.get("readbackHint")), ensure_dict(recovery.get("resultSummary")),
                 ensure_dict(recovery.get("writeFailure"))):
        for key in ("jobId", "job_id"):
            if key in item:
                _require(item[key] == job, "Recovery recorded conflicting import jobs.")
    item, = evidence["queue"]
    _require(type(evidence.get("targetIndex")) is int and evidence["targetIndex"] == 0
             and item.get("role") == "target" and type(item.get("order", 1)) is int and item.get("order", 1) == 1
             and Path(evidence["projectIdentity"]["projectPath"]) == Path(call["projectPath"])
             and item.get("expectedAssetPaths", call["expectedAssetPaths"]) == call["expectedAssetPaths"],
             "The sealed queue does not identify this single package.")
    hint = ensure_dict(recovery.get("readbackHint"))
    source = ensure_dict(ensure_dict(evidence.get("plan")).get("source"))
    if hint.get("packagePath") and source.get("path"):
        _require(Path(hint["packagePath"]) == Path(source["path"]), "The original package selection drifted.")
    return call


def _match_source(source, receipt):
    for observed in (receipt, ensure_dict(receipt.get("unityJobState"))):
        for key, expected in source.items():
            if key in observed:
                _require(type(observed[key]) is type(expected) and observed[key] == expected,
                         "Receipt package source differs from approval.")


def approved_source(journal, evidence, call, digest):
    """An omitted field on submit cannot erase a sealed fact from subsequent observations."""
    item, = evidence["queue"]
    source = item.get("packageSource") or item["identity"]
    if item.get("materializationIndex") is not None:
        source = evidence["materializations"][0]["selected"][0]
    expected = {"expectedSha256": digest}
    if "expectedSize" in call or "size" in source:
        expected["expectedSize"] = call.get("expectedSize", source.get("size"))
    for key in ("jobReceipt", "jobTerminal", "handlerResult"):
        if key in journal:
            _match_source(expected, journal[key])
    return expected


def _interrupted_owner(recovery, journal, entries):
    """The start event predates dispatch on both lanes. Never create a missing end event."""
    starts = [e["recovery"] for e in entries if e.get("event") == "apply_recovery_started"
              and ensure_dict(e.get("recovery")).get("approvalId") == recovery["approvalId"]]
    _require(len(starts) == 1 and starts[0].get("status") == "applying"
             and all(starts[0].get(k) == recovery.get(k) for k in (
                 "id", "operationId", "executionId", "projectRoot", "targetTool", "checkpointId", "readbackHint"))
             and bound_checkpoint(recovery, ensure_dict(recovery.get("checkpoint"))),
             "Missing or ambiguous import dispatch owner.")
    initial = journal["jobReceipt"]
    _require(initial.get("ok") is True and initial.get("startedForThisJob") is True
             and _time(initial["createdUtc"]) >= _time(starts[0]["createdAt"]),
             "Receipt does not establish the original submitted job.")
    if "jobTerminal" in journal:
        terminal = journal["jobTerminal"]
        _require(completed_import(terminal) and terminal.get("createdUtc")
                 and _time(terminal["completedUtc"]) >= _time(initial["createdUtc"]),
                 "Conflicting terminal import receipt.")


def interrupted_authority(recovery, journal, entries):
    """Return authorization time and the actual host state, or defer to normal approval verification."""
    owner = recovery["approvalId"]
    external = journal["executionLane"] == "external_mcp_write"
    applying = applying_import(recovery)
    records = [e for e in entries if e.get("operationId") == owner
               and e.get("event") in {"external_mcp_write_failed", "external_mcp_write_completed"}]
    approvals = [e for e in entries if ensure_dict(e.get("approval")).get("id") == owner]
    if external and not applying and records:
        _require(len(records) == 1 and records[0]["event"] == "external_mcp_write_failed"
                 and records[0].get("targetTool") == recovery["targetTool"]
                 and Path(records[0]["projectRoot"]) == Path(recovery["projectRoot"])
                 and records[0].get("dispatchStarted") is not False and not approvals,
                 "External import failure is ambiguous or belongs to another operation.")
        return journal["authorizedAt"], "failed"
    _require(not records, "Import already has a conflicting terminal audit.")
    _interrupted_owner(recovery, journal, entries)
    if applying:
        _require(not recovery.get("writeFailure") and "handlerResult" not in journal
                 and "handlerFinishedAt" not in journal, "Conflicting handler outcome for interrupted import.")
    else:
        failure = ensure_dict(recovery.get("writeFailure"))
        result = journal["handlerResult"]
        summary = ensure_dict(recovery.get("resultSummary"))
        _require(recovery.get("status") == "pending" and recovery.get("resolution") == "write_pending"
                 and recovery.get("jobId") == journal["jobReceipt"]["jobId"]
                 and failure.get("schema") == "vrcforge.write_failure.v1"
                 and failure.get("failureLayer") == result.get("failureLayer") == "unity_core_job_polling"
                 and failure.get("mutationStarted") is result.get("mutationStarted") is True
                 and failure.get("checkpointRecoveryRequired") is result.get("checkpointRecoveryRequired") is True
                 and failure.get("committed") is result.get("committed") and failure.get("safeToRetry") is False
                 and result.get("requestMayHaveCommitted") is True and result.get("safeToRetry") is False
                 and result.get("ok") is False and result.get("commitState") == "unknown" and not result.get("unityImports")
                 and ensure_dict(result.get("unityJobState")).get("jobId") == recovery["jobId"]
                 and all(summary.get(k) == result[k] for k in ("jobId", "ok", "status", "failureLayer", "commitState"))
                 and _time(journal["handlerFinishedAt"]) >= _time(journal["jobReceipt"]["createdUtc"]),
                 "Missing or conflicting external polling failure.")
    if external:
        _require(not approvals and not journal.get("taskContext"), "Ambiguous import execution lane.")
        authorized = journal["authorizedAt"]
    else:
        approved = [e["approval"] for e in approvals if e["event"] == "approval_approved"]
        started = [e["approval"] for e in approvals if e["event"] == "approval_applying"]
        _require(len(approved) == len(started) == 1
                 and approved[0]["status"] == "approved" and started[0]["status"] == "applying"
                 and started[0]["executionId"] == recovery["executionId"]
                 and all(e["event"] in {"approval_requested", "approval_approved", "approval_applying"} for e in approvals),
                 "Approval is missing, ambiguous or has already settled.")
        authorized = approved[0]["approvedAt"]
        for approval in (approved[0], started[0]):
            context = ensure_dict(approval.get("taskContext"))
            _require(approval["approvedAt"] == authorized and approval["targetTool"] == recovery["targetTool"]
                     and Path(approval["projectRoot"]) == Path(recovery["projectRoot"])
                     and approval["approvedUnityExecutionPlan"] == journal["approvedUnityExecutionPlan"]
                     and {k: context[k] for k in ("sessionId", "turnId", "actionId", "tool") if k in context}
                     == journal["taskContext"], "Interrupted import differs from the approved action.")
    _require(_time(authorized) <= _time(journal["jobReceipt"]["createdUtc"]), "Job predates authorization.")
    return authorized, "applying" if applying else "pending"


def match_readback(journal, status, source):
    require_matching_observation(journal["jobReceipt"], status)
    if "unityJobState" in status:
        require_matching_observation(journal["jobReceipt"], status["unityJobState"])
    _match_source(source, status)
    terminal = journal.get("jobTerminal")
    if terminal and completed_import(status) and completed_import(terminal):
        _require(_time(terminal["completedUtc"]) == _time(status["completedUtc"])
                 and terminal["expectedAssets"] == status["expectedAssets"],
                 "Persisted and observed import completions disagree.")


def refresh_progress(journal, observation=None):
    """Follow only the refresh submitted by this import. Recovery never dispatches a write."""
    if not journal or not journal.get("refreshRequested"):
        return {"workflowComplete": False, "remainingPostImportSteps": [
            "asset_database_refresh", "temporary_materialization_cleanup_if_present"]}
    from backend.unity import import_jobs

    project = journal["projectRoot"]
    refresh = observation or journal.get("refreshTerminal")
    job = journal.get("refreshJobId") or (refresh or {}).get("job_id")
    _require(job, "Refresh delivery is unknown. Do not submit another refresh.")
    if refresh is None:
        refresh = import_jobs.get_refresh_asset_database_status_sync({"projectPath": project, "jobId": job})
    _require(matches_refresh(refresh, job, project), "Refresh belongs to a different job or project.")
    complete = (refresh.get("status") == "done" and refresh.get("ok") is True
                and refresh.get("completionKnown") is True and refresh.get("readbackState") == "complete")
    return {"refreshJobId": job, "assetDatabaseRefresh": refresh, "workflowComplete": complete,
            "remainingPostImportSteps": ["temporary_materialization_cleanup_if_present"]
            if journal.get("materializations") else []}


def import_outcome(proof):
    if proof.get("workflowComplete"):
        return {"status": "done", "resolution": "verified_import", "readback": proof,
                "what": "Verified the original package import and its refresh.",
                "why": "The original refresh completed and the imported assets were verified on disk and in Unity.",
                "next": "No additional import or refresh is required."}
    refresh = proof.get("assetDatabaseRefresh")
    if refresh and refresh.get("completionKnown") is not True:
        return {"status": "pending", "jobId": proof["jobId"], "readback": proof,
                "reason": "Awaiting the original refresh result."}
    return {"status": "partial", "resolution": "verified_partial_import", "readback": proof,
            "what": "Verified partial UnityPackage import after Unity reconnected.",
            "why": "The package commit is verified on disk and in Unity. Post-import steps are incomplete.",
            "next": "Inspect the original refresh failure." if refresh else
                    "Run refresh or continue remaining workflow steps if needed."}
