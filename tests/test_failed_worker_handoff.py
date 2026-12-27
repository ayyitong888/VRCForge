from functools import partial

from backend.application.worker_handoff import failure_handoff
from sub_agent_roles import SubAgentRole
from sub_agent_tasks import SubAgentTaskRegistry


def test_worker_exception_preserves_correlated_receipts(tmp_path):
    def fail(*_):
        raise TimeoutError("worker deadline")

    def history(*, session_id, client_turn_id, limit, predicate):
        assert session_id == "sub-session-" + client_turn_id
        assert limit == 0
        rows = [
            ("tool_result", dict(tool="inspect", effect="read", status="ok", summary="old read")),
            ("tool_result", dict(tool="observe", effect="write", status="pending", jobId="j1", jobStatus="pending")),
            ("tool_result", dict(tool="poll", effect="read", status="ok", jobId="j1", jobStatus="completed", summary="current read")),
            ("tool_result", dict(tool="start", effect="write", status="pending", jobId="j2", jobStatus="running")),
            ("tool_call", dict(tool="apply", effect="write", toolCallId="c1")),
        ]
        events = [{"event": "runtime_turn_timeline_event", "timelineEvent": {"kind": kind, "payload": payload}}
                  for kind, payload in rows]
        return list(filter(predicate, events))

    role = SubAgentRole("worker", "Worker", "Inspect", handler="llm_worker")
    registry = SubAgentTaskRegistry(tmp_path, [role], {role.id: fail}, failure_handoff=partial(failure_handoff, history, lambda *_: [{"title": "GM"}]))
    task = registry.create_task(role=role.id, task="Inspect", parent_session_id="parent")["task"]
    registry._threads[task["id"]].join(3)
    failed = registry.get_task(task["id"])["task"]
    assert failed["errorCode"] == "sub_agent_task_timeout"
    summary = failed["summary"]
    assert "current read" in summary and "old read" not in summary
    assert "j2" in summary and "j1" not in summary
    assert "GM" in summary
    assert "apply" in summary and "未确认" in summary


def test_failed_continuation_preserves_worker_report_and_pending_receipts(tmp_path):
    def wait(*_):
        return {"status": "waiting_for_continuation", "summaryText": "waiting"}

    role = SubAgentRole("worker", "Worker", "Inspect", handler="llm_worker")
    registry = SubAgentTaskRegistry(tmp_path, [role], {role.id: wait},
                                    failure_handoff=lambda *_: "read " + "x" * 520 + " pending job")
    task = registry.create_task(role=role.id, task="Inspect", parent_session_id="parent")["task"]
    registry._threads[task["id"]].join(3)
    registry.settle_worker_turn(task["id"], {
        "sessionId": "sub-session-" + task["id"],
        "plan": {"nextStep": "failed", "hardError": {"message": "unavailable", "code": "timeout"}},
    })
    failed = registry.get_task(task["id"])["task"]
    assert failed["status"] == "failed"
    assert "pending job" in failed["summary"] and "unavailable" in failed["summary"]
