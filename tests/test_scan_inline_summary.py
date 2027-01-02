from backend.context import assembly as context_assembly
from backend.context import observations
import json
from copy import deepcopy

import pytest

from agent_tool_result_reader import scan_result_summary
from backend.context.observations import sanitize_planner_observation_text as sanitize


def step(result):
    return {"tool": "vrcforge_scan_materials", "kind": "read", "status": "executed",
            "result": result, "scanSnapshot": {"persisted": True, "scope": "current_turn",
              "freshness": "unverified", "scanScope": {}},
            "resultRead": {"resultRef": "result_" + "a" * 32}}


@pytest.mark.parametrize(("total", "count"), [(267, 1_000), (256, 0)])
@pytest.mark.parametrize("has_snapshot", [True, False])
def test_model_scan_summary_keeps_merged_parameter_budget_at_the_top(total, count, has_snapshot):
    source = {
        "ok": True,
        "sourceDescriptorUsage": {"totalBitUsage": 114},
        "mergedParameterUsage": {
            "available": True, "totalBitUsage": total,
            "parameterNames": [{"name": f"Tracking/{i}", "bitUsage": 8} for i in range(count)],
        },
    }
    scan_step = {**step(source), "tool": "vrcforge_scan_parameters"}
    if not has_snapshot:
        scan_step.pop("scanSnapshot")

    observation = observations.native_result_observation(context_assembly.complete_model_information, None, scan_step)["observation"]
    summary, _ = json.JSONDecoder().raw_decode(observation.split("scanSummary=", 1)[1])
    assert summary["mergedParameterTotalBitUsage"] == total
    assert summary["mergedParameterLimitBits"] == 256
    assert summary["mergedParameterOverLimitBits"] == total - 256
    assert summary["mergedParameterOverLimit"] is (total > 256)
    assert f"{total} / 256 bits" in summary["mergedParameterBudgetSummary"]
    if total > 256:
        assert "over limit by 11 bits" in summary["mergedParameterBudgetSummary"]
    if count and has_snapshot:
        assert summary["detailsOmitted"] is True
        assert "mergedParameterUsage" not in summary["fields"]


@pytest.mark.parametrize("merged", [{"available": False, "totalBitUsage": 0}, {"available": True, "totalBitUsage": True}])
def test_model_scan_summary_does_not_substitute_descriptor_cost_for_unknown_merged_usage(merged):
    scan_step = {**step({"sourceDescriptorUsage": {"totalBitUsage": 114}, "mergedParameterUsage": merged}),
                 "tool": "vrcforge_scan_parameters"}

    summary = scan_result_summary(scan_step, sanitize)

    assert "mergedParameterBudgetSummary" not in summary
    assert "mergedParameterOverLimit" not in summary


@pytest.mark.parametrize("collection", [[], [{"name": "Face", "value": 0.75}], list(range(12))])
def test_small_complete_public_collection_is_available_without_reader(collection):
    source = {"ok": True, "materials": collection, "paging": {"total": len(collection), "hasMore": False}}
    original = deepcopy(source)
    summary = scan_result_summary(step(source), sanitize)
    assert summary["detailsOmitted"] is False
    assert summary["inlineComplete"] is True
    assert summary["fields"]["materials"] == collection
    assert summary["fields"]["paging"] == source["paging"]
    assert source == original


def test_large_collection_preserves_exact_paging_control_and_reference():
    source = {"ok": True, "index": [{"name": str(i), "values": list(range(50))} for i in range(76)],
              "paging": {"offset": 0, "returned": 36, "total": 76, "nextOffset": 36,
                         "hasMore": True, "byteLimited": True, "maxBytes": 8000},
              "nextRequest": {"tool": "vrcforge_scan_materials", "arguments": {"offset": 36, "limit": 100}},
              "readHints": {"discovery": "Read the retained index collection; do not rescan for another page."}}
    s = step(source)
    summary = scan_result_summary(s, sanitize)
    assert summary["detailsOmitted"] is True
    assert summary["inlineComplete"] is False
    assert "index" not in summary["fields"]
    assert summary["fields"]["paging"] == source["paging"]
    assert summary["fields"]["nextRequest"] == source["nextRequest"]
    assert summary["fields"]["readHints"] == source["readHints"]
    assert len(json.dumps(summary, ensure_ascii=False, separators=(",", ":"))) <= 6000
    observation = observations.llm_loop_step_observation(context_assembly.complete_model_information, None, s)
    assert s["resultRead"]["resultRef"] in observation
    assert '"nextOffset":36' in observation


