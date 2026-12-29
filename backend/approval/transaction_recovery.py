"""Observe one sealed Core execution. No replay, file publication or restore authority."""
import base64
import math
import struct
from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from functools import partial
from pathlib import Path

from backend.approval.checkpoints import capture_created_asset_post_state
from backend.approval.operation_undo import capture_operation
from backend.approval.snapshot_store import SnapshotArchive
from backend.approval.write_preparation import _write_rejection
from backend.common.values import McpResult, extract_tool_result_payload
from backend.diagnostics.dispatch_timing import included_cost
from backend.unity import transaction
from backend.unity.batch_writes import write_owners
from backend.unity.transaction_contract import CORE, NAME
from unity_mcp_core_client import UnityMcpCoreClient


_restore = ContextVar("transaction_restore_approval", default=None)


@contextmanager
def restore_approval(approval):
    """Carry the actual applying approval, never a caller-supplied restore flag."""
    token = _restore.set(approval)
    try:
        yield
    finally:
        _restore.reset(token)


def _same_reloaded_transforms(before, after):
    """Compare ordered Transform rows only after the remaining persistent scene digest matched."""
    record = struct.Struct("<Bffff")
    streams = []
    for value in (before, after):
        if not isinstance(value, str):
            return False
        try:
            raw = base64.b64decode(value, validate=True)
        except ValueError:
            return False
        if len(raw) % record.size or base64.b64encode(raw).decode("ascii") != value:
            return False
        streams.append(raw)
    if len(streams[0]) != len(streams[1]):
        return False
    for old, new in zip(record.iter_unpack(streams[0]), record.iter_unpack(streams[1])):
        if old[0] > 1 or new[0] > 1:
            return False
        for a, b in zip(old[1:], new[1:]):
            if not math.isfinite(a) or not math.isfinite(b) or abs(a - b) > 2**-22:
                return False
        # Unity can dirty the very Transform whose local quaternion it renormalized.
        if old[0] != new[0] and old[1:] == new[1:]:
            return False
    return True


def _approved_reopen(recovery, payload, current):
    approval = _restore.get() or {}
    args = approval.get("arguments") or {}
    checkpoint = payload.get("checkpoint") or {}
    cid = recovery["checkpointId"]
    scope = recovery["transactionOperation"]["scope"]
    if not (approval.get("targetTool") == "vrcforge_restore_checkpoint"
            and approval.get("status") == "applying" and approval.get("approvedAt") and approval.get("executionId")
            and approval.get("requiresExplicitApproval") is True and approval.get("id") != recovery["approvalId"]
            and not args.get("_vrcforge_incident_restore_auto") and not args.get("_vrcforge_owned_rollback")
            and args.get("checkpointId", args.get("checkpoint_id")) == cid == payload.get("checkpointId")
            and checkpoint.get("id") == cid and checkpoint.get("approvalId") == recovery["approvalId"]
            and checkpoint.get("executionId") == recovery["executionId"] and payload.get("ok") is True
            and Path(approval.get("projectRoot") or "") == Path(scope["project"])):
        return None
    scene = scope.get("scene")
    if not scene:
        return None
    exact_assets = scene not in scope["files"]
    for key, phase, loaded in (("unityRestorePrepare", "prepare_restore", False), ("unityReload", "reload", True)):
        stage = payload.get(key) or {}
        if not (stage.get("ok") is True and stage.get("phase") == phase
                and Path(stage.get("projectPath") or "") == Path(scope["project"])):
            return None
        if exact_assets and not loaded:
            # Exact asset preparation leaves the scene open. Unity may reload it during refresh.
            footprint = checkpoint.get("assetFootprint") or {}
            # Core ExactFileScope maps each .meta back to its asset or newly created folder.
            directories = scope["directories"]
            assets = {path for path in scope["absent"] if not path.endswith(".meta")}
            metadata = {path.removesuffix(".meta") for path in scope["absent"] if path.endswith(".meta")}
            targets = set(scope["files"]) | metadata
            prepared = stage.get("checkpointFiles")
            if (not targets or scene in targets or scope.get("saveCallbacksMayAffectOtherAssets") is not False
                    or "scene" in scope["memory"] or scope.get("objects")
                    or footprint.get("archiveFiles") != scope["existing"]
                    or footprint.get("archiveAbsentFiles") != scope["absent"]
                    or footprint.get("archiveAbsentDirectories") != directories
                    or metadata != assets.union(directories)
                    or stage.get("scenes") != [] or stage.get("mutationStarted") is not False
                    or not isinstance(prepared, list) or len(prepared) != len(targets) or set(prepared) != targets):
                return None
            continue
        items = [row for row in (stage.get("transaction") or {}).get("items", []) if row.get("asset") == scene]
        if len(items) != 1 or items[0].get("status") != "succeeded" or items[0].get("rolled_back"):
            return None
        for field, expected in (("before", exact_assets or not loaded), ("after", loaded)):
            state = items[0].get(field) or {}
            if not (state.get("path") == scene and state.get("loaded") is expected
                    and state.get("active") is expected and state.get("dirty") is False):
                return None
    if exact_assets:
        memory = scope["memory"]
        if (memory.get("live") and memory.get("packages") and scope.get("sceneHandle") is not None
                and current.get("sceneHandle") is not None and {**current, "sceneHandle": scope["sceneHandle"]} == scope):
            return approval["id"]
        return None
    # Only these process-local identities may be replaced by a witnessed scene reload.
    # Both previews must also identify persistent objects, references and packages.
    stable = []
    transforms = []
    for value in (scope, current):
        item = deepcopy(value)
        memory = item.get("memory") or {}
        witness = memory.get("scene") or {}
        if not (memory.get("live") and memory.get("packages") and witness.get("digest")
                and witness.get("dirty") is False and witness.get("path") == scene
                and witness.get("handle") is not None and witness.get("handle") == item.get("sceneHandle")):
            return None
        del item["sceneHandle"], witness["handle"], memory["live"]
        if "transformState" in witness:
            transforms.append(witness.pop("transformState"))
        stable.append(item)
    if stable[0] != stable[1]:
        return None
    if transforms and (len(transforms) != 2 or not _same_reloaded_transforms(*transforms)):
        return None
    return approval["id"]


