from dashboard_api_models import ShaderMaterialPlanRequest
from backend.unity import inspection
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from backend.unity import shaders as unity_shaders
from backend.host import composition as dashboard
from dashboard_api_models import ShaderMaterialScanRequest
import backend.unity.results as unity_results
from external_tool_result_contract import build_external_tool_error


FAILURE = {
    "ok": False,
    "error": "Only a managed execution may write assets.",
    "errorCode": "managed_write_required",
    "failureLayer": "unity_core_pre_route",
    "failurePhase": "before_tool_routing",
    "toolRoutingStarted": False,
    "mutationStarted": False,
    "committed": False,
}


@pytest.mark.parametrize("material_ids", [None, ["mat_shirt"]])
def test_actual_scan_request_selects_the_registered_report_read(monkeypatch, tmp_path, material_ids):
    """Cross the Python/C# boundary that rejected the real default scan."""
    seen = {}
    monkeypatch.setattr(unity_results, "build_dashboard_artifact_path", lambda *_: tmp_path / "scan.json")
    def invoke(_settings, _tool, arguments):
        seen.update(arguments)
        return SimpleNamespace(payload={"materials": []})
    monkeypatch.setattr(unity_shaders, "invoke_unity_mcp", invoke)
    unity_shaders.scan_shader_materials_direct(SimpleNamespace(unity_mcp_timeout_seconds=30), "Avatar", material_ids=material_ids)
    from unity_core_test_source import tool_metadata
    from unity_mcp_tool_contract import is_direct_read_call

    modes = tool_metadata("ReadMode", "VRCForgeReadMode")
    assert modes["vrc_scan_avatar_materials"] == "ReportWithoutRefresh"
    assert is_direct_read_call("vrc_scan_avatar_materials", seen)



def test_failed_scan_is_not_persisted_as_an_inventory(monkeypatch, tmp_path):
    path = tmp_path / "scan.json"
    monkeypatch.setattr(unity_results, "build_dashboard_artifact_path", lambda *_: path)
    monkeypatch.setattr(unity_shaders, "invoke_unity_mcp", lambda *_: SimpleNamespace(payload=FAILURE))
    settings = SimpleNamespace(unity_mcp_timeout_seconds=30)
    with pytest.raises(dashboard.UnityMcpError) as failure:
        unity_shaders.scan_shader_materials_direct(settings, "Avatar")
    assert failure.value.cause_code == "managed_write_required"
    assert failure.value.raw_result == FAILURE
    assert settings.unity_mcp_timeout_seconds == 30
    assert not path.exists()


def test_scan_failure_survives_http_and_external_tool_projection(monkeypatch, tmp_path):
    monkeypatch.setattr(unity_shaders, "load_dashboard_settings", lambda _: SimpleNamespace(unity_mcp_timeout_seconds=30))
    monkeypatch.setattr(unity_results, "build_dashboard_artifact_path", lambda *_: tmp_path / "scan.json")
    monkeypatch.setattr(unity_shaders, "invoke_unity_mcp", lambda *_: SimpleNamespace(payload=FAILURE))
    with pytest.raises(HTTPException) as failure:
        dashboard.SHADER_VISION_PROTECTION.scan_shader_materials(
            ShaderMaterialScanRequest(avatar_path="Avatar")
        )
    error = build_external_tool_error(exception=failure.value, operation_kind="read")
    assert error["errorCode"] == "managed_write_required"
    assert error["failureLayer"] == "unity_core_pre_route"
    assert error["mutationStarted"] is False
    assert error["rawResult"] == FAILURE


def test_failed_supplied_inventory_never_reaches_planner_or_history(monkeypatch):
    monkeypatch.setattr(unity_shaders, "load_dashboard_settings", lambda _: SimpleNamespace())
    planner, history = Mock(), Mock()
    monkeypatch.setattr(unity_shaders, "create_material_tuning_plan", planner)
    monkeypatch.setattr(unity_shaders, "save_shader_tuning_history_record", history)
    with pytest.raises(HTTPException):
        dashboard.SHADER_VISION_PROTECTION.generate_shader_material_plan(
            ShaderMaterialPlanRequest(
                avatar_path="Avatar", instruction="Add dissolve", inventory=FAILURE,
            )
        )
    planner.assert_not_called()
    history.assert_not_called()


def test_plan_validation_rejects_failed_inventory_instead_of_skipping_all_changes():
    with pytest.raises(dashboard.UnityMcpError):
        unity_shaders.validate_shader_material_tuning_plan({"changes": []}, FAILURE)


def test_animation_key_limit_reaches_core(monkeypatch):
    scan = Mock(return_value={"ok": True})
    monkeypatch.setattr(inspection, "run_unity_artifact_scan_sync", scan)
    inspection.scan_animation_bindings_sync({"clipPaths": ["Assets/Test.anim"], "maxKeysPerBinding": 17})
    assert scan.call_args.args[3]["maxKeysPerBinding"] == 17
