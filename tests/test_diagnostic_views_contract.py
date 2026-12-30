"""Exercise the public request, frame registry and provider transport together."""
import base64
import hashlib
import io
import json
from functools import partial
from types import SimpleNamespace

import pytest
from PIL import Image

from backend.context.resources import read_native_tool_image_resource
from backend.tools.argument_validation import tool_argument_validator
from unity_read_input_schemas import UNITY_READ_TOOL_INPUT_SCHEMAS
from backend.unity import diagnostics
from mcp_resource_registry import McpResourceRegistry
from native_tool_images import collect_tool_images
from responses_native_protocol import _responses_content


@pytest.mark.parametrize(("width", "columns"), [(640, [3]), (960, [2, 1])])
def test_portrait_camera_contract_and_native_sheets(tmp_path, monkeypatch, width, columns):
    args = {"projectPath": str(tmp_path), "avatarPath": "Avatar", "width": width, "height": 1280}
    schema = tool_argument_validator(UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_capture_views"])
    assert schema.is_valid(args) and schema.is_valid({**args, "height": 2048})
    assert not schema.is_valid({**args, "width": 2049})
    view = {"position": [0, 0, 1], "target": [0, 0, 0], "fieldOfView": 35}
    assert schema.is_valid({**args, "views": [view]})
    assert not schema.is_valid({**args, "views": [{**view, "fieldOfView": 180}]})
    job = "f" * 32
    root = tmp_path / "runtime-observations" / job
    root.mkdir(parents=True)
    frames = []
    for i, label in enumerate(("full", "upper", "lower")):
        path = root / f"{i:03d}.png"
        Image.new("RGB", (width, 1280), (i * 60, 100, 200)).save(path)
        frames.append({"sampleIndex": 0, "viewIndex": i, "viewRegion": label, "unityFrame": 14,
                       "projectionVerified": True, "includesFeet": label == "lower", "actualElapsedSeconds": 0,
                       "imagePath": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()})
    receipt = dict(jobId=job, avatarPath="Avatar", scenePath="Assets/Review.unity", frames=frames,
                   width=width, height=1280, truncated=False)

    def invoke(_settings, tool, arguments, **kwargs):
        assert tool == "vrc_capture_views"
        assert arguments == {"avatarPath": "Avatar", "width": width, "height": 1280}
        return SimpleNamespace(exit_code=0, payload=receipt.copy())

    registry = McpResourceRegistry(tmp_path / "registry")
    registry.context.set("runtime:review")
    monkeypatch.setattr(diagnostics, "invoke_unity_mcp", invoke)
    monkeypatch.setattr(diagnostics, "core_artifact_root", lambda: tmp_path)
    monkeypatch.setattr(diagnostics, "build_agent_connection_request", lambda _: {})
    monkeypatch.setattr(diagnostics, "observation", SimpleNamespace(
        load_dashboard_settings=lambda _: {}, resource_registry=registry))
    monkeypatch.setattr(diagnostics, "results", SimpleNamespace(DASHBOARD_ARTIFACTS_DIR=tmp_path / "app"))
    with registry.project_context(tmp_path):
        result = diagnostics.invoke("capture_views", args)
        step = {"tool": "vrcforge_capture_views", "status": "executed", "result": result}
        reader = partial(read_native_tool_image_resource, SimpleNamespace(context=registry.context, registry=registry))
        parts = collect_tool_images([step], reader, str(tmp_path))
    assert result["capturedCount"] == 3 and len(parts) == 2 * len(columns)
    labels = [item["viewRegion"] for label in parts[::2]
              for item in json.loads(label["text"].partition(": ")[2])["views"]]
    assert labels == ["full", "upper", "lower"]
    pixels = []
    for count, image in zip(columns, _responses_content(parts)[1::2], strict=True):
        assert image["type"] == "input_image" and image["detail"] == "high"
        with Image.open(io.BytesIO(base64.b64decode(image["image_url"].split(",")[1]))) as stitched:
            assert stitched.size == (width * count, 1280)
            pixels.extend(stitched.getpixel((i * width + width // 2, 640)) for i in range(count))
    assert len(pixels) == 3
    for i, pixel in enumerate(pixels):
        assert pixel == pytest.approx((i * 60, 100, 200), abs=4)
    frames.pop()
    with pytest.raises(ValueError, match="triptych"):
        diagnostics.invoke("capture_views", args)


def test_two_portraits_share_one_square_sheet():
    from backend.context.observation_sheets import groups

    result = {"schema": "vrcforge.scene_observation.v1", "scenePath": "Assets/Review.unity",
              "width": 512, "height": 1024, "frames": [{"sampleIndex": 0, "viewIndex": i} for i in range(2)]}
    [sheet] = groups(result, 4)
    assert sheet["columns"] == len(sheet["cells"]) == 2
