"""Production registry schema contracts; no live tool execution."""
from backend.tools import scoped_catalog
import pytest
from jsonschema import Draft202012Validator

from backend.external.catalog import CONTEXT_PROPERTY
from backend.external.gateway_catalog import _external_project_input_schema

NAMES = 'diagnose_package_install_errors export_interrupted_apply_incident_bundle list_checkpoints package_manager_status scan_modular_avatar scan_vrcfury unity_status unity_tools core_upgrade_status create_project install_unity_core project_catalog_registration_status project_create_plan register_project register_project_catalog restore_unity_core rollback_project_catalog_registration rollback_project_lifecycle scan_project_index select_project'.split()
@pytest.fixture(scope='module')
def catalog():
    from backend.host import composition as d
    return d.AGENT_GATEWAY, {t['name']:t for t in d.AGENT_GATEWAY.build_external_mcp_tools('execution', tool_blocks=['*'])}

@pytest.mark.parametrize('suffix', NAMES)
def test_registered_public_parameters_and_parity(catalog, suffix):
    gateway, tools = catalog
    name='vrcforge_'+suffix
    schema=tools[name]['inputSchema']
    assert set(schema['properties'])-{'promptSkillProvenance','executionTarget'}
    internal = gateway.external_catalog.shared_agent_tool_descriptor(name, write=name in gateway._write_handlers)['inputSchema']
    projected = _external_project_input_schema(name, internal)
    assert schema == {**projected, 'properties': {**projected.get('properties', {}), 'contextId': CONTEXT_PROPERTY}}
    assert not {'settings_path','unity_host','unity_port','unity_instance','api_key','model'} & schema['properties'].keys()
    Draft202012Validator.check_schema(schema)

@pytest.mark.parametrize('suffix,field,default',[('list_checkpoints','limit',50),('diagnose_package_install_errors','maxCompileErrors',30),('scan_project_index','maxFiles',100000)])
def test_existing_numeric_coercion_is_not_tightened(catalog,suffix,field,default):
    _,tools=catalog
    prop=tools['vrcforge_'+suffix]['inputSchema']['properties'][field]
    assert prop['default']==default
    for value in (3,3.0,'3',None,False,0):
        Draft202012Validator(prop).validate(value)

def test_create_plan_and_write_share_domain_fields(catalog):
    _,tools=catalog
    read=tools['vrcforge_project_create_plan']['inputSchema']
    write=tools['vrcforge_create_project']['inputSchema']
    for key in ('projectPath','projectRoot','projectName','template','templatePath','template_path'):
        assert read['properties'][key]==write['properties'][key]
    assert read['properties']['template']['default']=='Avatar'
    assert read['anyOf']==write['anyOf']

def test_receipt_selectors_and_restore_exact_fields(catalog):
    _,tools=catalog
    for suffix in ('rollback_project_catalog_registration','rollback_project_lifecycle'):
        schema=tools['vrcforge_'+suffix]['inputSchema']
        Draft202012Validator(schema).validate({'receipt_id':'receipt'})
        assert list(Draft202012Validator(schema).iter_errors({}))
    restore=tools['vrcforge_restore_unity_core']['inputSchema']
    assert {'backupPath','backupSha256','installedSha256'} <= set(restore['required'])
    assert 'projectPath' not in restore['required']
    assert 'projectPath' in restore['properties']

def test_application_project_writes_preserve_registered_identity_policy(catalog):
    from mcp_tool_descriptor import _APPLICATION_OWNED_WRITE_TOOLS
    gateway,tools=catalog
    for name in _APPLICATION_OWNED_WRITE_TOOLS:
        assert gateway._write_handlers[name].requires_approved_execution_context is False
        assert 'executionTarget' not in tools[name]['inputSchema'].get('required',[])
        assert tools[name]['_meta']['inputEnvelopeExtension']['requiredAtRuntime'] is False
        assert tools[name]['requiredIdentity']['writeBinding'] == 'handler_managed'
    Draft202012Validator(tools['vrcforge_create_project']['inputSchema']).validate({'projectRoot':'D:/NotCreated','template':'Avatar'})
    Draft202012Validator(tools['vrcforge_select_project']['inputSchema']).validate({'project_root':'D:/Existing'})


def test_projectless_setup_block_exposes_only_host_lifecycle_tools():
    from backend.host import composition as dashboard

    block = "project_environment/assets_packages"
    params = {
        "sessionId": "projectless-setup-block-test",
        "projectContextActive": False,
        "block": block,
    }
    reads = {"unity_project_lifecycle_status", "unity_project_create_plan"}
    writes = {"unity_create_project", "unity_register_project", "unity_select_project"}

    def leaf_names(layer):
        return {
            leaf["name"]
            for leaf in scoped_catalog.internal_tool_block_leaves(dashboard.AGENT_GATEWAY.turns.runtime_planner.catalog_view.read(layer, project_context_active=False))
            if leaf["block"] == block and leaf["name"].startswith("unity_")
        }

    assert leaf_names("planning") == reads
    assert leaf_names("execution") == reads | writes
    assert not dashboard.INTERNAL_TOOL_BLOCKS.load({
        **params, "exposureLayer": "planning", "tools": ["unity_create_project"],
    })["ok"]
    assert not dashboard.INTERNAL_TOOL_BLOCKS.load({
        **params, "exposureLayer": "execution", "tools": ["unity_open_project"],
    })["ok"]
    try:
        result = dashboard.INTERNAL_TOOL_BLOCKS.load({
            **params, "exposureLayer": "execution", "tools": sorted(reads | writes),
        })
        assert result["status"] == "loaded"
        assert set(result["selectedTools"]) == reads | writes
    finally:
        dashboard.INTERNAL_TOOL_BLOCKS.unload(params)
