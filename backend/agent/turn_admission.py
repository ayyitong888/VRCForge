"""Resolve turn ownership and prepare the request before the first model call."""
from __future__ import annotations

import secrets
from datetime import datetime, timezone
from typing import Any, Mapping

from backend.agent import settlement
from backend.common.values import ensure_dict, ensure_list
from backend.context import attachments as runtime_attachments
from backend.providers.vision import run_vision_analysis


def resolve_turn_ids(params) -> tuple[str, str, str]:
    """Publish all three IDs before attempting to acquire the session."""
    session_id = str(params.get("session_id") or params.get("sessionId") or "").strip()
    if not session_id:
        session_id = f"sess_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
    turn_id = f"turn_{datetime.now(timezone.utc).strftime('%Y%m%d_%H%M%S_%f')}_{secrets.token_hex(3)}"
    client_turn_id = str(params.get("client_turn_id") or params.get("clientTurnId") or "").strip() or turn_id
    params["_resolvedRuntimeSessionId"] = session_id
    params["_resolvedRuntimeTurnId"] = turn_id
    params["_resolvedRuntimeClientTurnId"] = client_turn_id
    return session_id, turn_id, client_turn_id


def subagent_admission(params, continuation, continuation_context, session_id):
    subagent_parent_turn = None
    if continuation.get("source") == "sub_agent_finished":
        seed = continuation_context
        parent_turn_id = str(seed.get("usageParentTurnId") or seed.get("turnId") or "")
        parent_client_id = str(seed.get("clientTurnId") or "")
        if seed.get("sessionId") == session_id and parent_turn_id and parent_client_id:
            subagent_parent_turn = (session_id, parent_turn_id, parent_client_id)
    raw_route = params.get("subAgentRoute")
    if raw_route is None:
        raw_route = continuation_context.get("subAgentRoute")
    sub_agent_route = raw_route if isinstance(raw_route, Mapping) else None
    return subagent_parent_turn, sub_agent_route


def attachment_inspection_owners(params, continuation_context, continuation_completion, session_id):
    attachment_owners = tuple(params.get("_attachmentInspectionOwners") or ())
    if (not attachment_owners and continuation_completion
            and continuation_context.get("sessionId") == session_id
            and continuation_context.get("_attachmentInspectionAllowed") is True):
        parent_chat = str(continuation_context.get("parentChatId") or "")
        attachment_owners = tuple(value for value in (parent_chat, session_id) if value)
    return attachment_owners


def prepare_request(turns, params, session_id, chat_id, canonical_history_role):
    history = [{k: v for k, v in entry.items() if not k.startswith("_")}
               for entry in ensure_list(params.get("history")) if isinstance(entry, dict)]
    history = [{**entry, "role": role} for entry in history if (role := canonical_history_role(entry))]
    history = turns._resolve_runtime_history(history, session_id=session_id, chat_id=chat_id)
    attachments = runtime_attachments.normalize_runtime_attachments(params.get("attachments"))
    params["_runtimeAttachments"] = attachments
    project_root = str(params.get("projectRoot") or params.get("project_root") or params.get("projectPath") or "").strip()
    turns.workspace_guard.register_runtime_project_scope(project_root)
    return history, attachments, project_root


def bind_project_input(params, project_root):
    """Authenticate against the original request IDs, including absent IDs."""
    project_context_active = (
        params.get("_projectContextActive") is not False
        if "_projectContextActive" in params
        else bool(project_root)
    )
    params["_projectContextActive"] = project_context_active
    user_source = ensure_dict(params.get("_humanUserMessageSource"))
    authenticated_app_input = user_source.get("source") == "app_user_message" and (
        str(user_source.get("sessionId") or "") == str(params.get("session_id") or params.get("sessionId") or "")
        and str(user_source.get("clientTurnId") or "") == str(params.get("client_turn_id") or params.get("clientTurnId") or "")
        and str(user_source.get("projectRoot") or "") == project_root
    )
    return project_context_active, user_source, authenticated_app_input


def question_answer(continuation, continuation_source, session_id, project_root):
    authenticated_answer = ensure_dict(continuation.get("authenticatedQuestionAnswer"))
    owned_answer = (
        continuation_source == "question_answered"
        and bool(continuation.get("questionId"))
        and authenticated_answer.get("questionId") == continuation["questionId"]
        and authenticated_answer.get("sessionId") == session_id
        and authenticated_answer.get("projectRoot") == project_root
    )
    return authenticated_answer, owned_answer


