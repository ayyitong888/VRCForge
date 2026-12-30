"""Exercise persisted restore boundaries with files only, without interrupting a process."""
import os
import tempfile
from pathlib import Path

import pytest

from backend.approval import restore_publication, restore_safety, snapshot_lifecycle
from backend.approval.snapshot_store import SnapshotArchive
from tests.test_checkpoint_restore_resume import _apply, _edit, _gateway, _request


@pytest.fixture(autouse=True)
def _isolated_occupancy(monkeypatch):
    monkeypatch.setattr("backend.workspace.processes.project_editor_state", lambda root: "absent")


def _pending(root, *, exact=False):
    project, cid = _edit(root, exact)
    gateway = _gateway(root)
    owner = gateway.checkpoint_recovery
    checkpoint = owner._load_checkpoint(cid)
    target = project / "Assets/target.asset"

    def reserve():
        fd, name = tempfile.mkstemp(prefix=".vrcforge-restore-", suffix=".tmp", dir=target.parent)
        os.close(fd)
        return Path(name)

    stage, backup, created_backup = reserve(), reserve(), reserve()
    records = [{"name": "Assets/created.asset", "stage": None, "backup": created_backup,
                "target": target.with_name("created.asset")},
               {"name": "Assets/target.asset", "stage": stage, "backup": backup, "target": target}]
    safety = {}
    expected = restore_safety.start_backup(owner, checkpoint, [r["name"] for r in records], safety)
    with SnapshotArchive(checkpoint["archivePath"]) as archive:
        stage.write_bytes(archive.read("Assets/target.asset"))
        restore_publication.begin(owner, checkpoint, safety, records, expected, archive)
    records[0]["target"].replace(created_backup)
    return gateway, cid, target, stage, backup, created_backup


@pytest.mark.parametrize("foreign", [False, True])
def test_replace_lost_placeholder_before_claim(tmp_path, foreign):
    gateway, cid, target, stage, backup, moved = _pending(tmp_path)
    backup.unlink()
    if foreign:
        backup.write_bytes(b"third party")
    approval = _request(gateway, cid)
    assert target.read_bytes() == b"agent" and backup.exists() == foreign
    result = _apply(gateway, approval)["result"]
    assert result["ok"] and target.read_bytes() == b"original"
    assert result["diskVerified"] and result["unityReloadPending"]
    assert not moved.exists() and not stage.exists()
    if foreign:
        assert backup.read_bytes() == b"third party"
    assert "restorePublication" not in gateway.checkpoint_recovery._load_checkpoint(cid)


def _history(gateway, cid):
    params = {"checkpointId": cid, "restoreMode": "history"}
    preview = gateway.checkpoint_recovery.preview_restore_checkpoint(params)
    assert preview["ok"], preview
    request = gateway.approval_transactions.create_apply_request({
        "target_tool": "vrcforge_restore_checkpoint", "reason": "Replace from the original archive",
        "arguments": {**params, "projectRoot": preview["checkpoint"]["projectRoot"]}, "preview": preview,
    })
    assert request["status"] == "pending" and request["approval"]["requiresExplicitApproval"]
    return preview, request["approval"]["id"]


@pytest.mark.parametrize("exact", [False, True])
def test_history_uses_source_and_backs_up_damaged_state(tmp_path, exact):
    gateway, cid, target, stage, backup, moved = _pending(tmp_path, exact=exact)
    owner = gateway.checkpoint_recovery
    target.write_bytes(b"damaged")
    stage.write_bytes(b"untrusted")
    other = target.with_name(".vrcforge-restore-unrelated.tmp")
    other.write_bytes(b"third party")
    later = target.with_name("later.asset")
    later.write_bytes(b"later")
    assert not owner.preview_restore_checkpoint({"checkpointId": cid})["ok"]
    preview, approval = _history(gateway, cid)
    assert "M\tAssets/target.asset" in preview["changedFiles"]
    assert not any(".vrcforge-restore-" in name for name in preview["changedFiles"])
    assert not owner.restore_checkpoint({"checkpointId": cid, "restoreMode": "history",
                                         "restoreResume": preview["restoreResume"]})["ok"]
    assert target.read_bytes() == b"damaged" and moved.exists()
    result = _apply(gateway, approval)["result"]
    assert result["ok"] and target.read_bytes() == b"original", result
    assert result["diskVerified"] and result["unityReloadPending"]
    assert later.exists() == exact
    assert other.read_bytes() == b"third party" and stage.read_bytes() == b"untrusted"
    assert not backup.exists() and not moved.exists()
    settled = owner._load_checkpoint(cid)
    assert "restorePublication" not in settled and settled.get("restoreMode") != "history"
    with SnapshotArchive(result["safetyBackup"]["archivePath"]) as archive:
        assert archive.read("Assets/target.asset") == b"damaged"


