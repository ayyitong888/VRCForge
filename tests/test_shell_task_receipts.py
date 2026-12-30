import json
from contextvars import ContextVar
from dataclasses import replace
from threading import RLock
from types import SimpleNamespace

import pytest

from agent_shell_service import AgentShellService
from agent_task_loop import AgentTaskLoop
from backend.approval.transactions import AgentApprovalTransactionService
from backend.desktop.agent_shell_process_supervisor import ShellProcessSupervisor
from backend.desktop.shell import ShellTools
from backend.tools.contracts import AgentGatewayError
from tests.test_agent_runtime_skill_executor import FakeTool, make_executor


PROCESS = "vrcforge_shell_process"


def execute_control(args, handler):
    executor, _ = make_executor(tools={PROCESS: FakeTool(PROCESS, write=True, handler=handler)})
    executor._ports = replace(executor._ports, direct_write_tools=frozenset({PROCESS}))
    return executor.execute(PROCESS, args, "agent")


def settle(approval, raw, checkpoint):
    def launch(arguments, *, settle, **kwargs):
        settle({"status": "finished", "shellSessionId": approval["shellSessionId"], "result": raw})
        return {"status": "executed"}

    service = SimpleNamespace(
        _ports=SimpleNamespace(
            state=SimpleNamespace(shared_state_lock=RLock()), shell_execute_payload=launch,
            checkpoint=SimpleNamespace(settle_shell_operation_checkpoint=lambda value, **kw: value),
            append_audit=lambda row: None, native_result_observation=None,
        ),
        shell_asset_refresh_handler=None, _runtime_run_append=lambda row: None,
        _approval_project_root=lambda value: "", _release_apply_lane=lambda *args: None,
    )
    return AgentApprovalTransactionService._launch_approved_shell(service, approval, {}, checkpoint, None, {}, "")


def approval_record():
    return dict(id="approval", shellSessionId="process", executionId="execution",
                sessionId="chat", targetTool="vrcforge_shell_execute",
                taskContext={"actionId": "launch", "taskId": "task", "kind": "shell"})


def launch(approval=None):
    loop = AgentTaskLoop("inspect", session_id="chat", task_id="task")
    target = {"tool": PROCESS, "arguments": {"action": "poll", "sessionId": "process"}}
    loop.record_action(kind="shell", tool="shell", arguments={"command": "inspect"}, action_id="launch",
                       raw_result={"status": "running", "pollTarget": target},
                       outcome={"status": "pending", "references": {"approval": dict(approval or {})}})
    return loop


def test_verified_empty_project_diff_is_terminal():
    receipt = settle(approval_record(), {"exitCode": 0, "processTreeIdle": True},
                     {"id": "snapshot", "status": "ready", "shellChanges": {}})
    assert receipt["outcome"]["status"] == "done"
    assert receipt["result"]["commitState"] == "no_change"
    assert receipt["outcome"]["changed"] is False


@pytest.mark.parametrize("status,code,expected", [
    ("running", 0, "running"), ("finished", 0, "completed"), ("finished", 1, "failed"),
    ("killed", 0, "failed"),
])
def test_observation_tracks_only_its_launch(status, code, expected):
    loop = launch()
    args = {"action": "poll", "sessionId": "process"}
    snapshot = {"status": status, "sessionId": "process", "exitCode": code}
    payload = execute_control(args, lambda _: {"ok": True, "session": snapshot, "hasMore": True})
    assert payload["write"] is False
    read = loop.record_action(kind="write", tool=PROCESS, arguments=args, raw_result=payload,
                              outcome=payload["outcome"])
    assert read["status"] == "completed"
    assert loop._actions["launch"]["status"] == expected


def test_unsupported_control_is_rejected_before_mutation():
    supervisor = object.__new__(ShellProcessSupervisor)
    supervisor._owned_session = lambda *args, **kwargs: SimpleNamespace()
    shell = object.__new__(AgentShellService)
    shell._sessions = supervisor
    shell._ports = SimpleNamespace(error_factory=AgentGatewayError)
    tools = ShellTools(shell, ContextVar("agent", default="agent"), ContextVar("owner", default="owner"))
    args = {"action": "unsupported", "sessionId": "process"}
    payload = execute_control(args, tools.control)
    assert payload["outcome"]["status"] == "not_executed"
    assert payload["outcome"]["toolRoutingStarted"] is False
    assert payload["outcome"]["mutationStarted"] is False
    loop = launch()
    read = loop.record_action(kind="write", tool=PROCESS, arguments=args, raw_result=payload,
                              outcome=payload["outcome"])
    assert not loop.action_blocks_completion(read["actionId"])
    assert loop._actions["launch"]["status"] == "running"


