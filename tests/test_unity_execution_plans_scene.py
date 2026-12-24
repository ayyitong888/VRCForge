from unity_execution_plans_scene import build_ensure_animator_state_request
from pathlib import Path

import pytest

from backend.common import values as backend_values
from backend.unity import scene as unity_scene
from backend.host import composition
from unity_execution_plans_scene import build_scene_execution_plan


@pytest.mark.parametrize(("target", "arguments", "expected"), [
    ("vrcforge_gesture_manager_enter_play_mode", {"avatar_path": "Root/Avatar"}, ("vrc_gesture_manager_enter_play_mode", {"avatarPath": "Root/Avatar"})),
    ("vrcforge_gesture_manager_set_parameter", {"avatar_path": "Root/Avatar", "parameter_name": "VelocityZ", "value": 2.5}, ("vrc_gesture_manager_set_parameter", {"avatarPath": "Root/Avatar", "parameterName": "VelocityZ", "value": 2.5})),
    ("vrcforge_select_scene_object", {"object_path": "Root/Avatar"}, ("vrc_select_scene_object", {"gameObjectPath": "Root/Avatar"})),
    ("vrcforge_set_play_mode", {"is_playing": True}, ("vrc_set_play_mode", {"isPlaying": True})),
    ("vrcforge_add_component", {"objectPath": "Root", "componentType": "Box"}, ("vrc_add_component", {"gameObjectPath": "Root", "componentType": "Box", "preview": False})),
    ("vrcforge_remove_component", {"game_object_path": "Root", "component_type": "Box", "component_index": "2"}, ("vrc_remove_component", {"gameObjectPath": "Root", "componentType": "Box", "componentIndex": 2, "preview": False})),
    ("vrcforge_set_property", {"gameObjectPath": "Root", "componentType": "Box", "property_path": "size.x", "value": 3}, ("vrc_set_property", {"gameObjectPath": "Root", "componentType": "Box", "propertyPath": "size.x", "componentIndex": 0, "preview": False, "value": 3})),
    ("vrcforge_create_gameobject", {"name": " Child ", "parent_path": "Root"}, ("vrc_create_gameobject", {"name": "Child", "parentPath": "Root", "preview": False})),
    ("vrcforge_rename_gameobject", {"objectPath": "Root", "new_name": "New"}, ("vrc_rename_gameobject", {"gameObjectPath": "Root", "newName": "New", "preview": False})),
    ("vrcforge_reparent_gameobject", {"gameObjectPath": "A", "new_parent_path": "B", "worldPositionStays": False}, ("vrc_reparent_gameobject", {"gameObjectPath": "A", "newParentPath": "B", "worldPositionStays": False, "preview": False})),
    ("vrcforge_delete_gameobject", {"gameObjectPath": "A"}, ("vrc_delete_gameobject", {"gameObjectPath": "A", "globalObjectId": "", "preview": False})),
    ("vrcforge_delete_gameobject", {"globalObjectId": "GlobalObjectId_V1-test"}, ("vrc_delete_gameobject", {"gameObjectPath": "", "globalObjectId": "GlobalObjectId_V1-test", "preview": False})),
    ("vrcforge_set_gameobject_active", {"object_path": "A", "isActive": False}, ("vrc_set_gameobject_active", {"gameObjectPath": "A", "active": False, "preview": False})),
    ("vrcforge_instantiate_prefab", {"asset_path": "Assets/X.prefab", "world_position_stays": False}, ("vrc_instantiate_prefab", {"assetPath": "Assets/X.prefab", "guid": "", "parentPath": "", "name": "", "worldPositionStays": False, "preview": False})),
    ("vrcforge_duplicate_scene_object", {"projectPath": "D:/Project", "sourceScenePath": "Assets/A.unity", "sourceObjectPath": "Avatar/Body", "targetParentScenePath": "Assets/A.unity", "targetParentPath": "Avatar", "targetName": "BodyCopy", "preserveWorldTransform": True}, ("vrc_duplicate_scene_object", {"sourceScenePath": "Assets/A.unity", "sourceObjectPath": "Avatar/Body", "targetParentScenePath": "Assets/A.unity", "targetParentPath": "Avatar", "targetName": "BodyCopy", "preserveWorldTransform": True, "preview": False, "saveScene": False, "overwrite": False})),
    ("vrcforge_unpack_prefab", {"gameObjectPath": "A"}, ("vrc_unpack_prefab", {"gameObjectPath": "A", "mode": "completely", "preview": False})),
    ("vrcforge_toggle_scene_object", {"object_path": "A", "active": True}, ("vrc_toggle_scene_object", {"objectPath": "A", "active": True, "saveAssets": False})),
    ("vrcforge_toggle_scene_object", {"object_path": "A", "active": False, "saveAssets": False}, ("vrc_toggle_scene_object", {"objectPath": "A", "active": False, "saveAssets": False})),
])
def test_scene_handler_argument_projection(target, arguments, expected):
    assert build_scene_execution_plan(target, arguments) == [expected]


