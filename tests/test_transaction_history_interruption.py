"""A successful Core receipt cannot supersede a separately approved disk restore."""
import json
import os
from pathlib import Path
from random import Random
import subprocess
import sys
from time import perf_counter

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.approval import restore_publication
from backend.approval.recovery import AgentCheckpointRecoveryService
from backend.approval.snapshot_store import SnapshotArchive
from backend.common.values import utc_now_iso
from backend.tools.contracts import AgentGatewayError
from backend.unity import scene_authoring, transaction
from backend.unity.transaction_contract import CORE, NAME
from tests.test_batch_writes import group, transaction_service
from tests.test_checkpoint_restore_publication import _history
from tests.test_checkpoint_restore_resume import _apply, _request
from tests.test_transaction_recheck import RESTORE, _core, _crash, _gateway, _restart, recheck
from unity_write_operation_polling import SCHEMA


def _ordinary_writer(root, patch, completed):
    # Stop after the post-state or let the writer close the original recovery.
    append = AgentCheckpointRecoveryService._append_checkpoint

    def cut(self, record):
        append(self, record)
        if record.get("transactionOperation") and "createdAssetPostState" in record:
            os._exit(23)

    if not completed:
        patch.setattr(AgentCheckpointRecoveryService, "_append_checkpoint", cut)
    state = group.__wrapped__(transaction_service.__wrapped__(root, patch), patch)
    invoke = scene_authoring._invoke

    def send(*args):
        execution = current_approved_unity_execution().diagnostic_context()["executionId"]
        result = invoke(*args)
        with (root / "dispatch.jsonl").open("a", encoding="utf-8") as out:
            print(json.dumps({"schema": SCHEMA, "executionId": execution, "toolName": CORE,
                              "status": "done", "result": {"isError": False,
                              "content": [{"type": "text", "text": "OK"}],
                              "structuredContent": {"success": True, "data": result}}}), file=out)
        return result

    patch.setattr(scene_authoring, "_invoke", send)
    start = perf_counter()
    result = state["run"]()
    assert completed and result["status"] == "done", result.get("error")
    print("normal_write_ms", round(1000 * (perf_counter() - start), 2), flush=True)


