"""Observe one sealed Core execution. No replay, file publication or restore authority."""
import base64
import math
import struct
from copy import deepcopy
from functools import partial
from pathlib import Path

from backend.approval import restore_authorization, restore_readback
from backend.approval.checkpoints import capture_created_asset_post_state
from backend.approval.operation_undo import capture_operation
from backend.approval.scene_precision import bind_supervised_scene, scene_only_restore, scene_restore_verified
from backend.approval.recovery_values import APPLY_RECOVERY_EXEMPT_WRITE_TARGETS
from backend.approval.snapshot_store import SnapshotArchive
from backend.approval.transaction_results import member_outcome, step_results
from backend.common.values import McpResult, ensure_dict, extract_tool_result_payload
from backend.diagnostics.dispatch_timing import included_cost
from backend.unity import transaction
from backend.unity.transaction_contract import CORE, NAME
from backend.workspace import processes
from unity_mcp_core_auth import UnityMcpCoreConnectionError, UnityMcpCoreError, load_unity_mcp_core_connection
from unity_mcp_core_client import UnityMcpCoreClient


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
    approval = restore_authorization.current()
    args = approval.get("arguments") or {}
    checkpoint = payload.get("checkpoint") or {}
    cid = recovery["checkpointId"]
    scope = recovery["transactionOperation"]["scope"]
    if not (approval.get("targetTool") == "vrcforge_restore_checkpoint"
            and approval.get("status") == "applying" and approval.get("executionId")
            and restore_authorization.authorized_decision(approval) and approval.get("id") != recovery["approvalId"]
            and not args.get("_vrcforge_incident_restore_auto") and not args.get("_vrcforge_owned_rollback")
            and args.get("checkpointId", args.get("checkpoint_id")) == cid == payload.get("checkpointId")
            and checkpoint.get("id") == cid and checkpoint.get("approvalId") == recovery["approvalId"]
            and checkpoint.get("executionId") == recovery["executionId"] and payload.get("ok") is True
            and Path(approval.get("projectRoot") or "") == Path(scope["project"])):
        return None
    scene = scope.get("scene")
    if not scene:
        return None
    supervised = recovery["transactionOperation"].get("kind") == "supervised"
    exact_assets = scene not in scope["existing"] if supervised else scene not in scope["files"]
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
        expected_scene = scene
        if supervised and not loaded:
            # A verified Save As switches the active scene. The checkpoint still reopens its original scene.
            for receipt in recovery["transactionOperation"]["receipts"]:
                read = receipt["readback"]
                if read.get("sceneSaved") and read.get("scenePath") in scope["absent"]:
                    expected_scene = read["scenePath"]
        items = [row for row in (stage.get("transaction") or {}).get("items", []) if row.get("asset") == expected_scene]
        if len(items) != 1 or items[0].get("status") != "succeeded" or items[0].get("rolled_back"):
            return None
        for field, expected in (("before", exact_assets or not loaded), ("after", loaded)):
            state = items[0].get(field) or {}
            if not (state.get("path") == expected_scene and state.get("loaded") is expected
                    and state.get("active") is expected and state.get("dirty") is False):
                return None
    if exact_assets:
        memory = scope["memory"]
        if (memory.get("live") and memory.get("packages") and scope.get("sceneHandle") is not None
                and current.get("sceneHandle") is not None and {**current, "sceneHandle": scope["sceneHandle"]} == scope):
            return approval["id"]
        return None
    return approval["id"] if supervised or _same_reopened_scope(scope, current) else None


