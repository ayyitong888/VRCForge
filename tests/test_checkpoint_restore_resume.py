"""A restore can lose its process between two real file renames."""
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

from backend.host.gateway import AgentGateway
from tests.test_checkpoint_write_completion import _exact_footprint, _write
from tests.test_interrupted_apply_recovery import create_unity_project


def _gateway(root):
    gateway = AgentGateway(root / "config.json", root / "audit")
    owner = gateway.checkpoint_recovery
    gateway.approval_transactions.register_write_handler(
        "vrcforge_restore_checkpoint", "Restore", "high", owner.restore_checkpoint,
        request_preparer=owner.prepare_restore_approval,
    )
    return gateway


def _restore_request(gateway, cid):
    service = gateway.approval_transactions
    args = {"checkpointId": cid}
    preview = gateway.checkpoint_recovery.preview_restore_checkpoint(args)
    assert preview["ok"], preview
    return service.create_apply_request({
        "target_tool": "vrcforge_restore_checkpoint", "reason": "Restore the reviewed files",
        "arguments": {**args, "projectRoot": preview["checkpoint"]["projectRoot"]}, "preview": preview,
    })


def _request(gateway, cid):
    request = _restore_request(gateway, cid)
    assert request["status"] == "pending" and request["approval"]["requiresExplicitApproval"], request
    return request["approval"]["id"]


def _apply(gateway, approval_id):
    service = gateway.approval_transactions
    service.approve(approval_id)
    return service.apply_approved({"approval_id": approval_id})


def _crash(root, cid, name):
    gateway = _gateway(root)
    approval = _request(gateway, cid)
    rename = os.replace

    def interrupt(source, destination, *args, **kwargs):
        rename(source, destination, *args, **kwargs)
        if Path(source) == root / "UnityProject" / name and Path(destination).name.startswith(".vrcforge-restore-"):
            os._exit(37)

    with patch("os.replace", interrupt):
        raise AssertionError(_apply(gateway, approval))


def _interrupt(root, cid, name):
    child = subprocess.run(
        [sys.executable, "-c", "from tests.test_checkpoint_restore_resume import _crash, Path, sys; "
         "_crash(Path(sys.argv[1]), *sys.argv[2:])", str(root), cid, name],
        cwd=Path(__file__).resolve().parents[1], timeout=45,
    )
    assert child.returncode == 37
    return _gateway(root)


def _edit(root, exact):
    project = create_unity_project(root)
    gateway = _gateway(root)
    (project / "Assets/target.asset").write_bytes(b"original")

    def write(target):
        target.write_bytes(b"agent")
        (project / "Assets/created.asset").write_bytes(b"created")
        return {"ok": True, "committed": True, "changed": True, "readback": {"saved": True},
                "status": "completed", "readbackVerified": True, "verified": True}

    options = {"checkpoint_prepare_handler": _exact_footprint} if exact else {}
    receipt, checkpoint = _write(project, gateway, write, **options)
    assert receipt["status"] == "done", receipt
    return project, checkpoint["id"]


@pytest.fixture(params=["absent", "running"])
def restore_editor(request, monkeypatch):
    """Exercise both disk-only and Editor-confirmed completion on the reopened host."""
    monkeypatch.setattr("backend.workspace.processes.project_editor_state", lambda root: request.param)

    def prepare(owner):
        if request.param == "running":
            owner.checkpoint_restore_prepare_handler = lambda root, **kwargs: {"ok": True, "scenes": []}
            owner.checkpoint_restore_handler = lambda root, context: {"ok": True}

        def check(result):
            assert result["ok"] and result["committed"], result
            if request.param == "running":
                assert result["restored"] and result["unityReload"]["ok"]
            else:
                assert result["diskRestored"] and result["diskVerified"] and result["unityReloadPending"]
                assert result["status"] == "pending" and not result["restored"]

        return check

    return prepare


