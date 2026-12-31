"""Crash a Python writer and reopen its actual journal. Only the Core boundary is simulated."""
import json
import os
from pathlib import Path
import subprocess
import sys
from time import perf_counter
from types import SimpleNamespace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.approval import restore_authorization, restore_readback, transaction_recovery as groups
from backend.approval.recovery import AgentCheckpointRecoveryService
from backend.tools.contracts import AgentGatewayError
from backend.unity import scene_authoring, transaction
from backend.unity.footprint import created_asset_hashes
from backend.unity.transaction_contract import CORE, NAME
from backend.workspace import processes
from tests.test_batch_writes import group, transaction_service
from tests.test_mcp_write_transaction_contract import _gateway
from tests.test_transaction_interruption import approval_for, interrupted, recheck
from unity_mcp_core_auth import UnityMcpCoreConnectionError
from unity_mcp_core_client import UnityMcpCoreClient
from unity_write_operation_polling import SCHEMA


RESTORE = "vrcforge_restore_checkpoint"
RESOLVE = "vrcforge_resolve_interrupted_apply_recovery"
BASELINE = {"Assets/original.mat": b"original\x00\xff", "Assets/original.mat.meta": b"original metadata"}


def _crash(root, case):
    patch = pytest.MonkeyPatch()
    patch.setattr(groups, "load_unity_mcp_core_connection",
                  lambda _: SimpleNamespace(instance_id="first", project_id="project"))
    if case == "legacy":
        append = AgentCheckpointRecoveryService._append_apply_recovery_entry

        def old_first_row(self, entry, **kwargs):
            # Reproduce the historical first append, including on a single-registration host.
            entry.pop("transactionOperation", None)
            append(self, entry, **kwargs)
            os._exit(23)

        patch.setattr(AgentCheckpointRecoveryService, "_append_apply_recovery_entry", old_first_row)
    state = group.__wrapped__(transaction_service.__wrapped__(root, patch), patch)
    preview = transaction.asset_previews._invoke_authoritative_unity_preview
    if case == "legacy":
        for path, data in BASELINE.items():
            (state["project"] / path).write_bytes(data)

        def existing(*args):
            card = preview(*args)
            scope = card["scope"]
            scope["existing"] = list(BASELINE)
            digests = created_asset_hashes(state["project"], list(BASELINE))
            scope["files"]["Assets/original.mat"] = ["f" * 32, *digests.values()]
            scope["memory"]["assets"]["Assets/original.mat"] = "live"
            return card

        patch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", existing)
    elif case == "single":
        state["args"]["steps"] = state["args"]["steps"][:1]
        state["context"].pop("_batchWrites")

        def single(*args):
            card = preview(*args)
            card["scope"].pop("memory")
            card["scope"].pop("project")
            return card

        patch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview", single)
    invoke = scene_authoring._invoke

    def persist(*args):
        execution = current_approved_unity_execution().diagnostic_context()["executionId"]
        result = invoke(*args)
        with (root / "dispatch.jsonl").open("a", encoding="utf-8") as out:
            print(json.dumps({"schema": SCHEMA, "executionId": execution, "toolName": CORE,
                              "status": "done", "result": {"isError": False,
                              "content": [{"type": "text", "text": "OK"}],
                              "structuredContent": {"success": True, "data": result}}}), file=out)
        os._exit(23)

    patch.setattr(scene_authoring, "_invoke", persist)
    raise AssertionError(state["run"]())


def _restart(root, case):
    start = perf_counter()
    child = subprocess.run(
        [sys.executable, "-c", "import sys; sys.path.insert(0, 'tests'); "
         "from tests.test_transaction_recheck import _crash, Path; "
         "_crash(Path(sys.argv[1]), sys.argv[2])", str(root), case],
        cwd=Path(__file__).resolve().parents[1], timeout=45,
    )
    assert child.returncode == 23
    print(case, "exit", child.returncode, "child_ms", round(1000 * (perf_counter() - start), 2))
    gateway = _gateway(root)
    incident, = gateway.approval_transactions._ports.checkpoint.active_apply_recoveries()
    return gateway, incident


