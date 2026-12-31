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
            return '{"decision":"manual","reason":"A status inquiry does not authorize a replacement."}'
        return review_auto_approval(record, decide)

    service.auto_approval_reviewer = review
    status_request = "What was the last confirmed result?"
    result = run(gateway, project, message=status_request, clientTurnId="second")
    assert [entry["value"] for entry in invoked] == ["final"]
    assert (project / "after.txt").read_text() == "final"
    if mode == "roslyn_full_auto":
        assert result["write"]["status"] == "not_executed"
        assert not any(row["status"] == "pending" for row in service.list_approvals())
    else:
        assert result["write"]["status"] == "awaiting_approval"
        assert result["write"]["reason"] == "A status inquiry does not authorize a replacement."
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
    assert second["write"]["status"] == "not_executed"
    assert "approval_id" not in second and len(invoked) == 1
    assert previous["id"] in {row["id"] for row in service.list_approvals()}
    assert not any(row["status"] == "pending" for row in service.list_approvals())
    direct = []
    gateway.register_tool("fixture_legacy", "Write only when requested.", "write/fixture", direct.append, write=True)
    result = service._execute_write_request("fixture_legacy", {"projectRoot": str(project)}, "fixture",
        task_context={"objective": "Apply the base", "currentWriteRequest": {"text": "How did that go?"}})
    assert result["status"] == "not_executed" and not direct
    malformed = service._execute_write_request("fixture_write", {"projectRoot": str(project), "value": "unbound"},
        "fixture", task_context={"currentWriteRequest": {"text": "How did that go?"}})
    assert malformed["status"] == "not_executed" and len(invoked) == 1


def test_full_permission_manual_scope_review_does_not_create_an_approval(tmp_path):
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    service = gateway.approval_transactions
    project = tmp_path / "UnityProject"
    context = _active_context(project, input_id="question-answer:outfit")
    context["currentWriteRequest"].update(
        question="Which outfit should be enabled?", questionKind="decision", answerTaskId="task",
        selectedOptionId="first", answerAction="option", text="Enable the first outfit.",
        questionOptions=[{"id": "first", "label": "Enable the first outfit."},
                         {"id": "second", "label": "Enable the second outfit."}],
    )
    reviews = []
    service.auto_approval_reviewer = lambda approval: reviews.append(approval) or "manual"

    result = service._execute_write_request(
        "fixture_write", {"projectRoot": str(project), "value": "second outfit"},
        "test", task_context=context,
    )

    assert result["status"] == "not_executed", result
    assert reviews and reviews[0]["permissionMode"] == "roslyn_full_auto"
    assert "approvalId" not in result and not invoked
    assert not any(row["status"] == "pending" for row in service.list_approvals())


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
    def review(record):
        return review_auto_approval(
            record, lambda prompt: reviews.append(json.loads(prompt.splitlines()[-1])) or
            '{"decision":"manual","reason":"The current version must be kept."}')
    gateway.approval_transactions.auto_approval_reviewer = review
    run(gateway, project, message="Make and compare two variants", clientTurnId="choose")
    question = gateway.questions.list(session_id="native-session", project_root=str(project))["questions"][0]
    gateway.questions.answer(question["questionId"], {"sessionId": "native-session",
        "projectRoot": str(project), "answer": "Keep the current version."})
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    assert not invoked and len(reviews) == 1
    assert reviews[0]["userObjective"] == "Keep the current version."
    assert "currentAnswer" not in reviews[0]
    assert reviews[0]["question"] == "Which variant should be retained?"
    assert "unfinishedAssignment" not in reviews[0]


