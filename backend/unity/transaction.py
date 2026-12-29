"""One statically scoped Unity edit, with per-operation policy and a single approved dispatch."""
from backend.tools.contracts import AgentGatewayError
from backend.unity import asset_previews, checkpoint_io
from backend.unity.footprint import validate_asset_footprint

from backend.unity.transaction_contract import CORE, OPERATIONS


def policies(steps):
    if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
        raise AgentGatewayError("Expected 1–32 steps.", status_code=400)
    for step in steps:
        op = step.get("op") if isinstance(step, dict) else None
        if not isinstance(op, str) or op not in OPERATIONS or not isinstance(step.get("args"), dict):
            raise AgentGatewayError("Unsupported transaction step.", status_code=400)
        yield OPERATIONS[op][0], step["args"]


def preview(params):
    list(policies(params.get("steps")))
    result = asset_previews._invoke_authoritative_unity_preview(params, CORE, {"steps": params["steps"], "preview": True})
    if not isinstance(result, dict) or not result.get("ok") or not result.get("scope"):
        raise AgentGatewayError(f"Transaction preview failed: {result}", status_code=409)
    return result


def prepare(params, _caller_preview):
    card = preview(params)
    return {**params, "_authoring": {"steps": params["steps"], "scope": card["scope"], "preview": False}}, card


def checkpoint(root, params):
    scope = params["_authoring"]["scope"]
    footprint = {"schema": "vrcforge.asset_checkpoint_footprint.v1", "archiveFiles": scope["existing"],
                 "archiveAbsentFiles": scope["absent"], "archiveAbsentDirectories": scope["directories"]}
    validate_asset_footprint(root, {**footprint, "assetFootprint": footprint}, preparing=True)
    if scope.get("saveCallbacksMayAffectOtherAssets"):
        result = checkpoint_io.prepare_unity_checkpoint_sync(root)
        result["archiveScopeReason"] = "full_project_transaction_scene_callbacks"
        return result
    result = checkpoint_io.prepare_unity_checkpoint_sync(root, checkpoint_files=scope["existing"] + scope["absent"])
    if result.get("ok") is True:
        result.update(assetFootprint=footprint, archiveScopeReason="transaction_exact_files")
    return result


def group_result(result, steps):
    """Core Undo success is an observation, not a host checkpoint reconciliation."""
    if not isinstance(result, dict):
        result = {"error": "No transaction receipt was returned."}
    if result.get("ok") is True and result.get("verified") is True and result.get("stepsCompleted") == len(steps):
        return result
    if result.get("ok") is False and result.get("mutationStarted") is False:
        return result
    if result.get("status") == "rollback_failed":
        return {**result, "ok": False, "checkpointRecoveryRequired": True}
    pending = dict(result)
    if "rolledBack" in pending:
        pending["coreReportedRolledBack"] = pending.pop("rolledBack")
    pending.update(ok=False, status="unknown", commitState="unknown", commitStateKnown=False,
                   checkpointRecoveryRequired=True, recoveryVerified=False,
                   error=result.get("error") or "The transaction did not confirm all steps.")
    return pending
