from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest
from test_curve_fx_authoring_runtime_contract import method

ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "Assets/VRCForge/Editor/Generic/UnityAvatarAuthoringCrud.cs"


def _class_source(raw: str, marker: str) -> str:
    start = raw.index(marker)
    brace = raw.index("{", start)
    depth = 0
    quoted = False
    escaped = False
    verbatim = False
    for pos in range(brace, len(raw)):
        ch = raw[pos]
        if quoted:
            if verbatim and ch == '"' and pos + 1 < len(raw) and raw[pos + 1] == '"':
                continue
            if escaped:
                escaped = False
            elif not verbatim and ch == "\\":
                escaped = True
            elif ch == '"':
                quoted = False
            continue
        if ch == '"':
            quoted = True
            verbatim = pos > 0 and raw[pos - 1] == '@'
        elif ch == "{": depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0: return raw[start:pos + 1]
    raise AssertionError("unterminated class")


def test_ensure_animator_persistence_runtime(tmp_path: Path) -> None:
    dotnet = shutil.which("dotnet")
    pf = Path(os.environ.get("ProgramFiles", "C:/Program Files"))
    compilers = sorted((pf / "dotnet/sdk").glob("*/Roslyn/bincore/csc.dll"))
    refs = sorted((pf / "dotnet/packs/Microsoft.NETCore.App.Ref").glob("*/ref/netcoreapp3.1"))
    if not dotnet or not compilers or not refs: pytest.skip("Local .NET SDK/reference pack required")
    ref = os.environ.get("VRCFORGE_ANIMATOR_GIT_REF", "")
    if ref:
        got = subprocess.run(["git", "show", f"{ref}:Assets/VRCForge/Editor/Generic/UnityAvatarAuthoringCrud.cs"], cwd=ROOT, capture_output=True, text=True, timeout=30)
        assert got.returncode == 0, got.stderr
        raw = got.stdout
    else: raw = SOURCE.read_text(encoding="utf-8-sig")
    resolver = raw
    avatar_dir = SOURCE.parent.parent / "Avatar"
    avatar = (avatar_dir / "UnityAvatarAuthoringCrud.cs").read_text(encoding="utf8")
    layers = (avatar_dir / "UnityFxAnimatorBatch.cs").read_text(encoding="utf8")
    product = "namespace VRCForge.Editor { using System;using System.IO;using System.Linq;using System.Collections.Generic;using Newtonsoft.Json.Linq;using UnityEngine;using UnityEditor;using UnityEditor.Animations;using VRC.SDK3.Avatars.Components;using Component=VRC.SDK3.Avatars.Components.VRCAvatarDescriptor;using AvatarPrimitiveCrudCore=VRCForge.Editor.AvatarAuthoringCrudCore;" + _class_source(raw, "internal static class AnimatorControllerAssets") + _class_source(layers, "internal static class AvatarPlayableControllers") + _class_source(raw, "public static class EnsureAnimatorStateTool") + _class_source(resolver, "internal static class AnimatorWriteDefaults") + "}"
    stubs = r'''

namespace VRCForge.Core.MCP {  public sealed class VRCForgeInputAttribute:System.Attribute{public VRCForgeInputAttribute(string d){} public bool IsRequired{get;set;}} public static class VRCForgeToolResult{ public static object FailedWithException(string code,string message,System.Exception exception,object payload=null)=>Failed(message,payload); public static object FailedWithException(string message,System.Exception exception,object payload=null)=>Failed(message,payload); public static object Failed(string m,object p=null)=>new JObject{{"ok",false},{"status","failed"},{"message",m},{"payload",p==null?null:JObject.FromObject(p)}};public static object Completed(string m,object p)=>new JObject{{"ok",true},{"status","completed"},{"message",m},{"payload",JObject.FromObject(p)}};} }
namespace UnityEngine { public class Object{public string name="";public bool dirty;public int GetInstanceID()=>GetHashCode();} public class Scene{public bool isDirty;public bool isLoaded=true;public string path="Assets/Main.unity";public bool IsValid()=>true;} public class GameObject:Object{public Scene scene=new Scene();} public class Transform:Object{public Transform parent;} public class AnimationClip:UnityEditor.Animations.Motion{} public static class Mathf{public static bool Approximately(float a,float b)=>a==b;} }
namespace UnityEditor { using UnityEngine; using UnityEditor.Animations; public enum ImportAssetOptions{ForceSynchronousImport=1,ForceUpdate=2} public static class EditorUtility{public static bool IsDirty(Object o)=>o!=null&&o.dirty;public static bool IsPersistent(Object o)=>false;public static void SetDirty(Object o){if(o!=null)o.dirty=true;}} public struct GlobalObjectId{public ulong targetObjectId;public static GlobalObjectId GetGlobalObjectIdSlow(Object o)=>new GlobalObjectId{targetObjectId=1};} public static class Undo{public static void RegisterCompleteObjectUndo(Object o,string n){} public static void RegisterCompleteObjectUndo(Object[] o,string n){} public static void RegisterCreatedObjectUndo(Object o,string n){}public static void FlushUndoRecordObjects(){}} public static class Resources{public static VRC.SDK3.Avatars.Components.VRCAvatarDescriptor[] Items=Array.Empty<VRC.SDK3.Avatars.Components.VRCAvatarDescriptor>();public static T[] FindObjectsOfTypeAll<T>()=>Items as T[]??Array.Empty<T>();} public static class AssetDatabase{public static Dictionary<string,Object> Assets=new Dictionary<string,Object>();public static bool SaveFailure;public static bool ReturnNull;public static bool Mismatch;public static int Saves,GlobalSaves;public static bool Refreshed;public static HashSet<string> Imported=new HashSet<string>();public static string GetAssetPath(Object o)=>Assets.FirstOrDefault(x=>ReferenceEquals(x.Value,o)).Key??"";public static void CreateAsset(Object o,string p){Assets[p]=o;}public static Object[] LoadAllAssetsAtPath(string p)=>Assets.TryGetValue(p,out var o)?new[]{o}:Array.Empty<Object>();public static T LoadAssetAtPath<T>(string p) where T:Object=>ReturnNull&&typeof(T)==typeof(AnimationClip)&&(Imported.Contains(p)||Refreshed)?null:(Assets.TryGetValue(p,out var o)?o as T:null);public static void SaveAssetIfDirty(Object o){Saves++;if(SaveFailure)throw new InvalidOperationException("save failed");o.dirty=false;}public static void SaveAssets(){GlobalSaves++;foreach(var a in Assets.Values)a.dirty=false;SaveAssetIfDirty(Assets.Values.FirstOrDefault());}public static void Refresh(){Refreshed=true;}public static void ImportAsset(string p,ImportAssetOptions o){Imported.Add(p);}public static string AssetPathToGUID(string p)=>"guid:"+p;public static bool TryGetGUIDAndLocalFileIdentifier(Object o,out string g,out long id){g=AssetPathToGUID(GetAssetPath(o));id=1;return true;}} }
namespace UnityEditor.SceneManagement { using UnityEngine; public static class EditorSceneManager { public static bool Fail;public static int Saves; public static bool SaveScene(Scene s){Saves++;if(Fail)return false;s.isDirty=false;return true;}public static void MarkSceneDirty(Scene s){s.isDirty=true;} } }
namespace UnityEditor.Animations { using UnityEngine; public enum AnimatorControllerParameterType{Float,Int,Bool,Trigger} public enum AnimatorConditionMode{If,IfNot,Greater,Less,Equals,NotEqual} public class AnimatorControllerParameter{public string name;public AnimatorControllerParameterType type;} public class AnimatorCondition{public AnimatorConditionMode mode;public string parameter;public float threshold;} public class AnimatorStateTransition{public AnimatorState destinationState;public AnimatorCondition[] conditions;public bool hasExitTime,canTransitionToSelf;public float exitTime,duration;public void AddCondition(AnimatorConditionMode m,float t,string p){conditions=new[]{new AnimatorCondition{mode=m,threshold=t,parameter=p}};}} public class ChildAnimatorState{public AnimatorState state;} public class ChildAnimatorStateMachine{public AnimatorStateMachine stateMachine;} public class AnimatorStateMachine:Object{public ChildAnimatorState[] states=Array.Empty<ChildAnimatorState>();public ChildAnimatorStateMachine[] stateMachines=Array.Empty<ChildAnimatorStateMachine>();public AnimatorStateTransition[] anyStateTransitions=Array.Empty<AnimatorStateTransition>();public AnimatorState AddState(string n){var s=new AnimatorState{name=n};states=states.Concat(new[]{new ChildAnimatorState{state=s}}).ToArray();return s;}public AnimatorStateTransition AddAnyStateTransition(AnimatorState s){var t=new AnimatorStateTransition{destinationState=s};anyStateTransitions=anyStateTransitions.Concat(new[]{t}).ToArray();return t;}} public class AnimatorState:Object{public bool writeDefaultValues,timeParameterActive;public string timeParameter="";public Motion motion;} public class Motion:Object{} public class AnimatorControllerLayer{public string name;public float defaultWeight;public AnimatorStateMachine stateMachine=new AnimatorStateMachine();} public class AnimatorController:Object{public AnimatorControllerParameter[] parameters=Array.Empty<AnimatorControllerParameter>();public AnimatorControllerLayer[] layers=Array.Empty<AnimatorControllerLayer>();public void AddParameter(string n,AnimatorControllerParameterType t){parameters=parameters.Concat(new[]{new AnimatorControllerParameter{name=n,type=t}}).ToArray();}public void AddLayer(string n){layers=layers.Concat(new[]{new AnimatorControllerLayer{name=n}}).ToArray();}public static AnimatorController CreateAnimatorControllerAtPath(string p){var c=new AnimatorController{name=Path.GetFileNameWithoutExtension(p)};UnityEditor.AssetDatabase.CreateAsset(c,p);return c;}} }
namespace VRC.SDK3.Avatars.Components { using UnityEngine; using UnityEditor.Animations; public class VRCAvatarDescriptor:Object{public GameObject gameObject=new GameObject();public Transform transform=new Transform();public string name="Avatar";public CustomAnimLayer[] baseAnimationLayers=Array.Empty<CustomAnimLayer>();public enum AnimLayerType{FX}public struct CustomAnimLayer{public AnimLayerType type;public bool isDefault;public AnimatorController animatorController;}} }
namespace VRCForge.Editor { using UnityEngine;using UnityEditor;using UnityEditor.Animations;using VRC.SDK3.Avatars.Components; public static class SceneObjectCopyCore{public sealed class Evidence{public string Guid="guid";public sealed class FileData{public string Digest="digest";}public FileData File=new FileData();}public static Evidence ReadStableAssetEvidence(string p,string l)=>new Evidence{Guid=AssetDatabase.AssetPathToGUID(p)};public static Evidence ReadStableAssetEvidence(string p,string l,Action<string,string> f)=>ReadStableAssetEvidence(p,l);} public static class GeneratedAssetPaths{public const string Controllers="Controllers",Animations="Animations";public static string ResolveDirectory(string v,string a,string c,bool categorizeExplicit)=>"Assets/Generated/"+c;public static string UniqueAssetPath(string p)=>p;public static string ValidateNewAssetPath(string p)=>p;} public static class AvatarAuthoringCrudCore{public static VRCAvatarDescriptor ResolveAvatarDescriptor(string p)=>Resources.Items[0];public static AnimatorController GetFxController(VRCAvatarDescriptor d){foreach(var l in d.baseAnimationLayers)if(l.animatorController!=null)return l.animatorController;return null;}public static AnimatorController EnsureFxController(VRCAvatarDescriptor d,string dir,string p){var c=GetFxController(d);if(c!=null)return c;c=AnimatorController.CreateAnimatorControllerAtPath(p);if(!LoseAssignment)d.baseAnimationLayers=new[]{new VRCAvatarDescriptor.CustomAnimLayer{type=VRCAvatarDescriptor.AnimLayerType.FX,animatorController=c}};return c;}public static AnimatorControllerParameterType ParseAnimatorParameterType(string v)=>v=="Float"?AnimatorControllerParameterType.Float:AnimatorControllerParameterType.Int;public static AnimatorConditionMode ParseConditionMode(string v)=>AnimatorConditionMode.Equals;public static string GetTransformPath(Transform t)=>"Avatar";public static string NormalizeAssetDir(string v,string a,string c)=>"Assets/Generated/"+c;public static string Sanitize(string v,string f)=>f;public static void EnsureAssetFolder(string p){} } public static class ManageFxAnimatorTool{public static int Describes;public static JObject DescribeForBatch(AnimatorController c){Describes++;return new JObject{{"mismatch",AssetDatabase.Mismatch&&Describes>1},{"layers",c.layers.Length},{"parameters",c.parameters.Length}};}} public static class WriteAnimationCurveTool{TIMING_HELPERS internal sealed class AssetEditRecovery{public static int Restores;public static bool RestoreResult=true;public void Capture(string p){}public void Begin(){}public void Complete(){}public bool Restore(){Restores++;return RestoreResult;}}} }

'''
    curve = (ROOT / "Assets/VRCForge/Editor/Generic/UnityAvatarPrimitiveCrud.cs").read_text(encoding="utf8")
    timing = [line for line in curve.splitlines() if "private const string Timing" in line]
    stubs = stubs.replace("TIMING_HELPERS", "\n".join(timing + [method(curve, "internal static void AddTimingCurve")]))
    stubs = stubs.replace("public class AnimatorControllerLayer{", """
public enum AnimatorLayerBlendingMode { Override, Additive }
public enum BlendTreeType { Simple1D, Direct }
public class ChildMotion { public Motion motion; }
public class BlendTree : Motion { public BlendTreeType blendType; public ChildMotion[] children=Array.Empty<ChildMotion>(); }
public class AnimatorControllerLayer{ public AnimatorLayerBlendingMode blendingMode;
""").replace("public bool writeDefaultValues,timeParameterActive;", "public bool writeDefaultValues=true,timeParameterActive;")
    stubs = stubs.replace("public class AnimationClip:UnityEditor.Animations.Motion{}", "public class AnimationClip:UnityEditor.Animations.Motion{public bool empty=true;}")
    stubs = stubs.replace("public class AnimatorController:Object", "public class AnimatorController:RuntimeAnimatorController")
    stubs = stubs.replace("public enum AnimLayerType{FX}", "public bool customizeAnimationLayers; public CustomAnimLayer[] specialAnimationLayers=Array.Empty<CustomAnimLayer>(); public enum AnimLayerType{FX,Base,Additive}")
    stubs = stubs.replace("public AnimatorController animatorController;", "public RuntimeAnimatorController animatorController;")
    stubs = stubs.replace("return l.animatorController;", "return l.animatorController as AnimatorController;")
    stubs += r'''
namespace UnityEngine {
 public class RuntimeAnimatorController:Object {}
 public class AnimatorOverrideController:RuntimeAnimatorController { public RuntimeAnimatorController runtimeAnimatorController; }
 public class AnimationCurve { public static AnimationCurve Constant(float a,float b,float v)=>new AnimationCurve(); }
}
namespace UnityEditor {
 public struct EditorCurveBinding {
  public string path,propertyName; public Type type; public bool isPPtrCurve;
  public static EditorCurveBinding FloatCurve(string path,Type type,string property)=>new EditorCurveBinding{path=path,type=type,propertyName=property};
 }
 public static class AnimationUtility { public static void SetEditorCurve(AnimationClip clip,EditorCurveBinding binding,AnimationCurve curve)=>clip.empty=false; }
}
'''
    checkpoint = method(avatar, "internal static void EnsureNoBrokenFxReference")
    stubs = stubs.replace("public static class AvatarAuthoringCrudCore{",
                          "public static class AvatarAuthoringCrudCore{public static bool LoseAssignment;"
                          "public static string NormalizeAssetPath(string p) => p ?? string.Empty;" + checkpoint)
    stubs += r"""
namespace VRCForge.Editor {
    using Component = VRC.SDK3.Avatars.Components.VRCAvatarDescriptor;
    using UnityEditor.Animations;
    internal static class AvatarServices {
        internal static Component ResolveDescriptor(string path) => AvatarAuthoringCrudCore.ResolveAvatarDescriptor(path);
        internal static AnimatorController FxController(Component avatar) => AvatarAuthoringCrudCore.GetFxController(avatar);
        internal static AnimatorController EnsureFxController(Component avatar, string dir, string path) =>
            AvatarAuthoringCrudCore.EnsureFxController(avatar, dir, path);
        internal static void EnsureValidFxReference(Component avatar) => AvatarAuthoringCrudCore.EnsureNoBrokenFxReference(avatar);
        internal static IEnumerable<AnimatorController> OtherPlayableControllers(Component avatar) => AvatarPlayableControllers.OtherLayers(avatar);
    }
}
"""
    stubs = stubs.replace("public class Scene{public bool", "public class Scene{public int handle=7;public bool")
    stubs = stubs.replace("public static class SceneObjectCopyCore{",
                          'public static class SceneObjectCopyCore{public const string SceneNotSavedNotice="fixture scene is unsaved";')
    stubs += r"""
namespace UnityEditor {
 public class SerializedObject:IDisposable {
  private readonly VRC.SDK3.Avatars.Components.VRCAvatarDescriptor descriptor;
  public SerializedObject(VRC.SDK3.Avatars.Components.VRCAvatarDescriptor value){descriptor=value;}
  public SerializedProperty FindProperty(string path)=>new SerializedProperty{isArray=path=="baseAnimationLayers",elements=descriptor.baseAnimationLayers};
  public void Dispose(){}
 }
 public class SerializedProperty {
  public bool isArray;
  public VRC.SDK3.Avatars.Components.VRCAvatarDescriptor.CustomAnimLayer[] elements;
  private int index;
  public int arraySize=>elements.Length;
  public int intValue=> (int)elements[index].type;
  public int objectReferenceInstanceIDValue=>objectReferenceValue?.GetInstanceID()??0;
  public UnityEngine.Object objectReferenceValue=>elements[index].animatorController;
  public SerializedProperty GetArrayElementAtIndex(int i)=>new SerializedProperty{elements=elements,index=i};
  public SerializedProperty FindPropertyRelative(string path)=>this;
 }
}
"""
    runner = r'''

class Probe {
 static int failures;
 static void Check(bool ok,string name){Console.WriteLine((ok?"PASS ":"FAIL ")+name);if(!ok)failures++;}
 static JObject Run(bool preview=false,bool saveFailure=false,bool mismatch=false,bool missingClip=false,bool dirty=false,bool restore=true,bool newController=false,bool sceneReadbackFailure=false,bool timeActive=false,string timeName="",string timeType="Int",bool existingTime=false,string existingTimeType="Float",string wdFixture="",bool? requestedWD=null){
  AssetDatabase.Saves=0;AssetDatabase.GlobalSaves=0;AssetDatabase.Refreshed=false;AssetDatabase.Imported.Clear();
  AssetDatabase.SaveFailure=saveFailure;AssetDatabase.Mismatch=mismatch;AssetDatabase.ReturnNull=missingClip;
  VRCForge.Editor.ManageFxAnimatorTool.Describes=0;
  VRCForge.Editor.WriteAnimationCurveTool.AssetEditRecovery.Restores=0;
  VRCForge.Editor.WriteAnimationCurveTool.AssetEditRecovery.RestoreResult=restore;
  UnityEditor.SceneManagement.EditorSceneManager.Saves=0;UnityEditor.SceneManagement.EditorSceneManager.Fail=false;
  VRCForge.Editor.AvatarAuthoringCrudCore.LoseAssignment=sceneReadbackFailure;
  var controller=new AnimatorController{name="FX",dirty=dirty,layers=new[]{new AnimatorControllerLayer{name="Layer"}}};
  if(existingTime){var old=controller.layers[0].stateMachine.AddState("State");old.timeParameterActive=true;old.timeParameter="Mode";controller.AddParameter("Mode",existingTimeType=="Int"?AnimatorControllerParameterType.Int:AnimatorControllerParameterType.Float);}
  var machine=controller.layers[0].stateMachine;
  if(wdFixture=="existing")machine.AddState("State").writeDefaultValues=false;
  if(wdFixture=="nested" || wdFixture=="mixed"){
    var nested=new AnimatorStateMachine();nested.AddState("Off").writeDefaultValues=false;
    machine.stateMachines=new[]{new ChildAnimatorStateMachine{stateMachine=nested}};
    if(wdFixture=="mixed")machine.AddState("On");
  }
  if(wdFixture=="fallback" || wdFixture=="additive" || wdFixture=="direct" || wdFixture=="mixed-fallback"){
    controller.AddLayer("Reference");controller.layers[1].stateMachine.AddState("Off").writeDefaultValues=false;
    if(wdFixture=="additive")controller.layers[0].blendingMode=AnimatorLayerBlendingMode.Additive;
    if(wdFixture=="direct")machine.AddState("Direct").motion=new BlendTree{blendType=BlendTreeType.Direct};
    if(wdFixture=="mixed-fallback")controller.layers[1].stateMachine.AddState("On");
  }
  var avatar=new VRCAvatarDescriptor{name="Avatar",transform=new Transform{name="Avatar"},baseAnimationLayers=newController?Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>():new[]{new VRCAvatarDescriptor.CustomAnimLayer{type=VRCAvatarDescriptor.AnimLayerType.FX,animatorController=controller}}};
  if(wdFixture=="avatar" || wdFixture=="dormant-avatar"){
    var other=new AnimatorController();other.AddLayer("Reference");other.layers[0].stateMachine.AddState("Off").writeDefaultValues=false;
    avatar.customizeAnimationLayers=wdFixture=="avatar";
    avatar.specialAnimationLayers=new[]{new VRCAvatarDescriptor.CustomAnimLayer{type=VRCAvatarDescriptor.AnimLayerType.Base,animatorController=other}};
  }
  UnityEditor.Resources.Items=new[]{avatar};AssetDatabase.Assets.Clear();
  if(!newController)AssetDatabase.Assets["Assets/FX.controller"]=controller;
  if(wdFixture=="empty-existing"){
    var empty=new AnimationClip{name="Existing"};machine.AddState("State").motion=empty;
    AssetDatabase.Assets["Assets/Existing.anim"]=empty;
  }
  AssetDatabase.Assets["Assets/Unrelated.anim"]=new AnimationClip{dirty=true};
  var args=new JObject{{"avatarPath","Avatar"},{"layerName","Layer"},{"stateName","State"},{"parameterName","Mode"},{"parameterType",timeType},{"preview",preview}};
  if(timeName.Length>0)args["timeParameter"]=timeName;
  if(timeActive)args["timeParameterActive"]=true;
  if(requestedWD.HasValue)args["writeDefaults"]=requestedWD.Value;
  return JObject.FromObject(VRCForge.Editor.EnsureAnimatorStateTool.HandleCommand(args));
 }
 static bool RolledBack(JObject result)=>!(bool)result["ok"]&&(string)result["payload"]["commitState"]=="rolled_back"&&VRCForge.Editor.WriteAnimationCurveTool.AssetEditRecovery.Restores==1;
 public static int Main(){
  var preview=Run(preview:true);Check((bool)preview["ok"]&&AssetDatabase.Saves==0,"preview does not save");
  var success=Run();Check((bool)success["ok"]&&(bool?)success["payload"]["verified"]==true&&(bool?)success["payload"]["persistedReadback"]==true&&AssetDatabase.GlobalSaves==0&&AssetDatabase.Assets["Assets/Unrelated.anim"].dirty,"verified success saves only target assets");
  var save=Run(saveFailure:true);Check(RolledBack(save),"save failure invokes compensation");
  var mismatch=Run(mismatch:true);Check(RolledBack(mismatch)&&((string)mismatch["message"]).Contains("differs"),"persisted snapshot mismatch fails and compensates");
  var clip=Run(missingClip:true);Check(RolledBack(clip)&&((string)clip["message"]).Contains("clip readback"),"missing persisted clip fails top level");
  var dirty=Run(dirty:true);Check(!(bool)dirty["ok"]&&AssetDatabase.Saves==0&&VRCForge.Editor.WriteAnimationCurveTool.AssetEditRecovery.Restores==0,"dirty controller rejected before mutation");
  var incomplete=Run(saveFailure:true,restore:false);Check(!(bool)incomplete["ok"]&&(string)incomplete["payload"]["commitState"]=="unknown"&&(bool?)incomplete["payload"]["checkpointRecoveryRequired"]==true,"incomplete compensation remains unknown");
  var scene=Run(newController:true,sceneReadbackFailure:true);Check(RolledBack(scene)&&UnityEditor.SceneManagement.EditorSceneManager.Saves==0&&((string)scene["message"]).Contains("assignment readback failed"),"new controller scene readback failure compensates");
  var assigned=Run(newController:true);var assignedScene=assigned["payload"]["readback"]["scene"];
  Check((bool)assigned["ok"]&&UnityEditor.SceneManagement.EditorSceneManager.Saves==0&&
        (bool)assignedScene["inMemory"]&&!(bool)assignedScene["sceneSaved"]&&
        (string)assignedScene["referenceGuid"]=="guid:"+(string)assigned["payload"]["fxControllerPath"],
        "new controller reads back its live scene reference without saving the scene");
  var time=Run(timeActive:true,timeName:"Mode",timeType:"Float");var after=(JObject)time["payload"]["transaction"]["items"][0]["after"];Check((bool)time["ok"]&&(bool)after["state"]["timeParameterActive"]&&((string)after["state"]["timeParameter"])=="Mode","time parameter persisted in Ensure receipt");
  var inactive=Run(timeName:"Mode",timeType:"Float");var inactiveAfter=(JObject)inactive["payload"]["transaction"]["items"][0]["after"];Check((bool)inactive["ok"]&&!(bool)inactiveAfter["state"]["timeParameterActive"]&&((string)inactiveAfter["state"]["timeParameter"])=="Mode","false time parameter is persisted");
  var preserved=Run(existingTime:true,timeType:"Float");var preservedAfter=(JObject)preserved["payload"]["transaction"]["items"][0]["after"];Check((bool)preserved["ok"]&&(bool)preservedAfter["state"]["timeParameterActive"]&&((string)preservedAfter["state"]["timeParameter"])=="Mode","omitted time fields preserve existing state");
  var invalid=Run(timeActive:true,timeName:"Mode",timeType:"Int");Check(!(bool)invalid["ok"]&&AssetDatabase.Saves==0,"non-Float time parameter is rejected before mutation");
  var invalidExisting=Run(timeActive:true,existingTime:true,existingTimeType:"Int");Check(!(bool)invalidExisting["ok"]&&AssetDatabase.Saves==0,"active time parameter validates existing reference");
  var offPreview=Run(preview:true,wdFixture:"nested");Check((bool)offPreview["ok"]&&!(bool)offPreview["payload"]["plan"]["writeDefaults"]&&AssetDatabase.Saves==0,"nested target convention governs preview without writes");
  var offNew=Run(wdFixture:"nested");Check((bool)offNew["ok"]&&!(bool)offNew["payload"]["transaction"]["items"][0]["after"]["state"]["writeDefaultValues"],"new state inherits nested OFF convention through persisted receipt");
  var offExisting=Run(wdFixture:"existing");Check((bool)offExisting["ok"]&&!(bool)offExisting["payload"]["writeDefaults"],"existing OFF state preserves omitted setting");
  var mixed=Run(wdFixture:"mixed");Check(!(bool)mixed["ok"]&&((string)mixed["message"]).Contains("writeDefaults")&&AssetDatabase.Saves==0,"mixed ordinary target rejected before writes");
  var mixedFallback=Run(wdFixture:"mixed-fallback");Check(!(bool)mixedFallback["ok"]&&((string)mixedFallback["message"]).Contains("writeDefaults")&&AssetDatabase.Saves==0,"empty target and mixed controller rejected before writes");
  var explicitMixed=Run(wdFixture:"mixed",requestedWD:true);Check((bool)explicitMixed["ok"]&&(bool)explicitMixed["payload"]["writeDefaults"],"explicit choice accepted in mixed target");
  var fallback=Run(wdFixture:"fallback");Check((bool)fallback["ok"]&&!(bool)fallback["payload"]["writeDefaults"],"empty target follows ordinary controller OFF convention");
  var direct=Run(wdFixture:"direct");Check((bool)direct["ok"]&&!(bool)direct["payload"]["writeDefaults"],"direct blend tree is excluded from ordinary WD convention");
  var additive=Run(wdFixture:"additive");Check((bool)additive["ok"]&&(bool)additive["payload"]["writeDefaults"],"new additive states default ON");
  var generated=Run(wdFixture:"nested");Check((bool)generated["ok"] && !AssetDatabase.LoadAssetAtPath<AnimationClip>((string)generated["payload"]["transaction"]["items"][1]["after"]["assetPath"]).empty,"generated OFF clip has real motion data");
  var emptyExisting=Run(wdFixture:"empty-existing",requestedWD:false);Check(!(bool)emptyExisting["ok"]&&AssetDatabase.Saves==0,"explicit WD OFF rejects an existing empty clip before writes");
  var avatarDefault=Run(wdFixture:"avatar");Check((bool)avatarDefault["ok"]&&!(bool)avatarDefault["payload"]["writeDefaults"],"new state in empty FX controller follows the avatar's explicit playable convention");
  var dormant=Run(wdFixture:"dormant-avatar");Check((bool)dormant["ok"]&&(bool)dormant["payload"]["writeDefaults"],"dormant descriptor slots do not affect new state defaults");
  return failures==0?0:1;
 }
}

'''
    cs=tmp_path/"Probe.cs";cs.write_text("using System;using System.IO;using System.Linq;using System.Collections.Generic;using Newtonsoft.Json.Linq;using VRCForge.Core.MCP;using UnityEngine;using UnityEditor;using UnityEditor.Animations;using VRC.SDK3.Avatars.Components;"+stubs+product+runner,encoding="utf-8");dll=tmp_path/"Probe.dll";cmd=[dotnet,str(compilers[-1]),"-nologo","-target:exe","-nostdlib+","-langversion:8.0",f"-out:{dll}"]+[f"-r:{p}" for p in refs[-1].glob("*.dll")]+[f"-r:{compilers[-1].parents[2]/'Newtonsoft.Json.dll'}",str(cs),str(ROOT / "Assets/VRCForge/Core/MCP/VRCForgeCommandAttribute.cs")];built=subprocess.run(cmd,capture_output=True,text=True,timeout=60);assert built.returncode==0,built.stdout+built.stderr;shutil.copy2(compilers[-1].parents[2]/"Newtonsoft.Json.dll",tmp_path/"Newtonsoft.Json.dll");(tmp_path/"Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions":{"tfm":"netcoreapp3.1","framework":{"name":"Microsoft.NETCore.App","version":"3.1.0"}}}),encoding="utf-8");run=subprocess.run([dotnet,str(dll)],capture_output=True,text=True,timeout=30);assert run.returncode==0,run.stdout+run.stderr;assert run.stdout.count("PASS ")==27,run.stdout
