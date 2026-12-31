"""Run the real local Shell, Windows Job and approved operation checkpoint."""
from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from backend.tools.contracts import AgentGatewayError
from backend.host.gateway import AgentGateway

pytestmark = pytest.mark.skipif(os.name != "nt", reason="requires the Windows process Job owner")

_WRITER = """
import os
from pathlib import Path
import subprocess
import sys
import time

asset = Path("Assets/Probe.txt")
if len(sys.argv) > 1:
    Path("child-ready").write_text("ready", encoding="utf-8")
    for _ in range(350):
        if Path("allow-write").exists():
            asset.write_text("late-child-write", encoding="utf-8")
            break
        time.sleep(0.02)
else:
    asset.write_text(os.environ["VRCFORGE_FIXTURE_VALUE"], encoding="utf-8")
    subprocess.Popen([sys.executable, __file__, "child"], stdin=subprocess.DEVNULL,
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("fixture stdout", flush=True)
    print("fixture stderr", file=sys.stderr, flush=True)
"""
_INTERACTIVE = """
from pathlib import Path
print("interactive-ready", flush=True)
line = input()
Path("Assets/Probe.txt").write_text(line.split()[-1], encoding="utf-8")
"""
_OWNER = "fixture-shell-owner"


def _wait_for(predicate, seconds=6):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("Expected Shell lifecycle state was not reached.")


def _launch(tmp_path: Path, *, background: bool, pty: bool = False, full_permission: bool = False):
    project = tmp_path / "UnityProject"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True, exist_ok=True)
    asset = project / "Assets/Probe.txt"
    asset.write_text("before-operation", encoding="utf-8")
    writer = project / "writer.py"
    writer.write_text(_INTERACTIVE if pty else _WRITER, encoding="utf-8")
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    if full_permission:
        config = gateway.external_config.ensure_config()
        config.execution_mode = "roslyn_full_auto"
        config.roslyn_risk_acknowledged = True
        gateway.external_config.save_config(config)
    request = gateway.shell.execute({
        "command": subprocess.list2cmdline([sys.executable, str(writer)]),
        "cwd": str(project),
        "workspace_root": str(project),
        "projectRoot": str(project),
        "session_id": "fixture-session",
        "turn_id": "fixture-turn",
        "_trusted_owner_id": _OWNER,
        "background": background,
        "pty": pty,
        "yieldMs": 20,
        "env": {"VRCFORGE_FIXTURE_VALUE": "parent-write"},
        "timeout_seconds": 15,
    }, unity_project_access=True, bound_project_root=project, poll_on_yield=not background)
    approval_id = request["approvalId"]
    if full_permission:
        assert request["autoApproved"] is True
        receipt = request
    else:
        assert request["status"] == "pending_approval", request
        gateway.approval_transactions.approve(approval_id)
        receipt = gateway.approval_transactions.apply_approved({"approval_id": approval_id})
        assert "pollTarget" not in receipt
    assert receipt["status"] == "running", receipt
    assert receipt["checkpoint"]["status"] == "pending_shell"
    assert receipt["checkpoint"]["shellSessionId"] == receipt["sessionId"]
    return gateway, project, asset, approval_id, receipt


def _wait_for_parent_exit(gateway, project, receipt):
    def ended():
        launched = gateway.shell._sessions.control(
            {"action": "list"}, owner_id=_OWNER,
        )["sessions"]
        return next((row for row in launched if row["sessionId"] == receipt["sessionId"] and row["rootExited"]), None)

    _wait_for((project / "child-ready").is_file)
    active = _wait_for(ended)
    assert active["status"] == "running" and not active["processTreeIdle"]


