"""Check the facts on both sides of a native completion decision."""
import json

import pytest

from agent_runtime_event_projection import project_runtime_turn_event
from agent_task_loop import AgentTaskLoop
from backend.agent import unconfirmed
from backend.agent.completion_feedback import public_summary
from backend.agent.settlement import apply_completion_gates
from backend.tasks.subagents import child_terminal_result
from chat_display_projection import project_response
from tests.test_native_runtime_gateway import call, finish, run, setup_gateway


READER = "vrcforge_read_text_file"


def _todo(gateway, root):
    gateway.progress_writes.replace({
        "sessionId": "native-session", "projectRoot": str(root),
        "items": [{"id": "read", "title": "Check installation", "status": "in_progress",
                   "completionChecks": [{"tool": READER, "arguments": {"path": "receipt.txt"}}]}],
    })


def _feedback(request):
    return [m for m in request["messages"]
            if "runtime_completion_feedback" in str(m) or "Runtime completion feedback" in str(m)]


@pytest.mark.parametrize("text", [True, False])
def test_native_correction_names_current_check_and_can_satisfy_it(tmp_path, text):
    proposal = ({"role": "assistant", "content": "Premature."} if text else
                call("attempt", "vrcforge_runtime_action", {
                    "action": "reply", "reply": "Premature.", "completion_claim": {"satisfied": True}}))

    def correct(request):
        feedback, = _feedback(request)
        data = json.loads(feedback["content"][feedback["content"].index("{"):])
        guidance = data["observations"][0]["next"]
        check, = guidance["outstandingChecks"]["data"]["checks"]
        return call("read-correct-file", check["tool"], check["expectedArguments"])

    gateway, model, invoked = setup_gateway(tmp_path, [
        call("other", READER, {"path": "other.txt"}), proposal, correct,
        {"role": "assistant", "content": "Checked the receipt."},
    ])
    _todo(gateway, tmp_path)
    response = run(gateway, tmp_path)
    feedback, = _feedback(model.requests[2])
    assert feedback["role"] == ("system" if text else "tool")
    if not text:
        assert feedback["tool_call_id"] == "attempt"
    assert "Check installation" in feedback["content"] and READER in feedback["content"]
    assert [args["path"] for args in invoked] == ["other.txt", "receipt.txt"]
    assert len(model.requests) == 4
    assert response["plan"]["reply"] == "Checked the receipt."
    assert "businessStatus" not in response["plan"]


def test_new_question_can_explain_without_claiming_or_clearing_a_prior_check(tmp_path):
    answer = "The earlier attempt lacks the file receipt."
    gateway, model, invoked = setup_gateway(tmp_path, [{"role": "assistant", "content": answer}] * 3)
    _todo(gateway, tmp_path)
    gateway.runtime_sessions.set_pending_obligations("native-session", [
        {"kind": "skill", "tool": READER, "verificationProfile": "", "generation": 0}
    ], project_root=str(tmp_path), task_id="prior")
    response = run(gateway, tmp_path, message="Why did the last turn report a failure?")
    assert len(model.requests) == 1 and not invoked
    assert response["plan"]["reply"] == answer and response["plan"]["nextStep"] == "done"
    assert response["task"]["status"] != "completed"
    assert gateway.runtime_sessions.pending_task("native-session", str(tmp_path))["obligations"]
    assert not gateway.progress.model_context("native-session", str(tmp_path))["activeTodo"][0]["completionEvidence"]


def test_new_question_with_its_own_readback_can_answer_and_keep_previous_shell_obligation(tmp_path):
    gateway, model, invoked = setup_gateway(tmp_path, [
        call("readback", READER, {"path": "status.txt"}), finish, finish, finish,
    ])
    gateway.runtime_sessions.set_pending_obligations("native-session", [
        {"kind": "shell", "tool": "shell", "actionId": "earlier", "generation": 0, "verificationProfile": ""}
    ], project_root=str(tmp_path), task_id="prior")
    response = run(gateway, tmp_path, message="Why was this reported as failed?")
    assert len(model.requests) == 2 and len(invoked) == 1
    assert response["plan"]["reply"] == "Checked" and response["plan"]["nextStep"] == "done"
    assert gateway.runtime_runs.list_runs(client_turn_id="native-turn")["runs"][0]["status"] == "completed"
    assert response["task"]["status"] != "completed"
    previous, = gateway.runtime_sessions.pending_task("native-session", str(tmp_path))["obligations"]
    assert previous["actionId"] == "earlier"


