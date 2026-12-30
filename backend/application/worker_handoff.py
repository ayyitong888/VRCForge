"""Summarize durable receipts when a delegated turn exits without a report."""
from agent_tool_result_contract import TERMINAL_JOB_STATUSES
from backend.common.values import ensure_dict, summarize_text


def failure_handoff(read_events, unfinished, session_id, task_id, project_path):
    rows = read_events(session_id=session_id, client_turn_id=task_id, limit=0,
                       predicate=lambda row: row.get("event") == "runtime_turn_timeline_event")
    writes, jobs = {}, {}
    last_read = last_write = ""
    for row in rows:
        event = ensure_dict(row.get("timelineEvent"))
        data = ensure_dict(event.get("payload"))
        call, tool = data.get("toolCallId"), data.get("tool")
        if event.get("kind") == "tool_call" and data.get("effect") == "write" and call:
            writes[call] = tool
        if event.get("kind") != "tool_result":
            continue
        status = data.get("status")
        detail = summarize_text(f"{tool} [{status}] {data.get('summary') or ''}", 240)
        if data.get("effect") == "read" and status in {"ok", "done", "completed", "truncated"}:
            if tool != "vrcforge_read_tool_result" or not last_read:
                last_read = detail
        # A supervised request can reach preflight without executing the write.
        skipped = data.get("dispatchStarted") is False or status == "not_executed"
        if data.get("effect") == "write" and not skipped:
            last_write = detail
        if skipped or status in {"ok", "done", "completed"}:
            writes.pop(call, None)
        if job := data.get("jobId"):
            state = str(data.get("jobStatus") or status or "unknown").casefold()
            if state in TERMINAL_JOB_STATUSES:
                jobs.pop(job, None)
            else:
                jobs[job] = state
            writes.pop(call, None)
    parts = ["子任务未完成。旧结论仅代表当时状态，未确认的写入不可直接重放。"]
    if last_read:
        parts.append("最后业务读回 " + last_read)
    if last_write:
        parts.append("最后写入回执 " + last_write)
    if writes:
        parts.append("写入结果未确认 " + summarize_text("、".join(f"{v} ({k})" for k, v in writes.items()), 450))
    if jobs:
        parts.append("未见终态的作业 " + summarize_text("、".join(f"{k} ({v})" for k, v in jobs.items()), 280))
    pending = unfinished(session_id, project_path)
    if pending:
        parts.append("未完成项 " + summarize_text("、".join(item.get("title") or item["progressId"] for item in pending), 280))
    return "\n".join(parts)
