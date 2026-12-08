"""Project steering inputs into legacy conversation history."""
from typing import Any, Mapping

from agent_runtime_input import classify_steer
from agent_runtime_turn_identity import dispatch_turn_id
from backend.common.values import ensure_dict, utc_now_iso


def legacy_runtime_steer_history(item: Mapping[str, Any]) -> list[dict[str, str]]:
    source = classify_steer(str(item.get("inputId") or ""))
    now = utc_now_iso()
    entries = [{
        "role": "user" if source.is_human else "runtime",
        "text": str(item.get("message") or ""),
        **({"authorRole": source.value} if not source.is_human else {}),
        "createdAt": now,
    }]
    if answer := str(item.get("authenticatedAnswer") or ""):
        entries.append({"role": "user", "text": answer, "createdAt": now})
    return entries


def question_input_owner(
    input_id: str, read_questions, *, session_id: str, client_turn_id: str, turn_id: str = "",
) -> Mapping[str, object] | None:
    if not str(input_id).startswith("question-answer:"):
        return None
    question_id = str(input_id)[len("question-answer:"):]
    question = read_questions(include_answered=True).get(question_id, {})
    seed = ensure_dict(question.get("runtimeTaskSeed"))
    if ((question.get("blocking", True) is False or question.get("kind") == "visual_checkpoint")
            and question.get("status") == "answered"
            and seed.get("sessionId") == session_id and seed.get("clientTurnId") == client_turn_id
            and (not turn_id or dispatch_turn_id(seed) == turn_id)):
        return question
    return None