@pytest.mark.parametrize("candidate", ["Second", "First"])
def test_authenticated_choice_reviews_the_actual_resumed_write(tmp_path, candidate):
    from threading import Event

    project = tmp_path / "UnityProject"
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [
        call("todo", "vrcforge_progress_replace", {"items": [
            {"id": "variant", "title": "Apply the choice", "status": "in_progress"}]}),
        call("pick", "vrcforge_ask_user", {"question": "Which variant?", "kind": "decision",
                                            "options": [{"label": "First"}, {"label": "Second"}]}),
        _write(tmp_path, "apply", candidate),
        call("done", "vrcforge_progress_replace", {"items": [
            {"id": "variant", "title": "Apply the choice", "status": "completed"}]}),
        finish,
    ])
    for name, handler in (("vrcforge_ask_user", gateway.continuations.create_runtime_question),
                          ("vrcforge_progress_replace", gateway.progress_writes.replace)):
        gateway.register_tool(name, "When to use: coordinate. When NOT to use: read a file.",
                              "plan/preview", handler, effect="session")
    _set_mode(gateway, "roslyn_full_auto")
    done, reviews = Event(), []
    gateway.turns._runtime_turn_completed = lambda _: done.set()
    def decide(prompt):
        evidence = json.loads(prompt.splitlines()[-1])
        reviews.append(evidence)
        if evidence["arguments"]["value"] == evidence["currentAnswer"]:
            return '{"decision":"allow_auto"}'
        return '{"decision":"manual","reason":"The other variant was not selected."}'

    gateway.approval_transactions.auto_approval_reviewer = lambda record: review_auto_approval(record, decide)
    run(gateway, project, message="Apply the variant I choose.", clientTurnId="choose")
    question, = gateway.questions.list(session_id="native-session", project_root=str(project))["questions"]
    gateway.questions.answer(question["questionId"], {"sessionId": "native-session", "projectRoot": str(project),
                             "selectedOptionId": question["options"][1]["id"], "answer": "Second"})
    assert done.wait(5)
    assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    review, = reviews
    assert review["selectedOptionId"] == question["options"][1]["id"]
    assert [item["label"] for item in review["questionOptions"]] == ["First", "Second"]
    assert review["arguments"]["value"] == candidate
    assert review["currentAnswer"] == "Second"
    assert [item["value"] for item in invoked] == (["Second"] if candidate == "Second" else [])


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
        lambda prompt: observed.append(json.loads(prompt.splitlines()[-1])) or '{"decision":"manual","reason":"Unclear."}')
    assert observed[0]["unfinishedAssignment"]["objective"] == task["objective"]


@pytest.mark.parametrize(("change", "expected"), [
    ({}, True),
    ({"selectedOptionId": "skip"}, False),
    ({"selectedOptionId": "custom"}, False),
    ({"text": "First choice and an added scope request"}, False),
    ({"questionKind": "visual_checkpoint"}, False),
    ({"replacesClientTurnId": "prior"}, False),
    ({"answerTaskId": "another"}, False),
    ({"openWork": []}, False),
    ({"questionOptions": [{"id": "other"}]}, False),
])
def test_owned_question_choice_requires_current_task_and_declared_nonvisual_choice(change, expected):
    from backend.approval.review import owned_question_choice, request_evidence

    request = {"inputId": "question-answer:q", "text": "Choice answer", "question": "Which option?",
               "answerTaskId": "active", "assignmentTaskId": "active", "assignmentObjective": "Finish the task",
               "questionKind": "decision", "selectedOptionId": "first",
               "questionOptions": [{"id": "first", "label": "Choice answer"}],
               "openWork": [{"progressId": "work", "status": "pending"}]}
    task = {"taskId": "active", "objective": "Finish the task", "currentWriteRequest": {**request, **change}}
    assert owned_question_choice(task) is expected
    evidence = request_evidence(task)
    if expected:
        assert evidence["userObjective"] == "Finish the task"
        assert evidence["currentAnswer"] == "Choice answer"
    elif change.get("answerTaskId") == "another":
        assert evidence["userObjective"] == "Choice answer"


