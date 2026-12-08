"""Scoped question reads and creation."""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from agent_question_service import AgentQuestionService, AgentQuestionServiceError
from backend.application.questions import QuestionAnswers
from backend.tools.contracts import AgentGatewayError
from backend.tasks.questions import read_scoped_question
from backend.transport.errors import runtime_http_error
from backend.transport.ws import DashboardEventBus
from dashboard_api_models import AgentQuestionCreateRequest, AgentQuestionAnswerRequest

answers: QuestionAnswers
questions: AgentQuestionService
events: DashboardEventBus
router = APIRouter()


@router.get("/api/app/agent/questions")
def app_agent_questions(limit: int = 50, sessionId: str = "", projectRoot: str = "", includeAnswered: bool = False,
                        activeOnly: bool = False, questionId: str = "") -> dict[str, Any]:
    if questionId:
        try:
            return read_scoped_question(questions, questionId, session_id=sessionId, project_root=projectRoot)
        except AgentQuestionServiceError as exc:
            raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    return questions.list(
        limit=0 if activeOnly else limit, session_id=sessionId, project_root=projectRoot,
        include_answered=includeAnswered or activeOnly, keep_active=activeOnly,
    )


@router.post("/api/app/agent/questions")
async def app_create_agent_question(request: AgentQuestionCreateRequest) -> dict[str, Any]:
    try:
        payload = questions.create(request.model_dump(by_alias=True))
    except AgentQuestionServiceError as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
    await events.broadcast("agentQuestions", questions.list(limit=30, session_id=request.session_id or "", project_root=request.project_root or "", include_answered=True))
    return payload


@router.post("/api/app/agent/questions/{question_id}/answer")
async def app_answer_agent_question(question_id: str, request: AgentQuestionAnswerRequest) -> dict[str, Any]:
    try:
        return await answers.answer(question_id, request, foreground_app=True)
    except (AgentQuestionServiceError, AgentGatewayError) as exc:
        raise runtime_http_error("agent_goal_request_failed", exc.status_code, exc) from exc
