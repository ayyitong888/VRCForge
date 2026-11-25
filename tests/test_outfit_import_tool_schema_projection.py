from unity_tool_schema_projection import canonical_unity_read_tool_input_schema, canonical_unity_write_tool_input_schema


def test_outfit_import_write_schema_exposes_real_preparer_arguments():
    schema = canonical_unity_write_tool_input_schema("vrcforge_import_outfit_package")
    assert schema["required"] == ["packagePath", "projectPath"]
    assert "executionTarget" not in schema["properties"]
    assert schema["properties"]["projectPath"]["type"] == "string"
    assert {"packagePath", "projectPath", "targetFolder", "selectedUnityPackage", "dependencyMode", "selectedPrefab", "baseAvatarName", "maxEntries"} <= set(schema["properties"])
    assert schema["properties"]["dependencyMode"]["enum"] == ["auto", "selected_only"]
    assert schema["additionalProperties"] is False


def test_outfit_import_plan_and_inspect_read_schemas_are_discoverable():
    plan = canonical_unity_read_tool_input_schema("vrcforge_plan_outfit_import")
    inspect = canonical_unity_read_tool_input_schema("vrcforge_inspect_outfit_package")
    assert plan["required"] == ["packagePath"]
    assert "projectPath" in plan["properties"]
    assert "executionTarget" not in plan["properties"]
    assert plan["properties"]["projectPath"]["type"] == "string"
    assert inspect["anyOf"] == [{"required": ["packagePath"]}, {"required": ["archiveCursor"]}]
    assert set(inspect["properties"]) == {"packagePath", "maxEntries", "archiveCursor"}


def test_avatar_texture_selection_is_optional_in_plan_and_apply():
    plan = canonical_unity_read_tool_input_schema("vrcforge_plan_outfit_import")
    write = canonical_unity_write_tool_input_schema("vrcforge_import_outfit_package")
    selection = write["properties"]["avatarTexturePaths"]
    assert selection == plan["properties"]["avatarTexturePaths"]
    assert selection["type"] == "array"
    assert selection["uniqueItems"] is True
    assert "avatarTexturePaths" not in plan["required"]
    assert "avatarTexturePaths" not in write["required"]