@pytest.mark.parametrize("exact", [True, False])
def test_restore_resumes_from_verified_files_even_after_second_exit(tmp_path, exact, restore_editor):
    project, cid = _edit(tmp_path, exact)
    target = project / "Assets/target.asset"
    created = project / "Assets/created.asset"
    reopened = _interrupt(tmp_path, cid, "Assets/created.asset")
    assert not created.exists() and target.read_bytes() == b"agent"
    preview = reopened.checkpoint_recovery.preview_restore_checkpoint({"checkpointId": cid})
    assert preview["alreadyRestoredFiles"] == ["Assets/created.asset"]
    for extra in ({}, {"restoreMode": "history"},
                  {"restoreResume": preview["restoreResume"], "_vrcforge_incident_restore_auto": True},
                  {"checkpointId": preview["restoreResume"]["safetyCheckpointId"], "restoreMode": "history"}):
        rejected = reopened.checkpoint_recovery.restore_checkpoint({"checkpointId": cid, **extra})
        assert not rejected["ok"] and not rejected["mutationStarted"]
    reopened = _interrupt(tmp_path, cid, "Assets/target.asset")
    check = restore_editor(reopened.checkpoint_recovery)
    assert not target.exists()
    unrelated = project / "Assets/.vrcforge-restore-user.tmp"
    unrelated.write_bytes(b"user")
    first = _request(reopened, cid)
    duplicate = _request(reopened, cid)
    assert not target.exists()
    result = _apply(reopened, first)["result"]
    check(result)
    assert result["restoredFiles"] == ["Assets/target.asset"]
    assert target.read_bytes() == b"original" and not created.exists()
    assert list(target.parent.glob("*.tmp")) == [unrelated]
    target.write_bytes(b"agent")
    repeated = _apply(reopened, duplicate)
    assert not repeated.get("result", {}).get("mutationStarted")
    assert target.read_bytes() == b"agent" and unrelated.read_bytes() == b"user"
    undone = _apply(reopened, _request(reopened, result["restoreSafetyCheckpointId"]))["result"]
    assert undone["ok"] and created.read_bytes() == b"created"


@pytest.mark.parametrize("name, scratch", [
    pytest.param("Assets/target.asset", None, id="target"),
    pytest.param("Assets/target.asset", "stage", id="scratch"),
    pytest.param("Assets/created.asset", "backup", id="moved"),
])
def test_interrupted_restore_preserves_unknown_files(tmp_path, name, scratch):
    project, cid = _edit(tmp_path, False)
    reopened = _interrupt(tmp_path, cid, "Assets/created.asset")
    approval = _request(reopened, cid)
    target = project / name
    # The same temporary pattern also matches the renewable empty reservation.
    row = reopened.checkpoint_recovery._load_checkpoint(cid)["restorePublication"]["files"][name]
    changed = target.with_name(row[scratch]) if scratch else target
    assert changed.is_file()
    changed.write_bytes(b"user")
    before = {p: p.read_bytes() for p in target.parent.iterdir()}
    result = _apply(reopened, approval)["result"]
    assert not result["ok"] and result["conflicts"] and not result["mutationStarted"]
    assert result["conflicts"][0]["path"] == name
    assert {p: p.read_bytes() for p in target.parent.iterdir()} == before


def test_interrupted_restore_preserves_reservation_occupied_after_preview(tmp_path):
    project, cid = _edit(tmp_path, False)
    reopened = _interrupt(tmp_path, cid, "Assets/created.asset")
    approval = _request(reopened, cid)
    target = project / "Assets/target.asset"
    files = reopened.checkpoint_recovery._load_checkpoint(cid)["restorePublication"]["files"]
    reservation = target.with_name(files["Assets/target.asset"]["backup"])
    assert reservation.read_bytes() == b""
    reservation.write_bytes(b"user")
    result = _apply(reopened, approval)["result"]
    assert result["ok"] and result["committed"], result
    assert target.read_bytes() == b"original" and not (project / "Assets/created.asset").exists()
    assert reservation.read_bytes() == b"user"
    assert list(target.parent.glob(".vrcforge-restore-*.tmp")) == [reservation]


