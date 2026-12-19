"""Project completed Unity package jobs and refreshes onto existing task actions."""

from collections.abc import Mapping
from os.path import normcase, normpath


IMPORT = "vrcforge_import_outfit_package"
STATUS = "vrcforge_get_unitypackage_import_status"
REFRESH = "vrcforge_refresh_asset_database"


def _project(path):
    return normcase(normpath(path)) if isinstance(path, str) and path else ""


def completed_import_read(arguments, views):
    """Read the Core terminal receipt once. Content verification belongs to recovery."""
    if not isinstance(arguments, Mapping) or not arguments.get("jobId"):
        return
    project = _project(arguments.get("projectPath"))
    for job in views:
        if not project or _project(job.get("projectPath")) != project or job.get("jobId") != arguments["jobId"]:
            continue
        paths, assets = job.get("expectedAssetPaths"), job.get("expectedAssets")
        if (job.get("ok") is True and job.get("status") == "completed" and job.get("pending") is False
                and job.get("committed") is True and job.get("commitState") == "complete"
                and job.get("checkpointRecoveryRequired") is False
                and isinstance(paths, list) and paths and isinstance(assets, list) and len(paths) == len(assets)):
            return job


def _partial_import(result, project):
    # A callback with failed readback is eligible only for a subsequent
    # verified recovery. Never infer completion from a package filename.
    if (result.get("kind") != "unitypackage_import" or result.get("temporaryCleanupError")
            or result.get("temporaryCleanupRequired") or result.get("mutationStarted") is not True):
        return
    if result.get("failureLayer") == "unity_core_job_polling":
        state = result.get("unityJobState") or {}
        if (isinstance(state, Mapping) and result.get("error") == "unitypackage_completed_readback_failed"
                and state.get("importCompletedObserved") is True and result.get("jobId")
                and state.get("jobId") == result["jobId"]):
            evidence = state.get("facts") or {}
            paths = [item["facts"]["assetPath"] for item in evidence.get("exceptionItems") or ()
                     if isinstance(item, Mapping) and isinstance(item.get("facts"), Mapping)
                     and item["facts"].get("assetPath")] if isinstance(evidence, Mapping) else []
            return {"jobId": result["jobId"], "projectPath": project,
                    "expectedAssetCount": state.get("expectedAssetCount"),
                    "failedPaths": paths or [state.get("readbackFailurePath")]}
        return
    # Only the workflow owner knows whether the approved queue has been
    # exhausted, and whether refresh was rejected before dispatch.
    tail = result.get("remainingRefresh")
    jobs = result.get("completedImportJobIds")
    if (result.get("failureLayer") == "unity_asset_database_refresh" and isinstance(tail, Mapping)
            and _project(tail.get("projectPath")) == project
            and result.get("commitState") == "partial" and result.get("committed") is True
            and isinstance(jobs, list) and jobs and len(jobs) == tail.get("importCount")
            and tail.get("materializationCount") == 0):
        return {"completedImportJobIds": jobs, "projectPath": project}


def pending_readback(action, project):
    facts = action["outcome"].get("importProgress") or {}
    if (action["kind"] == "write" and action["tool"] == IMPORT and action["status"] == "partial"
            and facts.get("jobId") and facts.get("projectPath") == _project(project)
            and facts.get("refreshActionId") and not facts.get("readbackActionId")
            and facts.get("queriedRefresh") != facts["refreshActionId"]):
        return {"action": "call_tool", "tool": STATUS,
                "arguments": {"jobId": facts["jobId"], "projectPath": project}}


def note_query(actions, arguments):
    if not isinstance(arguments, Mapping):
        return
    for prior in actions:
        route = pending_readback(prior, arguments.get("projectPath"))
        if route and route["arguments"]["jobId"] == arguments.get("jobId"):
            facts = prior["outcome"]["importProgress"]
            facts["queriedRefresh"] = facts["refreshActionId"]


def poll_plan(plan, target, snapshot):
    return {**plan, "continueLoop": False, "nextStep": "paused", "reason": "tool_poll_required",
            "businessStatus": {"code": "tool_poll_required", "message": "正在复核原导入作业的资源读回。"},
            "completionGate": {"status": "pending", "reason": "tool_poll_required", "pollTarget": target},
            "task": snapshot}


