from backend.context import assembly as context_assembly
from backend.context import observations
import copy
import json
import uuid

import pytest

from agent_tool_result_reader import bind_tool_result_context, read_tool_result, result_continuation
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