def _same_reopened_scope(scope, current):
    # Only these process-local identities may be replaced by a witnessed scene reload.
    # Both previews must also identify persistent objects, references and packages.
    scene = scope.get("scene")
    scene_write = scene in scope["files"]
    if not scene_write and (scope.get("objects") or scope.get("saveCallbacksMayAffectOtherAssets") is not False):
        return False
    stable = []
    transforms = []
    for value in (scope, current):
        item = deepcopy(value)
        memory = item.get("memory") or {}
        witness = memory.get("scene") or {}
        if not (memory.get("live") and memory.get("packages") and item.get("sceneHandle") is not None):
            return False
        if scene_write:
            if not (witness.get("digest") and witness.get("dirty") is False and witness.get("path") == scene
                    and witness.get("handle") == item["sceneHandle"]):
                return False
            del witness["handle"]
        elif "scene" in memory:
            return False
        del item["sceneHandle"], memory["live"]
        if "transformState" in witness:
            transforms.append(witness.pop("transformState"))
        stable.append(item)
    return stable[0] == stable[1] and (not transforms or len(transforms) == 2 and _same_reloaded_transforms(*transforms))


def is_transaction(entry):
    return bool(entry and entry.get("targetTool") == NAME)


def terminal(entry):
    return ensure_dict(entry.get("transactionOperation")).get("terminal") is True


def missing_execution(entry):
    return is_transaction(entry) and not ensure_dict(entry.get("transactionOperation")).get("executionId")


def stopped_operation(entry, facts):
    operation = {**ensure_dict(entry.get("transactionOperation")), "terminal": True}
    if facts.get("memberReceipt"):
        operation["current"] = {**operation["current"], **facts["memberReceipt"]}
    if facts.get("failure"):
        operation["failure"] = facts["failure"]
    if facts.get("receipt"):
        operation["verified"] = True
    if not operation.get("executionId") and facts.get("interruption") == "editor_absent":
        operation["missingCoreExecutionId"] = True
    return operation


def conflict(entry, tool, args, key, owner_key, *, overlap=False, approval=None):
    """The active ledger owns the write exclusion, even after Core stopped executing."""
    if tool == "vrcforge_shell_execute" and (args.get("classification_snapshot") or {}).get("readOnly") is True:
        return False
    if tool in APPLY_RECOVERY_EXEMPT_WRITE_TARGETS:
        checkpoints = {str(args[k]).strip() for k in ("checkpointId", "checkpoint_id") if args.get(k)}
        recoveries = {str(args[k]).strip() for k in ("recoveryId", "recovery_id", "id") if args.get(k)}
        if (tool == "vrcforge_resolve_interrupted_apply_recovery"
                and ensure_dict(entry.get("transactionOperation")).get("missingCoreExecutionId")):
            if not checkpoints and not recoveries:
                return True  # Never default a resolution to the latest incident.
            if entry.get("checkpointId") in checkpoints or entry["id"] in recoveries:
                if not (approval and approval.get("targetTool") == tool
                        and approval.get("status") in {"approved", "applying"}
                        and restore_authorization.authorized_decision(approval)
                        and approval.get("id") != entry.get("approvalId")):
                    return True
        if (tool == "vrcforge_restore_checkpoint" and args.get("restoreMode") == "history"
                and key == owner_key != "__global__"):
            if not terminal(entry) or not restore_authorization.reviewed_history(approval, args):
                return True
            if not recoveries:
                return False  # A separately reviewed snapshot does not resolve other incidents.
        if entry.get("checkpointId") in checkpoints or entry["id"] in recoveries:
            return (not terminal(entry) or not checkpoints <= {entry.get("checkpointId")}
                    or not recoveries <= {entry["id"]} or (key != owner_key and "__global__" not in (key, owner_key)))
    return overlap or key == owner_key != "__global__"


def block_reason(entry):
    return (f"Transaction {entry['id']} has status {entry['status']}. "
            "Do not repeat the write. Recheck the original execution and checkpoint first.")


def core_binding(tool, root):
    """Pin the submitted transport identity, not the scene mutation journal's session token."""
    if tool != NAME:
        return {}
    try:
        connection = load_unity_mcp_core_connection(root)
    except (UnityMcpCoreError, OSError, ValueError):
        # No authenticated descriptor means no instance-replacement inference later.
        return {}
    return {"instanceId": connection.instance_id, "projectId": connection.project_id}


