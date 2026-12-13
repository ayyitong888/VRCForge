from unittest.mock import Mock

from backend.unity import editor as unity_editor, scene as unity_scene, shaders as unity_shaders
import dashboard_server  # Bind the Unity services used by the scan.
from dashboard_api_models import ShaderMaterialScanRequest


def test_exact_renderer_material_slots_include_nulls_and_reuse_shader_read(monkeypatch):
    monkeypatch.setattr(unity_scene, "get_gameobject_sync", lambda params: {
        "ok": True,
        "gameObjectPath": params["gameObjectPath"],
        "componentIdentities": [{"type": "UnityEngine.SkinnedMeshRenderer", "componentIndex": 0}],
    })
    read = Mock(return_value={
        "ok": True,
        "propertyValue": [{"name": "Face", "assetPath": "Assets/Face.mat"}, None,
                          {"name": "Embedded", "assetPath": "Assets/Body.fbx", "renderMode": "Transparent"}],
        "valueItemCount": 3,
    })
    shader = Mock(return_value={"shaderName": "Hidden/lilToonOutline", "renderMode": "Cutout"})
    monkeypatch.setattr(unity_editor, "read_component_property_sync", read)
    monkeypatch.setattr(unity_editor, "inspect_material_properties_sync", shader)

    result = unity_shaders.scan_shader_materials_sync(ShaderMaterialScanRequest(
        projectPath="project", avatarPath="Avatar", rendererPaths=["Avatar/Face", "Avatar/Body"]))
    assert result["ok"]
    assert result["nullSlotCount"] == 2
    assert result["slotsRead"] == 6
    assert result["renderers"][0]["slots"] == [
        {"slotIndex": 0, "materialName": "Face", "materialAssetPath": "Assets/Face.mat", "shaderName": "Hidden/lilToonOutline", "renderMode": "Cutout"},
        {"slotIndex": 1, "materialName": None},
        {"slotIndex": 2, "materialName": "Embedded", "materialAssetPath": "Assets/Body.fbx",
         "renderMode": "Transparent", "shaderReadStatus": "unsupported_asset"},
    ]
    assert read.call_count == 2
    assert all(call.args[0]["propertyPath"] == "sharedMaterials" for call in read.call_args_list)
    shader.assert_called_once_with({"projectPath": "project", "materialAssetPath": "Assets/Face.mat", "limit": 1})
