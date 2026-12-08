"""Boundary and current public contract evidence for the shared Unity schemas."""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from contract_assertions import assert_contract_fields

import unity_read_input_schemas
import unity_write_input_schemas
import unity_shared_input_schemas


SCHEMA_CONTRACTS = json.loads(
    (Path(__file__).parent / "fixtures" / "unity_shared_input_schemas.json").read_text(encoding="utf-8")
)


CHANGED_SCHEMA_EXAMPLES = {
    'RENDERER_MATERIAL_SLOT_PUBLIC_INPUT_SCHEMA': {'rendererPath': 'Avatar/Body', 'slotIndex': 0, 'newMaterialAssetPath': 'Assets/A.mat'},
    'SCENE_OBJECT_DUPLICATE_PUBLIC_INPUT_SCHEMA': {'sourceScenePath': 'Assets/A.unity', 'sourceObjectPath': 'A', 'targetParentScenePath': 'Assets/B.unity', 'targetParentPath': 'B', 'targetName': 'Copy'},
    'SCENE_ASSET_DUPLICATE_PUBLIC_INPUT_SCHEMA': {'sourceScenePath': 'Assets/A.unity', 'destinationScenePath': 'Assets/B.unity'},
    'AVATAR_DESCRIPTOR_WRITE_PUBLIC_INPUT_SCHEMA': {'avatarPath': 'Avatar', 'eyeLookEnabled': False},
    'MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA': {'action': 'delete_parameter', 'parameterName': 'Toggle'},
}


@pytest.mark.parametrize("name", [*SCHEMA_CONTRACTS, *CHANGED_SCHEMA_EXAMPLES, "ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA"])
def test_shared_schema_has_one_owner(name: str) -> None:
    value = getattr(unity_shared_input_schemas, name)
    assert getattr(unity_read_input_schemas, name) is value
    assert getattr(unity_write_input_schemas, name) is value


@pytest.mark.parametrize("name", SCHEMA_CONTRACTS)
def test_shared_schema_contract_fields(name: str) -> None:
    assert_contract_fields(getattr(unity_shared_input_schemas, name), SCHEMA_CONTRACTS[name], name)


@pytest.mark.parametrize("name,example", CHANGED_SCHEMA_EXAMPLES.items())
def test_shared_schema_accepts_scoped_request(name: str, example: dict) -> None:
    schema = getattr(unity_shared_input_schemas, name)
    validator = Draft202012Validator(schema)
    request = {"projectPath": "D:/Avatar", **example}
    validator.validate(request)
    for field in schema["required"]:
        assert not validator.is_valid({key: item for key, item in request.items() if key != field})
    assert not validator.is_valid({**request, "executionTarget": {}})


def test_animation_curve_schema_accepts_large_binding_groups() -> None:
    schema = unity_shared_input_schemas.ANIMATION_CURVE_WRITE_PUBLIC_INPUT_SCHEMA
    example = schema["examples"][0]
    group = example["curves"][0]
    curves = [{**group, "bindingPaths": [f"Target{i}"]} for i in range(257)]
    validator = Draft202012Validator(schema)
    validator.validate({**example, "curves": curves})
    assert not validator.is_valid({**example, "curves": [{}]})


def test_shared_schema_owner_is_an_importable_leaf() -> None:
    tree = ast.parse(Path(unity_shared_input_schemas.__file__).read_text(encoding="utf-8"))
    imports = {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
    assert imports == {"__future__", "typing"}
    assert not any(isinstance(node, (ast.Import, ast.ClassDef)) for node in ast.walk(tree))
    assert {node.name for node in tree.body if isinstance(node, ast.FunctionDef)} == {"outfit_import_input_schema"}
    assert unity_shared_input_schemas.outfit_import_input_schema(require_project_path=True)["required"] == ["packagePath", "projectPath"]
    assert unity_shared_input_schemas.outfit_import_input_schema(require_project_path=False)["required"] == ["packagePath"]
