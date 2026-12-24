from __future__ import annotations

from test_unity_mcp_core_policy import _declared_core_commands

import re
from pathlib import Path

from backend.unity import animation as unity_animation
from backend.common import values as backend_values
from unity_mcp_tool_contract import (
    EXPECTED_TOOL_COUNT,
    EXPECTED_TOOL_NAMES,
    PLANNING_TOOL_NAMES,
    READ_ONLY_TOOL_NAMES,
    is_direct_read_call,
)
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS


ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "Assets/VRCForge/Editor/SceneReferenceDiagnostics.cs"
AVATAR_MENU = ROOT / "Assets/VRCForge/Editor/Avatar/UnityAvatarReferenceDiagnostics.cs"
CONTRACT = ROOT / "Assets/VRCForge/Editor/MCP/VRCForgeMcpToolContract.cs"


def test_avatar_reference_diagnostics_are_an_exact_read_only_planning_tool() -> None:
    name = "vrc_scan_avatar_reference_diagnostics"
    source = TOOL.read_text(encoding="utf-8")
    contract = CONTRACT.read_text(encoding="utf-8")
    schema = UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_scan_avatar_reference_diagnostics"]

    assert name in EXPECTED_TOOL_NAMES
    assert name in READ_ONLY_TOOL_NAMES
    assert name in PLANNING_TOOL_NAMES
    assert EXPECTED_TOOL_COUNT == len(EXPECTED_TOOL_NAMES)
    assert _declared_core_commands()[name] == ("VRCForge.Editor.SceneReferenceDiagnostics", "ReadOnly")
    assert is_direct_read_call(name, {"avatarPath": "Avatar"})
    assert is_direct_read_call(name, {})
    assert schema["required"] == []
    assert {"projectPath", "gameObjectPath", "scenePath", "avatarPath"} <= schema["properties"].keys()
    assert schema["additionalProperties"] is False


def test_diagnostic_reports_only_unity_marked_missing_references_and_covers_inactive_children() -> None:
    source = TOOL.read_text(encoding="utf-8")
    assert "GetComponentsInChildren<Transform>(true)" in source
    assert "GameObjectUtility.GetMonoBehavioursWithMissingScriptCount(gameObject)" in source
    assert "property.objectReferenceValue != null" in source
    assert "property.objectReferenceInstanceIDValue == 0" in source
    assert 'kind = "serialized_missing_object_reference"' in source
    assert 'kind = "missing_script_component"' in source
    assert 'proofStatus = unresolved.Count == 0 ? "complete" : "indeterminate"' in source
    assert "mutat" in source.lower()
    assert "RemoveMonoBehavioursWithMissingScript" not in source
    assert "AssetDatabase.DeleteAsset" not in source


def test_menu_parameter_comparison_is_evidence_not_a_sdk_builtin_verdict() -> None:
    source = AVATAR_MENU.read_text(encoding="utf-8")
    assert "return SceneReferenceDiagnostics.HandleCommand(@params);" in source
    assert "new SerializedObject" not in source
    assert "GetMonoBehavioursWithMissingScriptCount" not in source
    assert "AvatarControlScanner.HandleCommand" in source
    assert 'source"], "menu_control"' in source
    assert 'payload["expressionParameterNames"] as JArray' in source
    assert "explicitlyDeclaredInExpressionParameters" in source
    assert "may be an SDK built-in" in source
    assert "SDK built-in" in source


def test_python_reference_diagnostic_forwards_object_or_scene_scope(monkeypatch) -> None:
    calls = []
    monkeypatch.setattr(unity_animation, "build_agent_connection_request", lambda params: params)
    monkeypatch.setattr(unity_animation, "load_dashboard_settings", lambda _request: "settings", raising=False)
    monkeypatch.setattr(
        unity_animation,
        "invoke_unity_mcp",
        lambda settings, name, params: calls.append((settings, name, params)) or {"payload": {"ok": True}},
    )
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda result: result["payload"])

    result = unity_animation.scan_avatar_reference_diagnostics_sync({"projectPath": "World", "scenePath": "Assets/World.unity"})

    assert result == {"ok": True}
    assert calls == [("settings", "vrc_scan_avatar_reference_diagnostics", {"scenePath": "Assets/World.unity"})]
