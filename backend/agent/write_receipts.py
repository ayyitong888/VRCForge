"""Match a verified effect to an earlier uncertain write in this task."""
from collections.abc import Mapping
from os.path import normcase, normpath
from typing import Any


def mapping_views(value: Any) -> list[Mapping[str, Any]]:
    if not isinstance(value, Mapping):
        return []
    result: list[Mapping[str, Any]] = []
    pending: list[tuple[Mapping[str, Any], int]] = [(value, 0)]
    seen: set[int] = set()
    while pending and len(result) < 16:
        current, depth = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        result.append(current)
        if depth >= 4:
            continue
        for key in ("structuredContent", "result", "data", "entrypoint", "toolResult"):
            nested = current.get(key)
            if isinstance(nested, Mapping):
                pending.append((nested, depth + 1))
    return result


SET_PARAMETER = "vrcforge_gesture_manager_set_parameter"
STATUS = "vrcforge_gesture_manager_status"


def _parameter_readback(goal, avatar, views):
    for result in views:
        if (result.get("ok") is not True or result.get("isPlayMode") is not True
                or result.get("targetAvatarPath") != avatar or result.get("boundManagerCount") != 1):
            continue
        return any(
            param.get("name") == goal["name"] and type(param.get("value")) in (float, int)
            and param["value"] == goal["value"]
            for manager in result.get("managers") or () if isinstance(manager, Mapping)
            and manager.get("avatarPath") == avatar and manager.get("moduleConnected") is True
            for param in manager.get("runtimeParameters") or () if isinstance(param, Mapping)
        )
    return False


def observe_write(actions, current, args, views, identity):
    tool = current["tool"]
    if current["kind"] == "write" and isinstance(args, Mapping) and args and (
            current["status"] in {"unknown", "pending", "failed"}
            or any(prior["tool"] == tool and prior.get("operationId") for prior in actions)):
        current["operationId"] = identity("write", tool, args)
        if tool == SET_PARAMETER and args.get("parameterName") and type(args.get("value")) in (int, float):
            current["parameterGoal"] = {"name": args["parameterName"], "value": args["value"]}
    if current["status"] != "completed":
        return []
    target = current.get("target") or {}
    verified = (current.get("operationId") and current["outcome"].get("status") == "done"
                and any(row.get("readbackVerified") is True and row.get("ok") is not False for row in views))
    read = tool == STATUS and current["outcome"].get("status") in {"ok", "truncated"}
    if not (verified or read):
        return []
    corrected = []
    for prior in actions:
        if (prior["kind"] != "write" or prior["status"] not in {"unknown", "pending", "failed"}
                or prior["actionId"] == current["actionId"]):
            continue
        outcome = prior["outcome"]
        if (outcome.get("status") in {"denied", "awaiting_approval", "needs_user_action"} or outcome.get("checkpointRecoveryRequired")
                or outcome.get("jobId") or prior.get("runtimeStatus") or isinstance(outcome.get("nextAction"), Mapping)
                or prior["status"] == "pending" and outcome.get("persistenceState") != "unknown"):
            continue
        if verified and prior["tool"] == tool and prior.get("operationId") == current["operationId"]:
            corrected.append(prior["actionId"])
        elif (read and prior["tool"] == SET_PARAMETER and prior.get("parameterGoal")
              and target.get("avatarPath") and target.get("projectPath") and prior.get("target") == target
              and _parameter_readback(prior["parameterGoal"], target["avatarPath"], views)):
            corrected.append(prior["actionId"])
    return corrected


_RESTORED = {"operationState": "restored", "restored": True, "cleanupVerified": True,
             "cleanupRequired": False, "checkpointRecoveryRequired": False}


def restored_failure(outcome, payload):
    """Only the failed handler itself can prove restoration, never arbitrary nested data."""
    if outcome.get("status") not in ("partial", "rolled_back") or not isinstance(payload, Mapping):
        return None
    # Some domain failures also carry the adapter's raw result under "result".
    result = payload if "restored" in payload else payload.get("result")
    if (not isinstance(result, Mapping) or result.get("mutationStarted") is not True
            or result.get("restored") is not True or result.get("checkpointRecoveryRequired") is not False):
        return None
    if outcome["status"] == "rolled_back":
        if (result.get("commitState") != "rolled_back" or result.get("committed") is not False
                or not (result.get("cleanupVerified") is True or result.get("commitStateKnown") is True)):
            return None
    elif (result.get("operationState") != "restored" or result.get("cleanupVerified") is not True
          or result.get("cleanupRequired") is not False):
        return None
    execution = outcome.get("executionId")
    for row in (outcome, payload, result, payload.get("outcome"), payload.get("writeFailure"), payload.get("errorDetails")):
        if not isinstance(row, Mapping):
            continue
        if (any(row.get(key) for key in ("ok", "success", "committed", "saved", "requestMayHaveCommitted",
                                         "temporaryCleanupRequired", "recovery", "jobId", "rollbackFailed"))
                or row.get("status") not in (None, "failed", outcome["status"], "error")
                or row.get("commitState") not in (None, "rolled_back")
                or row.get("mutationStarted") is False or row.get("commitStateKnown") is False
                or (execution and row.get("executionId", execution) != execution)
                or any(key in row and row[key] != value for key, value in _RESTORED.items())):
            return None
    facts = {k: result[k] for k in (*_RESTORED, "commitState", "commitStateKnown") if k in result}
    return {**outcome, **facts, "status": "failed", "committed": False,
            "what": "The write failed and the handler verified restoration."}


def restore_write_action(action, session_id, runs):
    """Earlier task snapshots dropped the cleanup facts. Rejoin only the original execution."""
    outcome = action.get("outcome") or {}
    if not isinstance(outcome, Mapping) or outcome.get("status") != action["status"]:
        return action
    if action.get("writeTransaction") or action.get("runtimeStatus") or action.get("completionReadActionId"):
        return action
    if settled := restored_failure(outcome, outcome):
        return {**action, "status": "failed", "outcome": settled}
    execution = outcome.get("executionId")
    target = action.get("target")
    project = target.get("projectPath") if isinstance(target, Mapping) else None
    if (not session_id or not isinstance(execution, str) or not execution or not isinstance(project, str)
            or not project or not action.get("actionId") or not action.get("tool")):
        return action
    settled = None
    for event in runs.read_events(session_id=session_id, contains=execution, limit=0):
        if (event.get("event") != "runtime_turn_completed" or event.get("sessionId") != session_id
                or not isinstance(event.get("projectRoot"), str)
                or normcase(normpath(event["projectRoot"])) != normcase(normpath(project))):
            continue
        for step in event.get("steps") or ():
            if (not isinstance(step, Mapping) or step.get("kind") != "write"
                    or step.get("actionId") != action["actionId"] or step.get("tool") != action["tool"]
                    or not isinstance(step.get("outcome"), Mapping) or step["outcome"].get("executionId") != execution):
                continue
            if step.get("target") and step["target"] != target:
                return action
            settled = restored_failure(outcome, step)
            if not settled:
                return action
    return {**action, "status": "failed", "outcome": settled} if settled else action
