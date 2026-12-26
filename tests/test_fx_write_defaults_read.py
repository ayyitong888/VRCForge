import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.unity import inspection
from agent_tool_result_reader import scan_result_summary


@pytest.mark.parametrize("only", [True, False])
def test_fx_failure_reaches_model_without_inventing_write_defaults(tmp_path, monkeypatch, only):
    from agent_tool_result_contract import normalize_agent_tool_result
    from backend.common.values import McpResult
    from backend.context.observations import _planner_operation_facts

    route = {"action": "call_tool", "tool": "vrcforge_read_avatar_descriptor",
             "arguments": {"avatarPath": "Avatar"}}
    failure = {"success": False, "code": "scan_failed", "error": "FX scan stopped before reading states.",
               "data": {"next": route, "diagnostics": {"phase": "controller"}}}
    core = Mock(return_value=McpResult(exit_code=1, stdout="", stderr="",
                                      payload={"isError": True, "structuredContent": failure}))
    monkeypatch.setattr(inspection, "load_dashboard_settings", lambda _: object(), raising=False)
    monkeypatch.setattr(inspection.unity_results, "DASHBOARD_ARTIFACTS_DIR", tmp_path, raising=False)
    monkeypatch.setattr(inspection, "invoke_unity_mcp", core)
    raw = inspection.scan_fx_animator_sync({"projectPath": str(tmp_path), "writeDefaultsOnly": only})
    assert raw["ok"] is False and raw["diagnostics"] == failure["data"]["diagnostics"]
    assert not {"writeDefaultsStatus", "writeDefaultsOnCount", "writeDefaultsOffCount"} & raw.keys()
    outcome = normalize_agent_tool_result(raw, write=False, tool_name="vrcforge_scan_fx_animator")
    assert outcome["status"] == "failed" and outcome["summary"] == failure["error"]
    facts = _planner_operation_facts(outcome)
    assert (facts["what"], facts["why"], facts["next"]) == (failure["code"], failure["error"], route)


def test_fx_scan_exposes_write_defaults_before_large_result_paging(monkeypatch):
    states = [{"name": f"State {index}", "state_path": f"Nested/State {index}",
               "write_default_values": index != 0} for index in range(70)]
    payload = {"ok": True, "controller_path": "Assets/FX.controller",
               "summary": {"stateCount": 70}, "layers": [{"name": "FX", "states": states}]}
    original = deepcopy(payload)
    scan = Mock(side_effect=lambda *args, payload_transform=None: payload_transform(payload) if payload_transform else payload)
    monkeypatch.setattr(inspection, "run_unity_artifact_scan_sync", scan)

    result = inspection.scan_fx_animator_sync({"avatarPath": "Avatar"})
    assert result["writeDefaultsStatus"] == "mixed"
    assert result["writeDefaultsOnCount"] == 69
    assert result["writeDefaultsOffCount"] == 1
    assert result["writeDefaultsOffExample"] == "FX / Nested/State 0"
    assert result["layers"] == original["layers"]
    assert scan.call_count == 1
    step = {"tool": "vrcforge_scan_fx_animator", "result": result, "scanSnapshot": {}}
    summary = scan_result_summary(step, lambda value, limit: str(value)[:limit])
    assert summary["fields"]["writeDefaultsStatus"] == "mixed"
    assert summary["fields"]["writeDefaultsOffExample"] == "FX / Nested/State 0"


def test_fx_summary_reports_incomplete_coverage_without_inventing_a_convention():
    payload = {
        "summary": {"stateCount": 2},
        "layers": [{"name": "FX", "states": [{"name": "Idle", "write_default_values": True}]}],
    }
    result = inspection._summarize_fx_write_defaults(payload)
    assert result["writeDefaultsStatus"] == "incomplete"
    assert result["writeDefaultsOnCount"] == 1
    assert result["writeDefaultsOffCount"] == 0


