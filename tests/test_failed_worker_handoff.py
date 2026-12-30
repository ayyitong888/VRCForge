from functools import partial

import pytest

from backend.application.worker_handoff import failure_handoff
from backend.unity.transaction_contract import NAME
from sub_agent_roles import SubAgentRole
from sub_agent_tasks import SubAgentTaskRegistry
from tests.test_native_batch_approval import group, setup_group, transaction_service
from tests.test_native_call_batch import batch, read
from tests.test_native_multi_call_admission import _receipt
from tests.test_native_runtime_gateway import call, finish, run


@pytest.mark.parametrize("case", ["read", "grouped", "blocked", "unknown"])
def test_failed_worker_uses_dispatched_batch_receipts(group, monkeypatch, case):
    gateway, model = setup_group(group, monkeypatch, "auto")
    proposal = next(model.replies)
    if case == "read":
        proposal = batch(read("a"), read("b"))
    elif case == "blocked":
        config = gateway.external_config.ensure_config()
        config.auto_checkpoints_enabled = False
        gateway.external_config.save_config(config)
    elif case == "unknown":
        group["result"] = {"ok": False, "error": "disconnect"}
    lead = call("lead", "vrcforge_read_text_file", {"path": "other.txt"})
    model.replies = iter([_receipt(lead, proposal), finish])
    result = run(gateway, group["project"], message="Create both materials as proposed.", maxAgenticTurns=2)

    def history(**query):
        prior = dict(tool="actual_write", toolCallId="prior", effect="write", status="done", dispatchStarted=True)
        return [{"event": "runtime_turn_timeline_event", "timelineEvent": {"kind": "tool_result", "payload": prior}},
                *gateway.runtime_runs.read_events(**query)]

    summary = failure_handoff(history, lambda *_: [], "native-session", "native-turn", str(group["project"]))
    receipts = [event["payload"] for event in result["timeline"] if event["kind"] == "tool_result"]
    parent, = [row for row in receipts if row["toolCallId"] == "group"]
    if case == "read":
        assert [row["toolCallId"] for row in receipts if row["effect"] == "read"] == [
            "lead", "group/read/1", "group/read/2"]
        assert parent["effect"] == "session"
    else:
        assert parent["tool"] == NAME and parent["effect"] == "write"
        assert parent["status"] == {"blocked": "not_executed", "grouped": "done", "unknown": "unknown"}[case]
    assert len(group["apply"]) == int(case in {"grouped", "unknown"})
    expected = f"{NAME} [{parent['status']}]" if group["apply"] else "actual_write [done]"
    assert "最后写入回执 " + expected in summary
    assert ("写入结果未确认" in summary) == (case == "unknown")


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
            ("tool_call", dict(tool="denied", effect="write", toolCallId="tail")),
            ("tool_result", dict(tool="denied", effect="write", toolCallId="tail", status="denied", dispatchStarted=False)),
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
    assert "最后写入回执 start [pending]" in summary and "denied" not in summary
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
