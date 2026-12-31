"""Question continuation request assembly for runtime turns."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from agent_runtime_turn_identity import dispatch_turn_id
from agent_task_loop import approval_task_context, prepare_approval_task_continuation
from backend.agent.action_policy import deferred_review_plan
from backend.approval.checkpoints import is_unity_project_root
from backend.common.values import ensure_dict


def question_dispatch_result(
    result: Mapping[str, Any], seed: Mapping[str, Any], *, new_turn: bool, local_pause: bool,
) -> tuple[bool, Mapping[str, Any]]:
    """Only replies after the answer (or an explicit local pause) confirm dispatch."""
    previous_replies = 0 if new_turn else int(seed.get("modelTurnsUsed") or 0)
    plan = ensure_dict(result.get("plan"))
    handled = result.get("modelReplyCount", 0) > previous_replies or (
        local_pause and plan.get("nextStep") == "needs_user_action")
    if not handled or new_turn or not seed.get("_authenticatedQuestionFeedbackPending"):
        return handled, result
    gate = {"status": "needs_user_action", "reason": "visual_checkpoint_pending"}
    return True, {
        **result, "status": "needs_user_action", "completionGate": gate,
        "plan": {**plan, "nextStep": "needs_user_action", "continueLoop": False, "completionGate": gate},
        "task": {**ensure_dict(result.get("task")), "status": "needs_user_action"},
    }


def build_question_continuation_dispatch(
    question_id: str,
    task_seed: Mapping[str, Any],
    continuation_prompt: str,
    *,
    client_turn_id: str,
    new_turn: bool,
    read_parked_origin: Callable[[str, str, str], Mapping[str, Any] | None],
) -> dict[str, Any] | None:
    """Prepare params, continuation payload, and desktop context for a question reply."""
    seed = dict(task_seed or {})
    browser_open = ensure_dict(seed.pop("_browserOpenRequest", None))
    browser_adult_confirmed = browser_open.pop("adultConfirmed", False) is True
    browser_click_target = str(seed.pop("_browserClickTarget", "") or "")
    browser_approved = seed.pop("_authenticatedBrowserApproved", False) is True
    foreground_app = seed.pop("_foregroundAppQuestionAnswer", False) is True
    feedback_pending = bool(seed.pop("_authenticatedQuestionFeedbackPending", False))
    seed.pop("_questionFeedbackRevision", None)
    task_context = approval_task_context(seed, tool="vrcforge_ask_user", arguments=ensure_dict(seed.get("requestedArguments")))
    if task_context is None:
        return None
    task_context["continueAfterApproval"] = True
    completion = {
        "actionId": seed.get("requestedActionId") or "",
        "kind": seed.get("requestedKind") or "skill",
        "tool": seed.get("requestedTool") or "vrcforge_ask_user",
        "status": "completed",
        "outcome": {
            "status": "completed",
            "summary": "The user answered the pending Question.",
            "questionId": question_id,
        },
    }
    prepared = prepare_approval_task_continuation(
        {"id": question_id, "taskContext": task_context, "agentName": seed.get("agentName")},
        {"status": "applied", "taskCompletion": completion, "result": {"questionId": question_id}},
    )
    if prepared is None:
        return None
    params = ensure_dict(prepared.get("params"))
    params["clientTurnId"] = client_turn_id
    params["planMode"] = task_context.get("planMode") is True
    project_type = seed.get("_foregroundProjectType") or seed.get("_projectType")
    project_root = str(params.get("projectRoot") or "")
    if foreground_app and project_type not in ("unity", "general"):
        project_type = "unity" if project_root and is_unity_project_root(Path(project_root)) else "general"
    if project_type in ("unity", "general"):
        params["_projectType"] = project_type
        params["_projectContextActive"] = project_type == "unity" and bool(project_root)
    if seed.get("followupLaneId"):
        params["followupLaneId"] = str(seed["followupLaneId"])
    params["message"] = str(seed.get("objective") or "") + "\n" + continuation_prompt
    if feedback_pending and not new_turn:
        params["_questionFeedbackPending"] = True
    authenticated_attachments = seed.pop("_authenticatedUserAttachments", None)
    if isinstance(authenticated_attachments, list) and authenticated_attachments:
        params["attachments"] = authenticated_attachments
    continuation = ensure_dict(prepared.get("taskContinuation"))
    continuation["source"] = "question_answered"
    authenticated_answer = str(seed.pop("_authenticatedUserAnswer", "") or "")
    continuation["questionId"] = question_id
    if not new_turn and seed.get("_pendingQuestionAnswerIds"):
        continuation["pendingQuestionAnswerIds"] = seed["_pendingQuestionAnswerIds"]
    if authenticated_answer:
        continuation["authenticatedQuestionAnswer"] = {
            "questionId": question_id,
            "answer": authenticated_answer,
            "sessionId": str(seed.get("sessionId") or ""),
            "turnId": str(seed.get("turnId") or ""),
            "clientTurnId": str(seed.get("clientTurnId") or ""),
            "projectRoot": str(seed.get("projectRoot") or ""),
        }
    if isinstance(authenticated_attachments, list) and authenticated_attachments:
        continuation["authenticatedQuestionAttachments"] = authenticated_attachments
    continuation["plannerObservation"] = {
        "tool": "vrcforge_ask_user", "kind": "skill", "status": "completed",
        "result": {"questionId": question_id, "answer": continuation_prompt},
    }
    if browser_open:
        continuation["plannerObservation"]["result"]["answer"] = (
            f"The user authorized only this browser open request: {json.dumps(browser_open, ensure_ascii=False)}. Repeat it once."
            if browser_approved else "The user did not allow opening the page. Continue without opening it."
        )
    elif browser_click_target:
        continuation["plannerObservation"]["result"]["answer"] = (
            f"The user authorized only browser click target {browser_click_target}. Repeat that exact click once."
            if browser_approved else "The user did not authorize the click. Continue without it."
        )
    if seed.get("_toolLoopPause") is True:
        context = dict(ensure_dict(continuation.get("context")))
        context.pop("_nativeConversation", None)
        context.pop("_nativeAdmittedToolNames", None)
        continuation["context"] = context
    if new_turn:
        params["message"] = authenticated_answer or "Please see my attached answer to the previous question."
        if authenticated_answer:
            params["_humanUserMessageSource"] = {
                "source": "app_user_message", "message": authenticated_answer,
                "sessionId": params["session_id"], "clientTurnId": client_turn_id,
                "projectRoot": params["projectRoot"],
            }
        continuation = {key: continuation[key] for key in ("source", "questionId", "plannerObservation")}
        continuation["previousObjective"] = str(seed.get("objective") or "")
        continuation["previousTaskId"] = seed.get("taskId")
        origin_turn = dispatch_turn_id(seed)
        origin_client = str(seed.get("clientTurnId") or "")
        if seed.get("_questionKind") != "visual_checkpoint" and origin_turn and origin_client:
            parked = ensure_dict(read_parked_origin(str(seed.get("sessionId") or ""), origin_client, origin_turn))
            parked_plan = ensure_dict(parked.get("plan"))
            if parked_plan.get("nextStep") == "waiting_for_tool" and parked_plan.get("reason") == "sub_agent_pending":
                continuation["roundParent"] = {"turnId": origin_turn, "clientTurnId": origin_client}
        if seed.get("_visualClarification"):
            prompt = "哪一套、哪个部位需要调整？请说说哪里不对，也可以发一张标注图。"
            continuation["terminalPlan"] = {
                "planner": "runtime", "nextStep": "needs_user_action", "continueLoop": False,
                "reply": prompt, "summary": prompt,
                "publicMessages": [{"id": f"{question_id}:clarify", "phase": "final_answer", "text": prompt}],
                "completionGate": {"status": "needs_user_action", "reason": "visual_feedback_required",
                                   "questionId": question_id},
            }
        elif seed.get("_questionBlocking") and seed.get("_questionResolution") == "later":
            continuation["terminalPlan"] = deferred_review_plan(question_id)
    if authenticated_attachments:
        continuation["hasAnswerAttachments"] = True
    return {
        "params": params,
        "continuation": continuation,
        "agentName": str(prepared.get("agentName") or "desktop-agent"),
        "desktopContext": {
            "browser_parent_turn_id": str(seed.get("clientTurnId") or ""),
            "browser_open_decision": (browser_open["url"], browser_open.get("browser", ""), browser_approved) if browser_open else None,
            "browser_adult_confirmed": browser_adult_confirmed,
            "browser_click_target": browser_click_target,
            "browser_click_approved": browser_approved,
            "browser_available": foreground_app,
            "desktop_foreground": foreground_app and not (browser_open or browser_click_target),
            "desktop_user_instruction": authenticated_answer if foreground_app else "",
        },
    }
