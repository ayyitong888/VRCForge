"""Execute the production WardrobeScanner graph collectors against explicit Unity stubs."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _method(source: str, signature: str) -> str:
    start = source.index(signature)
    opening = source.index("{", start)
    depth, end = 1, opening + 1
    while depth:
        depth += (source[end] == "{") - (source[end] == "}")
        end += 1
    return source[start:end]


STUBS = r'''using System; using System.Linq; using System.Collections.Generic; using UnityEngine; using UnityEditor;
namespace UnityEngine { public class Object { public string name; } public class GameObject:Object {}
public class AnimationClip:Object { public float stopTime; public Dictionary<string,Keyframe[]> toggles=new Dictionary<string,Keyframe[]>(); }
public class AnimatorState:Object { public Object motion; public AnimatorStateTransition[] transitions=new AnimatorStateTransition[0]; public bool writeDefaultValues; }
public class AnimatorStateTransition:Object { public AnimatorState destinationState; public AnimatorCondition[] conditions; }
public struct AnimatorCondition { public AnimatorConditionMode mode; public string parameter; public float threshold; }
public enum AnimatorConditionMode { If,Equals,NotEqual,Greater,Less }
public struct ChildAnimatorState { public AnimatorState state; } public struct ChildAnimatorStateMachine { public AnimatorStateMachine stateMachine; }
public class AnimatorStateMachine:Object { public ChildAnimatorState[] states=new ChildAnimatorState[0]; public ChildAnimatorStateMachine[] stateMachines=new ChildAnimatorStateMachine[0]; public AnimatorStateTransition[] anyStateTransitions=new AnimatorStateTransition[0]; }
public static class Mathf { public static int RoundToInt(float value)=>(int)Math.Round(value); public static float Clamp01(float value)=>value<0?0:value>1?1:value; } }
namespace UnityEditor { using UnityEngine; public static class AssetDatabase {
 public static Dictionary<string,AnimationClip> clips=new Dictionary<string,AnimationClip>();
 public static string GetAssetPath(Object value)=>value?.name??"";
 public static T LoadAssetAtPath<T>(string path) where T:class=>clips[path] as T;
}
public struct EditorCurveBinding { public Type type; public string propertyName,path; } public struct Keyframe { public float time,value; public Keyframe(float t,float v){time=t;value=v;} }
public class AnimationCurve { public Keyframe[] keys=new Keyframe[0]; public int length=>keys.Length; }
public static class AnimationUtility {
 public static AnimationClip GetAnimationClipSettings(AnimationClip clip)=>clip;
 public static EditorCurveBinding[] GetCurveBindings(AnimationClip clip)=>clip.toggles.Keys.Select(p=>new EditorCurveBinding{type=typeof(GameObject),propertyName="m_IsActive",path=p}).ToArray();
 public static AnimationCurve GetEditorCurve(AnimationClip clip,EditorCurveBinding binding)=>new AnimationCurve{keys=clip.toggles[binding.path]};
} }
'''


RUNNER = r'''
class Probe { class ParamInfo { public string name; public int defaultValue; public bool saved,networkSynced; } class MenuToggle { public string menuName,menuPath,parameterName,controlType="Toggle"; public int value; }
class FxLayerInfo { public int layerIndex; public string name,defaultStateName; public List<FxState> states; public List<AnyStateEquals> anyStateEquals,stateEquals; }
class AnyStateEquals { public object[] conditions; public string stateName,destinationStatePath,parameter,sourceStateName,sourceStatePath,transitionType; public int value,conditionCount; public List<string> conditionParameters; }
static int failures; static void Check(bool ok,string label){Console.WriteLine((ok?"PASS ":"FAIL ")+label);if(!ok)failures++;}
static AnimatorCondition Eq(string p,int v){return new AnimatorCondition{mode=AnimatorConditionMode.Equals,parameter=p,threshold=v};}
public static int Main(){
 var changing=new AnimationClip{stopTime=.3f};
 changing.toggles["Shirt1"]=new[]{new Keyframe(0,1),new Keyframe(.3f,0)};
 changing.toggles["Shirt2"]=new[]{new Keyframe(0,0),new Keyframe(.3f,1)};
 changing.toggles["Pulse"]=new[]{new Keyframe(0,1),new Keyframe(.1f,0),new Keyframe(.3f,1)};
 changing.toggles["Held"]=new[]{new Keyframe(0,0),new Keyframe(.3f,0)};
 var steady=new AnimationClip(); steady.toggles["Dress"]=new[]{new Keyframe(0,1)};
 var samples=new List<FxState>();
 CollectStates(new AnimatorStateMachine{states=new[]{new ChildAnimatorState{state=new AnimatorState{motion=changing}},new ChildAnimatorState{state=new AnimatorState{motion=steady}}}},samples,"root");
 Check(samples[0].stopTime==.3f && samples[0].activationCurves.Count==4 && samples[1].activationCurves.Count==1,"preserve every toggle and clip stop time");
 if(failures!=0)return failures;
 var toggles=samples[0].activationCurves.Cast<dynamic>().ToDictionary(x=>(string)x.path);
 Check(toggles["Shirt1"].pattern=="multi_key_flip" && toggles["Shirt1"].keys[0].value==1f && toggles["Shirt1"].keys[1].time==.3f && toggles["Shirt1"].keys[1].value==0f && toggles["Shirt2"].pattern=="multi_key_flip","opposite activation keys survive");
 Check(toggles["Pulse"].pattern=="multi_key_flip" && toggles["Pulse"].keys.Length==3 && toggles["Held"].pattern=="same_state_keys" && ((dynamic)samples[1].activationCurves[0]).pattern=="single_frame","middle flip, repeated hold and zero-length single frame remain distinct");
 var a=new AnimatorState{name="Dup"}; var b=new AnimatorState{name="Dup"}; var d1=new AnimatorState{name="Out1"}; var d2=new AnimatorState{name="Out2"}; var d3=new AnimatorState{name="Out3"};
 var m1=new AnimatorStateMachine{name="A",states=new[]{new ChildAnimatorState{state=a},new ChildAnimatorState{state=d1}}}; var m2=new AnimatorStateMachine{name="B",states=new[]{new ChildAnimatorState{state=b},new ChildAnimatorState{state=d2}}};
 var root=new AnimatorStateMachine{name="Root",stateMachines=new[]{new ChildAnimatorStateMachine{stateMachine=m1},new ChildAnimatorStateMachine{stateMachine=m2}}};
 var states=new List<FxState>(); CollectStates(root,states,"root"); Check(states.Count==4&&states.Select(x=>x.statePath).Distinct().Count()==4,"duplicate state names use unique paths");
 a.transitions=new[]{new AnimatorStateTransition{destinationState=d1,conditions=new[]{Eq("衣柜",1)}}}; b.transitions=new[]{new AnimatorStateTransition{destinationState=d2,conditions=new[]{Eq("衣柜",2)}}};
 var ordinary=new List<AnyStateEquals>(); CollectStateEquals(root,ordinary,"root"); Check(ordinary.Count==2&&ordinary.All(x=>x.transitionType=="state")&&ordinary.Select(x=>x.destinationStatePath).Distinct().Count()==2,"ordinary transitions preserve exact destinations");
 m1.states=new[]{new ChildAnimatorState{state=a},new ChildAnimatorState{state=d1},new ChildAnimatorState{state=d3}}; a.transitions=new[]{new AnimatorStateTransition{destinationState=d1,conditions=new[]{Eq("衣柜",5)}},new AnimatorStateTransition{destinationState=d3,conditions=new[]{Eq("衣柜",5)}}}; ordinary=new List<AnyStateEquals>(); CollectStateEquals(root,ordinary,"root"); Check(ordinary.Count(x=>x.value==5)==2&&ordinary.Where(x=>x.value==5).Select(x=>x.destinationStatePath).Distinct().Count()==2,"same value keeps multiple destinations");
 b.transitions=new[]{new AnimatorStateTransition{destinationState=d1,conditions=new[]{Eq("衣柜",6)}}}; ordinary=new List<AnyStateEquals>(); CollectStateEquals(root,ordinary,"root"); Check(ordinary.Any(x=>x.value==6&&string.IsNullOrWhiteSpace(x.destinationStatePath)),"cross-machine destination stays unresolved");
 a.transitions=new[]{new AnimatorStateTransition{destinationState=d1,conditions=new[]{Eq("衣柜",3),Eq("Other",1)}}}; ordinary=new List<AnyStateEquals>(); CollectStateEquals(root,ordinary,"root"); var and=ordinary.First(x=>x.value==3); Check(and.conditionCount==2&&and.conditionParameters.Contains("Other"),"AND conditions remain attached");
 m2.anyStateTransitions=new[]{new AnimatorStateTransition{destinationState=d2,conditions=new[]{Eq("衣柜",4)}}}; var any=new List<AnyStateEquals>(); CollectAnyStateEquals(root,any,"root"); Check(any.Count==1&&any[0].transitionType=="any_state"&&any[0].destinationStatePath.EndsWith("/Out2"),"nested AnyState remains recognized");
 var p=new ParamInfo{name="衣柜"}; var layer=new FxLayerInfo{name="Wardrobe",states=new List<FxState>{new FxState{name="Out1",statePath="s1",onObjects=new List<string>{"shirt"},offObjects=new List<string>()},new FxState{name="Out2",statePath="s2",onObjects=new List<string>{"coat"},offObjects=new List<string>()}},anyStateEquals=new List<AnyStateEquals>(),stateEquals=new List<AnyStateEquals>{new AnyStateEquals{parameter="衣柜",value=1,destinationStatePath="s1",stateName="Out1",transitionType="state",conditionCount=1},new AnyStateEquals{parameter="衣柜",value=2,destinationStatePath="s2",stateName="Out2",transitionType="state",conditionCount=1}}}; var strict=new List<object>(); var loose=new List<object>(); var ranked=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName="衣柜",value=1,menuName="One"},new MenuToggle{parameterName="衣柜",value=2,menuName="Two"}},new List<FxLayerInfo>{layer},new List<object>(),loose); Check(ranked.Count==1,"ordinary two-value wardrobe remains strict");
 var secondLayer=new FxLayerInfo{layerIndex=1,name="AlsoWardrobe",states=new List<FxState>{new FxState{name="Out1",statePath="s1",writeDefaults=true,onObjects=new List<string>{"ring"},offObjects=new List<string>(),activationCurves=new List<object>{"activation"}}},anyStateEquals=new List<AnyStateEquals>{new AnyStateEquals{parameter=p.name,value=1,destinationStatePath="s1",stateName="Out1",transitionType="any_state",conditionCount=1}},stateEquals=new List<AnyStateEquals>()};
 foreach(var ordered in new[]{new List<FxLayerInfo>{layer,secondLayer},new List<FxLayerInfo>{secondLayer,layer}}){
    var multi=new List<object>();
    var strictMulti=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName=p.name,value=1},new MenuToggle{parameterName=p.name,value=2}},ordered,multi,new List<object>());
    var row=(dynamic)multi.Single();
    var matches=((System.Collections.IEnumerable)((dynamic)((List<object>)row.controls)[0]).fxCandidates).Cast<dynamic>().ToList();
    Check(strictMulti.Count==0 && row.animatorEvidence.multipleLayers && row.animatorEvidence.fxStateCount==3 && row.writeDefaultsStatus=="mixed" &&
      matches.Count==2 && matches.Single(c=>c.fxLayerName=="AlsoWardrobe").activationCurves.Count==1, "all matching layers retain separate same-path states, curves and WD");
 }
 var hiddenLabels = new List<MenuToggle>{new MenuToggle{parameterName=p.name,value=1,menuName="Hide"},new MenuToggle{parameterName=p.name,value=2,menuName="Off"}};
 var sameStructure=BuildWardrobes(new List<ParamInfo>{p},hiddenLabels,new List<FxLayerInfo>{layer},new List<object>(),new List<object>());
 Check(sameStructure.Count==1,"names cannot suppress a complete activation graph");
 hiddenLabels[1].controlType="Button";
 var partialMenu=BuildWardrobes(new List<ParamInfo>{p},hiddenLabels,new List<FxLayerInfo>{layer},new List<object>(),new List<object>());
 Check(partialMenu.Count==0,"a non-toggle control does not supply another discrete toggle");
 hiddenLabels[1].controlType="Toggle";hiddenLabels[1].value=9;
 var mismatched=BuildWardrobes(new List<ParamInfo>{p},hiddenLabels,new List<FxLayerInfo>{layer},new List<object>(),new List<object>());
 Check(mismatched.Count==0,"unbound toggle cannot be attributed to a different state");
 var duplicateValueMenus=new List<object>(); ranked=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName="衣柜",value=1,menuName="One",menuPath="Main/One",controlType="Toggle"},new MenuToggle{parameterName="衣柜",value=1,menuName="One Alt",menuPath="Sub/One Alt",controlType="SubMenu"},new MenuToggle{parameterName="衣柜",value=2,menuName="Two",menuPath="Main/Two",controlType="Toggle"}},new List<FxLayerInfo>{layer},duplicateValueMenus,new List<object>()); var duplicateScan=(dynamic)ranked[0]; var duplicateOutfits=(System.Collections.IEnumerable)duplicateScan.outfits; object duplicateFirst=null; foreach(var item in duplicateOutfits){duplicateFirst=item;break;} var duplicateType=duplicateFirst.GetType(); var menuEntries=(System.Collections.IEnumerable)duplicateType.GetProperty("menuEntries").GetValue(duplicateFirst); var entryValues=menuEntries.Cast<object>().ToList(); var entry0=entryValues[0]; var entry1=entryValues[1]; var entryType=entry0.GetType(); Check(entryValues.Count==2&&entryType.GetProperty("menuName").GetValue(entry0).ToString()=="One"&&entryType.GetProperty("menuPath").GetValue(entry0).ToString()=="Main/One"&&entryType.GetProperty("parameterName").GetValue(entry0).ToString()=="衣柜"&&(int)entryType.GetProperty("value").GetValue(entry0)==1&&entryType.GetProperty("controlType").GetValue(entry0).ToString()=="Toggle"&&entryType.GetProperty("menuName").GetValue(entry1).ToString()=="One Alt"&&entryType.GetProperty("menuPath").GetValue(entry1).ToString()=="Sub/One Alt"&&entryType.GetProperty("parameterName").GetValue(entry1).ToString()=="衣柜"&&(int)entryType.GetProperty("value").GetValue(entry1)==1&&entryType.GetProperty("controlType").GetValue(entry1).ToString()=="SubMenu"&&duplicateType.GetProperty("menuName").GetValue(duplicateFirst).ToString()=="One"&&duplicateType.GetProperty("menuPath").GetValue(duplicateFirst).ToString()=="Main/One","same-value menu entries retain complete ordered values and legacy first entry"); var noMenuCandidates=new List<object>(); var noMenuRanked=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>(),new List<FxLayerInfo>{layer},noMenuCandidates,new List<object>()); var noMenuOutfits=(System.Collections.IEnumerable)((dynamic)noMenuCandidates[0]).controls; object noMenuFirst=null; foreach(var item in noMenuOutfits){noMenuFirst=item;break;} var noMenuEntries=(System.Collections.IEnumerable)noMenuFirst.GetType().GetProperty("menuEntries").GetValue(noMenuFirst); Check(!noMenuEntries.Cast<object>().Any()&&noMenuFirst.GetType().GetProperty("menuName").GetValue(noMenuFirst).ToString()==""&&!(bool)noMenuFirst.GetType().GetProperty("inMenu").GetValue(noMenuFirst),"missing menu entries remain empty");
 layer.stateEquals[0].conditionCount=2; var andCandidates=new List<object>(); ranked=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName="衣柜",value=1,menuName="One"},new MenuToggle{parameterName="衣柜",value=2,menuName="Two"}},new List<FxLayerInfo>{layer},andCandidates,new List<object>()); Check(ranked.Count==0&&andCandidates.Count==1,"AND-gated wardrobe cannot be strict"); layer.stateEquals[0].conditionCount=1;
 layer.states.Add(new FxState{name="Out3",statePath="s3",onObjects=new List<string>{"dress"},offObjects=new List<string>()}); layer.stateEquals.Add(new AnyStateEquals{parameter="衣柜",value=1,destinationStatePath="s3",stateName="Out3",transitionType="state",conditionCount=1}); loose=new List<object>(); var candidates=new List<object>(); ranked=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName="衣柜",value=1,menuName="One"},new MenuToggle{parameterName="衣柜",value=2,menuName="Two"}},new List<FxLayerInfo>{layer},candidates,loose); var candidate=(dynamic)candidates[0]; var controls=(System.Collections.IEnumerable)candidate.controls; object first=null; foreach(var item in controls){first=item;break;} var fxCandidates=(System.Collections.IEnumerable)first.GetType().GetProperty("fxCandidates").GetValue(first); int count=0; foreach(var item in fxCandidates)count++; Check(ranked.Count==0&&count==2,"same-value destinations become candidate with all clips");
 layer.stateEquals.RemoveAt(2); layer.stateEquals.Add(new AnyStateEquals{parameter="衣柜",value=2,destinationStatePath="",stateName="Missing",transitionType="state",conditionCount=1}); loose=new List<object>(); candidates=new List<object>(); ranked=BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName="衣柜",value=1,menuName="One"},new MenuToggle{parameterName="衣柜",value=2,menuName="Two"}},new List<FxLayerInfo>{layer},candidates,loose); Check(ranked.Count==0,"unresolved destination cannot be strict");
 var partial=(dynamic)candidates[0];
 Check(partial.writeDefaultsConsistent==null && partial.writeDefaultsStatus=="incomplete" &&
       partial.animatorEvidence.fxStateCount==2,"missing destination keeps counts without claiming agreement");
 loose=new List<object>();
 BuildWardrobes(new List<ParamInfo>{p},new List<MenuToggle>{new MenuToggle{parameterName=p.name,value=1}},new List<FxLayerInfo>(),new List<object>(),loose);
 var empty=(dynamic)loose[0];
 Check(empty.writeDefaultsConsistent==null && empty.writeDefaultsStatus=="no_states","menu only has no WD sample");
 return failures; }
}
'''


def test_production_wardrobe_collectors_runtime(tmp_path: Path) -> None:
    source = (ROOT / "Assets/VRCForge/Editor/Avatar/WardrobeScanner.cs").read_text(encoding="utf-8-sig")
    selected = "\n".join(_method(source, signature) for signature in (
        "private class FxState",
        "private static string BuildStatePath", "private static string BuildMachinePath",
        "private static string FindStatePath", "private static void CollectStates",
        "private static List<string> ConditionParameters", "private static void CollectAnyStateEquals",
        "private static void CollectStateEquals", "private static void ReadClipToggles", "private static List<object> BuildWardrobes",
    ))
    selection = (ROOT / "Assets/VRCForge/Editor/AnimationBindingReadSelection.cs").read_text(encoding="utf-8-sig")
    pattern = _method(selection, "internal static string ActivationPattern")
    program = STUBS + "static class AnimationBindingReadSelection {" + pattern + "} class Probe {" + selected + RUNNER.split("class Probe {", 1)[1]
    assert _run_probe(tmp_path, program).count("PASS ") == 22


def _run_probe(tmp_path: Path, program: str) -> str:
    base = Path(os.environ.get("DOTNET_ROOT") or (Path.home() / "AppData/Local/Programs/dotnet8"))
    dotnet = base / "dotnet.exe"
    compilers = sorted((base / "sdk").glob("8.*/Roslyn/bincore/csc.dll"))
    refs = sorted((base / "packs/Microsoft.NETCore.App.Ref").glob("8.*/ref/net8.0"))
    if not dotnet.exists() or not compilers or not refs:
        pytest.skip(".NET 8 SDK/reference pack required")
    cs = tmp_path / "Probe.cs"; cs.write_text(program, encoding="utf-8")
    dll = tmp_path / "Probe.dll"
    command = [str(dotnet), str(compilers[-1]), "-nologo", "-target:exe", "-nostdlib+", "-langversion:8.0", f"-out:{dll}"]
    command += [f"-r:{path}" for path in refs[-1].glob("*.dll")] + [str(cs)]
    compiled = subprocess.run(command, capture_output=True, text=True, timeout=60)
    assert compiled.returncode == 0, compiled.stdout + compiled.stderr
    (tmp_path / "Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions":{"tfm":"net8.0","framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}), encoding="utf-8")
    result = subprocess.run([str(dotnet), str(dll)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout
