from backend.unity import checkpoint_io
from copy import copy
import pytest
from backend.common import values as backend_values
from backend.host import composition as server
import backend.unity.import_jobs as import_jobs
from agent_completion_verifier import UnityConsoleCompletionVerifier
from test_console_baseline_provenance import snapshot
from test_external_mcp_apply_recovery import _gateway, _project

NAME='vrcforge_refresh_asset_database'

@pytest.mark.parametrize('mode', ['package_resolution', 'importer_restoration'])
def test_registered_project_refresh_creates_checkpoint_before_dispatch(tmp_path, monkeypatch, mode):
    gateway = _gateway(tmp_path)
    project = _project(tmp_path)
    gateway._write_handlers[NAME] = copy(server.AGENT_GATEWAY._write_handlers[NAME])
    service = gateway.approval_transactions
    (project/'Packages/manifest.json').write_text('{}', encoding='utf-8')
    order = []
    def prepare(root, checkpoint_asset_paths=None, *, checkpoint_files=None):
        assert root == project
        assert checkpoint_asset_paths is None
        assert checkpoint_files is None
        order.append('prepare_full_project')
        return {'ok': True, 'projectPath': str(root)}
    monkeypatch.setattr(checkpoint_io, 'prepare_unity_checkpoint_sync', prepare)
    reads = [snapshot(), snapshot(), snapshot()]
    monkeypatch.setattr(server, 'UNITY_CONSOLE_COMPLETION_VERIFIER', UnityConsoleCompletionVerifier(
        lambda _: reads.pop(0), timeout_seconds=2, sleep=lambda _: None))
    def transport(*args, **kwargs):
        order.append('dispatch')
        return {'ok': True, 'status': 'done', 'completionKnown': True,
                'mutationStarted': False, 'committed': True, 'commitState': 'none'}
    monkeypatch.setattr(type(service), '_call_external_mcp_write_handler', transport)
    changes = {'resolvePackages': True} if mode == 'package_resolution' else {
        'resolvePackages': False,
        'reimportAssets': [dict(item(), restoreScriptedImporterReference={
            'scriptGuid': 'c'*32, 'expectedMetadataSha256': 'd'*64})],
    }
    prepared = service.prepare_external_mcp_write(NAME, {'projectPath': str(project), **changes})
    assert order == []
    result = service.execute_prepared_external_mcp_write(prepared)
    assert result["status"] == "pending"
    assert order == ['prepare_full_project', 'dispatch']
    assert result.get('checkpoint'), result
def item():
    return {'assetPath':'Assets/Editor/AnyScript.cs','guid':'a'*32,'expectedImporterType':'UnityEditor.MonoImporter'}

@pytest.mark.parametrize('changes,checkpoint', [
    ({},False),({'resolvePackages':False},False),({'resolvePackages':True},True),
    ({'resolvePackages':0},True),({'resolve_packages':True},True),
    ({'reimportAssets':[]},True),({'reimportAssets':[dict(item(),unexpected=True)]},True),
    ({'reimportAssets':[dict(item(),restoreScriptedImporterReference={'scriptGuid':'c'*32,'expectedMetadataSha256':'d'*64})]},True),
    ({'reimportAssets':None},True),
])
def test_registered_policy_follows_actual_operation(changes,checkpoint):
    from backend.approval.transactions import _requires_pre_write_checkpoint
    args={'projectPath':'D:/Project','reimportAssets':[item()],**changes}
    assert _requires_pre_write_checkpoint(server.AGENT_GATEWAY._write_handlers[NAME],args) is checkpoint


