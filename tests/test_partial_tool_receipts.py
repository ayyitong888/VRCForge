"""Replay Core failures whose domain payload only supplies some guidance fields."""
import pytest

from agent_tool_result_contract import normalize_agent_tool_result
from backend.common.values import McpResult
from backend.unity import approved_writes, editor
from external_tool_result_contract import build_external_tool_error
from tool_failure_guidance import IncompleteToolReceiptWarning


def core_failure(code, error, data):
    # VRCForgeToolResult.ToStructuredContent copies only authored guidance.
    structured = {"success": False, "code": code, "error": error, "data": data,
                  **{key: data[key] for key in ("what", "why", "next") if key in data}}
    return McpResult(exit_code=1, stdout="", stderr="", payload={"isError": True, "structuredContent": structured})


def projections(raw, *, write):
    yield normalize_agent_tool_result(raw, write=write)
    yield build_external_tool_error(raw_result=raw, operation_kind="write" if write else "read")


def test_property_read_keeps_the_handler_error_and_exact_inspection_call(monkeypatch):
    params = {"gameObjectPath": "Model/Body", "componentType": "Example.Mesh", "propertyPath": "MissingField"}
    route = {"action": "call_tool", "tool": "vrcforge_get_gameobject",
             "arguments": {"projectPath": "Fixture", "gameObjectPath": params["gameObjectPath"]}}
    message = "Get property failed: No field named MissingField on Example.Mesh."
    reply = core_failure("component_property_read_failed", message, {
        **params, "failureLayer": "unity_editor_tool", "failurePhase": "property_read", "next": route,
    })
    monkeypatch.setattr(editor, "load_dashboard_settings", lambda *_: None, raising=False)
    monkeypatch.setattr(editor, "invoke_unity_mcp", lambda *_a, **_kw: reply)
    raw = editor.read_component_property_sync(params)
    for result in projections(raw, write=False):
        assert result["status"] == "failed"
        assert result["what"] == result["errorCode"] == "component_property_read_failed"
        assert result["why"] == message
        assert result["next"] == route


@pytest.mark.parametrize("saved", [True, False])
def test_partial_save_keeps_verified_scene_and_distinguishes_uncertain_asset_write(monkeypatch, saved):
    message = "保存后未能读回同一份已落盘且干净的资产。"
    asset = {"path": "Assets/check.asset", "guid": "a" * 32}
    reply = core_failure("asset_save_unverified", message, {
        "schema": "vrcforge.scene_save.v1", "operation": "scene_save_save", "status": "partial", "ok": False,
        "why": message, "changed": saved, "mutationStarted": True, "sceneSaved": saved, "sceneVerified": True,
        "commitState": "committed" if saved else "unknown", "requestMayHaveCommitted": not saved,
        "readback": {"path": "Assets/Main.unity", "guid": "b" * 32}, "remainingDirtyAssets": [asset],
        "assetSaveErrors": [{**asset, "error": message}], "savedAssets": [],
    })
    monkeypatch.setattr(approved_writes, "load_dashboard_settings", lambda *_: None, raising=False)
    monkeypatch.setattr(approved_writes, "invoke_unity_mcp", lambda *_a, **_kw: reply)
    raw = approved_writes.unity_mcp_write_sync({"toolName": "vrc_scene_save", "arguments": {}})
    for result in projections(raw, write=True):
        assert result["status"] == "partial" and result["errorCode"] == "asset_save_unverified"
        assert result["mutationStarted"] is True and result["committed"] is (True if saved else None)
        assert result["safeToRetry"] is False
        assert result["what"] == raw["summary"] and result["why"] == message
        assert result["next"]["action"] == "follow_instruction"
        assert "read back" in result["next"]["instruction"].lower()


def test_failure_facts_and_alternate_recovery_call_across_wrappers():
    call = {"tool": "inspect_record", "arguments": {"index": 3}}
    raw = {"ok": False, "nextAction": call, "result": {
        "success": False, "code": "record_locked", "why": "Destination is locked.",
        "summary": "One record changed before the operation stopped.",
    }}
    for result in projections(raw, write=False):
        assert result["what"] == raw["result"]["summary"]
        assert result["why"] == raw["result"]["why"]
        assert result["next"] == {"action": "call_tool", **call}


@pytest.mark.parametrize("external", [False, True])
def test_missing_cause_is_still_reported_when_only_a_route_was_provided(external):
    raw = {"ok": False, "next": {"action": "follow_instruction", "instruction": "Read the record."}}
    with pytest.warns(IncompleteToolReceiptWarning, match="why"):
        if external:
            build_external_tool_error(raw_result=raw, operation_kind="read")
        else:
            normalize_agent_tool_result(raw, write=False)
