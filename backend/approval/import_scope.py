"""Package approval boundaries shared by planning, dispatch and recovery."""

from collections.abc import Iterable
from pathlib import Path


def require_single_package(calls: Iterable[tuple[str, object]]) -> None:
    if sum(name == "vrc_import_unitypackage" for name, _ in calls) > 1:
        raise ValueError(
            "Multi-package import is unsupported: a shared pre-write baseline and verified "
            "whole-group recovery are not available. No package can be dispatched in this group."
        )


def journal_import_call(journal: dict) -> dict:
    """Resolve the one approved import without selecting a prefix of a larger operation."""
    from approved_unity_execution import build_approved_unity_execution_plan, validate_approved_unity_execution_plan
    from prepared_unity_execution import PREPARED_UNITY_EXECUTION_ARGUMENT_KEY, build_prepared_execution_plan

    calls = validate_approved_unity_execution_plan(journal["approvedUnityExecutionPlan"])
    if [call.tool_name for call in calls] != ["vrc_import_unitypackage", "vrc_refresh_asset_database"]:
        raise ValueError("Recovery requires exactly one package and its refresh.")
    sealed = build_prepared_execution_plan({PREPARED_UNITY_EXECUTION_ARGUMENT_KEY: journal["preparedSeal"]})
    if build_approved_unity_execution_plan(sealed) != build_approved_unity_execution_plan(calls):
        raise ValueError("Persisted import plan drifted.")
    call, refresh = calls
    if not Path(call.arguments["projectPath"]) == Path(refresh.arguments["projectPath"]) == Path(journal["projectRoot"]):
        raise ValueError("The sealed import belongs to another project.")
    return call.arguments


def require_journal_job(journal: dict, call: dict, job_id: str) -> None:
    """A handler response alone cannot transfer an initial receipt to a different job."""
    from backend.unity.import_receipts import require_matching_observation

    initial = journal.get("jobReceipt") or {}
    index = journal.get("activeImportIndex")
    if (type(index) is not int or index != 0 or journal.get("importDispatched") is not True
            or not job_id or initial.get("jobId") != job_id):
        raise ValueError("Journal does not witness the submitted import job.")
    require_matching_observation(initial, {**call, "jobId": job_id})
    result = journal.get("handlerResult") or {}
    if "jobId" in result:
        require_matching_observation(initial, result)
    if "unityJobState" in result:
        require_matching_observation(initial, result["unityJobState"])
    if "jobTerminal" in journal:
        require_matching_observation(initial, journal["jobTerminal"])
