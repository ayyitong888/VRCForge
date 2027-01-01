"""Bind observations to the submitted package, including after an Editor reload."""

from datetime import datetime
from pathlib import Path

from backend.common.values import ensure_dict


def matches_refresh(refresh, job, project):
    # Only dispatch carries the project at the top level. Core's poll
    # payload retains it in the before and after snapshots.
    roots = [refresh.get("projectPath"), ensure_dict(refresh.get("before")).get("project_path"),
             ensure_dict(refresh.get("after")).get("project_path")]
    return (refresh.get("job_id") == job and refresh.get("tool") == "vrc_refresh_asset_database"
            and any(roots) and all(Path(root) == Path(project) for root in roots if root))


def require_matching_observation(initial: dict, observed: dict) -> None:
    """Partial polling errors may omit the inventory, but cannot contradict it."""
    if not isinstance(initial, dict) or not isinstance(observed, dict):
        raise ValueError("The package observation is not a job receipt.")
    if not initial.get("jobId") or observed.get("jobId") != initial["jobId"]:
        raise ValueError("Unity Core import job identity drifted while polling.")
    for key in ("projectPath", "unityPackagePath"):
        if key in observed and str(observed[key]).replace("\\", "/") != str(initial.get(key)).replace("\\", "/"):
            raise ValueError(f"Import {key} differs from the submitted job.")
    if "createdUtc" in observed and "createdUtc" in initial:
        if datetime.fromisoformat(str(observed["createdUtc"])) != datetime.fromisoformat(str(initial["createdUtc"])):
            raise ValueError("Import creation time differs from the submitted job.")
    paths = initial.get("expectedAssetPaths") or []
    if not isinstance(paths, list):
        raise ValueError("The submitted package inventory is invalid.")
    if ("expectedAssetPaths" in observed and observed["expectedAssetPaths"] != paths
            or "expectedAssetCount" in observed and observed["expectedAssetCount"] != len(paths)
            or observed.get("readbackFailurePath") and observed["readbackFailurePath"] not in paths):
        raise ValueError("Import observation differs from the approved asset inventory.")


def matched_completion(job: dict) -> bool:
    return (job.get("importCompletedObserved") is True
            and job.get("importCompletionEvidence") == "matched_import_package_completed_event")


def completed_import(job: dict) -> bool:
    return (job.get("ok") is True and job.get("pending") is False and job.get("status") == "completed"
            and job.get("committed") is True and job.get("commitState") == "complete"
            and job.get("checkpointRecoveryRequired") is False and matched_completion(job)
            and not job.get("error") and not job.get("errorCode"))