@pytest.mark.parametrize("operation", [
    None, {"terminal": False}, {"terminal": True},
    {"terminal": True, "missingCoreExecutionId": True},
    {"terminal": True, "executionId": "original-core-id"},
])
def test_unfinished_transaction_blocks_other_checkpoint_on_same_project(tmp_path, operation):
    project, cid = _edit(tmp_path, False)
    owner = _gateway(tmp_path).checkpoint_recovery
    row = {"id": "unsettled", "targetTool": "vrcforge_execute_transaction", "status": "unknown",
           "checkpointId": "different", "projectRoot": str(project)}
    if operation:
        row["transactionOperation"] = operation
    owner._append_apply_recovery_entry(row)
    params = {"checkpointId": cid}
    assert owner.preview_restore_checkpoint(params)["ok"]
    result = owner.restore_checkpoint(params)
    if operation and operation.get("executionId") and operation["terminal"]:
        assert result["ok"]
    else:
        assert not result["ok"] and not result["mutationStarted"]
        assert result["recoveryId"] == row["id"]
        assert (project / "Assets/target.asset").read_bytes() == b"agent"


def test_transaction_conflict_preserves_the_entire_approved_group(tmp_path):
    from backend.unity.transaction_contract import NAME

    project, cid = _edit(tmp_path, False)
    gateway = _gateway(tmp_path)
    owner = gateway.checkpoint_recovery
    checkpoint = owner._load_checkpoint(cid)
    owner._append_checkpoint({**checkpoint, "targetTool": NAME})
    approval = _request(gateway, cid)
    (project / "Assets/target.asset").write_bytes(b"user")
    result = _apply(gateway, approval)["result"]
    assert not result["ok"] and not result["mutationStarted"]
    assert result["conflicts"][0]["path"] == "Assets/target.asset"
    assert (project / "Assets/created.asset").read_bytes() == b"created"
    assert (project / "Assets/target.asset").read_bytes() == b"user"


def test_missing_existing_file_witness_does_not_transfer_ownership(tmp_path):
    project, cid = _edit(tmp_path, True)
    gateway = _gateway(tmp_path)
    owner = gateway.checkpoint_recovery
    approval = _request(gateway, cid)
    checkpoint = owner._load_checkpoint(cid)
    checkpoint.pop("existingAssetPostState")
    owner._append_checkpoint(checkpoint)
    target = project / "Assets/target.asset"
    target.write_bytes(b"user")
    result = _apply(gateway, approval)["result"]
    assert not result["ok"] and result["errorCode"] == "checkpoint_ownership_unknown"
    assert not result["mutationStarted"]
    assert target.read_bytes() == b"user"
    assert (project / "Assets/created.asset").read_bytes() == b"created"


@pytest.mark.parametrize("resume,occupied", [(False, True), (True, False), (True, True)])
def test_concurrent_edit_at_claim_is_never_overwritten(tmp_path, monkeypatch, resume, occupied):
    project, cid = _edit(tmp_path, False)
    gateway = _interrupt(tmp_path, cid, "Assets/created.asset") if resume else _gateway(tmp_path)
    target = project / "Assets/target.asset"
    approval = _request(gateway, cid)
    rename = os.replace
    moved = []

    def concurrent_write(source, destination, *args, **kwargs):
        if source != target:
            return rename(source, destination, *args, **kwargs)
        target.write_bytes(b"user")
        rename(source, destination, *args, **kwargs)
        moved.append(destination)
        if occupied:
            target.write_bytes(b"another writer")

    monkeypatch.setattr(os, "replace", concurrent_write)
    result = _apply(gateway, approval)["result"]
    assert not result["ok"] and len(moved) == 1
    if occupied:
        assert target.read_bytes() == b"another writer"
        assert moved[0].read_bytes() == b"user"
    else:
        assert target.read_bytes() == b"user"
    preview = gateway.checkpoint_recovery.preview_restore_checkpoint({"checkpointId": cid})
    assert not preview["ok"] and preview["conflicts"]