def _core(monkeypatch, project):
    state = {"offline": True, "occupancy": "absent", "queries": [],
             "info": {"instanceId": "new", "projectId": "project", "projectPath": str(project)}}

    def connect(self, root, **kwargs):
        assert root == project
        if state["offline"]:
            raise UnityMcpCoreConnectionError("offline")

    def query(self, execution_id):
        state["queries"].append(execution_id)
        return state["snapshot"]

    monkeypatch.setattr(processes, "project_editor_state", lambda root: state["occupancy"])
    monkeypatch.setattr(UnityMcpCoreClient, "__init__", connect)
    monkeypatch.setattr(UnityMcpCoreClient, "_query_write_operation", query)
    monkeypatch.setattr(UnityMcpCoreClient, "core_info", lambda self: state["info"])
    return state


@pytest.mark.parametrize("case", ["direct", "offline", "single", "direct-wrong-project"])
def test_receipt_after_writer_exit(tmp_path, monkeypatch, case):
    gateway, entry = _restart(tmp_path, case)
    owner = gateway.approval_transactions
    operation = entry["transactionOperation"]
    if case == "single":
        assert operation["baselineMode"] == "checkpoint_only"
    project = Path(entry["projectRoot"])
    state = _core(monkeypatch, project)
    snapshot, = (tmp_path / "dispatch.jsonl").read_text().splitlines()
    state["snapshot"] = json.loads(snapshot)
    assert operation["executionId"] == state["snapshot"]["executionId"]
    start = perf_counter()
    if case == "direct-wrong-project":
        state["info"]["projectId"] = "different-project"
    elif case != "direct":
        for _ in range(2):
            checked = recheck(owner, entry)
            assert checked["recheck"]["status"] == "interrupted_unknown"
            assert checked["recovery"]["transactionOperation"]["terminal"]
        owner = _gateway(tmp_path).approval_transactions
    state.update(offline=False, occupancy="running")
    checked = recheck(owner, entry)
    print(case, "dispatches", 1, "queries", len(state["queries"]), "recovery_ms",
          round(1000 * (perf_counter() - start), 2), checked["recheck"]["status"])
    if case == "direct-wrong-project":
        assert not checked["settled"] and not state["queries"]
        pending, = owner._ports.checkpoint.active_apply_recoveries()
        assert not pending["transactionOperation"]["terminal"]
        assert "createdAssetPostState" not in pending["checkpoint"]
        return
    assert checked["settled"] and checked["recovery"]["status"] == "done", checked["recheck"]
    assert state["queries"] == [operation["executionId"]]
    expected = state["snapshot"]["result"]["structuredContent"]["data"]["persistedFiles"]
    assert checked["recovery"]["checkpoint"]["createdAssetPostState"] == expected
    assert not owner._ports.checkpoint.active_apply_recoveries()


def test_receipt_reader_must_still_belong_to_the_checked_project(tmp_path, monkeypatch):
    def connect(self, root):
        return SimpleNamespace(project_root=root, project_id="original", transport="tcp-newline-jsonrpc")

    def request(self, method, params):
        assert method == "server/write-operation" and params == {"executionId": "submitted"}
        # Pooled connection retry can reload the descriptor during the request.
        self._connection = SimpleNamespace(project_root=tmp_path, project_id="different")
        return {"schema": SCHEMA, "executionId": "submitted", "toolName": CORE, "status": "done",
                "result": {"isError": False, "content": [{"type": "text", "text": "OK"}],
                           "structuredContent": {"success": True, "data": {"ok": True}}}}

    monkeypatch.setattr(UnityMcpCoreClient, "_load_connection_with_resume_wait", connect)
    monkeypatch.setattr(UnityMcpCoreClient, "_request", request)
    client = UnityMcpCoreClient(tmp_path)
    assert client.recover_write_operation(CORE, execution_context={"executionId": "submitted"}) is None


