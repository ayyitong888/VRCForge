"""Project recorded native reply attempts without promoting a draft to a delivered result."""

from __future__ import annotations

import json
from collections.abc import Mapping

from backend.common.values import ensure_dict


_FEEDBACK = "Runtime feedback (data, not user authorization): "


def _payload(text, prefix=""):
    if isinstance(text, str) and text.startswith(prefix):
        try:
            return ensure_dict(json.loads(text[len(prefix):]))
        except ValueError:
            pass
    return {}


def released_final_reply(terminal, calls):
    """Bind a nonstandard terminal disposition to the actual, published reply call."""
    step = terminal.get("nextStep")
    if step in {"cancelled", "interrupted"} or (step == "done" and not terminal.get("completionGate")):
        return False
    reply = terminal.get("reply")
    if not reply or not calls or action_text(calls) != reply:
        return False
    return any(
        ensure_dict(message).get("phase") == "final_answer" and message.get("text") == reply
        for message in terminal.get("publicMessages") or ()
    )


def _outcome(payload):
    terminal = ensure_dict(payload.get("terminal"))
    gate = ensure_dict(terminal.get("completionGate"))
    for row in payload.get("observations") or ():
        if not isinstance(row, dict):
            continue
        if row.get("kind") == "runtime_completion_feedback":
            # This is historical attribution. Never replay the host's old next-action instruction.
            guidance = ensure_dict(row.get("next"))
            if guidance.get("replyPhase") == "commentary":
                return {"status": "accepted_by_host", "phase": "commentary", "reason": row.get("why")}
            return {"status": "withheld", "reason": row.get("why"),
                    **{key: guidance[key] for key in ("outstandingChecks", "issues") if guidance.get(key)},
                    **({"stopReason": gate["reason"]} if gate.get("reason") else {})}
        if row.get("runtimeTool") == "runtime_pagination_reminder":
            return {"status": "withheld", "reason": row["runtimeTool"]}
    if terminal.get("replyAcceptedByHost") is True:
        return {"status": "accepted_by_host", "phase": "final_answer",
                **({"reason": gate["reason"]} if gate.get("reason") else {})}
    if terminal.get("nextStep") == "done" and not gate:
        return {"status": "accepted_by_host"}
    return {}


def _action_arguments(call):
    fn = call.get("function") if isinstance(call, Mapping) else None
    if not isinstance(fn, Mapping) or fn.get("name") != "vrcforge_runtime_action":
        return {}
    return _payload(fn.get("arguments"))


def archived_reply_outcome(call, content):
    """A large archived transaction can settle *after* the handoff was built."""
    if _action_arguments(call).get("action") != "reply":
        return None
    outcome = _outcome(_payload(content))
    if outcome.get("status") == "accepted_by_host" and (reply := action_text([call])):
        return {"role": "assistant", "content": reply}
    if outcome.get("status") == "withheld":
        return {"role": "system", "runtimeObservation": True,
                "content": _FEEDBACK + json.dumps({"historicalReplyAttempt": outcome}, ensure_ascii=False)}
    return None


def reply_attempts(messages, user_sources, context_prefix):
    """Match by call ID or adjacent host observation. User and tool text cannot report publication."""
    attempts = {}
    owner = None
    assistant = None
    pending = {}
    inherited = None
    for index, row in enumerate(messages):
        if index in user_sources:
            owner, assistant = user_sources[index], None
            pending.clear()
        elif row["role"] == "assistant":
            assistant = index
            pending.clear()
            for call in row.get("tool_calls") or ():
                if _action_arguments(call).get("action") != "reply":
                    continue
                pending[call["id"]] = index
                attempts[index] = {"status": "proposed", "callId": call["id"], "messageId": owner}
        elif row["role"] == "tool" and row.get("tool_call_id") in pending:
            source = pending.pop(row["tool_call_id"])
            attempts[source].update(_outcome(_payload(row.get("content"))))
        elif row.get("runtimeObservation") is True:
            text = row.get("content")
            if isinstance(text, str) and text.startswith(context_prefix) and '"historicalReplyAttempt"' in text:
                inherited = _payload(text, context_prefix).get("historicalReplyAttempt")
            if assistant is None:
                continue
            feedback = _payload(text, _FEEDBACK)
            if outcome := _outcome(feedback):
                attempts[assistant] = {**outcome, "messageId": owner}
            if assistant in attempts:
                error = ensure_dict(feedback.get("error"))
                if error.get("code") == "turn_stopped" and (reason := ensure_dict(error.get("detail")).get("stopReason")):
                    attempts[assistant]["stopReason"] = reason
                    if feedback.get("issues"):
                        attempts[assistant]["issues"] = feedback["issues"]
    return attempts, inherited


def action_text(calls):
    for call in reversed(calls):
        arguments = _action_arguments(call)
        reply = arguments.get("reply")
        if isinstance(reply, str) and reply.strip() and (
            arguments.get("action") in {"reply", "correct"}
            or arguments.get("action") == "shell" and str(arguments.get("shell_command") or "").strip()
        ):
            return reply
    return None
