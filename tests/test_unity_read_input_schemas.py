from __future__ import annotations

import ast
from pathlib import Path

import unity_tool_schema_projection as projection
import unity_read_input_schemas
import unity_shared_input_schemas


def test_read_schemas_keep_single_owner_and_reviewed_paging_progress_contract() -> None:
    schemas = unity_read_input_schemas.UNITY_READ_TOOL_INPUT_SCHEMAS
    assert projection.UNITY_READ_TOOL_INPUT_SCHEMAS is schemas
    assert schemas["vrcforge_preview_texture_import_settings"] is unity_shared_input_schemas.TEXTURE_IMPORT_SETTINGS_PUBLIC_INPUT_SCHEMA
    assert schemas["vrcforge_preview_manage_fx_animator"] is unity_shared_input_schemas.MANAGE_FX_ANIMATOR_PUBLIC_INPUT_SCHEMA


def test_fx_animator_scan_accepts_controller_path_without_avatar() -> None:
    schema = unity_read_input_schemas.UNITY_READ_TOOL_INPUT_SCHEMAS["vrcforge_scan_fx_animator"]
    assert "avatarPath" not in schema.get("required", [])
    assert schema["properties"]["controllerPath"]["pattern"] == r"^Assets/.+\.controller$"
    assert "without resolving an Avatar" in schema["properties"]["controllerPath"]["description"]


def test_read_schema_owner_has_only_forward_dependencies() -> None:
    tree = ast.parse(Path(unity_read_input_schemas.__file__).read_text(encoding="utf-8"))
    assert {node.module for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)} == {
        "backend.external.catalog", "backend.tasks.todo_progress_schema",
        "backend.unity.scene_schemas", "backend.unity.world_runtime_schemas", "backend.unity.model_import_schemas",
        "backend.unity.component_read_schema", "backend.unity.transaction_contract", "backend.unity.udon_contract",
        "__future__", "typing", "agent_investigation_context", "external_mcp_tool_blocks", "path_to_skill_controller", "unity_shared_input_schemas", "checkpoint_recovery_input_schemas", "package_input_schemas", "local_image_reader", "pdf_document_reader", "unity_asset_move", "unity_editor_extension_tools", "unity_host_diagnostics", "unity_yaml_inspection",
    }
    assert [name.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) and node.module == "unity_asset_move"
            for name in node.names] == ["MOVE_INPUT_SCHEMA"]
    assert not any(isinstance(node, (ast.Import, ast.FunctionDef, ast.ClassDef)) for node in ast.walk(tree))