def test_free_text_question_answer_keeps_the_original_scope_for_review():
    from backend.approval.review import review_auto_approval

    prompt = []
    task = {"taskId": "active", "objective": "Finish the task", "currentWriteRequest": {
        "inputId": "question-answer:q", "text": "Actually also replace the Avatar", "question": "Any additions?",
        "answerTaskId": "active", "assignmentTaskId": "active", "assignmentObjective": "Finish the task",
        "openWork": [{"progressId": "work", "status": "in_progress"}],
    }}
    assert review_auto_approval({"taskContext": task},
                                lambda text: prompt.append(json.loads(text.splitlines()[-1]))
                                or '{"decision":"manual","reason":"Not in scope."}').decision == "manual"
    assert prompt[0]["userObjective"] == "Finish the task"
    assert prompt[0]["currentAnswer"] == "Actually also replace the Avatar"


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
                         '{"decision":"manual","reason":"Unclear."}')
    assert evidence[0]["userObjective"] == "Please proceed."
    assert evidence[0]["unfinishedAssignment"]["objective"] == "Finish assembling the selected parts."
    live = {**request["openWork"][0], "ownerTaskId": "task"}
    for update, item in [({"replacesClientTurnId": "earlier"}, live), ({}, {**live, "status": "completed"}),
                         ({}, {**live, "status": "blocked"}), ({}, {**live, "ownerTaskId": "other"})]:
        assert "openWork" not in current_write_scope({**request, **update}, ctx, [item])


@pytest.mark.parametrize(("change", "direct"), [
    ("observed", True), ("planned", True), ("additional_item", True),
    ("wrong_project", False), ("unseen", False), ("edited", False), ("retired", False),
])
def test_ordinary_resume_reuses_the_bound_resource_only(tmp_path, change, direct):
    from backend.agent.todo_gate_hooks import current_write_scope
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    service = gateway.approval_transactions
    reviews = []
    service.auto_approval_reviewer = lambda record: reviews.append(record) or "manual"
    project = tmp_path / "UnityProject"
    ctx = _active_context(project)
    request = ctx["currentWriteRequest"]
    prior = {"projectRoot": project.as_posix()}
    target = {"assetPath": "Assets/chosen.asset"}
    if change == "planned":
        prior.update(target)
    if change == "edited":
        request["replacesClientTurnId"] = "old"
    if change in {"additional_item", "retired"}:
        live = {**request["openWork"][0], "ownerTaskId": ctx["taskId"]}
        extra = {**live, "progressId": "additional", "instanceId": "another"}
        ctx["currentWriteRequest"] = current_write_scope(
            request, ctx, [extra] if change == "retired" else [live, extra])
    ctx["actions"] = [{"actionId": "one", "kind": "skill", "tool": "inspect", "status": "completed",
                       "target": prior, "outcome": {"status": "done", "references": {"selected": target}}}]
    arguments = {"projectRoot": str(project if change != "wrong_project" else tmp_path / "Other"),
                 "assetPath": "Assets/other.asset" if change == "unseen" else target["assetPath"], "value": 2}
    service._execute_write_request("fixture_write", arguments, "test", task_context=ctx)
    assert (len(invoked), len(reviews)) == ((1, 0) if direct else (0, 1))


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


def test_full_mode_managed_capture_with_current_request_uses_scope_review(tmp_path):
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
    result = service._execute_write_request(tool, {"projectPath": str(project), "hideRendererPaths": ["Object/Renderer"]},
                                            "test", task_context=_active_context(project))
    assert calls == [("prepared", ["Object/Renderer"])]
    assert len(reviewed) == 1 and reviewed[0]["targetTool"] == tool
    assert result["status"] == "not_executed"
    assert "approvalId" not in result and not any(row["status"] == "pending" for row in service.list_approvals())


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