def _capture(checkpoint):
    from backend.approval.recovery import AgentCheckpointRecoveryService

    scan = partial(AgentCheckpointRecoveryService._iter_archive_project_files,
                   excluded=checkpoint.get("skippedBrokenLinks", ()))
    return capture_operation(checkpoint, Path(checkpoint["archivePath"]), scan)


def _disk(recovery):
    """Compare the actual archive without publishing a post-state or claiming any files."""
    scope = ensure_dict(ensure_dict(recovery.get("transactionOperation")).get("scope"))
    root = Path(recovery["projectRoot"])
    observed = _capture(recovery["checkpoint"])
    return {"changedFiles": [name for name, row in observed["fileChanges"].items() if row["before"] != row["after"]],
            "unreadableFiles": observed.get("afterStateSkippedFiles", []),
            "remainingDirectories": [path for path in scope.get("directories", observed.get("archiveAbsentDirectories", []))
                                     if (root / path).exists()]}


def commit_supervised(ports, recovery, witnessed):
    """Combine verified member readbacks with one scan of the protected post-state."""
    scope = recovery["transactionOperation"]["scope"]
    allowed = set(scope["existing"] + scope["absent"])
    if not witnessed.keys() <= allowed:
        raise ValueError("A member wrote outside its declared footprint.")
    scene = scope.get("scene")
    saved = any(row["readback"].get("sceneSaved") is True and row["readback"].get("scenePath") == scene
                for row in recovery["transactionOperation"]["receipts"])
    # Backing up existing identity files or an unsaved scene does not authorize changing them.
    for name in scope["existing"]:
        if name.endswith(".meta") or (name == scene and not saved):
            witnessed[name] = scope["versions"][name]
    return _commit(ports, recovery, {"persistedFiles": witnessed}, allowed=allowed)


def _commit(ports, recovery, result, *, allowed=None):
    """Publish only the files witnessed by the operation. Reuse the normal checkpoint scan."""
    checkpoint = recovery["checkpoint"]
    project = Path(recovery["projectRoot"])
    expected = result["persistedFiles"]
    paths = expected.keys() if allowed is None else allowed
    with ports.project_storage_scope(project):
        if checkpoint.get("assetFootprint"):
            captured = capture_created_asset_post_state(project, checkpoint)
            actual = {**captured["createdAssetPostState"], **captured["existingAssetPostState"]}
        else:
            captured = _capture(checkpoint)
            changes = captured["fileChanges"]
            if captured.get("afterStateSkippedFiles") or not changes.keys() <= paths:
                raise ValueError("Unverified or unrelated file changes in the transaction archive.")
            with SnapshotArchive(Path(checkpoint["archivePath"])) as archive:
                actual = {path: changes[path]["after"] if path in changes else archive.digest(path) for path in paths}
        operation = recovery["transactionOperation"]
        for receipt in operation.get("receipts", ()):
            read = receipt["readback"]
            source = read.get("sourceScenePath")
            if source and actual.get(source):
                read["sourceSceneChanged"] = actual[source] != operation["scope"]["versions"][source]
        if actual.keys() != paths or not all(actual.values()) or any(actual.get(p) != d for p, d in expected.items()):
            mismatch = [name for name in actual.keys() | expected.keys() if not actual.get(name) or actual.get(name) != expected.get(name)]
            raise ValueError("Persisted transaction files do not match: " + ", ".join(sorted(mismatch)))
        captured["transactionOperation"] = {**operation, "terminal": True,
                                             "recoveryId": recovery["id"], "verified": True}
        captured = bind_supervised_scene(captured, captured["transactionOperation"])
        ports.append_checkpoint(captured)
    return captured


def _is_final(result):
    return (isinstance(result, dict) and isinstance(result.get("mutationStarted"), bool)
            and not result.get("pending") and result.get("status") not in {"pending", "running", "queued", "unknown"})


