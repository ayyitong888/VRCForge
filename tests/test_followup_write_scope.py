"""Fresh requests carry prior results, never prior authority."""
import json

import pytest

from backend.approval.review import review_auto_approval
from tests.test_native_permission_modes import _set_mode, _write_gateway_for_mode
from tests.test_native_runtime_gateway import call, finish, run


def _write(tmp_path, key, value):
    return call(key, "fixture_write", {"projectRoot": str(tmp_path / "UnityProject"), "value": value})


@pytest.mark.parametrize("mode", ["roslyn_full_auto", "auto"])
def test_followup_reviews_current_request_and_preserves_original_result(tmp_path, mode):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        _write(tmp_path, "first", "final"), finish, _write(tmp_path, "unrequested", "replacement"), finish,
    ])
    _set_mode(gateway, mode)
    service = gateway.approval_transactions
    service.auto_approval_reviewer = lambda _: "allow_auto"
    project = tmp_path / "UnityProject"
    run(gateway, project, message="Make the final version", clientTurnId="first")
    reviews = []

    def review(record):
        def decide(prompt):
            reviews.append(json.loads(prompt.splitlines()[-1]))
            return '{"decision":"manual"}'
        return review_auto_approval(record, decide)

    service.auto_approval_reviewer = review
    status_request = "What was the last confirmed result?"
    result = run(gateway, project, message=status_request, clientTurnId="second")
    assert [entry["value"] for entry in invoked] == ["final"]
    assert (project / "after.txt").read_text() == "final"
    assert result["write"]["status"] == "awaiting_approval"
    assert len(reviews) == 1 and reviews[0]["userObjective"] == status_request
    assert reviews[0]["arguments"]["value"] == "replacement"
    assert "Make the final version" not in json.dumps(reviews[0])


def test_followup_cannot_apply_other_candidate_from_same_response(tmp_path):
    from tests.test_native_multi_call_admission import _receipt
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        _receipt(_write(tmp_path, "one", "chosen"), _write(tmp_path, "two", "other")), finish,
    ])
    _set_mode(gateway, "roslyn_full_auto")
    reviewed = []
    def review(record):
        reviewed.append(record["arguments"]["value"])
        return "allow_auto" if reviewed[-1] == "chosen" else "manual"
    gateway.approval_transactions.auto_approval_reviewer = review
    run(gateway, tmp_path / "UnityProject", message="Apply only the selected variant", clientTurnId="next",
        history=[{"role":"user", "text":"Compare alternatives", "messageId":"previous"}])
    assert reviewed == ["chosen", "other"]
    assert [row["value"] for row in invoked] == ["chosen"]


def test_edit_discards_only_dialogue_preserving_receipt_pairs(tmp_path):
    gateway, model, invoked = _write_gateway_for_mode(tmp_path, [
        _write(tmp_path, "created", "final"), finish, {"role":"assistant", "content":"I checked the result."},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    project = tmp_path / "UnityProject"
    run(gateway, project, message="Create the original", clientTurnId="source")
    run(gateway, project, clientTurnId="edit-second", message="How far did it get?",
        _humanUserMessageSource={"source": "app_user_message", "sessionId": "native-session",
            "projectRoot": str(project), "clientTurnId": "edit-second", "message": "How far did it get?",
            "replacesClientTurnId": "source"})
    messages = model.requests[-1]["messages"]
    assert not any(m.get("role")=="user" and m.get("content")=="Create the original" for m in messages)
    assert any(m.get("content")=="How far did it get?" for m in messages)
    assert [c["id"] for m in messages for c in m.get("tool_calls", [])] == ["created"]
    assert [m["tool_call_id"] for m in messages if m.get("role") == "tool"] == ["created"]
    assert len(invoked) == 1


def test_full_mode_has_no_review_for_fresh_work_or_read_only_followup(tmp_path):
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [
        _write(tmp_path, "one", "base"), _write(tmp_path, "two", "final"), finish,
        {"role": "assistant", "content": "The last verified value is final."},
    ])
    _set_mode(gateway, "roslyn_full_auto")
    reviewed = []
    gateway.approval_transactions.auto_approval_reviewer = lambda record: reviewed.append(record) or "manual"
    run(gateway, tmp_path / "UnityProject", message="Apply both changes", clientTurnId="start")
    run(gateway, tmp_path / "UnityProject", message="Where did we stop?", clientTurnId="status")
    assert [row["value"] for row in invoked] == ["base", "final"]
    assert reviewed == []


def test_no_reviewer_cannot_reuse_old_approval_or_direct_wrapper(tmp_path):
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [
        _write(tmp_path, "original", "base"), finish, _write(tmp_path, "reproposed", "base"), finish,
    ])
    _set_mode(gateway, "roslyn_full_auto")
    service = gateway.approval_transactions
    service.auto_approval_reviewer = None
    project = tmp_path / "UnityProject"
    run(gateway, project, message="Apply the base", clientTurnId="start")
    previous = service.list_approvals()[0]
    second = run(gateway, project, message="How did that go?", clientTurnId="next")
    assert second["write"]["status"] == "awaiting_approval"
    assert second["approval_id"] != previous["id"] and len(invoked) == 1
    direct = []
    gateway.register_tool("fixture_legacy", "Write only when requested.", "write/fixture", direct.append, write=True)
    result = service._execute_write_request("fixture_legacy", {"projectRoot": str(project)}, "fixture",
        task_context={"objective": "Apply the base", "currentWriteRequest": {"text": "How did that go?"}})
    assert result["status"] == "not_executed" and not direct
    malformed = service._execute_write_request("fixture_write", {"projectRoot": str(project), "value": "unbound"},
        "fixture", task_context={"currentWriteRequest": {"text": "How did that go?"}})
    assert malformed["status"] == "not_executed" and len(invoked) == 1


