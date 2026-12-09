"""Bind TODO pointer reads to the native epoch and retain scoped receipt facts."""

from __future__ import annotations

import json
from datetime import datetime, timezone

from agent_progress_evidence import matched_checks
from backend.tasks.progress import cited_progress_refs, progress_investigation_uses
from backend.tasks.todo_gates import ACTIVE_STATUSES, is_evidence_observation, pointer_stale


_CODE = "todo_pointer_read_required"
_RECEIPT_ARGUMENTS = (
    "avatarPath", "avatar_path", "rendererPath", "gameObjectPath", "game_object_path",
    "objectPath", "targetPath",
)


def todo_gate_observe(observe, native_turn):
    if any(item.get("pointerId") and item.get("status") in ACTIVE_STATUSES
           for item in (observe.get("activeTodo") or ())):
        return {**observe, "compactionEpoch": native_turn.compaction_epoch()}
    return observe


def progress_scope_steps(tool, params, task_loop, steps):
    if not tool.startswith("vrcforge_progress_"):
        return ()
    if cited_progress_refs(progress_investigation_uses(params)):
        return (*task_loop.historical_steps(), *steps)
    return tuple(steps)


def check_pre_write_pointer_gate(progress, native_turn, session_id, project_root, kind, definition):
    if not session_id or not (kind == "write" or definition and definition.write):
        return None
    active = progress.active_harness_pointer(session_id, project_root)
    if not active or not pointer_stale(active, native_turn.compaction_epoch()):
        return None
    call = active.get("pointerReadCall")
    if call:
        command = f"{call['tool']}({json.dumps(call['arguments'], ensure_ascii=False, separators=(',', ':'))})"
        summary = f"Read the TODO pointer before writing: {command}"
    else:
        summary = f"TODO pointer {active['pointerId']} has no read call. Update its harness binding."
    result = {"code": _CODE, "summary": summary, "progressId": active["progressId"],
              "pointerId": active["pointerId"], "pointerReadCall": call,
              "mutationStarted": False, "toolRoutingStarted": False}
    outcome = {"status": "not_executed", "summary": summary, "reason": _CODE,
               "error": {"code": _CODE, "message": summary, "retryable": True},
               "toolRoutingStarted": False, "mutationStarted": False, "committed": False,
               "checkpointRecoveryRequired": False, "safeToRetry": True}
    return {"status": "not_executed", "result": result, "outcome": outcome}


def retain_evidence_step(step, arguments, observed_at):
    """Retain selectors excluded from the public step, without copying arguments wholesale."""
    if step["kind"] != "write" and not is_evidence_observation(step["tool"]):
        return
    step["harnessObservedAt"] = datetime.fromisoformat(observed_at).astimezone(timezone.utc).isoformat()
    selectors = {key: arguments[key] for key in _RECEIPT_ARGUMENTS if isinstance(arguments.get(key), str)}
    if selectors:
        step["harnessArguments"] = selectors


def after_tool_result(progress, native_turn, session_id, project_root, step, receipt, arguments, observed_at, todo_items,
                      *, requested_arguments):
    retain_evidence_step(step, arguments, observed_at)
    if not (session_id and receipt and receipt["kind"] in {"read", "skill"}
            and receipt["result"].get("ok") is not False
            and receipt["outcome"].get("status") in {"ok", "done"}):
        return

    def consumed(call):
        return requested_arguments.keys() == call["arguments"].keys() and bool(matched_checks(
            [{**call, "result": {}}], {}, [{**receipt, "arguments": requested_arguments}],
        ))

    if todo_items is not None and not any(
        item.get("status") in ACTIVE_STATUSES and (call := item.get("pointerReadCall")) and consumed(call)
        for item in todo_items
    ):
        return
    progress.note_harness_pointer_read(session_id, project_root, native_turn.compaction_epoch, consumed)