def bind_task_model(task_loop, params):
    task_loop.model_override_base = str(params.get("_modelOverrideBase") or "")
    if task_loop.model_override_base:
        task_loop.provider = str(params.get("provider") or "")
        task_loop.model = str(params.get("model") or "")
    # Persist the host-resolved bound in every continuation seed, including
    # questions restored before the frontend had discovered model capacity.
    bound_context_limit = params.get("_contextCompactionLimit")
    if isinstance(bound_context_limit, int) and bound_context_limit > 0:
        task_loop.context_limit = bound_context_limit


def stale_adjustment(handoff, resuming_task, continuation_context, task_continuation, user_adjustment_receipt):
    stale_continuation = resuming_task and (
        not handoff.get("closed") or
        (continuation_context.get("clientTurnId") and continuation_context.get("clientTurnId") == handoff.get("clientTurnId"))
    )
    # A completed finalize/abort may settle its own approval continuation.
    completed_handoff = user_adjustment_receipt(ensure_dict(task_continuation).get("execution"))
    completed_arguments = ensure_dict(continuation_context.get("requestedArguments"))
    completed_arguments = ensure_dict(completed_arguments.get("arguments")) or completed_arguments
    completed_current_handoff = bool(
        handoff.get("closed") and completed_handoff
        and completed_handoff["operation"] != "user_adjustment_prepare"
        and completed_arguments.get("handoffId") == handoff["receipt"]["handoffId"]
    )
    return stale_continuation and not completed_current_handoff


def refresh_adjustment(turns, session_id, project_root, handoff, build_request, validate_read):
    """Retry an unconfirmed stop using its original owner before reading the handoff."""
    handoff_terminal = None
    fresh_handoff = None
    try:
        cancellation = ensure_dict(handoff.get("cancellation"))
        if settlement.user_adjustment_stop_plan(cancellation)["completionGate"]["reason"] == "user_adjustment_stop_unconfirmed":
            cancellation = turns.cancellation._cancel_runtime_owned_work(
                session_id=session_id, turn_id=handoff["turnId"], client_turn_id=handoff["clientTurnId"],
                reason="user_adjustment_handoff",
            )
            turns._runtime_session_state.set_user_adjustment(session_id, project_root, {**handoff, "cancellation": cancellation})
            stop_plan = settlement.user_adjustment_stop_plan(cancellation)
            if stop_plan["completionGate"]["reason"] == "user_adjustment_stop_unconfirmed":
                handoff_terminal = stop_plan
                raise ValueError(stop_plan["businessStatus"]["message"])
        request = build_request(handoff["receipt"], handoff["arguments"])
        handler = turns.write_handler("vrcforge_user_adjustment_handoff")
        if handler is None or handler.request_preparer is None:
            raise ValueError("The handoff fresh-read handler is unavailable.")
        _, preview = handler.request_preparer(request, None)
        fresh_handoff = validate_read(handoff["receipt"], preview)
        turns.audit.append({
            "event": "user_adjustment_fresh_read", "sessionId": session_id,
            "projectRoot": project_root, "handoffId": handoff["receipt"]["handoffId"], "status": "verified",
        })
    except Exception as exc:
        if handoff_terminal is None:
            handoff_terminal = settlement.user_adjustment_wait_plan("The handoff could not be freshly verified: " + str(exc))
    return handoff_terminal, fresh_handoff


def prepare_attachments(turns, params, observe, message, attachments, handoff_terminal):
    if attachments:
        observe["turn"] = {"attachments": attachments}
    # 图片附件 → 视觉委托：一轮最多分析一次，结果（或诚实提示）注入本轮。
    vision_payload: dict[str, Any] | None = None
    image_attachments = runtime_attachments.runtime_image_attachments(attachments)
    if image_attachments and not handoff_terminal:
        if turns._vision_profile_enabled():
            vision_payload = run_vision_analysis(turns.vision_analyze_fn, message, image_attachments)
            if (
                str(vision_payload.get("status") or "") == "error"
                and not bool(vision_payload.get("retainImages"))
            ):
                attachments, discarded_count = runtime_attachments.discard_runtime_image_payloads(attachments)
                params["_runtimeAttachments"] = attachments
                vision_payload["discardedImageCount"] = discarded_count
            turn_context = ensure_dict(observe.get("turn"))
            if attachments:
                turn_context["attachments"] = attachments
            turn_context["visionAnalysis"] = vision_payload
            observe["turn"] = turn_context
        else:
            # Keep the original data URL on the same planner turn. The
            # planner projects it into the main model's multimodal input;
            # no separate vision request is made in this mode.
            turn_context = ensure_dict(observe.get("turn"))
            turn_context["directImageInput"] = True
            observe["turn"] = turn_context
    return attachments, vision_payload
