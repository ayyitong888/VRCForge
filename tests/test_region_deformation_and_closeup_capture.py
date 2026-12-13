from pathlib import Path
from types import SimpleNamespace

import pytest

from backend.common.values import McpResult
from backend.host import composition
from backend.unity import capture as unity_capture, results, skinning
from tests.test_camera_target_evidence import source_derived_evidence
from tests.test_todo_dual_gates_and_epoch import AVATAR
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS


def test_regional_deformation_reaches_the_registered_core_adapter(monkeypatch):
    tool = "vrcforge_inspect_skinned_mesh_deformation"
    mesh = f"{AVATAR}/Body"
    assert "forearm_left" in UNITY_READ_TOOL_INPUT_SCHEMAS[tool]["properties"]["boneRegion"]["enum"]
    observed = []
    result = {"gameObjectPath": mesh, "avatarPath": AVATAR, "boneRegion": "forearm_left",
              "regionVertexCount": 81, "bakedToRestScaleRatio": 0.41, "collapsedVertexRatio": 0.92}
    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda request: SimpleNamespace())

    def core(_settings, name, arguments, *, preserve_tool_error):
        observed.append((name, arguments, preserve_tool_error))
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": result})

    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    params = {"gameObjectPath": mesh, "componentIndex": 0, "boneRegion": "forearm_left"}
    response = composition.AGENT_GATEWAY._tools[tool].handler({"projectPath": "D:/Unity/Avatar", **params})
    assert observed == [("vrc_inspect_skinned_mesh_deformation", params, True)]
    assert response == {"ok": True, **result}


def test_approved_focus_is_frozen_and_requires_core_readback(tmp_path, monkeypatch):
    tool = "vrcforge_capture_screenshot"
    schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[tool]["properties"]
    assert "chest" in schema["focusRegion"]["enum"] and "focusRendererPath" in schema
    monkeypatch.setattr(results, "DASHBOARD_ARTIFACTS_DIR", tmp_path)
    args = {"avatarPath": AVATAR, "focusRegion": "chest", "focusRendererPath": "Bodice", "angle": "front"}
    prepared, preview = unity_capture.prepare_capture_screenshot_request(args, None)
    call = preview["calls"][0]
    assert call["captureScope"] == "avatar"
    assert {key: call[key] for key in ("focusRegion", "focusRendererPath")} == {
        "focusRegion": "chest", "focusRendererPath": "Bodice",
    }
    camera = {**source_derived_evidence(), "targetPath": AVATAR, "targetSceneValid": True, "targetSceneName": "Scene"}
    payload = {"framingKind": "region_closeup", "focusRegion": "waist_hip", "focusRendererPath": f"{AVATAR}/Bodice"}
    monkeypatch.setattr(unity_capture, "load_dashboard_settings", lambda request: SimpleNamespace())

    def core(_settings, name, arguments, *, preserve_tool_error):
        assert name == "vrc_capture_scene_view" and arguments == call and preserve_tool_error
        output = Path(arguments["outputPath"])
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"test capture")
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": {
            "imagePath": str(output), "cameraEvidence": camera, **payload,
        }})

    monkeypatch.setattr(unity_capture, "invoke_unity_mcp", core)
    with pytest.raises(RuntimeError, match="did not verify the approved close-up focus"):
        unity_capture.capture_avatar_screenshot_approved_sync(prepared)
    payload["focusRegion"] = "chest"
    response = unity_capture.capture_avatar_screenshot_approved_sync(prepared)
    assert response["readbackVerified"] is True
    assert {key: response[key] for key in payload} == payload
