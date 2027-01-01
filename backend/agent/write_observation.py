"""Record independently authorized status reads in their originating turn."""
from backend.agent.todo_gate_hooks import retain_evidence_step
from backend.common.values import ensure_dict, utc_now_iso
from backend.diagnostics.dispatch_timing import tool_interval
from backend.desktop.shell import runtime_shell_owner


def collect_write_results(handler, initial, action_id, *, resolve, wait, timeout, skills, agent_name,
                          progress, task_loop, steps, loop_state, pages, planner, native_binding, record_timeout, poll):
    """A wait is never a dispatch or retry of the writer."""
    if not handler or not handler.await_observation or not initial:
        return 0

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
    for route, payload, status in handler.await_observation(initial, read, wait, timeout=timeout, poll=poll):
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
