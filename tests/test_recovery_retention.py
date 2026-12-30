"""Restart after a real process exit and run storage maintenance before recovery."""
import os
from pathlib import Path
from random import Random
import subprocess
import sys
from unittest.mock import patch

import pytest

from backend.approval.snapshot_store import SnapshotArchive
from backend.common.values import utc_now_iso
from backend.unity.transaction_contract import NAME
from tests.test_checkpoint_restore_publication import _history
from tests.test_checkpoint_restore_resume import _apply, _gateway, _request
from tests.test_checkpoint_write_completion import _write
from tests.test_interrupted_apply_recovery import create_unity_project


FILE = "Assets/target.asset"
ORIGINAL = Random(3).randbytes(400)
LARGE = Random(5).randbytes(1_200_000)


def _interrupt(root, case):
    project = create_unity_project(root)
    target = project / FILE
    gateway = _gateway(root)
    owner = gateway.checkpoint_recovery
    if case == "transaction":
        target.write_bytes(Random(3).randbytes(1_200_000))
        identity = dict(projectRoot=str(project), targetTool=NAME, executionId="host-1", approvalId="original")
        source = owner._create_archive_checkpoint(project, {
            **identity, "id": "ckpt_exact", "createdAt": utc_now_iso(),
            "assetFootprint": {"schema": "vrcforge.asset_checkpoint_footprint.v1"},
            "archiveFiles": [FILE], "archiveAbsentFiles": [], "archiveAbsentDirectories": [],
        })
        assert source["ok"], source
        owner._append_apply_recovery_entry({
            **identity, "id": "incident", "status": "applying", "checkpointId": source["id"],
            "checkpoint": source, "transactionOperation": {
                "executionId": "core-1", "terminal": False, "steps": [],
                "scope": {"project": str(project), "existing": [FILE], "absent": [], "directories": []},
            },
        })
        target.write_bytes(b"partial write")
        os._exit(23)

    target.write_bytes(ORIGINAL)

    def write(path):
        path.write_bytes(LARGE)
        return {"ok": True, "committed": True, "changed": True, "verified": True,
                "status": "completed", "readbackVerified": True, "readback": {"saved": True}}

    receipt, source = _write(project, gateway, write)
    assert receipt["status"] == "done", receipt
    approval = _request(gateway, source["id"])
    replace = os.replace

    def cut(src, dst, *args, **kwargs):
        replace(src, dst, *args, **kwargs)
        if Path(src) == target and Path(dst).name.startswith(".vrcforge-restore-"):
            os._exit(23)

    with patch("os.replace", cut), patch("backend.workspace.processes.project_editor_state", return_value="absent"):
        raise AssertionError(_apply(gateway, approval))


@pytest.mark.parametrize("case", ["undo", "transaction"])
@pytest.mark.parametrize("action", ["prune", "delete"])
def test_restart_keeps_recovery_archives_before_restore(tmp_path, monkeypatch, case, action):
    child = subprocess.run(
        [sys.executable, "-c", "from tests.test_recovery_retention import _interrupt, Path, sys; "
         "_interrupt(Path(sys.argv[1]), sys.argv[2])", str(tmp_path), case],
        cwd=Path(__file__).resolve().parents[1], timeout=45,
    )
    assert child.returncode == 23
    monkeypatch.setattr("backend.workspace.processes.project_editor_state", lambda root: "absent")
    gateway = _gateway(tmp_path)
    owner = gateway.checkpoint_recovery
    target = tmp_path / "UnityProject" / FILE
    source, = [row for row in owner._read_checkpoint_entries(limit=None) if not row.get("safetyBackupForCheckpointId")]
    cid = source["id"]
    if case == "undo":
        assert not target.exists()
        dependency = source["restorePublication"]["safetyCheckpointId"]
        assert owner._load_checkpoint(dependency)["status"] == "pending_operation"
    else:
        dependency = cid
        assert "createdAssetPostState" not in source
    ids = {cid, dependency}
    if action == "prune":
        result = owner.prune_checkpoint_archives(max_size_mb=1, headroom=True)
        assert result["initialBytes"] - result["baselineBytes"] > 1024 * 1024
    else:
        result = owner.delete_checkpoint_archives(ids)
    assert result["deletedCount"] == 0, result
    listed = owner.list_checkpoints()
    assert ids <= {row["id"] for row in listed["checkpoints"] if Path(row["archivePath"]).is_file()}
    usage = owner.checkpoint_archive_usage()
    assert ids <= {row["checkpointId"] for row in usage["archives"]
                   if row["protected"] and row["autoCleanupProtected"] and row["protectionReason"] == "active_recovery"}
    assert owner.relocate_checkpoint_archives(str(tmp_path / "moved"))["code"] == "active_recovery"
    with SnapshotArchive(owner._load_checkpoint(dependency)["archivePath"]) as archive:
        expected = LARGE if case == "undo" else Random(3).randbytes(1_200_000)
        assert archive.read(FILE) == expected
    if case == "transaction":
        with patch("backend.approval.transaction_recovery.UnityMcpCoreClient", side_effect=OSError("offline")):
            checked = gateway.approval_transactions.recheck_apply_recovery("incident", pytest.fail)
        assert checked["recheck"]["status"] == "interrupted_unknown"
        preview, approval = _history(gateway, cid)
        assert preview["changedFiles"] == ["M\t" + FILE]
    else:
        preview = owner.preview_restore_checkpoint({"checkpointId": cid})
        assert preview["ok"] and preview["restoreResume"]["safetyCheckpointId"] == dependency
        approval = _request(gateway, cid)
    restored = _apply(gateway, approval)["result"]
    assert restored["ok"] and restored["diskVerified"] and restored["diskRestored"], restored
    assert target.read_bytes() == (ORIGINAL if case == "undo" else expected)
    if case == "undo":
        assert "restorePublication" not in owner._load_checkpoint(cid)
        assert owner.delete_checkpoint_archives([dependency])["deletedCount"] == 1
    else:
        assert restored["unityReloadPending"]
        assert owner.delete_checkpoint_archives([cid])["deletedCount"] == 0
