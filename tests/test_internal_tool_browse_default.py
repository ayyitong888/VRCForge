"""Discovery must not silently expand the provider's tool definitions."""
from tests.app_turn_fixture import bind_tool_blocks
import pytest
from backend.tools import scoped_catalog
from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool

from backend.host import composition
from internal_tool_blocks import CANONICAL_TOOL_LEAVES
from backend.tools.schemas import planner_tool_input_schema, validate_planner_tool_arguments


def test_leaf_browse_does_not_load_and_retains_complete_names(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('browsing must not mutate selected tools')
    monkeypatch.setattr(type(composition.AGENT_GATEWAY.runtime_sessions),
                        'load_internal_tool_block_selected', forbidden)
    for leaf in CANONICAL_TOOL_LEAVES:
        args = {'block': leaf, 'tools': [], 'allTools': False, 'exposureLayer': 'execution', 'projectContextActive': True}
        expected = composition.INTERNAL_TOOL_BLOCKS.inventory(args)['tree']['tools']
        result = composition.INTERNAL_TOOL_BLOCKS.load(args)
        assert result['view'] == 'selected_leaf'
        assert result['tree']['tools'] == expected
        assert result['loadedBlocks'] == ['core']
        assert 'inputSchema' not in str(result)


def test_named_subset_browse_and_explicit_whole_load():
    state = composition.AGENT_GATEWAY.runtime_sessions
    session = 'browse-default-selection-regression'
    state.discard_session(session)
    args = {'sessionId': session, 'block': 'project_environment/files', 'exposureLayer': 'execution'}
    try:
        subset = composition.INTERNAL_TOOL_BLOCKS.load({**args, 'tools': ['list_installed_skills'], 'allTools': False})
        assert subset['selectedTools'] == ['list_installed_skills']
        composition.INTERNAL_TOOL_BLOCKS.load({**args, 'tools': []})
        assert state.internal_tool_selections(session) == {'project_environment/files': ['list_installed_skills']}
        names = [row['name'] for row in composition.INTERNAL_TOOL_BLOCKS.inventory(args)['tree']['tools']]
        whole = composition.INTERNAL_TOOL_BLOCKS.load({**args, 'tools': names})
        assert set(whole['selectedTools']) == set(names)
    finally:
        state.discard_session(session)


@pytest.mark.parametrize('args', [
    {'block': 'project_environment', 'allTools': True},
    {'allTools': True},
    {'block': 'project_environment/files', 'allTools': 'true'},
    {'block': 'project_environment/files', 'allTools': True, 'tools': ['list_installed_skills']},
    {},
    {'block': 'project_environment/files'},
    {'block': 'project_environment/files', 'tools': None},
    {'block': 'project_environment/files', 'tools': '*'},
    {'block': 'project_environment/files', 'tools': ['*']},
])
def test_invalid_whole_load_never_mutates(args, monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError('invalid request mutated selections')
    monkeypatch.setattr(type(composition.AGENT_GATEWAY.runtime_sessions),
                        'load_internal_tool_block_selected', forbidden)
    result = composition.INTERNAL_TOOL_BLOCKS.load(args)
    assert result['ok'] is False
    assert result['mutationStarted'] is False


def test_schema_requires_tools_and_has_copyable_examples():
    schema = planner_tool_input_schema('vrcforge_load_internal_tool_block')
    assert schema['required'] == ['tools']
    assert schema['properties']['allTools']['type'] == 'boolean'
    assert not validate_planner_tool_arguments(schema, {'block': 'project_environment/files'})['ok']
    for example in schema['examples']:
        assert validate_planner_tool_arguments(schema, example)['ok']
    assert {'block': 'project_environment/files', 'tools': ['list_installed_skills']} in schema['examples']
    assert 'omit to load the whole block' not in str(schema)


def test_explicit_all_tools_loads_only_visible_current_leaf(monkeypatch):
    state = composition.AGENT_GATEWAY.runtime_sessions
    session = 'explicit-all-leaf-regression'
    leaf = 'project_environment/files'
    def current_catalog(self, exposure, **kwargs):
        assert exposure == 'planning'
        return PlannerCatalogSnapshot(visible_tools=(
            PlannerTool("read_a", "Read A", "read", block=leaf, write=False),
            PlannerTool("read_b", "Read B", "read", block=leaf, write=False),
            PlannerTool("other", "Other", "read", block="diagnostics_build/compile_logs", write=False),
        ))
    monkeypatch.setattr(scoped_catalog.ScopedCatalog, 'read', current_catalog)

    state.discard_session(session)
    try:
        result = composition.INTERNAL_TOOL_BLOCKS.load({
            'sessionId': session, 'block': leaf, 'tools': [], 'allTools': True,
            'exposureLayer': 'planning',
        })
        assert result['ok'] is True
        assert set(result['selectedTools']) == {'read_a', 'read_b'}
        assert set(state.internal_tool_selections(session)) == {leaf}
    finally:
        state.discard_session(session)


@pytest.mark.parametrize('extra', [
    {'block': 'project_environment', 'allTools': True},
    {'allTools': True},
    {'block': 'project_environment/files', 'allTools': 'true'},
    {'block': 'project_environment/files', 'allTools': None},
    {'block': 'project_environment/files', 'allTools': 1},
])
def test_all_tools_invalid_boundary_rejected(extra):
    result = composition.INTERNAL_TOOL_BLOCKS.load({'tools': [], **extra})
    assert result['ok'] is False
    assert result['mutationStarted'] is False


def test_native_loop_rejects_omission_then_loads_only_corrected_names(tmp_path, monkeypatch):
    import json
    from backend.tools.contracts import PlannerCatalogSnapshot, PlannerTool
    from tests.test_runtime_planner_service import FakeCatalog
    from tests.test_native_runtime_gateway import setup_gateway, call, finish, run

    gateway, model, invoked = setup_gateway(tmp_path, [])
    leaf = 'project_environment/files'
    schema = planner_tool_input_schema('vrcforge_load_internal_tool_block')
    tools = (
        PlannerTool('load_internal_tool_block', 'Discover or load.', 'read',
                    runtime_name='vrcforge_load_internal_tool_block', input_schema=schema, effect="session"),
        PlannerTool('read_text_file', 'Read.', 'read', runtime_name='vrcforge_read_text_file', block=leaf, write=False),
        PlannerTool('unused_read', 'Unrelated read.', 'read', runtime_name='vrcforge_unused_read', block=leaf, write=False),
    )
    monkeypatch.setattr(composition, 'AGENT_GATEWAY', gateway)
    monkeypatch.setattr(scoped_catalog, 'internal_tool_block_leaves', lambda *args, **kwargs: [
        {'name': 'read_text_file', 'block': leaf, 'mode': 'read'},
        {'name': 'unused_read', 'block': leaf, 'mode': 'read'},
    ])
    dispatched = []
    def load(args):
        dispatched.append(args)
        return composition.INTERNAL_TOOL_BLOCKS.load(args)
    gateway.register_tool('vrcforge_load_internal_tool_block', 'When to use: browse. When NOT to use: write.', 'read/debug', load, effect="session")
    gateway.turns._runtime_planner._catalog = FakeCatalog(planning=PlannerCatalogSnapshot(visible_tools=tools, routable_tools=tools))
    bind_tool_blocks(monkeypatch, composition, gateway)
    model.replies = iter([
        call('missing', 'load_internal_tool_block', {'block': leaf}),
        call('browse', 'load_internal_tool_block', {'block': leaf, 'tools': []}),
        call('selected', 'load_internal_tool_block', {'block': 'wrong', 'tools': [
            'read_text_file', 'vrcforge_read_text_file', 'read_text_file', 'missing_read']}),
        call('read', 'read_text_file', {'path': 'fixture.txt'}), finish,
    ])
    result = run(gateway, tmp_path, maxAgenticTurns=8)
    assert result['plan']['nextStep'] == 'done'
    assert len(dispatched) == 2  # Missing tools rejected before handler dispatch.
    assert len(invoked) == 1
    assert gateway.runtime_sessions.internal_tool_selections('native-session')[leaf] == ['read_text_file']
    for i, request in enumerate(model.requests):
        definitions = {item['function']['name']: item['function'] for item in request['tools']}
        assert definitions['load_internal_tool_block']['parameters']['required'] == ['tools']
        assert 'unused_read' not in definitions
        assert 'read_text_file' not in definitions
        if i >= 3:
            assert 'call_tool' in definitions
    selected = next(m for m in model.requests[3]['messages']
                    if m.get('tool_call_id') == 'selected')
    observation = json.loads(selected['content'])['observations'][0]
    assert observation['unavailableTools'] == ['missing_read']
    loaded = observation['loadedToolDefinitions']
    assert [tool['name'] for tool in loaded] == ['read_text_file']
    assert loaded[0]['parameters'] == next(tool.input_schema for tool in tools
                                            if tool.name == 'read_text_file')
    rejection = next(m for m in model.requests[1]['messages'] if m.get('tool_call_id') == 'missing')
    assert 'missing_required' in rejection['content']
    assert 'tools' in rejection['content']