def test_terminal_approval_must_belong_to_the_same_execution_and_session():
    approval = approval_record()
    original = launch(approval)
    original.require_action(kind="shell", tool="shell", action_id="launch")
    loop = AgentTaskLoop("resume", session_id="chat", task_id=original.task_id)
    loop.resume_pending_task({"receipts": original.pending_receipts(), "obligations": original.pending_obligations()})
    assert loop.pending_obligations()
    receipt = settle(approval, {"exitCode": 0, "processTreeIdle": True},
                     {"id": "snapshot", "status": "ready", "shellChanges": {"file": {}}})
    state = {}
    service = approval_service(state, lambda: pytest.fail("ordinary observation must not scan the audit"))
    for key in ("executionId", "sessionId", "shellSessionId"):
        state["approval"] = {**approval, key: "other"}
        loop.reconcile_shell_approvals(service.shell_completion_outcomes)
        assert loop._actions["launch"]["status"] == "running"
    state["approval"] = approval
    loop.reconcile_shell_approvals(service.shell_completion_outcomes)
    assert loop._actions["launch"]["status"] == "completed"
    assert not loop.pending_obligations()
    settled = loop._actions["launch"]["outcome"]
    for key in ("executionId", "checkpointId", "status", "verification", "persistenceState"):
        assert settled[key] == receipt["outcome"][key]


def test_manual_shell_approval_settles_on_the_next_user_turn_even_if_continuation_was_interrupted(tmp_path):
    from backend.agent.tool_actions import TurnToolDispatch

    approval = approval_record()
    dispatch = TurnToolDispatch("chat", "client", "turn", "", "", False, "agent", "")
    pending = {"ok": True, "status": "pending_approval", "approvalId": approval["id"],
               "approval": {"id": approval["id"], "status": "pending", "taskContext": approval["taskContext"]}}
    payload = dispatch.execute_shell(
        SimpleNamespace(execute=lambda *a, **kw: pending), step_tool="shell", command="install", shell_cwd="",
        shell_workspace_root="", shell_step_params={}, summary="", action_approval_seed=lambda **kw: {},
        unity_shell_access=False, bound_shell_project="", shell_poll_allowed=lambda: False,
    )
    task = AgentTaskLoop("install", session_id="chat", task_id="task")
    task.record_action(kind="shell", tool="shell", action_id="launch", arguments={"command": "install"},
                       raw_result=payload, outcome=payload["outcome"])
    assert payload["outcome"]["status"] == "awaiting_approval"
    assert task.pending_obligations()[0]["verificationProfile"] == "shell_exit_zero"
    resumed = AgentTaskLoop("continue", session_id="chat", task_id="task")
    resumed.resume_pending_task({"receipts": task.pending_receipts(), "obligations": task.pending_obligations()})
    settle(approval, {"exitCode": 0, "processTreeIdle": True},
           {"id": "snapshot", "status": "ready", "shellChanges": {"file": {}}})
    state = {}
    audit = tmp_path / "approvals.jsonl"
    service = approval_service(state, lambda: audit)
    for wrong in (
        {"taskContext": {**approval["taskContext"], "actionId": "another"}},
        {"id": "new-approval"}, {"status": "revoked"}, {"status": "applying"},
        {"executionId": "old"}, {"shellSessionId": "other-process"},
        {"completionOutcome": {**approval["completionOutcome"], "status": "pending"}},
        {"resultSummary": {**approval["resultSummary"], "exitCode": 1}},
        {"resultSummary": {**approval["resultSummary"], "readbackVerified": False}},
    ):
        state["approval"] = {**approval, **wrong}
        resumed.reconcile_shell_approvals(service.shell_completion_outcomes)
        assert resumed.has_unmet_requirements() and not resumed.completed_action_ids()
    audit.write_text(json.dumps({"event": "approval_applied", "approval": approval}), encoding="utf-8")
    state.clear()
    resumed.reconcile_shell_approvals(service.shell_completion_outcomes, recover=True)
    assert resumed.completed_action_ids() == ["launch"]
    assert not resumed.pending_obligations() and not resumed.pending_receipts()
    assert resumed._actions["launch"]["outcome"]["exitCode"] == 0
    assert state == {}


