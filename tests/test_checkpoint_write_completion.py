"""Exercise after-state capture through actual supervised writes and disk restores."""

from dataclasses import replace

import pytest

from approved_unity_execution import current_approved_unity_execution
from backend.host.gateway import AgentGateway
from backend.unity.job_status import AsyncJobWriter
from desktop_executor import DesktopExecutorError, WindowsDesktopController
from tests.test_editor_menu_dispatch_lifecycle import _invoked_menu
from tests.test_runtime_checkpoint_policy import _project


@pytest.fixture
def project_gateway(tmp_path):
    project = _project(tmp_path)
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    config.enabled = True
    config.execution_mode = "auto"
    gateway.external_config.save_config(config)
    (project / "Assets/target.asset").write_bytes(b"original")
    return project, gateway


def _write(project, gateway, action, lane="internal", *, writer_factory=None, **options):
    service = gateway.approval_transactions
    name = "vrcforge_fixture_project_write"

    def handle(arguments):
        current_approved_unity_execution().claim("vrc_write_fixture", arguments, project).complete()
        return action(project / "Assets/target.asset")

    service.register_write_handler(
        name, "Write a fixture asset.", "low", writer_factory(handle) if writer_factory else handle,
        requires_approved_execution_context=True,
        approved_execution_plan_builder=lambda args: [("vrc_write_fixture", args)], **options,
    )
    args = {"projectPath": str(project)}
    if lane == "internal":
        receipt = service._execute_write_request(name, args, "fixture")
        if receipt["status"] == "awaiting_approval":
            service.approve(receipt["approvalId"])
            receipt = service.apply_approved({"approval_id": receipt["approvalId"]})
    else:
        receipt = service.execute_prepared_external_mcp_write(service.prepare_external_mcp_write(name, args))
    checkpoint = gateway.checkpoint_recovery._read_checkpoint_entries(limit=1)[0]
    assert checkpoint["executionId"] and checkpoint["operationId"]
    return receipt, checkpoint


def _undo(project, gateway, checkpoint):
    later = project / "Assets/later.asset"
    later.write_bytes(b"user")
    restored = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert restored["ok"], restored
    assert (project / "Assets/target.asset").read_bytes() == b"original"
    assert later.read_bytes() == b"user"


def _exact_footprint(root, arguments):
    return {"ok": True, "assetFootprint": {
        "schema": "vrcforge.asset_checkpoint_footprint.v1",
        "archiveFiles": ["Assets/target.asset"], "archiveAbsentFiles": ["Assets/created.asset"],
        "archiveAbsentDirectories": [],
    }}


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("end", ["exception", "failure", "rejected"])
def test_exact_asset_failure_records_disk_state_without_claiming_success(project_gateway, lane, end):
    project, gateway = project_gateway
    created = project / "Assets/created.asset"

    def write(path):
        if end == "rejected":
            return {"ok": False, "status": "rejected", "error": "Rejected", "mutationStarted": False}
        path.write_bytes(b"agent")
        created.write_bytes(b"new")
        if end == "exception":
            raise RuntimeError("Interrupted after write")
        return {"ok": False, "status": "failed", "error": "Partial write", "mutationStarted": True}

    receipt, checkpoint = _write(project, gateway, write, lane, checkpoint_prepare_handler=_exact_footprint)
    assert receipt["status"] != "done"
    assert bool(checkpoint["createdAssetPostState"]["Assets/created.asset"]) == (end != "rejected")
    assert checkpoint["existingAssetPostState"]["Assets/target.asset"]
    _undo(project, gateway, checkpoint)
    assert not created.exists()


@pytest.mark.parametrize("lane", ["internal", "external"])
@pytest.mark.parametrize("end", ["error", "exception", "rejected", "menu"])
def test_returned_write_has_a_reversible_after_state(project_gateway, lane, end):
    project, gateway = project_gateway

    def write(path):
        if end == "rejected":
            return {"ok": False, "error": "Rejected by Unity", "mutationStarted": False, "changed": False}
        path.write_bytes(b"agent")
        if end == "exception":
            raise RuntimeError("Interrupted after writing")
        if end == "menu":
            return _invoked_menu()
        return {"ok": False, "status": "failed", "error": "Write failed", "mutationStarted": True}

    receipt, checkpoint = _write(project, gateway, write, lane)
    if end == "menu":
        assert receipt["status"] == "pending"
    else:
        assert receipt["status"] != "done"
    assert checkpoint["status"] == "ready"
    assert bool(checkpoint["fileChanges"]) == (end != "rejected")
    _undo(project, gateway, checkpoint)


