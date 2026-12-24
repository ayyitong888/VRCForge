"""Back up exactly what an approved restore will replace, including absence."""

import hashlib
from pathlib import Path

import pytest

from backend.approval.snapshot_store import SnapshotArchive
from backend.host.gateway import AgentGateway
from tests.test_checkpoint_write_completion import _write, project_gateway


def _edit(project, gateway):
    assets = project / "Assets"
    (assets / "deleted.asset").write_bytes(b"deleted")
    (assets / "untouched.asset").write_bytes(b"unchanged")

    def write(path):
        path.write_bytes(b"agent")
        (assets / "created.asset").write_bytes(b"created")
        (assets / "deleted.asset").unlink()
        return {"ok": True, "committed": True, "changed": True, "readbackVerified": True, "readback": {"saved": True}}

    receipt, checkpoint = _write(project, gateway, write)
    assert receipt["status"] == "done", receipt
    return checkpoint["id"]


def _files(project):
    return {path.name: path.read_bytes() for path in (project / "Assets").iterdir()}


@pytest.mark.parametrize("mode", ["operation", "history"])
def test_restore_preserves_replaced_bytes_and_absence_across_restart(project_gateway, tmp_path, mode):
    project, gateway = project_gateway
    cid = _edit(project, gateway)
    assets = project / "Assets"
    (assets / "later.asset").write_bytes(b"later")
    (assets / "target.asset").write_bytes(b"user")
    before = _files(project)
    owner = gateway.checkpoint_recovery
    request = {"checkpointId": cid, "restoreMode": mode}
    assert owner.preview_restore_checkpoint(request)["ok"]
    assert len(owner.list_checkpoints()["checkpoints"]) == 1
    result = owner.restore_checkpoint(request)
    assert result["ok"], result
    backup = result["safetyBackup"]
    assert backup["safetyBackupForCheckpointId"] == cid
    assert backup["id"] != cid
    assert owner._load_checkpoint(backup["id"])["status"] == "ready"
    overwritten = {"Assets/created.asset"}
    assert (assets / "deleted.asset").read_bytes() == b"deleted"
    if mode == "operation":
        assert (assets / "target.asset").read_bytes() == b"user"
        assert (assets / "later.asset").read_bytes() == b"later"
        assert result["partialRestore"]
    else:
        overwritten.update({"Assets/target.asset", "Assets/later.asset"})
        assert (assets / "target.asset").read_bytes() == b"original"
        assert not (assets / "later.asset").exists()
    with SnapshotArchive(backup["archivePath"]) as snapshot:
        assert {name: snapshot.read(name) for name in snapshot.namelist()} == {
            name: before[Path(name).name] for name in overwritten
        }
    (assets / "untouched.asset").write_bytes(b"edited after restore")
    reopened = AgentGateway(tmp_path / "config.json", tmp_path / "audit").checkpoint_recovery
    undone = reopened.restore_checkpoint({"checkpointId": backup["id"]})
    assert undone["ok"], undone
    assert _files(project) == {**before, "untouched.asset": b"edited after restore"}


@pytest.mark.parametrize("mode", ["operation", "history"])
def test_backup_failure_aborts_before_publication(project_gateway, monkeypatch, mode):
    project, gateway = project_gateway
    cid = _edit(project, gateway)
    original = _files(project)

    def no_space(*args, **kwargs):
        raise OSError("no space left for backup")

    monkeypatch.setattr(SnapshotArchive, "add_file", no_space)
    owner = gateway.checkpoint_recovery
    result = owner.restore_checkpoint({"checkpointId": cid, "restoreMode": mode})
    assert not result["ok"] and result["status"] == "restore_safety_backup_failed", result
    assert result["mutationStarted"] is False
    assert _files(project) == original
    assert owner.preview_restore_checkpoint({"checkpointId": cid})["ok"]


def test_history_approval_discloses_deletion_before_applying(project_gateway):
    project, gateway = project_gateway
    cid = _edit(project, gateway)
    service = gateway.approval_transactions
    service.register_write_handler("vrcforge_restore_checkpoint", "Restore", "high",
                                   gateway.checkpoint_recovery.restore_checkpoint)
    request = service._execute_write_request("vrcforge_restore_checkpoint", {
        "checkpointId": cid, "restoreMode": "history", "projectRoot": str(project),
    }, "fixture")
    assert request["status"] == "awaiting_approval"
    approval = next(item for item in service.list_approvals() if item["id"] == request["approvalId"])
    assert approval["requiresExplicitApproval"]
    warning = approval["explicitApprovalReason"].lower()
    assert "overwrite" in warning and "delete" in warning
    assert (project / "Assets/created.asset").exists()
    service.approve(approval["id"])
    result = service.apply_approved({"approval_id": approval["id"]})
    assert result["result"]["safetyBackup"]["safetyBackupForCheckpointId"] == cid
    assert not (project / "Assets/created.asset").exists()


@pytest.mark.parametrize("later", [None, b'{"chats":[{"id":"later"}]}'])
def test_project_chat_restore_can_recover_the_previous_store_or_its_absence(project_gateway, later):
    from backend.sessions.project_index import normalize_chat_project_key
    from backend.sessions.repair import repair_project_chat_store_sync

    project, gateway = project_gateway
    store = project / ".vrcforge/chat-transcripts.json"
    store.parent.mkdir(exist_ok=True)
    original = b'{"chats":['
    store.write_bytes(original)
    tool = "vrcforge_repair_project_chat_store"
    service = gateway.approval_transactions
    owner = gateway.checkpoint_recovery
    service.register_write_handler(tool, "Repair chat", "medium", repair_project_chat_store_sync,
                                   external_mcp_capability="digest_bound_chat_store_repair_v1")
    key = normalize_chat_project_key(str(project))
    request = service._execute_write_request(tool, {
        "projectRoot": str(project), "projectPath": str(project),
        "expectedDigest": hashlib.sha256(original).hexdigest(),
        "storeId": "session.chat.project." + hashlib.sha256(key.encode()).hexdigest()[:16],
    }, "fixture")
    service.approve(request["approvalId"])
    receipt = service.apply_approved({"approval_id": request["approvalId"]})
    assert receipt["status"] == "done" and not store.exists(), receipt
    if later is not None:
        store.write_bytes(later)
    restored = owner.restore_checkpoint({"checkpointId": receipt["checkpoint"]["id"]})
    assert restored["ok"] and store.read_bytes() == original
    undone = owner.restore_checkpoint({"checkpointId": restored["safetyBackup"]["id"]})
    assert undone["ok"], undone
    assert (store.read_bytes() if store.exists() else None) == later
