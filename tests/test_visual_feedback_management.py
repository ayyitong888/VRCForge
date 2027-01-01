"""Exercise feedback decisions in the question journal and through the native session tool."""
import threading
from unittest.mock import patch

import pytest

from agent_question_service import AgentQuestionServiceError
from backend.host import composition
from tests.test_agent_configured_provider_loop import _configured_service, _isolated_gateway, _planner_loopback
from tests.test_agent_question_service import _service
from tests.test_native_context_compaction import runtime_contexts


def _review(service, scope, answer, *, target="Avatar", **params):
    images = [{"resourceUri": "image:transition"}, {"resourceUri": "image:steady"}]
    card = service.create({
        **scope, "kind": "visual_checkpoint", "question": "Are both views acceptable?",
        "_validatedVisualEvidence": {"visualEvidenceTarget": target, "reviewedCaptures": images},
        **params,
    })["question"]
    return service.answer(card["questionId"], {**scope, "answer": answer, "answerAction": "custom"})["question"]


def test_new_repair_can_recheck_an_unbound_card_only_in_its_scope(tmp_path):
    with _isolated_gateway(tmp_path) as gateway:
        scope = {"sessionId": "review", "projectRoot": str(tmp_path)}
        original = _review(gateway.questions, scope, "The sleeve clips.")
        qid = original["questionId"]
        gateway.progress_writes.replace({**scope, "items": [
            {"id": "repair", "title": "Repair sleeve", "investigation": {"feedbackRefs": [qid]}},
            {"id": "other", "title": "Another issue"},
            {"id": "wrong", "title": "Other avatar", "investigation": {"avatarPath": "Other", "feedbackRefs": [qid]}},
        ]})
        for name in ("other", "wrong", "missing"):
            with pytest.raises(AgentQuestionServiceError, match="open visual issue"):
                _review(gateway.questions, scope, "ignored", rechecksQuestionId=qid, reviewedTodoIds=[name])
        followup = _review(gateway.questions, scope, "Second view works.", rechecksQuestionId=qid,
                           reviewedTodoIds=["repair"])
        assert followup["rechecksQuestionId"] == qid and followup["reviewedTodoIds"] == ["repair"]
        assert gateway.progress.find("repair", scope)["status"] == "pending"


def test_feedback_history_preserves_scoped_answers_images_and_partial_disposition(tmp_path):
    service = _service(tmp_path, threading.RLock(), [])
    scope = {"sessionId": "review", "projectRoot": "project"}
    original = _review(service, scope, "The second view works.")
    source = {**scope, "questionId": original["questionId"]}
    other = _review(service, scope, "Yes", target="Other")
    wrong = _review(service, {**scope, "sessionId": "another"}, "Unrelated")
    for item in [other, wrong]:
        with pytest.raises(AgentQuestionServiceError):
            service.visual_feedback({**source, "status": "resolved", "summary": "Wrong source.",
                                     "evidenceQuestionIds": [item["questionId"]]})
    with pytest.raises(AgentQuestionServiceError, match="remaining"):
        service.visual_feedback({**source, "status": "partial", "summary": "Only the stable view."})
    service.visual_feedback({**source, "status": "partial", "summary": "Only the stable view.",
                             "remaining": "Check the transition."})
    service = _service(tmp_path, threading.RLock(), [])
    value = service.visual_feedback(source)
    assert value["remaining"] == "Check the transition." and not value["updated"]
    assert value["answer"] == original["answer"] and value["reviewedCaptures"] == original["reviewedCaptures"]
    assert value["resolution"] == "" and len(value["feedbackHistory"]) == 1
    service.visual_feedback({**source, "status": "resolved", "summary": "Transition addressed."})
    [unaffected] = service.unresolved_visual_feedback(session_id="review", project_root="project")
    assert unaffected["questionId"] == other["questionId"]
    reopened = service.visual_feedback({**source, "status": "open", "summary": "User reports recurrence."})
    assert [row["status"] for row in reopened["feedbackHistory"]] == ["partial", "resolved", "open"]
    assert "remaining" not in reopened
    assert service.get_public(original["questionId"])["status"] == "answered"


def test_legacy_withdrawal_keeps_history_but_does_not_override_a_later_reopen(tmp_path):
    from agent_question_service import RuntimeQuestionResolutionPort

    service = _service(tmp_path, threading.RLock(), [])
    scope = {"sessionId": "review", "projectRoot": "project"}
    original = _review(service, scope, "Repair the cuff.", reviewedTodoIds=["sleeve"])
    source = {**scope, "questionId": original["questionId"]}
    service.bind_runtime_resolution(RuntimeQuestionResolutionPort(
        resolve=lambda *_: None, withdrawn_reviews=lambda session_id, project_root: {(original["questionId"], "sleeve")},
    ))
    assert service.visual_feedback(source)["feedbackStatus"] == "resolved"
    assert not service.unresolved_visual_feedback(session_id="review", project_root="project")
    service.visual_feedback({**source, "status": "open", "summary": "The cuff needs work again."})
    [issue] = service.unresolved_visual_feedback(session_id="review", project_root="project")
    assert issue["reviewedTodoIds"] == ["sleeve"] and issue["answer"] == "Repair the cuff."


def test_native_feedback_tool_updates_the_next_request_without_posting_another_card(tmp_path, monkeypatch):
    monkeypatch.setenv("NO_PROXY", "*")
    monkeypatch.setenv("VRCFORGE_USER_DATA_DIR", str(tmp_path))
    project = tmp_path / "project"
    project.mkdir()
    scope = {"sessionId": "visual-session", "projectRoot": str(project)}
    responses, records = [], []
    with _planner_loopback(responses, records, native=True) as url, _isolated_gateway(tmp_path) as gateway:
        question = _review(gateway.questions, scope, "The second view works.")
        qid = question["questionId"]
        responses.extend([
            {"action": "skill", "skill_tool": "visual_feedback", "skill_params": {"questionId": qid}},
            {"action": "skill", "skill_tool": "visual_feedback",
             "skill_params": {"questionId": qid, "status": "partial", "summary": "Second view accepted.",
                              "remaining": "Check the transition."}},
            {"action": "skill", "skill_tool": "visual_feedback",
             "skill_params": {"questionId": qid, "status": "resolved", "summary": "Scope confirmed."}},
            {"assistant_text": "Recorded."},
        ])
        configured = _configured_service(tmp_path / "provider-config.json", url)
        with patch.object(composition._RUNTIME_PLANNER_TURN, "configuration", configured):
            result = gateway.turns.run_turn({**scope, "message": "Record feedback on the two views.",
                                            "provider": "custom", "model": "loop-model", "clientTurnId": "inspect"})
        assert [(step["tool"], step["status"]) for step in result["steps"]] == [
            ("vrcforge_visual_feedback", "executed")] * 3
        [reader] = [message for message in records[1]["body"]["messages"] if message["role"] == "tool"]
        assert "captureReads" in reader["content"] and "The second view works." in reader["content"]
        assert not gateway.questions.list(session_id=scope["sessionId"])["questions"]
        [partial] = runtime_contexts(records[2]["body"], "questionTask")[-1]["openVisualFeedback"]
        assert partial["questionId"] == qid and partial["remaining"] == "Check the transition."
        latest = runtime_contexts(records[3]["body"], "questionTask")
        assert not latest or not (latest[-1] or {}).get("openVisualFeedback")
        assert gateway.questions.visual_feedback({**scope, "questionId": qid})["feedbackStatus"] == "resolved"
        assert "vrcforge_visual_feedback" not in {
            tool["name"] for tool in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])
        }
