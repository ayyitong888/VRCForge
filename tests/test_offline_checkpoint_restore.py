"""Exercise the approved archive path with synthetic editor occupancy and a temporary archive."""
import pytest

from backend.application.approvals import public_approval_http_payload
from backend.approval.snapshot_store import SnapshotArchive
from backend.workspace import processes
from tests.test_checkpoint_restore_safety import _edit, _files
from tests.test_checkpoint_write_completion import project_gateway


@pytest.fixture
def archive(project_gateway, monkeypatch):
    project, gateway = project_gateway
    cid = _edit(project, gateway)
    owner = gateway.checkpoint_recovery
    gateway.approval_transactions.register_write_handler(
        "vrcforge_restore_checkpoint", "Restore", "high", owner.restore_checkpoint,
        request_preparer=owner.prepare_restore_approval,
    )
    requests = []

    def unavailable(*args, **kwargs):
        requests.append("core")
        return {"ok": False, "error": "Core unreachable"}

    owner.checkpoint_restore_prepare_handler = unavailable
    owner.checkpoint_restore_handler = unavailable
    monkeypatch.setattr(processes, "project_editor_state", lambda root: "absent")
    return gateway, project, {"checkpointId": cid, "projectRoot": str(project)}, requests


def _approved(gateway, args):
    service = gateway.approval_transactions
    preview = gateway.checkpoint_recovery.preview_restore_checkpoint(args)
    assert preview["ok"], preview
    request = service.create_apply_request({
        "target_tool": "vrcforge_restore_checkpoint", "reason": "Restore the reviewed files",
        "arguments": args, "preview": preview,
    })
    approval = request["approval"]
    assert approval["requiresExplicitApproval"]
    service.approve(approval["id"])
    return service.apply_approved({"approval_id": approval["id"]})


@pytest.mark.parametrize("history", [False, True])
def test_explicit_disk_restore_verifies_archive_and_reports_unconfirmed_unity(archive, history):
    gateway, project, args, requests = archive
    if history:
        args["restoreMode"] = "history"
        (project / "Assets/target.asset").write_bytes(b"damaged")
        (project / "Assets/later.asset").write_bytes(b"later")
    before = _files(project)
    execution = _approved(gateway, args)
    assert not requests, execution.get("error")
    assert _files(project) == {"target.asset": b"original", "untouched.asset": b"unchanged", "deleted.asset": b"deleted"}
    result = execution["result"]
    assert result["diskRestored"] and result["diskVerified"] and result["unityReloadPending"]
    assert result["status"] == "pending" and not result["restored"] and not result.get("recoveryVerified")
    assert result["committed"] and result["unityReload"]["reason"] == "editor_offline"
    backup = result["safetyBackup"]
    assert backup["id"] != args["checkpointId"] and backup["safetyBackupForCheckpointId"] == args["checkpointId"]
    with SnapshotArchive(backup["archivePath"]) as snapshot:
        for name, content in before.items():
            if name != "untouched.asset":
                assert snapshot.read("Assets/" + name) == content
    public = public_approval_http_payload({"execution": execution})["execution"]["result"]
    assert public["diskRestored"] and public["unityReloadPending"] and public["message"] == result["message"]


@pytest.mark.parametrize("state", ["running", "unknown"])
def test_unreachable_core_is_not_proof_of_no_editor(archive, monkeypatch, state):
    gateway, project, args, requests = archive
    before = _files(project)
    monkeypatch.setattr(processes, "project_editor_state", lambda root: state)
    result = _approved(gateway, {**args, "restoreMode": "history"})
    assert requests and not result["result"]["ok"]
    assert _files(project) == before


def test_untrusted_offline_flags_cannot_replace_explicit_approval(archive):
    gateway, project, args, requests = archive
    before = _files(project)
    result = gateway.checkpoint_recovery.restore_checkpoint({**args, "offline": True, "approved": True})
    assert requests and not result["ok"]
    assert _files(project) == before


def test_incomplete_occupancy_and_missing_core_hooks_do_not_allow_disk_only_restore(archive, monkeypatch):
    gateway, project, args, _ = archive
    before = _files(project)
    monkeypatch.setattr(processes, "project_editor_state", lambda root: "unknown")
    owner = gateway.checkpoint_recovery
    owner.checkpoint_restore_prepare_handler = owner.checkpoint_restore_handler = None
    execution = _approved(gateway, {**args, "restoreMode": "history"})
    assert _files(project) == before
    assert execution["result"]["status"] == "restore_prepare_failed"


def test_unity_files_in_shell_archive_use_same_offline_approval(archive):
    from tests.test_shell_operation_checkpoint import _checkpoint

    gateway, project, _, requests = archive
    path = project / "Assets/script.cs"
    path.write_bytes(b"before")
    checkpoint = _checkpoint(gateway, project)
    path.write_bytes(b"changed")
    gateway.checkpoint_recovery.settle_shell_operation_checkpoint(checkpoint)
    result = _approved(gateway, {"checkpointId": checkpoint["id"], "projectRoot": str(project)})["result"]
    assert not requests and path.read_bytes() == b"before"
    assert result["diskRestored"] and result["unityReloadPending"]
    with SnapshotArchive(result["safetyBackup"]["archivePath"]) as backup:
        assert backup.read("before/Assets/script.cs") == b"changed"


def test_editor_opened_during_staging_aborts_before_rename(archive, monkeypatch):
    gateway, project, args, requests = archive
    before = _files(project)
    state = iter(["absent", "running"])
    monkeypatch.setattr(processes, "project_editor_state", lambda root: next(state, "running"))
    execution = _approved(gateway, {**args, "restoreMode": "history"})
    assert not requests and not execution["result"]["ok"]
    assert _files(project) == before
