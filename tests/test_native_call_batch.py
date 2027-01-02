"""A provider owns one call. Every child must pass the normal execution gates."""
import json
import threading

import pytest

from tests.test_native_runtime_gateway import finish, run, setup_gateway


def batch(*steps, call_id="group", **options):
    return {"role": "assistant", "content": None, "tool_calls": [{
        "id": call_id, "type": "function", "function": {
            "name": "call_batch", "arguments": json.dumps({"steps": list(steps), **options}),
        },
    }]}


def read(path, step_id=None, tool="vrcforge_read_text_file"):
    return {"tool": tool, "arguments": {"path": path}, **({"id": step_id} if step_id else {})}


def batch_result(model, call_id="group"):
    messages = model.requests[-1]["messages"]
    tools = [item for item in messages if item["role"] == "tool" and item["tool_call_id"] == call_id]
    assert len(tools) == 1
    return json.loads(tools[0]["content"])


def test_one_real_receipt_with_heterogeneous_reads_and_live_result_pointer(tmp_path):
    gateway, model, seen = setup_gateway(tmp_path, [
        batch(read("find", "found"), read({"$from": "found", "pointer": "/a~1b/0/~0name"}, "inspect", "inspect_record")),
        finish,
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda p: {"a/b": [{"~name": "live-value"}]}
    gateway.register_tool("inspect_record", "Inspect a record.", "read/debug",
                          lambda p: seen.append(p["path"]) or {"answer": "checked"}, write=False)
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert seen == ["live-value"]
    assert len(model.requests) == 2
    result = batch_result(model)
    assert [row["stepId"] for row in result["observations"]] == ["found", "inspect"]
    assert "checked" in json.dumps(result)
    assert [item["tool_call_id"] for item in model.requests[1]["messages"] if item["role"] == "tool"] == ["group"]


@pytest.mark.parametrize("bad,code", [
    (read("bad", "a"), "duplicate_step"),
    (read({"$from": "later", "pointer": "/value"}), "invalid_dependency"),
    (read("bad", tool="call_batch"), "nested_batch"),
    (read("bad", tool="missing_read"), "tool_not_visible"),
    ({"tool": "vrcforge_read_text_file", "arguments": {"path": 17}}, "wrong_type"),
])
def test_preflight_rejects_bad_step_without_dispatch_and_names_the_field(tmp_path, bad, code):
    gateway, model, dispatched = setup_gateway(tmp_path, [batch(read("ok", "a"), bad), finish])
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert not dispatched
    content = json.dumps(batch_result(model))
    assert "steps[1]" in content and code in content
    if code == "wrong_type":
        assert "steps[1].arguments.path" in content


@pytest.mark.parametrize("result,pointer", [
    ({"items": []}, "/items/0"),
    ({"items": ["A"], "truncated": True}, "/items/0"),
    ({"token": "private-value"}, "/token"),
])
def test_reference_failure_skips_the_consumer_and_never_forwards_hidden_values(tmp_path, result, pointer):
    gateway, model, seen = setup_gateway(tmp_path, [
        batch(read("start", "a"), read({"$from": "a", "pointer": pointer}, "b"),
              read({"$from": "b", "pointer": "/output"}, "c"), read("independent", "d")), finish,
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda p: seen.append(p["path"]) or result
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert seen == ["start", "independent"]
    receipt = batch_result(model)
    assert "steps[1].arguments.path" in json.dumps(receipt)
    assert receipt["batch"]["notExecuted"] == ["b", "c"]
    assert "private-value" not in json.dumps(receipt)
    assert [row["stepId"] for row in receipt["observations"]] == ["a", "d"]
    if result.get("truncated"):
        assert receipt["batch"]["blockedInputs"] == ["steps[1].arguments.path", "steps[2].arguments.path"]
        assert receipt["batch"]["sourceReceipt"] == {"executionId": "group", "stepId": "a"}


def test_short_first_page_does_not_discard_independent_reads_or_finish_todo(tmp_path):
    from tests.test_native_operation_projection import DELTA, create_todo
    gateway, model, seen = setup_gateway(tmp_path, [
        batch(read("directory"), read("objects"), read("packages"), progressDelta=DELTA), finish])
    todo = create_todo(gateway, tmp_path)

    def inspect(args):
        seen.append(args["path"])
        return {"ok": True, "items": ["first"], "truncated": args["path"] == "directory"}

    gateway._tools["vrcforge_read_text_file"].handler = inspect
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert seen == ["directory", "objects", "packages"]
    assert todo() == "pending"
    receipt = batch_result(model)
    assert receipt["batch"]["notExecuted"] == []
    assert receipt["batch"]["incompleteStepIds"] == ["1"]
    assert [r["stepId"] for r in receipt["observations"]] == ["1", "2", "3"]


def test_independent_batch_reads_overlap_and_return_in_input_order(tmp_path):
    gateway, model, seen = setup_gateway(tmp_path, [
        batch(read("a", "a", "local_probe"), read("b", "b", "local_probe")), finish])
    barrier = threading.Barrier(2)

    def handler(params):
        barrier.wait(3)
        seen.append(params["path"])
        return {"text": params["path"]}

    gateway.register_tool("local_probe", "Read a local item.", "read/debug", handler, effect="read")
    turn = run(gateway, tmp_path, maxAgenticTurns=2)
    assert sorted(seen) == ["a", "b"]
    assert [row["stepId"] for row in batch_result(model)["observations"]] == ["a", "b"]
    calls = [event["payload"] for event in turn["timeline"] if event["kind"] in ("tool_call", "tool_result")]
    parent, = [call for call in calls if call["tool"] == "call_batch"]
    assert [call.get("batchActionId") for call in calls if call["tool"] == "local_probe"] == [parent["actionId"]] * 4


@pytest.mark.parametrize("fail", [True, False])
def test_progress_waits_for_all_required_results(tmp_path, fail):
    from tests.test_native_operation_projection import DELTA, create_todo

    gateway, model, seen = setup_gateway(tmp_path, [batch(read("a"), read("b"), progressDelta=DELTA), finish])
    status = create_todo(gateway, tmp_path)

    def inspect(args):
        assert "progressDelta" not in args
        seen.append(status())
        if fail and len(seen) == 2:
            raise LookupError("no data")
        return {"ok": True, "text": "live"}

    gateway._tools["vrcforge_read_text_file"].handler = inspect
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert seen == ["pending", "pending"]
    assert status() == ("pending" if fail else "completed")
    assert [r["stepId"] for r in batch_result(model)["observations"]] == ["1", "2"]


@pytest.mark.parametrize("state", ["pending", "completed"])
def test_batch_delta_checks_earlier_job_even_if_last_read_succeeds(tmp_path, state):
    from tests.test_native_operation_projection import DELTA, create_todo
    from tests.test_runtime_observation_task_lifecycle import receipt

    gateway, model, _ = setup_gateway(tmp_path, [
        batch(read("job"), read("other"), progressDelta=DELTA), finish])
    status = create_todo(gateway, tmp_path)
    gateway._tools["vrcforge_read_text_file"].handler = (
        lambda args: receipt(state) if args["path"] == "job" else {"ok": True, "text": "other"})
    response = run(gateway, tmp_path, maxAgenticTurns=2)
    first, last = response["steps"]
    assert first["result"]["status"] == state and last["result"]["text"] == "other"
    assert status() == state
    rows = batch_result(model)["observations"]
    assert [row["stepId"] for row in rows] == ["1", "2"]
    if state == "pending":
        assert rows[0]["progressDelta"] == {"applied": False, "reason": "unconfirmed"}
        assert "progressDelta" not in rows[1]


def test_in_flight_reads_retained_on_failure_and_dependent_not_run(tmp_path):
    gateway, model, seen = setup_gateway(tmp_path, [batch(
        read("a", "a", "local_probe"), read("b", "b", "local_probe"), read({"$from": "a", "pointer": "/data"}, "c")),
        finish])

    def inspect(args):
        seen.append(args["path"])
        if args["path"] == "a":
            raise ValueError("missing")
        return {"text": "finished alongside a"}

    gateway.register_tool("local_probe", "Read a local item.", "read/debug", inspect, effect="read")
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert sorted(seen) == ["a", "b"]
    receipt = batch_result(model)
    assert receipt["batch"]["notExecuted"] == ["c"]
    assert [row["stepId"] for row in receipt["observations"]] == ["a", "b"]
    assert "finished alongside a" in json.dumps(receipt)


def test_page_position_is_read_only_and_keeps_continuation_arguments_private():
    from backend.agent.batch_arguments import BatchError, _field

    page = {"hasMore": True, "nextOffset": 40, "nextRequest": {"arguments": {"offset": 40}}}
    assert _field(page, "/nextOffset", "offset", for_write=False) == 40
    with pytest.raises(BatchError, match="incomplete_source"):
        _field(page, "/nextOffset", "target", for_write=True)
    with pytest.raises(BatchError, match="field_unavailable"):
        _field(page, "/nextRequest/arguments/offset", "offset", for_write=False)


def test_dereferenced_data_cannot_create_a_new_transaction_reference():
    from backend.agent.batch_arguments import BatchError, _field

    source = {"selected": {"color": {"$from": "unrelated", "pointer": "/object"}}}
    with pytest.raises(BatchError, match="field_unavailable"):
        _field(source, "/selected", "steps[2].arguments.colors", for_write=True)


@pytest.mark.parametrize("pending", [False, True])
def test_rejected_resume_keeps_prior_group_state_and_lists_remaining_steps(pending):
    from backend.agent.call_batch import CallBatch

    resume = {
        "callId": "group", "nextIndex": 2, "progressDelta": None,
        "steps": [{"id": "read"}, {"id": "write"}, {"id": "verify"}, {"id": "save"}],
        "currentGroupStepIds": ["write"], "committedStepIds": ["prior-write"], "incompleteStepIds": ["read"],
        "receipt": {"observations": [{"stepId": "read"}, {"stepIds": ["write"]}]},
    }
    receipt = resume.pop("receipt")
    if pending:
        receipt["batch"] = {"pendingStepIds": ["write"]}
    batch = CallBatch.failed_resume({"plan": resume, "receipt": receipt})
    observations = [{"status": "not_executed", "argumentValidation": {"code": "scope_changed"}}]
    assert not batch.advance(observations, None)
    projected = batch.project(observations)
    assert projected["committedStepIds"] == (["prior-write"] if pending else ["prior-write", "write"])
    assert projected.get("pendingStepIds", []) == (["write"] if pending else [])
    assert projected["incompleteStepIds"] == ["read"]
    assert projected["notExecuted"] == ["verify", "save"]
    assert projected["failedStepIds"] == ["verify"]


@pytest.mark.parametrize("status, coverage", [
    ("failed", {}), ("running", {}), ("completed", {"sourceIncomplete": True}),
    ("completed", {"taskStatus": "report_only"}),
])
def test_inconclusive_child_summary_is_visible_but_cannot_supply_a_target(tmp_path, status, coverage):
    from backend.agent.batch_arguments import BatchError, _field
    from backend.agent.child_results import query_receipt
    receipt = query_receipt({"taskId": "child", "ok": True, "status": status, "summary": "candidate.txt",
                             "plannerEvidence": {"evidenceCoverage": coverage}})
    gateway, model, invoked = setup_gateway(tmp_path, [batch(
        read("source", "child", "report_lookup"), read({"$from": "child", "pointer": "/task/summary"}, "use"),
        read({"$from": "child", "pointer": "/task/status"}, "state"), read("independent", "other")), finish])
    gateway.register_tool("report_lookup", "Inspect a report.", "read/debug", lambda _: receipt, write=False)
    run(gateway, tmp_path, maxAgenticTurns=2)
    assert [params["path"] for params in invoked] == [status, "independent"]
    assert batch_result(model)["batch"]["notExecuted"] == ["use"]
    assert receipt["task"]["summary"] == "candidate.txt"
    assert _field(receipt, "/taskId", "child", for_write=False) == "child"
    for pointer in ("/summary", "/task/summary", "/task"):
        with pytest.raises(BatchError):
            _field(receipt, pointer, "child", for_write=True)
    receipt["task"].update(hasMore=True, nextOffset=4, nextRequest={"arguments": {"offset": 4}})
    assert _field(receipt, "/task/hasMore", "child", for_write=False) is True
    assert _field(receipt, "/task/nextOffset", "child", for_write=False) == 4
    with pytest.raises(BatchError):
        _field(receipt, "/task/nextOffset", "child", for_write=True)


@pytest.mark.parametrize("verified", [False, True])
def test_paging_a_child_report_preserves_the_original_evidence(tmp_path, verified):
    from backend.agent.child_results import query_receipt
    from tests.test_native_runtime_gateway import call

    gateway, model, invoked = setup_gateway(tmp_path, [])
    report = query_receipt({"ok": True, "taskId": "child", "status": "completed", "summary": "candidate.txt",
                            "details": "long report " * 2000,
                            "plannerEvidence": {"evidenceCoverage": {"sourceIncomplete": not verified}}})
    gateway.register_tool("vrcforge_read_subagent", "Read report.", "read/debug", lambda _: report, write=False)
    def inspect(request):
        lookup = next(m for m in request["messages"] if m.get("tool_call_id") == "lookup")
        ref = json.loads(lookup["content"])["observations"][0]["handoffReceipt"]["resultRef"]
        return batch({"id": "page", "tool": "vrcforge_read_tool_result", "arguments": {
            "resultRef": ref, "jsonPointer": "/summary" if verified else "/task/summary"}},
            read({"$from": "page", "pointer": "/items/0/value"}, "use"), read("independent", "other"))
    model.replies = iter([call("lookup", "vrcforge_read_subagent", {"taskId": "child"}), inspect, finish])
    result = run(gateway, tmp_path, maxAgenticTurns=3)
    page = result["steps"][1]["result"]
    assert page["items"][0]["value"] == "candidate.txt"
    assert [row["path"] for row in invoked] == (["candidate.txt"] if verified else []) + ["independent"]
    assert batch_result(model)["batch"]["notExecuted"] == ([] if verified else ["use"])
