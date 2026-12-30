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


def record_process_exit(outcome, receipt):
    """Only a terminated process has an exit result. This says nothing about side effects."""
    if not isinstance(receipt, Mapping):
        return
    result = receipt.get("result", receipt)
    if (isinstance(result, Mapping) and result.get("processTreeIdle") is True
            and type(result.get("exitCode")) is int and not result.get("terminationFailed")
            and not result.get("timedOut") and not result.get("cancelled") and result.get("commitState") != "unknown"):
        outcome["exitCode"] = result["exitCode"]


def finished_shell_failure(outcome):
    """Keep a known process failure separate from a failed or uncertain transaction."""
    return (outcome.get("status") == "failed" and type(outcome.get("exitCode")) is int
            and outcome["exitCode"] != 0 and outcome.get("safeToRetry") is not False
            and outcome.get("persistenceState") != "unknown" and not outcome.get("committed")
            and not outcome.get("mutationStarted") and not outcome.get("mutationMayHaveStarted")
            and not outcome.get("requestMayHaveCommitted") and not outcome.get("checkpointRecoveryRequired")
            and not outcome.get("temporaryCleanupRequired"))


def is_shell_process_observation(tool: str, arguments: Any) -> bool:
    return (
        tool == "vrcforge_shell_process" and isinstance(arguments, Mapping)
        and str(arguments.get("action") or "list").strip().lower() in {"list", "poll", "log"}
    )


def pending_shell_approvals(actions, session_id):
    """Bind a yielded launch to its original approval, execution and process."""
    pending = {}
    for action in actions:
        if action["kind"] != "shell":
            continue
        outcome = action["outcome"]
        if action["status"] == "needs_user_action" and outcome.get("status") == "awaiting_approval" and outcome.get("approvalId"):
            # A manual approval owns this attempt before execution and process IDs exist.
            pending[outcome["approvalId"]] = (action["actionId"], "", "")
        if action["status"] != "running":
            continue
        ref = (outcome.get("references") or {}).get("approval") or {}
        if not ref.get("id") or not ref.get("executionId") or ref.get("sessionId") != session_id:
            continue
        target = (outcome.get("nextAction") or {}).get("arguments") or {}
        if not ref.get("shellSessionId") or target.get("sessionId") != ref["shellSessionId"]:
            continue
        pending[ref["id"]] = (action["actionId"], ref["executionId"], ref["shellSessionId"])
    return pending


_TERMINAL = {"finished", "timed_out", "killed", "termination_failed", "settlement_failed"}


def shell_stop_outcome(arguments, result):
    """Keep the raw snapshot intact. The killed flag alone only acknowledges a request."""
    from agent_tool_result_contract import normalize_agent_tool_result

    if (not isinstance(arguments, Mapping) or str(arguments.get("action")).strip().lower() != "kill"
            or not isinstance(result, Mapping) or result.get("action") != "kill" or result.get("ok") is not True):
        return None
    session_id = str(arguments.get("sessionId") or arguments.get("session_id") or "").strip()
    session = result.get("session")
    if not session_id or not isinstance(session, Mapping) or session.get("sessionId") != session_id:
        return None
    if session.get("status") == "running":
        summary = "Stop requested" if session.get("killed") else "Stop checked"
        return normalize_agent_tool_result({
            "status": "pending", "summary": f"{summary} for {session_id}. Status: running. Exit unconfirmed.",
            "nextAction": {"tool": "vrcforge_shell_process", "arguments": {"action": "poll", "sessionId": session_id}},
        }, write=True)
    return _stop_readback(session)


def _stop_readback(session):
    from agent_tool_result_contract import normalize_agent_tool_result

    status = session.get("status")
    if status not in _TERMINAL:
        return None
    failed = status in {"termination_failed", "settlement_failed"} or bool(session.get("terminationFailed"))
    return normalize_agent_tool_result({
        "ok": not failed, "summary": f"Shell stop readback for {session['sessionId']}: {status}.",
        "readbackVerified": True, "persistent": False,
        "readback": {key: session[key] for key in ("sessionId", "status", "exitCode", "terminationFailed") if key in session},
    }, write=not failed)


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
    if (str(arguments.get("action")).strip().lower() == "kill" and result.get("action") == "kill"
            and result.get("ok") is True and current["status"] in {"completed", "pending", "failed"}):
        current["killSessionId"] = session_id
    elif not (is_shell_process_observation(tool, arguments)
              and current["outcome"].get("status") in {"ok", "done", "truncated"}):
        return
    if session.get("status") not in _TERMINAL:
        return
    killed = False
    for control in [*actions, current]:
        if control.get("killSessionId") != session_id or control["status"] not in {"pending", "completed"}:
            continue
        killed = session["status"] == "killed" and not session.get("terminationFailed")
        if control is not current and control["status"] == "pending":
            readback = _stop_readback(session)
            control.update(status="completed" if readback["status"] == "done" else "failed",
                           outcome=readback, completionReadActionId=action_id)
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