def test_verified_goal_does_not_convert_an_optional_shell_exit_into_an_obligation(tmp_path, monkeypatch):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("probe", "vrcforge_runtime_action", {"action": "shell", "shell_command": "python -c check"}),
        call("readback", READER, {"path": "receipt.txt"}), finish, finish, finish,
    ])
    gateway.runtime_sessions.set_pending_obligations("native-session", [
        {"kind": "skill", "tool": READER, "generation": 0, "verificationProfile": "canonical_tool_result"}
    ], project_root=str(tmp_path), task_id="install")
    monkeypatch.setattr(gateway.shell, "execute", lambda *a, **kw: {
        "ok": False, "status": "executed", "result": {"ok": False, "exitCode": 1,
            "stderr": "SyntaxError", "processTreeIdle": True},
    })
    result = run(gateway, tmp_path)
    assert result["steps"][0]["outcome"]["status"] == "failed"
    assert len(model.requests) == 3 and result["plan"]["nextStep"] == "done"
    assert result["task"]["status"] == "completed"
    assert result["task"]["actions"][0]["status"] == "failed"
    assert not gateway.runtime_sessions.pending_task("native-session", str(tmp_path))
    assert gateway.runtime_runs.list_runs(client_turn_id="native-turn")["runs"][0]["status"] == "completed"


def test_declared_failure_has_exact_tool_and_result_in_every_projection():
    loop = AgentTaskLoop("Install the Core")
    steps = []
    failures = {}
    for tool, code in (("shell", 7), ("unity_shell", 1)):
        result = {"exitCode": code, "stderr": "private debug text", "command": "private command"}
        outcome = {"status": "failed", "error": {"code": "tool_failed"},
                   "summary": "Process failed. Bearer private-token"}
        entry = loop.record_action(kind="shell", tool=tool, arguments={}, action_id=tool,
                                   raw_result=result, outcome=outcome)
        failures[entry["actionId"]] = entry["outcome"]
        steps.append({**entry, "result": result})
    loop.record_action(kind="skill", tool="vrcforge_core_upgrade_status", arguments={},
                       raw_result={"ok": True, "ready": True}, outcome={"status": "ok"})
    plan = apply_completion_gates({"nextStep": "done"}, pending_question=None,
                                   unresolved_completion_outcomes=failures, task_loop=loop,
                                   pending_approval_outcome=None, native_binding=True, loop_state=steps)
    raw = {"plan": loop.gate_terminal(plan), "turnId": "turn", "sessionId": "session", "clientTurnId": "client",
           "continuationSource": "foreground_completed"}
    for response in (raw, project_response(raw), project_runtime_turn_event(raw)):
        notice = response["plan"]["businessStatus"]
        issue, = notice["issues"]
        assert issue["tool"] == "unity_shell" and issue["status"] == "failed" and issue["exitCode"] == 1
        assert "Process failed" in issue["summary"]
        assert "private" not in json.dumps(notice)
    child = child_terminal_result(raw, raw["plan"], "failed", execution_worker=True)
    assert "unity_shell" in child["error"] and "exitCode=1" in child["error"]
    assert "private" not in child["error"]


