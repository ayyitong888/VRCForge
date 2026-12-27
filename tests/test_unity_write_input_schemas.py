from __future__ import annotations

import ast
from pathlib import Path

import unity_tool_schema_projection as projection
import unity_read_input_schemas
import unity_write_input_schemas


def test_write_schemas_keep_one_owner_and_reviewed_texture_mask_contract() -> None:
    schemas = unity_write_input_schemas.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
    assert projection.EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS is schemas
    for name, schema in schemas.items():
        preview = "vrcforge_preview_" + name.removeprefix("vrcforge_")
        read = unity_read_input_schemas.UNITY_READ_TOOL_INPUT_SCHEMAS.get(preview)
        if read == schema:
            assert read is schema


def test_write_schema_owner_has_no_execution_or_reverse_import() -> None:
    tree = ast.parse(Path(unity_write_input_schemas.__file__).read_text(encoding="utf-8"))
    assert {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} == {
        "backend.unity.scene_schemas", "backend.unity.world_runtime_schemas", "backend.unity.udon_contract",
        "backend.unity.transaction_contract",
        "backend.unity.model_import_schemas", "backend.unity.capture_visibility", "backend.unity.visibility_batch",
        "__future__", "typing", "path_to_skill_controller", "unity_read_input_schemas", "unity_shared_input_schemas", "package_input_schemas", "checkpoint_recovery_input_schemas", "unity_asset_move", "unity_editor_extension_tools",
    }
    assert [name.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "unity_asset_move"
            for name in node.names] == ["MOVE_INPUT_SCHEMA"]
    assert not any(isinstance(node, (ast.Import, ast.FunctionDef, ast.ClassDef)) for node in ast.walk(tree))
