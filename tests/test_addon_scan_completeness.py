from dataclasses import replace
from backend.unity import inspection
import pytest
from backend.common import values as backend_values
from backend.host import composition as dashboard


@pytest.mark.parametrize("framework", ["modular_avatar", "vrcfury"])
@pytest.mark.parametrize("truncated", [True, False, None])
def test_addon_scan_preserves_actual_core_completeness(monkeypatch, framework, truncated):
    payload={"items":[], "summary":{}}
    if truncated is not None:
        payload["summary"]["truncated"]=truncated
    addon_inspection = replace(dashboard.ADDON_INSPECTION, detect_package=lambda *_: {"installed": False},
                               emit_log=lambda *_: None)
    monkeypatch.setattr(dashboard, "ADDON_INSPECTION", addon_inspection)
    monkeypatch.setattr(inspection,"load_dashboard_settings",lambda *_:object())
    monkeypatch.setattr(inspection,"invoke_unity_mcp",lambda *_:payload)
    monkeypatch.setattr(backend_values,"extract_tool_result_payload",lambda x:x)
    result = dashboard.AGENT_GATEWAY._tools[f"vrcforge_scan_{framework}"].handler({})
    state=result["unity"]
    assert state["truncated"] is truncated
    assert state["complete"] is (truncated is False)
    assert state["missingMatchProvesAbsence"] is (truncated is False)
    if truncated is not False:
        assert "incomplete" in result["summary"]


@pytest.mark.parametrize("payload", [{"ok":False,"error":"Core unavailable"}, {"items":None}, {}])
def test_addon_invalid_scan_is_not_successful_empty_scan(monkeypatch,payload):
    addon_inspection = replace(dashboard.ADDON_INSPECTION, detect_package=lambda *_: {"installed": False},
                               emit_log=lambda *_: None)
    monkeypatch.setattr(dashboard, "ADDON_INSPECTION", addon_inspection)
    monkeypatch.setattr(inspection,"load_dashboard_settings",lambda *_:object())
    monkeypatch.setattr(inspection,"invoke_unity_mcp",lambda *_:payload)
    monkeypatch.setattr(backend_values,"extract_tool_result_payload",lambda x:x)
    result = dashboard.AGENT_GATEWAY._tools["vrcforge_scan_modular_avatar"].handler({})
    assert result["unity"]["scanned"] is False
    assert result["unity"]["complete"] is False
    assert result["unity"]["missingMatchProvesAbsence"] is False
