"""Bind turn inputs to their owners and project consumed steers into the turn."""
from __future__ import annotations

from dataclasses import dataclass

from backend.agent import play_rounds, todo_gate_hooks
from backend.common.values import ensure_dict, ensure_list
from backend.context import attachments as runtime_attachments


TASK_ENTRY = (
    "New user turn. Past actions and unfinished items are evidence, not a request to continue. "
    "Inspect or answer questions without starting edits. If the latest user input requests a change, "
    "quote the part requesting it verbatim in requested_change on your first task action (including a TODO update). "
    "Put it alongside tool, steps or action. Continue that task without repeating it."
)


def assignment_scope(continuation_context, pending_task, task_loop, replacement):
    request = continuation_context.get("currentWriteRequest")
    objective = task_loop.objective if replacement else (
        pending_task.get("objective") or (request or {}).get("assignmentObjective") or task_loop.objective
    )
    return request, objective


def answer_owners(continuation_source, continuation, continuation_context, subagent_parent_turn):
    question_id = continuation.get("questionId") if continuation_source == "question_answered" else None
    parent = None
    if subagent_parent_turn:
        session_id, parent_turn_id, parent_client_id = subagent_parent_turn
        parent = {
            "sessionId": session_id, "projectRoot": continuation_context.get("projectRoot"),
            "originTurnId": parent_turn_id, "originClientTurnId": parent_client_id,
            "runtimeTaskId": continuation_context.get("taskId"),
        }
    return question_id, parent


@dataclass
class TurnFeedback:
    """Keep Play decisions and verbatim feedback tied to the same input source."""

    client_turn_id: str
    rounds: play_rounds.PlayRounds
    user_inputs: list[tuple[str, str]]
    project_context_active: bool
    is_child: bool

    def answer_request(self, answer, ref, continuation_context, continuation):
        self.rounds.decision(answer["text"], answer["id"], ref.get("text", ""))
        if self.project_context_active and not self.is_child:
            request = {
                "text": answer["text"], "question": ref.get("text", ""),
                "inputId": "question-answer:" + answer["id"],
                "answerTaskId": continuation_context.get("taskId") or continuation.get("previousTaskId"),
            }
            if ref.get("answerTaskId") and ref["answerTaskId"] == request["answerTaskId"]:
                request.update(_choice_fields(ref))
                if continuation.get("hasAnswerAttachments"):
                    request["hasAnswerAttachments"] = True
            return request
        return None

    def record_message(self, user_source, message):
        self.rounds.decision(str(user_source.get("message") or message), self.client_turn_id)
        return todo_gate_hooks.feedback_source(
            self.user_inputs, str(user_source.get("message") or message), clientTurnId=self.client_turn_id,
        )

    def record_steer(self, item, classify_steer, question_reference):
        input_id = str(item.get("inputId") or "")
        answer = item.get("authenticatedAnswer")
        if not input_id or not (answer or classify_steer(input_id).is_human):
            return None
        source_ids = {"inputId": input_id, "clientTurnId": self.client_turn_id}
        if answer and input_id.startswith("question-answer:"):
            source_ids["questionId"] = input_id.removeprefix("question-answer:")
        ref = question_reference(source_ids["questionId"]) if "questionId" in source_ids else {}
        if answer or not self.is_child:
            self.rounds.decision(
                str(answer or item.get("message") or ""), source_ids.get("questionId") or input_id,
                (ref or {}).get("text", ""),
            )
        feedback = todo_gate_hooks.feedback_source(
            self.user_inputs, str(answer or item.get("message") or ""), **source_ids,
        )
        request = None
        if self.project_context_active and not self.is_child:
            request = {"text": answer or item.get("message") or "", "inputId": input_id,
                       **({"question": (ref or {}).get("text", "")} if answer else {})}
            if answer and ref and ref.get("answerTaskId"):
                request.update(_choice_fields(ref))
                if item.get("attachments"):
                    request["hasAnswerAttachments"] = True
        return feedback, request


def _choice_fields(ref):
    return {key: ref.get(key) for key in ("answerTaskId", "questionKind", "questionOptions", "selectedOptionId", "answerAction")}


def record_attachments(item, native_binding, observe, analyze_images):
    attachments = ensure_list(item.get("attachments"))
    if not attachments:
        return
    images = runtime_attachments.runtime_image_attachments(attachments)
    analysis = analyze_images(item, images) if images else None
    if analysis is not None:
        model_label = " · ".join(filter(None, (
            str(analysis.get("providerLabel") or analysis.get("provider") or ""),
            str(analysis.get("model") or ""),
        )))
        text = str(analysis.get("text") or analysis.get("notice") or "Image analysis did not complete.")
        attachments, _ = runtime_attachments.discard_runtime_image_payloads(attachments)
        item["attachments"] = attachments = [
            *attachments,
            {"name": f"Delegated image analysis ({model_label or 'vision model'})",
             "payloadKind": "text", "text": text},
        ]
    if not native_binding:
        turn_context = ensure_dict(observe.get("turn"))
        turn_context["attachments"] = [*ensure_list(turn_context.get("attachments")), *attachments]
        if runtime_attachments.runtime_image_attachments(attachments):
            turn_context["directImageInput"] = True
        observe["turn"] = turn_context


def memory_inputs(items, seen, classify_steer):
    """Record each ID once and let the caller apply memory requirements in input order."""
    for item in items:
        input_id = str(item.get("inputId") or "").strip()
        if input_id and input_id not in seen and len(seen) < 256:
            seen.add(input_id)
            if not classify_steer(input_id).is_human and not item.get("authenticatedAnswer"):
                continue
            yield str(item.get("authenticatedAnswer") or item.get("message") or "")
