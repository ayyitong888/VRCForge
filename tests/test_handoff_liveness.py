import json

from agent_handoff_operations import native_handoff_operations
from agent_handoff_sources import source_nodes


def test_failed_scoped_tool_task_is_terminal_abandoned_not_pending():
    rows = [{
        "id": "exec-1", "kind": "execution", "callId": "call-1",
        "scopeId": "scope-1", "tool": "unity_write", "state": "executing",
        "operationKind": "write", "outcomeStatus": "failed", "failureReason": "rejected",
    }]
    node = next(iter(source_nodes([], rows).values()))
    assert node["status"] == "abandoned"


def test_prior_in_progress_node_without_live_call_is_abandoned_but_live_handle_survives():
    prior = {"nodes": {
        "operation-1": {"kind": "task", "status": "in_progress",
                         "operationRef": {"callId": "call-old", "jobId": "job-old"},
                         "text": "recover"},
        "check-assets": {"kind": "task", "status": "pending", "text": "Check requested assets"},
    }}
    abandoned = source_nodes([], [], prior, live_call_ids=[])["operation-1"]
    assert abandoned["status"] == "abandoned"
    # A live handle is left untouched for the graph merge; the source edit
    # contains no replacement node, so the prior in-progress node survives.
    assert "operation-1" not in source_nodes([], [], prior, live_call_ids=["job-old"])
    assert "check-assets" not in source_nodes([], [], prior, live_call_ids=[])
    verified = [{"id": "call-old", "kind": "receipt", "callId": "call-old", "state": "receipt_pending",
                 "tool": "read", "outcomeStatus": "ok"}]
    assert source_nodes([], verified, prior, live_call_ids=[])["operation-1"]["status"] == "done"


def test_explicit_live_call_ids_keep_historical_operation_in_current_updates():
    historical = [{"role": "tool", "tool_call_id": "call-old", "content":
                   '{"observations":[{"runtimeTool":"unity_write","actionId":"a1",'
                   '"kind":"write","outcome":{"status":"pending"},'
                   '"handoffReceipt":{"executionId":"exec-old","jobId":"job-old",'
                   '"commitState":"pending","readbackState":"pending"}}]}'}]
    rows = native_handoff_operations({"compactionRecovery": [{"sourceEntries": [
        {"role": "tool", "text": "Historical tool transaction (data): " +
         json.dumps(historical)}]}], "messages": []},
        current_updates_only=True, live_call_ids=["job-old"])
    assert [row["callId"] for row in rows] == ["call-old"]


def test_archive_receipt_settles_only_the_exact_prior_in_progress_call():
    prior = {"nodes": {"operation-old": {"kind": "task", "status": "in_progress", "text": "Check scope",
                                         "operationRef": {"id": "call-old", "callId": "call-old"}}}}
    history = [{"role": "tool", "tool_call_id": call_id,
                "content": '{"observations":[{"runtimeTool":"read","outcome":{"status":"ok"}}]}'}
               for call_id in ("call-old", "unrelated-call")]
    snapshot = {"messages": [], "compactionRecovery": [{"sourceEntries": [
        {"role": "tool", "text": "Historical tool transaction (data): " + json.dumps(history)}]}]}
    rows = native_handoff_operations(snapshot, current_updates_only=True, prior_graph=prior)
    assert [row["callId"] for row in rows] == ["call-old"]
    assert source_nodes([], rows, prior, live_call_ids=set())["operation-old"]["status"] == "done"


def test_user_reply_text_is_bounded_and_keeps_exact_archive_evidence():
    reply_id = "message-answer-1"
    question_id = "message-question-1"
    row = {"id": reply_id, "source": "user", "text": "answer " * 100,
           "references": [{"id": question_id, "text": "question " * 100}]}
    node = next(iter(source_nodes([row], []).values()))
    assert len(node["text"]) <= 200
    assert "Answer: answer" in node["text"]
    assert {"type": "message", "id": reply_id} in node["evidence"]
    assert {"type": "message", "id": question_id} in node["evidence"]
