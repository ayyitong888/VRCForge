"""Recovery restore failures must terminate the owning runtime turn."""

from __future__ import annotations

import json

import pytest

from agent_task_loop import prepare_approval_task_continuation
from checkpoint_unity_evidence import restore_failure_terminal_plan
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_continuations import _binding
from tests.test_native_runtime_gateway import call, run


def _restore_failure_gateway(tmp_path, replies, *, manual_approval=True):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, replies)

    target = tmp_path / "UnityProject/Assets/RecoveryProbe.txt"
    target.write_text("before restore", encoding="utf-8")

    def restore(arguments):
        invoked.append(dict(arguments))
        target.write_text("restored on disk", encoding="utf-8")
        return {
            "ok": False,
            "status": "restored_unity_reload_failed", "partialRestore": True,
            "mutationStarted": True, "commitState": "partial",
            "restoredFiles": ["Assets/RecoveryProbe.txt"],
            "checkpointRecoveryRequired": True,
            "error": "raw machine restore rejection",
            "failureSummary": "恢复失败：Unity 重载未完成，已停止当前回合。",
            "turnControl": {"stopCurrentTurn": True, "automaticRetry": False},
        }

    gateway.register_tool(
        "vrcforge_restore_checkpoint",
        "When to use: restore the exact approved checkpoint. When NOT to use: ordinary reads.",
        "write/checkpoint",
        restore,
        write=True,
    )
    gateway.register_tool(
        "vrcforge_read_text_file",
        "When to use: read a text file. When NOT to use: write a file.",
        "read/fixture",
        lambda arguments: invoked.append(dict(arguments)) or {"text": "must-not-run"},
        write=False,
    )
    if manual_approval:
        gateway.approval_transactions.register_write_handler(
            "vrcforge_restore_checkpoint", "Restore the approved checkpoint.", "high", restore,
        )
    gateway.approval_transactions.checkpoint_prepare_handler = lambda _root: {"ok": True}
    return gateway, model, invoked


def _finish_restore_failure(gateway, initial, mode):
    if mode == "roslyn_full_auto":
        assert not initial.get("approval_id")
        failure = initial["plan"]["restoreFailure"]
        assert failure["turnControl"] == {"stopCurrentTurn": True, "automaticRetry": False}
        assert failure["restoredFiles"] == ["Assets/RecoveryProbe.txt"]
        return initial
    assert initial["plan"]["nextStep"] == "needs_user_action"
    approval = gateway._approvals[initial["approval_id"]]
    gateway.approval_transactions.approve(initial["approval_id"])
    applied = gateway.approval_transactions.apply_approved(
        {"approval_id": initial["approval_id"]},
    )
    assert applied["result"]["turnControl"] == {"stopCurrentTurn": True, "automaticRetry": False}
    assert applied["result"]["restoredFiles"] == ["Assets/RecoveryProbe.txt"]
    return gateway.continuations.resume_runtime_task_after_approval(approval, applied)


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_single_restore_failure_reports_separate_status_and_stops(tmp_path, mode):
    gateway, model, invoked = _restore_failure_gateway(tmp_path, [
        call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("restore", "vrcforge_restore_checkpoint", {"checkpointId": "cp", "preview": False}),
    ])
    _set_mode(gateway, mode)

    initial = run(gateway, tmp_path, maxAgenticTurns=5)
    result = _finish_restore_failure(gateway, initial, mode)

    assert result["plan"]["nextStep"] == "tool_failed"
    assert result["plan"]["restoreFailureTurnStop"] is True
    assert result["plan"]["failureSummary"] == "恢复失败：Unity 重载未完成，已停止当前回合。"
    assert result["plan"]["businessStatus"] == {
        "code": "restore_failure_turn_stop", "message": result["plan"]["failureSummary"],
    }
    assert not result["plan"].get("reply")
    assert result["plan"]["restoreFailure"]["error"] == "raw machine restore rejection"
    assert result["plan"]["restoreFailure"]["mutationStarted"] is True
    assert (tmp_path / "UnityProject/Assets/RecoveryProbe.txt").read_text(encoding="utf-8") == "restored on disk"
    assert len(model.requests) == 2
    assert len(invoked) == 1


def test_auto_restore_failure_does_not_execute_a_followup_model_choice(tmp_path):
    gateway, model, invoked = _restore_failure_gateway(tmp_path, [
        call("restore", "vrcforge_restore_checkpoint", {"checkpointId": "cp", "preview": False}),
        call("after", "vrcforge_read_text_file", {"path": "must-not-run"}),
    ], manual_approval=False)
    gateway.checkpoint_recovery._append_checkpoint({
        "id": "cp", "projectRoot": str(tmp_path), "status": "ready",
    })
    gateway.checkpoint_recovery._append_apply_recovery_entry({
        "id": "recovery-auto", "checkpointId": "cp", "projectRoot": str(tmp_path),
        "targetTool": "vrcforge_restore_checkpoint", "status": "applying",
    })
    _set_mode(gateway, "roslyn_full_auto")

    initial = run(gateway, tmp_path, maxAgenticTurns=5)

    assert initial["plan"]["nextStep"] == "tool_failed"
    assert initial["plan"]["restoreFailureTurnStop"] is True
    assert initial["plan"]["failureSummary"] == "恢复失败：Unity 重载未完成，已停止当前回合。"
    assert not gateway._approvals
    assert len(model.requests) == 1
    assert len(invoked) == 1


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_restore_failure_cancels_every_remaining_native_call(tmp_path, mode):
    receipt = call(
        "restore", "vrcforge_restore_checkpoint", {"checkpointId": "cp", "preview": False},
    )
    receipt["tool_calls"].append(
        call("later", "vrcforge_read_text_file", {"path": "must-not-run"})[
            "tool_calls"
        ][0]
    )
    receipt["tool_calls"].append(
        call("later-read-2", "vrcforge_read_text_file", {"path": "must-not-run-2"})[
            "tool_calls"
        ][0]
    )
    gateway, model, invoked = _restore_failure_gateway(tmp_path, [
        call("phase", "vrcforge_runtime_action", {"action": "enter_execution"}),
        receipt,
    ])
    _set_mode(gateway, mode)

    initial = run(gateway, tmp_path, maxAgenticTurns=5)
    result = _finish_restore_failure(gateway, initial, mode)

    assert result["plan"]["nextStep"] == "tool_failed"
    assert len(model.requests) == 2
    assert len(invoked) == 1
    native_snapshot = gateway.runtime_sessions.native_conversation(
        "native-session", binding=_binding(tmp_path),
    )
    later = next(
        item for item in native_snapshot["messages"]
        if item.get("tool_call_id") == "later"
    )
    assert json.loads(later["content"])["status"] == "not_executed"
    later_read_2 = next(
        item for item in native_snapshot["messages"]
        if item.get("tool_call_id") == "later-read-2"
    )
    assert json.loads(later_read_2["content"])["status"] == "not_executed"


def test_bare_error_text_stays_out_of_model_reply_and_restore_status():
    plan = restore_failure_terminal_plan(
        {"nextStep": "tool_failed", "reply": "I sent the checkpoint restore request."},
        "vrcforge_restore_checkpoint",
        {
            "ok": False,
            "status": "restored_unity_reload_failed",
            "checkpointRecoveryRequired": True,
            "error": "secret machine rejection C:/Users/x/token.json",
            "turnControl": {"stopCurrentTurn": True, "automaticRetry": False},
        },
    )
    assert plan is not None
    assert plan["reply"] == "I sent the checkpoint restore request."
    assert plan["businessStatus"] == {
        "code": "restore_failure_turn_stop",
        "message": "Checkpoint restore failed. Read back the affected targets to determine the current state.",
    }
    assert plan["errorCode"] == "checkpoint_restore_failed"
    assert plan["plannerFailure"]["code"] == "checkpoint_restore_failed"
    assert plan["plannerFailure"]["retryable"] is False
    assert plan["restoreFailure"]["error"] == "secret machine rejection C:/Users/x/token.json"


def test_manual_approval_continuation_adds_status_and_preserves_raw_failure():
    prepared = prepare_approval_task_continuation(
        {
            "id": "approval-restore",
            "taskContext": {
                "tool": "vrcforge_restore_checkpoint",
                "objective": "restore checkpoint",
                "sessionId": "session",
                "clientTurnId": "turn",
                "projectRoot": "C:/project",
            },
        },
        {
            "status": "failed",
            "result": {
                "execution": {
                    "failureSummary": "恢复失败：当前回合已停止。",
                    "error": "raw machine rejection",
                    "currentStateDigest": "e" * 64,
                    "turnControl": {"stopCurrentTurn": True, "automaticRetry": False},
                },
            },
            "taskCompletion": {
                "status": "failed",
                "outcome": {"status": "failed", "summary": "raw machine rejection"},
            },
        },
    )
    assert prepared is not None
    continuation = prepared["taskContinuation"]
    plan = continuation["terminalPlan"]
    observation = continuation["plannerObservation"]["result"]
    assert plan["businessStatus"] == {
        "code": "restore_failure_turn_stop", "message": "恢复失败：当前回合已停止。",
    }
    assert "reply" not in plan and "summary" not in plan
    assert plan["failureSummary"] == plan["businessStatus"]["message"]
    assert observation["error"] == "raw machine rejection"
    assert observation["currentStateDigest"] == "e" * 64
    assert observation["turnControl"] == {"stopCurrentTurn": True, "automaticRetry": False}


