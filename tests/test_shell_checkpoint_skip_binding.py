from __future__ import annotations

import json

import pytest

from backend.host.gateway import AgentGateway
from backend.approval.transactions import AgentApprovalTransactionService
from agent_task_loop import TASK_LOOP_SCHEMA
from checkpoint_user_policy import bind_user_checkpoint_skip, checkpoint_skip_matches


def _shell_request(gateway, project, *, grant="valid", change_requested_arguments=False):
    command = "Set-Content -Path Assets/probe.txt -Value synthetic"
    requested_arguments = {"command": command, "cwd": str(project), "timeout": 15}
    quote = "Skip the checkpoint for this write"
    message = f"{quote}. Continue the approved synthetic operation."
    source = {
        "source": "app_user_message",
        "message": message,
        "sessionId": "session-shell-skip",
        "turnId": "turn-shell-skip",
        "clientTurnId": "client-shell-skip",
        "projectRoot": str(project),
    }
    policy = bind_user_checkpoint_skip(
        source,
        {"mode": "skip", "quote": quote},
        session_id=source["sessionId"],
        turn_id=source["turnId"],
        client_turn_id=source["clientTurnId"],
        project_root=source["projectRoot"],
        tool="unity_shell",
        arguments=requested_arguments,
    )
    assert policy is not None

    operation_id = policy["operationId"]
    if change_requested_arguments:
        requested_arguments = {**requested_arguments, "timeout": 20}
    if grant == "missing":
        policy = None
    elif grant == "other_operation":
        policy = {**policy, "operationId": "other"}

    seed = {
        "schema": TASK_LOOP_SCHEMA,
        "taskId": "task-shell-skip",
        "operationId": operation_id,
        "objective": "Exercise the registered Shell approval route with synthetic data.",
        "sessionId": source["sessionId"],
        "turnId": source["turnId"],
        "clientTurnId": source["clientTurnId"],
        "projectRoot": source["projectRoot"],
        "requestedKind": "shell",
        "requestedTool": "unity_shell",
        "requestedArguments": requested_arguments,
    }
    if policy is not None:
        seed["checkpointUserPolicy"] = policy

    params = {
        "command": command, "cwd": str(project), "workspace_root": str(project),
        "projectRoot": str(project), "session_id": source["sessionId"],
        "turn_id": source["turnId"], "timeout_seconds": 15,
    }
    approval = gateway.shell._create_approval(params, gateway.shell.classify(params), "test-shell", task_context=seed)
    return approval, requested_arguments


def _gateway(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    config = gateway.external_config.ensure_config()
    gateway.external_config.save_config(config)
    project = tmp_path / "SyntheticUnityProject"
    for folder in ("Assets", "ProjectSettings", "Packages"):
        (project / folder).mkdir(parents=True)
    (project / "ProjectSettings/ProjectVersion.txt").write_text("m_EditorVersion: 2022.3", encoding="utf-8")
    (project / "Packages/manifest.json").write_text("{}", encoding="utf-8")
    return gateway, project


def test_disabled_setting_allows_approved_shell_without_a_synthetic_user_quote(tmp_path, monkeypatch):
    gateway, project = _gateway(tmp_path)
    config = gateway.external_config.ensure_config()
    config.auto_checkpoints_enabled = False
    gateway.external_config.save_config(config)
    approval, _ = _shell_request(gateway, project, grant="missing")
    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint",
                        lambda *_args: pytest.fail("automatic archive while disabled"))
    service = gateway.approval_transactions
    service.approve(approval["id"])
    result = service.apply_approved({"approval_id": approval["id"]})
    assert result["approval"]["checkpointSkipReason"] == "disabled_in_settings"
    assert result["outcome"]["status"] == "done"
    assert result["outcome"]["persistenceState"] == "not_applicable"
    assert "Shell finished." not in str(result["outcome"].get("readbackTarget") or "")
    assert not result["approval"]["taskContext"].get("checkpointUserPolicy")
    assert (project / "Assets" / "probe.txt").read_text(encoding="utf-8-sig").strip() == "synthetic"


