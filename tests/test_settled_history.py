"""Prior exchanges remain readable from the original session, including after a cache change."""
from copy import deepcopy
import json
from types import SimpleNamespace

from agent_handoff_operations import lookup_native_handoff_receipt
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX as PREFIX
from agent_tool_result_reader import bind_tool_result_context, read_tool_result
from backend.context.budget import project_native_history
from responses_native_protocol import build_responses_input
from backend.context.observations import sanitize_planner_observation_text


def example():
    messages = [{"role": "user", "content": "Keep my existing choice."}]
    for i in range(24):
        cid = f"record-{i}"
        receipt = {"kind": "write", "runtimeTool": "update", "actionId": f"action-{i}", "status": "done",
                   "observation": f"value:{i} " + "supporting details " * 520, "summary": f"item {i} written",
                   "outcome": {"status": "done", "persistenceState": "persisted"}, "readback": {"weight": i},
                   "handoffReceipt": {"executionId": f"executed-{i}", "checkpointId": f"checkpoint-{i}"}}
        if i == 1:
            receipt.update(status="partial", outcome={"status": "partial", "checkpointRecoveryRequired": True})
        if i == 2:
            receipt.update(status="approval_pending", outcome={"status": "pending"})
        if i == 3:
            receipt.update(skillReadLoads=[{"name": "workflow"}])
        call = {"id": cid, "type": "function", "function": {"name": "call_tool", "arguments": "{}"}}
        messages.extend([
            {"role": "assistant", "content": f"Working {i}", "tool_calls": [call],
             "responses_output": [{"type": "reasoning", "encrypted_content": "X" * 12000},
                                  {"type": "function_call", "call_id": cid, **call["function"]}]},
            {"role": "tool", "tool_call_id": cid, "content": json.dumps({"observations": [receipt]})},
        ])
    return messages


def project(messages, session="s"):
    route = SimpleNamespace(verified_context_limit=60000, provider_route="local", provider="test", model="local")
    return project_native_history(route, 16000, messages, session_id=session)[0]


def test_under_pressure_retire_only_closed_pairs_with_an_exact_recovery_key():
    raw = example()
    pristine = deepcopy(raw)
    media = {"role": "system", "runtimeToolMedia": True, "content": "evidence",
             "runtimeTurnMedia": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}]}
    raw.insert(11, media)
    actual = project(raw)
    full = project(raw, session="")
    assert len(actual) == len(raw) and actual[0] == raw[0] and media in actual and actual[-4:] == full[-4:]
    assert [r for r in actual if r["role"] != "tool"] == [r for r in full if r["role"] != "tool"]
    wire = build_responses_input(actual)
    ids = [r["call_id"] for r in wire if r.get("type") == "function_call"]
    assert ids == [r["call_id"] for r in wire if r.get("type") == "function_call_output"]
    assert ids == [r["tool_call_id"] for r in raw if r["role"] == "tool"]
    first = json.loads(actual[2]["content"])
    assert first["observations"][0]["actionId"] == "action-0"
    assert first["observations"][0]["checkpointId"] == "checkpoint-0"
    assert first["observations"][0]["readback"] == {"weight": 0}
    assert "read_tool_result" in actual[2]["content"] and "executionId=callId" in actual[2]["content"]
    assert "observation" not in first["observations"][0]
    assert all(raw[i] in actual for i in (4, 6, 8))
    with bind_tool_result_context("s", "later", "", [], handoff_lookup=lambda _, key:
                                  lookup_native_handoff_receipt({"messages": raw}, key)):
        result = read_tool_result({"executionId": actual[2]["tool_call_id"]}, sanitize=sanitize_planner_observation_text)
        assert "value:0 " in result["text"]
    assert raw[:11] + raw[12:] == pristine