def test_different_poll_target_or_unsettled_write_cannot_complete_launch():
    snapshot = {"sessionId": "process", "status": "finished", "exitCode": 0}
    for loop, requested in ((launch(), "other"), (launch(approval_record()), "process")):
        loop.record_action(kind="skill", tool=PROCESS, arguments={"action": "poll", "sessionId": requested},
                           raw_result={"session": snapshot}, outcome={"status": "ok"})
        assert loop._actions["launch"]["status"] == "running"


def test_control_invocation_failure_is_still_an_uncertain_write():
    def interrupted(_):
        raise RuntimeError("interrupted")

    payload = execute_control({"action": "write", "sessionId": "process"}, interrupted)
    assert payload["write"] is True
    assert payload["outcome"]["status"] == "unknown"


def test_empty_diff_cannot_override_failed_readback_or_nonzero_exit():
    for code, state in ((0, "unknown"), (1, "ready")):
        result = settle(approval_record(), {"exitCode": code, "processTreeIdle": True},
                        {"id": "snapshot", "status": state, "shellChanges": {}})
        assert result["outcome"]["status"] not in {"done", "ok"}

def approval_service(state, audit_path):
    service = object.__new__(AgentApprovalTransactionService)
    service._ports = SimpleNamespace(
        state=SimpleNamespace(approvals=state, shared_state_lock=RLock()), audit_log_path=audit_path,
    )
    return service


def test_cold_shell_resume_reads_missing_results_once_without_restoring_approvals(tmp_path):
    approval = approval_record()
    original = launch(approval)
    original.require_action(kind="shell", tool="shell", action_id="launch")
    settle(approval, {"exitCode": 0, "processTreeIdle": True},
           {"id": "snapshot", "status": "ready", "shellChanges": {"file": {}}})
    loop = AgentTaskLoop("resume", session_id="chat", task_id=original.task_id)
    loop.resume_pending_task({"receipts": original.pending_receipts(), "obligations": original.pending_obligations()})
    second = {**approval, "id": "second", "executionId": "other", "shellSessionId": "other-process",
              "taskContext": {**approval["taskContext"], "actionId": "second-launch"}}
    loop.record_action(kind="shell", tool="shell", arguments={}, action_id="second-launch",
                       raw_result={"status": "running", "pollTarget": {"tool": PROCESS, "arguments": {
                           "action": "poll", "sessionId": "other-process"}}},
                       outcome={"status": "pending", "references": {"approval": second}})
    audit = tmp_path / "approvals.jsonl"
    audit.write_text("incomplete\n", encoding="utf-8")
    events = [
        {"event": "approval_applied", "approval": approval},
        {"event": "approval_applied", "approval": {**second, "completionOutcome": {
            "status": "pending", "executionId": "other"}}},
    ]
    audit.with_suffix(".jsonl.1").write_text("\n".join(map(json.dumps, events)), encoding="utf-8")
    paths = []
    state = {}
    service = approval_service(state, lambda: paths.append(audit) or audit)
    loop.reconcile_shell_approvals(service.shell_completion_outcomes, recover=True)
    assert loop._actions["launch"]["status"] == "completed"
    assert not loop.pending_obligations()
    loop.reconcile_shell_approvals(service.shell_completion_outcomes)
    assert loop._actions["second-launch"]["status"] == "running"
    assert paths == [audit]
    assert state == {}
    assert service.find_shell_approval("approval") is None


def test_cold_shell_resume_ignores_other_tasks_and_never_overrides_live_state(tmp_path):
    approval = approval_record()
    loop = launch(approval)
    settle(approval, {"exitCode": 0}, {"id": "snapshot", "status": "ready"})
    audit = tmp_path / "approvals.jsonl"
    state = {}
    service = approval_service(state, lambda: audit)
    for changes in ({"taskId": "other"}, {"actionId": "other"}):
        other = {**approval, "taskContext": {**approval["taskContext"], **changes}}
        audit.write_text(json.dumps({"event": "approval_applied", "approval": other}), encoding="utf-8")
        loop.reconcile_shell_approvals(service.shell_completion_outcomes, recover=True)
        assert loop._actions["launch"]["status"] == "running"
    for changes in ({"executionId": "other"}, {"shellSessionId": "other"}, {"sessionId": "other"},
                    {"completionOutcome": {"status": "done"}}, {"targetTool": "different"}):
        audit.write_text(json.dumps({"event": "approval_applied", "approval": {**approval, **changes}}), encoding="utf-8")
        loop.reconcile_shell_approvals(service.shell_completion_outcomes, recover=True)
        assert loop._actions["launch"]["status"] == "running"
    state["approval"] = {**approval, "status": "applying"}
    service._ports.audit_log_path = lambda: pytest.fail("live approval must not read the audit")
    loop.reconcile_shell_approvals(service.shell_completion_outcomes, recover=True)
    assert loop._actions["launch"]["status"] == "running"


