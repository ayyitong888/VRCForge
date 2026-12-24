"""Actual registered wardrobe/ensure schema projections; no Unity writes."""
from unity_execution_plans_scene import build_ensure_animator_state_request
import pytest
from jsonschema import Draft202012Validator

from backend.external.catalog import CONTEXT_PROPERTY
from backend.external.gateway_catalog import _external_project_input_schema
from tests.mcp_schema_assertions import assert_preview_matches_write_inputs

FIELDS = {
    "create_wardrobe": "projectPath avatarPath parameterName menuName defaultControlName layerName assetDir writeDefaults saved networkSynced",
    "add_wardrobe_outfit": "projectPath avatarPath parameterName outfitName objectPaths offObjectPaths addMenuToggle setObjectsDefaultOff subMenuOverflow subMenuName clipOutputDir value writeDefaults",
    "add_outfit_part": "projectPath avatarPath parameterName partName objectPaths value partParameterName addMenuToggle setObjectsDefaultOff defaultOn subMenuName clipOutputDir writeDefaults",
    "manage_wardrobe": "projectPath avatarPath action parameterName outfitName targetName stateName controlName newName newOutfitName assetDir clipOutputDir targetValue outfitValue value orderValues targetValues deleteObjects deactivateObjects deleteGeneratedAssets",
    "ensure_expression_parameter": "projectPath avatarPath parameterName valueType defaultValue saved networkSynced assetDir",
    "ensure_expression_menu_control": "projectPath avatarPath menuPath controlName controlType parameterName controlValue assetDir",
    "ensure_animator_state": "projectPath avatarPath controllerPath layerName stateName parameterName parameterType conditionMode threshold writeDefaults assetDir",
}

@pytest.fixture(scope="module")
def descriptors():
    from backend.host import composition as server
    gateway = server.AGENT_GATEWAY
    return gateway, {x["name"]: x for x in gateway.build_external_mcp_tools("execution", tool_blocks=["*"])}

@pytest.mark.parametrize("suffix", FIELDS)
@pytest.mark.parametrize("preview", [False, True])
def test_registered_fields_and_preview_write_parity(descriptors, suffix, preview):
    gateway, catalog = descriptors
    name = "vrcforge_" + ("preview_" if preview else "") + suffix
    schema = catalog[name]["inputSchema"]
    assert set(FIELDS[suffix].split()) <= schema["properties"].keys()
    internal = gateway.external_catalog.shared_agent_tool_descriptor(name, write=not preview)["inputSchema"]
    projected = _external_project_input_schema(name, internal)
    assert schema == {**projected, "properties": {**projected.get("properties", {}), "contextId": CONTEXT_PROPERTY}}
    if preview:
        assert_preview_matches_write_inputs(schema, catalog["vrcforge_" + suffix]["inputSchema"])
    assert not {"settings_path", "unity_host", "unity_port", "api_key"} & schema["properties"].keys()
    Draft202012Validator.check_schema(schema)


def test_creation_keeps_default_and_legacy_paths_and_order_are_accepted(descriptors):
    import wardrobe_outfit_workflow_service as workflow
    _, catalog = descriptors
    identity = {"projectPath": "X:/FixtureProject", "executionTarget": {"schema": "vrcforge.execution_target.v1", "namespace": {}, "scope": {}, "project": {}, "editor": {}}}
    creation = catalog["vrcforge_create_wardrobe"]["inputSchema"]
    Draft202012Validator(creation).validate(identity)
    assert creation["properties"]["parameterName"]["default"] == "Clothes"
    assert workflow.build_create_wardrobe_request({}, True)["parameterName"] == "Clothes"
    payload = {**identity, "parameter_name": "Clothes", "display_name": "Hat", "outfit_value": "2", "on_object_paths": "Avatar/Hat"}
    schema = catalog["vrcforge_preview_add_outfit_part"]["inputSchema"]
    Draft202012Validator(schema).validate(payload)
    request = workflow.build_add_outfit_part_request(payload, True)
    assert request["value"] == 2 and request["objectPaths"] == ["Avatar/Hat"]
    assert workflow.validate_add_outfit_part_request(request) is None
    payload = {**identity, "action": "sort", "wardrobe_parameter": "Clothes", "order_values": "3;2,1"}
    Draft202012Validator(catalog["vrcforge_preview_manage_wardrobe"]["inputSchema"]).validate(payload)
    assert workflow.build_manage_wardrobe_request(payload, True)["orderValues"] == [3, 2, 1]


def test_ensure_aliases_keep_defaults_except_write_defaults(descriptors):
    from backend.host import composition as server
    _, catalog = descriptors
    identity = {"projectPath": "X:/FixtureProject", "executionTarget": {"schema": "vrcforge.execution_target.v1", "namespace": {}, "scope": {}, "project": {}, "editor": {}}}
    args = {**identity, "projectPath": "X:/FixtureProject", "layer_name": "Wardrobe", "state_name": "Dress", "parameter_name": "Clothes"}
    schema = catalog["vrcforge_preview_ensure_animator_state"]["inputSchema"]
    Draft202012Validator(schema).validate(args)
    request = build_ensure_animator_state_request(args, True)
    assert request["parameterType"] == schema["properties"]["parameterType"]["default"] == "Int"
    assert request["conditionMode"] == schema["properties"]["conditionMode"]["default"] == "Equals"
    assert "default" not in schema["properties"]["writeDefaults"]
    assert "writeDefaults" not in request
    assert build_ensure_animator_state_request({**args, "write_defaults": "false"}, True)["writeDefaults"] is False
    assert list(Draft202012Validator(schema).iter_errors(identity))


def test_explicit_controller_ensure_state_does_not_require_a_parameter(descriptors):
    _, catalog = descriptors
    schema = catalog["vrcforge_preview_ensure_animator_state"]["inputSchema"]
    request = {
        "projectPath": "X:/FixtureProject",
        "controllerPath": "Assets/World/Room.controller",
        "layerName": "Door",
        "stateName": "Open",
    }
    Draft202012Validator(schema).validate(request)
    built = build_ensure_animator_state_request(request, True)
    assert built["controllerPath"] == request["controllerPath"]
    assert built["parameterName"] == ""


@pytest.mark.parametrize("preview", [False, True])
def test_wardrobe_creation_defers_omitted_write_defaults_to_core(descriptors, preview):
    from wardrobe_outfit_workflow_service import build_create_wardrobe_core_calls

    _, catalog = descriptors
    schema = catalog["vrcforge_create_wardrobe"]["inputSchema"]
    assert "default" not in schema["properties"]["writeDefaults"]
    args = {"avatarPath": "Avatar", "parameterName": "Wardrobe"}
    omitted = dict(build_create_wardrobe_core_calls(args, preview))["vrc_ensure_animator_state"]
    explicit = dict(build_create_wardrobe_core_calls({**args, "writeDefaults": False}, preview))["vrc_ensure_animator_state"]
    assert "writeDefaults" not in omitted
    assert explicit["writeDefaults"] is False