@pytest.mark.parametrize(("command", "choice", "cwd", "expect"), [
    (r".\approved.exe --version", False, ".", "direct"),
    (r".\approved.exe --version", True, ".", "review"),
    (r".\elsewhere\approved.exe --version", False, ".", "manual"),
    (r"vrc-get.exe --version; .\unknown.exe --version", False, ".", "manual"),
    (r"Invoke-WebRequest https://example.test/app -OutFile .\new.exe; .\new.exe", True, ".", "manual"),
    (r"Set-Content .\new.exe data", True, ".", "manual"),
    (r"Set-Content .\new.exe data; .\approved.exe --version", False, ".", "manual"),
    (r"Set-Content ..\other.txt data", True, ".", "rejected"),
    (r"vrc-get.exe --version", False, ".", "review"),
    (r"python.exe --version", False, ".", "review"),
    (r"git.exe help", False, ".", "review"),
    (r"Set-Content note.txt hello", True, "Assets", "review"),
    (r"Copy-Item ..\source.txt Assets\note.txt", True, ".", "review"),
    (r"Get-ChildItem Assets/Clips | Select-String 'path' | % Line | Sort -Unique", True, ".", "review"),
    (r"Get-ChildItem Assets/Clips | Select-String 'path' | % Line | Sort -Unique", False, ".", "review"),
])
def test_full_permission_shell_continuation_stays_inside_the_owned_project(tmp_path, monkeypatch, command, choice, cwd, expect):
    from tests.test_agent_shell_service import AgentGateway, FakeProcessOwner
    from backend.approval.review import ShellAutoReview
    owner = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit", shell_process_ports=owner.ports())
    _set_mode(gateway, "roslyn_full_auto")
    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    (tmp_path / "source.txt").touch()
    (project / "unknown.exe").touch()
    (project / "approved.exe").touch()
    ctx = _active_context(project)
    ctx["actions"] = [{"kind": "shell", "status": "completed", "outcome": {
        "status": "done", "verification": {"state": "passed"}, "references": {"createdFiles": ["approved.exe"]}}}]
    if choice:
        ctx["currentWriteRequest"].update(
            inputId="question-answer:q", question="Install under my user directory?", answerTaskId=ctx["taskId"],
            questionKind="decision", text="Proceed", selectedOptionId="yes", questionOptions=[{"id": "yes", "label": "Proceed"}])
    reviews = []
    def deny(evidence):
        reviews.append(evidence)
        return ShellAutoReview("deny", "no")

    gateway.shell.bind_auto_reviewer(deny)
    def route(params, classification, *args, review_manual_reason="", **kwargs):
        assert classification["risk"] == "high" and not classification["readOnly"]
        return {"route": "rejected" if reviews else "manual" if review_manual_reason else "direct"}
    monkeypatch.setattr(gateway.shell, "_request_shell_approval", route)
    result = gateway.shell.execute({"command": command, "cwd": str(project / cwd), "workspace_root": str(project),
                                    "projectRoot": str(project)}, task_context=ctx, unity_project_access=True,
                                   bound_project_root=project)
    actual = result.get("route") or result.get("status")
    if expect == "review":
        assert actual == "rejected", result
        assert reviews and all(item["permissionMode"] == "roslyn_full_auto" for item in reviews)
    elif expect == "rejected":
        assert actual == "rejected", result
        assert not reviews
    else:
        assert actual == expect, result
    assert not owner.processes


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


@pytest.mark.parametrize("decision", ["deny", "unavailable"])
def test_full_permission_shell_scope_failure_is_rejected_without_a_manual_card(tmp_path, decision):
    from tests.test_agent_shell_service import AgentGateway, FakeProcessOwner
    from backend.approval.review import ShellAutoReview

    project = tmp_path / "UnityProject"
    for marker in ("Assets", "Packages", "ProjectSettings"):
        (project / marker).mkdir(parents=True)
    owner = FakeProcessOwner()
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit", shell_process_ports=owner.ports())
    _set_mode(gateway, "roslyn_full_auto")
    context = _active_context(project, input_id="question-answer:default-outfit")
    context["currentWriteRequest"].update(
        question="Which outfit is enabled by default?", answerTaskId="task", questionKind="decision",
        selectedOptionId="base", answerAction="option", text="Use the base outfit.",
        questionOptions=[{"id": "base", "label": "Use the base outfit."}],
    )
    reviews = []
    gateway.shell.bind_auto_reviewer(
        lambda evidence: reviews.append(evidence) or ShellAutoReview(decision, "Outside the reviewed scope."))

    result = gateway.shell.execute(
        {"command": "Set-Content note.txt data", "cwd": str(project), "workspace_root": str(project),
         "projectRoot": str(project)}, task_context=context, unity_project_access=True, bound_project_root=project,
    )

    assert result["status"] == "rejected", result
    assert reviews and reviews[0]["permissionMode"] == "roslyn_full_auto"
    assert not owner.processes
    assert not any(row["status"] == "pending" for row in gateway.approval_transactions.list_approvals())