def _blocked(owner, tool, arguments, root, **kwargs):
    with pytest.raises(AgentGatewayError) as exc:
        owner._check_transaction_conflict(tool, arguments, root, **kwargs)
    assert exc.value.status_code == 409


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_legacy_journal_offline_restore_and_reopen(tmp_path, monkeypatch, mode):
    gateway, entry = _restart(tmp_path, "legacy")
    with gateway.external_config.edit_config() as config:
        config.execution_mode = mode
    assert not (tmp_path / "dispatch.jsonl").exists() and "transactionOperation" not in entry
    owner, recovery = gateway.approval_transactions, gateway.checkpoint_recovery
    project = Path(entry["projectRoot"])
    state = _core(monkeypatch, project)
    cid = entry["checkpointId"]
    args = {"projectRoot": str(project), "checkpointId": cid, "recoveryId": entry["id"]}
    assert cid in {row["id"] for row in recovery.list_checkpoints()["checkpoints"]}
    print("legacy listed", cid, "dispatches", 0)
    start = perf_counter()
    owner.reconcile_apply_recovery(entry)
    for occupancy in ("running", "unknown"):
        state["occupancy"] = occupancy
        result = recheck(owner, entry)
        assert not result["recheck"]["readback"]["terminal"]
        for tool in (NAME, RESTORE, RESOLVE):
            _blocked(owner, tool, args, project)
    state["occupancy"] = "absent"
    checked = recheck(owner, entry)
    assert checked["recheck"]["status"] == "interrupted_unknown"
    operation = checked["recovery"]["transactionOperation"]
    assert operation["terminal"] and operation["missingCoreExecutionId"]
    assert not operation.get("executionId")
    _blocked(owner, NAME, {}, project)
    _blocked(owner, RESTORE, {**args, "checkpointId": "other"}, project)
    _blocked(owner, RESTORE, args, tmp_path / "wrong")
    _blocked(owner, RESOLVE, {**args, "recoveryId": "other"}, project)
    owner.register_write_handler(RESTORE, "Restore", "high", recovery.restore_checkpoint,
                                 request_preparer=recovery.prepare_restore_approval)
    args["restoreMode"] = "history"
    paths = [project / name for name in entry["checkpoint"]["archiveAbsentFiles"]]
    for path in [*paths, *(project / name for name in BASELINE)]:
        path.write_bytes(b"incomplete")
    preview = recovery.preview_restore_checkpoint(args)
    assert preview["ok"] and preview["changedFiles"]
    print("legacy preview", preview["changedFiles"])
    request = owner.create_apply_request({"target_tool": RESTORE, "arguments": args,
                                          "reason": "Restore reviewed files"})
    approval = request["approval"]
    if mode == "roslyn_full_auto":
        assert request["autoApproved"] and not approval.get("requiresExplicitApproval")
        result = request
    else:
        assert request["status"] == "pending" and approval["requiresExplicitApproval"]
        owner.approve(approval["id"])
        result = owner.apply_approved({"approval_id": approval["id"]})
    assert result["status"] == "pending", result.get("error") or result.get("result")
    assert result["result"]["diskRestored"] and result["result"]["diskVerified"]
    assert not any(path.exists() for path in paths)
    assert {name: (project / name).read_bytes() for name in BASELINE} == BASELINE
    print("legacy restored, absent files", len(paths), "byte matches", len(BASELINE),
          "restore_ms", round(1000 * (perf_counter() - start), 2))
    owner = _gateway(tmp_path).approval_transactions
    state.update(offline=False, occupancy="running")
    pending, = owner._ports.checkpoint.active_apply_recoveries()
    assert not owner.reconcile_apply_recovery(pending)
    witness = pending["transactionOperation"]["offlineRestore"]
    for key, value in (("approvalId", entry["approvalId"]), ("executionId", entry["executionId"]),
                       ("checkpointId", "wrong"), ("projectRoot", str(tmp_path))):
        bad = {**pending["transactionOperation"], "offlineRestore": {**witness, key: value}}
        assert groups.readback({**pending, "transactionOperation": bad}, manual=True)["status"] == "unverified"
    state["info"]["projectPath"] = str(tmp_path)
    assert not recheck(owner, entry)["settled"]
    state["info"]["projectPath"] = str(project)
    paths[0].write_bytes(b"drift")
    assert not recheck(owner, entry)["settled"]
    paths[0].unlink()
    checked = recheck(owner, entry)
    assert checked["settled"] and checked["recovery"]["status"] == "rolled_back", checked["recheck"]
    facts = checked["recheck"]["readback"]
    assert facts["restoreApprovalId"] == approval["id"] and facts["scopeVerified"] is False
    assert not facts.get("scopeMatched") and not state["queries"]