def test_full_mode_shell_proposal_uses_followup_instead_of_old_objective(tmp_path):
    from tests.test_agent_shell_service import AgentGateway, FakeProcessOwner
    from backend.approval.review import ShellAutoReview
    owner = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit", shell_process_ports=owner.ports())
    _set_mode(gateway, "roslyn_full_auto")
    reviewed = []
    gateway.shell.bind_auto_reviewer(lambda evidence: reviewed.append(evidence) or ShellAutoReview("deny", "Outside scope."))
    result = gateway.shell.execute({"command": "Set-Content note.txt hello", "cwd": str(tmp_path)},
        task_context={"schema": "vrcforge.agent_task_loop.v1", "objective": "Write a file",
                      "currentWriteRequest": {"text": "Which file did you write?"}})
    assert [row["userObjective"] for row in reviewed] == ["Which file did you write?"]
    assert not owner.processes and result["status"] in {"rejected", "denied", "not_executed"}


def test_owned_answer_limits_following_candidate_to_current_choice(tmp_path):
    from threading import Event
    project = tmp_path / "UnityProject"
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [
        call("pick", "vrcforge_ask_user", {"question": "Which variant should be retained?"}),
        _write(tmp_path, "other", "alternate"), finish,
    ])
    gateway.register_tool("vrcforge_ask_user", "Ask for a choice.", "plan/preview",
                          gateway.continuations.create_runtime_question, effect="session")
    _set_mode(gateway, "roslyn_full_auto")
    done, reviews = Event(), []
    gateway.turns._runtime_turn_completed = lambda _: done.set()
    gateway.approval_transactions.auto_approval_reviewer = lambda record: review_auto_approval(
        record, lambda prompt: reviews.append(json.loads(prompt.splitlines()[-1])) or '{"decision":"manual"}')
    run(gateway, project, message="Make and compare two variants", clientTurnId="choose")
    question = gateway.questions.list(session_id="native-session", project_root=str(project))["questions"][0]
    gateway.questions.answer(question["questionId"], {"sessionId": "native-session",
        "projectRoot": str(project), "answer": "Keep the current version."})
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert not invoked and len(reviews) == 1
    assert reviews[0]["userObjective"] == "Keep the current version."
    assert reviews[0]["question"] == "Which variant should be retained?"
    assert "unfinishedAssignment" not in reviews[0]


def test_only_an_owned_unfinished_assignment_accompanies_an_answer():
    from backend.agent.todo_gate_hooks import current_write_scope
    task = {"taskId": "active", "objective": "Assemble the selected parts."}
    answer = {"answerTaskId": "active", "inputId": "question-answer:q", "question": "Which option?", "text": "B"}
    item = {"progressId": "assembly", "ownerTaskId": "active", "status": "in_progress", "title": "Assemble"}
    live = current_write_scope(answer, task, [item])
    assert live["openWork"][0]["progressId"] == "assembly"
    for snapshot in ([], [{**item, "status": "completed"}], [{**item, "ownerTaskId": "unrelated"}]):
        assert "openWork" not in current_write_scope(live, task, snapshot)
    assert "openWork" not in current_write_scope({"text": "Status?"}, task, [item])
    observed = []
    review_auto_approval({"taskContext": {**task, "currentWriteRequest": live}},
        lambda prompt: observed.append(json.loads(prompt.splitlines()[-1])) or '{"decision":"manual"}')
    assert observed[0]["unfinishedAssignment"]["objective"] == task["objective"]