@pytest.mark.parametrize(("operation", "extra"), [
    ("add_component", {"componentType": "UnityEngine.CanvasGroup"}),
    ("remove_component", {"componentType": "UnityEngine.CanvasGroup", "componentIndex": 1}),
    ("rename_gameobject", {"newName": "NewName"}),
    ("set_gameobject_active", {"active": False}),
    ("reparent_gameobject", {"newParentGlobalObjectId": "parent-id", "newParentScenePath": "Assets/Main.unity"}),
])
def test_scene_write_contract_carries_exact_ids_in_direct_and_approved_calls(monkeypatch, operation, extra):
    from jsonschema import validate
    from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS

    target = "vrcforge_" + operation
    parameters = {"projectPath": "D:/Project", "scenePath": "Assets/Main.unity", "globalObjectId": "object-id", **extra}
    validate(parameters, EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS[target])
    expected = build_scene_execution_plan(target, parameters)
    assert expected[0][1]["globalObjectId"] == "object-id"
    assert expected[0][1]["scenePath"] == "Assets/Main.unity"
    if operation == "reparent_gameobject":
        assert expected[0][1]["newParentGlobalObjectId"] == "parent-id"
        assert expected[0][1]["newParentScenePath"] == "Assets/Main.unity"
    calls = []
    monkeypatch.setattr(unity_scene, "invoke_unity_mcp", lambda _settings, name, args, **_: calls.append((name, args)) or {})
    monkeypatch.setattr(backend_values, "extract_tool_result_payload", lambda result: result)
    monkeypatch.setattr(unity_scene, "load_dashboard_settings", lambda *_: {})
    monkeypatch.setattr(unity_scene, "emit_log", lambda *_: None)
    composition.AGENT_GATEWAY._write_handlers[target].handler(parameters)
    assert calls == expected


def test_set_property_projects_serialized_property_path_and_rejects_ambiguity():
    call = build_scene_execution_plan("vrcforge_set_property", {
        "gameObjectPath": "Root", "componentType": "Example",
        "serializedPropertyPath": "settings.entries.Array.data[2].weight", "value": 0.5,
    })[0]
    assert call[1]["serializedPropertyPath"] == "settings.entries.Array.data[2].weight"
    assert "propertyPath" not in call[1]
    for args in (
        {"gameObjectPath": "Root", "componentType": "Example", "value": 0},
        {"gameObjectPath": "Root", "componentType": "Example", "propertyPath": "enabled", "serializedPropertyPath": "enabled", "value": 0},
    ):
        with pytest.raises(ValueError, match="exactly one"):
            build_scene_execution_plan("vrcforge_set_property", args)


