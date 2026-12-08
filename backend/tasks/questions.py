"""Question domain service and runtime pending-question projection."""

from __future__ import annotations

from typing import Any

from agent_question_service import AgentQuestionService, AgentQuestionServiceError
from backend.common.values import ensure_dict


def find_current_pending_question(
    steps: Any,
    questions: AgentQuestionService | None = None,
    *,
    session_id: str = "",
    project_root: str = "",
) -> dict[str, Any] | None:
    """Find a question created by this turn, excluding resumed history."""

    if not isinstance(steps, list):
        return None
    for step in reversed(steps):
        if not isinstance(step, dict) or bool(step.get("historical")):
            continue
        if session_id and not step.get("recordedInteraction"):
            continue
        if questions is None and str(ensure_dict(step.get("outcome")).get("status") or "") not in {
            "needs_user_action", "awaiting_approval"
        }:
            continue
        question_id = str(
            ensure_dict(ensure_dict(step.get("result")).get("question")).get("questionId") or ""
        ).strip()
        if question_id and questions is not None:
            if session_id:
                try:
                    current = questions.get_scoped(question_id, session_id=session_id, project_root=project_root)
                except AgentQuestionServiceError:
                    continue
            else:
                current = questions._project(include_answered=True).get(question_id, {})
            if current.get("status") != "pending":
                continue
        if question_id or step.get("recordedInteraction") is True:
            return step
    return None


def read_scoped_question(
    questions: AgentQuestionService, question_id: str, *, session_id: str, project_root: str,
) -> dict[str, Any]:
    question = questions.get_scoped(question_id, session_id=session_id, project_root=project_root)
    return {"ok": True, "schema": "vrcforge.agent_questions.v1", "questions": [question], "count": 1}
