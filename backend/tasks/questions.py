"""Question domain service and runtime pending-question projection."""

from __future__ import annotations

import json
from typing import Any

from agent_question_service import AgentQuestionService, AgentQuestionServiceError
from backend.common.values import ensure_dict
from credential_redaction import redact_credential_text


def pending_question_context(questions: AgentQuestionService, session_id: str, project_root: str) -> dict:
    if not session_id:
        return {}
    # An empty project is a wildcard for list(), so filter its owned rows before limiting.
    pending = questions.list(session_id=session_id, project_root=project_root, limit=3,
                             keep_active=not project_root)["questions"]
    owned = [row for row in pending if row.get("status") == "pending"
             and bool(row.get("projectRoot")) == bool(project_root)]
    items = []
    for row in owned[:2]:
        question = redact_credential_text(row["question"])
        item = {"questionId": row["questionId"], "status": "pending",
                "question": question[:480]}
        if len(question) > 480:
            item["questionTruncated"] = True
        options = row.get("options") or []
        if options:
            item["options"] = [redact_credential_text(option["label"]) for option in options[:2]]
            if len(options) > 2:
                item["omittedOptionCount"] = len(options) - 2
        if len(json.dumps([*items, item], ensure_ascii=False)) > 1400:
            item = {"questionId": row["questionId"], "status": "pending", "detailsOmitted": "length_limit"}
            if len(json.dumps([*items, item], ensure_ascii=False)) > 1400:
                break
        items.append(item)
    return {"items": items, **({"hasMore": True} if len(owned) > len(items) else {})} if items else {}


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
