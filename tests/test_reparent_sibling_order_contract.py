"""Sorting keeps exact arguments and object identity through the real boundaries."""

from types import SimpleNamespace
import pytest
from jsonschema import Draft202012Validator
from backend.common import values as backend_values
from backend.unity import scene as unity_scene
from backend.host import composition
from mcp_tool_descriptor import identity_scope, standardize_tool_descriptor
from unity_tool_schema_projection import canonical_unity_write_tool_input_schema
from unity_execution_plans_scene import build_scene_execution_plan, sibling_index_arguments
from unity_write_input_schemas import EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS
from unity_mcp_core_client import UnityMcpCoreClient, UnityMcpCoreError

@pytest.mark.parametrize('index',[0,2])
def test_reparent_preserves_exact_index_through_public_and_approved_callbacks(index, monkeypatch):
    params = {
        'gameObjectPath': 'Avatar/C', 'scenePath': 'Assets/Main.unity',
        'globalObjectId': 'GlobalObjectId_TestChild', 'newParentPath': 'Avatar',
        'newParentGlobalObjectId': 'GlobalObjectId_TestParent', 'siblingIndex': index,
    }
    plan=build_scene_execution_plan('vrcforge_reparent_gameobject',params)
    assert plan[0][1]['siblingIndex']==index
    for field in ('scenePath', 'globalObjectId', 'newParentGlobalObjectId'):
        assert plan[0][1][field] == params[field]
    calls = []
    monkeypatch.setattr(unity_scene, 'load_dashboard_settings', lambda _: SimpleNamespace())
    monkeypatch.setattr(unity_scene, 'emit_log', lambda *_args: None)

    def invoke(_settings, tool, arguments, **_kwargs):
        calls.append((tool, arguments))
        return backend_values.McpResult(0, '', '', {'structuredContent': {'ok': True}})

    monkeypatch.setattr(unity_scene, 'invoke_unity_mcp', invoke)
    assert composition.AGENT_GATEWAY._write_handlers['vrcforge_reparent_gameobject'].handler(params)['ok']
    assert calls==plan
    assert identity_scope('vrcforge_reparent_gameobject',write=True,arguments=params)=='object'

@pytest.mark.parametrize('value',[-1,True,1.2,'1'])
def test_invalid_indices_are_rejected_before_execution(value):
    params={'gameObjectPath':'Avatar/C','newParentPath':'Avatar','siblingIndex':value}
    with pytest.raises(ValueError):build_scene_execution_plan('vrcforge_reparent_gameobject',params)
    schema=EXTERNAL_MCP_WRITE_TOOL_INPUT_SCHEMAS['vrcforge_reparent_gameobject']
    assert list(Draft202012Validator(schema).iter_errors({'projectPath':'fixture',**params}))


def test_optional_index_does_not_invent_zero_or_change_legacy_request():
    call=build_scene_execution_plan('vrcforge_reparent_gameobject',{'gameObjectPath':'Avatar/C','newParentPath':'Other'})[0][1]
    assert 'siblingIndex' not in call
    assert sibling_index_arguments({'sibling_index':0})=={'siblingIndex':0}


def test_model_visible_projection_keeps_sort_argument_and_exact_identity():
    schema=canonical_unity_write_tool_input_schema('vrcforge_reparent_gameobject')
    assert schema['properties']['siblingIndex']['type']=='integer'
    assert schema['properties']['siblingIndex']['minimum']==0
    assert schema['required'] == ['projectPath']
    assert schema['anyOf'] == [{'required': ['gameObjectPath']}, {'required': ['globalObjectId']}]
    validate = Draft202012Validator(schema)
    assert not list(validate.iter_errors({'projectPath': 'fixture', 'globalObjectId': 'GlobalObjectId_Test'}))
    assert list(validate.iter_errors({'projectPath': 'fixture'}))
    descriptor=standardize_tool_descriptor({'name':'vrcforge_reparent_gameobject','inputSchema':schema},write=True)
    assert descriptor['requiredIdentity']['scope']=='object'
    assert descriptor['requiredIdentity']['required'] == ['projectPath']
    assert descriptor['permission']=='RequiresApproval'
    assert descriptor['checkpoint']['required'] is True

@pytest.mark.parametrize('advertised,contract', [(False, '999'), (True, '174')])
def test_sort_capability_comes_from_the_active_catalogue(tmp_path, advertised, contract):
    client=object.__new__(UnityMcpCoreClient)
    client._connection=SimpleNamespace(project_root=tmp_path, tool_contract_version=contract)
    calls=[]
    def request(method,params,**kwargs):
        calls.append((method,params,kwargs))
        if method == 'tools/list':
            properties = {'siblingIndex': {'type': 'integer'}} if advertised else {}
            return {'tools': [{'name': 'vrc_reparent_gameobject',
                               'inputSchema': {'type': 'object', 'properties': properties}}]}
        return {'content':[{'type':'text','text':'ok'}],'isError':False,'structuredContent':{'success':True}}
    client._request=request
    arguments={'gameObjectPath':'Avatar/C','newParentPath':'Avatar','siblingIndex':0}
    context={'approvalId':'approved-sort','checkpointId':'exact-scene-checkpoint'}
    if not advertised:
        with pytest.raises(UnityMcpCoreError, match='siblingIndex'):
            client.call_tool('vrc_reparent_gameobject', arguments, execution_context=context)
        assert [method for method, _, _ in calls] == ['tools/list']
        return
    result=client.call_tool('vrc_reparent_gameobject',arguments,execution_context=context)
    assert result['content'][0]['text']=='ok'
    assert [method for method, _, _ in calls] == ['tools/list', 'tools/call']
    assert calls[1][:2]==('tools/call',{'name':'vrc_reparent_gameobject','arguments':arguments})
    assert calls[1][2]['execution_context']==context


def test_older_core_reparent_without_sort_keeps_existing_request():
    client=object.__new__(UnityMcpCoreClient)
    client._connection=SimpleNamespace(tool_contract_version='174')
    calls=[]
    client._request=lambda method,params,**kwargs:calls.append((method,params)) or {'content':[{'type':'text','text':'ok'}],'isError':False,'structuredContent':{'success':True}}
    arguments={'gameObjectPath':'Avatar/C','newParentPath':'Other'}
    client.call_tool('vrc_reparent_gameobject',arguments)
    assert calls==[('tools/call',{'name':'vrc_reparent_gameobject','arguments':arguments})]
