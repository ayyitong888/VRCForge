from backend.context import assembly as context_assembly
from backend.context import observations
import copy
import json
import uuid

import pytest

from agent_tool_result_reader import (
    bind_tool_result_context, collection_manifest, observation_result_continuation,
    read_tool_result, result_continuation, scan_result_summary,
)
from backend.context.observations import sanitize_planner_observation_text as sanitize


def scan_step():
    step = {"index": 0, "actionId": "scan-action", "tool": "vrcforge_scan_fx_animator",
            "kind": "skill", "status": "executed",
            "result": {"parameters": [{"name": f"Parameter{i}", "type": "Int"} for i in range(600)],
                       "layers": [{"name": "Inventory", "states": ["Rest"]}],
                       "captureComplete": False,
                       "recognitionCoverage": {"candidateEnumerationComplete": False}}}
    step["resultRead"] = result_continuation("session", "turn", "project", step, sanitize)
    step["scanSnapshot"] = {"capturedAt": "2026-10-05T00:00:00Z", "persisted": True,
                            "scope": "current_turn", "freshness": "unverified",
                            "scanScope": {"tool": step["tool"], "dependencyCoverage": "unverified"}}
    return step


def serialized_native_scan(step, *, baseline=False):
    output = observations.native_result_observation(context_assembly.complete_model_information, None, step)
    if baseline:
        summary = scan_result_summary(step, sanitize)
        summary["fields"], continuation = observation_result_continuation(step, summary["fields"], sanitize)
        summary["sourceCompleteness"] = observations.model_source_completeness(step) + summary["sourceCompleteness"]
        control = {key: step[key] for key in ("kind", "status", "actionId") if key in step}
        if facts := observations._planner_operation_facts(step.get("outcome", {})):
            control["outcome"] = facts
        output["observation"] = (json.dumps(control, ensure_ascii=False, separators=(",", ":"))
                                 + "; scanSummary=" + json.dumps(summary, ensure_ascii=False, separators=(",", ":"))
                                 + "; resultContinuation=" + json.dumps(continuation, ensure_ascii=False, separators=(",", ":")))
    return json.dumps(output, ensure_ascii=False, separators=(",", ":"))


def serialized_native_request(screen):
    from backend.context.budget import estimate_runtime_context_tokens
    from responses_native_protocol import build_responses_input

    output = json.dumps({"observations": [json.loads(screen)]}, ensure_ascii=False)
    request = json.dumps(build_responses_input([{"role": "tool", "tool_call_id": "call-1", "content": output}]),
                         ensure_ascii=False, separators=(",", ":"))
    return request, estimate_runtime_context_tokens(request)


def projected_manifest(step):
    output = json.loads(serialized_native_scan(step))
    continuation = json.loads(output["observation"].split("; resultContinuation=", 1)[1])
    return continuation["collections"]


def test_scan_observation_is_summary_and_ref_not_inline_detail():
    step = scan_step()
    before = copy.deepcopy(step)
    text = observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step, native_contract=True)
    assert len(text) < 6000
    assert "Parameter599" not in text
    assert '"captureComplete":false' in text
    assert '"candidateEnumerationComplete":false' in text
    assert "resultContinuation=" in text
    assert '"count":600' in text
    assert step == before
    with bind_tool_result_context("session", "turn", "project", [step]):
        page = read_tool_result({"resultRef": step["resultRead"]["resultRef"],
                                "jsonPointer": "/parameters", "offset": 599, "limit": 1}, sanitize=sanitize)
    assert page["items"][0]["value"] == {"name": "Parameter599", "type": "Int"}
    assert page["hasMore"] is False


def test_existing_history_and_non_scan_results_are_not_reprojected():
    step = scan_step()
    step.pop("scanSnapshot")
    text = observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step, native_contract=True)
    assert "Parameter599" in text
    step["scanSnapshot"] = {"persisted": True}
    step["tool"] = "vrcforge_load_internal_tool_block"
    assert "scanSummary" not in observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step)


def test_summary_keeps_owner_completeness_without_full_owner_text():
    step = scan_step()
    step["modelInformation"] = {"retainedBy": "agent_tool_result_reader", "payload": {
        "text": "full evidence " * 3000,
        "sourceCompleteness": [{"jsonPointer": "", "facts": {"truncated": True}}]}}
    text = observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step)
    assert len(text) < 6000 and "full evidence" not in text
    assert '"truncated":true' in text
    json.JSONDecoder().raw_decode(text.split("scanSummary=", 1)[1])