@pytest.mark.parametrize("lane", ["internal", "external"])
def test_verification_cannot_claim_a_later_user_edit(project_gateway, lane):
    project, gateway = project_gateway
    target = project / "Assets/target.asset"

    def write(path):
        path.write_bytes(b"agent")
        return {"ok": True, "committed": True, "mutationStarted": True}

    def verify(_args, _baseline, _receipt):
        target.write_bytes(b"user")
        raise RuntimeError("Verification failed")

    receipt, checkpoint = _write(project, gateway, write, lane, verification_prepare_handler=lambda _: {},
                                 verification_finalize_handler=verify)
    assert "Verification failed" in receipt["error"]
    assert checkpoint["status"] == "ready"
    result = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert result["conflicts"] and target.read_bytes() == b"user"


@pytest.mark.parametrize("lane", ["internal", "external"])
def test_capture_error_does_not_hide_the_failed_write_or_keep_it_running(project_gateway, monkeypatch, lane):
    project, gateway = project_gateway

    def write(path):
        path.write_bytes(b"partial")
        raise RuntimeError("Interrupted after writing")

    def unavailable(*_):
        raise OSError("Cannot read changed files")

    monkeypatch.setattr("backend.approval.recovery.capture_operation", unavailable)
    receipt, checkpoint = _write(project, gateway, write, lane)
    assert "Interrupted after writing" in receipt["error"]
    facts = receipt["approval"]["checkpoint"] if lane == "internal" else receipt["checkpoint"]
    assert facts["afterStateError"] == "Cannot read changed files"
    assert not gateway.checkpoint_recovery.is_checkpoint_active(checkpoint["id"])
    assert "fileChanges" not in checkpoint
    restored = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint["id"], "restoreMode": "history"})
    assert restored["ok"] and (project / "Assets/target.asset").read_bytes() == b"original"


@pytest.mark.parametrize("terminal", ["completed", "failed", "cancelled"])
def test_only_matching_job_completion_captures_the_after_state_once(project_gateway, terminal):
    project, gateway = project_gateway
    job = "a" * 32
    status = {"status": "running", "jobId": job, "ok": True}
    reader = "vrcforge_fixture_get_job_status"
    gateway.register_tool(reader, "Poll this job.", "read/debug", lambda args: dict(status), write=False, polling=True)
    poll = gateway._tools[reader].invoke
    _, checkpoint = _write(project, gateway, lambda path: dict(status))
    owner = gateway.checkpoint_recovery
    args = {"projectPath": str(project), "jobId": job}
    poll(args)
    status.update(status=terminal, ok=terminal == "completed")
    poll({**args, "jobId": "b" * 32})
    poll({**args, "projectPath": str(project.parent)})
    assert owner._load_checkpoint(checkpoint["id"])["status"] == "pending_operation"
    (project / "Assets/target.asset").write_bytes(b"background")
    poll(args)
    settled = owner._load_checkpoint(checkpoint["id"])
    assert settled["status"] == "ready"
    user = project / "Assets/user.asset"
    user.write_bytes(b"mine")
    poll(args)
    _undo(project, gateway, checkpoint)
    assert user.read_bytes() == b"mine"


def test_job_settles_without_an_agent_status_request(project_gateway):
    project, gateway = project_gateway
    second = _project(project.parent / "other")
    (second / "Assets/target.asset").write_bytes(b"original")
    job = "b" * 32
    status = {"status": "running", "jobId": job, "ok": True}
    reader = "vrcforge_fixture_get_job_status"
    gateway.register_tool(reader, "Poll this job.", "read/debug", lambda args: pytest.fail("blocking wait"),
                          write=False, polling=True)

    reads = []

    def read_once(args):
        reads.append(args)
        return dict(status)

    def producer(handler):
        return AsyncJobWriter(handler, gateway._tools[reader], read_once=read_once)

    _, checkpoint = _write(project, gateway, lambda path: dict(status), writer_factory=producer)
    _, other = _write(second, gateway, lambda path: dict(status), writer_factory=producer,
                      checkpoint_prepare_handler=_exact_footprint)
    next_poll = gateway.approval_transactions.next_checkpoint_job_poll
    next_poll()()
    assert gateway.checkpoint_recovery._load_checkpoint(checkpoint["id"])["status"] == "pending_operation"
    assert gateway.checkpoint_recovery.is_checkpoint_active(other["id"])
    (project / "Assets/target.asset").write_bytes(b"background")
    (second / "Assets/target.asset").write_bytes(b"second background")
    status.update(status="completed")
    next_poll()()
    assert not gateway.checkpoint_recovery.is_checkpoint_active(other["id"])
    assert gateway.checkpoint_recovery.is_checkpoint_active(checkpoint["id"])
    next_poll()()
    assert next_poll() is None
    assert reads == [{"projectPath": str(path), "jobId": job} for path in (project, second, project)]
    _undo(second, gateway, other)
    _undo(project, gateway, checkpoint)