def test_sealed_parallel_results_drop_old_schemas_without_rewriting_calls():
    raw = example()
    other_call, other_result = raw[9:11]
    del raw[9:11]
    raw[1]["tool_calls"].extend(other_call["tool_calls"])
    raw.insert(3, other_result)
    item = json.loads(raw[3]["content"])["observations"][0]
    item.update(references=["unused"], loadedToolDefinitions=[{"name": "old", "parameters": {"a": "text"}}])
    raw[3]["content"] = json.dumps({"observations": [item]})
    sent = project(raw)
    assert sent[1] == project(raw, session="")[1]
    assert [r["tool_call_id"] for r in sent[2:4]] == [c["id"] for c in raw[1]["tool_calls"]]
    for r in sent[2:4]:
        assert "observation" not in json.loads(r["content"])["observations"][0]
        assert "references" not in r["content"] and "loadedToolDefinitions" not in r["content"]
        assert "historicalSchemasWithoutDescriptions" not in r["content"]


def test_extra_metadata_and_new_settled_statuses_do_not_block_retirement():
    raw = example()
    for i, changes in enumerate(({}, {"status": "running"}, {"isError": True}, {"ownsInteraction": True},
                                 {"outcome": {"status": "success", "temporaryCleanupRequired": True}},
                                 {"handoffReceipt": {"nextAction": "poll"}}, {"completionKnown": False},
                                 {"pendingInteraction": {"id": "decision"}})):
        row = raw[2 + 2 * i]
        item = json.loads(row["content"])["observations"][0]
        item.pop("skillReadLoads", None)
        item.update(kind="inspection", status="completed", outcome={"status": "verified"})
        item.update(changes)
        row["content"] = json.dumps({"observations": [item], "trace": {"ordinal": i}})
    sent = project(raw)
    assert raw[2] not in sent
    assert all(raw[2 + 2 * i] in sent for i in range(1, 8))
    first = json.loads(sent[2]["content"])
    assert first["observations"][0]["outcome"]["status"] == "verified"


def test_delivered_page_with_a_read_pointer_keeps_truncation_evidence_and_does_not_strand_siblings():
    raw = example()
    for i in (0, 4):
        row = raw[2 + i * 2]
        item = json.loads(row["content"])["observations"][0]
        item.update(kind="skill", status="executed", outcome={"status": "truncated"},
                    handoffReceipt={"resultRef": "r1"} if i == 0 else {})
        row["content"] = json.dumps({"observations": [item]})
    sent = project(raw)
    first = json.loads(sent[2]["content"])["observations"][0]
    assert first["outcome"]["status"] == "truncated"
    assert "checkpointId" not in first
    assert raw[10] in sent


def test_successful_dispatch_does_not_retire_a_pending_or_failed_job():
    raw = example()
    for i, receipt in enumerate(({"resultStatus": "pending"}, {"jobStatusReceipt": {"status": "unconfirmed"}},
                                 {"jobStatusReceipt": {"status": "failed"}}, {"resultStatus": "completed"})):
        row = raw[2 + i * 2]
        item = json.loads(raw[12]["content"])["observations"][0]
        item.update(actionId=f"job-{i}", handoffReceipt=receipt)
        row["content"] = json.dumps({"observations": [item]})
    sent = project(raw)
    assert all(row in sent for row in raw[2:8:2])
    assert raw[8] not in sent


def test_orphan_and_multiple_calls_are_never_split():
    raw = example()
    raw[1]["tool_calls"].append({"id": "orphan", "type": "function", "function": {"name": "read", "arguments": "{}"}})
    actual = project(raw)
    assert actual[1:3] == project(raw, session="")[1:3]


