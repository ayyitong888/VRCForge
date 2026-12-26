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
    assert "enum" not in UNITY_READ_TOOL_INPUT_SCHEMAS[tool]["properties"]["boneRegion"]
    observed = []
    result = {"gameObjectPath": mesh, "avatarPath": AVATAR, "boneRegion": f"{AVATAR}/joint/Joint.07",
              "regionVertexCount": 81, "bakedToRestScaleRatio": 0.41, "collapsedVertexRatio": 0.92}
    monkeypatch.setattr(skinning, "load_dashboard_settings", lambda request: SimpleNamespace())

    def core(_settings, name, arguments, *, preserve_tool_error):
        observed.append((name, arguments, preserve_tool_error))
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": result})

    monkeypatch.setattr(skinning, "invoke_unity_mcp", core)
    params = {"gameObjectPath": mesh, "componentIndex": 0, "boneRegion": f"{AVATAR}/joint/Joint.07"}
    response = composition.AGENT_GATEWAY._tools[tool].handler({"projectPath": "D:/Unity/Avatar", **params})
    assert observed == [("vrc_inspect_skinned_mesh_deformation", params, True)]
    assert response == {"ok": True, **result}


def test_approved_focus_is_frozen_and_requires_core_readback(tmp_path, monkeypatch):
    tool = "vrcforge_capture_screenshot"
    schema = EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[tool]["properties"]
    assert "enum" not in schema["focusRegion"] and "focusRendererPath" in schema
    monkeypatch.setattr(results, "DASHBOARD_ARTIFACTS_DIR", tmp_path)
    args = {"avatarPath": AVATAR, "focusRegion": f"{AVATAR}/joint/Segment.01", "focusRendererPath": "Bodice", "angle": "front"}
    prepared, preview = unity_capture.prepare_capture_screenshot_request(args, None)
    call = preview["calls"][0]
    assert call["captureScope"] == "avatar"
    assert {key: call[key] for key in ("focusRegion", "focusRendererPath")} == {
        "focusRegion": f"{AVATAR}/joint/Segment.01", "focusRendererPath": "Bodice",
    }
    camera = {**source_derived_evidence(), "targetPath": AVATAR, "targetSceneValid": True, "targetSceneName": "Scene"}
    payload = {"framingKind": "region_closeup", "focusRegion": f"{AVATAR}/joint/Segment.02", "focusRendererPath": f"{AVATAR}/Bodice"}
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
    payload["focusRegion"] = f"{AVATAR}/joint/Segment.01"
    response = unity_capture.capture_avatar_screenshot_approved_sync(prepared)
    assert response["readbackVerified"] is True
    assert {key: response[key] for key in payload} == payload


@pytest.mark.parametrize("extra", [
    {},
    {"focusRegion": f"{AVATAR}/joint/Segment.01", "captureScope": "avatar"},
], ids=["ordinary", "closeup"])
def test_single_capture_runs_only_its_prepared_core_call(tmp_path, monkeypatch, extra):
    calls = []
    monkeypatch.setattr(results, "DASHBOARD_ARTIFACTS_DIR", tmp_path)
    monkeypatch.setattr(unity_capture, "load_dashboard_settings", lambda request: SimpleNamespace())

    def core(_settings, name, arguments, *, preserve_tool_error):
        calls.append((name, arguments))
        output = Path(arguments["outputPath"])
        output.parent.mkdir(exist_ok=True)
        output.write_bytes(b"test capture")
        payload = {"imagePath": str(output)}
        if "focusRegion" in arguments:
            payload.update(framingKind="region_closeup", focusRegion=arguments["focusRegion"],
                           cameraEvidence={**source_derived_evidence(), "targetPath": AVATAR,
                                           "targetSceneValid": True, "targetSceneName": "Scene"})
        return McpResult(exit_code=0, stdout="", stderr="", payload={"data": payload})

    monkeypatch.setattr(unity_capture, "invoke_unity_mcp", core)
    prepared, preview = unity_capture.prepare_capture_screenshot_request({"avatarPath": AVATAR, **extra}, None)
    call, = preview["calls"]
    retired = {"wardrobeChest": {"orderedLayerRendererPaths": [f"{AVATAR}/Body", f"{AVATAR}/Garment"],
                                 "blendshapeNames": ["Contour x"]}}
    with pytest.raises(ValueError, match="wardrobeChest"):
        unity_capture.prepare_capture_screenshot_request({"avatarPath": AVATAR, **extra, **retired}, None)
    with pytest.raises(ValueError, match="wardrobeChest"):
        unity_capture.capture_avatar_screenshot_approved_sync({**prepared, **retired})
    assert calls == []
    assert "wardrobeChest" not in prepared and "wardrobeChest" not in call
    with pytest.raises(RuntimeError, match="drifted after approval"):
        unity_capture.capture_avatar_screenshot_approved_sync({**prepared, "width": prepared["width"] + 1})
    assert calls == []
    receipt = unity_capture.capture_avatar_screenshot_approved_sync(prepared)
    assert calls == [("vrc_capture_scene_view", call)]
    assert receipt["readbackVerified"] and "wardrobeChestEvidence" not in receipt


@pytest.mark.parametrize("focus", [
    {"focusRegion": f"{AVATAR}/joint/Segment.01", "captureScope": "face"},
    {"focusRendererPath": "Bodice", "framing": "face"},
    {"focusRendererPath": " / "},
])
def test_invalid_focus_cannot_prepare_a_capture(focus):
    with pytest.raises(ValueError, match="Automatic focus requires|must identify a Renderer"):
        unity_capture.prepare_capture_screenshot_request({"avatarPath": AVATAR, **focus}, None)
