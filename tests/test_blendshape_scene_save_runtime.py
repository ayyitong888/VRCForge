"""Actual handler with explicit deferred-Undo test model, not live Unity proof."""
import json,os,shutil,subprocess
from pathlib import Path
from test_curve_fx_authoring_runtime_contract import method
ROOT=Path(__file__).resolve().parents[1]

def test_blendshape_flushes_before_scoped_save_and_checks_result(tmp_path):
 ref=os.environ.get("VRCFORGE_BLENDSHAPE_SAVE_GIT_REF")
 s=subprocess.check_output(["git","show",f"{ref}:Assets/VRCForge/Editor/BlendshapeApplier.cs"],cwd=ROOT,text=True,encoding="utf-8") if ref else (ROOT/"Assets/VRCForge/Editor/BlendshapeApplier.cs").read_text(encoding="utf-8")
 body=method(s,"public static object HandleCommand(JObject @params)")
 receipt=method(s,"private sealed class BlendshapeChangeReceipt")
 journal=(ROOT/"Assets/VRCForge/Editor/SceneMutationJournal.cs").read_text(encoding="utf-8")
 change=method(journal,"public struct BlendshapeWeightChange")
 code=r"""using System;using System.Linq;using System.Collections.Generic;using Newtonsoft.Json.Linq;using SkinnedMeshRenderer=Renderer;
namespace UnityEngine.SceneManagement {public class Scene {public string path="Assets/Test.unity";public bool isDirty;public bool isLoaded=true;public bool IsValid()=>true;} public static class SceneManager {public static Scene GetActiveScene()=>Probe.Target.gameObject.scene;}}
class SceneMutationJournal {
 public static string EffectiveInstanceId=>"probe-editor";
 public static string RecordBlendshapeWeights(string tool,string operation,UnityEngine.SceneManagement.Scene scene,IEnumerable<BlendshapeWeightChange> changes)=>string.Join(",",changes.Select(c=>c.BlendshapeName));
 """+change+r"""
}
class Go {public UnityEngine.SceneManagement.Scene scene=new UnityEngine.SceneManagement.Scene();}
class Mesh {public int GetBlendShapeIndex(string s)=>0;}
class Renderer {public Go gameObject=new Go();public Mesh sharedMesh=new Mesh();public float weight=100;public static bool ThrowAfterWrite;public float GetBlendShapeWeight(int i)=>weight;public void SetBlendShapeWeight(int i,float w){weight=w;if(ThrowAfterWrite)throw new Exception("injected write failure");}}
class Mathf {public static float Clamp(float x,float min,float max)=>Math.Max(min,Math.Min(max,x));}
class EditorUtility {public static void SetDirty(object o){}}
class ComponentCrudCore {public static bool PrefabRecorded;public static void RecordPropertyPrefabOverride(object renderer){PrefabRecorded=true;}}
class BlendshapeRepairTransaction {public static object Start(JObject args)=>throw new Exception("Legacy write must not start repair.");}
class Undo {public static bool Pending;public static void RecordObject(object r,string s){}public static void FlushUndoRecordObjects(){Pending=false;}}
class SceneWritePreflight {public static object CheckEditMode()=>null;}
class SceneObjectCopyCore {public const string SceneNotSavedNotice="改动在内存里，场景还没保存";}
class AssetDatabase {public static int Saves;public static void SaveAssets(){Saves++;}}
class EditorSceneManager {public static bool Fail;public static int GlobalSaves,SceneSaves;public static void MarkSceneDirty(UnityEngine.SceneManagement.Scene s){s.isDirty=true;}public static bool SaveScene(UnityEngine.SceneManagement.Scene s){SceneSaves++;return !Fail;}public static bool SaveOpenScenes(){GlobalSaves++;return !Fail;}}
class VRCForgeToolResult { public static object FailedWithException(string code,string message,System.Exception exception,object payload=null)=>Failed(message,payload); public static object FailedWithException(string message,System.Exception exception,object payload=null)=>Failed(message,payload); public bool ok;public object payload;public static object Completed(string s,object p)=>new VRCForgeToolResult{ok=true,payload=p};public static object Failed(string s,object p=null)=>new VRCForgeToolResult{ok=false,payload=p};}
class WriteAnimationCurveTool {public class AssetEditRecovery {float weight;bool dirty;public static bool Fail,MemoryMismatch,DirtyMismatch;public static int Restores,Captures;public void Capture(string p){Captures++;}public void Begin(){weight=Probe.Target.weight;dirty=Probe.Target.gameObject.scene.isDirty;}public void Complete(){}public bool Restore(){Restores++;if(!MemoryMismatch)Probe.Target.weight=weight;Probe.Target.gameObject.scene.isDirty=DirtyMismatch?!dirty:dirty;Undo.Pending=false;return !Fail;}}}
class Probe {public const string ToolName="vrc_apply_blendshapes";public static Renderer Target=new Renderer();static Renderer ResolveRenderer(string a,string r)=>Target;
"""+body+receipt+r"""
static int Main(){var request=JObject.FromObject(new {adjustments=new[]{new {rendererPath="Avatar/Coat",blendshapeName="BigBreast",targetWeight=99}}});
var result=(VRCForgeToolResult)HandleCommand(request);var p=JObject.FromObject(result.payload);
if(!result.ok||!Target.gameObject.scene.isDirty)throw new Exception("expected dirty in-memory scene after blendshape write");
if(p.Value<bool>("saved")||p.Value<bool>("sceneSaved")||!p.Value<bool>("inMemoryReadback")||!p.Value<bool>("readbackVerified")||p.Value<bool>("persistedReadback")||p.Value<bool>("pending")||p.Value<string>("sceneSaveNotice")!=SceneObjectCopyCore.SceneNotSavedNotice)throw new Exception("missing in-memory readback receipt fields");
if(AssetDatabase.Saves!=0||EditorSceneManager.GlobalSaves!=0||EditorSceneManager.SceneSaves!=0||WriteAnimationCurveTool.AssetEditRecovery.Captures!=0)throw new Exception("saved scene or captured asset unexpectedly");
Console.WriteLine("PASS blendshape in-memory verified without save");return 0;}}
"""
 base=Path(os.environ.get("ProgramFiles","C:/Program Files"))/"dotnet";compiler=sorted((base/"sdk").glob("*/Roslyn/bincore/csc.dll"))[-1];refs=sorted((base/"packs/Microsoft.NETCore.App.Ref").glob("*/ref/netcoreapp3.1"))[-1];newtonsoft=compiler.parents[2]/"Newtonsoft.Json.dll";dotnet=shutil.which("dotnet")
 (tmp_path/"Probe.cs").write_text(code,encoding="utf-8");dll=tmp_path/"Probe.dll"
 cmd=[dotnet,str(compiler),"-nologo","-target:exe","-nostdlib+",f"-out:{dll}",f"-r:{newtonsoft}"]+[f"-r:{p}" for p in refs.glob("*.dll")]+[str(tmp_path/"Probe.cs")]
 built=subprocess.run(cmd,capture_output=True,text=True,timeout=60);assert built.returncode==0,built.stdout+built.stderr
 shutil.copy2(newtonsoft,tmp_path/"Newtonsoft.Json.dll");(tmp_path/"Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions":{"tfm":"netcoreapp3.1","framework":{"name":"Microsoft.NETCore.App","version":"3.1.0"}}}),encoding="utf-8")
 ran=subprocess.run([dotnet,str(dll)],capture_output=True,text=True,timeout=30);assert ran.returncode==0,ran.stdout+ran.stderr
