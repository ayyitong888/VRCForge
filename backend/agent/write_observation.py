"""Record independently authorized status reads in their originating turn."""
from functools import partial

from backend.agent.compaction import retain_handoff_job_receipt
from backend.agent.todo_gate_hooks import retain_evidence_step
from backend.common.values import ensure_dict, utc_now_iso
from backend.diagnostics.dispatch_timing import tool_interval
from backend.desktop.shell import runtime_shell_owner


def collect_write_results(handler, initial, action_id, *, resolve, wait, timeout, skills, agent_name,
                          progress, task_loop, steps, loop_state, pages, planner, native_binding, record_timeout, observe, origin=None):
    """A wait is never a dispatch or retry of the writer."""
    if not handler or not handler.await_observation or not initial:
        return 0

    if initial.get("jobId") and initial.get("status") in {"pending", "running", "queued"}:
        progress.state.turn_signals(session_id=progress.session_id, turn_id=progress.turn_id,
                                    client_turn_id=progress.client_turn_id).observe_core_job(origin)

    @tool_interval("readback")
    def read(request):
        route = resolve(request, status_only=True)
        if not route or route[2]:
            return {"status": "blocked", "outcome": {"status": "not_executed", "summary": "Job reader unavailable."},
                    "result": {"ok": False, "error": "Original status reader is outside the current scope."}}
        tool, arguments, _ = route
        progress.running_tool(tool)
        owner = runtime_shell_owner(progress.turn_id, progress.client_turn_id, progress.session_id)
        return skills.execute(tool, arguments, agent_name, owner_id=owner)

    count = 0
    for route, payload, status in observe(handler, initial, read, wait, timeout=timeout):
        tool, args = route["tool"], route["arguments"]
        result = {**ensure_dict(payload.get("result")), "waitStatus": status}
        action = task_loop.record_action(kind="skill", tool=tool, arguments=args, raw_result=payload,
                                         outcome=ensure_dict(payload.get("outcome")))
        row = {"tool": tool, "kind": "skill", "status": payload.get("status"), "result": result,
               "outcome": action["outcome"], "actionId": action["actionId"], "waitForActionId": action_id,
               "waitStatus": status}
        if status == "pending":
            record_timeout(tool, args)
        loop_state.append(row)
        step = {**row, "index": len(steps)}
        retain_handoff_job_receipt(step, row, args, progress.session_id, None, partial(resolve, status_only=True))
        retain_evidence_step(step, args, utc_now_iso())
        steps.append(step)
        pages.retain_result(step, loop_state)
        pages.retain_projection(step, row, planner, task_loop, None, action["outcome"],
                                activation_text=None, native_binding=native_binding, retained_read=False)
        progress.append_event("tool_result", label=tool, tool=tool, action_id=action["actionId"],
                              status=action["outcome"]["status"], summary=action["outcome"].get("summary") or "",
                              capture_result=result)
        count += 1
    return count


def stop_owned_job(runs, event, stop):
    """Use the exact writer recorded before Stop, even if cleanup runs after turn teardown."""
    session = event["sessionId"]
    writer = event.get("writeTurnId") or event["turnId"]
    client = event.get("writeClientTurnId") or event["clientTurnId"]
    starts = runs.read_events(
        session_id=session, client_turn_id=client, limit=1, contains="runtime_turn_started",
        predicate=lambda row: row.get("event") == "runtime_turn_started" and row.get("turnId") == writer,
    )
    if not starts or not starts[0].get("projectRoot"):
        return {}
    return stop(starts[0]["projectRoot"], session_id=session, turn_id=writer, client_turn_id=client)
