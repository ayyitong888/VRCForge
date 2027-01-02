"""Check the facts on both sides of a native completion decision."""
import json

import pytest

from agent_runtime_event_projection import project_runtime_turn_event
from agent_task_loop import AgentTaskLoop
from backend.agent import unconfirmed
from backend.agent.turn_decision import ReplyDecision
from backend.agent.action_policy import native_incomplete_reply_reason
from backend.agent.completion_feedback import public_issues, public_summary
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


def _checklist_gateway(tmp_path, replies):
    gateway, model, reads = setup_gateway(tmp_path, replies)
    for name, handler in (("vrcforge_progress_replace", gateway.progress_writes.replace),
                          ("vrcforge_progress_create", gateway.progress_writes.create)):
        gateway.register_tool(name, "When to use: record progress. When NOT to use: read files.",
                              "plan/preview", handler, effect="session")
    return gateway, model, reads


def test_ordinary_finals_follow_the_current_checklist_across_a_pause(tmp_path):
    early = {"role": "assistant", "content": "A progress report."}
    gateway, model, reads = _checklist_gateway(tmp_path, [
        call("inspect", READER, {"path": "first.txt"}),
        call("add", "vrcforge_progress_create", {"title": "Compare both files"}),
        early, early, early,
    ])
    first = run(gateway, tmp_path, message="Compare two files.", maxAgenticTurns=10)
    assert first["plan"]["nextStep"] == "paused"
    assert first["plan"]["businessStatus"]["blockerReason"] == "unfinished_task_todos"
    assert first["plan"]["publicMessages"] == []
    assert all(early["content"] not in str(request["messages"]) for request in model.requests[3:])
    pending, = gateway.progress.model_context("native-session", str(tmp_path))["activeTodo"]
    model.replies = iter([
        call("look", READER, {"path": "second.txt"}), early, finish,
        call("resolved", "vrcforge_progress_replace", {"items": [
            {"id": pending["progressId"], "title": pending["title"], "status": "completed"}]}),
        {"role": "assistant", "content": "Compared."},
    ])
    # Resume the suspended invocation. A separate app message has its own reply boundary.
    second = gateway.turns.run_turn({"message": "Continue the comparison.", "sessionId": "native-session",
                                    "clientTurnId": "followup", "projectRoot": str(tmp_path)})
    assert first["task"]["taskId"] == second["task"]["taskId"]
    assert [item["path"] for item in reads] == ["first.txt", "second.txt"]
    assert second["plan"]["reply"] == "Compared."
    assert second["plan"]["nextStep"] == "done"
    assert "Compare both files" in str(_feedback(model.requests[7]))
    assert [(m["phase"], m["text"]) for m in second["plan"]["publicMessages"]] == [
        ("final_answer", "Compared."),
    ]


