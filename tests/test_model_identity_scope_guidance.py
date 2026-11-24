"""Model-visible identity metadata follows direct path/id selectors without forced executionTarget binding."""
from copy import deepcopy

import pytest

from mcp_tool_descriptor import (
    identity_scope,
    standardize_tool_descriptor,
    tool_identity_metadata,
)
from unity_tool_schema_projection import (
    UNITY_READ_TOOL_INPUT_SCHEMAS,
    EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS,
    canonical_unity_read_tool_input_schema as read_schema,
    canonical_unity_write_tool_input_schema as write_schema,
)


@pytest.mark.parametrize('name,write', [
    ('vrcforge_toggle_scene_object', True),
    ('vrcforge_add_modular_avatar_component', True),
    ('vrcforge_preview_add_modular_avatar_component', False),
    ('vrcforge_create_component_feature', True),
    ('vrcforge_preview_component_feature', False),
])
def test_actual_host_creation_workflows_do_not_require_execution_target(name, write):
    schema = write_schema(name) if write else read_schema(name)
    assert 'executionTarget' not in schema.get('required', [])
    assert identity_scope(name, write=write) == 'object'


@pytest.mark.parametrize('name,write', [
    *[(name, True) for name in EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS],
    *[(name, False) for name in UNITY_READ_TOOL_INPUT_SCHEMAS],
])
def test_every_registered_schema_omits_required_execution_target(name, write):
    schema = write_schema(name) if write else read_schema(name)
    assert 'executionTarget' not in schema.get('required', []), name
    target = schema.get('properties', {}).get('executionTarget')
    if isinstance(target, dict):
        assert 'Identity scope:' in target['description'], name
        descriptor = standardize_tool_descriptor({'name': name, 'inputSchema': schema}, write=write)
        assert descriptor['inputSchema']['properties']['executionTarget']['description'] == target['description']


@pytest.mark.parametrize('name,write,expected_scope', [
    ('vrcforge_scene_transition', True, 'scene'),
    ('vrcforge_preview_scene_transition', False, 'scene'),
    ('vrcforge_create_gameobject', True, 'scene'),
    ('vrcforge_set_renderer_material_slot', True, 'component'),
    ('vrcforge_preview_renderer_material_slot', False, 'component'),
    ('vrcforge_set_material_shader', True, 'component'),
    ('vrcforge_preview_material_shader_assignment', False, 'component'),
    ('vrcforge_preview_material_variant_flatten', False, 'project'),
    ('vrcforge_preview_material_texture_assignment', False, 'project'),
])
def test_dynamic_and_project_scope_metadata_remains_accurate(name, write, expected_scope):
    meta = tool_identity_metadata(name, write=write)
    assert meta['scope'] == expected_scope


def test_optional_read_does_not_require_a_stronger_binding():
    schema = read_schema('vrcforge_scan_animation_bindings')
    assert 'executionTarget' not in schema.get('required', [])
    text = schema['properties']['executionTarget']['description']
    assert 'optional read' in text
    assert 'own bound scope' in text


def test_bootstrap_and_handler_owned_calls_do_not_demand_a_binding():
    assert 'executionTarget' not in read_schema('vrcforge_list_execution_targets').get('properties', {})
    assert 'vrcforge_bind_execution_target' not in UNITY_READ_TOOL_INPUT_SCHEMAS
    assert 'vrcforge_refresh_execution_target' not in UNITY_READ_TOOL_INPUT_SCHEMAS
    schema = write_schema('vrcforge_install_unity_core')
    assert 'executionTarget' not in schema.get('required', [])


def test_guidance_preserves_original_schema_and_description():
    schema = write_schema('vrcforge_add_modular_avatar_component')
    before = deepcopy(schema)
    result = standardize_tool_descriptor({'name': 'vrcforge_add_modular_avatar_component', 'inputSchema': schema}, write=True)
    assert schema == before
    assert result['inputSchema']['required'] == schema['required']


@pytest.mark.parametrize('name', ['vrcforge_set_material_shader', 'vrcforge_preview_material_shader_assignment'])
@pytest.mark.parametrize('asset', [False, True])
@pytest.mark.parametrize('batch', [False, True])
@pytest.mark.parametrize('selector', [None, 'rendererPath', 'rendererComponentId', 'slotIndex'])
def test_shader_scope_metadata_matches_runtime_for_selector_combinations(name, asset, batch, selector):
    from jsonschema import Draft202012Validator
    arguments = {}
    if asset:
        arguments['materialAssetPath'] = 'Assets/A.mat'
    if batch:
        arguments['assignments'] = []
    if selector:
        arguments[selector] = ''
    policy = tool_identity_metadata(name, write=True)['parameterScope']
    actual = identity_scope(name, write=True, arguments=arguments)
    project_allowed = Draft202012Validator(policy).is_valid({**arguments, 'executionTarget': {'scope': 'project'}})
    assert project_allowed == (actual == 'project')
    assert Draft202012Validator(policy).is_valid({**arguments, 'executionTarget': {'scope': actual}})


@pytest.mark.parametrize('snake,camel,expected', [
    ('  ', 'Avatar', 'scene'), ('', 'Avatar', 'object'),
    ('Avatar', '', 'object'), (None, '', 'scene'),
])
def test_create_guidance_preserves_parent_alias_resolution(snake, camel, expected):
    name = 'vrcforge_create_gameobject'
    assert identity_scope(name, arguments={'parent_path': snake, 'parentPath': camel}) == expected
    assert tool_identity_metadata(name, write=True)['actionAwareScope']['when'] == {
        'resolvedNonEmpty': ['parent_path', 'parentPath']}


def test_opt_in_descriptor_schema_preserves_existing_target_contract():
    source = {'type': 'object', 'properties': {'executionTarget': {
        'type': 'object', 'description': 'Existing target contract.',
        'required': ['ref'], 'additionalProperties': False}}}
    result = standardize_tool_descriptor({'name': 'vrcforge_set_property', 'inputSchema': source}, write=True, add_identity_schema=True)
    target = result['inputSchema']['properties']['executionTarget']
    assert target['required'] == ['ref']
    assert target['additionalProperties'] is False
    assert target['description'].startswith('Existing target contract.')
    bootstrap = standardize_tool_descriptor({'name': 'vrcforge_list_execution_targets', 'inputSchema': {'type': 'object'}}, write=False, add_identity_schema=True)
    assert 'executionTarget' not in bootstrap['inputSchema']['properties']