def _open(root, *, completed=False):
    gateway = _gateway(root)
    # This exercise intentionally interrupts a separately approved restore.
    with gateway.external_config.edit_config() as config:
        config.execution_mode = "approval"
    owner, service = gateway.approval_transactions, gateway.checkpoint_recovery
    owner.register_write_handler(RESTORE, "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    entry, = service._coalesced_apply_recoveries(include_resolved=completed)
    return gateway, owner, service, entry


def _child(root, case, step):
    patch = pytest.MonkeyPatch()
    if step == "write":
        if case in {"ordinary", "completed"}:
            return _ordinary_writer(root, patch, case == "completed")
        _crash(root, "offline")
    gateway, owner, _, entry = _open(root, completed=case == "completed")
    _core(patch, Path(entry["projectRoot"]))
    if case == "completed":
        assert entry["status"] == "done" and not owner._ports.checkpoint.active_apply_recoveries()
    else:
        assert recheck(owner, entry)["recheck"]["status"] == "interrupted_unknown"
    cid = entry["checkpointId"]
    if case in {"ordinary", "completed"}:
        approval = _request(gateway, cid)
        begin = restore_publication.begin

        def after_begin(*args):
            begin(*args)
            os._exit(23)

        patch.setattr(restore_publication, "begin", after_begin)
    else:
        _, approval = _history(gateway, cid)
    if case == "publish":
        def before_publish(records, expected):
            assert len(records) == 4
            os._exit(23)

        patch.setattr(restore_publication, "publish", before_publish)
    elif case == "moved":
        replace = os.replace

        def after_move(src, dst, *args, **kwargs):
            replace(src, dst, *args, **kwargs)
            if Path(src).parent.name == "Assets" and restore_publication.temporary(dst):
                os._exit(23)

        patch.setattr(os, "replace", after_move)
    result = _apply(gateway, approval)
    assert case == "pending" and result["result"]["diskVerified"], result.get("error")


def _maintenance(service, project, ids):
    # Exceed the budget without changing the four files in the Core receipt.
    name = "Assets/pressure.bin"
    (project / name).write_bytes(Random(5).randbytes(1_200_000))
    extra = service._create_archive_checkpoint(project, {
        "id": "ckpt_pressure", "projectRoot": str(project), "createdAt": utc_now_iso(),
        "targetTool": "test_pressure",
    }, exact_files=[name])
    assert extra["ok"], extra
    start = perf_counter()
    pruned = service.prune_checkpoint_archives(max_size_mb=1)
    deleted = service.delete_checkpoint_archives(ids)
    print("maintenance_ms", round(1000 * (perf_counter() - start), 2),
          "pruned", [row["checkpointId"] for row in pruned["deleted"]], "manual", deleted["deletedCount"])
    assert pruned["initialBytes"] - pruned["baselineBytes"] > 1024 * 1024
    assert pruned["overLimit"] and not pruned["deleted"]
    assert Path(extra["archivePath"]).exists()
    assert service.delete_checkpoint_archives([extra["id"]])["deletedCount"] == 1
    assert deleted["deletedCount"] == 0


def _protected(service, ids):
    rows = service.checkpoint_archive_usage()["archives"]
    return {row["checkpointId"] for row in rows if row["protected"] and row["autoCleanupProtected"]} & ids


def test_full_permission_history_waits_for_the_original_writer(tmp_path, monkeypatch):
    gateway, entry = _restart(tmp_path, "offline")
    owner, service = gateway.approval_transactions, gateway.checkpoint_recovery
    owner.register_write_handler(RESTORE, "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    project = Path(entry["projectRoot"])
    state = _core(monkeypatch, project)
    state["occupancy"] = "running"
    assert not recheck(owner, entry)["recovery"]["transactionOperation"].get("terminal")
    paths = [project / name for name in entry["transactionOperation"]["scope"]["absent"]]
    original = [path.read_bytes() for path in paths]
    args = {"checkpointId": entry["checkpointId"], "restoreMode": "history", "projectRoot": str(project)}
    with pytest.raises(AgentGatewayError) as conflict:
        owner.create_apply_request({"target_tool": RESTORE, "arguments": args})
    assert conflict.value.status_code == 409
    assert [path.read_bytes() for path in paths] == original
    state["occupancy"] = "absent"
    assert recheck(owner, entry)["recovery"]["transactionOperation"]["terminal"]
    request = owner.create_apply_request({"target_tool": RESTORE, "arguments": args})
    assert request["autoApproved"] and request["permissionMode"] == "roslyn_full_auto"
    assert request["result"]["diskVerified"] and request["result"]["unityReloadPending"]
    assert not any(path.exists() for path in paths)
    assert len((tmp_path / "dispatch.jsonl").read_text().splitlines()) == 1


def test_history_of_resolved_legacy_checkpoint_does_not_reopen_incident(tmp_path, monkeypatch):
    gateway = _gateway(tmp_path)
    service, owner = gateway.checkpoint_recovery, gateway.approval_transactions
    owner.register_write_handler(RESTORE, "Restore", "high", service.restore_checkpoint,
                                 request_preparer=service.prepare_restore_approval)
    project = tmp_path / "UnityProject"
    target = project / "Assets/old.mat"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"original")
    _core(monkeypatch, project)
    identity = dict(projectRoot=str(project), targetTool=NAME, executionId="original", approvalId="approved")
    source = service._create_archive_checkpoint(project, {
        **identity, "id": "ckpt_old", "createdAt": utc_now_iso(),
    }, exact_files=["Assets/old.mat"])
    service._append_apply_recovery_entry({
        **identity, "id": "legacy", "status": "done", "checkpointId": source["id"], "checkpoint": source,
    })
    target.write_bytes(b"later")
    _, approval = _history(gateway, source["id"])
    result = _apply(gateway, approval)["result"]
    assert result["ok"] and result["diskVerified"], result.get("error")
    assert target.read_bytes() == b"original"
    assert not owner._ports.checkpoint.active_apply_recoveries()
    assert service._load_checkpoint(source["id"]).get("restoreMode") == source.get("restoreMode")


@pytest.mark.parametrize("case", ["publish", "moved", "ordinary", "pending", "completed"])
def test_approved_restore_owns_interrupted_transaction(tmp_path, monkeypatch, case):
    for step in ("write", "restore"):
        start = perf_counter()
        child = subprocess.run([
            sys.executable, "-c", "import sys; sys.path.insert(0, 'tests'); "
            "from tests.test_transaction_history_interruption import _child, Path; "
            "_child(Path(sys.argv[1]), *sys.argv[2:])", str(tmp_path), case, step,
        ], cwd=Path(__file__).resolve().parents[1], timeout=45)
        print(case, step, "exit", child.returncode, "child_ms", round(1000 * (perf_counter() - start), 2))
        normal = (case, step) in {("pending", "restore"), ("completed", "write")}
        assert child.returncode == (0 if normal else 23)

    gateway, owner, service, entry = _open(tmp_path)
    cid, project = entry["checkpointId"], Path(entry["projectRoot"])
    names = entry["transactionOperation"]["scope"]["absent"]
    missing = [name for name in names if not (project / name).exists()]
    assert len(missing) == {"pending": 4, "moved": 1}.get(case, 0)
    sid, = {row["id"] for row in service._read_checkpoint_entries(limit=None)
            if row.get("safetyBackupForCheckpointId") == cid}
    ids = {cid, sid}
    receipt, = (tmp_path / "dispatch.jsonl").read_text().splitlines()
    state = _core(monkeypatch, project)
    state.update(offline=False, occupancy="running", snapshot=json.loads(receipt))
    assert state["snapshot"]["executionId"] == entry["transactionOperation"]["executionId"]
    print(case, "dispatches", 1, "missing", missing, "attempts", entry.get("restoreAttemptCount"),
          "safety", entry.get("restoreSafetyCheckpointId"), "protected", _protected(service, ids))
    if case != "pending":
        start = perf_counter()
        checked = recheck(owner, entry)
        print("recheck_ms", round(1000 * (perf_counter() - start), 2), checked["recheck"]["status"],
              "settled", checked["settled"], "queries", len(state["queries"]))
        assert not checked["settled"] and checked["recheck"]["status"] == "interrupted_unknown"
        assert not state["queries"] and checked["recovery"]["transactionOperation"]["terminal"]
    _maintenance(service, project, ids)
    listed = {row["id"] for row in service.list_checkpoints()["checkpoints"] if Path(row["archivePath"]).is_file()}
    print("listed", ids & listed)
    assert ids <= listed and _protected(service, ids) == ids
    assert entry["restoreAttemptCount"] == 1 and entry["restoreSafetyCheckpointId"] == sid
    with SnapshotArchive(service._load_checkpoint(sid)["archivePath"]) as archive:
        assert all(archive.read(name) == b"simulated" for name in names)
    if case != "pending":
        state.update(offline=True, occupancy="absent")
        if case in {"ordinary", "completed"}:
            preview = service.preview_restore_checkpoint({"checkpointId": cid})
            approval = _request(gateway, cid)
        else:
            assert not service.preview_restore_checkpoint({"checkpointId": cid})["ok"]
            preview, approval = _history(gateway, cid)
        print("preview", preview["changedFiles"])
        assert preview["restoreResume"]["safetyCheckpointId"] == sid
        start = perf_counter()
        result = _apply(gateway, approval)["result"]
        print("restore_ms", round(1000 * (perf_counter() - start), 2), result.get("status"), result.get("error"))
        assert result["ok"] and result["diskVerified"] and result["unityReloadPending"]
        gateway, owner, service, entry = _open(tmp_path)
        assert entry["transactionOperation"]["offlineRestore"]["approvalId"] == approval
        assert entry["restoreAttemptCount"] == (1 if case in {"ordinary", "completed"} else 2)
    assert entry["diskRestored"] and entry["diskVerified"] and entry["unityReloadPending"]
    assert not any((project / name).exists() for name in names)
    assert not list((project / "Assets").glob(".vrcforge-restore-*.tmp"))
    source = service._load_checkpoint(cid)
    assert "restorePublication" not in source and source.get("restoreMode") != "history"
    assert len(set(entry["restoreSafetyCheckpointIds"])) == entry["restoreAttemptCount"]
    ids.update(entry["restoreSafetyCheckpointIds"])
    assert _protected(service, ids) == ids and service.delete_checkpoint_archives(ids)["deletedCount"] == 0
    state.update(offline=False, occupancy="running")
    monkeypatch.setattr(transaction.asset_previews, "_invoke_authoritative_unity_preview",
                        lambda *_: {"ok": True, "scope": entry["transactionOperation"]["scope"]})
    start = perf_counter()
    verified = recheck(owner, entry)
    print("backup_bytes_matched", len(names), "absent", len(names), "reopen_ms",
          round(1000 * (perf_counter() - start), 2), verified["recheck"]["status"], "queries", len(state["queries"]))
    assert verified["settled"] and verified["recovery"]["status"] == "rolled_back", verified["recheck"]
    assert not state["queries"] and not owner._ports.checkpoint.active_apply_recoveries()
    assert service.delete_checkpoint_archives(ids)["deletedCount"] == len(ids)