def test_inline_projection_keeps_redaction_and_never_calls_missing_public_data_complete():
    source = {"ok": True, "materials": [{"name": "Face", "apiKey": "secret-marker",
              "assetPath": "C:/secret/outside/Face.mat"}]}
    summary = scan_result_summary(step(source), sanitize)
    rendered = json.dumps(summary)
    assert "secret-marker" not in rendered
    from backend.host.composition import DIAGNOSTICS
    assert summary["fields"]["materials"] == [{"name": "Face", "assetPath": source["materials"][0]["assetPath"]}]
    assert "C:/secret/outside" not in str(DIAGNOSTICS.archive.redact_support_payload(summary))
    assert summary["detailsOmitted"] is False
    assert summary["inlineComplete"] is True


def test_oversized_control_is_explicitly_incomplete_and_never_emits_partial_cursor():
    source = {"ok": True, "rows": list(range(10000)),
              "nextRequest": {"tool": "vrcforge_scan_materials", "arguments": {"selector": "x" * 8000}}}
    summary = scan_result_summary(step(source), sanitize)
    assert summary["pagingControlsIncomplete"] is True
    assert "nextRequest" not in summary["fields"]
    assert summary["detailsOmitted"] is True
    assert len(json.dumps(summary, ensure_ascii=False, separators=(",", ":"))) <= 6000


def test_source_partiality_is_separate_from_complete_inline_page():
    source = {"ok": True, "rows": [{"name": "Face"}], "paging": {"hasMore": True, "nextOffset": 1, "total": 3}}
    summary = scan_result_summary(step(source), sanitize)
    assert summary["inlineComplete"] is True
    assert summary["fields"]["paging"]["hasMore"] is True
    assert "scan completeness" in summary["interpretation"]


def test_source_continuation_never_exposes_secret_or_redacted_argument():
    for arguments in ({"apiKey": "secret-marker"}, {"assetPath": "C:/private/secret.asset"}):
        source = {"ok": True, "rows": list(range(10000)),
                  "nextRequest": {"tool": "vrcforge_scan_materials", "arguments": arguments}}
        summary = scan_result_summary(step(source), sanitize)
        if "apiKey" in arguments:
            assert summary["pagingControlsIncomplete"] is True
            assert "nextRequest" not in summary["fields"]
        else:
            assert summary["pagingControlsIncomplete"] is False
            assert summary["fields"]["nextRequest"] == source["nextRequest"]
        from backend.host.composition import DIAGNOSTICS
        exported = json.dumps(DIAGNOSTICS.archive.redact_support_payload(summary))
        assert "secret-marker" not in json.dumps(summary)
        assert "C:/private" not in exported


@pytest.mark.parametrize("named", [False, True])
def test_weight_source_survives_exhausted_scalar_budget(named):
    from backend.tools.scan_weight_receipts import scan_weight_fields
    source = {"note": "x" * 1187, "weightSource": "scene_play_state_unknown", "layers": ["x" * 5000]}
    if named:
        source["blendshapeNames"] = ["Exact"]
    scan = {**step(source), "tool": "vrcforge_scan_blendshapes"}
    assert scan_weight_fields(scan, sanitize, 3000)["weightSource"] == source["weightSource"]
    assert scan_result_summary(scan, sanitize)["fields"]["weightSource"] == source["weightSource"]


