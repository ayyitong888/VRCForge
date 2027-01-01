"""Project per-request evidence from the original transaction and recovery journal."""


def member_outcome(result):
    """Keep the Core's facts even if the independent member verification later fails."""
    facts = {key: result[key] for key in ("mutationStarted", "changed", "persistedReadback",
                                         "inMemoryReadback", "readback", "error", "safeToRetry",
                                         "checkpointRecoveryRequired", "sceneMutationJournalId",
                                         "sceneMutationJournalIds", "coreInstanceId", "sessionToken",
                                         "scenePath", "sceneGuid") if key in result}
    if result.get("ok") is False and result.get("mutationStarted") is False:
        facts.setdefault("changed", False)
    return facts


def _row(key, status, dispatched, started, changed, persistence, committed, restored, **details):
    affected = started is not False or changed is True
    return {
        "id": key, "status": status, "dispatched": dispatched, "mutationStarted": started,
        "changed": changed, "readbackVerified": status == "verified", "persistenceState": persistence,
        "recoveryRequired": affected and not committed and not restored,
        "recoveryVerified": affected and restored, "safeToRetry": False if affected else None, **details,
    }


def _supervised(operation, committed, restored):
    receipts = {row["id"]: row for row in operation["receipts"]}
    saved = any(row["readback"].get("sceneSaved") is True for row in receipts.values())
    current = operation.get("current") or {}
    failure = operation.get("failure") or {}
    for step in operation["steps"]:
        key = step["id"]
        if key in receipts:
            row = receipts[key]
            memory = row["persistence"] == "memory" and not saved
            # A member readback is not a persisted commit if the final ownership check failed.
            disk_failed = bool(failure and failure.get("failedStep") is None and not memory and row["changed"])
            state = "unknown" if disk_failed else "in_memory" if memory else "persisted"
            started = row.get("mutationStarted", row["changed"])
            yield _row(key, "unknown" if disk_failed else "verified", True, started, row["changed"],
                       state, committed, restored, executionId=row["executionId"],
                       readback=row["readback"], outputs=row["outputs"])
        elif key == current.get("id"):
            returned = current.get("returned") is True
            started = False if current.get("notExecuted") else current.get("mutationStarted")
            changed = current.get("changed", False if started is False else None)
            state = ("not_started" if started is False else "persisted" if current.get("persistedReadback")
                     else "in_memory" if current.get("inMemoryReadback") else "unknown")
            details = {"executionId": current["executionId"]}
            if current.get("readback"):
                details["readback"] = current["readback"]
            if current.get("checkpointRecoveryRequired"):
                details["recoveryRequired"] = not restored
            error = current.get("error") or failure.get("error")
            if error:
                details["error"] = error
            if started is False and "safeToRetry" in current:
                details["safeToRetry"] = current["safeToRetry"]
            status = "failed" if returned and not current.get("unverifiedSuccess") else "unknown"
            yield _row(key, "not_executed" if current.get("dispatched") is False else status,
                       True if returned else current.get("dispatched"), started, changed, state,
                       committed, restored, **details)
        else:
            yield _row(key, "not_executed", False, False, False, "not_started", committed, restored)


def step_results(operation, *, committed=False, restored=False):
    if operation.get("kind") == "supervised":
        return list(_supervised(operation, committed, restored))
    owners = operation.get("sourceStepIds") or {}
    failure = operation.get("failure") or {}
    failed = failure.get("failedStep")
    verified = committed or operation.get("verified") is True
    started = failure.get("startedStepIds")
    completed = failure.get("completedStepIds", ())
    members = {}
    for step in operation.get("steps", ()):
        child = step["id"]
        members.setdefault(owners.get(child, child), []).append(child)
    rows = []
    for key, actions in members.items():
        entered = [child for child in actions if child in (started or ())]
        details = {"executionId": operation.get("executionId")}
        if started is not None:
            details.update(startedStepIds=entered, completedStepIds=[child for child in actions if child in completed])
        if not verified and (failure.get("mutationStarted") is False or started is not None and not entered):
            rows.append(_row(key, "not_executed", False, False, False, "not_started", committed, restored, **details))
            continue
        # A legacy failure position can come from planning, apply or verification.
        # A restored snapshot does not prove that every member ran.
        known = verified or bool(entered)
        status = "verified" if verified else "failed" if failed in actions else "unknown"
        row = _row(key, status, True if known else None, True if known else None, None,
                   "persisted" if verified else "unknown", committed, restored, **details)
        if not known:
            row["recoveryVerified"] = False
        rows.append(row)
    return rows