def test_user_can_resume_a_paused_comparison_after_an_independent_question(tmp_path):
    from tests.test_native_permission_modes import _set_mode

    answer = "Only the first file has been read."
    second_path = str(tmp_path / "second.txt")
    gateway, model, reads = _checklist_gateway(tmp_path, [
        call("open", "vrcforge_progress_create", {"title": "Compare both files"}),
        call("first", READER, {"path": "first.txt"}),
        call("lookup", READER, {"path": "notes.txt"}),
        {"role": "assistant", "content": answer},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    run(gateway, tmp_path, message="Compare two files.", maxAgenticTurns=2)
    prior = gateway.runtime_sessions.pending_task("native-session", str(tmp_path))
    item, = gateway.progress.model_context("native-session", str(tmp_path))["activeTodo"]
    gateway.goal.create_agent_goal({
        "chatId": "chat", "sessionId": "native-session", "projectRoot": str(tmp_path),
        "title": item["title"], "sourceMessageId": "original",
        "acceptanceChecks": [{"kind": "readback", "tool": READER, "arguments": {"path": second_path},
                              "result": {"text": "fixture-body"}}],
    })
    status = run(gateway, tmp_path, chatId="chat", clientTurnId="query", message="How far did you get?")
    assert status["plan"]["reply"] == answer and len(model.requests) == 4
    assert gateway.runtime_sessions.pending_task("native-session", str(tmp_path)) == prior
    assert not _feedback(model.requests[-1])
    model.replies = iter([
        call("second", READER, {"path": second_path}),
        call("complete", "vrcforge_progress_replace", {"items": [
            {"id": item["progressId"], "title": item["title"], "status": "completed"}]}),
        {"role": "assistant", "content": "Compared."},
    ])
    resumed = run(gateway, tmp_path, chatId="chat", clientTurnId="resume", message="Continue the comparison.")
    assert resumed["plan"]["reply"] == "Compared." and len(model.requests) == 7
    assert [row["path"] for row in reads] == ["first.txt", "notes.txt", second_path]
    assert not gateway.runtime_sessions.pending_task("native-session", str(tmp_path))
    completed, = gateway.progress.model_context("native-session", str(tmp_path))["activeTodo"]
    assert completed["status"] == "completed" and completed["instanceId"] == item["instanceId"]


def test_corrections_count_stalls_and_allow_a_shrinking_checklist(tmp_path):
    items = [{"id": key, "title": f"Inspect {key}"} for key in ("one", "two")]
    first = {**items[0], "status": "completed"}
    early = {"role": "assistant", "content": "Partway through."}
    gateway, _, reads = _checklist_gateway(tmp_path, [
        call("start", "vrcforge_progress_replace", {"items": items}),
        call("read-one", READER, {"path": "one"}), early, early,
        call("one", "vrcforge_progress_replace", {"items": [first, items[1]]}), early,
        call("read-two", READER, {"path": "two"}),
        call("both", "vrcforge_progress_replace", {"items": [first, {**items[1], "status": "completed"}]}),
        {"role": "assistant", "content": "Inspected both."},
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=10)
    assert [item["path"] for item in reads] == ["one", "two"]
    assert result["plan"]["reply"] == "Inspected both."


def test_partial_readback_progress_only_requests_remaining_evidence(tmp_path):
    early = {"role": "assistant", "content": "All done."}
    gateway, model, reads = setup_gateway(tmp_path, [
        call("start", READER, {"path": "source.txt"}), early, early, call("read-one", READER, {"path": "one.txt"}), early,
        call("read-two", READER, {"path": "two.txt"}), {"role": "assistant", "content": "Both confirmed."},
    ])
    gateway.progress_writes.replace({
        "sessionId": "native-session", "projectRoot": str(tmp_path),
        "items": [{"id": "both", "title": "Check both sources", "status": "in_progress",
                   "completionChecks": [{"tool": READER, "arguments": {"path": path}}
                                        for path in ("one.txt", "two.txt")]}],
    })
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert [item["path"] for item in reads] == ["source.txt", "one.txt", "two.txt"]
    assert result["plan"]["reply"] == "Both confirmed."
    correction = _feedback(model.requests[5])[-1]["content"]
    assert "two.txt" in correction and "one.txt" not in correction


def test_incomplete_notice_preserves_completed_work_on_live_and_history_views(tmp_path):
    early = {"role": "assistant", "content": "Finished."}
    gateway, _, _ = _checklist_gateway(tmp_path, [
        call("start", "vrcforge_progress_replace", {"items": [
            {"id": path, "title": title, "completionChecks": [{"tool": READER, "arguments": {"path": path}}]}
            for path, title in (("one.txt", "Read the first file"), ("two.txt", "Compare the second file"))]}),
        call("read", READER, {"path": "one.txt"}), early, early, early,
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    event = project_runtime_turn_event({**result, "continuationSource": "foreground_completed"})
    for view in (result, event, project_response(result)):
        status = view["plan"]["businessStatus"]
        assert status["completedWork"] == "Read the first file"
        assert [item["title"] for item in status["issues"]] == ["Compare the second file"]


def test_stop_keeps_written_result_and_plan_without_resending_dialogue(tmp_path):
    from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode

    project = tmp_path / "UnityProject"
    scope = {"sessionId": "native-session", "projectRoot": str(project)}

    def stop(_request):
        assert gateway.runtime_sessions.mark_cancel_requested(session_id=scope["sessionId"], client_turn_id="native-turn")
        return call("stopped", "vrcforge_runtime_action", {"action": "reply", "reply": "Discard this draft."})

    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [
        call("begin", "vrcforge_runtime_action", {"action": "enter_execution"}),
        call("change", "fixture_write", {"projectRoot": str(project), "value": "retained-value"}), stop,
    ])
    _set_mode(gateway, "roslyn_full_auto")
    gateway.progress_writes.replace({**scope, "items": [{"id": "one", "title": "Initial setup", "status": "completed"}]})
    response = run(gateway, project, message="Withdraw this request.")
    assert response["plan"]["nextStep"] == "cancelled" and len(invoked) == 1
    assert (project / "after.txt").read_text(encoding="utf-8") == "retained-value"
    restarted, model, later = _write_gateway_for_mode(tmp_path, [{"role": "assistant", "content": "Already applied."}])
    _set_mode(restarted, "roslyn_full_auto")
    run(restarted, project, clientTurnId="follow-up", message="Is it done?")
    messages = model.requests[0]["messages"]
    assert "Withdraw this request." not in str(messages) and "Discard this draft." not in str(messages)
    assert any(row["role"] == "tool" and "retained-value" in str(row) for row in messages)
    assert not later and restarted.progress.list(session_id=scope["sessionId"], project_root=str(project))["items"][0]["status"] == "completed"


@pytest.mark.parametrize("citation,status", [
    ("missing", "failed"), ("inspect", "superseded"), ("inspect", "completed"),
])
def test_incomplete_claim_can_report_a_blocker_without_a_failed_action(citation, status):
    loop = AgentTaskLoop("Inspect a resource")
    claim = {"satisfied": False, "evidenceActionIds": [citation]}
    plan = {"nextStep": "done", "completionClaim": claim}
    task = {"status": "failed", "actions": [{"actionId": "inspect", "status": status,
            "outcome": {"ready": False, "blockingReasons": ["Unavailable"]}}]}
    reason = native_incomplete_reply_reason(
        plan, {**plan, "task": task}, native_binding=True, child_read_only=False, task_loop=loop,
        active_todo=[], unfinished_todos=[{"progressId": "unfinished"}],
    )
    assert reason == ""
    assert task["status"] == "failed"


@pytest.mark.parametrize("satisfied", [True, False, None])
def test_delivery_after_selected_scope_cancellation_does_not_verify_unperformed_checks(tmp_path, satisfied):
    from backend.agent.todo_gate_hooks import bind_completion_receipts
    from backend.tasks.progress import ProgressTurn

    gateway, _, _ = setup_gateway(tmp_path, [])
    task = AgentTaskLoop("Check both outfits", task_id="original")
    scope = {"sessionId": "native-session", "projectRoot": str(tmp_path)}
    answer = "取消剩余补查，按当前版本交付"
    turn = ProgressTurn("native-session", str(tmp_path), "", None, (), task_id=task.task_id)
    token = gateway.progress.turn.set(turn)
    writes = gateway.progress_writes
    writes.replace({**scope, "items": [
        {"id": "fit", "title": "Standing pose", "status": "completed"},
        {"id": "extra", "title": "Inspect movement", "status": "in_progress", "completionChecks": [
            {"tool": READER, "arguments": {"path": "movement.txt"}}]},
    ]})
    question = gateway.questions.create({**scope, "kind": "visual_checkpoint", "question": "Check the boots?",
                                         "reviewedTodoIds": ["extra"]})["question"]
    old = question["questionId"]
    gateway.questions.answer(old, {**scope, "resolution": "fail", "answer": "Check movement first."})
    with bind_completion_receipts(gateway.progress, "vrcforge_progress_update", [], [("q", answer)]):
        changed = writes.update("extra", {**scope, "status": "cancelled", "title": answer})
    gateway.progress.turn.reset(token)
    assert changed["readbackVerified"]
    gateway, _, _ = setup_gateway(tmp_path, [])
    todo = gateway.progress.find("extra", scope)
    assert todo["status"] == "cancelled" and not todo.get("pendingVisualReviewIds")
    assert not todo.get("withdrawnVisualReviews")
    assert todo["completionChecks"] and not todo["completionEvidence"]
    [review] = gateway.questions.unresolved_visual_feedback(session_id="native-session", project_root=str(tmp_path))
    assert review["questionId"] == old
    gateway.questions.visual_feedback({**scope, "questionId": old, "status": "resolved", "summary": answer})
    reviews = gateway.questions.unresolved_visual_feedback(session_id="native-session", project_root=str(tmp_path))
    assert not reviews
    task.record_action(kind="skill", tool=READER, action_id="checked", arguments={}, raw_result={"ok": True}, outcome={"status": "ok"})
    plan = {"nextStep": "done", "reply": "Delivered. The movement check was cancelled.",
            "completionClaim": {} if satisfied is None else {"satisfied": satisfied}}
    assessed = task.gate_terminal(plan)
    assert assessed["nextStep"] == "done"
    expected = "incomplete" if satisfied is False else "reported"
    assert assessed["task"]["status"] == expected
    assert assessed["task"]["actions"][-1]["status"] == "completed"
    common = dict(active_todo=[todo], native_binding=True, child_read_only=False, task_loop=task, visual_feedback=reviews)
    assert not native_incomplete_reply_reason(plan, assessed, **common)
    if satisfied is True:
        task.require_action(kind="shell", tool="shell", action_id="unconfirmed")
        assert native_incomplete_reply_reason(plan, assessed, **common) == "missing_acceptance_receipt"
        assert task.pending_obligations()[0]["actionId"] == "unconfirmed"


def test_only_the_task_that_created_a_live_item_can_resume_it(tmp_path):
    existing = {"id": "prior", "title": "Previous request", "status": "pending"}
    gateway, model, reads = _checklist_gateway(tmp_path, [
        call("retain", "vrcforge_progress_replace", {"items": [existing,
             {"id": "new", "title": "Cannot proceed", "status": "blocked"}]}),
        call("read", READER, {"path": "status.txt"}),
        {"role": "assistant", "content": "Here is the status."},
    ])
    gateway.progress_writes.replace({"sessionId": "native-session", "projectRoot": str(tmp_path),
                                     "items": [existing]})
    result = run(gateway, tmp_path, message="Read the status.")
    assert result["plan"]["reply"] == "Here is the status."
    assert len(model.requests) == 3 and len(reads) == 1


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
    assert response["task"]["taskId"] != "prior" and not response["task"]["requirements"]
    pending = gateway.runtime_sessions.pending_task("native-session", str(tmp_path))
    assert pending["taskId"] == "prior"
    previous, = pending["obligations"]
    assert previous["actionId"] == "earlier" and previous["generation"] == 0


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
    assert result["task"]["status"] == "reported"
    assert not result["task"]["requirements"]
    assert result["task"]["actions"][-1]["status"] == "completed"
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
    # Independent evidence permits a report without retroactively correcting the failed command.
    assert loop.action_blocks_completion("first") is (required or exit_code != 0)
    if not corrected:
        assert first["status"] == "failed"


def test_unconfirmed_result_names_its_source_without_leaking_the_command():
    note = unconfirmed.notice({"job": "shell"}, [
        {"actionId": "job", "tool": "unity_shell", "status": "unknown",
         "outcome": {"why": "The editor stopped responding.", "exitCode": 1, "command": "private"}},
        {"actionId": "other", "tool": "unrelated", "outcome": {"status": "ok"}},
    ])
    assert "unity_shell" in note and "editor stopped responding" in note and "exitCode=1" in note
    assert "private" not in note and "unrelated" not in note


def test_unconfirmed_exception_stays_in_the_receipt_not_the_final_answer():
    diagnostic = "Object not unique: marker\n  at Example.Lookup.Resolve (string name) in R:\\private work\\source.cs:42"
    outcome = {"why": diagnostic, "summary": diagnostic, "errorCode": diagnostic}
    action = {"actionId": "a", "tool": "capture_probe", "status": "unknown", "outcome": outcome}
    note = unconfirmed.notice({"a": "write"}, [action])
    assert "未确认" in note and "重试前" in note and "1" in note
    assert "capture_probe" not in note and "unknown" not in note and "private" not in note
    assert "Example.Lookup" not in note and len(note.splitlines()) == 1
    assert outcome["errorCode"] == diagnostic
    assert public_issues([{"code": diagnostic, "summary": diagnostic}, {"code": "target_missing"}]) == [
        {"summary": "Object not unique: marker"}, {"code": "target_missing"},
    ]


@pytest.mark.parametrize("path", [r"R:\private work\source.cs", r"\\server\private work\file", "/home/private/source"])
def test_failure_summary_keeps_the_reason_without_machine_paths(path):
    summary = public_summary(f"Cannot open '{path}'")
    assert "Cannot open" in summary and "private" not in summary and "source" not in summary


def test_stored_host_diagnostics_are_private_in_live_and_history_projections():
    reason = "Object not unique: marker"
    diagnostic = reason + r" at Example.Lookup.Resolve (string name) in R:\private work\source.cs:42"
    note = "有操作未确认。\n- capture_probe · unknown · " + diagnostic
    text = "User-requested result in Assets/My Scene."
    reply = text + "\n\n" + note
    mid = "turn:unconfirmed-actions"
    raw = {
        "sessionId": "session", "turnId": "turn", "continuationSource": "foreground_completed",
        "plan": {"reply": reply, "summary": reply[:-4], "publicMessages": [
            {"id": "turn:model:1", "phase": "final_answer", "text": text},
            {"id": mid, "phase": "final_answer", "text": note},
        ]},
        "timeline": [
            {"id": "result", "kind": "tool_result", "sequence": 1,
             "payload": {"status": "unknown", "tool": "capture_probe", "summary": diagnostic}},
            {"id": "final", "kind": "assistant", "sequence": 2, "payload": {"messageId": mid, "summary": note}},
        ],
    }
    for view in (project_response(raw), project_runtime_turn_event(raw)):
        assert "private" not in json.dumps(view) and "Example.Lookup" not in json.dumps(view)
        plan = view["plan"]
        assert plan["reply"] == plan["summary"] == text + "\n\n有操作未确认。"
        assert plan["publicMessages"][0]["text"] == text
        assert plan["publicMessages"][1]["text"] == view["timeline"][1]["payload"]["summary"] == "有操作未确认。"
        assert view["timeline"][0]["payload"]["summary"] == reason
    assert raw["plan"]["reply"] == reply and raw["timeline"][1]["payload"]["summary"] == note


def test_held_final_answer_is_not_relabelled_as_public_progress():
    plan = {"planner": "llm", "reply": "The checks are complete."}
    decision = ReplyDecision(plan, {}, {}, final_candidate=True, held=True)
    model_messages = {}
    published = []

    progress = decision.publish(
        model_messages, lambda rows, **kwargs: published.extend(rows), "turn", 68, continuing=True,
    )

    assert progress is False
    assert model_messages == {}
    assert published == []


def test_held_final_keeps_separately_authored_commentary():
    plan = {
        "planner": "llm",
        "reply": "The checks are complete.",
        "publicMessages": [
            {"id": "commentary", "text": "I am checking the remaining item.", "phase": "commentary"},
            {"id": "final", "text": "The checks are complete.", "phase": "final_answer"},
        ],
    }
    decision = ReplyDecision(plan, {}, {}, final_candidate=True, held=True)
    model_messages = {}
    published = []

    progress = decision.publish(
        model_messages, lambda rows, **kwargs: published.extend(rows), "turn", 69, continuing=True,
    )

    assert progress is True
    assert list(model_messages) == ["commentary"]
    assert [row["id"] for row in published] == ["commentary"]
    assert published[0]["phase"] == "commentary"