def test_dense_weight_scan_surfaces_positive_shapes_and_linked_fx_source_indices_first():
    from backend.tools.scan_weight_receipts import scan_weight_fields

    rows = [{"rendererPath": "Body", "blendshapeName": f"Shape{i}", "currentWeight": 0.0}
            for i in range(900)]
    rows.extend([
        {"rendererPath": "Body", "blendshapeName": "ActiveA", "currentWeight": 42.0},
        {"rendererPath": "Body", "blendshapeName": "ActiveB", "currentWeight": 100.0},
        {"rendererPath": "Face", "blendshapeName": "Negative", "currentWeight": -2.0},
    ])
    source = {"blendshapes": rows, "fxClipDrivers": [
        {"rendererPath": "Body", "blendshapeName": "ActiveA", "sourceIndex": 3},
        {"rendererPath": "Body", "blendshapeName": "ActiveB", "sourceIndex": 7},
    ]}
    scan = {**step(source), "tool": "vrcforge_scan_blendshapes"}

    projected = scan_weight_fields(scan, sanitize, 3000)
    assert projected["activeBlendshapeHighlights"] == [
        {"rendererPath": "Body", "blendshapeName": "ActiveB", "currentWeight": 100.0,
         "fxClipSourceIndices": [7]},
        {"rendererPath": "Body", "blendshapeName": "ActiveA", "currentWeight": 42.0,
         "fxClipSourceIndices": [3]},
    ]
    observation = observations.native_result_observation(context_assembly.complete_model_information, None, scan)["observation"]
    summary, _ = json.JSONDecoder().raw_decode(observation.split("scanSummary=", 1)[1])
    assert summary["fields"]["activeBlendshapeHighlights"] == projected["activeBlendshapeHighlights"]
    assert len(json.dumps(summary, ensure_ascii=False, separators=(",", ":")).encode()) <= 6000


def test_weight_summary_keeps_fitting_highlights_and_counts_omitted_positive_rows():
    from backend.tools.scan_weight_receipts import INLINE_ACTIVE_SHAPE_LIMIT

    rows = [{"rendererPath": "Body", "blendshapeName": f"Active{i:02}", "currentWeight": 100.0}
            for i in range(INLINE_ACTIVE_SHAPE_LIMIT + 6)]
    rows.extend({"rendererPath": "Body", "blendshapeName": f"Zero{i:03}", "currentWeight": 0.0}
                for i in range(500))
    scan = {**step({"blendshapes": rows}), "tool": "vrcforge_scan_blendshapes"}

    fields = scan_result_summary(scan, sanitize)["fields"]
    assert len(fields["activeBlendshapeHighlights"]) == INLINE_ACTIVE_SHAPE_LIMIT
    assert fields["activeBlendshapeHighlightTotalCount"] == INLINE_ACTIVE_SHAPE_LIMIT + 6
    assert fields["activeBlendshapeHighlightsOmittedCount"] == 6