def test_ensure_animator_state_freezes_time_parameter_fields() -> None:
    plan = build_scene_execution_plan(
        "vrcforge_ensure_animator_state",
        {
            "avatarPath": "SampleAvatar_Alt",
            "layerName": "SampleFT_LeftEye",
            "stateName": "Continuous",
            "parameterName": "v2/EyeLidLeft",
            "parameterType": "Float",
            "conditionMode": "Greater",
            "threshold": -1,
            "writeDefaults": True,
            "timeParameterActive": True,
            "timeParameter": "v2/EyeLidLeft",
            "assetDir": "Assets/SampleAvatar/FaceTracking/Controllers",
        },
    )
    assert plan == [
        (
            "vrc_ensure_animator_state",
            {
                "avatarPath": "SampleAvatar_Alt",
                "layerName": "SampleFT_LeftEye",
                "stateName": "Continuous",
                "parameterName": "v2/EyeLidLeft",
                "parameterType": "Float",
                "conditionMode": "Greater",
                "threshold": -1,
                "writeDefaults": True,
                "timeParameterActive": True,
                "timeParameter": "v2/EyeLidLeft",
                "assetDir": "Assets/SampleAvatar/FaceTracking/Controllers",
                "preview": False,
            },
        )
    ]
    assert plan[0][1] == build_ensure_animator_state_request(
        {
            "avatarPath": "SampleAvatar_Alt",
            "layerName": "SampleFT_LeftEye",
            "stateName": "Continuous",
            "parameterName": "v2/EyeLidLeft",
            "parameterType": "Float",
            "conditionMode": "Greater",
            "threshold": -1,
            "writeDefaults": True,
            "timeParameterActive": True,
            "timeParameter": "v2/EyeLidLeft",
            "assetDir": "Assets/SampleAvatar/FaceTracking/Controllers",
        },
        False,
    )


def test_ensure_animator_state_preserves_explicit_controller_path():
    request = build_ensure_animator_state_request(
        {"controller_path": "Assets/World/Doors.controller", "layer_name": "Door", "state_name": "Open", "parameter_name": "Opened"},
        True,
    )
    assert request["controllerPath"] == "Assets/World/Doors.controller"
    assert "avatarPath" in request and request["avatarPath"] == ""


def test_expression_builders_preserve_aliases_defaults_and_non_preview():
    tool, args = build_scene_execution_plan("vrcforge_ensure_expression_parameter", {"avatar_path": "A", "parameter_name": "P", "value_type": "", "default_value": "2.5", "saved": "off", "network_synced": "yes", "asset_dir": "Assets/G"})[0]
    assert (tool, args) == ("vrc_ensure_expression_parameter", {"avatarPath": "A", "parameterName": "P", "valueType": "Int", "defaultValue": 2.5, "saved": False, "networkSynced": True, "preview": False, "assetDir": "Assets/G"})
    tool, args = build_scene_execution_plan("vrcforge_ensure_animator_state", {"avatarPath": "A", "layerName": "FX", "stateName": "On", "parameterName": "P", "write_defaults": "false"})[0]
    assert tool == "vrc_ensure_animator_state"
    assert args["preview"] is False and args["writeDefaults"] is False and args["parameterType"] == "Int"


def test_ensure_animator_state_execution_plan_keeps_write_defaults_omitted():
    args = {"avatarPath": "Avatar", "layerName": "FX", "stateName": "On", "parameterName": "P"}
    _, request = build_scene_execution_plan("vrcforge_ensure_animator_state", args)[0]
    assert "writeDefaults" not in request