def test_unfinished_assignment_requires_distinct_authority_for_resume(tmp_path):
    from backend.approval import review
    gateway, _, invoked = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    project = tmp_path / "UnityProject"
    service = gateway.approval_transactions
    ctx = _active_context(project)
    prompts = []
    decisions = iter(["resume_task", "allow_auto", "deny", "deny"])
    def decide(prompt):
        prompts.append(json.loads(prompt.splitlines()[-1]))
        decision = next(decisions)
        return json.dumps({"decision": decision, **({"reason": "Wrong assignment."} if decision == "deny" else {})})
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
    denied = write("other")
    assert denied["status"] == "not_executed", denied
    assert "approvalId" not in denied
    assert not any(row["status"] == "pending" for row in service.list_approvals())
    assert all(prompt["permissionMode"] == "roslyn_full_auto" for prompt in prompts)
    assert [p["arguments"]["value"] for p in prompts] == ["assemble", "chosen", "other"]
    ctx = _active_context(project)
    ctx["currentWriteRequest"]["openWork"][0]["instanceId"] = "replacement"
    denied = write("not approved")
    assert denied["status"] == "not_executed", denied
    assert "approvalId" not in denied
    assert not any(row["status"] == "pending" for row in service.list_approvals())
    assert [r["value"] for r in invoked] == ["assemble", "finish", "chosen"]


def test_resume_decision_cannot_authorize_retired_work_edits_or_option_answers(tmp_path):
    from backend.approval.review import AssignmentReview, review_decision
    ctx = _active_context(tmp_path)
    for change in ({"openWork": []}, {"replacesClientTurnId": "first"}, {"assignmentTaskId": "another"},
                   {"inputId": "question-answer:q", "question": "Which package?"},
                   {"inputId": "question-answer:q", "answerTaskId": ctx["taskId"], "answerAction": "custom"},
                   {"inputId": "question-answer:q", "answerTaskId": ctx["taskId"], "selectedOptionId": "one"}):
        record = {"taskContext": {**ctx, "currentWriteRequest": {**ctx["currentWriteRequest"], **change}}}
        assert review_decision(lambda _: "resume_task", record, AssignmentReview()).decision == "unavailable"


@pytest.mark.parametrize(("change", "still_covered"), [
    ({"instanceId": "replacement"}, False), ({"title": "Another change"}, False),
    ({"status": "pending"}, True),
])
def test_grant_tracks_active_and_pending_work_under_the_same_input(tmp_path, change, still_covered):
    from backend.approval.review import AssignmentReview
    ctx = _active_context(tmp_path)
    grant = AssignmentReview()
    assert grant.resume(ctx)
    ctx["currentWriteRequest"]["openWork"][0].update(change)
    assert grant.covers(ctx) is still_covered


def test_feedback_grants_distinguish_states_in_one_controller(tmp_path):
    from backend.approval.transactions import feedback_write_target
    ctx = _active_context(tmp_path, input_id="question-answer:q")
    ctx["currentWriteRequest"].update(answerTaskId="task", answerAction="custom", question="Which state?")
    def target(layer, state):
        args = {"projectPath": str(tmp_path), "controllerPath": "Assets/Avatar.controller",
                "action": "update_state", "layerName": layer, "stateName": state}
        return feedback_write_target({**ctx, "requestedArguments": args}, "vrcforge_manage_fx_animator", args)
    original = target("Body", "Idle")
    assert original and original != target("Outfit", "Idle") and original != target("Body", "Active")


