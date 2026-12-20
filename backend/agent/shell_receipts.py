"""Identify process observations and the approval receipts still owned by a task."""

from collections.abc import Mapping
from typing import Any

from external_tool_result_contract import confirmed_not_executed


def shell_not_executed(outcome: Mapping[str, Any]) -> bool:
    """Only a confirmed pre-dispatch refusal can be left in Shell history."""
    return (
        confirmed_not_executed(outcome)
        and not outcome.get("mutationMayHaveStarted")
        and not outcome.get("requestMayHaveCommitted")
        and not outcome.get("checkpointRecoveryRequired")
        and not outcome.get("temporaryCleanupRequired")
    )


def is_shell_process_observation(tool: str, arguments: Any) -> bool:
    return (
        tool == "vrcforge_shell_process" and isinstance(arguments, Mapping)
        and str(arguments.get("action") or "list").strip().lower() in {"list", "poll", "log"}
    )


def pending_shell_approvals(actions, session_id):
    """Bind a yielded launch to its original approval, execution and process."""
    pending = {}
    for action in actions:
        if action["kind"] != "shell" or action["status"] != "running":
            continue
        outcome = action["outcome"]
        ref = (outcome.get("references") or {}).get("approval") or {}
        if not ref.get("id") or not ref.get("executionId") or ref.get("sessionId") != session_id:
            continue
        target = (outcome.get("nextAction") or {}).get("arguments") or {}
        if not ref.get("shellSessionId") or target.get("sessionId") != ref["shellSessionId"]:
            continue
        pending[ref["id"]] = (action["actionId"], ref["executionId"], ref["shellSessionId"])
    return pending


def observe_process(actions, current, arguments, views, requirements, exit_receipt):
    """A successful kill settles its request, not the operation the process was running."""
    from agent_tool_result_contract import normalize_agent_tool_result

    if not isinstance(arguments, Mapping):
        return
    session_id = str(arguments.get("sessionId") or arguments.get("session_id") or "").strip()
    if not session_id:
        return
    result = next((view for view in views if isinstance(view.get("session"), Mapping)
                   and view["session"].get("sessionId") == session_id), None)
    if not result:
        return
    session = result["session"]
    tool, action_id = current["tool"], current["actionId"]
    if (arguments.get("action") == "kill" and result.get("action") == "kill"
            and result.get("ok") is True and current["status"] in {"completed", "pending"}):
        current["killSessionId"] = session_id
    elif not (is_shell_process_observation(tool, arguments)
              and current["outcome"].get("status") in {"ok", "done", "truncated"}):
        return
    if session.get("status") not in {"finished", "timed_out", "killed", "termination_failed"}:
        return
    killed = False
    if session["status"] == "killed" and not session.get("terminationFailed"):
        for control in [*actions, current]:
            if control.get("killSessionId") == session_id and control["status"] in {"pending", "completed"}:
                killed = True
                control.update(status="completed", outcome=normalize_agent_tool_result(
                    {"ok": True, "readbackVerified": True, "readback": {"sessionId": session_id, "status": "killed"}},
                    write=True, fallback_summary="Shell termination confirmed."))
                if control is not current:
                    control["completionReadActionId"] = action_id
    for prior in actions:
        if (prior["kind"] != "shell" or prior["status"] != "running"
                or prior["outcome"].get("nextAction") != {"tool": tool, "arguments": {"action": "poll", "sessionId": session_id}}
                or (prior["outcome"].get("references") or {}).get("approval")):
            continue
        receipt = exit_receipt(session)
        prior.update(status="completed" if receipt["ok"] else "failed",
                     outcome=normalize_agent_tool_result(receipt, write=False,
                     fallback_summary=f"Shell exited with code {session.get('exitCode')}."),
                     completionReadActionId=action_id)
        prior.pop("runtimeStatus", None)
        if killed and not prior.get("writeTransaction") and not any(
                req.get("actionId") == prior["actionId"] or not req.get("actionId") and req.get("kind") in {"shell", "action"}
                for req in requirements):
            prior.update(status="superseded", supersededBy=action_id)
