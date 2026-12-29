"""Prior exchanges remain readable from the original session, including after a cache change."""
from copy import deepcopy
import json
from types import SimpleNamespace

from agent_handoff_operations import lookup_native_handoff_receipt
from agent_runtime_session_state import NATIVE_RUNTIME_CONTEXT_PREFIX as PREFIX
from agent_tool_result_reader import bind_tool_result_context, read_tool_result
from backend.context.budget import project_native_history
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
    assert len(actual) < len(raw)
    full = project(raw, session="")
    assert actual[0] == raw[0] and media in actual and actual[-4:] == full[-4:]
    history = [json.loads(m["content"][len(PREFIX):]) for m in actual
               if m.get("role") == "assistant" and m["content"].startswith(PREFIX)]
    entries = [evt for note in history for evt in note.get("priorToolEvents", [])]
    assert entries and entries[0]["callId"] == "record-0"
    assert entries[0]["observations"][0]["readback"] == {"weight": 0}
    assert "checkpoint-0" in json.dumps(entries[0]) and "Working 0" in json.dumps(history)
    assert "encrypted_content" not in json.dumps(history)
    assert all(raw[i] in actual for i in (4, 6, 8))
    with bind_tool_result_context("s", "later", "", [], handoff_lookup=lambda _, key:
                                  lookup_native_handoff_receipt({"messages": raw}, key)):
        result = read_tool_result({"executionId": entries[0]["callId"]}, sanitize=sanitize_planner_observation_text)
        assert "value:0 " in result["text"]
    assert raw[:11] + raw[12:] == pristine
    assert len(full) == len(raw)


def test_orphan_and_multiple_calls_are_never_split():
    raw = example()
    raw[1]["tool_calls"].append({"id": "orphan", "type": "function", "function": {"name": "read", "arguments": "{}"}})
    actual = project(raw)
    assert actual[1:3] == project(raw, session="")[1:3]
    assert all("record-0" not in r["content"] for r in actual if (r.get("content") or "").startswith(PREFIX))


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
