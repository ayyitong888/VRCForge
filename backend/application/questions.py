"""Answer a durable question and publish the resulting question and goal state."""
from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from agent_question_service import AgentQuestionService
from backend.application.goals import BackgroundGoalActions
from dashboard_api_models import AgentQuestionAnswerRequest


@dataclass
class QuestionAnswers:
    questions: AgentQuestionService
    broadcast: Callable[[str, Any], Awaitable[None]]
    background: BackgroundGoalActions

    async def answer(
        self, question_id: str, request: AgentQuestionAnswerRequest, *, foreground_app: bool = False,
    ) -> dict[str, Any]:
        payload = self.questions.answer(
            question_id,
            {
                "answer": request.answer,
                "answerAction": request.answer_action,
                "resolution": request.resolution,
                "displayedCaptureUris": request.displayed_capture_uris,
                "settleOnly": request.settle_only,
                "attachments": request.attachments,
                "value": request.value,
                "optionId": request.option_id,
                "selectedOptionId": request.selected_option_id,
                "sessionId": request.session_id,
                "projectRoot": request.project_root,
            },
            foreground_app=foreground_app,
        )
        await self.broadcast("agentQuestions", {"questions": [payload["question"]]})
        if payload.get("goalDelivery") is not None:
            await self.background.broadcast_background_goal_state({})
        return payload
