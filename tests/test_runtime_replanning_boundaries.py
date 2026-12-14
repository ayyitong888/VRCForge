import json

import pytest

from agent_general_no_progress import LOOP_STOP_THRESHOLD
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


def invalid_read(call_id):
    return call(call_id, "vrcforge_read_text_file", {"path": False})


def test_two_invalid_calls_do_not_stop_a_corrected_third_call(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        invalid_read("wrong-1"), invalid_read("wrong-2"),
        call("corrected", "vrcforge_read_text_file", {"path": "readable.txt"}), finish,
    ])

    result = run(gateway, tmp_path)

    assert len(model.requests) == 4
    assert [params["path"] for params in invoked] == ["readable.txt"]
    assert result["plan"]["nextStep"] == "done"
    rejected = [step for step in result["steps"] if step["kind"] == "planner_validation"]
    assert [step["issues"] for step in rejected] == [[{"path": "path", "code": "wrong_type", "expected": "string"}]] * 2


def test_repeated_invalid_calls_use_the_shared_no_progress_limit(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [invalid_read(f"bad-{index}")
                                                     for index in range(LOOP_STOP_THRESHOLD)])

    result = run(gateway, tmp_path, maxAgenticTurns=LOOP_STOP_THRESHOLD + 1)

    assert not invoked
    assert len(model.requests) == LOOP_STOP_THRESHOLD
    assert result["plan"]["nextStep"] == "loop_suppressed"
    assert result["plan"]["businessStatus"]["code"] == "tool_loop_repeated"


@pytest.mark.parametrize("error_code", ["shell_auto_review_denied", "shell_auto_review_unavailable"])
def test_shell_review_rejection_stays_authoritative_and_allows_a_dedicated_read(tmp_path, monkeypatch, error_code):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("shell-review", "vrcforge_runtime_action", {"action": "shell", "shell_command": "Get-Content notes.txt"}),
        call("dedicated-read", "vrcforge_read_text_file", {"path": "notes.txt"}), finish,
    ])
    shell_attempts = []

    def rejected_shell(params, **kwargs):
        shell_attempts.append(params["command"])
        return {"ok": False, "status": "rejected", "error": "The independent reviewer did not authorize this command.",
                "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
                "errorDetails": {"error": {"type": "permission", "code": error_code, "retryable": False}}}

    monkeypatch.setattr(gateway.shell, "execute", rejected_shell)
    result = run(gateway, tmp_path)

    assert shell_attempts == ["Get-Content notes.txt"]
    assert [params["path"] for params in invoked] == ["notes.txt"]
    assert result["steps"][0]["outcome"]["error"]["code"] == error_code
    assert error_code in json.dumps(model.requests[1], ensure_ascii=False)
    assert result["plan"]["nextStep"] == "done", [
        (action["kind"], action["status"], action["outcome"]["verification"])
        for action in result["task"]["actions"]
    ]
    assert gateway.runtime_runs.list_runs(client_turn_id="native-turn")["runs"][0]["status"] == "completed"
    from agent_task_loop import settled_action_keys, settled_failure
    settled = settled_action_keys(result["plan"])
    assert settled_failure("shell", result["shell"], settled)
    assert not settled_failure("shell", {**result["shell"], "actionId": "another"}, settled)


@pytest.mark.parametrize("required", [False, True])
def test_shell_preflight_rejection_preserves_only_declared_obligations(tmp_path, monkeypatch, required):
    from agent_task_loop import AgentTaskLoop, _bounded_action
    from backend.agent.tool_actions import TurnToolDispatch
    from tests.test_agent_shell_service import service

    shell, approvals, processes, _ = service(tmp_path)
    monkeypatch.setattr(shell, "_execute_direct", lambda *a, **kw: pytest.fail("unexpected dispatch"))
    monkeypatch.setattr(shell, "_request_shell_approval", lambda *a, **kw: pytest.fail("unexpected approval"))
    arguments = {"command": "Get-Location", "host": "remote"}
    dispatch = TurnToolDispatch("session", "client", "turn", "chat", "", False, "agent", "")
    raw = dispatch.execute_shell(
        shell, step_tool="shell", command=arguments["command"], shell_cwd=str(tmp_path),
        shell_workspace_root=str(tmp_path), shell_step_params=arguments, summary="inspect",
        action_approval_seed=lambda **kwargs: {}, unity_shell_access=False,
        bound_shell_project="", shell_poll_allowed=lambda: False,
    )
    assert raw["status"] == "rejected" and not approvals.requests and not processes.spawn_calls
    loop = AgentTaskLoop("inspect")
    if required:
        loop.require_action(kind="shell", tool="shell", arguments=arguments)
    action = loop.record_action(kind="shell", tool="shell", arguments=arguments,
                                raw_result=raw, outcome=raw["outcome"])
    resumed = AgentTaskLoop("inspect", _requirements=loop._requirements)
    resumed._actions[action["actionId"]] = _bounded_action(action)
    assert bool(resumed.pending_obligations()) is required
    assert action["status"] == "failed" and action["outcome"]["status"] == "not_executed"
    if required:
        assert resumed.pending_obligations()[0]["verificationProfile"] == "shell_exit_zero"


@pytest.mark.parametrize("facts", [
    {"status": "failed", "toolRoutingStarted": True, "mutationStarted": False, "committed": False},
    {"status": "not_executed", "mutationStarted": False, "committed": False},
    {"status": "not_executed", "toolRoutingStarted": False, "mutationStarted": False,
     "committed": False, "mutationMayHaveStarted": True},
    {"status": "unknown"},
])
def test_shell_error_code_cannot_clear_executed_or_uncertain_attempt(facts):
    from agent_task_loop import AgentTaskLoop

    loop = AgentTaskLoop("inspect")
    outcome = {**facts, "error": {"code": "unity_project_shell_scope"}}
    action = loop.record_action(kind="shell", tool="shell", arguments={"command": "check"},
                                raw_result=outcome, outcome=outcome)
    assert loop.action_blocks_completion(action["actionId"])