def _failure(result):
    return {k: result[k] for k in ("failedStep", "startedStepIds", "completedStepIds", "rolledBack", "rollbackErrors", "cancelled",
                                    "error", "createdAssetPaths", "mutationStarted") if k in result}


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
            recovery["transactionOperation"] = recovery["checkpoint"]["transactionOperation"]
            # Core emits per-field readbacks after comparing the serialized values.
            # The existing checkpoint scan above confirms that the edits reached disk.
            if checked.get("fieldObservations"):
                checked.setdefault("readbackVerified", True)
                checked.setdefault("committed", True)
            return {**checked, "checkpointId": recovery["checkpointId"],
                    "stepResults": step_results(operation, committed=True)}
        except Exception as exc:
            checked = transaction.group_result({**raw, "error": str(exc)}, operation["steps"], terminal=False)
    facts = {"terminal": complete, "executionId": operation["executionId"]}
    if complete and raw.get("ok") is False:
        operation["failure"] = _failure(raw)
        if raw["mutationStarted"] is False:
            return {**checked, "checkpointId": recovery["checkpointId"], "stepResults": step_results(operation)}
        proof = readback(recovery)
        facts = proof["readback"]
        if proof["status"] == "rolled_back":
            checked.update(status="rolled_back", commitState="rolled_back", commitStateKnown=True, committed=False,
                           checkpointRecoveryRequired=False, restored=True, recoveryVerified=True)
        elif proof.get("reason"):
            facts["reason"] = proof["reason"]
    return {**checked, "transactionReadback": facts, "checkpointId": recovery["checkpointId"],
            "stepResults": facts.get("stepResults") or step_results(operation)}


def _current_core(client, operation, root):
    info = client.core_info()  # Client verifies the authenticated descriptor and project binding.
    if (not info.get("instanceId") or not info.get("projectId")
            or Path(info.get("projectPath") or "") != root
            or operation.get("projectId") and operation["projectId"] != info["projectId"]):
        raise ValueError("Unity Core no longer matches the original transaction project.")
    return info["instanceId"]


def _terminal_receipt(recovery, operation, facts, manual):
    if terminal(recovery) and "failure" in operation:
        return {"ok": False, "mutationStarted": True, **operation["failure"]}
    root = Path(recovery["projectRoot"])
    observation = {}
    try:
        client = UnityMcpCoreClient(root, timeout_seconds=5)
        current = _current_core(client, operation, root) if operation.get("projectId") else None
        child = operation.get("current") if operation.get("kind") == "supervised" else None
        envelope = client.recover_write_operation(
            child["unityToolName"] if child else CORE,
            execution_context={"executionId": (child or operation)["executionId"]},
            **({"observation": observation} if manual else {}),
        )
    except (UnityMcpCoreConnectionError, OSError):
        envelope = None
        observation["disconnected"] = True
    if not envelope:
        if manual and not terminal(recovery):
            status = observation.get("status")
            if observation.get("editorRestarted"):
                facts["interruption"] = "editor_restarted"
            elif observation.get("disconnected"):
                if processes.project_editor_state(root) == "absent":
                    facts["interruption"] = "editor_absent"
            elif (status in {"unknown", "not_found", "expired"} and current
                  and operation.get("coreInstanceId") and current != operation["coreInstanceId"]):
                facts.update(interruption="core_instance_replaced", currentInstanceId=current)
            if status:
                facts["operationStatus"] = status
        return None
    result = extract_tool_result_payload(McpResult(0, "", "", envelope))
    if not _is_final(result):
        return None
    if envelope.get("isError"):
        result = {**result, "ok": False}
    return result


def readback(recovery, *, restoring=False, ports=None, restore_payload=None, manual=False):
    """Present the same per-step evidence on a live return, restart and verified restore."""
    proof = _readback(recovery, restoring, ports, restore_payload, manual)
    facts = proof["readback"]
    operation = stopped_operation(recovery, facts)
    if not operation.get("steps") or "stepResults" in facts:
        return proof
    rows = step_results(operation, committed=proof["status"] == "done", restored=proof["status"] == "rolled_back")
    return {**proof, "readback": {**facts, "stepResults": rows}}