def test_successful_preview_with_active_recovery_does_not_trigger_terminal_stop():
    # Sanitized replay of PREVIEW_FALSE_STOP.json: the preview succeeded, while
    # its retained recovery record still carried checkpointRecoveryRequired.
    payload = {
        "status": "executed",
        "result": {
            "ok": True,
            "schema": "vrcforge.interrupted_apply_recovery.v1",
            "writeFailure": {"checkpointRecoveryRequired": True},
            "recovery": {"status": "needs_recovery", "blockingWrites": True},
        },
        "outcome": {"status": "ok", "success": True},
    }
    assert restore_failure_terminal_plan(
        {"nextStep": "continue", "continueLoop": True},
        "vrcforge_preview_interrupted_apply_recovery",
        payload,
    ) is None


def test_successful_restore_with_historical_recovery_flags_does_not_stop():
    payload = {
        "ok": True,
        "status": "executed",
        "outcome": {"status": "ok", "success": True},
        "result": {
            "ok": True,
            "writeFailure": {"checkpointRecoveryRequired": True},
            "recovery": {"status": "needs_recovery", "blockingWrites": True},
        },
    }
    assert restore_failure_terminal_plan(
        {"nextStep": "continue", "continueLoop": True},
        "vrcforge_restore_checkpoint",
        payload,
    ) is None


def test_settled_restore_completes_the_action_and_continues_its_owning_task():
    from agent_task_loop import AgentTaskLoop, TASK_APPROVAL_CONTEXT_SCHEMA, approval_completion
    from agent_tool_result_contract import normalize_agent_tool_result
    from external_tool_result_contract import receipt_operation_status

    tool = "vrcforge_restore_checkpoint"
    settled = {"id": "incident", "checkpointId": "cp", "status": "restored", "resolution": "checkpoint_restored"}
    receipt = {
        "ok": True, "status": "restored", "committed": True, "persistenceState": "persisted",
        "checkpointId": "cp", "resolvedApplyRecoveries": [settled],
    }
    outcome = normalize_agent_tool_result(receipt, write=True, tool_name=tool)
    assert outcome["status"] == receipt_operation_status(receipt, write=True) == "done"
    assert receipt_operation_status({**receipt, "checkpointId": "other"}, write=True) == "pending"
    assert receipt_operation_status({**receipt, "readbackVerified": False}, write=True) == "partial"
    context = {"schema": TASK_APPROVAL_CONTEXT_SCHEMA, "tool": tool, "kind": "write", "actionId": "restore",
               "continueAfterApproval": True}
    task = approval_completion(context, raw_result=receipt, outcome=outcome)
    assert task["status"] == "running"
    continuation = prepare_approval_task_continuation(
        {"id": "approved", "taskContext": context}, {"status": "done", "taskCompletion": task},
    )
    assert continuation["taskContinuation"]["terminalPlan"] is None
    assert AgentTaskLoop.from_approval_context(context, task).completed_action_ids() == ["restore"]


def test_restored_incident_after_restart_preserves_later_file_change(tmp_path):
    from backend.host.gateway import AgentGateway
    from tests.test_recovery_safety_scope import scoped_incident

    gateway, project, target, checkpoint, incident = scoped_incident(tmp_path)
    gateway.checkpoint_recovery._append_checkpoint({
        **checkpoint, "createdAt": "2026-10-17T00:00:00Z", "targetTool": incident["targetTool"],
    })
    gateway.checkpoint_recovery._append_apply_recovery_entry({
        **incident, "status": "restored", "resolution": "checkpoint_restored",
    })
    target.write_text("later user content")
    restarted = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    args = {"checkpointId": checkpoint["id"], "projectPath": str(project), "recoveryId": incident["id"]}
    receipt = restarted.checkpoint_recovery.restore_checkpoint(args)
    assert target.read_text() == "later user content"
    assert receipt["replayed"] and not receipt["mutationStarted"]
    assert receipt["readback"]["recoveryId"] == incident["id"]
    wrong = restarted.checkpoint_recovery.restore_checkpoint({**args, "recoveryId": "missing"})
    assert wrong["status"] == "not_executed" and target.read_text() == "later user content"
