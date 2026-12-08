"""Explicit checkpoint scope at every direct source call and real FX preflight."""
from backend.unity import checkpoint_footprint, checkpoint_io
import ast
from copy import deepcopy
from pathlib import Path
import pytest
import dashboard_server as server

def test_all_source_calls_explicitly_pass_required_checkpoint_files():
    root=Path(__file__).resolve().parents[1]
    files=[*root.glob('*.py'),*root.joinpath('tests').rglob('*.py'),*root.joinpath('tools').rglob('*.py'),*root.joinpath('scripts').rglob('*.py')]
    import inspect
    signature = inspect.signature(checkpoint_io.prepare_unity_checkpoint_sync)
    scope = signature.parameters["checkpoint_files"]
    assert scope.kind == inspect.Parameter.KEYWORD_ONLY and scope.default is None
    calls = 0
    for path in files:
        source = path.read_text(encoding="utf-8-sig")
        if "prepare_unity_checkpoint_sync" not in source:
            continue
        for node in ast.walk(ast.parse(source)):
            if not isinstance(node, ast.Call):
                continue
            name = node.func.id if isinstance(node.func, ast.Name) else getattr(node.func, "attr", "")
            if name == "prepare_unity_checkpoint_sync":
                bound = signature.bind(*node.args, **{key.arg: key.value for key in node.keywords})
                if "checkpoint_files" not in bound.arguments:
                    bound.apply_defaults()
                    assert bound.arguments["checkpoint_files"] is None
                calls += 1
    assert calls > 0

@pytest.mark.parametrize('batch',[False,True])
def test_real_fx_scope_reaches_keyword_only_preflight_without_meta(tmp_path,monkeypatch,batch):
    controller='Assets/Controllers/Temporary.controller'
    edit={'action':'update_state','layerName':'Left Hand','stateName':'Fist','speed':0.75}
    args={'projectPath':str(tmp_path),'controllerPath':controller,'_checkpointTargetTool':'vrcforge_manage_fx_animator',**({'edits':[edit]} if batch else edit)}
    before=deepcopy(args);seen=[]
    def prepare(root,checkpoint_asset_paths=None,*,checkpoint_files):
        seen.append((root,checkpoint_asset_paths,checkpoint_files));return {'ok':True}
    monkeypatch.setattr(checkpoint_io,'prepare_unity_checkpoint_sync',prepare)
    assert checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path,args)=={'ok':True}
    assert seen==[(tmp_path,None,[controller])]
    assert args==before

def test_unknown_scope_blocks_without_calling_unity(tmp_path,monkeypatch):
    monkeypatch.setattr(checkpoint_io,'prepare_unity_checkpoint_sync',lambda *a,**kw:pytest.fail('unknown scope must never reach Unity'))
    result=checkpoint_footprint.prepare_authoritative_unity_checkpoint_sync(tmp_path,{'toolName':'vrc_set_gameobject_active','arguments':{}})
    assert result['ok'] is False and result['blocking'] is True and result['code']=='checkpoint_scope_unresolved'

def test_empty_explicit_scope_blocks_before_core_io(tmp_path,monkeypatch):
    monkeypatch.setattr(checkpoint_io,'UnityMcpCoreClient',lambda *a,**kw:pytest.fail('empty scope must never reach Core'))
    result=checkpoint_io.prepare_unity_checkpoint_sync(tmp_path,checkpoint_files=[])
    assert result['ok'] is False and result['code']=='checkpoint_scope_unresolved'