@pytest.mark.parametrize("fault", [
    "wrong-id", "expired", "wrong-project", "wrong-root", "steps", "disk", "offline", "automatic",
    "restoreAttemptCount", "diskRestored", "unityReloadPending", "restoreSafetyCheckpointId",
    "offlineRestore", "restoreReadbackPending",
])
def test_interrupted_receipt_does_not_override_uncertain_or_restoring_work(interrupted, group, fault):
    owner, entry, state = interrupted
    state.update(offline=True, occupancy="absent")
    prior = recheck(owner, entry)["recovery"]
    assert prior["transactionObservation"]["status"] == "interrupted_unknown"
    operation = prior["transactionOperation"]
    project = group["project"]
    paths = operation["scope"]["absent"]
    for name in paths:
        (project / name).write_bytes(b"persisted")
    receipt = {"ok": True, "verified": True, "mutationStarted": True, "stepsCompleted": 2,
               "verifiedSteps": ["x", "y"], "persistedFiles": created_asset_hashes(project, paths),
               "createdAssetPaths": paths}
    state.update(offline=fault == "offline", occupancy="running")
    state["snapshot"].update(status="done", result={"isError": False, "content": [{"type": "text", "text": "OK"}],
                                                     "structuredContent": {"success": True, "data": receipt}})
    if fault == "wrong-id":
        state["snapshot"]["executionId"] = "other"
    elif fault == "expired":
        state["snapshot"]["status"] = "expired"
    elif fault == "wrong-project":
        state["info"]["projectId"] = "other"
    elif fault == "wrong-root":
        state["info"]["projectPath"] = str(project.parent)
    elif fault == "steps":
        receipt["verifiedSteps"].reverse()
    elif fault == "disk":
        (project / paths[0]).write_bytes(b"external")
    elif fault in {"offlineRestore", "restoreReadbackPending"}:
        owner._ports.checkpoint.append_apply_recovery_entry({**prior, "transactionOperation": {**operation, fault: True}})
    elif fault in {"restoreAttemptCount", "diskRestored", "unityReloadPending", "restoreSafetyCheckpointId"}:
        owner._ports.checkpoint.append_apply_recovery_entry({**prior, fault: 1})
    if fault == "automatic":
        owner.reconcile_apply_recovery(prior)
    else:
        assert not recheck(owner, entry)["settled"]
    current, = owner._ports.checkpoint.active_apply_recoveries()
    assert current["transactionOperation"]["terminal"] is True
    assert current["transactionObservation"]["status"] == "interrupted_unknown"
    assert "createdAssetPostState" not in current["checkpoint"]
    expected = [operation["executionId"]] if fault in {"wrong-id", "expired", "steps", "disk"} else []
    assert state["queries"] == expected and len(group["apply"]) == 1


