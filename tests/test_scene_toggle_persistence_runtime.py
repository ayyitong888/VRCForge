"""Production toggle handler with explicit Unity persistence doubles, not live Unity."""
from backend.unity import backup

from backend.unity import outfits
import json
import os
from pathlib import Path
import shutil
import subprocess

from test_curve_fx_authoring_runtime_contract import method

ROOT = Path(__file__).resolve().parents[1]


def test_single_preview_sends_exact_approved_arguments(monkeypatch):
    from backend.host import composition as server
    from backend.unity.visibility_batch import build_toggle_scene_object_core_request

    sent = []
    monkeypatch.setattr(backup, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(server.DASHBOARD_LOGS, "emit_log", lambda *_: None)
    monkeypatch.setattr(outfits, "invoke_unity_mcp", lambda _, tool, args: sent.append(args))
    monkeypatch.setattr(outfits.backend_values, "extract_tool_result_payload", lambda _: {"ok": True})
    for preview in (True, False):
        args = {"objectPath": "Avatar/Hat", "active": False, "editModePreview": preview}
        backup.toggle_scene_object_sync(args)
        assert sent[-1] == build_toggle_scene_object_core_request(args)


def test_rejected_preview_does_not_create_a_write_in_the_next_turn():
    from agent_task_loop import AgentTaskLoop
    from backend.approval.transactions import _reconcile_failure_outcome

    facts = {"status": "not_executed", "mutationStarted": False, "committed": False,
             "persistenceState": "not_started", "checkpointRecoveryRequired": False,
             "temporaryCleanupRequired": False, "safeToRetry": False}
    result = {"ok": False, "status": "failed", "error": "Request refused before dispatch."}
    outcome = _reconcile_failure_outcome(result, facts, fallback_summary="Rejected")
    task = AgentTaskLoop("Inspect", _actions={"a": {
        "actionId": "a", "kind": "write", "status": "failed", "tool": "change", "outcome": outcome,
    }})
    assert not task.pending_obligations()
    assert outcome["safeToRetry"] is False and outcome["persistenceState"] == "not_started"
    task.require_action(kind="write", tool="change", action_id="a")
    assert task.pending_obligations()


def test_public_toggle_preserves_verified_core_receipt(monkeypatch):
    from backend.host import composition as server
    payload = {'objectPath': 'Avatar/Hat', 'active': True, 'saved': True,
               'verified': True, 'persistedReadback': True,
               'readback': {'persisted': True, 'data': {'active': True}}}
    monkeypatch.setattr(backup, 'load_dashboard_settings', lambda *_: object())
    calls = []
    monkeypatch.setattr(outfits, 'toggle_scene_object_direct', lambda *args: (calls.append(args) or payload))
    monkeypatch.setattr(server.DASHBOARD_LOGS, 'emit_log', lambda *_: None)
    result = backup.toggle_scene_object_sync({'objectPath': 'Avatar/Hat', 'active': True})
    assert result['verified'] is True
    assert result['readback'] == payload['readback']
    assert result['result'] == payload
    assert calls[0][1] == {"objectPath": "Avatar/Hat", "active": True, "saveAssets": False}


def test_public_toggle_can_explicitly_use_ephemeral_editor_state(monkeypatch):
    from backend.host import composition as server
    payload = {'objectPath': 'Avatar/Hat', 'active': False, 'saved': False, 'pending': True}
    calls = []
    monkeypatch.setattr(backup, 'load_dashboard_settings', lambda *_: object())
    monkeypatch.setattr(outfits, 'toggle_scene_object_direct', lambda *args: (calls.append(args) or payload))
    monkeypatch.setattr(server.DASHBOARD_LOGS, 'emit_log', lambda *_: None)
    result = backup.toggle_scene_object_sync({'objectPath': 'Avatar/Hat', 'active': False, 'saveAssets': False})
    assert result['ok'] is True
    assert result['saveAssets'] is False
    assert result['result']['pending'] is True
    assert calls[0][1] == {"objectPath": "Avatar/Hat", "active": False, "saveAssets": False}
    handler = server.AGENT_GATEWAY._write_handlers['vrcforge_toggle_scene_object']
    assert handler.pre_write_checkpoint_required is False
    assert handler.unity_undo_tool == 'vrc_toggle_scene_object'


def test_ephemeral_toggle_uses_real_approval_apply_without_checkpoint(tmp_path, monkeypatch):
    from backend.host import composition as server
    from backend.host.gateway import AgentGateway

    project = tmp_path / "UnityProject"
    (project / "Assets").mkdir(parents=True)
    (project / "Packages").mkdir()
    (project / "ProjectSettings").mkdir()
    (project / "Packages" / "manifest.json").write_text("{}", encoding="utf-8")
    (project / "ProjectSettings" / "ProjectVersion.txt").write_text("m_EditorVersion: 2022.3.22f1\n", encoding="utf-8")
    gateway = AgentGateway(tmp_path / "config" / "gateway.json", tmp_path / "audit")
    checkpoint_calls = []
    unity_calls = []

    monkeypatch.setattr(backup, "load_dashboard_settings", lambda *_: object())
    monkeypatch.setattr(outfits, "toggle_scene_object_direct", lambda *args: (
        unity_calls.append(args) or {**args[1], "saved": False,
                                     "inMemoryReadback": True, "readbackVerified": True, "sceneSaved": False}
    ))
    gateway.approval_transactions.checkpoint_prepare_handler = lambda *_: (
        checkpoint_calls.append(True) or {"ok": True}
    )
    gateway.approval_transactions.register_write_handler(
        "vrcforge_toggle_scene_object",
        "When to use: temporary toggle. When NOT to use: persisted authoring.",
        "medium",
        backup.toggle_scene_object_sync,
        unity_undo_tool=server.AGENT_GATEWAY._write_handlers["vrcforge_toggle_scene_object"].unity_undo_tool,
    )

    def apply(save_assets: bool):
        requested = gateway.approval_transactions.create_apply_request({
            "target_tool": "vrcforge_toggle_scene_object",
            "arguments": {
                "projectPath": str(project), "objectPath": "Avatar/Hat",
                "active": not save_assets, "saveAssets": save_assets,
            },
        })
        approval_id = requested["approval"]["id"]
        gateway.approval_transactions.approve(approval_id)
        return gateway.approval_transactions.apply_approved({"approval_id": approval_id})

    ephemeral = apply(False)
    assert ephemeral["approval"]["checkpointSkipReason"] == "unity_undo"
    assert ephemeral["result"]["saved"] is False
    assert ephemeral["result"]["readbackVerified"] is True
    assert checkpoint_calls == []
    assert unity_calls[-1][1]["saveAssets"] is False

    legacy = apply(True)
    assert legacy["result"]["active"] is False
    assert legacy["result"]["saved"] is False
    assert legacy["result"]["sceneSaved"] is False
    assert legacy["approval"]["checkpointSkipReason"] == "unity_undo"
    assert checkpoint_calls == []
    assert unity_calls[-1][1]["saveAssets"] is True


def test_toggle_schema_and_descriptions_reach_internal_and_external_agents():
    from backend.host import composition as server

    external = {
        tool["name"]: tool
        for tool in server.AGENT_GATEWAY.build_external_mcp_tools("execution", tool_blocks=["*"])
    }
    internal = {tool["name"]: tool for tool in server.AGENT_GATEWAY.registry_projection.build_tool_registry()["tools"]}
    for name in ("vrcforge_toggle_scene_object", "vrcforge_set_gameobject_active"):
        assert name in external
        assert name in internal
        from backend.external.catalog import CONTEXT_PROPERTY
        from backend.external.gateway_catalog import _external_project_input_schema
        public_schema = external[name]["inputSchema"]
        projected = _external_project_input_schema(name, internal[name]["inputsSchema"])
        assert public_schema == {**projected, "properties": {**projected.get("properties", {}), "contextId": CONTEXT_PROPERTY}}
        assert "projectPath" not in public_schema.get("required", [])
        assert public_schema["properties"]["projectPath"]["minLength"] == 1
        description = external[name]["description"]
        assert "When to use:" in description
        assert "When NOT to use:" in description
    assert "saveAssets" in external["vrcforge_toggle_scene_object"]["inputSchema"]["properties"]
    assert "never saves the scene, even when saveAssets is supplied" in external["vrcforge_toggle_scene_object"]["description"]
    assert "saveAssets=false" in external["vrcforge_set_gameobject_active"]["description"]


def test_toggle_uses_scoped_verified_save_and_preserves_unsaved_mode(tmp_path):
    source = (ROOT / 'Assets/VRCForge/Editor/AvatarControlScanner.cs').read_text(encoding='utf-8')
    source = source[source.index('public static class SceneObjectToggler'):]
    body = method(source, 'public static object HandleCommand(JObject @params)')
    helpers = method(source, 'private static string GetTransformPath') + method(source, 'private static string NormalizePath')
    code = r'''using System;using System.Linq;using System.Collections.Generic;using Newtonsoft.Json.Linq;
class Scene {public bool isLoaded=true; public bool IsValid()=>true;}
class GameObject {public Scene scene=new Scene(); public bool activeSelf;public Transform transform;public void SetActive(bool a){activeSelf=a;}}
class Transform {public string name="Hat";public Transform parent;public GameObject gameObject=new GameObject();public Transform(){gameObject.transform=this;}}
class Resources {public static T[] FindObjectsOfTypeAll<T>()=>new[]{(T)(object)Probe.Target};}
class EditorUtility {public static bool IsPersistent(object o)=>false;public static void SetDirty(object o){}}
class Undo {public static void RecordObject(object o,string s){} public static void FlushUndoRecordObjects(){}}
class EditorSceneManager {public static void MarkSceneDirty(Scene s){} public static bool SaveOpenScenes(){Probe.GlobalSaves++;return true;}}
class AssetDatabase {public static void SaveAssets(){Probe.GlobalSaves++;}}
class ComponentCrudCore {public static GameObject ResolveGameObject(string s){Probe.LastPath=s;return Probe.Target.gameObject;}}
class VRCForgeToolResult { public static VRCForgeToolResult FailedWithException(string code,string message,System.Exception exception,object payload=null)=>Failed(message,payload); public static VRCForgeToolResult FailedWithException(string message,System.Exception exception,object payload=null)=>Failed(message,payload); public bool IsSuccessful;public object Payload;public static VRCForgeToolResult Completed(string s,object p=null)=>new VRCForgeToolResult{IsSuccessful=true,Payload=p};public static VRCForgeToolResult Failed(string s,object p=null)=>new VRCForgeToolResult{IsSuccessful=false,Payload=p};}
class SetGameObjectActiveTool {public static object HandleCommand(JObject p){Probe.LastPath=p.Value<string>("gameObjectPath");Probe.ScopedSaves++;if(Probe.Fail)return VRCForgeToolResult.Failed("save failed");var old=Probe.Target.gameObject.activeSelf;Probe.Target.gameObject.SetActive(p.Value<bool>("active"));return VRCForgeToolResult.Completed("in memory",new{gameObjectPath="Hat",oldActive=old,newActive=Probe.Target.gameObject.activeSelf,saved=false,sceneSaved=false,inMemoryReadback=true,readbackVerified=true,persistedReadback=false,scenePath="Assets/Main.unity",sceneGuid="scene-guid",sceneHandle=1});}}
class SceneObjectCopyCore {public const string SceneNotSavedNotice = "改动在内存里，场景还没保存";}
class Probe {public static Transform Target=new Transform();public static int GlobalSaves,ScopedSaves;public static bool Fail;public static string LastPath;
''' + body + helpers + r'''
static int Main(){var request=JObject.FromObject(new{objectPath="Hat",active=true});
var r=(VRCForgeToolResult)HandleCommand(request);var p=JObject.FromObject(r.Payload);
if(!r.IsSuccessful||GlobalSaves!=0||ScopedSaves!=1||p.Value<bool?>("saved")!=false||p.Value<bool?>("sceneSaved")!=false||p.Value<bool?>("inMemoryReadback")!=true||p.Value<bool?>("readbackVerified")!=true||p.Value<bool?>("persistedReadback")!=false||p.Value<bool?>("verified")!=true||p.Value<bool?>("pending")!=false||p.Value<string>("sceneSaveNotice")!=SceneObjectCopyCore.SceneNotSavedNotice)throw new Exception("toggle lacked verified in-memory receipt");
Fail=true;r=(VRCForgeToolResult)HandleCommand(request);if(r.IsSuccessful)throw new Exception("failure reported success");
Fail=false;request["saveAssets"]=false;request["active"]=false;var prior=ScopedSaves;r=(VRCForgeToolResult)HandleCommand(request);p=JObject.FromObject(r.Payload);
if(!r.IsSuccessful||ScopedSaves!=prior+1||p.Value<bool>("saved")||p.Value<bool>("pending")||Target.gameObject.activeSelf)throw new Exception("in-memory path changed contract");
foreach(var exact in new[]{"Avatar/Part ","Avatar/Part"}){request["objectPath"]=exact;foreach(var save in new[]{false,true}){request["saveAssets"]=save;r=(VRCForgeToolResult)HandleCommand(request);if(!r.IsSuccessful||LastPath!=exact)throw new Exception("toggle changed exact path: ["+LastPath+"]");}}
request.Remove("active");r=(VRCForgeToolResult)HandleCommand(request);if(r.IsSuccessful)throw new Exception("missing active mutated target");
Console.WriteLine("PASS toggle verified in-memory receipt without auto-save");return 0;}}
'''
    base = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'dotnet'
    compiler = sorted((base / 'sdk').glob('*/Roslyn/bincore/csc.dll'))[-1]
    refs = sorted((base / 'packs/Microsoft.NETCore.App.Ref').glob('*/ref/netcoreapp3.1'))[-1]
    newtonsoft = compiler.parents[2] / 'Newtonsoft.Json.dll'
    dotnet = shutil.which('dotnet')
    (tmp_path / 'Probe.cs').write_text(code, encoding='utf-8')
    dll = tmp_path / 'Probe.dll'
    command = [dotnet, str(compiler), '-nologo', '-target:exe', '-nostdlib+', f'-out:{dll}', f'-r:{newtonsoft}'] + [f'-r:{p}' for p in refs.glob('*.dll')] + [str(tmp_path / 'Probe.cs')]
    built = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stdout + built.stderr
    shutil.copy2(newtonsoft, tmp_path / 'Newtonsoft.Json.dll')
    (tmp_path / 'Probe.runtimeconfig.json').write_text(json.dumps({'runtimeOptions': {'tfm': 'netcoreapp3.1', 'framework': {'name': 'Microsoft.NETCore.App', 'version': '3.1.0'}}}), encoding='utf-8')
    ran = subprocess.run([dotnet, str(dll)], capture_output=True, text=True, timeout=30)
    assert ran.returncode == 0, ran.stdout + ran.stderr