@pytest.mark.parametrize("target,tool", [
    ("vrcforge_write_avatar_descriptor", "vrc_write_avatar_descriptor"),
    ("vrcforge_write_animation_curve", "vrc_write_animation_curve"),
    ("vrcforge_manage_expression_parameters", "vrc_manage_expression_parameters"),
    ("vrcforge_manage_expression_menu", "vrc_manage_expression_menu"),
    ("vrcforge_manage_fx_animator", "vrc_manage_fx_animator"),
])
def test_avatar_primitive_builders_copy_canonical_or_alias_and_force_non_preview(target, tool):
    result_tool, args = build_scene_execution_plan(target, {"avatar_path": "A", "property_name": "m_Value", "preview": True})[0]
    assert result_tool == tool
    assert args == {"avatarPath": "A", "propertyName": "m_Value", "preview": False}


def test_avatar_descriptor_projection_preserves_eye_look_source_avatar():
    result_tool, args = build_scene_execution_plan(
        "vrcforge_write_avatar_descriptor",
        {
            "avatar_path": "FinalAvatar",
            "eye_look_settings_source_avatar_path": "SapphyAttachment",
            "eye_look_enabled": True,
        },
    )[0]

    assert result_tool == "vrc_write_avatar_descriptor"
    assert args == {
        "avatarPath": "FinalAvatar",
        "eyeLookSettingsSourceAvatarPath": "SapphyAttachment",
        "eyeLookEnabled": True,
        "preview": False,
    }


@pytest.mark.parametrize("source_key", ["source_descriptor_avatar_path", "sourceDescriptorAvatarPath"])
def test_avatar_descriptor_projection_preserves_full_copy_source(source_key):
    result_tool, args = build_scene_execution_plan(
        "vrcforge_write_avatar_descriptor",
        {"avatar_path": "TargetAvatar", source_key: "SourceAvatar"},
    )[0]

    assert result_tool == "vrc_write_avatar_descriptor"
    assert args == {
        "avatarPath": "TargetAvatar",
        "sourceDescriptorAvatarPath": "SourceAvatar",
        "preview": False,
    }


def test_avatar_descriptor_eye_look_copy_is_reference_preserving_and_enable_flag_is_real():
    source = Path("Assets/VRCForge/Editor/Avatar/UnityAvatarPrimitiveCrud.cs").read_text(encoding="utf-8")
    start = source.index("public static class WriteAvatarDescriptorTool")
    end = source.index("public static class ManageExpressionParametersTool", start)
    descriptor_source = source[start:end]

    assert "eyeLookSettingsSourceAvatarPath" in source
    assert "descriptor.customEyeLookSettings = eyeLookSourceDescriptor.customEyeLookSettings;" in source
    assert "descriptor.enableEyeLook = eyeLookSourceDescriptor.enableEyeLook;" in source
    assert '"customEyeLookSettings"' in descriptor_source
    assert "ApplyDescriptorReferenceRemap(descriptor, eyeLookReferenceRemap)" in descriptor_source
    assert 'descriptor.enableEyeLook = @params["eyeLookEnabled"].Value<bool>();' in source
    assert 'SetMemberIfExists(boxedEyeSettings, "enableEyeLook"' not in source
    assert "ComponentCrudCore.ResolveSceneForWrite" in descriptor_source or "ComponentCrudCore.ResolveSavedSceneFor" in descriptor_source
    assert "Undo.IncrementCurrentGroup" in descriptor_source
    assert "ComponentCrudCore.MarkSceneDirtyAndResolve" in descriptor_source
    assert "EditorJsonUtility.ToJson" in descriptor_source
    assert "ComponentCrudCore.RestoreFailedMutation" in descriptor_source
    assert "EditorSceneManager.SaveScene" not in descriptor_source
    assert "sceneSaved = false" in descriptor_source
    assert "inMemoryReadback = true" in descriptor_source
    assert "readbackVerified = true" in descriptor_source
    assert "persistedReadback = false" in descriptor_source
    assert "SceneObjectCopyCore.SceneNotSavedNotice" in descriptor_source
    assert "committed = true" in descriptor_source


def test_unknown_target_is_rejected():
    with pytest.raises(ValueError, match="Unsupported"):
        build_scene_execution_plan("vrcforge_not_a_scene_write", {})