def _readback(recovery, restoring, ports, restore_payload, manual):
    """Only verified, same-execution terminal facts may close this incident."""
    operation = ensure_dict(recovery.get("transactionOperation"))
    prior = ensure_dict(recovery.get("transactionObservation"))
    interrupted = (terminal(recovery) and not restoring and prior.get("status") == "interrupted_unknown"
                   and ensure_dict(prior.get("readback")).get("terminal") is True)
    if interrupted and (not manual or not operation.get("executionId")
                        or recovery.get("restoreAttemptCount") or recovery.get("diskRestored")
                        or recovery.get("unityReloadPending") or recovery.get("restoreSafetyCheckpointId")
                        or operation.get("offlineRestore") or operation.get("restoreReadbackPending")):
        return prior
    restoring = restoring or operation.get("restoreReadbackPending") is True
    facts = {"terminal": terminal(recovery), "executionId": operation.get("executionId")}
    unknown = {"status": "unverified", "readback": facts}
    if not restoring and facts["terminal"] and recovery.get("restoreSafetyCheckpointId"):
        return {"status": "interrupted_unknown", "readback": facts, "recoveryRequired": True,
                "reason": "A checkpoint restore started. Its outcome needs independent verification."}
    if restoring and not terminal(recovery):
        return {**unknown, "reason": "The transaction may still be writing."}
    try:
        checkpoint = ensure_dict(recovery.get("checkpoint"))
        root = Path(recovery["projectRoot"])
        scope = ensure_dict(operation.get("scope"))
        steps = operation.get("steps")
        missing = not operation.get("executionId")
        checkpoint_only = missing or (operation.get("baselineMode") == "checkpoint_only"
                                      and len(steps) == 1 and "memory" not in scope)
        scope_project = scope.get("project", root if checkpoint_only else "")
        if not restore_readback.bound_checkpoint(recovery, checkpoint) or root != Path(scope_project):
            return prior if interrupted else {**unknown, "reason": "The checkpoint or project does not match this transaction."}
        supervised = operation.get("kind") == "supervised"
        if supervised and not restoring:
            # Never query a fictitious Core transaction or promote one late child to a group commit.
            child = operation.get("current")
            if not terminal(recovery) and child and not child.get("returned"):
                result = _terminal_receipt(recovery, operation, facts, manual)
                if not result and not facts.get("interruption"):
                    return {**unknown, "reason": "The submitted member has no terminal receipt."}
                if result:
                    facts["memberReceipt"] = {**member_outcome(result), "dispatched": True, "returned": True,
                                              "unverifiedSuccess": result.get("ok") is not False}
            rows = step_results(stopped_operation(recovery, facts))
            facts.update(terminal=True, verifiedSteps=[row["id"] for row in rows if row["readbackVerified"]],
                         stepResults=rows)
            if not any(row["recoveryRequired"] for row in rows):
                return {"status": "not_executed", "readback": facts}
            return {"status": "interrupted_unknown", "recoveryRequired": True, "readback": facts,
                    "reason": "The group did not complete. Its common checkpoint requires independent recovery."}
        if missing:
            facts["missingCoreExecutionId"] = True
            if not restoring:
                if not manual or processes.project_editor_state(root) != "absent":
                    return {**unknown, "reason": "No recorded Core execution ID. Editor absence is unconfirmed."}
                facts.update(terminal=True, interruption="editor_absent")
                return {"status": "interrupted_unknown", "recoveryRequired": True, "readback": facts,
                        "reason": "The editor is absent. The original transaction outcome is unknown."}
            if not operation.get("missingCoreExecutionId"):
                return {**unknown, "reason": "The original transaction has not been checked offline."}
        offline = restoring and recovery.get("unityReloadPending") and not restore_payload
        if offline:
            witness = ensure_dict(operation.get("offlineRestore"))
            if not manual:
                return {**unknown, "reason": "Unity verification requires a manual recheck after reopening."}
            if not (witness.get("approvalId") and witness["approvalId"] != recovery["approvalId"]
                    and witness.get("executionId") and witness["executionId"] != recovery["executionId"]
                    and recovery.get("diskRestored") is True and recovery.get("diskVerified") is True
                    and witness.get("checkpointId") == recovery["checkpointId"]
                    and Path(witness.get("projectRoot") or "") == root):
                return {**unknown, "reason": "The offline recovery approval is not bound to this checkpoint."}
            current_id = _current_core(UnityMcpCoreClient(root, timeout_seconds=5), operation, root)
            if current_id == operation.get("coreInstanceId"):
                return {**unknown, "reason": "Unity has not reopened the project in a new instance."}
            facts.update(restoreApprovalId=witness["approvalId"], currentInstanceId=current_id, editorRestartVerified=True)
        elif restoring and (checkpoint_only or supervised):
            payload = ensure_dict(restore_payload)
            if not (payload.get("ok") is True and payload.get("checkpointId") == recovery["checkpointId"]
                    and restore_readback.approved_restore(recovery, ensure_dict(payload.get("checkpoint")))):
                return {**unknown, "reason": "No matching approved transaction restore."}
            facts["restoreApprovalId"] = restore_authorization.current()["id"]
            if supervised and scene_only_restore(payload["checkpoint"]):
                if not scene_restore_verified(payload["checkpoint"], payload):
                    return {**unknown, "reason": "No matching editor journal rollback receipt."}
                return {"status": "rolled_back", "readback": {**facts, "inMemory": True, "recoveryVerified": True}}
        result = {"ok": True} if restoring and terminal(recovery) else _terminal_receipt(recovery, operation, facts, manual)
        if interrupted and (not result or result.get("ok") is not True):
            return prior
        if not result:
            if facts.get("interruption"):
                facts["terminal"] = True
                return {"status": "interrupted_unknown", "recoveryRequired": True, "readback": facts,
                        "reason": "The original Unity execution stopped. Its write outcome remains unknown."}
            return {**unknown, "reason": "No terminal receipt for the submitted Unity execution."}
        facts["terminal"] = True
        if result.get("ok") is True and not restoring:
            checked = transaction.group_result(result, steps, scope=scope)
            if not checked.get("ok"):
                return prior if interrupted else {**unknown, "reason": "No complete persisted file evidence for the late receipt."}
            captured = _commit(ports, recovery, result)
            return {"status": "done", "readback": {**facts, "receipt": result}, "checkpoint": captured}
        if result.get("ok") is False and not operation.get("failure"):
            facts["failure"] = _failure(result)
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
        if supervised:
            scene = scope["scene"]
            if (restore_payload or {}).get("sceneRestore"):
                if not scene_restore_verified(restore_payload["checkpoint"], restore_payload["sceneRestore"]):
                    return {**unknown, "reason": "The in-memory portion of this restore is unverified."}
                facts["sceneJournalVerified"] = True
                scene = ""
            if scene and not offline:
                if not _approved_reopen(recovery, restore_payload, None):
                    return {**unknown, "reason": "No matching close and reopen receipt for the restored scene."}
                facts["sceneReloadVerified"] = True
            from backend.unity.batch_scope import editor_baseline
            report = editor_baseline(root, scope["existing"] + scope["absent"], scene)
            facts.update(scopeMatched=True, activeScenePath=report.get("activeScenePath"), recoveryVerified=True)
            return {"status": "rolled_back", "readback": facts}
        if checkpoint_only:
            return {"status": "rolled_back", "readback": {**facts, "scopeVerified": False, "recoveryVerified": True}}
        transaction.validate_baseline(steps, scope, root)
        current = transaction.preview({"steps": steps, "projectPath": str(root)})["scope"]
        facts["scopeMatched"] = current == scope
        if offline and not facts["scopeMatched"]:
            facts["scopeMatched"] = _same_reopened_scope(scope, current)
        if not facts["scopeMatched"] and restoring and restore_payload:
            approval_id = _approved_reopen(recovery, restore_payload, current)
            if approval_id:
                facts.update(scopeMatched=True, restoreApprovalId=approval_id, sceneReloadVerified=True)
        if not facts["scopeMatched"]:
            facts["differentFields"] = sorted(k for k in current.keys() | scope.keys() if current.get(k) != scope.get(k))
            return {**unknown, "reason": "The fresh Unity preview differs from the approved baseline."}
        return {"status": "rolled_back", "readback": {**facts, "recoveryVerified": True}}
    except Exception as exc:
        return prior if interrupted else {**unknown, "reason": str(exc)[:1000] or "Transaction evidence unavailable."}