@pytest.mark.parametrize("gap", [
    {"hasMore": True}, {"readbackState": "partial"}, {"paging": {"nextRequest": {"offset": 1}}},
    {"summary": {"stateCount": 1, "layerCount": 2}},
    {"summary": {"stateCount": 1, "unresolvedStateEntries": 1}},
    {"layers": [{"name": "FX", "state_count": 2, "states": [{"name": "A", "write_default_values": True}]}]},
    {"layers": [{"hasMore": True, "states": [{"name": "B", "write_default_values": False}]}]},
    {"layers": [None]}, {"layers": [{"name": "FX", "states": [None]}]},
])
def test_fx_gaps_never_confirm_uniform_values(gap):
    payload = {"summary": {"stateCount": 1}, "layers": [
        {"name": "FX", "states": [{"name": "A", "write_default_values": True}]}], **gap}
    result = inspection._summarize_fx_write_defaults(payload, only=True)
    assert result["writeDefaultsStatus"] == "incomplete"
    assert result["writeDefaultsExpectedCount"] == 1


def test_partial_mixed_sample_keeps_both_observations():
    result = inspection._summarize_fx_write_defaults({"summary": {"stateCount": 3}, "layers": [
        {"name": "FX", "states": [{"name": "A", "write_default_values": True},
                                   {"name": "B", "write_default_values": False}]}]}, only=True)
    assert result["writeDefaultsStatus"] == "incomplete"
    assert (result["writeDefaultsOnExample"], result["writeDefaultsOffExample"]) == ("FX / A", "FX / B")
    assert result["writeDefaultsExpectedCount"] == 3


def test_write_defaults_only_keeps_controller_and_evidence_without_bulk_rows(monkeypatch):
    payload = {
        "ok": True, "avatar_path": "Avatar", "controller_path": "Assets/FX.controller",
        "summary": {"stateCount": 1},
        "layers": [{"name": "FX", "states": [{"name": "Idle", "write_default_values": False}]}],
    }
    monkeypatch.setattr(inspection, "run_unity_artifact_scan_sync",
                        lambda *args, payload_transform: payload_transform(payload))
    result = inspection.scan_fx_animator_sync({"writeDefaultsOnly": True})
    assert result == {
        "ok": True, "avatar_path": "Avatar", "controller_path": "Assets/FX.controller",
        "writeDefaultsStatus": "all_off", "writeDefaultsOnCount": 0,
        "writeDefaultsOffCount": 1, "writeDefaultsOffExample": "FX / Idle",
    }


@pytest.mark.parametrize(("values", "status"), [
    ([True, True], "all_on"), ([True, None], "incomplete"), ([], "no_states"),
])
def test_write_defaults_read_distinguishes_conventions_and_missing_states(values, status):
    result = inspection._summarize_fx_write_defaults({
        "summary": {"stateCount": len(values)},
        "layers": [{"name": "Wardrobe", "states": [
            {"name": str(index), "write_default_values": value} for index, value in enumerate(values)
        ]}],
    })
    assert result["writeDefaultsStatus"] == status
    assert result["writeDefaultsOnCount"] == values.count(True)
    assert result["writeDefaultsOffCount"] == values.count(False)


def test_wardrobe_fx_contract_requires_owner_mode_and_different_exit_checks():
    root = Path(__file__).resolve().parents[1] / "artifacts/skills/vrcforge-avatar-wardrobe"
    workflow = json.loads((root / "workflows/wardrobe-authoring.json").read_text(encoding="utf-8"))
    rule = workflow["communityWardrobeContract"]["fx"]["writeDefaults"]
    assert {"avatar_fx_controller", "affected_fx_states", "relevant_ma_merge_animator_source_and_target",
            "matchAvatarWriteDefaults"} == set(rule["readBeforeEditing"])
    assert rule["preserveVerifiedAvatarMode"] and not rule["introduceMixedModes"]
    assert rule["off"] == "explicitly_configure_each_affected_animated_property_and_restore_it_in_the_responsible_state_or_layer"
    assert rule["on"] == "verify_relevant_hierarchy_defaults_and_read_back_affected_animated_properties_after_switch"

