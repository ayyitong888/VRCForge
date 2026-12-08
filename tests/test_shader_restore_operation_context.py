"""Real prepared restore dispatch with request-local target; only scan/transport are replaced."""
from types import SimpleNamespace
import pytest
from backend.unity import shaders as unity_shaders
from backend.host import composition as d
import backend.unity.tuning as tuning
from operation_context import bind_operation_context
from test_shader_persisted_receipt import receipt

@pytest.mark.parametrize("drift",[False,True])
def test_restore_retains_external_context_scope(monkeypatch,drift):
    avatar="Scene/A"
    target={"scope":"avatar","avatar":{"exactHierarchyPath":avatar},"scene":{"assetPath":"Assets/Scene.unity","guid":"scene-guid"}}
    inventory={"materials":[{"material_id":"mat_skin","item_path":"Scene/A/Body","renderer_scene_path":"Assets/Scene.unity","renderer_scene_guid":"scene-guid","renderer_component_id":"component-id"}]}
    stack={avatar:[[{"material_id":"mat_skin","semantic_property":"smoothness","after":0.2}]]}
    monkeypatch.setattr(tuning.DASHBOARD_RUNTIME,"shader_undo_stack",stack)
    monkeypatch.setattr(unity_shaders,"load_dashboard_settings",lambda _:SimpleNamespace())
    scans=[]
    def scan(*a,**kw):scans.append(kw);return inventory
    monkeypatch.setattr(unity_shaders,"scan_shader_materials_direct",scan)
    calls=[]
    def apply(*args):
        calls.append(args)
        result=receipt([{"material_id":"mat_skin","semantic_property":"smoothness","before":0.8,"after":0.2}])
        result["avatarPath"]=avatar
        return result
    monkeypatch.setattr(unity_shaders,"apply_shader_material_tuning_direct",apply)
    prepared,_=unity_shaders.prepare_shader_material_restore_request({"avatar_path":avatar,"executionTarget":target},None)
    prepared.pop("executionTarget")  # Actual backend.approval.transactions external dispatch contract.
    if drift:inventory["materials"][0]["renderer_scene_guid"]="different-scene"
    with bind_operation_context("restore-test",target):
        if drift:
            with pytest.raises(Exception,match="outside the bound scene/Avatar"):
                unity_shaders.restore_shader_material_plan_approved_sync(prepared)
            assert calls==[] and len(stack[avatar])==1
        else:
            result=unity_shaders.restore_shader_material_plan_approved_sync(prepared)
            assert result["ok"] is True and result["persistedReadback"] is True
            assert len(calls)==1 and stack[avatar]==[]
    assert len(scans)==2
