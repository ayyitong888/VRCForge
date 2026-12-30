"""A process exit between the disk write and its receipt must not imply ownership."""

import os
from dataclasses import replace
from pathlib import Path
import subprocess
import sys

import pytest

from backend.host.gateway import AgentGateway
from tests.test_interrupted_apply_recovery import create_unity_project


def _interrupt(root: Path, kind: str):
    project = create_unity_project(root)
    gateway = AgentGateway(root / "config.json", root / "audit")
    service = gateway.approval_transactions

    def write(_, **kwargs):
        (project / "Assets/existing.txt").write_bytes(b"unfinished")
        (project / "Assets/new.asset").write_bytes(b"new")
        os._exit(23)  # The isolated process never runs the handler's finally block.

    tool = "vrcforge_interrupted_write"
    if kind == "shell":
        service._ports = replace(service._ports, shell_execute_payload=write)
        gateway.register_tool(tool, "Request a supervised shell write.", "write", lambda args: gateway.shell.execute({
            **args, "command": "python writer.py", "workspace_root": str(project), "cwd": str(project),
            "_trusted_owner_id": "fixture", "session_id": "test", "turn_id": "turn",
        }, unity_project_access=True, bound_project_root=project), write=True)
    else:
        prepare = lambda *_: {"ok": True, "assetFootprint": {
            "schema": "vrcforge.asset_checkpoint_footprint.v1", "archiveFiles": ["Assets/existing.txt"],
            "archiveAbsentFiles": ["Assets/new.asset"], "archiveAbsentDirectories": []}}
        service.register_write_handler(tool, "Interrupt one isolated write", "low", write,
                                       checkpoint_prepare_handler=prepare)
    receipt = service._execute_write_request(tool, {"projectRoot": str(project)}, "fixture")
    assert receipt.get("approvalId"), receipt
    service.approve(receipt["approvalId"])
    service.apply_approved({"approval_id": receipt["approvalId"]})


@pytest.mark.parametrize("kind", ["exact", "shell"])
def test_crash_allows_only_explicit_history_over_the_recorded_scope(tmp_path, kind):
    child = subprocess.run(
        [sys.executable, "-c", "from tests.test_checkpoint_crash_recovery import _interrupt, Path, sys; "
         "_interrupt(Path(sys.argv[1]), sys.argv[2])", str(tmp_path), kind],
        cwd=Path(__file__).resolve().parents[1], timeout=45,
    )
    assert child.returncode == 23
    project = tmp_path / "UnityProject"
    later = project / "Assets/later.asset"
    later.write_bytes(b"user")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    owner = gateway.checkpoint_recovery
    checkpoint, = owner.list_checkpoints()["checkpoints"]
    item, = owner.checkpoint_archive_usage()["archives"]
    assert item["autoCleanupProtected"] and item["protected"]
    assert item["protectionReason"] == "active_recovery"
    assert owner.delete_checkpoint_archives([checkpoint["id"]])["deletedCount"] == 0
    params = {"checkpointId": checkpoint["id"]}
    assert owner.restore_checkpoint(params)["errorCode"] == "checkpoint_ownership_unknown"
    history = {**params, "restoreMode": "history"}
    assert not owner.restore_checkpoint({**history, "_vrcforge_incident_restore_auto": True})["ok"]
    assert (project / "Assets/existing.txt").read_bytes() == b"unfinished"
    preview = owner.preview_restore_checkpoint(history)
    assert preview["ok"] and preview["checkpoint"]["restoreMode"] == "history", preview
    recovery, = owner.list_interrupted_apply_recoveries()["recoveries"]
    reminder = owner.preview_interrupted_apply_recovery({"recoveryId": recovery["id"]})
    assert reminder["checkpointPreview"]["ok"] and reminder["restoreRequest"]["arguments"]["restoreMode"] == "history"
    restored = owner.restore_checkpoint(history)
    assert restored["ok"], restored
    assert (project / "Assets/existing.txt").read_bytes() == b"before"
    assert not (project / "Assets/new.asset").exists()
    assert later.exists() == (kind == "exact")
    recovered = owner.restore_checkpoint({"checkpointId": restored["restoreSafetyCheckpointId"]})
    assert recovered["ok"], recovered
    assert (project / "Assets/existing.txt").read_bytes() == b"unfinished"
    assert (project / "Assets/new.asset").read_bytes() == b"new"
    assert later.read_bytes() == b"user"