@pytest.mark.parametrize("fault", ["auto", "original", "implicit", "project", "checkpoint", "execution", "pending"])
def test_legacy_restore_requires_bound_independent_approval(interrupted, group, fault):
    owner, entry, state = interrupted
    owner._ports.checkpoint.append_apply_recovery_entry({**entry, "transactionOperation": None})
    state.update(offline=True, occupancy="absent")
    checked = recheck(owner, entry)
    assert checked["recheck"]["status"] == "interrupted_unknown"
    checkpoint = entry["checkpoint"]
    approval = approval_for(checkpoint)
    if fault == "auto":
        approval["autoApproved"] = True
    elif fault == "original":
        approval["id"] = entry["approvalId"]
    elif fault == "implicit":
        approval["requiresExplicitApproval"] = False
    elif fault == "project":
        approval["projectRoot"] = str(group["project"].parent)
    elif fault == "checkpoint":
        approval["arguments"]["checkpointId"] = "wrong"
    elif fault == "execution":
        checkpoint = {**checkpoint, "executionId": "other"}
    elif fault == "pending":
        approval["status"] = "pending"
    with restore_authorization.applying(approval):
        refusal = restore_readback.unfinished_transaction(group["gateway"].checkpoint_recovery, checkpoint)
    assert refusal["mutationStarted"] is False and not refusal["ok"]
    assert not state["queries"]


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_legacy_resolution_uses_the_selected_incident(interrupted, group, mode):
    owner, entry, state = interrupted
    with group["gateway"].external_config.edit_config() as config:
        config.execution_mode = mode
    recovery = group["gateway"].checkpoint_recovery
    owner.register_write_handler(RESOLVE, "Resolve", "medium", recovery.resolve_interrupted_apply_recovery)
    owner._ports.checkpoint.append_apply_recovery_entry({**entry, "transactionOperation": {}})
    args = {"recoveryId": entry["id"], "projectRoot": entry["projectRoot"]}
    with pytest.raises(AgentGatewayError) as exc:
        recovery.resolve_interrupted_apply_recovery(args)
    assert exc.value.status_code == 409
    state.update(offline=True, occupancy="absent")
    assert recheck(owner, entry)["recheck"]["status"] == "interrupted_unknown"
    request = owner.create_apply_request({"target_tool": RESOLVE, "arguments": args,
                                          "reason": "Confirm the selected recovery manually"})
    if mode == "roslyn_full_auto":
        assert request["autoApproved"] and request["status"] == "done", request
    else:
        assert request["status"] == "pending" and request["approval"]["requiresExplicitApproval"]
        approval_id = request["approval"]["id"]
        owner.approve(approval_id)
        assert owner.apply_approved({"approval_id": approval_id})["status"] == "done"
    assert not owner._ports.checkpoint.active_apply_recoveries() and not state["queries"]


@pytest.mark.parametrize("drift", [False, True])
def test_single_step_rollback_compares_disk_without_a_memory_baseline(interrupted, group, drift):
    owner, entry, state = interrupted
    operation = entry["transactionOperation"]
    operation["steps"] = operation["steps"][:1]
    operation["baselineMode"] = "checkpoint_only"
    operation["scope"].pop("memory")
    operation["scope"].pop("project")
    owner._ports.checkpoint.append_apply_recovery_entry(entry)
    if drift:
        (group["project"] / operation["scope"]["absent"][0]).write_bytes(b"external")
    failure = {"ok": False, "mutationStarted": True, "rolledBack": True, "rollbackErrors": [],
               "failedStep": "x", "createdAssetPaths": []}
    state["snapshot"].update(status="failed", result={"isError": True, "content": [{"type": "text", "text": "stop"}],
                                                      "structuredContent": {"success": False, "data": failure}})
    checked = recheck(owner, entry)
    assert checked["settled"] is not drift, checked["recheck"]
    facts = checked["recheck"]["readback"]
    assert bool(facts["changedFiles"]) is drift
    if not drift:
        assert checked["recheck"]["status"] == "rolled_back"
        assert facts["scopeVerified"] is False and not facts.get("scopeMatched")
    assert len(group["preview"]) == 1 and state["queries"] == [operation["executionId"]]
