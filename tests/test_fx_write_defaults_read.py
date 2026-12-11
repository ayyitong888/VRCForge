import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import pytest

from backend.unity import inspection
from agent_tool_result_reader import scan_result_summary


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
