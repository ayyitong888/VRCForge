"""Native receipts keep evidence once and leave the retained reader unchanged."""
from copy import deepcopy
import json

from agent_tool_result_reader import bind_tool_result_context, read_tool_result, result_continuation, retain_model_information
from backend.context import assembly, observations

sanitize = observations.sanitize_planner_observation_text


def project(step):
    step["resultRead"] = result_continuation("s", "t", "project", step, sanitize)
    full = assembly.complete_model_information(None, step, native_contract=True)
    step.update(retain_model_information("s", "t", "project", step, {"text": full}, sanitize))
    original = deepcopy(step)
    receipt = observations.native_result_observation(assembly.complete_model_information, None, step)
    assert step == original
    return receipt


def write_step():
    readback = {"identity": "target-7", "requestedValue": 1, "observedValue": 1}
    return {"tool": "sample_commit", "kind": "write", "actionId": "act", "status": "done", "index": 0,
            "result": {"ok": True, "readback": readback, "committed": True, "mutationStarted": True,
                       "warnings": ["preserve me"], "beforeValue": 0},
            "outcome": {"status": "done", "committed": True, "mutationStarted": True,
                        "checkpointId": "ckpt_01", "persistenceState": "persisted",
                        "readback": readback, "readbackEvidence": {"readback": readback}}}


def test_native_retained_write_reports_one_readback_and_original_remains_readable():
    step = write_step()
    receipt = project(step)
    assert receipt["readback"] == step["result"]["readback"]
    assert "observedValue" not in receipt["observation"]
    assert "readback" not in receipt.get("readbackEvidence", {})
    text = receipt["observation"]
    assert "preserve me" in text and "beforeValue" in text and "ckpt_01" in json.dumps(receipt)
    assert "mutationStarted" in text and "committed" in text
    continuation = json.loads(text.split("; resultContinuation=")[1])
    with bind_tool_result_context("s", "t", "project", [step]):
        page = read_tool_result({**continuation["nextRequest"]["arguments"], "jsonPointer": "/readback"},
                                sanitize=sanitize)
    assert "observedValue" in json.dumps(page) and page["hasMore"] is False


def test_conflicting_typed_or_truncated_readbacks_are_not_equal():
    step = write_step()
    step["result"]["readback"] = {**step["outcome"]["readback"], "observedValue": True}
    step["outcome"]["readbackEvidence"] = {"readback": {"identity": "earlier"}, "truncated": True}
    receipt = project(step)
    assert receipt["readback"]["observedValue"] == 1
    assert '"observedValue":true' in receipt["observation"]
    assert receipt["readbackEvidence"] == step["outcome"]["readbackEvidence"]


def test_progress_page_includes_every_returned_status_and_pending_reason():
    items = [{"progressId": str(i), "title": "Review", "status": "completed", "summary": "detail" * 700}
             for i in range(5)]
    items.append({"progressId": "pending", "title": "Review", "status": "blocked",
                  "summary": "Awaiting review", "completionPending": {"reason": "new input"}})
    step = {"index": 2, "actionId": "progress", "kind": "skill", "status": "executed",
            "tool": "vrcforge_progress_list", "outcome": {"status": "ok"},
            "result": {"schema": "vrcforge.agent_progress.v1", "items": items, "count": len(items), "ok": True}}
    receipt = project(step)
    summary = json.loads(receipt["observation"])
    assert [row["progressId"] for row in summary["items"]] == [row["progressId"] for row in items]
    assert summary["items"][-1]["completionPending"]["reason"] == "new input"
    assert summary["truncated"] and "detail" not in receipt["observation"]
    assert summary["nextRequest"]["arguments"]["offset"] == 0
    assert summary["nextRequest"]["arguments"]["resultRef"] == step["resultRead"]["resultRef"]

def test_projection_preserves_quoted_summary_in_free_text():
    from backend.context.receipt_projection import compact_native_receipt

    text = 'Quoted source; outcomeSummary=keep; structuredEvidence={"data":{}}'
    row = {"status": "executed", "outcome": {"status": "ok"}, "summary": "keep", "observation": text}
    assert compact_native_receipt(row)["observation"] == text


def test_tool_history_pressure_uses_tokens_for_both_cjk_and_ascii():
    from backend.context.budget import estimate_runtime_context_tokens as measure
    from backend.context.tool_history import project_tool_history

    def projected(unit, n):
        messages = []
        for cid, length in (("first", n), ("recent", 10), ("tail", 10)):
            item = {"kind": "skill", "status": "executed", "outcome": {"status": "ok"},
                    "observation": unit * length, "runtimeTool": "read", "actionId": cid}
            messages.extend([{"role": "assistant", "tool_calls": [{"id": cid}]},
                             {"role": "tool", "tool_call_id": cid,
                              "content": json.dumps({"observations": [item]}, ensure_ascii=False)}])
        result, count = project_tool_history(messages, 10_000, measure)
        assert result[-4:] == messages[-4:]
        return count

    for n, count in ((4000, 0), (7000, 1)):
        assert projected("abc", n) == projected("图", n) == count


