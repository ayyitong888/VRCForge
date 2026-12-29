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
