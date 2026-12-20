"""Match a verified effect to an earlier uncertain write in this task."""
from collections.abc import Mapping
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
