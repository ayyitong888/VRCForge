"""Only a delivered finding can substantiate a background inquiry."""
import json

import pytest

from agent_task_loop import AgentTaskLoop
from agent_tool_result_contract import normalize_agent_tool_result
from backend.agent import child_results
from tests.test_native_runtime_gateway import call, run, setup_gateway


def record(loop, tool, receipt, **params):
    return loop.record_action(
        kind="skill", tool=tool, arguments=params, raw_result=receipt,
        outcome=normalize_agent_tool_result(receipt, fallback_summary="Observation", write=False),
    )


def complete(loop, *ids):
    return loop.gate_terminal({
        "nextStep": "done", "reply": "Investigation finished.",
        "completionClaim": {"satisfied": True, "evidenceActionIds": list(ids)},
    })


@pytest.mark.parametrize("tool", ["vrcforge_delegate_subagent", "vrcforge_resume_subagent"])
def test_dispatch_is_not_a_result_and_does_not_hold_independent_work(tool):
    loop = AgentTaskLoop("Check the sources")
    launch = record(loop, tool, {"ok": True, "taskId": "child", "status": "running", "background": True})
    assert not loop.has_running_actions()
    assert not loop.completed_action_ids()
    assert loop.snapshot()["status"] == "planning"
    assert complete(loop, launch["actionId"])["nextStep"] != "done"
    assert complete(loop)["nextStep"] != "done"
    assert loop.gate_terminal({"nextStep": "done", "reply": "Finished"})["task"]["status"] != "completed"
    local = record(loop, "vrcforge_read_text_file", {"ok": True, "text": "Independent fact"})
    assert complete(loop, local["actionId"], launch["actionId"])["nextStep"] != "done"
    local_report = complete(loop, local["actionId"])
    assert local_report["nextStep"] == "done" and local_report["task"]["status"] == "reported"
    assert local_report["task"]["evidenceActionIds"] == [local["actionId"]]


def test_required_inquiry_needs_its_own_report_even_after_other_success():
    loop = AgentTaskLoop("Check both sources")
    launch = record(loop, "vrcforge_delegate_subagent",
                    {"ok": True, "taskId": "one", "background": True, "status": "queued"})
    loop.require_action(kind="skill", tool=launch["tool"], action_id=launch["actionId"])
    report = {"ok": True, "status": "completed", "summary": "Verified source"}
    other = record(loop, "vrcforge_read_subagent", {**report, "taskId": "two"}, taskId="two")
    assert complete(loop, other["actionId"])["task"]["status"] != "completed"
    pending = loop.pending_child_reads()
    assert pending == {"one"}
    check = record(loop, "vrcforge_read_subagent", {**report, "taskId": "one"}, taskId="one")
    child_results.track(pending, check)
    assert not pending and not loop.pending_child_reads()
    assert complete(loop, check["actionId"])["task"]["status"] == "completed"
    assert complete(loop, launch["actionId"])["nextStep"] != "done"
    assert launch["actionId"] not in loop.completed_action_ids()


@pytest.mark.parametrize("change", [
    {"status": "queued"}, {"status": "running"}, {"status": "paused"},
    {"status": "cancelled"}, {"status": "failed"}, {"ok": False}, {"summary": ""},
    {"taskId": "other"}, {"plannerEvidence": {"evidenceCoverage": {"sourceIncomplete": True}}},
])
def test_read_success_is_not_investigation_success(change):
    loop = AgentTaskLoop("Inspect")
    receipt = {"ok": True, "taskId": "child", "status": "completed", "summary": "Observed", **change}
    check = record(loop, "vrcforge_read_subagent", receipt, taskId="child")
    assert not loop.completed_action_ids()
    assert complete(loop, check["actionId"])["task"]["status"] != "completed"


def test_native_rejects_dispatch_claim_then_accepts_scoped_result(tmp_path):
    receipt = {"ok": True, "status": "running", "taskId": "child", "background": True}

    def cite(call_id, previous, text):
        def reply(request):
            row = next(m for m in request["messages"] if m.get("tool_call_id") == previous)
            action_id = json.loads(row["content"])["observations"][0]["actionId"]
            return call(call_id, "vrcforge_runtime_action", {
                "action": "reply", "reply": text,
                "completion_claim": {"satisfied": True, "evidence_action_ids": [action_id]},
            })
        return reply

    gateway, model, _ = setup_gateway(tmp_path, [
        call("launch", "vrcforge_delegate_subagent", {"task": "Check references"}),
        cite("premature", "launch", "Unverified conclusion"),
        call("read", "vrcforge_read_subagent", {"taskId": "child"}),
        cite("final", "read", "Three references"),
    ])
    gateway.register_tool("vrcforge_delegate_subagent", "Delegate.", "plan/preview",
                          lambda _: receipt, effect="session")
    gateway.register_tool("vrcforge_read_subagent", "Read.", "read/debug", lambda _: {
        "ok": True, "taskId": "child", "status": "completed", "summary": "Three references",
    }, write=False)
    result = run(gateway, tmp_path, message="Check references")
    assert [row["tool"] for row in result["steps"]] == [
        "vrcforge_delegate_subagent", "vrcforge_read_subagent",
    ]
    assert result["plan"]["reply"] == "Three references"
    assert result["plan"]["task"]["status"] == "reported"
    assert "child_result_missing" in json.dumps(model.requests[2]["messages"])
    dispatch, check = result["plan"]["task"]["actions"]
    assert dispatch["completionReadActionId"] == check["actionId"]
    assert result["task"]["evidenceActionIds"] == [check["actionId"]]


@pytest.mark.parametrize("task_status", ["reported", "unconfirmed"])
def test_submitted_report_does_not_promote_the_child_or_require_a_new_claim(task_status):
    loop = AgentTaskLoop("Check the source")
    check = record(loop, "vrcforge_read_subagent", {
        "ok": True, "taskId": "child", "status": "completed", "summary": "Here is the report.",
        "plannerEvidence": {"evidenceCoverage": {"taskStatus": task_status}},
    }, taskId="child")
    assert check["childReceipt"]["status"] == task_status
    assert not loop.completed_action_ids()
    assert loop.gate_terminal({"nextStep": "done", "reply": "The child reported back."})["nextStep"] == "done"
    assert complete(loop, check["actionId"])["task"]["status"] != "completed"