def test_full_permission_nonzero_exit_returns_output_changes_and_checkpoint(tmp_path):
    project = tmp_path / "UnityProject"
    for name in ("Assets", "Packages", "ProjectSettings"):
        (project / name).mkdir(parents=True, exist_ok=True)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.execution_mode = "roslyn_full_auto"
    gateway.external_config.save_config(config)
    script = project / "fail.py"
    script.write_text("from pathlib import Path\nimport sys\n"
                      "Path('Assets/Probe.txt').write_text('partial', encoding='utf-8')\n"
                      "print('before failure')\nprint('reported error', file=sys.stderr)\nsys.exit(7)\n", encoding="utf-8")
    try:
        executed = gateway.shell.execute({"command": subprocess.list2cmdline([sys.executable, str(script)]),
                                         "cwd": str(project)}, bound_project_root=project)
        assert executed["autoApproved"] is True and executed["status"] == "failed"
        result = executed["result"]
        assert result["exitCode"] == 7
        assert "before failure" in result["stdout"] and "reported error" in result["stderr"]
        assert result["changedFiles"] == ["Assets/Probe.txt"]
        assert result["checkpointId"] == executed["checkpoint"]["id"]
        assert executed["checkpoint"]["status"] == "ready"
    finally:
        gateway.shell.shutdown(grace_seconds=1)


def test_approved_yield_waits_for_child_and_retains_terminal_output(tmp_path):
    gateway, project, asset, approval_id, receipt = _launch(tmp_path, background=False)
    try:
        _wait_for_parent_exit(gateway, project, receipt)
        assert asset.read_text(encoding="utf-8") == "parent-write"
        (project / "allow-write").touch()

        def outcome():
            approval = gateway.approval_transactions._ports.state.approvals[approval_id]
            return approval.get("lastExecutionReceipt")

        completed = _wait_for(outcome)
        assert completed["checkpoint"]["status"] == "ready"
        assert completed["result"]["sessionId"] == receipt["sessionId"]
        assert completed["result"]["processTreeIdle"] is True
        assert completed["result"]["exitCode"] == 0
        assert "fixture stdout" in completed["result"]["stdout"]
        assert "fixture stderr" in completed["result"]["stderr"]
        assert "Assets/Probe.txt" in completed["result"]["shellChanges"]
        assert asset.read_text(encoding="utf-8") == "late-child-write"
    finally:
        gateway.shell.shutdown(grace_seconds=1)


