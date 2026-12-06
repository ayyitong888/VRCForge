"""Production catch code with explicit Unity persistence/identity doubles."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

from test_curve_fx_authoring_runtime_contract import method

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize('scenario', ['restored', 'undo_failed', 'readback_failed', 'parent_drift', 'state_changed'])
def test_prepare_failure_keeps_recovery_until_saved_rollback(tmp_path, scenario):
    asset = 'Assets/VRCForge/Editor/UserAdjustmentHandoffTool.cs'
    revision = os.environ.get('VRCFORGE_HANDOFF_CLEANUP_GIT_REF')
    source = (subprocess.check_output(['git', 'show', f'{revision}:{asset}'], cwd=ROOT, text=True, encoding='utf-8')
              if revision else (ROOT / asset).read_text(encoding='utf-8'))
    cleanup = (method(source, 'private static string StateDigest(')
               + method(source, 'private static bool DeleteOwnedState(')) if 'private static string StateDigest(' in source else ''
    prepare = method(source, 'private static object Prepare(Snapshot s)')
    catch = prepare[prepare.rindex('            catch'):]
    catch = catch[:catch.rfind('}')].strip()
    code = r'''using System;using System.IO;using System.Collections.Generic;using System.Security.Cryptography;
class Transform {public Transform parent;public int localPosition,localRotation,localScale;public void SetParent(Transform p,bool keep){parent=p;}}
class GameObject {public Transform transform=new Transform();public object scene=new object();}
class Snapshot {public GameObject Target;public string TargetId="target";}
class Undo {
 public static int flushCalls, revertCalls;
 public static Action Restore;
 public static void FlushUndoRecordObjects(){flushCalls++;}
 public static void RevertAllDownToGroup(int group){
  if(group!=4)throw new Exception("wrong undo group");
  revertCalls++; Restore();
 }
}
static class SessionState {public static void EraseString(string key){}}
class Probe {static string StateRoot="handoff";
CLEANUP_HELPERS
public static bool ProxyInMemory=true;public static string Scenario;static string Root;static GameObject Target;
static string StatePath(string id)=>Path.Combine(Root,id+".json");
static int ReadVector(int value,string key)=>value;static int ReadQuaternion(int value,string key)=>value;
static GameObject Resolve(string id,string label){if(Scenario=="readback_failed")throw new Exception("readback failed");return Target;}
static void Main(string[] args){Root=args[0];Scenario=args[1];var id="owned";var proxy=new GameObject();var originalParent=new Transform();var target=new Transform{parent=proxy.transform};Target=new GameObject{transform=target};var s=new Snapshot{Target=Target};var state=new Dictionary<string,int>{{"localPosition",1},{"localRotation",2},{"localScale",3}};
var undoGroup=4;
var driftParent=new Transform();
if(Scenario=="parent_drift")target.parent=driftParent;
Undo.Restore=()=>{
 if(Scenario=="undo_failed")throw new IOException("Undo failed");
 ProxyInMemory=false;target.parent=originalParent;
 target.localPosition=1;target.localRotation=2;target.localScale=3;
};
var sceneFile=Path.Combine(Root,"scene.unity");
File.WriteAllText(sceneFile,"original bytes");
File.WriteAllText(StatePath(id),"owned recovery record");
var ownedState=Convert.ToBase64String(SHA256.Create().ComputeHash(File.ReadAllBytes(StatePath(id))));
if(Scenario=="state_changed")File.AppendAllText(StatePath(id)," modified by another writer");
string error="";
try{try{throw new Exception("late in-memory failure");}
''' + catch + r'''
}catch(Exception ex){error=ex.Message;}
if(File.ReadAllText(sceneFile)!="original bytes")throw new Exception("rollback changed disk");
if(Scenario=="restored"){
 if(ProxyInMemory || File.Exists(StatePath(id)) || target.parent!=originalParent ||
    target.localPosition!=1 || target.localRotation!=2 || target.localScale!=3 ||
    error!="late in-memory failure")throw new Exception("rollback was not verified before state deletion");
}else if(!File.Exists(StatePath(id)))throw new Exception("failed rollback deleted recovery state");
if(Scenario=="parent_drift"){
 if(!ProxyInMemory || target.parent!=driftParent || Undo.flushCalls!=0 || Undo.revertCalls!=0)
  throw new Exception("drifted hierarchy was mutated");
}else if(Undo.flushCalls!=1 || Undo.revertCalls!=1)throw new Exception("rollback used the wrong Undo ordering");
if(Scenario=="undo_failed" && (!ProxyInMemory || error!="Undo failed"))throw new Exception("failed Undo concealed");
if(Scenario=="readback_failed" && (ProxyInMemory || error!="readback failed"))throw new Exception("failed readback concealed");
if(Scenario=="state_changed" && (ProxyInMemory || !File.ReadAllText(StatePath(id)).EndsWith("modified by another writer")))
 throw new Exception("changed ownership record was not preserved");
}}
'''
    code = code.replace('CLEANUP_HELPERS', cleanup)
    base = Path(os.environ.get('ProgramFiles', 'C:/Program Files')) / 'dotnet'
    compiler = sorted((base / 'sdk').glob('*/Roslyn/bincore/csc.dll'))[-1]
    refs = sorted((base / 'packs/Microsoft.NETCore.App.Ref').glob('*/ref/netcoreapp3.1'))[-1]
    dotnet = shutil.which('dotnet')
    (tmp_path / 'Probe.cs').write_text(code, encoding='utf-8')
    dll = tmp_path / 'Probe.dll'
    built = subprocess.run([dotnet, str(compiler), '-nologo', '-target:exe', '-nostdlib+', f'-out:{dll}'] + [f'-r:{p}' for p in refs.glob('*.dll')] + [str(tmp_path / 'Probe.cs')], capture_output=True, text=True, timeout=60)
    assert built.returncode == 0, built.stdout + built.stderr
    (tmp_path / 'Probe.runtimeconfig.json').write_text(json.dumps({'runtimeOptions': {'tfm': 'netcoreapp3.1', 'framework': {'name': 'Microsoft.NETCore.App', 'version': '3.1.0'}}}), encoding='utf-8')
    ran = subprocess.run([dotnet, str(dll), str(tmp_path), scenario], capture_output=True, text=True, timeout=30)
    assert ran.returncode == 0, ran.stdout + ran.stderr
