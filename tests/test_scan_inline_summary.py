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
