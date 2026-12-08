from material_texture_assignment import TOOL_NAME as MATERIAL_TEXTURE_ASSIGNMENT_TOOL
from material_shader_assignment import TOOL_NAME as MATERIAL_SHADER_ASSIGNMENT_TOOL
from backend.unity import approved_writes, checkpoint_footprint, checkpoint_io
from types import SimpleNamespace
import pytest
from backend.common import values as backend_values
from backend.host import composition as server


@pytest.mark.parametrize("mutation_started", [None, False, True])
def test_material_checkpoint_preserves_real_core_rejection(tmp_path, monkeypatch, mutation_started):
    args = {"projectPath": str(tmp_path), "toolName": MATERIAL_TEXTURE_ASSIGNMENT_TOOL,
            "arguments": {"materialAssetPath": "Assets/Clothes.mat"}}
    monkeypatch.setattr(approved_writes, "prepare_unity_mcp_write_request", lambda *_: pytest.fail("checkpoint cannot refresh the approved preview"))
    monkeypatch.setattr(checkpoint_footprint, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(checkpoint_footprint, "build_agent_connection_request", lambda *_: {})
    payload = {"isError": True, "structuredContent": {"success": False,
               "code": "safety_control_not_allowed", "error": "The App safety-control tool is not allowed."}}
    if mutation_started is not None:
        payload["structuredContent"]["data"] = {"mutationStarted": mutation_started}
    monkeypatch.setattr(checkpoint_footprint, "invoke_unity_mcp", lambda *a, **kw: backend_values.McpResult(
        exit_code=1, stdout="", stderr="", payload=payload))
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, args)
    assert result["ok"] is False
    assert result["code"] == "safety_control_not_allowed"
    assert result["error"] == "The App safety-control tool is not allowed."
    assert result["mutationStarted"] is mutation_started


@pytest.mark.parametrize("valid", [True, False])
def test_single_material_checkpoint_captures_readonly_baseline(tmp_path, monkeypatch, valid):
    path = "Assets/Clothes.mat"
    arguments = {"projectPath": str(tmp_path), "toolName": MATERIAL_TEXTURE_ASSIGNMENT_TOOL,
                 "arguments": {"materialAssetPath": path, "propertyName": "_MainTex"}}
    monkeypatch.setattr(approved_writes, "prepare_unity_mcp_write_request", lambda *_: pytest.fail("checkpoint cannot refresh the approved preview"))
    monkeypatch.setattr(checkpoint_footprint, "load_dashboard_settings", lambda *_: SimpleNamespace())
    monkeypatch.setattr(checkpoint_footprint, "build_agent_connection_request", lambda *_: {})
    monkeypatch.setattr(checkpoint_io, "prepare_unity_checkpoint_sync", lambda *_: pytest.fail("must not save unrelated dirty assets"))
    calls = []
    monkeypatch.setattr(checkpoint_footprint, "invoke_unity_mcp", lambda settings, tool, params, **kw: calls.append((tool, params, kw)) or object())
    baseline = [{"assetPath": path if valid else "Assets/Other.mat", "assetGuid": "a" * 32, "serializedState": {}}]
    monkeypatch.setattr(checkpoint_io, "normalize_unity_checkpoint_result", lambda *_: {"ok": True, "assetBaseline": baseline})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, arguments)
    assert len(calls) == 1
    assert calls[0][0] == "vrc_prepare_checkpoint"
    assert calls[0][1] == {"projectPath": str(tmp_path), "checkpointAssetPaths": [path], "materialBaselineOnly": True}
    assert result["ok"] is valid
    assert result.get("assetBaselineRequired") is (True if valid else None)

@pytest.mark.parametrize("tool", [MATERIAL_TEXTURE_ASSIGNMENT_TOOL, MATERIAL_SHADER_ASSIGNMENT_TOOL])
@pytest.mark.parametrize("mode", ["batch128", "duplicates", "renderer", "missing", "traversal"])
def test_material_checkpoint_exact_footprint(tmp_path, monkeypatch, tool, mode):
    expected = [f"Assets/M{i:03}.mat" for i in range(128)] if mode == "batch128" else ["Assets/One.mat"]
    nested = {"assignments": [{"materialAssetPath": p} for p in expected]}
    if mode == "duplicates": nested["assignments"] *= 3
    if mode == "renderer": nested = {"rendererPath": "Avatar/Clothes", "expectedMaterialAssetPath": expected[0]}
    if mode == "missing": nested = {"rendererPath": "Avatar/Clothes"}
    if mode == "traversal": nested = {"materialAssetPath": "Assets/../One.mat"}
    args = {"projectPath": str(tmp_path), "toolName": tool, "arguments": nested}
    monkeypatch.setattr(approved_writes, "prepare_unity_mcp_write_request", lambda *_: pytest.fail("checkpoint cannot refresh the approved preview"))
    monkeypatch.setattr(checkpoint_footprint, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(checkpoint_footprint, "build_agent_connection_request", lambda *_: {})
    calls = []
    monkeypatch.setattr(checkpoint_footprint, "invoke_unity_mcp", lambda settings, tool, params, **kw: calls.append(params) or object())
    monkeypatch.setattr(checkpoint_io, "normalize_unity_checkpoint_result", lambda *_: {"ok": True, "assetBaseline": [{"assetPath": p} for p in expected]})
    result = checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path, args)
    if mode in {"missing", "traversal"}:
        assert result["ok"] is False
        assert calls == []
    else:
        assert result["assetBaselineRequired"] is True
        assert calls[0]["checkpointAssetPaths"] == expected