def test_initial_full_permission_yield_keeps_the_original_poll_owner(tmp_path, monkeypatch):
    gateway, project, _asset, approval_id, receipt = _launch(tmp_path, background=False, full_permission=True)
    try:
        reported = []
        original_audit = gateway.audit.append

        def audit(event):
            if event.get("event") == "shell_process_finished":
                reported.append(event)
            original_audit(event)

        monkeypatch.setattr(gateway.audit, "append", audit)
        assert receipt["pollTarget"] == {
            "tool": "vrcforge_shell_process",
            "arguments": {"action": "poll", "sessionId": receipt["sessionId"]},
        }
        _wait_for_parent_exit(gateway, project, receipt)
        (project / "allow-write").touch()
        settled = _wait_for(
            lambda: gateway.approval_transactions._ports.state.approvals[approval_id].get("lastExecutionReceipt"),
        )
        assert settled["checkpoint"]["status"] == "ready"
        assert reported == []
    finally:
        gateway.shell.shutdown(grace_seconds=1)


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
@pytest.mark.parametrize("editor", ["absent", "running"])
def test_rollback_stops_the_exact_tree_before_restoring_files(tmp_path, monkeypatch, mode, editor):
    gateway, project, asset, approval_id, receipt = _launch(
        tmp_path, background=True, full_permission=mode == "roslyn_full_auto",
    )
    try:
        _wait_for_parent_exit(gateway, project, receipt)
        checkpoint_id = receipt["checkpoint"]["id"]
        assert not gateway.shell.stop_checkpoint(checkpoint_id + "-other")
        with gateway.external_config.edit_config() as config:
            config.execution_mode = mode
        monkeypatch.setattr("backend.workspace.processes.project_editor_state", lambda _root: editor)
        stages = []

        def prepare(_root, **kwargs):
            stages.append(("prepare", asset.read_text(encoding="utf-8")))
            return {"ok": True, "scenes": []}

        def reload_project(_root, context):
            stages.append(("reload", asset.read_text(encoding="utf-8")))
            return {"ok": True}

        owner = gateway.checkpoint_recovery
        owner.checkpoint_restore_prepare_handler = prepare
        owner.checkpoint_restore_handler = reload_project
        gateway.approval_transactions.register_write_handler(
            "vrcforge_restore_checkpoint", "Restore the exact checkpoint.", "high",
            owner.restore_checkpoint, request_preparer=owner.prepare_restore_approval,
        )
        restore_request = gateway.approval_transactions.create_apply_request({
            "target_tool": "vrcforge_restore_checkpoint",
            "arguments": {"checkpointId": checkpoint_id, "projectRoot": str(project)},
        })
        if mode == "roslyn_full_auto":
            assert restore_request["autoApproved"] and not restore_request["approval"].get("requiresExplicitApproval")
            restored = restore_request
        else:
            assert restore_request["status"] == "pending" and restore_request["approval"]["requiresExplicitApproval"]
            assert asset.read_text(encoding="utf-8") == "parent-write"
            restore_id = restore_request["approval"]["id"]
            gateway.approval_transactions.approve(restore_id)
            restored = gateway.approval_transactions.apply_approved({"approval_id": restore_id})
        result = restored["result"]
        if editor == "running":
            assert result["status"] == "restored" and result["restored"] and result["unityReload"]["ok"], restored
            assert stages == [("prepare", "parent-write"), ("reload", "before-operation")]
        else:
            assert result["status"] == "pending" and not result["restored"] and result["unityReloadPending"]
            assert result["diskRestored"] and result["diskVerified"] and not stages
        approval = gateway.approval_transactions._ports.state.approvals[approval_id]["lastExecutionReceipt"]
        assert approval["result"]["processTreeIdle"] is True
        assert approval["result"]["cancelled"] is True
        (project / "allow-write").touch()
        deadline = time.monotonic() + 0.25
        while time.monotonic() < deadline:
            assert asset.read_text(encoding="utf-8") == "before-operation"
            time.sleep(0.02)
    finally:
        gateway.shell.shutdown(grace_seconds=1)


@pytest.mark.skipif(os.environ.get("VRCFORGE_RUN_REAL_PTY_TESTS") != "1", reason="real PTY integration gate")
def test_approved_pty_input_inherits_original_owner_and_project(tmp_path):
    gateway, project, asset, approval_id, receipt = _launch(tmp_path, background=True, pty=True)
    try:
        def control(action, **params):
            return gateway.shell.process({
                "action": action, "sessionId": receipt["sessionId"], "_trusted_owner_id": _OWNER,
                "controlToken": receipt["controlToken"], **params,
            })

        _wait_for(lambda: "interactive-ready" in control("poll")["output"])
        another = tmp_path / "OtherUnityProject"
        for name in ("Assets", "Packages", "ProjectSettings"):
            (another / name).mkdir(parents=True, exist_ok=True)
        with pytest.raises(AgentGatewayError, match="approval"):
            control("submit", text=f'Set-Content "{another / "Assets" / "Probe.txt"}" foreign')
        control("submit", text="Set-Content Assets/Probe.txt from-pty")
        result = _wait_for(lambda: gateway.approval_transactions._ports.state.approvals[approval_id].get("lastExecutionReceipt"))
        assert result["result"]["processTreeIdle"] is True
        assert result["result"]["exitCode"] == 0
        assert asset.read_text(encoding="utf-8") == "from-pty"
        assert not (another / "Assets/Probe.txt").exists()
    finally:
        gateway.shell.shutdown(grace_seconds=1)