@pytest.mark.parametrize(("options", "author_result"), [
    pytest.param({"authorDefaultsBlendshapeNames": ["Size"]},
                 {"weights": [{"name": "Size", "weight": 35}]}, id="named-source-weight"),
    pytest.param({"authorDefaultsBlendshapeNames": ["Absent"]}, None, id="missing-source"),
    pytest.param({"measureSourceChestSizeKeys": True, "authorDefaultsBlendshapeNames": ["Other"]},
                 {"weights": [{"name": "Size", "weight": 0}],
                  "sourceSizing": {"status": "measured", "testedShapeCount": 7, "keys": [{"name": "Size"}]}},
                 id="geometry-selects-keys"),
    pytest.param({"measureSourceChestSizeKeys": True},
                 {"weights": [], "sourceSizing": {"status": "measured", "testedShapeCount": 2, "keys": []}},
                 id="measured-no-size-keys"),
    pytest.param({"measureSourceChestSizeKeys": True, "authorDefaultsBlendshapeNames": ["active-lift", "active-shrink"]},
                 {"weights": [{"name": "surface-a", "weight": 60}, {"name": "surface-b", "weight": 0}],
                  "sourceSizing": {"status": "measured", "testedShapeCount": 4,
                                   "keys": [{"name": "surface-a"}, {"name": "surface-b"}]}},
                 id="measured-keys-distinct-from-requested"),
    pytest.param({"measureSourceChestSizeKeys": True},
                 {"weights": [], "sourceSizing": {"status": "source_geometry_unavailable", "keys": []}},
                 id="unavailable-geometry"),
])
def test_public_fx_author_read_reaches_core_and_preserves_source_evidence(tmp_path, monkeypatch, options, author_result):
    from jsonschema import Draft202012Validator

    from backend.agent.tool_actions import invoke_runtime_tool
    from backend.common.values import McpResult
    from backend.host import composition
    from tests.test_agent_gateway_integrity import _external_gateway
    from unity_tool_schema_projection import canonical_unity_read_tool_input_schema

    tool = "vrcforge_scan_fx_animator"
    registered = composition.AGENT_GATEWAY._tools[tool]
    gateway = _external_gateway(tmp_path)
    gateway.register_tool(tool, registered.description, registered.category, registered.handler, write=False)
    request = {"projectPath": str(tmp_path), "avatarPath": "Avatar", "authorDefaultsRendererPath": "Avatar/Body", **options}
    internal = next(row for row in gateway.registry_projection.build_tool_registry()["tools"] if row["name"] == tool)
    external = next(row for row in gateway.build_external_mcp_tools("planning", tool_blocks=["*"]) if row["name"] == tool)
    for schema in (canonical_unity_read_tool_input_schema(tool), internal["inputsSchema"], external["inputSchema"]):
        Draft202012Validator(schema).validate(request)

    if author_result is not None:
        author_result = {"assetPath": "Assets/Avatar.prefab", "rendererPath": "Avatar/Body", **author_result}
    expected_args = {"avatarPath": "Avatar", "outputPath": "", "refreshAssets": False, "controllerPath": "",
                     "authorDefaultsRendererPath": "Avatar/Body", "authorDefaultsBlendshapeNames": None, **options}
    calls = []

    def core(_settings, command, args):
        calls.append((command, args))
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": {
            "avatar_path": "Avatar", "author_prefab_blendshape_defaults": author_result,
            "layers": [], "summary": {"stateCount": 0},
        }})

    monkeypatch.setattr(inspection, "load_dashboard_settings", lambda _: object())
    monkeypatch.setattr(inspection.unity_results, "DASHBOARD_ARTIFACTS_DIR", tmp_path)
    monkeypatch.setattr(inspection, "invoke_unity_mcp", core)
    local = invoke_runtime_tool(gateway._tool_agent_context, gateway._tool_owner_context,
                                registered, request, "test", "test")
    remote = gateway.external_tools.call_external_mcp_tool(tool, request)["result"]
    assert calls == [("vrc_scan_fx_animator", expected_args)] * 2
    for result in (local, remote):
        assert result["author_prefab_blendshape_defaults"] == author_result
        assert result["writeDefaultsStatus"] == "no_states"
