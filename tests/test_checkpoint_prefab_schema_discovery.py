"""Production descriptor tests; these do not execute checkpoint or Unity writes."""
import pytest
from jsonschema import Draft202012Validator

from backend.external.catalog import CONTEXT_PROPERTY
from backend.external.gateway_catalog import _external_project_input_schema
from tests.mcp_schema_assertions import assert_preview_matches_write_inputs


@pytest.fixture(scope="module")
def descriptors():
    from backend.host import composition

    gateway = composition.AGENT_GATEWAY
    catalog = {item["name"]: item for item in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])}
    return gateway, catalog


def test_restore_checkpoint_registered_schema_exposes_real_arguments(descriptors):
    gateway, catalog = descriptors
    name = "vrcforge_restore_checkpoint"
    schema = catalog[name]["inputSchema"]
    assert {"checkpointId", "checkpoint_id", "preview"} <= schema["properties"].keys()
    internal_restore = gateway.external_catalog.shared_agent_tool_descriptor(name, write=True)["inputSchema"]
    assert schema == {**internal_restore, "properties": {**internal_restore.get("properties", {}), "contextId": CONTEXT_PROPERTY}}
    validator = Draft202012Validator(schema)
    for payload in [
        {"checkpointId": "retained-id"},
        {"checkpoint_id": "retained-id", "preview": True},
        {"checkpointId": "retained-id", "preview": False},
        {"checkpointId": "retained-id", "checkpoint_id": "", "preview": False},
    ]:
        validator.validate(payload)
    for payload in [{}, {"checkpointId": "retained-id", "preview": "false"}]:
        assert list(validator.iter_errors(payload))
    assert "projectPath" not in schema.get("required", [])


def test_prefab_preview_reuses_exact_registered_write_input(descriptors):
    gateway, catalog = descriptors
    preview_name = "vrcforge_preview_scene_object_prefab"
    schema = catalog[preview_name]["inputSchema"]
    assert {"projectPath", "sourceScenePath", "sourceObjectPath", "prefabAssetPath"} <= schema["properties"].keys()
    assert_preview_matches_write_inputs(schema, catalog["vrcforge_save_scene_object_as_prefab"]["inputSchema"])
    internal = gateway.external_catalog.shared_agent_tool_descriptor(preview_name, write=False)["inputSchema"]
    projected = _external_project_input_schema(preview_name, internal)
    assert schema == {**projected, "properties": {**projected.get("properties", {}), "contextId": CONTEXT_PROPERTY}}


def test_read_only_checkpoint_preview_does_not_require_restore_confirmation(descriptors):
    _, catalog = descriptors
    schema = catalog["vrcforge_preview_restore_checkpoint"]["inputSchema"]
    Draft202012Validator(schema).validate({"checkpointId": "retained-id"})
    Draft202012Validator(schema).validate({"checkpoint_id": "retained-id"})
