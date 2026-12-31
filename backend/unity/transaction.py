"""One statically scoped Unity edit, with per-operation policy and a single approved dispatch."""
from pathlib import Path

from backend.tools.contracts import AgentGatewayError
from backend.unity import asset_previews, checkpoint_io
from backend.unity.footprint import validate_asset_footprint

from backend.unity.transaction_contract import CORE, OPERATIONS, public_transaction_receipt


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
        # Prefer the structured Core error over its duplicate serialized MCP text.
        error = result.get("structuredContent", result) if isinstance(result, dict) else result
        raise AgentGatewayError(f"Transaction preview failed: {public_transaction_receipt(error)}", status_code=409)
    return result


def public_preview(params):
    return public_transaction_receipt(preview(params))


def prepare(params, _caller_preview):
    card = preview(params)
    return {**params, "_authoring": {"steps": params["steps"], "scope": card["scope"], "preview": False}}, card


def checkpoint(root, params):
    scope = params["_authoring"]["scope"]
    footprint = {"schema": "vrcforge.asset_checkpoint_footprint.v1", "archiveFiles": scope["existing"],
                 "archiveAbsentFiles": scope["absent"], "archiveAbsentDirectories": scope["directories"]}
    validate_asset_footprint(root, {**footprint, "assetFootprint": footprint}, preparing=True)
    if "members" in params["_authoring"]:
        from backend.unity import batch_scope
        return batch_scope.checkpoint(root, scope, footprint)
    if scope.get("saveCallbacksMayAffectOtherAssets"):
        result = checkpoint_io.prepare_unity_checkpoint_sync(root)
        result["archiveScopeReason"] = "full_project_transaction_scene_callbacks"
        return result
    result = checkpoint_io.prepare_unity_checkpoint_sync(root, checkpoint_files=scope["existing"] + scope["absent"])
    if result.get("ok") is True:
        result.update(assetFootprint=footprint, archiveScopeReason="transaction_exact_files")
    return result


def validate_baseline(steps, scope, project):
    """A multi-step write must have a repeatable read-only recovery observation."""
    memory = scope.get("memory")
    files = scope.get("files")
    scene = scope.get("scene")
    existing = set(scope.get("existing", []))
    valid = (scope.get("project") and Path(scope["project"]) == Path(project)
             and isinstance(memory, dict) and isinstance(memory.get("assets"), dict)
             and isinstance(files, dict) and isinstance(scope.get("objects"), dict)
             and isinstance(scope.get("diff"), list) and len(scope["diff"]) == len(steps)
             and bool(existing or scope.get("absent"))
             and existing == {path + suffix for path in files for suffix in ("", ".meta")}
             and all(isinstance(identity, list) and len(identity) == 3 and all(identity)
                     for identity in files.values())  # GUID, asset digest and meta digest.
             and set(memory["assets"]) == set(files) - {scene} and all(memory["assets"].values()))
    if valid and scene in existing:
        witness = memory.get("scene") or {}
        valid = (witness.get("path") == scene and witness.get("handle") is not None
                 and witness.get("handle") == scope.get("sceneHandle")
                 and witness.get("dirty") is False and witness.get("digest"))
    if not valid:
        raise AgentGatewayError("The transaction has no complete project, memory and reference baseline.",
                                status_code=409, mutation_started=False, committed=False, commit_state="not_started")


def _complete(result, steps, scope):
    ids = [step["id"] for step in steps]
    count = result.get("stepsCompleted")
    if (result.get("ok") is not True or result.get("verified") is not True or result.get("pending")
            or type(count) is not int or count != len(ids) or len(set(ids)) != len(ids)
            or result.get("status") not in (None, "done", "completed", "success")
            or result.get("failedStep") or result.get("cancelled") or result.get("rolledBack")
            or result.get("checkpointRecoveryRequired") or result.get("mutationStarted") is False):
        return False
    outputs = result.get("outputs", {})
    if not isinstance(outputs, dict) or any(key.partition(".")[0] not in ids for key in outputs):
        return False
    if not scope:
        return len(steps) == 1
    if result.get("verifiedSteps") != ids or result.get("mutationStarted") is not True:
        return False
    persisted = result.get("persistedFiles")
    if not isinstance(persisted, dict) or set(persisted) != set(scope["existing"] + scope["absent"]):
        return False
    absent = scope["absent"]
    created = result.get("createdAssetPaths")
    if created is not None and (not isinstance(created, list) or sorted(created) != sorted(absent)):
        return False
    if scope.get("scene") in scope["existing"] and result.get("sceneSaved") is not True:
        return False
    return True


def group_result(result, steps, *, scope=None, terminal=True):
    """A completed RPC, successful Undo or matching count alone does not settle a group."""
    if not isinstance(result, dict):
        result = {"error": "No transaction receipt was returned."}
    if terminal and _complete(result, steps, scope):
        return result
    if terminal and result.get("ok") is False and result.get("mutationStarted") is False:
        return result
    pending = dict(result)
    if "rolledBack" in pending:
        pending["coreReportedRolledBack"] = pending.pop("rolledBack")
    status = "rollback_failed" if terminal and result.get("status") == "rollback_failed" else "unknown"
    pending.update(ok=False, status=status, commitState="unknown", commitStateKnown=False,
                   checkpointRecoveryRequired=True, recoveryVerified=False,
                   error=result.get("error") or "The transaction did not confirm all steps and files.")
    if result.get("ok") is True:
        pending.update(verified=False, readbackVerified=False, committed=None)
    return pending