def test_unavailable_job_does_not_claim_a_later_user_edit(project_gateway):
    project, gateway = project_gateway
    service = gateway.approval_transactions
    job = "c" * 32
    _, checkpoint = _write(project, gateway, lambda path: {"jobId": job, "status": "running"})
    service.recovery_readback_probe = lambda _: {"status": "job_unavailable"}
    (project / "Assets/target.asset").write_bytes(b"user")
    service.next_checkpoint_job_poll()()
    assert service.next_checkpoint_job_poll() is None
    assert not gateway.checkpoint_recovery.is_checkpoint_active(checkpoint["id"])
    assert "fileChanges" not in gateway.checkpoint_recovery._load_checkpoint(checkpoint["id"])
    refused = gateway.checkpoint_recovery.restore_checkpoint({"checkpointId": checkpoint["id"]})
    assert not refused["ok"]
    assert (project / "Assets/target.asset").read_bytes() == b"user"


def test_shell_failure_before_a_process_was_bound_has_no_changes(project_gateway, monkeypatch):
    project, gateway = project_gateway
    service = gateway.approval_transactions
    tool = "vrcforge_fixture_project_shell"
    gateway.register_tool(tool, "Request a supervised shell write.", "write", lambda args: gateway.shell.execute({
        **args, "command": "python writer.py", "workspace_root": str(project), "cwd": str(project),
        "_trusted_owner_id": "fixture", "session_id": "test", "turn_id": "turn",
    }, unity_project_access=True, bound_project_root=project), write=True)

    def fail_before_launch(*args, **kwargs):
        raise RuntimeError("No child process was created.")

    monkeypatch.setattr(service, "_ports", replace(service._ports, shell_execute_payload=fail_before_launch))
    request = service._execute_write_request(tool, {"projectRoot": str(project)}, "fixture")
    service.approve(request["approvalId"])
    result = service.apply_approved({"approval_id": request["approvalId"]})
    assert result["status"] == "not_executed"
    checkpoint = gateway.checkpoint_recovery._read_checkpoint_entries(limit=1)[0]
    assert checkpoint["status"] == "ready"
    assert checkpoint["shellChanges"] == {} and not checkpoint.get("shellSessionId")
    _undo(project, gateway, checkpoint)


@pytest.mark.parametrize("fail", [False, True])
def test_desktop_input_undo_only_restores_the_completed_action(project_gateway, fail):
    project, gateway = project_gateway

    class Controller(WindowsDesktopController):
        def __init__(self):
            pass

        def _execute_operation(self, operation, params, action, cancel_check):
            action["_inputCheckpoint"] = action["_checkpointInput"](action)
            (project / "Assets/target.asset").write_bytes(b"clicked")
            if fail:
                raise DesktopExecutorError("Interrupted after click")
            return {}

    action = {"actionId": "desktop-1", "projectPath": str(project), "params": {"operation": "click"},
              "_checkpointInput": gateway._desktop.checkpoint_input}
    tool = "vrcforge_fixture_desktop_input"
    gateway.register_tool(tool, "Send one test click.", "write",
                          lambda args: Controller().execute(action, lambda: False), write=True)
    receipt = gateway.approval_transactions._execute_write_request(tool, {"projectPath": str(project)}, "fixture")
    if fail:
        assert "Interrupted after click" in str(receipt)
    else:
        assert receipt["result"]["checkpointId"] == action["_inputCheckpoint"]
    checkpoint = gateway.checkpoint_recovery._load_checkpoint(action["_inputCheckpoint"])
    assert checkpoint["restoreMode"] == "operation" and checkpoint["status"] == "ready"
    _undo(project, gateway, checkpoint)