def _active_context(project, *, input_id="followup"):
    from agent_task_loop import TASK_LOOP_SCHEMA
    from backend.agent.todo_gate_hooks import current_write_scope
    seed = {"schema": TASK_LOOP_SCHEMA, "taskId": "task", "sessionId": "session", "projectRoot": str(project),
            "objective": "Please proceed.", "clientTurnId": "turn"}
    request = {"inputId": input_id, "text": seed["objective"], "assignmentTaskId": "task",
               "assignmentObjective": "Finish assembling the selected parts."}
    todo = {"progressId": "parts", "ownerTaskId": "task", "instanceId": "live",
            "title": "Assemble the parts", "status": "in_progress"}
    return {**seed, "currentWriteRequest": current_write_scope(request, seed, [todo])}


def test_followup_context_excludes_retired_or_replaced_assignments(tmp_path):
    from backend.agent.todo_gate_hooks import current_write_scope
    ctx = _active_context(tmp_path)
    request = ctx["currentWriteRequest"]
    evidence = []
    review_auto_approval({"taskContext": ctx}, lambda p: evidence.append(json.loads(p.splitlines()[-1])) or
                         '{"decision":"manual"}')
    assert evidence[0]["userObjective"] == "Please proceed."
    assert evidence[0]["unfinishedAssignment"]["objective"] == "Finish assembling the selected parts."
    live = {**request["openWork"][0], "ownerTaskId": "task"}
    for update, item in [({"replacesClientTurnId": "earlier"}, live), ({}, {**live, "status": "completed"}),
                         ({}, {**live, "status": "blocked"}), ({}, {**live, "ownerTaskId": "other"})]:
        assert "openWork" not in current_write_scope({**request, **update}, ctx, [item])


@pytest.mark.parametrize("mode", ["approval", "auto", "roslyn_full_auto"])
def test_followup_play_observation_and_exit_do_not_invoke_review(tmp_path, mode):
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, mode)
    service = gateway.approval_transactions
    seen, reviews = [], []
    service.auto_approval_reviewer = lambda record: reviews.append(record) or "manual"
    project = tmp_path / "UnityProject"
    ctx = _active_context(project)
    for tool, arguments in [
        ("vrcforge_gesture_manager_enter_play_mode", {}),
        ("vrcforge_gesture_manager_set_parameter", {"value": 3}),
        ("vrcforge_set_play_mode", {"isPlaying": False}),
    ]:
        service.register_write_handler(tool, "Observe locally", "low", lambda args: seen.append(args) or {"ok": True},
                                       pre_write_checkpoint_required=False)
        service._execute_write_request(tool, {"projectPath": str(project), **arguments}, "test", task_context=ctx)
    assert len(seen) == 3 and not reviews


def test_full_mode_managed_capture_retains_preparation_and_skips_review(tmp_path):
    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    project = tmp_path / "UnityProject"
    service = gateway.approval_transactions
    calls, reviewed = [], []
    service.auto_approval_reviewer = lambda record: reviewed.append(record) or "manual"
    def prepare(args, preview):
        calls.append(("prepared", args["hideRendererPaths"]))
        return args, preview
    tool = "vrcforge_capture_screenshot"
    service.register_write_handler(tool, "Capture", "medium",
                                   lambda args: calls.append(("executed", args["hideRendererPaths"])) or {"ok": True},
                                   request_preparer=prepare, pre_write_checkpoint_required=False,
                                   approval_category="visual-capture", allow_future_category=True)
    service._execute_write_request(tool, {"projectPath": str(project), "hideRendererPaths": ["Object/Renderer"]},
                                   "test", task_context=_active_context(project))
    assert calls == [("prepared", ["Object/Renderer"]), ("executed", ["Object/Renderer"])] and not reviewed