def test_registered_shell_approval_consumes_matching_checkpoint_skip(tmp_path, monkeypatch):
    gateway, project = _gateway(tmp_path)
    approval, requested_arguments = _shell_request(gateway, project)
    checkpoint_calls = []
    shell_calls = []

    def checkpoint(_service, _approval, _arguments):
        checkpoint_calls.append(True)
        return {"ok": False, "blocking": True, "status": "failed", "error": "checkpoint sentinel"}

    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint", checkpoint)
    execute = gateway.shell.execute_payload
    def run_shell(arguments, **lifecycle):
        shell_calls.append(arguments)
        return execute(arguments, **lifecycle)
    monkeypatch.setattr(gateway.shell, "execute_payload", run_shell)
    # The Shell callback returns the normal redacted approval projection;
    # checkpoint matching consumes the trusted stored approval.
    stored_approval = gateway.approval_transactions._ports.state.approvals[approval["id"]]
    policy = stored_approval["taskContext"]["checkpointUserPolicy"]
    skip_matches = checkpoint_skip_matches(
        policy,
        stored_approval["taskContext"],
        tool="vrcforge_shell_execute",
        arguments=stored_approval["arguments"],
    )
    assert policy["operationId"] == stored_approval["operationId"]

    gateway.approval_transactions.approve(approval["id"])
    result = gateway.approval_transactions.apply_approved({"approval_id": approval["id"]})

    assert skip_matches, (
        f"Shell approval did not bind the owner skip grant; checkpointCalls={len(checkpoint_calls)}, "
        f"policyKeys={sorted(policy)}, "
        f"applyStatus={result.get('status')}, applyError={result.get('error')}, "
        f"checkpointSkipApplied={result.get('approval', {}).get('taskContext', {}).get('checkpointSkipApplied')}"
    )
    assert checkpoint_calls == []
    assert (project / "Assets" / "probe.txt").read_text(encoding="utf-8-sig").strip() == "synthetic"
    assert result["approval"]["status"] == "applied", result.get("error")
    assert result["outcome"]["status"] == "done"
    assert result["outcome"]["persistenceState"] == "not_applicable"
    assert result["approval"]["taskContext"]["checkpointSkipApplied"] is True
    bound_policy = result["approval"]["taskContext"]["checkpointUserPolicy"]
    assert bound_policy["targetTool"] == "vrcforge_shell_execute"
    audit_rows = [
        json.loads(line)
        for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()
    ]
    assert sum(row.get("event") == "approval_checkpoint_skipped_by_user" for row in audit_rows) == 1
    assert len(shell_calls) == 1


@pytest.mark.parametrize(
    ("grant", "change_requested_arguments"),
    [("missing", False), ("other_operation", False), ("valid", True)],
    ids=["no-grant", "forged-digest", "request-arguments-changed"],
)
def test_registered_shell_approval_keeps_checkpoint_for_unbound_grants(
    tmp_path, monkeypatch, grant, change_requested_arguments,
):
    gateway, project = _gateway(tmp_path)
    approval, _ = _shell_request(
        gateway,
        project,
        grant=grant,
        change_requested_arguments=change_requested_arguments,
    )
    checkpoint_calls = []
    shell_calls = []

    def checkpoint(_service, _approval, _arguments):
        checkpoint_calls.append(True)
        return {"ok": False, "blocking": True, "status": "failed", "error": "checkpoint sentinel"}

    def finish_shell(arguments, *, on_started, settle, **_lifecycle):
        shell_calls.append(arguments)
        on_started("fixture-shell-session")
        return settle({"status": "finished", "shellSessionId": "fixture-shell-session",
                       "result": {"exitCode": 0, "committed": True}})

    monkeypatch.setattr(AgentApprovalTransactionService, "_create_pre_write_checkpoint", checkpoint)
    monkeypatch.setattr(gateway.shell, "execute_payload", finish_shell)

    gateway.approval_transactions.approve(approval["id"])
    result = gateway.approval_transactions.apply_approved({"approval_id": approval["id"]})

    if grant == "valid":
        assert result["result"]["committed"] is True, result
        assert checkpoint_calls == [] and len(shell_calls) == 1
        assert result["approval"]["taskContext"]["checkpointSkipApplied"] is True
        return
    assert result["status"] == "not_executed"
    assert checkpoint_calls == [True], {
        "resultStatus": result.get("status"),
        "error": result.get("error"),
        "approvalStatus": result.get("approval", {}).get("status"),
    }
    assert shell_calls == []
    assert result["approval"]["taskContext"].get("checkpointSkipApplied") is not True
    audit_rows = [
        json.loads(line)
        for line in gateway.audit.path.read_text(encoding="utf-8").splitlines()
    ]
    assert not any(row.get("event") == "approval_checkpoint_skipped_by_user" for row in audit_rows)