def pending_disk_restore(recovery, payload):
    payload.setdefault("recoveryId", recovery["id"])
    return {**recovery, "status": "unknown", "resolution": "restore_readback_pending",
            "needsUserAttention": True, "resolvedAt": "", "unityReloadPending": True,
            "diskRestored": payload.get("diskRestored") is True, "diskVerified": payload.get("diskVerified") is True}


@included_cost("transactionRestoreVerify")
def restore_observation(checkpoint, recovery, payload):
    """Verify both a separately approved recovery and a later undo of a completed group."""
    if not recovery:
        operation = checkpoint["transactionOperation"]
        recovery = {"id": operation["recoveryId"], "checkpointId": checkpoint["id"],
                    "approvalId": checkpoint["approvalId"], "executionId": checkpoint["executionId"],
                    "projectRoot": checkpoint["projectRoot"], "targetTool": NAME,
                    "transactionOperation": operation, "checkpoint": checkpoint}
    if payload.get("unityReloadPending"):
        approval = restore_authorization.current()
        recovery = pending_disk_restore(recovery, payload)
        operation = ensure_dict(recovery.get("transactionOperation")).copy()
        operation.pop("offlineRestore", None)
        recovery["transactionOperation"] = operation
        if (terminal(recovery) and payload.get("ok") is True and recovery["diskRestored"] and recovery["diskVerified"]
                and (payload.get("unityReload") or {}).get("reason") == "editor_offline"
                and checkpoint.get("id") == payload.get("checkpointId")
                and restore_readback.approved_restore(recovery, checkpoint)):
            operation.update(restoreReadbackPending=True, offlineRestore={
                "approvalId": approval["id"], "executionId": approval["executionId"],
                "projectRoot": checkpoint["projectRoot"], "checkpointId": checkpoint["id"],
                "restoreMode": checkpoint.get("restoreMode") or "operation",
            })
            proof = {"status": "pending", "readback": {"terminal": True, "diskVerified": True,
                                                        "executionId": operation.get("executionId"),
                                                        "stepResults": step_results(operation)}}
            payload.update(transactionReadback=proof, verified=False, recoveryVerified=False)
            return {**recovery, "lastRecheck": proof, "transactionObservation": proof}
        proof = {"status": "unverified", "reason": "No matching approved offline transaction restore."}
    else:
        proof = readback(recovery, restoring=True, restore_payload=payload)
    payload["transactionReadback"] = proof
    if proof["status"] == "rolled_back":
        memory = proof["readback"].get("inMemory") is True
        changed = bool(payload.get("restoredFiles") or payload.get("deletedFiles") or payload.get("revertedCount"))
        payload.update(schema="vrcforge.checkpoint_restore.v1", verified=True, persistedReadback=not memory,
                       mutationStarted=changed, mutationApplied=changed, committed=True, commitState="committed",
                       checkpointRecoveryRequired=False, recoveryVerified=True,
                       readback={**(payload.get("readback") or {}), "checkpointId": recovery["checkpointId"],
                                 "persisted": not memory, "transaction": proof["readback"]})
        return {**recovery, "lastRecheck": proof}
    payload.update(ok=False, status="partial", partialRestore=True, restored=False, verified=False,
                   committed=False, commitState="partial", persistedReadback=False, recoveryVerified=False,
                   checkpointRecoveryRequired=True, error=proof["reason"])
    return {**recovery, "lastRecheck": proof, "status": "unknown", "resolution": "restore_readback_pending",
            "needsUserAttention": True, "resolvedAt": "",
            "transactionOperation": {**ensure_dict(recovery.get("transactionOperation")), "restoreReadbackPending": True}}
