"""Native batch receipts retain child ownership through narrative and memory projection."""
import json

import pytest

import context_compaction as compaction
from backend.context.receipt_lookup import batch_member


def _step(path, **fields):
    return {"tool": "vrcforge_read_text_file", "arguments": {"path": path}, **fields}


def _batch(steps, rows, skipped=(), **common):
    call = {"id": "group", "type": "function", "function": {
        "name": "call_batch", "arguments": json.dumps({"steps": steps, **common})}}
    body = {"batch": {"count": len(steps), "notExecuted": list(skipped)}, "observations": rows}
    return [{"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "group", "content": json.dumps(body)}]


def _history(messages):
    return [{"role": "tool", "text": compaction.NATIVE_TRANSACTION_PREFIX + json.dumps(messages)}]


def _compact(messages, tail=False, window=128000):
    prompts = []
    history = [{"role": "assistant", "text": "Earlier."}] if tail else _history(messages)
    result = compaction.compact_context(
        history, summarizer=lambda p: prompts.append(p) or "Reviewed.", handoff=True,
        native_narrative=True, input_mode="native", real_context_limit=window,
        retained_tail_messages=messages if tail else (),
    )
    assert result["ok"]
    if not tail:
        assert result["recovery"]["sourceEntries"][0]["text"] == history[0]["text"]
    prompt, = prompts
    entries = json.JSONDecoder().raw_decode(prompt.split("REDACTED_ENTRIES=", 1)[1])[0]
    return prompt, [row for entry in entries for row in entry.get("observationBody", [])]


@pytest.mark.parametrize("tail", [False, True])
def test_batch_projects_only_own_arguments_in_receipt_order(tail):
    steps = [_step(f"Assets/Record-{i:02d}.txt", id=f"s{i}") for i in range(32)]
    rows = [{"actionId": f"a{i}", "runtimeTool": step["tool"], "status": "ok", "stepId": step["id"]}
            for i, step in enumerate(steps)]
    messages = _batch(steps, rows[::-1], progressDelta={"progressId": "active-task", "status": "completed"})
    prompt, body = _compact(messages, tail)
    assert prompt.count("Assets/Record-00.txt") == 1
    assert prompt.count("active-task") == 1
    assert [(r["receiptId"], r["stepId"], r["arguments"]) for r in body] == [
        ("group", s["id"], s["arguments"]) for s in reversed(steps)]
    assert "compactBodyOmitted" not in prompt
    original = {"callId": "group", **json.loads(messages[1]["content"])}
    assert batch_member(original, "group", body[0]["stepId"]) == rows[-1]


def test_default_ids_failed_step_skipped_reference_and_grouped_write():
    ref = {"$from": "1", "pointer": "/path"}
    steps = [_step("first"), _step(ref), _step("left", id="l"), _step("right", id="r")]
    rows = [{"stepId": "1", "status": "ok"}, {"stepId": "2", "status": "ok"},
            {"stepIds": ["l", "r"], "status": "done"}]
    _, (first, dependent, group) = _compact(_batch(steps, rows))
    assert first["arguments"] == {"path": "first"}
    assert "arguments" not in dependent and dependent["requestedSteps"] == [steps[1]]
    assert group["stepIds"] == ["l", "r"] and group["requestedSteps"] == steps[2:]
    _, (failed, skipped) = _compact(_batch(steps[:2], [{"stepId": "1", "status": "failed"}], ["2"]))
    assert failed["status"] == "failed"
    assert skipped["stepId"] == "2" and skipped["status"] == "not_executed"
    assert "arguments" not in skipped and skipped["requestedSteps"] == [steps[1]]


def test_project_memory_matches_each_request_and_excludes_other_projects_and_unexecuted_steps():
    tool = "vrcforge_get_gameobject"
    steps = [{"tool": tool, "arguments": {"projectPath": root, "objectPath": name}}
             for name, root in (("A", "D:/other"), ("B", "D:/own"), ("C", "D:/own"))]
    rows = [{"stepId": step, "status": "ok", "runtimeTool": tool} for step in ("2", "1", "3")]
    history = _history(_batch(steps, rows, ["3"]))
    current, = compaction.native_project_memory_steps(history, "D:/own")
    assert (current["receiptId"], current["stepId"], current["request"]) == ("group", "2", steps[1]["arguments"])


def test_ambiguous_child_never_inherits_the_parent_or_a_sibling_request():
    steps = [_step("first", id="x"), _step("other", id="x")]
    rows = [{"stepId": "x", "status": "ok"}, {"status": "failed"}, {"stepId": "z", "status": "ok"}]
    _, body = _compact(_batch(steps, rows))
    assert len(body) == 3
    assert all("arguments" not in row and row["requestUnresolved"] for row in body)
    assert all(row["originalReceipt"] == {"executionId": "group"} for row in body)


def test_mixed_parent_order_pending_and_group_ownership_in_decoded_history():
    from backend.compaction.batch_history import iter_history

    writers = [{"id": k, "tool": "unity_create_material", "arguments": {"materialPath": f"Assets/{k}.mat"}}
               for k in ("left", "right")]
    rows = [{"stepIds": ["left", "right"], "outcome": {"status": "rejected"}},
            {"stepId": "1", "status": "ok"}]
    message, result = _batch([_step("manifest"), *writers], rows, ["left", "right"])
    call, = message["tool_calls"]
    call["function"]["arguments"] = json.loads(call["function"]["arguments"])
    result["content"] = json.loads(result["content"])
    message["tool_calls"].insert(0, {"id": "pending", "function": {
        "name": "call_tool", "arguments": {"tool": "inspect", "arguments": {}}}})
    group, read, pending = iter_history(iter([{"role": "user"}, message, result]))
    assert group.call is call and group.observation is result["content"]["observations"][0]
    assert group.not_executed and not read.not_executed and not read.pending
    assert group.request_steps == tuple(writers) and group.arguments is None
    assert {read.key, group.key} == {("group", "1", ()), ("group", "", ("left", "right"))}
    assert pending.pending and pending.tool == "inspect" and pending.receipt == {}
    assert [r.request_order for r in (pending, read, group)] == [(1, 0, -1), (1, 1, 0), (1, 1, 1)]


def test_duplicate_observations_cannot_claim_one_step_twice():
    from backend.compaction.batch_history import iter_history

    messages = _batch([_step("one"), _step("two")], [{"stepId": "2"}, {"stepId": "2"}, {"stepId": "1"}])
    duplicate, other, valid = iter_history(messages)
    assert duplicate.arguments is None and other.arguments is None
    assert not duplicate.tools and not other.tools
    assert valid.arguments == {"path": "one"}


def test_excerpt_preserves_step_selector_when_full_receipt_exceeds_the_window():
    messages = _batch([_step("manifest")], [{"stepId": "1", "status": "ok", "readback": {"body": "x" * 80000}}])
    prompt, body = _compact(messages, window=16384)
    assert "compactBodyOmitted" in prompt
    assert body and all((r["receiptId"], r["stepId"]) == ("group", "1") for r in body)
