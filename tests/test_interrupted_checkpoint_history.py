"""Exercise recovery from a process lost between a disk write and its receipt."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import AsyncMock

from backend.application.recoveries import request_interrupted_recovery_restore
from backend.host.gateway import AgentGateway
from tests.test_checkpoint_restore_resume import restore_editor
from tests.test_checkpoint_write_completion import _write
from tests.test_operation_first_original_checkpoint import _unity_project


def _crash_after_write(root):
    project, gateway = _unity_project(root)
    (project / "Assets/target.asset").write_bytes(b"before")
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}

    def interrupted(path):
        path.write_bytes(b"interrupted")
        os._exit(37)

    _write(project, gateway, interrupted)


def test_crash_reminder_previews_history_and_requires_approval_before_replacing_later_files(tmp_path, restore_editor):
    script = ("from tests.test_interrupted_checkpoint_history import _crash_after_write; "
              "import sys; from pathlib import Path; _crash_after_write(Path(sys.argv[1]))")
    child = subprocess.run([sys.executable, "-c", script, str(tmp_path)], cwd=Path(__file__).resolve().parents[1],
                           capture_output=True, text=True, timeout=30)
    assert child.returncode == 37, child.stdout + child.stderr
    target = tmp_path / "Unity/Assets/target.asset"
    assert target.read_bytes() == b"interrupted"
    target.write_bytes(b"later")
    added = target.with_name("added.asset")
    added.write_bytes(b"new")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    recovery = gateway.checkpoint_recovery
    check = restore_editor(recovery)
    service = gateway.approval_transactions
    service.register_write_handler("vrcforge_restore_checkpoint", "Restore in the test project.", "high",
                                   recovery.restore_checkpoint)
    incident, = recovery.list_interrupted_apply_recoveries()["recoveries"]
    preview = recovery.preview_interrupted_apply_recovery({"recoveryId": incident["id"]})
    impact = preview["checkpointPreview"]
    assert impact["ok"] and impact["checkpoint"]["restoreMode"] == "history", impact
    assert set(impact["changedFiles"]) == {"M\tAssets/target.asset", "A\tAssets/added.asset"}
    assert preview["restoreRequest"]["arguments"]["restoreMode"] == "history"
    request = asyncio.run(request_interrupted_recovery_restore(
        incident["id"], preview_recovery=recovery.preview_interrupted_apply_recovery,
        create_apply_request=service.create_apply_request, list_approvals=lambda: [],
        display_approval=dict, broadcast=AsyncMock(),
    ))
    approval = request["approval"]
    assert approval["status"] == "pending" and approval["arguments"]["restoreMode"] == "history"
    assert target.read_bytes() == b"later" and added.read_bytes() == b"new"
    service.approve(approval["id"])
    applied = service.apply_approved({"approval_id": approval["id"]})
    check(applied["result"])
    assert target.read_bytes() == b"before" and not added.exists()
