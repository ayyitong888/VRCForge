"""Run the single-asset Core save handler against a tiny AssetDatabase double."""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[1]


def test_single_asset_save_runtime(tmp_path):
    dotnet_root = Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "dotnet"
    compilers = sorted((dotnet_root / "sdk").glob("*/Roslyn/bincore/csc.dll"))
    packs = sorted((dotnet_root / "packs/Microsoft.NETCore.App.Ref").glob("*/ref/netcoreapp3.1"))
    dotnet = shutil.which("dotnet")
    if not dotnet or not compilers or not packs:
        pytest.skip("Local .NET SDK/reference pack required")

    stubs = r'''
using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
namespace UnityEngine {
 public class Object { public string path; public bool dirty, foreign; public int saves; }
 public class GameObject : Object { public bool immutable; }
 public class Component : Object {}
 public static class Resources {
  public static T[] FindObjectsOfTypeAll<T>() where T:Object=>UnityEditor.AssetDatabase.Assets.Values.Concat(UnityEditor.AssetDatabase.Children).OfType<T>().ToArray();
 }
 public enum LogType { Error, Assert, Warning, Log, Exception }
 public static class Application {
  public delegate void LogCallback(string condition,string stackTrace,LogType type);
  public static event LogCallback logMessageReceived;
  public static int ListenerCount=>logMessageReceived?.GetInvocationList().Length??0;
  public static void Emit(string condition,LogType type)=>logMessageReceived?.Invoke(condition,"",type);
 }
}
namespace UnityEditor {
 public class SceneAsset : UnityEngine.Object {}
 public class AssetImporter : UnityEngine.Object {}
 public static class PrefabUtility {
  public static bool IsPartOfPrefabAsset(UnityEngine.Object o)=>o is UnityEngine.GameObject;
  public static bool IsPartOfImmutablePrefab(UnityEngine.Object o)=>((UnityEngine.GameObject)o).immutable;
  public static UnityEngine.GameObject SavePrefabAsset(UnityEngine.GameObject o,out bool success){o.dirty=false;o.saves++;success=true;return o;}
 }
 public static class EditorUtility { public static bool IsDirty(UnityEngine.Object o)=>o.dirty; public static bool IsPersistent(UnityEngine.Object o)=>o.path!=null; }
 public static class AssetDatabase {
  public static readonly Dictionary<string,UnityEngine.Object> Assets=new Dictionary<string,UnityEngine.Object>();
  public static readonly List<UnityEngine.Object> Children=new List<UnityEngine.Object>();
  public static int Loads, Saves; public static bool ThrowOnSave, LeaveDirty;
  public static string SaveLog; public static UnityEngine.LogType SaveLogType;
  public static UnityEngine.Object LoadMainAssetAtPath(string p){Loads++;Assets.TryGetValue(p,out var o);return o;}
  public static string GetAssetPath(UnityEngine.Object o)=>o.path;
  public static bool IsForeignAsset(UnityEngine.Object o)=>o.foreign;
  public static void SaveAssetIfDirty(UnityEngine.Object o){Saves++;o.saves++;if(ThrowOnSave)throw new Exception("save failed");if(SaveLog!=null)UnityEngine.Application.Emit(SaveLog,SaveLogType);if(!LeaveDirty){o.dirty=false;foreach(var child in Children.Where(c=>c.path==o.path&&!(c is AssetImporter)))child.dirty=false;}}
  public static bool WriteImportSettingsIfDirty(string path){foreach(var importer in Children.OfType<AssetImporter>().Where(c=>c.path==path))importer.dirty=false;return true;}
  public static void SaveAssets(){throw new Exception("global save is forbidden");}
 }
}
namespace VRCForge.Core.MCP {
 [AttributeUsage(AttributeTargets.Property)] public sealed class VRCForgeInputAttribute:Attribute {public VRCForgeInputAttribute(string text){} public bool IsRequired{get;set;} public string DefaultLiteral{get;set;}}
 public sealed class VRCForgeToolResult { public string Kind,Code,Message;public object Payload; private VRCForgeToolResult(string k,string c,string m,object p){Kind=k;Code=c;Message=m;Payload=p;}
  public static VRCForgeToolResult Completed(string m,object p=null)=>new VRCForgeToolResult("completed","",m,p);
  public static VRCForgeToolResult RejectedBeforeMutation(string c,string m,string l,string p,object details=null)=>new VRCForgeToolResult("rejected",c,m,new {mutationStarted=false,committed=false,commitState="not_started",details});
  public static VRCForgeToolResult FailedWithCode(string c,string m,object p=null)=>new VRCForgeToolResult("failed",c,m,p);
 }
}
'''
    runner = r'''
using System;using System.Reflection;using Newtonsoft.Json.Linq;using UnityEditor;using UnityEngine;
class Probe {
 static int failures;static void Check(bool ok,string name){Console.WriteLine((ok?"PASS ":"FAIL ")+name);if(!ok)failures++;}
 static object Field(object o,string n)=>o.GetType().GetField(n)?.GetValue(o)??o.GetType().GetProperty(n)?.GetValue(o);
 static VRCForge.Core.MCP.VRCForgeToolResult Call(string path,bool preview=false)=> (VRCForge.Core.MCP.VRCForgeToolResult)VRCForge.Editor.Generic.UnityAssetSaveTool.HandleCommand(new JObject{{"assetPath",path},{"preview",preview}});
 static int Main(){
  var target=new UnityEngine.Object{path="Assets/Menu.asset",dirty=true};var other=new UnityEngine.Object{path="Assets/Other.asset",dirty=true};AssetDatabase.Assets[target.path]=target;AssetDatabase.Assets[other.path]=other;
  var preview=Call(target.path,true);Check((string)Field(preview,"Kind")=="completed"&&target.dirty&&target.saves==0&&AssetDatabase.Saves==0&& (string)Field(Field(preview,"Payload"),"schema")=="vrcforge.asset_save.v1"&&(string)Field(Field(preview,"Payload"),"commitState")=="not_started","preview does not write");
  AssetDatabase.Loads=0;var saved=Call(target.path);Check((string)Field(saved,"Kind")=="completed"&&!target.dirty&&target.saves==1&&AssetDatabase.Saves==1,"dirty target saved exactly once");Check(other.dirty&&other.saves==0,"unrelated dirty asset remains untouched");Check((bool)Field(Field(saved,"Payload"),"saved")&&(bool)Field(Field(saved,"Payload"),"committed")&&(string)Field(Field(saved,"Payload"),"schema")=="vrcforge.asset_save.v1"&&(string)Field(Field(saved,"Payload"),"commitState")=="committed","save receipt reports actual clean state");
  var loads=AssetDatabase.Loads;var clean=Call(target.path);Check((bool)Field(Field(clean,"Payload"),"noChange")&&target.saves==1&&AssetDatabase.Loads==loads+1&&(string)Field(Field(clean,"Payload"),"commitState")=="no_change"&&(bool)Field(Field(clean,"Payload"),"committed"),"clean asset no-op");
  var missing=Call("Assets/Missing.asset");Check((string)Field(missing,"Code")=="asset_not_found","missing path rejected clearly");
  AssetDatabase.Assets["Assets/Test.unity"]=new SceneAsset{path="Assets/Test.unity",dirty=true};var scene=Call("Assets/Test.unity");Check((string)Field(scene,"Code")=="scene_requires_scene_save","scene directs caller to scene_save");
  target.dirty=true;AssetDatabase.ThrowOnSave=true;var uncertain=Call(target.path);Check((string)Field(uncertain,"Code")=="asset_save_unconfirmed"&&(bool)Field(Field(uncertain,"Payload"),"mutationStarted"),"save exception reports mutation uncertainty");
  Check(Application.ListenerCount==0,"save exception releases the log callback");
  AssetDatabase.ThrowOnSave=false;
  foreach(var type in new[]{LogType.Error,LogType.Exception,LogType.Assert}){
   target.dirty=true;AssetDatabase.SaveLogType=type;AssetDatabase.SaveLog="Could not save "+target.path;
   var logged=Call(target.path);
   Check((string)Field(logged,"Kind")=="failed"&&(string)Field(logged,"Code")=="asset_save_unconfirmed"&&!(bool)Field(Field(logged,"Payload"),"verified")&&((string)Field(logged,"Message")).Contains(target.path),"target save log cannot report success: "+type);
   Check(Application.ListenerCount==0,"save log failure releases the callback: "+type);
  }
  target.dirty=true;AssetDatabase.SaveLogType=LogType.Error;AssetDatabase.SaveLog="Could not save Assets/Unrelated.asset";
  Check((string)Field(Call(target.path),"Kind")=="completed","unrelated asset error does not reject this save");
  target.dirty=true;AssetDatabase.SaveLogType=LogType.Warning;AssetDatabase.SaveLog="Warning for "+target.path;
  Check((string)Field(Call(target.path),"Kind")=="completed","target warning does not reject this save");
  Check(Application.ListenerCount==0,"successful save releases the log callback");
  var child=new UnityEngine.Object{path=target.path,dirty=true};var importer=new AssetImporter{path=target.path,dirty=true};AssetDatabase.Children.Add(child);AssetDatabase.Children.Add(importer);
  var pathPreview=Call(target.path,true);Check(!target.dirty&&child.dirty&&importer.dirty&&(bool)Field(Field(pathPreview,"Payload"),"wasDirty"),"preview detects dirty children and importer of a clean main asset");
  var pathSaved=Call(target.path);Check((string)Field(pathSaved,"Kind")=="completed"&&!child.dirty&&!importer.dirty&&other.dirty,"exact path save covers children and importer, leaving unrelated state dirty");
  child.dirty=true;AssetDatabase.LeaveDirty=true;var remains=Call(target.path);Check((string)Field(remains,"Code")=="asset_save_unconfirmed"&&child.dirty,"remaining dirty subasset is reported");
  child.foreign=true;importer.dirty=true;var foreign=Call(target.path,true);Check(!(bool)Field(Field(foreign,"Payload"),"canSave"),"imported generated object is explicitly unsavable");
  var blocked=Call(target.path);Check((string)Field(blocked,"Code")=="imported_asset_objects_cannot_be_saved"&&child.dirty&&importer.dirty,"mixed unsupported foreign save refuses before changing importer settings");
  var prefab=new GameObject{path="Assets/Editable.prefab",dirty=true,foreign=true};AssetDatabase.Assets[prefab.path]=prefab;
  Check(Call(prefab.path).Kind=="completed"&&prefab.saves==1&&!prefab.dirty,"editable foreign prefab uses native save");
  prefab.dirty=true;prefab.immutable=true;
  Check(Call(prefab.path).Code=="imported_asset_objects_cannot_be_saved"&&prefab.dirty&&prefab.saves==1,"immutable prefab stays protected");
  return failures==0?0:1;
 }
}
'''
    source = ROOT / "Assets/VRCForge/Editor/Generic/UnityAssetSaveTool.cs"
    cs = tmp_path / "Probe.cs"
    source_text = "\n".join(line for line in source.read_text(encoding="utf-8").splitlines() if not line.startswith("using "))
    runner_text = "\n".join(line for line in runner.splitlines() if not line.startswith("using "))
    imports = "using System;using System.IO;using System.Collections.Generic;using System.Linq;using System.Reflection;using Newtonsoft.Json.Linq;using UnityEditor;using UnityEngine;using VRCForge.Core.MCP;\n"
    cs.write_text(imports + stubs + "\n" + source_text + "\n" + runner_text, encoding="utf-8")
    compiler = compilers[-1]
    newtonsoft = compiler.parents[2] / "Newtonsoft.Json.dll"
    output = tmp_path / "Probe.dll"
    command = [dotnet, str(compiler), "-nologo", "-target:exe", "-nostdlib+", "-langversion:8.0", f"-out:{output}"]
    command += [f"-r:{path}" for path in packs[-1].glob("*.dll")]
    command += [f"-r:{newtonsoft}", str(cs), str(ROOT / "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs")]
    compiled = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    shutil.copy2(newtonsoft, tmp_path / "Newtonsoft.Json.dll")
    (tmp_path / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions": {"tfm": "netcoreapp3.1", "framework": {"name": "Microsoft.NETCore.App", "version": "3.1.0"}}}), encoding="utf-8")
    result = subprocess.run([dotnet, str(output)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("PASS ") == 25
