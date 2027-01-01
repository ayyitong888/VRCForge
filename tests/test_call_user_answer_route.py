from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import pytest

from backend.host.gateway import AgentGateway
from dashboard_api_models import AgentQuestionAnswerRequest
from backend.host import composition as server
from tests.test_agent_question_service import HANDOFF


def test_goal_question_skip_settles_occurrence_without_queuing_model(tmp_path):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    goal = gateway.goal.create_agent_goal({
        "title": "Review a fixture", "chatId": "fixture-chat",
        "wakeAt": (datetime.now(timezone.utc) - timedelta(minutes=1)).isoformat(),
    })["goal"]
    delivery = gateway.goal.wake_agent_goal(goal["goalId"])["delivery"]
    gateway.goal.begin_agent_goal_delivery(delivery["deliveryId"], {"clientTurnId": delivery["clientTurnId"]})
    question = gateway.questions.create({"question": "Continue the review?", "goalDeliveryId": delivery["deliveryId"]})["question"]
    gateway.goal.block_agent_goal_delivery(delivery["deliveryId"], kind="question", reference=question["questionId"],
        response={"questionId": question["questionId"]})

    skipped = gateway.questions.answer(question["questionId"], {"answerAction": "skip"})
    assert skipped["runtimeContinuation"]["status"] == "settled_without_dispatch"
    assert skipped["goalDelivery"]["delivery"]["status"] == "skipped"
    assert skipped["goalDelivery"]["delivery"]["willRetry"] is False
    assert not skipped["goalDelivery"]["delivery"].get("continuationPrompt")


def test_question_answer_route_preserves_visual_verdict_and_attachment(tmp_path, monkeypatch):
    gateway = AgentGateway(tmp_path / "config.json", tmp_path / "audit")
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.QUESTION_ANSWERS, "questions", gateway.questions)
    broadcasts = []

    async def broadcast(name, payload):
        broadcasts.append((name, payload))

    monkeypatch.setattr(server.QUESTION_ANSWERS, "broadcast", broadcast)
    question = gateway.continuations.call_user({
        "question": "Inspect this synthetic test preview", "kind": "visual_checkpoint",
        "sessionId": "fixture-chat", "projectRoot": str(tmp_path), **HANDOFF,
    })["question"]
    attachment = {
        "id": "fixture-image", "name": "preview.png", "type": "image/png",
        "payloadKind": "data_url",
        "dataUrl": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aK1cAAAAASUVORK5CYII=",
    }
    request = AgentQuestionAnswerRequest.model_validate({
        "answer": "The preview needs another check", "attachments": [attachment],
        "sessionId": "fixture-chat", "projectRoot": str(tmp_path),
    })
    result = asyncio.run(server.question_routes.app_answer_agent_question(question["questionId"], request))
    assert result["question"]["status"] == "answered"
    assert result["question"]["attachments"][0]["dataUrl"] == attachment["dataUrl"]
    assert broadcasts[-1][0] == "agentQuestions"
    another_question = gateway.continuations.call_user({
        "question": "Inspect the updated preview", "kind": "visual_checkpoint",
        "sessionId": "fixture-chat", "projectRoot": str(tmp_path), **HANDOFF,
    })["question"]
    result = asyncio.run(server.question_routes.app_answer_agent_question(another_question["questionId"],
        AgentQuestionAnswerRequest.model_validate({
            "answer": "Synthetic fixture passed", "resolution": "pass",
            "sessionId": "fixture-chat", "projectRoot": str(tmp_path),
        })))
    assert result["question"]["status"] == "answered"
    assert result["question"]["resolution"] == "pass"


@pytest.mark.parametrize(("choice", "resolution", "text", "linked"), [
    ("later", "later", "Later", False), ("uncertain", "uncertain", "Uncertain", False),
    ("skip", "", "", False), ("fail", "fail", "", False), ("fail", "fail", "手臂胸和腿怎么没了", False),
    ("custom", "", "请检查这件衣服的贴合情况", False),
    ("pass", "pass", "Pass", True), ("pass", "pass", "Pass", False),
])
def test_visual_answer_route_after_origin_returns(tmp_path, monkeypatch, choice, resolution, text, linked):
    from tests.test_agent_question_runtime_continuation import _scripted_question
    gateway, first, question, prompts, results, completed = _scripted_question(
        tmp_path, question_params={
            "kind": "visual_checkpoint", "sourceTool": "call_user",
            **HANDOFF,
            **({"reviewedTodoIds": ["review"]} if linked else {}),
            "options": [{"id": option, "label": option.title(), "resolution": option}
                        for option in ("pass", "fail", "uncertain", "later")],
        },
    )
    monkeypatch.setattr(server, "AGENT_GATEWAY", gateway)
    monkeypatch.setattr(server.QUESTION_ANSWERS, "questions", gateway.questions)

    async def ignore_broadcast(_name, _payload):
        pass

    monkeypatch.setattr(server.QUESTION_ANSWERS, "broadcast", ignore_broadcast)
    gateway.progress_writes.replace({
        "sessionId": "runtime-session", "projectRoot": str(tmp_path),
        "items": [{"id": "review", "title": "Confirm appearance", "completionChecks": [{
            "tool": "vrcforge_ask_user", "result": {"question": question["question"], "resolution": "pass"},
        }]}, {"id": "another", "title": "A different appearance", "completionChecks": [
            {"tool": "vrcforge_ask_user", "result": {"resolution": "pass"}},
        ]}],
    })
    request = AgentQuestionAnswerRequest.model_validate({
        "answer": text, "sessionId": "runtime-session",
        **({"answerAction": choice} if choice in {"skip", "custom"} else {"answerAction": "option", "selectedOptionId": choice}),
        "projectRoot": str(tmp_path),
    })
    try:
        result = asyncio.run(server.question_routes.app_answer_agent_question(question["questionId"], request))
        assert result["question"]["status"] == "answered"
        assert result["question"]["resolution"] == resolution
        assert result["question"]["selectedOptionId"] == ("" if choice in {"skip", "custom"} else choice)
        assert result["question"]["answerAction"] == (choice if choice in {"skip", "custom"} else "option")
        bare_rejection = choice == "fail" and not text
        assert result["question"]["answer"] == ("Fail" if bare_rejection else text)
        if choice == "skip":
            assert result["runtimeContinuation"]["status"] == "settled_without_dispatch"
            assert not completed.is_set()
            assert results == []
        else:
            assert result["runtimeContinuation"]["status"] == "queued"
            assert completed.wait(5)
            assert results[0]["sessionId"] == first["sessionId"]
            assert results[0]["turnId"] != first["turnId"]
            if choice == "later":
                assert len(prompts) == 1
                assert results[0]["plan"]["completionGate"]["reason"] == "user_deferred"
            else:
                assert result["question"]["answer"] in prompts[1]
        assert gateway.questions.list(session_id="runtime-session")["questions"] == []
        states = {todo["progressId"]: todo["status"] for todo in gateway.progress.list(session_id="runtime-session")["items"]}
        assert states == {"review": "pending", "another": "pending"}
        current = gateway.progress.find("review", {"sessionId": "runtime-session", "projectRoot": str(tmp_path)})
        assert current["completionEvidence"].get("0") == (question["questionId"] if linked and choice == "pass" else None)
        repeated = asyncio.run(server.question_routes.app_answer_agent_question(question["questionId"], request))
        assert repeated["idempotent"] is True
    finally:
        assert gateway.continuations.shutdown_runtime_continuations(5)["ok"]
    if choice == "skip":
        assert len(prompts) == 1
    else:
        assert len(results) == 1, "repeating the answer must not start a second turn"