def test_only_process_failure_is_not_completion_and_model_can_report_blocker(tmp_path, monkeypatch):
    gateway, model, _ = setup_gateway(tmp_path, [
        call("check", "vrcforge_runtime_action", {"action": "shell", "shell_command": "inspect"}),
        call("premature", "vrcforge_runtime_action", {
            "action": "reply", "reply": "Complete.", "completion_claim": {"satisfied": True},
        }),
        {"role": "assistant", "content": "The check exited with code 9."},
        {"role": "assistant", "content": "There was a problem with the command."},
    ])
    monkeypatch.setattr(gateway.shell, "execute", lambda *a, **kw: {
        "ok": False, "status": "executed", "result": {"ok": False, "exitCode": 9, "processTreeIdle": True},
    })
    result = run(gateway, tmp_path)
    assert result["plan"]["nextStep"] == "tool_failed"
    feedback, = _feedback(model.requests[2])
    observation, = json.loads(feedback["content"])["observations"]
    assert observation["why"] == "tool_failed"
    problem, = observation["next"]["issues"]
    assert problem["tool"] == "shell" and problem["exitCode"] == 9
    assert result["plan"]["reply"] == "The check exited with code 9."
    run(gateway, tmp_path, message="What went wrong?", clientTurnId="followup")
    notices = [m["content"] for m in model.requests[-1]["messages"]
               if m["role"] == "system" and "turn_stopped" in str(m)]
    assert any("tool_failed" in text and '"exitCode": 9' in text for text in notices)


@pytest.mark.parametrize("receipt", [
    {"processTreeIdle": False}, {"timedOut": True}, {"terminationFailed": True}, {"commitState": "unknown"},
])
def test_uncertain_shell_is_not_settled_by_an_independent_success(receipt):
    loop = AgentTaskLoop("Inspect the project")
    loop.require_action(kind="skill", tool=READER)
    failure = loop.record_action(kind="shell", tool="shell", arguments={}, outcome={"status": "failed"},
                                 raw_result={"processTreeIdle": True, "exitCode": 1, **receipt})
    loop.record_action(kind="skill", tool=READER, arguments={}, outcome={"status": "ok"}, raw_result={"ok": True})
    assert loop.action_blocks_completion(failure["actionId"])


@pytest.mark.parametrize(("source", "summary"), [
    ("409: {'private': 'body'}", "HTTP 409"),
    ("HTTP 500: [\"private\"]", "HTTP 500"),
    ('HTTP 400: {"error":{"message":"Unsupported effort","code":"invalid_value"},"request":"private"}',
     "HTTP 400 invalid_value Unsupported effort"),
])
def test_transport_envelopes_are_not_failure_explanations(source, summary):
    assert public_summary(source) == summary


@pytest.mark.parametrize("linked,required,exit_code,corrected", [
    (True, False, 0, True), (False, False, 0, False), (True, True, 0, False), (True, False, 2, False),
])
def test_shell_correction_needs_a_link_and_a_confirmed_result(linked, required, exit_code, corrected):
    loop = AgentTaskLoop("Inspect a package")
    if required:
        loop.require_action(kind="shell", tool="shell", action_id="first")
    loop.record_action(kind="shell", tool="shell", arguments={"command": "inspect"}, action_id="first",
                       raw_result={"processTreeIdle": True, "exitCode": 1}, outcome={"status": "failed"})
    result = loop.record_action(
        kind="shell", tool="shell", arguments={"command": "inspect fixed"}, action_id="second",
        correction_for_action_id="first" if linked else "", raw_result={"processTreeIdle": True, "exitCode": exit_code},
        outcome={"status": "ok" if not exit_code else "failed"},
    )
    first = loop.snapshot()["actions"][0]
    assert first["outcome"]["status"] == "failed" and first["outcome"]["exitCode"] == 1
    assert (first["status"] == "superseded") is corrected
    assert (result.get("correctedActionId") == "first") is corrected
    assert bool(loop.pending_obligations()) is (required and not corrected)
    assert loop.action_blocks_completion("first") is not corrected


def test_unconfirmed_result_names_its_source_without_leaking_the_command():
    note = unconfirmed.notice({"job": "shell"}, [
        {"actionId": "job", "tool": "unity_shell", "status": "unknown",
         "outcome": {"why": "The editor stopped responding.", "exitCode": 1, "command": "private"}},
        {"actionId": "other", "tool": "unrelated", "outcome": {"status": "ok"}},
    ])
    assert "unity_shell" in note and "editor stopped responding" in note and "exitCode=1" in note
    assert "private" not in note and "unrelated" not in note