def is_transaction(entry):
    return bool(entry and entry.get("targetTool") == NAME)


def terminal(entry):
    return (entry.get("transactionOperation") or {}).get("terminal") is True


def conflict(entry, tool, args, key, owner_key):
    restore = tool in {"vrcforge_restore_checkpoint", "vrcforge_resolve_interrupted_apply_recovery"}
    if restore and (args.get("checkpointId", args.get("checkpoint_id")) == entry.get("checkpointId")
                    or args.get("recoveryId", args.get("recovery_id")) == entry["id"]):
        return not terminal(entry)
    if owner_key != key or key == "__global__":
        return False
    if terminal(entry):
        return tool == NAME
    return not (tool == "vrcforge_shell_execute" and (args.get("classification_snapshot") or {}).get("readOnly"))


def block_reason(entry):
    return (f"Transaction {entry['id']} has status {entry['status']}. "
            "Do not repeat the write. Recheck the original execution and checkpoint first.")


@included_cost("transactionBind")
def bind_operation(ports, recovery, execution, arguments, context):
    """Persist the actual one-use Core ID before the transport can send the call."""
    group = len(arguments["steps"]) > 1 or context.get("_batchWrites")
    if not recovery:
        if group:
            raise _write_rejection(NAME, "A write group requires a single bound checkpoint.", 409)
        return
    plan = arguments["_authoring"]
    root = execution.project_root
    if not group and "memory" not in plan["scope"]:
        return
    transaction.validate_baseline(plan["steps"], plan["scope"], root)
    checkpoint = recovery["checkpoint"]
    if (execution.call_count != 1 or execution.calls[0].tool_name != CORE or execution.calls[0].arguments != plan
            or plan["steps"] != arguments["steps"] or plan.get("preview") is not False
            or Path(recovery["projectRoot"]) != root or checkpoint.get("strategy") != "archive"
            or checkpoint.get("executionId") != recovery.get("executionId")
            or checkpoint["id"] != recovery["checkpointId"] or checkpoint["approvalId"] != recovery["approvalId"]):
        raise _write_rejection(NAME, "Transaction execution, approval and checkpoint do not agree.", 409)
    operation = {"executionId": execution.diagnostic_context()["executionId"], "terminal": False,
                 "steps": plan["steps"], "scope": plan["scope"]}
    if context.get("_batchWrites"):
        operation["sourceStepIds"] = write_owners(context["_batchWrites"])
    recovery["transactionOperation"] = operation
    ports.append_apply_recovery_entry({"id": recovery["id"], "createdAt": recovery["createdAt"],
                                       "status": "applying", "transactionOperation": operation})


def _capture(checkpoint):
    from backend.approval.recovery import AgentCheckpointRecoveryService

    scan = partial(AgentCheckpointRecoveryService._iter_archive_project_files,
                   excluded=checkpoint.get("skippedBrokenLinks", ()))
    return capture_operation(checkpoint, Path(checkpoint["archivePath"]), scan)


