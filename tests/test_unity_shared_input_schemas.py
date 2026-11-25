"""Boundary and current public contract evidence for the shared Unity schemas."""
from __future__ import annotations

import ast
import hashlib
import json
from pathlib import Path

import pytest

import agent_gateway
import unity_shared_input_schemas


# Includes the approved bounded material, animation, and Animator batch contracts.
BASELINE_SHA256 = {'TEXTURE_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA': '1ea44917f443cf4433800b1eb8070e41254325ed63c078f895535c8614ea5ff1', '_PROJECT_PATH_PROPERTY': 'd45f71261d3fc70d0bf0f4e6e574ffcfebf12fff858dd6efd6628ff78aa1a929', '_AVATAR_PATH_PROPERTY': '1b8b8eb058a6d87d51dd175eb0a200d0b5a5ae4c543ee6b653c698bdcdfa981e', 'MATERIAL_TEXTURE_ASSIGNMENT_PUBLIC_INPUT_SCHEMA': '187b0ab9d232e9049cc3bb9f48c88138cccd3e6796289d81311029f97c705ac9', 'RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA': 'c5a7663cf692e67b8ad8978450b231dfbfee186f03310bd3cedafee4a3972990', 'SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA': 'ad769c8a348b33fdf44da426df9b5e9b9ee0c953e732c245159840db16b696a5', 'SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA': '432738b98d0f039799874490b3a2e3706991ca77b97c49602c0205a148071e3f', 'AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA': '70e2966534015afe10660cd3f9745c419537b6226292b0b1ad1237ef140be2ae', 'ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA': 'c6c0f381a61002a143162959e82152c4ea4a3cb4e8dd9fb6becffff9b73c8b79', 'EXPRESSION_PARAMETERS_MANAGE_PUBLIC_INPUT_SCHEMA': '5941a995646041bd7705c8dfde332f8493acac2c0a49efbdb11cb4ba97da4178', 'EXPRESSION_MENU_MANAGE_PUBLIC_INPUT_SCHEMA': 'c0d0a54d68c983891cbaa7ae837c633a6785203a31b19bc8a8cde75bb2c00b47', 'MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA': 'a7eafe8a75887475702ce65d1ac65aae0a6c2036272570e07474cb8edbf7710a'}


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
    assert getattr(agent_gateway, name) is value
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
