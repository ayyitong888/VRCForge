"""Boundary and current public contract evidence for the shared Unity schemas."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

import unity_read_input_schemas
import unity_write_input_schemas
import unity_shared_input_schemas


# Includes the approved bounded material, animation, and Animator batch contracts.
BASELINE_SHA256 = {'TEXTURE_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA': '1bdda36e07a1f8c6ef117e1674ac1d80f68ce0c0e5ca2e3988d29bd32f4ee4e3', '_PROJECT_PATH_PROPERTY': 'ed5908245e14a8af56b7f348dcf3d268c9e2ab8e4faca2ccb935fe1715b098c2', '_AVATAR_PATH_PROPERTY': 'a940a9a105dac33f75d0ba212c20ffc129c079ac193fe62df86fe82fea0e40da', 'MATERIAL_TEXTURE_ASSIGNMENT_PUBLIC_INPUT_SCHEMA': '2a85092e2ae0dbef10ca8c5143e968b7a133ead1c0727b0cc1f8294d47118e38', 'RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA': 'c5a7663cf692e67b8ad8978450b231dfbfee186f03310bd3cedafee4a3972990', 'SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA': 'ad769c8a348b33fdf44da426df9b5e9b9ee0c953e732c245159840db16b696a5', 'SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA': '432738b98d0f039799874490b3a2e3706991ca77b97c49602c0205a148071e3f', 'AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA': '70e2966534015afe10660cd3f9745c419537b6226292b0b1ad1237ef140be2ae', 'ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA': 'c6c0f381a61002a143162959e82152c4ea4a3cb4e8dd9fb6becffff9b73c8b79', 'EXPRESSION_PARAMETERS_MANAGE_PUBLIC_INPUT_SCHEMA': '4ec8ebe2b125fa5f3fdd2abb2f5c4f3e9861fd8192ea1bfae6d1cb9d01148e73', 'EXPRESSION_MENU_MANAGE_PUBLIC_INPUT_SCHEMA': '38ba5fb78fda844831d4d79ec3a77a9f2248f3fb5b508e6068c49d3f35b88bde', 'MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA': 'a7eafe8a75887475702ce65d1ac65aae0a6c2036272570e07474cb8edbf7710a'}


CHANGED_SCHEMA_EXAMPLES = {
    'RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA': {'rendererPath': 'Avatar/Body', 'slotIndex': 0, 'newMaterialAssetPath': 'Assets/A.mat'},
    'SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA': {'sourceScenePath': 'Assets/A.unity', 'sourceObjectPath': 'A', 'targetParentScenePath': 'Assets/B.unity', 'targetParentPath': 'B', 'targetName': 'Copy'},
    'SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA': {'sourceScenePath': 'Assets/A.unity', 'destinationScenePath': 'Assets/B.unity'},
    'AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA': {'avatarPath': 'Avatar', 'eyeLookEnabled': False},
    'MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA': {'action': 'delete_parameter', 'parameterName': 'Toggle'},
}


@pytest.mark.parametrize("name,expected", BASELINE_SHA256.items())
def test_shared_schema_has_one_owner_and_preserves_its_contract(name: str, expected: str) -> None:
    value = getattr(unity_shared_input_schemas, name)
    assert getattr(unity_read_input_schemas, name) is value
    assert getattr(unity_write_input_schemas, name) is value
    if name in CHANGED_SCHEMA_EXAMPLES:
        from jsonschema import Draft202012Validator
        validator = Draft202012Validator(value)
        request = {"projectPath": "D:/Avatar", **CHANGED_SCHEMA_EXAMPLES[name]}
        validator.validate(request)
        for field in value["required"]:
            assert not validator.is_valid({key: item for key, item in request.items() if key != field})
        assert not validator.is_valid({**request, "executionTarget": {}})
        return
    if name == "ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA":
        from jsonschema import Draft202012Validator
        example = value["examples"][0]
        group = example["curves"][0]
        curves = [{**group, "bindingPaths": [f"Target{i}"]} for i in range(257)]
        validator = Draft202012Validator(value)
        validator.validate({**example, "curves": curves})
        assert not validator.is_valid({**example, "curves": [{}]})
        return
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(encoded).hexdigest() == expected


def test_shared_schema_owner_is_an_importable_leaf() -> None:
    tree = ast.parse(Path(unity_shared_input_schemas.__file__).read_text(encoding="utf-8"))
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imports == {"__future__", "typing"}
    assert not any(isinstance(node, (ast.Import, ast.ClassDef)) for node in ast.walk(tree))
    assert {node.name for node in tree.body if isinstance(node, ast.FunctionDef)} == {"outfit_import_input_schema"}
    assert unity_shared_input_schemas.outfit_import_input_schema(require_project_path=True)["required"] == ["packagePath", "projectPath"]
    assert unity_shared_input_schemas.outfit_import_input_schema(require_project_path=False)["required"] == ["packagePath"]