def test_sweep_with_older_inventory_preserves_published_history_backup(tmp_path):
    gateway, cid, target, *_ = _pending(tmp_path)
    target.write_bytes(b"damaged")
    target.with_name("later.asset").write_bytes(b"later")
    _, approval = _history(gateway, cid)
    # An earlier gateway's timer took its inventory before the new backup was published.
    root = gateway.checkpoint_recovery.checkpoint_store_dir
    rows = snapshot_lifecycle.archive_files(root)
    result = _apply(gateway, approval)["result"]
    assert result["ok"], result
    snapshot_lifecycle.sweep(root, rows, lambda: False)
    with SnapshotArchive(result["safetyBackup"]["archivePath"]) as archive:
        assert archive.read("Assets/target.asset") == b"damaged"
        assert archive.read("Assets/later.asset") == b"later"


@pytest.mark.parametrize("action", ["prune", "delete"])
def test_release_preserves_blob_reused_by_new_history_backup(tmp_path, monkeypatch, action):
    maintenance = _gateway(tmp_path).checkpoint_recovery
    monkeypatch.setattr(type(maintenance), "schedule_archive_prune", lambda self: None)
    gateway, cid, target, *_ = _pending(tmp_path)
    owner = gateway.checkpoint_recovery
    damaged = os.urandom(1_100_000)
    target.write_bytes(damaged)
    old = {}
    restore_safety.start_backup(owner, owner._load_checkpoint(cid), ["Assets/target.asset"], old)
    _, approval = _history(gateway, cid)
    inventory = snapshot_lifecycle.archive_files
    backup = {}

    def publish_after_inventory(root):
        rows = inventory(root)
        if not backup:
            result = _apply(gateway, approval)["result"]
            assert result["ok"], result
            backup.update(result["safetyBackup"])
        return rows

    monkeypatch.setattr(snapshot_lifecycle, "archive_files", publish_after_inventory)
    if action == "prune":
        receipt = maintenance.prune_checkpoint_archives(max_size_mb=1, headroom=True)
    else:
        receipt = maintenance.delete_checkpoint_archives([old["id"]])
    assert old["id"] in {row["checkpointId"] for row in receipt["deleted"]}
    with SnapshotArchive(backup["archivePath"]) as archive:
        assert archive.read("Assets/target.asset") == damaged


@pytest.mark.parametrize("interrupted", [False, True])
def test_history_approval_cannot_replace_new_edit(tmp_path, interrupted):
    if interrupted:
        gateway, cid, target, stage, backup, moved = _pending(tmp_path)
        stage.unlink()
    else:
        project, cid = _edit(tmp_path, False)
        gateway, target = _gateway(tmp_path), project / "Assets/target.asset"
    _, approval = _history(gateway, cid)
    target.write_bytes(b"external edit")
    result = _apply(gateway, approval)["result"]
    assert not result["ok"] and result["mutationStarted"] is False
    assert target.read_bytes() == b"external edit"
    if interrupted:
        assert moved.exists() and backup.exists()


def test_history_approval_rebuilds_untrusted_preview(tmp_path):
    project, cid = _edit(tmp_path, False)
    owner = _gateway(tmp_path).checkpoint_recovery
    other = project / "Assets/.vrcforge-restore-foreign.tmp"
    other.write_bytes(b"user")
    params = {"checkpointId": cid, "restoreMode": "history"}
    _, card = owner.prepare_restore_approval(params, {"description": "review", "checkpointPreview": {"changedFiles": []}})
    assert card["description"] == "review"
    assert card["changedFiles"] == card["checkpointPreview"]["changedFiles"]
    assert set(card["changedFiles"]) == {"M\tAssets/target.asset", "A\tAssets/created.asset"}
    assert other.read_bytes() == b"user"
