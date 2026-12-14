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