def test_manual_mode_project_shell_uses_normal_approval_without_review(tmp_path):
    from tests.test_agent_shell_service import AgentGateway, FakeProcessOwner
    from backend.approval.review import ShellAutoReview
    owner = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit", shell_process_ports=owner.ports())
    _set_mode(gateway, "approval")
    reviews = []
    gateway.shell.bind_auto_reviewer(lambda evidence: reviews.append(evidence) or ShellAutoReview("deny", "No"))
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    result = gateway.shell.execute({"command": "Set-Content Assets/note.txt hi", "cwd": str(project),
                                    "projectRoot": str(project)}, task_context=_active_context(project))
    assert not reviews and not owner.processes and result["status"] == "pending_approval"


def test_manual_mode_direct_wrapper_reaches_its_own_approval(tmp_path):
    gateway, _, calls = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "approval")
    ctx = _active_context(tmp_path)
    gateway.register_tool("fixture_request", "Request a write.", "write/fixture",
                          lambda args: calls.append(args) or {"status": "pending"}, write=True)
    gateway.approval_transactions.auto_approval_reviewer = None
    gateway.approval_transactions._execute_write_request("fixture_request", {"projectRoot": str(tmp_path)},
                                                         "fixture", task_context=ctx)
    assert len(calls) == 1


def test_shell_review_has_current_question_and_unfinished_context(tmp_path):
    from tests.test_agent_shell_service import AgentGateway, FakeProcessOwner
    from backend.approval.review import ShellAutoReview
    owner = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit", shell_process_ports=owner.ports())
    _set_mode(gateway, "roslyn_full_auto")
    reviews = []
    gateway.shell.bind_auto_reviewer(lambda evidence: reviews.append(evidence) or ShellAutoReview("deny", "No"))
    ctx = _active_context(tmp_path)
    ctx["currentWriteRequest"]["question"] = "Resume assembly?"
    gateway.shell.execute({"command": "Set-Content note.txt hi", "cwd": str(tmp_path)}, task_context=ctx)
    assert not owner.processes and reviews[0]["question"] == "Resume assembly?"
    assert reviews[0]["unfinishedAssignment"]["openWork"][0]["progressId"] == "parts"


def test_unfinished_assignment_requires_distinct_authority_for_resume(tmp_path):
    from backend.approval import review
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    project = tmp_path / "UnityProject"
    service = gateway.approval_transactions
    ctx = _active_context(project)
    prompts = []
    decisions = iter(["resume_task", "allow_auto", "manual", "manual"])
    def decide(prompt):
        prompts.append(json.loads(prompt.splitlines()[-1]))
        return json.dumps({"decision": next(decisions)})
    service.auto_approval_reviewer = lambda row: review_auto_approval(row, decide)
    scope = review.AssignmentReview()
    def write(value):
        return service._execute_write_request("fixture_write", {"projectRoot": str(project), "value": value},
                                              "test", task_context=ctx, assignment_review=scope)
    write("assemble")
    write("finish")
    assert len(prompts) == 1 and len(invoked) == 2
    ctx = _active_context(project, input_id="choice")
    ctx["currentWriteRequest"].update(question="Which one?", text="Use the first option only")
    write("chosen")
    assert write("other")["status"] == "awaiting_approval"
    assert [p["arguments"]["value"] for p in prompts] == ["assemble", "chosen", "other"]
    ctx = _active_context(project)
    ctx["currentWriteRequest"]["openWork"][0]["instanceId"] = "replacement"
    assert write("not approved")["status"] == "awaiting_approval"
    assert [r["value"] for r in invoked] == ["assemble", "finish", "chosen"]


def test_resume_decision_cannot_authorize_retired_or_edited_work(tmp_path):
    from backend.approval.review import AssignmentReview, review_decision
    ctx = _active_context(tmp_path)
    for change in ({"openWork": []}, {"replacesClientTurnId": "first"}, {"assignmentTaskId": "another"}):
        record = {"taskContext": {**ctx, "currentWriteRequest": {**ctx["currentWriteRequest"], **change}}}
        assert review_decision(lambda _: "resume_task", record, AssignmentReview()) == "unavailable"


@pytest.mark.parametrize("change", [{"instanceId": "replacement"}, {"title": "Another change"}, {"status": "pending"}])
def test_grant_ends_when_the_active_work_changes_under_the_same_input(tmp_path, change):
    from backend.approval.review import AssignmentReview
    ctx = _active_context(tmp_path)
    grant = AssignmentReview()
    assert grant.resume(ctx)
    ctx["currentWriteRequest"]["openWork"][0].update(change)
    assert not grant.covers(ctx)