def test_history_at_standard_window_retires_only_settled_pages_and_keeps_the_receipt():
    from agent_handoff_operations import lookup_native_handoff_receipt
    from backend.context.budget import project_native_history
    from tests.test_native_context_compaction import Compactor, fixture

    state, planner, _, turn = fixture(Compactor(), prior=False, limit=258_000)
    step = write_step()
    step["result"]["support"] = ["evidence " * 4500]
    step["outcome"]["executionId"] = "exec_approved"
    item = project(step)
    assert "; modelInformationPage=" in item["observation"]
    for i in range(30):
        cid = f"receipt-{i}"
        call = {"id": cid, "type": "function", "function": {"name": "sample_commit", "arguments": "{}"}}
        state.append_native_assistant("s", binding="b", message={"role": "assistant", "tool_calls": [call]})
        state.settle_native_calls("s", binding="b", results={cid: json.dumps({"observations": [item]})})
    from types import SimpleNamespace
    metadata = SimpleNamespace(verified_context_limit=258_000, provider_route="", provider="offline")
    messages = turn.messages()
    sent, count = project_native_history(metadata, 128_000, messages, session_id="s")
    assert count > 0
    sent_items = [json.loads(row["content"])["observations"][0] for row in sent if row["role"] == "tool"]
    first = sent_items[0]
    assert first["observationTruncated"] and "modelInformationPage=" not in first["observation"]
    assert first["readback"] == item["readback"] and first["handoffReceipt"] == item["handoffReceipt"]
    assert "mutationStarted" in first["observation"] and "committed" in first["observation"]
    assert sent_items[-2:] == [item, item]
    assert turn.messages() == messages
    with bind_tool_result_context("s", "later", "", [],
                                  handoff_lookup=lambda _, key: lookup_native_handoff_receipt(turn.snapshot(), key)):
        page = read_tool_result(first["observationRead"]["arguments"], sanitize=sanitize)
        parts = [page["text"]]
        while page["hasMore"]:
            page = read_tool_result(page["nextRequest"]["arguments"], sanitize=sanitize)
            parts.append(page["text"])
        assert json.loads("".join(parts))["observation"] == item["observation"]


def test_batch_history_reads_exact_child_and_group_across_pages():
    from agent_handoff_operations import lookup_native_handoff_receipt
    from backend.context.tool_history import project_tool_history
    from backend.context.budget import estimate_runtime_context_tokens
    import pytest

    items = [{"stepId": key, "kind": "skill", "status": "executed", "outcome": {"status": "ok"},
              "observation": (key + "-value ") * 2500} for key in ("left", "right")]
    items.append({"stepIds": ["write1", "write2"], "status": "done", "kind": "write",
                  "readback": {"a": 1, "b": 2}, "observation": "Write group"})
    result = {"observations": items, "batch": {"count": 4, "notExecuted": []}}
    messages = []
    for n in range(4):
        messages += [{"role": "assistant", "tool_calls": [{"id": str(n)}]},
                     {"role": "tool", "tool_call_id": str(n), "content": json.dumps(result)}]
    projected, count = project_tool_history(messages, 16_000, estimate_runtime_context_tokens)
    assert count > 0
    sample = json.loads(projected[1]["content"])["observations"]
    assert [o["stepId"] for o in sample[:2]] == ["left", "right"]
    assert sample[-1] == items[-1]
    lookup = lambda _, key: lookup_native_handoff_receipt({"messages": messages}, key)
    with bind_tool_result_context("s", "later", "", [], handoff_lookup=lookup):
        for i in range(2):
            args = sample[i]["observationRead"]["arguments"]
            assert args == {"executionId": "0", "stepId": items[i]["stepId"]}
            parts = []
            while True:
                page = read_tool_result(args, sanitize=sanitize)
                assert page["stepId"] == items[i]["stepId"]
                parts.append(page["text"])
                if not page["hasMore"]:
                    break
                args = page["nextRequest"]["arguments"]
            assert json.loads("".join(parts)) == items[i]
        group = read_tool_result({"executionId": "0", "stepId": "write1"}, sanitize=sanitize)
        assert json.loads(group["text"]) == items[-1]
        assert group["stepIds"] == ["write1", "write2"]
        with pytest.raises(ValueError, match="stepId"):
            read_tool_result({"executionId": "0", "stepId": "unknown"}, sanitize=sanitize)
        with pytest.raises(ValueError, match="stepId"):
            read_tool_result({"executionId": "0", "stepId": "left", "messageId": "bad"}, sanitize=sanitize)
    assert lookup("", "0")["observations"] == items
    shortened = lambda _, key: lookup_native_handoff_receipt({"messages": projected}, key)
    with bind_tool_result_context("s", "later", "", [], handoff_lookup=shortened):
        page = read_tool_result({"executionId": "0", "stepId": "write2"}, sanitize=sanitize)
        assert json.loads(page["text"]) == items[-1]
        with pytest.raises(ValueError, match="stepId"):
            read_tool_result({"executionId": "0", "stepId": "left"}, sanitize=sanitize)
    truncated = {**projected[1], "content": json.dumps({"observations": sample[:2]})}
    assert lookup_native_handoff_receipt({"messages": [truncated]}, "0") is None
    from agent_handoff_operations import NATIVE_TRANSACTION_PREFIX
    archive = {"compactionRecovery": [{"sourceEntries": [{
        "role": "tool", "text": NATIVE_TRANSACTION_PREFIX + json.dumps(messages[:2]),
    }]}]}
    assert lookup_native_handoff_receipt(archive, "0")["observations"] == items
    assert lookup_native_handoff_receipt({**archive, "messages": projected}, "0")["observations"] == items