def test_turn_scan_receipts_join_prior_fx_driver_index_on_actual_observation_path():
    from types import SimpleNamespace
    from backend.agent.read_batch import TurnResultPages

    pages = TurnResultPages("session", "turn", "project")
    scan_store = SimpleNamespace(capture=lambda *args, **kwargs: {"persisted": True})
    tool_results = SimpleNamespace(scan_store=scan_store)
    driver_step = {"tool": "vrcforge_scan_blendshape_drivers", "result": {
        "avatarPath": "Root/Avatar", "driverScanComplete": True,
        "fxClipDrivers": [{"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape",
                            "sourceIndex": 4}],
    }, "resultRead": {"resultRef": "result_driver"}, "actionId": "driver-action"}
    pages.retain_scan(driver_step, {}, tool_results, {}, None, None)
    shape_step = {"tool": "vrcforge_scan_blendshapes", "result": {
        "selectedAvatar": {"avatarPath": "Root/Avatar"},
        "blendshapes": [{"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape", "currentWeight": 100.0}],
    }}
    shape_observation = {"observation": 'scanSummary={"fields":{}}'}

    pages.retain_scan(shape_step, shape_observation, tool_results, {}, None, None)

    linked = shape_observation["activeBlendshapeFxIndex"]
    assert linked["items"] == [{"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape",
                                "currentWeight": 100.0,
                                "fxClipSourceRefs": [{"resultRef": "result_driver", "sourceIndices": [4], "complete": True}]}]
    assert '"resultRef":"result_driver"' in shape_observation["observation"]
    model_input = observations.native_result_observation(context_assembly.complete_model_information, None, shape_step)["observation"]
    assert '"activeBlendshapeFxIndex"' in model_input and '"sourceIndices":[4]' in model_input

    reverse = TurnResultPages("session", "turn-2", "project")
    prior_shape = {"tool": "vrcforge_scan_blendshapes", "result": {
        "selectedAvatar": {"avatarPath": "Root/Avatar"},
        "blendshapes": [{"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape", "currentWeight": 100.0}],
    }}
    prior_observation = {"observation": "shape scan"}
    reverse.retain_scan(prior_shape, prior_observation, tool_results, {}, None, None)
    before = prior_observation["observation"]
    other_driver = {"tool": "vrcforge_scan_blendshape_drivers", "result": {
        "avatarPath": "Root/Other", "fxClipDrivers": [
            {"rendererPath": "Root/Other/Body", "blendshapeName": "Shape", "sourceIndex": 9}],
    }, "resultRead": {"resultRef": "result_other"}}
    reverse.retain_scan(other_driver, {}, tool_results, {}, None, None)
    assert "activeBlendshapeFxIndex" not in other_driver
    matching_driver = {"tool": "vrcforge_scan_blendshape_drivers", "result": {
        "avatarPath": "Root/Avatar", "fxClipDrivers": [
            {"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape", "sourceIndex": 8}],
    }, "resultRead": {"resultRef": "result_matching"}}
    later_observation = {"observation": "driver scan"}
    reverse.retain_scan(matching_driver, later_observation, tool_results, {}, None, None)
    assert later_observation["activeBlendshapeFxIndex"]["items"][0]["fxClipSourceRefs"] == [
        {"resultRef": "result_matching", "sourceIndices": [8], "complete": False}]
    assert prior_observation["observation"] == before
    model_input = observations.native_result_observation(context_assembly.complete_model_information, None, matching_driver)["observation"]
    assert '"activeBlendshapeFxIndex"' in model_input and '"sourceIndices":[8]' in model_input

    duplicate_driver = {"tool": "vrcforge_scan_blendshape_drivers", "result": {
        "avatarPath": "Root/Avatar", "fxClipDrivers": [
            {"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape", "sourceIndex": 8}],
    }, "resultRead": {"resultRef": "result_matching"}}
    duplicate_observation = {"observation": "repeat driver scan"}
    reverse.retain_scan(duplicate_driver, duplicate_observation, tool_results, {}, None, None)
    assert "activeBlendshapeFxIndex" not in duplicate_driver

    zero_shape = {"tool": "vrcforge_scan_blendshapes", "result": {
        "selectedAvatar": {"avatarPath": "Root/Avatar"},
        "blendshapes": [{"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape", "currentWeight": 0}],
    }}
    reverse.retain_scan(zero_shape, {}, tool_results, {}, None, None)
    after_zero = {"tool": "vrcforge_scan_blendshape_drivers", "result": {
        "avatarPath": "Root/Avatar", "fxClipDrivers": [
            {"rendererPath": "Root/Avatar/Body", "blendshapeName": "Shape", "sourceIndex": 8}],
    }, "resultRead": {"resultRef": "result_after_zero"}}
    reverse.retain_scan(after_zero, {}, tool_results, {}, None, None)
    assert "activeBlendshapeFxIndex" not in after_zero


def test_nested_renderer_scan_rows_surface_positive_weights_without_property_name_assumptions():
    from backend.tools.scan_weight_receipts import active_blendshape_highlights

    source = {"rendererPath": "Root/Body", "blendshapes": [
        {"name": "Zero", "currentWeight": 0},
        {"name": "Positive", "currentWeight": 100},
        {"name": "Negative", "currentWeight": -5},
    ]}
    assert active_blendshape_highlights(source) == [{
        "rendererPath": "Root/Body", "blendshapeName": "Positive", "currentWeight": 100,
    }]