def test_appending_calls_never_changes_a_sealed_prefix_or_splits_the_live_tail():
    raw = example()
    # Include plain reads so the lighter page projection also seals during the replay.
    for i in range(1, len(raw), 2):
        raw[i]["content"] = None
        if i % 6 == 5:
            item = json.loads(raw[i + 1]["content"])["observations"][0]
            item.update(kind="skill", status="executed", outcome={"status": "ok"}, handoffReceipt={})
            item.pop("skillReadLoads", None)
            raw[i + 1]["content"] = json.dumps({"observations": [item]})
    sealed = []
    changed = 0
    for end in range(7, len(raw) + 1, 2):
        window = raw[:end]
        sent = project(window)
        assert sent[-4:] == project(window, session="")[-4:]
        encoded = [json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode() for row in sent]
        assert encoded[:len(sealed)] == sealed
        fence = max((i + 1 for i, row in enumerate(sent)
                     if row["role"] == "tool" and "observation" not in json.loads(row["content"])["observations"][0]), default=0)
        if fence > len(sealed):
            changed += 1
            sealed = encoded[:fence]
    assert 1 < changed < len(raw) // 4


def test_sealed_duplicate_evidence_has_a_visible_source_and_preserves_each_execution():
    raw = example()
    for i in (0, 5, 6, 7):
        row = raw[2 + i * 2]
        item = json.loads(row["content"])["observations"][0]
        item.update(summary="Verified the resulting value on the original object",
                    readback={"weight": 10.0 if i == 6 else 10}, readbackEvidence={"verified": True})
        if i == 7:
            item["runtimeTool"] = "other"
        row["content"] = json.dumps({"observations": [item]})
    entries = {message["tool_call_id"]: json.loads(message["content"])["observations"][0]
               for message in project(raw) if message["role"] == "tool"}
    first, repeated = entries["record-0"], entries["record-5"]
    assert repeated["sameFactsAs"] == first["factsId"]
    assert repeated["actionId"] == "action-5" and repeated["checkpointId"] == "checkpoint-5"
    assert first["readback"] == {"weight": 10} and first["readbackEvidence"]["verified"]
    assert "summary" not in repeated and "readback" not in repeated
    assert repeated["outcome"]["persistenceState"] == "persisted"
    assert isinstance(entries["record-6"]["readback"]["weight"], float)
    assert entries["record-7"]["readback"] == {"weight": 10}
    # A cropped history cannot retain a pointer to an absent earlier receipt.
    assert '"sameFactsAs"' not in project(raw[11:])[1]["content"]


def test_provider_copies_cannot_move_a_bucket_after_initial_pressure():
    raw = example()
    for message in raw[1::2]:
        message["providerRoute"] = "local"
    plain = deepcopy(raw)
    for message in plain[21:]:
        message.pop("responses_output", None)

    def closures(messages):
        return [[m["tool_call_id"] for m in project(messages[:end]) if m["role"] == "tool"
                 and "observation" not in json.loads(m["content"])["observations"][0]]
                for end in range(25, len(messages) + 1, 2)]

    assert closures(raw) == closures(plain)


def test_reattached_text_must_be_complete_equal_and_visible_in_this_request():
    from backend.context.knowledge import scope_skill_receipts

    source = {"name": "guide", "version": "7", "instructions": "whole body"}
    observation = {"runtimeTool": "vrcforge_read_installed_skill", "installedSkillRead": source, "observation": ""}
    original = {"role": "tool", "tool_call_id": "read-guide", "content": json.dumps({"observations": [observation]})}
    page = {"name": "guide", "file": "SKILL.md", "version": "7", "start": 0, "end": 10,
            "totalChars": 10, "text": "whole body"}
    pages = [page, {**page, "version": "8"}, {**page, "text": "other body"}, {**page, "totalChars": 28}]
    runtime = {"role": "system", "runtimeObservation": True,
               "content": PREFIX + json.dumps({"skillReattachment": {"deliveries": pages}})}
    projected = [original, runtime]
    scope_skill_receipts(projected)
    deliveries = json.loads(projected[1]["content"][len(PREFIX):])["skillReattachment"]["deliveries"]
    assert "text" not in deliveries[0] and deliveries[0]["sameReadAs"] == {"receiptId": "read-guide"}
    assert deliveries[1:] == pages[1:] and projected[0] == original
    reassembled = [runtime]
    scope_skill_receipts(reassembled)
    assert reassembled == [runtime]