def test_owned_expired_reference_is_business_result_and_leaves_history_untouched():
    step = scan_step()
    old = copy.deepcopy(step)
    lookup = lambda *args: {"step": step, "expired": True, "reason": "core_scope_unavailable",
                           "rescanScope": {"tool": step["tool"], "assetPaths": ["Assets/Example.controller"]}}
    with bind_tool_result_context("session", "later", "project", [], snapshot_lookup=lookup):
        page = read_tool_result({"resultRef": step["resultRead"]["resultRef"], "jsonPointer": "/parameters", "limit": 2}, sanitize=sanitize)
    assert page["ok"] is True and page["stale"] is True
    assert page["expired"] is True and page["items"]
    assert page["reason"] == "core_scope_unavailable"
    from agent_tool_result_contract import normalize_agent_tool_result
    assert normalize_agent_tool_result(page, fallback_summary="", write=False)["status"] == "truncated"
    assert step == old


def test_scan_scope_never_promotes_execution_credentials_into_summary():
    step = scan_step()
    step["scanSnapshot"]["scanScope"]["arguments"] = {"executionTargetHandle": "owned-private-handle"}
    assert "owned-private-handle" not in observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step)


def test_scan_that_raced_a_write_is_not_presented_as_usable_summary():
    step = scan_step()
    step["scanSnapshot"].update(expired=True, reason="mutation_during_scan")
    text = observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step)
    assert '"expired":true' in text and '"status":"snapshot"' in text and '"stale":true' in text
    assert "mutation_during_scan" in text


@pytest.mark.parametrize(("tool_name", "parent_name", "child_name"), [
    ("vrcforge_scan_blendshapes", "catalog/list~", "values/one~"),
    ("vrcforge_scan_wardrobe", "inventory", "choices"),
])
def test_scan_observation_spends_duplicate_budget_on_nested_pointer_and_keeps_pages_reachable(
    tool_name, parent_name, child_name,
):
    step = scan_step()
    step["tool"] = tool_name
    step["result"] = {"ok": True, "truncated": True, "captureComplete": False,
        "itemCount": 27, "totalItems": 27, "hasMore": True,
        parent_name: [{child_name: list(range(27))}]}
    step["resultRead"] = result_continuation("session", "turn", "project", step, sanitize)
    facts = observations.model_source_completeness(step)
    reordered = copy.deepcopy(facts)
    reordered[0] = {key: reordered[0][key] for key in reversed(list(reordered[0]))}
    reordered[0]["facts"] = {key: reordered[0]["facts"][key] for key in reversed(list(reordered[0]["facts"]))}
    step["modelInformation"] = {"retainedBy": "agent_tool_result_reader", "payload": {"sourceCompleteness": reordered}}
    original_reader = copy.deepcopy(step["resultRead"])

    before = serialized_native_scan(step, baseline=True)
    after = serialized_native_scan(step)
    before_request, before_tokens = serialized_native_request(before)
    after_request, after_tokens = serialized_native_request(after)
    assert len(after.encode("utf-8")) <= len(before.encode("utf-8"))
    assert len(after_request.encode("utf-8")) <= len(before_request.encode("utf-8"))
    assert after_tokens <= before_tokens

    output = json.loads(after)
    message = output["observation"]
    summary = json.loads(message.split("; scanSummary=", 1)[1].split("; resultContinuation=", 1)[0])
    continuation = json.loads(message.split("; resultContinuation=", 1)[1])
    assert summary["sourceCompleteness"] == facts
    escape = lambda name: name.replace("~", "~0").replace("/", "~1")
    pointer = f"/{escape(parent_name)}/0/{escape(child_name)}"
    assert {row["jsonPointer"]: row["count"] for row in continuation["collections"]}[pointer] == 27
    assert step["resultRead"] == original_reader

    with bind_tool_result_context("session", "turn", "project", [step]):
        request = {"resultRef": original_reader["resultRef"], "jsonPointer": pointer, "offset": 0, "limit": 20}
        values = []
        while True:
            page = read_tool_result(request, sanitize=sanitize)
            values.extend(row["value"] for row in page["items"])
            if not page["hasMore"]:
                break
            request = page["nextRequest"]["arguments"]
    assert values == list(range(27))