@pytest.mark.parametrize("manual", [True, False])
def test_adjustment_grant_survives_an_intervening_approval_but_covers_only_reviewed_bindings(tmp_path, monkeypatch, manual):
    from backend.approval.review import AssignmentReview
    from backend.unity import animation

    gateway, _, _ = _write_gateway_for_mode(tmp_path, [])
    _set_mode(gateway, "roslyn_full_auto")
    project = tmp_path / "UnityProject"
    service = gateway.approval_transactions
    ctx = _active_context(project, input_id="question-answer:visual")
    ctx["currentWriteRequest"].update(
        question="How is the fit?", questionKind="visual_checkpoint", answerTaskId="task",
        selectedOptionId="adjust", answerAction="option", text="Correct the body shapes in these three clips.",
        questionOptions=[{"id": "pass", "resolution": "pass"}, {"id": "adjust", "resolution": "fail"}])
    writes, reviews = [], []
    guids = {f"Assets/{name}.anim": str(i) * 32 for i, name in enumerate(("A", "B", "C", "Other"), 1)}
    def preview(args, *, preview):
        assert preview
        return {"ok": True, "preview": True, "clipFiles": [
            {"clipPath": row["clipPath"], "assetGuid": guids[row["clipPath"]], "exists": True}
            for row in args["clips"]]}
    monkeypatch.setattr(animation, "write_animation_curve_sync", preview)
    def apply(args):
        writes.append(args)
        return {"ok": True, "verified": True, "committed": True, "commitState": "complete",
                "persistedReadback": True, "readback": {"persisted": True, "clips": args.get("previewClips", [])}}
    curve = "vrcforge_write_animation_curve"
    for name in (curve, "fixture_place"):
        service.register_write_handler(name, "Adjust", "low", apply, pre_write_checkpoint_required=False,
                                       request_preparer=animation.prepare_animation_curve_request if name == curve else None)
    def review(record):
        reviews.append(record["targetTool"])
        return "resume_task" if len(reviews) == 1 or (not manual and len(reviews) == 2) else "deny"
    service.auto_approval_reviewer = review

    def edit(value, clips=("A", "B", "C"), prop="blendShape.Fit", context=ctx):
        rows = [{"clipPath": f"Assets/{name}.anim", "curves": [
            {"bindingPath": "Body", "componentType": "SkinnedMeshRenderer", "propertyName": prop,
             "constantFloat": value, "overwriteExisting": True}]} for name in clips]
        return service._execute_write_request(curve, {"projectRoot": str(project), "clips": rows},
                                              "agent", task_context=context, assignment_review=AssignmentReview())
    assert edit(20)["status"] == "done"
    assert len(writes) == 1
    placement = {"projectRoot": str(project), "assetPath": "Assets/Other.prefab"}
    def place():
        return service._execute_write_request("fixture_place", placement, "agent", task_context=ctx,
                                              assignment_review=AssignmentReview())
    if manual:
        _set_mode(gateway, "approval")
    pending = place()
    if manual:
        assert pending["status"] == "awaiting_approval"
        approval_id = pending["approvalId"]
        assert service.approve(approval_id)["ok"]
        assert service.apply_approved({"approval_id": approval_id})["approval"]["status"] == "applied"
        _set_mode(gateway, "roslyn_full_auto")
    else:
        assert pending["status"] == "done"
    resumed = edit(35)
    if manual:
        assert resumed["status"] == "not_executed"  # changing permission mode clears the prior scope decision
    else:
        assert resumed["status"] == "done"
    expected = [20] if manual else [20, 35]
    assert [row["clips"][0]["curves"][0]["constantFloat"] for row in writes if "clips" in row] == expected
    assert reviews == ([curve, curve] if manual else [curve, "fixture_place"])
    if manual:
        denied = place()
        assert denied["status"] == "not_executed"  # one manual approval is not a reusable grant
        assert "approvalId" not in denied
    for denied in (edit(50, clips=("A", "B", "Other")),
                   edit(50, prop="blendShape.Different"),
                   edit(50, context={**ctx, "sessionId": "another"})):
        assert denied["status"] == "not_executed", denied
        assert "approvalId" not in denied
    assert not any(row["status"] == "pending" for row in service.list_approvals())
    guids["Assets/B.anim"] = "a" * 32
    assert edit(50)["status"] == "not_executed"
    guids["Assets/B.anim"] = "2" * 32
    ctx["currentWriteRequest"]["openWork"][0]["instanceId"] = "replacement"
    assert edit(50)["status"] == "not_executed"
    assert len(writes) == (2 if manual else 3)