def _disk(recovery):
    """Compare the actual archive without publishing a post-state or claiming any files."""
    scope = recovery["transactionOperation"]["scope"]
    root = Path(recovery["projectRoot"])
    observed = _capture(recovery["checkpoint"])
    return {"changedFiles": [name for name, row in observed["fileChanges"].items() if row["before"] != row["after"]],
            "unreadableFiles": observed.get("afterStateSkippedFiles", []),
            "remainingDirectories": [path for path in scope["directories"] if (root / path).exists()]}


def _commit(ports, recovery, result):
    """Publish only the very bytes witnessed by Core. Reuse the normal checkpoint scan."""
    checkpoint = recovery["checkpoint"]
    project = Path(recovery["projectRoot"])
    expected = result["persistedFiles"]
    with ports.project_storage_scope(project):
        if checkpoint.get("assetFootprint"):
            captured = capture_created_asset_post_state(project, checkpoint)
            actual = {**captured["createdAssetPostState"], **captured["existingAssetPostState"]}
        else:
            captured = _capture(checkpoint)
            changes = captured["fileChanges"]
            if captured.get("afterStateSkippedFiles") or not changes.keys() <= expected.keys():
                raise ValueError("Unverified or unrelated file changes in the transaction archive.")
            with SnapshotArchive(Path(checkpoint["archivePath"])) as archive:
                actual = {path: changes[path]["after"] if path in changes else archive.digest(path) for path in expected}
        if not all(actual.values()) or actual != expected:
            mismatch = [name for name in actual.keys() | expected.keys() if not actual.get(name) or actual.get(name) != expected.get(name)]
            raise ValueError("Persisted transaction files do not match: " + ", ".join(sorted(mismatch)))
        captured["transactionOperation"] = {**recovery["transactionOperation"], "terminal": True,
                                             "recoveryId": recovery["id"]}
        ports.append_checkpoint(captured)
    return captured


def _is_final(result):
    return (isinstance(result, dict) and isinstance(result.get("mutationStarted"), bool)
            and not result.get("pending") and result.get("status") not in {"pending", "running", "queued", "unknown"})


@included_cost("transactionVerify")
def observe(ports, recovery, result, consumed):
    """Separate the terminal Core observation from ownership of post-write files."""
    if not recovery or "transactionOperation" not in recovery:
        return result
    operation = recovery["transactionOperation"]
    raw = result if isinstance(result, dict) else {}
    scope = operation["scope"]
    complete = consumed and _is_final(raw)
    operation["terminal"] = complete
    checked = transaction.group_result(raw, operation["steps"], scope=scope, terminal=complete)
    if checked.get("ok"):
        try:
            recovery["checkpoint"] = _commit(ports, recovery, checked)
            return checked
        except Exception as exc:
            checked = transaction.group_result({**raw, "error": str(exc)}, operation["steps"], terminal=False)
    if complete and raw.get("mutationStarted") is False:
        return checked
    facts = {"terminal": complete, "executionId": operation["executionId"]}
    if complete and raw.get("ok") is False:
        operation["failure"] = {k: raw[k] for k in ("failedStep", "rolledBack", "rollbackErrors", "cancelled", "error", "createdAssetPaths")
                                if k in raw}
        proof = readback(recovery)
        facts = proof["readback"]
        if proof["status"] == "rolled_back":
            checked.update(status="rolled_back", commitState="rolled_back", commitStateKnown=True, committed=False,
                           checkpointRecoveryRequired=False, restored=True, recoveryVerified=True)
        elif proof.get("reason"):
            facts["reason"] = proof["reason"]
    return {**checked, "transactionReadback": facts}


def _terminal_receipt(recovery, operation):
    if terminal(recovery) and "failure" in operation:
        return {"ok": False, "mutationStarted": True, **operation["failure"]}
    client = UnityMcpCoreClient(recovery["projectRoot"], timeout_seconds=5)
    envelope = client.recover_write_operation(CORE, execution_context={"executionId": operation["executionId"]})
    if not envelope:
        return None
    result = extract_tool_result_payload(McpResult(0, "", "", envelope))
    if not _is_final(result):
        return None
    if envelope.get("isError"):
        result = {**result, "ok": False}
    return result