@pytest.mark.parametrize('exact_reimport',[False,True])
def test_production_registration_approval_execute_pure_reimport_never_checkpoints(tmp_path,monkeypatch,exact_reimport):
    gateway=_gateway(tmp_path);project=_project(tmp_path)
    gateway._write_handlers[NAME]=copy(server.AGENT_GATEWAY._write_handlers[NAME]);service=gateway.approval_transactions
    reads=[snapshot(),snapshot(),snapshot()]
    monkeypatch.setattr(server,'UNITY_CONSOLE_COMPLETION_VERIFIER',UnityConsoleCompletionVerifier(lambda _:reads.pop(0),timeout_seconds=2,sleep=lambda _:None))
    monkeypatch.setattr(type(service),'_create_pre_write_checkpoint',lambda *_:pytest.fail('global-save checkpoint invoked'))
    calls=[]
    def transport(*args,**kwargs):
        calls.append(args)
        return {'ok':True,'status':'done','completionKnown':True,'mutationStarted':False,'committed':True,'commitState':'none'}
    monkeypatch.setattr(type(service),'_call_external_mcp_write_handler',transport)
    args={'projectPath':str(project),'resolvePackages':False,'reimportAssets':[item()]}
    if not exact_reimport:args.pop('reimportAssets')
    prepared=service.prepare_external_mcp_write(NAME,args)
    assert calls==[]
    assert prepared['approvedUnityExecutionPlan']['calls'][0]['toolName']=='vrc_refresh_asset_database'
    result=service.execute_prepared_external_mcp_write(prepared)
    assert result["status"] == "pending"
    assert len(calls)==1
    assert not result.get('checkpoint')
    assert not result.get('recovery')


def test_registered_reimport_disconnected_external_call_rejected(tmp_path):
    gateway=_gateway(tmp_path);project=_project(tmp_path)
    gateway._write_handlers[NAME]=copy(server.AGENT_GATEWAY._write_handlers[NAME])
    config = gateway.external_config.ensure_config()
    config.enabled = False
    gateway.external_config.save_config(config)
    from backend.tools.contracts import AgentGatewayError
    with pytest.raises(AgentGatewayError, match="Gateway is disabled"):
        gateway.external_tools.call_external_mcp_tool(NAME, {'projectPath': str(project), 'reimportAssets': [item()]})



def test_default_refresh_no_longer_saves_assets_in_core():
    from pathlib import Path
    source=(Path(__file__).parents[1]/'Assets/VRCForge/Editor/OutfitPackageImporter.cs').read_text(encoding='utf-8')
    body=source.split('private static void RunScheduledRefresh()',1)[1].split('private static void TryCompleteScheduledRefresh()',1)[0]
    assert 'AssetDatabase.SaveAssets' not in body
    assert 'AssetDatabase.Refresh();' in body

@pytest.mark.parametrize('capability,allowed', [(None,False),(True,False),(False,True)])
def test_default_refresh_checks_loaded_core_semantics_before_dispatch(monkeypatch,capability,allowed):
    from types import SimpleNamespace
    from backend.tools.contracts import AgentGatewayError
    settings=SimpleNamespace(unity_project_path='D:/Project',unity_mcp_timeout_seconds=30)
    monkeypatch.setattr(import_jobs,'load_dashboard_settings',lambda _:settings)
    monkeypatch.setattr(import_jobs,'build_agent_connection_request',lambda p:p)
    class Client:
        def __init__(self,*a,**k):pass
        def core_info(self):return {} if capability is None else {'assetDatabaseRefreshSavesDirtyAssets':capability}
    monkeypatch.setattr(import_jobs,'UnityMcpCoreClient',Client)
    calls=[]
    monkeypatch.setattr(import_jobs,'invoke_unity_mcp',lambda *a:calls.append(a) or {'ok':True})
    monkeypatch.setattr(backend_values,'extract_tool_result_payload',lambda p:p)
    monkeypatch.setattr(import_jobs,'poll_unity_async_job_sync',lambda *a,**k:{'status':'running'})
    if allowed:
        import_jobs.refresh_asset_database_sync({'projectPath':'D:/Project'})
        assert len(calls)==1
    else:
        with pytest.raises(AgentGatewayError,match='non-saving refresh'):
            import_jobs.refresh_asset_database_sync({'projectPath':'D:/Project'})
        assert calls==[]