def test_scan_observation_rejects_quote_heavy_hints_and_preserves_bool_number_difference():
    step = scan_step()
    quoted_name = "x" + '"' * 17
    step["result"] = {"ok": True, "truncated": True, "captureComplete": False,
        "recognitionCoverage": {"candidateEnumerationComplete": False}, "groups": [{quoted_name: [{}, {}]}]}
    step["resultRead"] = result_continuation("session", "turn", "project", step, sanitize)
    step["modelInformation"] = {"payload": {"sourceCompleteness": observations.model_source_completeness(step)}}
    before = serialized_native_scan(step, baseline=True)
    after = serialized_native_scan(step)
    before_request, before_tokens = serialized_native_request(before)
    after_request, after_tokens = serialized_native_request(after)
    assert len(after.encode("utf-8")) <= len(before.encode("utf-8"))
    assert len(after_request.encode("utf-8")) <= len(before_request.encode("utf-8"))
    assert after_tokens <= before_tokens
    proposed = collection_manifest(step["result"]["groups"][0], sanitize, "/groups/0")
    compact = lambda value: json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    escape_twice = lambda value: len(json.dumps(json.dumps(compact(value), ensure_ascii=False, separators=(",", ":")),
                                                ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
    removed_facts = observations.model_source_completeness(step)
    assert len(compact(proposed).encode("utf-8")) <= len(compact(removed_facts).encode("utf-8"))
    assert escape_twice(proposed) > escape_twice(removed_facts)
    assert not any(row["jsonPointer"].startswith("/groups/0/") for row in projected_manifest(step))

    step["status"] = "partial"
    step["result"] = {"ok": True, "truncated": True}
    step["resultRead"] = result_continuation("session", "turn", "project", step, sanitize)
    step["outcome"] = {"status": "partial", "what": "partial capture", "why": "more source data remains",
                        "next": {"action": "read", "offset": 2}}
    step["modelInformation"]["payload"]["sourceCompleteness"] = [
        {"jsonPointer": "", "facts": {"truncated": 1}}]
    output = json.loads(serialized_native_scan(step))
    message = output["observation"]
    summary = json.loads(message.split("; scanSummary=", 1)[1].split("; resultContinuation=", 1)[0])
    facts = summary["sourceCompleteness"]
    assert len(facts) == 2 and facts[0]["facts"]["truncated"] is True
    assert type(facts[1]["facts"]["truncated"]) is int and facts[1]["facts"]["truncated"] == 1
    assert output["status"] == "partial" and output["what"] == "partial capture"
    assert output["why"] == "more source data remains" and output["next"]["offset"] == 2


def test_validated_scan_new_observation_overrides_turn_only_descriptor_without_rewriting_source():
    step = scan_step()
    step["actionId"] = uuid.uuid4().hex
    step["scanSnapshot"].update(scope="validated_scope", freshness="validated")
    step["scanSnapshot"]["scanScope"].update(schema="vrcforge.scan_scope.v1", dependencyCoverage="complete")
    before = copy.deepcopy(step)
    text = observations.llm_loop_step_observation(context_assembly.complete_model_information, None, step, native_contract=True)
    summary, _ = json.JSONDecoder().raw_decode(text.split("scanSummary=", 1)[1])
    continuation = json.loads(text.split("resultContinuation=", 1)[1])
    assert summary["scope"] == continuation["scope"] == "validated_scope"
    assert summary["freshness"] == continuation["freshness"] == "validated_on_read"
    assert "across turns" in continuation["instructions"]
    assert "this turn ends" not in continuation["instructions"]
    assert step == before and step["resultRead"]["scope"] == "current_turn"


@pytest.mark.parametrize("patch", [
    {"persisted": False}, {"freshness": "unverified"}, {"expired": True},
    {"reason": "scope_invalid"}, {"scanScope": {"dependencyCoverage": "unverified"}},
])
def test_incomplete_or_expired_scope_metadata_cannot_promote_cross_turn_descriptor(patch):
    from agent_tool_result_reader import scan_result_continuation
    step = scan_step()
    step["scanSnapshot"].update(scope="validated_scope", freshness="validated")
    step["scanSnapshot"].update(patch)
    assert scan_result_continuation(step) == step["resultRead"]


def test_expired_page_forwards_bounded_changed_asset_hints_without_rewriting_history():
    step = scan_step()
    before = copy.deepcopy(step)
    changed_path = "Assets/" + uuid.uuid4().hex + ".anim"
    lookup = lambda *args: {"step": step, "expired": True, "reason": "scope_content_or_revision_changed",
                           "changedAssetPaths": [changed_path],
                           "rescanScope": {"tool": step["tool"], "assetPaths": [changed_path]}}
    with bind_tool_result_context("session", "later", "project", [], snapshot_lookup=lookup):
        page = read_tool_result({"resultRef": step["resultRead"]["resultRef"]}, sanitize=sanitize)
    assert page["stale"] is True and page["freshness"] == "unverified"
    assert page["changedAssetPaths"] == [changed_path]
    assert page["changedAssetPathsTruncated"] is False
    assert step == before