def readback(recovery, *, restoring=False, ports=None, restore_payload=None):
    """Only verified, same-execution terminal facts may close this incident."""
    operation = recovery.get("transactionOperation") or {}
    restoring = restoring or operation.get("restoreReadbackPending") is True
    facts = {"terminal": terminal(recovery), "executionId": operation.get("executionId")}
    unknown = {"status": "unverified", "readback": facts}
    if restoring and not terminal(recovery):
        return {**unknown, "reason": "The transaction may still be writing."}
    if not operation.get("executionId"):
        return {**unknown, "reason": "No recorded Core execution ID."}
    try:
        scope = operation["scope"]
        steps = operation["steps"]
        root = Path(recovery["projectRoot"])
        if root != Path(scope["project"]) or root != Path(recovery["checkpoint"]["projectRoot"]):
            return {**unknown, "reason": "Transaction project no longer matches."}
        result = {"ok": True} if restoring and terminal(recovery) else _terminal_receipt(recovery, operation)
        if not result:
            return {**unknown, "reason": "No terminal receipt for the submitted Unity execution."}
        facts["terminal"] = True
        if result.get("ok") is True and not restoring:
            checked = transaction.group_result(result, steps, scope=scope)
            if not checked.get("ok"):
                return {**unknown, "reason": "No complete persisted file evidence for the late receipt."}
            captured = _commit(ports, recovery, result)
            return {"status": "done", "readback": {**facts, "receipt": result}, "checkpoint": captured}
        facts.update(_disk(recovery))
        if facts["unreadableFiles"]:
            return {**unknown, "reason": "Some checkpoint members could not be compared."}
        if facts["changedFiles"] or facts["remainingDirectories"]:
            return {**unknown, "reason": "The project still differs from the transaction checkpoint."}
        if result.get("ok") is False and result.get("mutationStarted") is False:
            return {"status": "not_executed", "readback": facts}
        created = result.get("createdAssetPaths")
        if not restoring and (result.get("rolledBack") is not True or result.get("rollbackErrors") != []
                              or result.get("failedStep") not in {row["id"] for row in steps}
                              or not isinstance(created, list) or not set(created) <= set(scope["absent"])):
            return {**unknown, "reason": "Unity did not confirm its in-transaction cleanup."}
        transaction.validate_baseline(steps, scope, root)
        current = transaction.preview({"steps": steps, "projectPath": str(root)})["scope"]
        facts["scopeMatched"] = current == scope
        if not facts["scopeMatched"] and restoring and restore_payload:
            approval_id = _approved_reopen(recovery, restore_payload, current)
            if approval_id:
                facts.update(scopeMatched=True, restoreApprovalId=approval_id, sceneReloadVerified=True)
        if not facts["scopeMatched"]:
            facts["differentFields"] = sorted(k for k in current.keys() | scope.keys() if current.get(k) != scope.get(k))
            return {**unknown, "reason": "The fresh Unity preview differs from the approved baseline."}
        return {"status": "rolled_back", "readback": {**facts, "recoveryVerified": True}}
    except Exception as exc:
        return {**unknown, "reason": str(exc)[:1000] or "Transaction evidence unavailable."}


@included_cost("transactionRestoreVerify")
def restore_observation(checkpoint, recovery, payload):
    """Verify both a separately approved recovery and a later undo of a completed group."""
    if not recovery:
        operation = checkpoint["transactionOperation"]
        recovery = {"id": operation["recoveryId"], "checkpointId": checkpoint["id"],
                    "approvalId": checkpoint["approvalId"], "executionId": checkpoint["executionId"],
                    "projectRoot": checkpoint["projectRoot"], "targetTool": NAME,
                    "transactionOperation": operation, "checkpoint": checkpoint}
    proof = readback(recovery, restoring=True, restore_payload=payload)
    payload["transactionReadback"] = proof
    if proof["status"] == "rolled_back":
        changed = bool(payload.get("restoredFiles") or payload.get("deletedFiles"))
        payload.update(schema="vrcforge.checkpoint_restore.v1", verified=True, persistedReadback=True,
                       mutationStarted=changed, mutationApplied=changed, committed=True, commitState="committed",
                       checkpointRecoveryRequired=False, recoveryVerified=True,
                       readback={**(payload.get("readback") or {}), "checkpointId": recovery["checkpointId"],
                                 "persisted": True, "transaction": proof["readback"]})
        return {**recovery, "lastRecheck": proof}
    payload.update(ok=False, status="partial", partialRestore=True, restored=False, verified=False,
                   committed=False, commitState="partial", persistedReadback=False, recoveryVerified=False,
                   checkpointRecoveryRequired=True, error=proof["reason"])
    return {**recovery, "lastRecheck": proof, "status": "unknown", "resolution": "restore_readback_pending",
            "needsUserAttention": True, "resolvedAt": "",
            "transactionOperation": {**recovery.get("transactionOperation", {}), "restoreReadbackPending": True}}
