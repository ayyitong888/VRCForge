"""Revalidate a successful approved group before resuming its native batch."""
import json
from collections.abc import Mapping
from copy import deepcopy

from backend.common.values import ensure_dict
from backend.context.selection import native_call_name


def continue_approved_batch(state, session_id, binding, context, active_id, active_call, loop_state, content):
    """Resume with authoritative outputs. A projected observation is display-only."""
    plan = context.get("_batchResume")
    if (plan and plan["callId"] == active_id
            and native_call_name(active_call["function"]) == "call_batch"
            and plan["currentGroupStepIds"] == [row["id"] for row in context["_batchWrites"]]):
        receipt = json.loads(content)
        batch = ensure_dict(receipt.get("batch"))
        if not batch.get("stopped") and (batch.get("committedStepIds") or batch.get("pendingStepIds")):
            action_id = context["requestedActionId"]
            result = next((row["result"] for row in loop_state
                           if row.get("actionId") == action_id and isinstance(row.get("result"), dict)), {})
            return {"plan": plan, "result": result, "receipt": receipt}
    state.settle_native_call(session_id, binding=binding, call_id=active_id, content=content)
    return None


def cancel_approved_batch_resume(turn, reason):
    """Settle the held provider call with committed evidence and all remaining IDs skipped."""
    resume = turn._batch_resume
    call = turn._batch_resume_call
    if not isinstance(resume, Mapping) or not isinstance(call, Mapping):
        return False
    plan = ensure_dict(resume.get("plan"))
    steps = plan.get("steps") if isinstance(plan.get("steps"), list) else []
    next_index = plan.get("nextIndex")
    if type(next_index) is not int or not 0 <= next_index <= len(steps):
        return False
    receipt = deepcopy(ensure_dict(resume.get("receipt")))
    batch = ensure_dict(receipt.get("batch"))
    batch["count"] = len(steps)
    batch["notExecuted"] = [str(row.get("id") or "") for row in steps[next_index:] if isinstance(row, Mapping)]
    committed = list(plan.get("committedStepIds") or [])
    pending = batch.get("pendingStepIds", ())
    committed.extend(step_id for step_id in plan.get("currentGroupStepIds", [])
                     if step_id not in committed and step_id not in pending)
    if committed:
        batch["committedStepIds"] = committed
    batch.update(stopped=str(reason), failureKind="interrupted")
    receipt["batch"] = batch
    turn._state.settle_native_call(
        turn._session_id, binding=turn._binding, call_id=str(call.get("id") or ""),
        content=json.dumps(receipt, ensure_ascii=False),
    )
    turn._batch_resume = None
    turn._batch_resume_call = None
    return True