def test_native_batch_child_is_read_through_existing_dispatch(tmp_path):
    from tests.test_native_call_batch import batch, read, batch_result
    from tests.test_native_runtime_gateway import setup_gateway, finish, run, call

    gateway, model, _ = setup_gateway(tmp_path, [
        batch(read("left", "first"), read("right", "second")),
        call("recover", "vrcforge_read_tool_result", {"executionId": "group", "stepId": "first"}),
        finish,
    ])
    gateway._tools["vrcforge_read_text_file"].handler = lambda p: {"ok": True, "text": "stored-" + p["path"]}
    run(gateway, tmp_path, maxAgenticTurns=3)
    receipt = batch_result(model, "recover")["observations"][0]
    assert receipt["outcome"]["status"] == "ok", receipt
    assert "stored-left" in receipt["observation"] and "stored-right" not in receipt["observation"]


def test_large_install_and_refresh_keep_the_bounded_package_facts_visible():
    from agent_tool_result_contract import normalize_agent_tool_result
    from external_mcp_result_projection import project_result
    from backend.unity.import_jobs import normalize_refresh_asset_database_outcome

    installed = {"schema": "vrcforge.vpm_package_install.v1", "ok": True, "packageId": "test.pkg",
                 "packageVersion": "1.2.3", "stdoutSummary": "long output " * 6000, "targetSatisfied": True,
                 "verified": True, "readback": {"verified": True, "scope": "package_manager_files"},
                 "committed": True, "commitState": "committed", "unityRefreshRequired": True}
    registration = {"requested": True, "completed": True, "registeredCount": 56,
                    "nativeRequestCompletionKnown": False}
    refreshed = normalize_refresh_asset_database_outcome({
        "job_id": "a" * 32, "tool": "vrc_refresh_asset_database", "status": "done",
        "after": {"compile": {"captureComplete": True}, "packageResolve": registration}})
    for payload in (installed, refreshed):
        external = normalize_agent_tool_result(payload, write=True, surface="external")
        step = {**write_step(), "result": {"result": payload}, "outcome": {"status": "done"}}
        state = project(step)["unityPackage"]
        projected = project_result({"operationResource": "vrcforge://operations/fixture", "outcome": external,
                                    "result": payload}, mode="compact", resource_readable=True)
        assert projected["outcome"]["unityPackage"] == state
        if payload is installed:
            assert state["unityRefreshRequired"] and state["committed"] and state["packageVersion"] == "1.2.3"
            assert state["packageDetected"] is state["managerCount"] is state["isPlayMode"] is None
            assert "unityRefreshRequired=true, packageDetected=null, managerCount=null, isPlayMode=null" in external["summary"]
            assert state["packageRegistered"] is state["isCompiling"] is state["domainReloadObserved"] is None
            assert "stdoutSummary" not in state
        else:
            assert state["refreshJobId"] == refreshed["job_id"] and state["packageResolve"] == registration
            assert state["domainReloadObserved"] is None and state["isCompiling"] is None


def test_gesture_manager_short_summary_prioritizes_four_readiness_facts():
    from agent_tool_result_contract import normalize_agent_tool_result

    status = {"ok": True, **{f"earlyScalar{i}": i for i in range(12)},
              "packageDetected": True, "managerCount": 0, "sceneManagerCount": 1, "isPlayMode": False}
    step = {"tool": "vrcforge_gesture_manager_status", "kind": "skill", "status": "executed", "index": 0,
            "result": status, "outcome": normalize_agent_tool_result(status, write=False)}
    summary = project(step)["summary"]
    assert "unityRefreshRequired=null, packageDetected=true, managerCount=0, isPlayMode=false" in summary
    assert "sceneManagerCount=1" in summary