def test_driver_scan_surfaces_static_nonzero_state_with_its_own_result_reference():
    scan = {**step({"staticNonZero": [
        {"rendererPath": "Root/Body", "blendshapeName": "Positive", "currentWeight": 100},
        {"rendererPath": "Root/Other", "blendshapeName": "Unlinked", "currentWeight": 40},
    ], "fxClipDrivers": [
        {"rendererPath": "Root/Body", "blendshapeName": "Positive", "sourceIndex": 17},
    ]}), "tool": "vrcforge_scan_blendshape_drivers"}
    scan["resultRead"] = {"resultRef": "result_driver_scan"}
    scan["result"]["avatarPath"] = "Root/Avatar"
    summary = scan_result_summary(scan, sanitize)

    assert summary["fields"]["activeBlendshapeHighlights"] == [
        {"rendererPath": "Root/Body", "blendshapeName": "Positive", "currentWeight": 100,
         "fxClipSourceRefs": [{"resultRef": "result_driver_scan", "sourceIndices": [17], "complete": False}]},
        {"rendererPath": "Root/Other", "blendshapeName": "Unlinked", "currentWeight": 40},
    ]


@pytest.mark.parametrize("large", [False, True])
def test_exact_weight_and_source_geometry_reach_first_native_observation(large):
    padding = {"layers": ["padding" * 650]} if large else {}

    def fields(tool, result):
        scan = {**step({**result, **padding}), "tool": tool}
        observation = observations.native_result_observation(context_assembly.complete_model_information, None, scan)
        summary, _ = json.JSONDecoder().raw_decode(observation["observation"].split("scanSummary=", 1)[1])
        assert len(json.dumps(summary, ensure_ascii=False, separators=(",", ":"))) <= 6000
        assert summary["inlineComplete"] is (not large)
        return summary["fields"]

    targets = [{"blendshapeName": "Exact", "rendererPath": "Body", "currentWeight": 0}]
    groups = [{"rendererPath": "Body", "otherNonZeroCount": 9, "omittedCount": 1,
               "blendshapes": [{"name": f"K{i}", "currentWeight": -i} for i in range(1, 9)]},
              {"rendererPath": "Duplicate", "status": "unknown"}]
    result = fields("vrcforge_scan_blendshapes", {"blendshapeNames": ["Exact"], "blendshapes": targets,
                                                  "otherActiveBlendshapes": groups})
    assert result["blendshapes"] == targets
    assert result["otherActiveBlendshapes"] == groups
    observed = {"selectedAvatar": {"avatarPath": "Room/Item", "scenePath": "Assets/Room.unity",
                                   "globalObjectId": "live-object"},
                "weightSource": "scene_play_state_unknown", "generatedAtUtc": "2026-12-29T07:32:23Z"}
    result = fields("vrcforge_scan_blendshapes", {**observed, "nonZeroOnly": True, "blendshapes": targets})
    assert {key: result[key] for key in observed} == observed
    assert "author_prefab_blendshape_defaults" not in result
    for status, weights in [("measured", [{"name": "Sized", "weight": 0}]), ("source_geometry_unavailable", [])]:
        author = {"rendererPath": "Body", "weights": weights, "sourceSizing": {
            "status": status, "testedShapeCount": 7, "keys": [{"name": w["name"]} for w in weights]}}
        result = fields("vrcforge_scan_fx_animator", {"author_prefab_blendshape_defaults": author})
        assert result["author_prefab_blendshape_defaults"] == author
    result = fields("vrcforge_scan_fx_animator", {"author_prefab_blendshape_defaults": None})
    assert result["author_prefab_blendshape_defaults"] is None


def test_large_exact_receipt_counts_whole_omitted_rows_and_keeps_unknown_total():
    targets = [{"rendererPath": f"Root/Mesh{i}", "blendshapeName": "Exact", "currentWeight": 0} for i in range(150)]
    groups = [{"rendererPath": row["rendererPath"], "status": "unknown"} for row in targets]
    source = {"blendshapeNames": ["Exact"], "blendshapes": targets, "otherActiveBlendshapes": groups}
    scan = {**step(source), "tool": "vrcforge_scan_blendshapes"}
    summary = scan_result_summary(scan, sanitize)
    fields = summary["fields"]
    assert fields["unknownRendererCount"] == 150
    assert len(fields["blendshapes"]) + fields["omittedTargetCount"] == 150
    assert len(fields["otherActiveBlendshapes"]) + fields["omittedRendererCount"] == 150
    assert fields["blendshapes"] == targets[:len(fields["blendshapes"])]
    assert len(json.dumps(summary, ensure_ascii=False, separators=(",", ":"))) <= 6000
