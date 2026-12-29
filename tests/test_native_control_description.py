from backend.context import native as native_context
from backend.context import prompt as legacy_prompt
import json

import pytest

from backend.agent.planner import RuntimePlannerService
from backend.tools.contracts import PlannerCatalogSnapshot


class Catalog:
    def read(self, *args, **kwargs):
        return PlannerCatalogSnapshot()


@pytest.mark.parametrize('layer,plan_mode,expected', [
    ('planning', False, ['reply', 'shell', 'correct', 'enter_execution']),
    ('execution', False, ['reply', 'shell', 'correct']),
    ('planning', True, ['reply', 'correct']),
])
def test_native_control_schema_is_fixed_and_runtime_state_describes_allowed_actions(layer, plan_mode, expected):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    request, _ = native_context.build_native_plan_request(planner.projection, [], observe={'planMode': plan_mode},
        exposure_layer=layer, project_context_active=True, project_path='C:/fixture',
        internal_tool_blocks=['core'], global_instructions='', project_instructions='')
    control = request['tools'][-1]['function']
    action = control['parameters']['properties']['action']
    assert action['enum'] == ['reply', 'shell', 'correct', 'enter_execution']
    assert [tool['function']['name'] for tool in request['tools']] == [
        'load_internal_tool_block', 'unload_internal_tool_block', 'call_tool', 'call_batch', 'vrcforge_runtime_action']
    prefix = 'Current runtime state (data): '
    state_message = next(message for message in request['messages']
                         if message.get('role') == 'system' and message.get('content', '').startswith(prefix))
    state = json.loads(state_message['content'][len(prefix):])
    assert state['allowedRuntimeActions'] == expected
    for name in ('reply', 'shell', 'correct', 'enter_execution'):
        assert name in action['description']
        assert name in control['description']
    assert 'When to use:' in control['description']
    assert 'When NOT to use:' in control['description']
    assert 'ordinary tool operations; use call_batch or call_tool' in control['description']
    assert 'never grants permissions' in control['description']
    assert 'enter execution through vrcforge_runtime_action' not in request['instructions']
    assert 'In user-selected Plan, inspect and deliver the plan.' in request['instructions']
    assert 'performs no write' in action['description']
    assert 'does not bypass approval' in action['description']
    if plan_mode:
        assert 'Shell is unavailable.' in state['modeConstraint']
        assert 'do not use shell or enter_execution in user-selected Plan' in control['description']
    if layer == 'execution':
        assert 'enter_execution' not in state['allowedRuntimeActions']


@pytest.mark.parametrize("execution_mode", ["approval", "auto", "roslyn_full_auto"])
def test_permission_and_checkpoint_use_host_state_in_both_protocols(execution_mode):
    planner = RuntimePlannerService(catalog=Catalog(), desktop=None)
    observe = {"runtime": {"executionMode": execution_mode, "gatewayEnabled": False},
               "checkpointChoice": {"mode": "skip", "quote": "omit actual user quote"}}
    request, _ = native_context.build_native_plan_request(planner.projection,
        [], observe=observe, exposure_layer="planning", project_context_active=False, project_path=None,
        internal_tool_blocks=["core"], global_instructions="", project_instructions="",
    )
    state = json.loads(request["messages"][-1]["content"].split(": ", 1)[1])
    legacy = legacy_prompt.build_llm_plan_prompt(planner.projection, "inspect", [], observe=observe, project_context_active=False)
    assert state["executionMode"] == execution_mode
    assert state["checkpointChoice"] == {"mode": "skip"}
    legacy_state = next(line for line in legacy.splitlines() if line.startswith("Current operation state (data): "))
    assert json.loads(legacy_state.split(": ", 1)[1]) == {
        "checkpointChoice": {"mode": "skip"}, "executionMode": execution_mode,
    }
    assert "gatewayEnabled" not in request["messages"][-1]["content"]
    assert "omit actual user quote" not in legacy
