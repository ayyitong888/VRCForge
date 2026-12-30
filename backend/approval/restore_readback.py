"""Negative terminal evidence for interrupted project writes."""
from __future__ import annotations

from pathlib import Path

from backend.approval import restore_authorization
from backend.common.values import ensure_dict
from backend.unity.transaction_contract import NAME as TRANSACTION


def transaction_conflict(checkpoint, conflicts):
    skipped = checkpoint.get("afterStateSkippedFiles", [])
    if checkpoint.get("targetTool") == TRANSACTION and (conflicts or skipped):
        return {"ok": False, "checkpoint": checkpoint, "status": "not_executed",
                "errorCode": "checkpoint_transaction_conflict", "conflicts": conflicts,
                "afterStateSkippedFiles": skipped, "mutationStarted": False, "committed": False,
                "error": "The transaction cannot be restored as a whole. Conflicting or unreadable files remain."}
    return None


def bound_checkpoint(entry, checkpoint):
    return (checkpoint.get("strategy") == "archive" and entry.get("projectRoot")
            and Path(checkpoint.get("projectRoot") or "") == Path(entry["projectRoot"])
            and entry.get("checkpointId") and checkpoint.get("id") == entry["checkpointId"]
            and entry.get("approvalId") and checkpoint.get("approvalId") == entry["approvalId"]
            and entry.get("executionId") and checkpoint.get("executionId") == entry["executionId"])


def approved_restore(entry, checkpoint):
    approval = restore_authorization.current()
    return (bound_checkpoint(entry, checkpoint)
            and approval.get("id") != entry["approvalId"] and approval.get("executionId") != entry["executionId"]
            and restore_authorization.approved(checkpoint, approval.get("arguments") or {}))


def unfinished_transaction(owner, checkpoint):
    root = checkpoint.get("projectRoot")
    if not root or checkpoint.get("strategy") in {"project_chat_archive", "local_state_archive"}:
        return None
    for item in owner._project_visible_apply_recoveries(owner._active_apply_recoveries(), root):
        if item.get("targetTool") != TRANSACTION:
            continue
        operation = ensure_dict(item.get("transactionOperation"))
        if operation.get("terminal") is not True:
            return {"ok": False, "status": "not_executed", "errorCode": "checkpoint_transaction_unsettled",
                    "error": "An earlier transaction may still write to this project. Recheck the original execution.",
                    "checkpointId": checkpoint["id"], "recoveryId": item["id"],
                    "transactionReadback": ensure_dict(item.get("resultSummary")).get("transactionReadback"),
                    "mutationStarted": False, "committed": False}
        if not operation.get("executionId"):
            approval = restore_authorization.current()
            reviewed = (checkpoint.get("restoreMode") == "history" and checkpoint["id"] != item.get("checkpointId")
                        and restore_authorization.reviewed_history(approval, approval.get("arguments") or {})
                        and restore_authorization.approved(checkpoint, approval["arguments"]))
            if not operation.get("missingCoreExecutionId") or not (reviewed or approved_restore(item, checkpoint)):
                return {"ok": False, "status": "not_executed", "errorCode": "checkpoint_recovery_mismatch",
                        "error": "An interrupted transaction requires an independently approved checkpoint restore.",
                        "checkpointId": checkpoint["id"], "recoveryId": item["id"],
                        "mutationStarted": False, "committed": False}
    return None


def import_not_started(recovery, status, job_id, audit_path):
    from backend.approval.import_scope import journal_import_call, require_journal_job
    from backend.unity.import_receipts import require_matching_observation
    from unity_import_recovery import load_import_operation_journal

    try:
        journal = load_import_operation_journal(recovery, audit_path)
        if not journal:
            raise ValueError("Missing import operation journal.")
        require_journal_job(journal, journal_import_call(journal), job_id)
        require_matching_observation(journal["jobReceipt"], status)
        for observation in (status, journal["jobReceipt"], journal.get("jobTerminal") or {},
                            journal.get("handlerResult") or {}):
            if (observation.get("mutationStarted") is True or observation.get("committed") is True
                    or observation.get("importCompletedObserved") or observation.get("unityImports")
                    or observation.get("status") in {"completed", "done"}
                    or observation.get("commitState") in {"complete", "committed", "partial"}):
                raise ValueError("The journal or job reports possible import effects.")
    except (OSError, ValueError, TypeError, KeyError, RuntimeError, AttributeError) as exc:
        return {"status": "unknown", "needsUserAttention": True, "readback": status,
                "reason": f"Cannot establish non-execution of the approved import: {exc}"}
    return {"status": "not_executed", "readback": status}