def test_shell_without_checkpoint_settles_done_on_zero_exit_and_fails_on_nonzero_exit():
    receipt = settle(approval_record(), {"exitCode": 0, "processTreeIdle": True}, None)
    assert receipt["outcome"]["status"] == "done"
    assert receipt["outcome"]["persistenceState"] == "not_applicable"
    assert receipt["outcome"]["summary"] == "Shell finished."

    loop = AgentTaskLoop("inspect", session_id="chat", task_id="task")
    action = loop.record_action(
        kind="shell",
        tool="vrcforge_shell_execute",
        arguments={"command": "inspect"},
        action_id="launch",
        raw_result=receipt["result"],
        outcome=receipt["outcome"],
    )
    gated = loop.gate_terminal({
        "nextStep": "done",
        "completionClaim": {"satisfied": True, "evidenceActionIds": [action["actionId"]]},
    })
    assert gated["nextStep"] == "done"

    failed = settle(approval_record(), {"exitCode": 1, "processTreeIdle": True}, None)
    assert failed["outcome"]["status"] not in {"done", "ok"}


def test_pending_write_never_uses_fallback_summary_as_readback_target():
    from agent_tool_result_contract import normalize_agent_tool_result

    outcome = normalize_agent_tool_result(
        {"ok": True, "status": "done"},
        fallback_summary="Shell finished.",
        write=True,
    )
    assert outcome["status"] == "pending"
    assert "readbackTarget" not in outcome
    assert "Shell finished." not in outcome["summary"]
    assert "Shell finished." not in outcome["next"]["instruction"]


@pytest.mark.parametrize("required", [False, True])
def test_only_a_confirmed_requested_kill_retires_an_optional_launch(required):
    loop = launch()
    if required:
        loop.require_action(kind="shell", tool="shell", action_id="launch")
    for action, status in [("kill", "running"), ("poll", "killed")]:
        args = {"action": action, "sessionId": "process"}
        raw = {"ok": True, "action": action, "session": {"sessionId": "process", "status": status,
                                                          "killed": True, "exitCode": 1}}
        payload = execute_control(args, lambda _: raw)
        loop.record_action(kind="write", tool=PROCESS, arguments=args, raw_result=payload,
                           outcome=payload["outcome"], action_id=action)
        if action == "kill":
            assert loop.action_blocks_completion("kill")
            assert loop._actions["kill"]["outcome"]["nextAction"] == loop._actions["launch"]["outcome"]["nextAction"]
            if not required:
                delivered = loop.gate_terminal({"nextStep": "done"})
                assert delivered["nextStep"] == "done"
                assert delivered["task"]["unconfirmedActions"] == {"launch": "exit", "kill": "stop"}
                assert not loop.completed_action_ids()
            resumed = AgentTaskLoop("inspect")
            resumed.resume_pending_task({"receipts": loop.pending_receipts(), "obligations": loop.pending_obligations()})
            loop = resumed
    assert loop._actions["launch"]["outcome"]["status"] == "failed"
    assert loop.action_blocks_completion("launch") is required
    assert not loop.action_blocks_completion("kill")


@pytest.mark.parametrize("status", ["killed", "finished", "timed_out", "termination_failed", "settlement_failed"])
def test_stop_terminal_snapshot_is_not_a_pending_write(status):
    args = {"action": "kill", "sessionId": "process"}
    raw = {"ok": True, "action": "kill", "session": {"sessionId": "process", "status": status,
           "killed": status == "killed", "terminationFailed": status == "termination_failed"}}
    payload = execute_control(args, lambda _: raw)
    outcome = payload["outcome"]
    assert outcome["status"] == ("failed" if status.endswith("_failed") else "done")
    assert status in outcome["summary"]
    assert not isinstance(outcome.get("nextAction"), dict)
    assert payload["result"] == raw