def _verified_recovery(job, action):
    # This recovery schema is issued only for a single approved import
    # with a refresh tail, after verifying complete persisted content.
    outcome = action["outcome"]
    if not outcome.get("checkpointId") and not job.get("reconciledRecoveries"):
        # Without a checkpoint journal only the original Core job can attest to the retried read.
        facts = outcome["importProgress"]
        paths = job["expectedAssetPaths"]
        return (bool(outcome.get("executionId")) and job.get("completionSource") == "retried_completed_import_readback"
                and len(paths) == facts.get("expectedAssetCount")
                and all(path and path in paths for path in facts.get("failedPaths") or [None])
                and all(isinstance(row, Mapping) and row.get("assetPath") == path
                        and row.get("guid") and row.get("assetType")
                        for row, path in zip(job["expectedAssets"], paths)))
    for recovery in job.get("reconciledRecoveries") or ():
        if not isinstance(recovery, Mapping):
            continue
        proof = recovery.get("resultSummary") or {}
        cleanup = recovery.get("sourceCleanup") or {}
        if (isinstance(proof, Mapping) and isinstance(cleanup, Mapping)
                and recovery.get("resolution") == "verified_partial_import" and recovery.get("resolvedAt")
                and recovery.get("blockingWrites") is False
                and _project(recovery.get("projectRoot")) == _project(job["projectPath"])
                and outcome.get("executionId") and recovery.get("executionId") == outcome["executionId"]
                and recovery.get("checkpointId") == outcome.get("checkpointId")
                and recovery.get("jobId") == job["jobId"] == proof.get("jobId")
                and proof.get("actionId") == action["actionId"]
                and proof.get("schema") == "vrcforge.verified_partial_import.v1" and proof.get("verified") is True
                and proof.get("assetCount") == len(job["expectedAssets"])
                and cleanup.get("required") is False and not cleanup.get("errors")):
            return True
    return False


def _refresh_completed(views, tool, project):
    for view in views:
        refresh = view.get("assetDatabaseRefresh") if tool == IMPORT else view
        if (isinstance(refresh, Mapping) and refresh.get("tool") == "vrc_refresh_asset_database"
                and refresh.get("ok") is True and refresh.get("status") == "done"
                and refresh.get("completionKnown") is True and refresh.get("readbackState") == "complete"
                and _project(refresh.get("projectPath")) == project):
            return True
    return False


def observe_import(actions, current, views, job=None):
    """Only retire a local blocker. The partial write and its checkpoint stay intact."""
    tool, outcome = current["tool"], current["outcome"]
    project = _project(current.get("target", {}).get("projectPath"))
    if not project:
        return
    if current["kind"] == "write" and tool == IMPORT and current["status"] == "partial":
        outcome.pop("importProgress", None)
        for view in views:
            if facts := _partial_import(view, project):
                outcome["importProgress"] = facts
                break
        return
    if current["status"] != "completed":
        return
    if current["kind"] == "write" and tool in {REFRESH, IMPORT}:
        if outcome.get("status") != "done" or not _refresh_completed(views, tool, project):
            return
    elif not (current["kind"] == "skill" and tool == STATUS and outcome.get("status") == "ok"
              and job and job["jobId"] == outcome.get("jobId")):
        return
    for prior in actions:
        if prior["tool"] != IMPORT or prior["status"] != "partial" or prior["kind"] != "write":
            continue
        facts = prior["outcome"].get("importProgress")
        if not isinstance(facts, dict) or facts.get("projectPath") != project:
            continue
        if job is None:
            facts["refreshActionId"] = current["actionId"]
        elif job["jobId"] == facts.get("jobId") and _verified_recovery(job, prior):
            facts["readbackActionId"] = current["actionId"]
        if facts.get("refreshActionId") and (facts.get("completedImportJobIds") or facts.get("readbackActionId")):
            prior.update(status="superseded", supersededBy=current["actionId"])


def corrected_import_read(prior, job):
    """A query reports the job's mutation flags. It does not own that write."""
    return (job and not prior.get("writeTransaction") and not prior.get("completionReadActionId")
            and prior["outcome"].get("status") == "failed" and prior["outcome"].get("jobId") == job["jobId"]
            and _project(prior.get("target", {}).get("projectPath")) == _project(job["projectPath"]))
