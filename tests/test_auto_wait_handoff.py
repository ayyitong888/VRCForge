import json

import pytest

from agent_handoff_operations import native_handoff_operations


SESSION = "session-auto-wait"
PROJECT = r"C:\Fixture\Atlas"


def _call(call_id, tool, arguments):
    return {"role": "assistant", "tool_calls": [{
        "id": call_id,
        "type": "function",
        "function": {"name": "call_tool", "arguments": json.dumps({"tool": tool, "arguments": arguments})},
    }]}


def _receipt(call_id, observations, **fields):
    return {"role": "tool", "tool_call_id": call_id,
            "content": json.dumps({"observations": observations, **fields})}


def _write_observation(job_id="job-1", action_id="action-write"):
    return {
        "kind": "write", "actionId": action_id, "runtimeTool": "async_writer",
        "outcome": {"status": "pending", "persistenceState": "pending"},
        "handoffReceipt": {
            "executionId": "exec-" + job_id,
            "jobId": job_id,
            "persistenceState": "pending",
            "nextAction": {"tool": "poll_job", "arguments": {"projectPath": PROJECT, "jobId": job_id}},
            "jobStatusReceipt": {
                "sessionId": SESSION, "tool": "poll_job",
                "arguments": {"projectPath": PROJECT, "jobId": job_id}, "status": "unconfirmed",
            },
        },
    }


def _read_observation(job_id="job-1", *, action_id="action-read", wait_for="action-write",
                      wait_status="completed", status="completed", project=PROJECT, tool="poll_job"):
    return {
        "kind": "skill", "actionId": action_id, "runtimeTool": tool,
        "outcome": {"status": "truncated"},
        "waitForActionId": wait_for,
        "waitStatus": wait_status,
        "handoffReceipt": {
            "jobId": job_id,
            "resultStatus": status,
            "jobStatusReceipt": {
                "sessionId": SESSION, "tool": tool,
                "arguments": {"projectPath": project, "jobId": job_id},
                "status": status,
            },
        },
    }


def _legacy_read_observation(job_id="job-1", *, action_id="action-read", status="completed",
                             project=PROJECT, tool="poll_job", job_status=True):
    row = _read_observation(job_id, action_id=action_id, status=status, project=project, tool=tool)
    row.pop("waitForActionId")
    row.pop("waitStatus")
    if not job_status:
        row["handoffReceipt"].pop("jobStatusReceipt")
    return row


def _write_row(messages):
    rows = native_handoff_operations({"messages": messages}, session_id=SESSION)
    return next(row for row in rows if row.get("operationKind") == "write")


def test_auto_wait_completes_same_call_write_from_its_terminal_receipt():
    call_id = "call-shared"
    messages = [
        _call(call_id, "async_writer", {"projectPath": PROJECT}),
        _receipt(call_id, [_write_observation(), _read_observation()]),
    ]

    row = _write_row(messages)

    assert row["state"] == "done"
    assert row["jobStatusReceipt"]["status"] == "completed"


def test_auto_wait_waits_for_the_last_task_before_settling_its_write():
    call_id = "call-shared"
    messages = [
        _call(call_id, "async_writer", {"projectPath": PROJECT}),
        _receipt(call_id, [
            _write_observation(),
            _read_observation(wait_status="reading"),
            _read_observation("job-2", action_id="action-read-2", wait_status="completed"),
        ]),
    ]

    assert _write_row(messages)["state"] == "done"


@pytest.mark.parametrize("read", [
    _read_observation(wait_status="reading"),
    _read_observation(wait_status="pending"),
    _read_observation(wait_status="cancelled"),
    _read_observation(wait_status="pending", status="pending"),
    _read_observation(wait_status="cancelled", status="cancelled"),
    _read_observation(wait_for="different-action"),
    _read_observation("different-job"),
    _read_observation(project=r"C:\Fixture\Elsewhere"),
    _read_observation(tool="other_poller"),
])
def test_auto_wait_keeps_unfinished_cancelled_or_mismatched_write_pending(read):
    call_id = "call-shared"
    messages = [
        _call(call_id, "async_writer", {"projectPath": PROJECT}),
        _receipt(call_id, [_write_observation(), read]),
    ]

    assert _write_row(messages)["state"] == "readback_pending"


@pytest.mark.parametrize(("status", "tool", "expected"), [
    ("completed", "poll_job", "done"),
    ("failed", "poll_job", "failed"),
    ("unconfirmed", "poll_job", "readback_pending"),
    ("failed", "different_poller", "readback_pending"),
])
def test_legacy_separate_poll_without_wait_fields_still_settles_by_exact_job_route(status, tool, expected):
    writer = _write_observation()
    writer["handoffReceipt"].pop("jobStatusReceipt")
    messages = [
        _call("call-write", "async_writer", {"projectPath": PROJECT}),
        _receipt("call-write", [writer]),
        _call("call-poll", tool, {"projectPath": PROJECT, "jobId": "job-1"}),
        _receipt("call-poll", [_legacy_read_observation(status=status, tool=tool)]),
    ]

    row = _write_row(messages)

    assert row["state"] == expected
    if expected == "readback_pending":
        assert "settlementCallId" not in row and "nextAction" in row
    else:
        assert row["outcomeStatus"] == expected
        assert row["settlementCallId"] == "call-poll"
        assert "nextAction" not in row


@pytest.mark.parametrize("read", [_legacy_read_observation(job_status=False), _read_observation()])
def test_same_call_completion_retires_next_action_despite_later_stale_poll(read):
    call_id = "call-shared"
    messages = [
        _call(call_id, "async_writer", {"projectPath": PROJECT}),
        _receipt(call_id, [_write_observation(), read]),
        _call("call-stale-poll", "poll_job", {"projectPath": PROJECT, "jobId": "job-1"}),
        _receipt("call-stale-poll", [_legacy_read_observation(
            status="unavailable", action_id="action-stale",
        )]),
    ]

    row = _write_row(messages)

    assert row["state"] == "done"
    assert row["jobStatusReceipt"]["status"] == "completed"
    assert "nextAction" not in row
    assert row["settlementCallId"] == call_id


def test_legacy_batch_readback_with_step_ids_and_wait_action_needs_no_wait_status():
    call_id = "call-batch"
    batch = {"role": "assistant", "tool_calls": [{
        "id": call_id, "type": "function", "function": {"name": "call_batch", "arguments": json.dumps({
            "steps": [
                {"id": "write", "tool": "async_writer", "arguments": {"projectPath": PROJECT}},
                {"id": "other", "tool": "read_only", "arguments": {"projectPath": PROJECT}},
            ],
        })},
    }]}
    writer = _write_observation()
    writer["stepIds"] = ["write"]
    old_read = _read_observation()
    old_read.pop("waitStatus")
    old_read["handoffReceipt"].pop("jobStatusReceipt")
    messages = [batch, _receipt(call_id, [writer, old_read], batch={"count": 2, "notExecuted": []})]

    row = _write_row(messages)

    assert row["state"] == "done"
    assert "nextAction" not in row


def test_reused_call_id_cannot_settle_from_a_different_host_receipt():
    call_id = "call-reused"
    messages = [
        _call(call_id, "async_writer", {"projectPath": PROJECT}),
        _receipt(call_id, [_write_observation()]),
        _call(call_id, "poll_job", {"projectPath": PROJECT, "jobId": "job-1"}),
        _receipt(call_id, [_legacy_read_observation()]),
    ]

    assert _write_row(messages)["state"] == "readback_pending"

