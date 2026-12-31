import json, os, shutil, subprocess
from pathlib import Path
from test_curve_fx_authoring_runtime_contract import method


def test_actual_clip_evidence_and_read_path(tmp_path):
    source = Path("Assets/VRCForge/Editor/RuntimeObservationTool.cs").read_text(encoding="utf-8")
    actual = "".join(method(source, signature) for signature in (
        "internal static JObject ClipSnapshot", "internal static void PageDetails", "internal JArray ReadStates"))
    base=Path(os.environ["DOTNET_ROOT"]) if os.environ.get("DOTNET_ROOT") else Path.home() / "AppData" / "Local" / "Microsoft" / "dotnet"
    compiler=sorted((base/"sdk").glob("*/Roslyn/bincore/csc.dll"))[-1]
    refs=sorted((base/"packs/Microsoft.NETCore.App.Ref").glob("*/ref/net8.0"))[-1]
    newtonsoft=compiler.parents[2]/"Newtonsoft.Json.dll"
    seam=r'''using System;using System.Linq;using Newtonsoft.Json.Linq;
class AnimationClip {public string name,Path;public static implicit operator bool(AnimationClip c)=>c!=null;}
struct AnimatorClipInfo {public AnimationClip clip;public float weight;}
static class AssetDatabase {public static string GetAssetPath(AnimationClip c)=>c.Path??"";public static string AssetPathToGUID(string p)=>"guid:"+p;}
'''
    runner=r'''
class Layer {
 public AnimatorClipInfo[] current,next;
 public bool IsValid()=>true;
 public int GetLayerCount()=>1;
 public string GetLayerName(int i)=>"sample";
 public float GetLayerWeight(int i)=>.75f;
 public bool IsInTransition(int i)=>true;
 public (int fullPathHash,float normalizedTime) GetCurrentAnimatorStateInfo(int i)=>(12,.4f);
 public (int fullPathHash,float normalizedTime) GetNextAnimatorStateInfo(int i)=>(14,.2f);
 public AnimatorClipInfo[] GetCurrentAnimatorClipInfo(int i)=>current;
 public AnimatorClipInfo[] GetNextAnimatorClipInfo(int i)=>next;
}
static class BlendshapeDriverScanner {
 public static void AddPlayLayer(object animator,string path,int slot,string name,float weight,AnimatorClipInfo[] current,
 AnimatorClipInfo[] next,object targets,object shapes,JArray rows,bool includeCurve){
 if(!includeCurve||current.Length!=18||next.Length!=1)throw new Exception("binding samples lost");
 rows.Add(name);}
}
object Animator=new object();
(string AvatarPath,int id) Manager=("Actor",1);
(object Targets,object Shapes) Batch=(null,null);
System.Collections.Generic.List<Layer> Controllers=new System.Collections.Generic.List<Layer>();
static int Main(){
var clips=new AnimatorClipInfo[18];for(int i=0;i<clips.Length;i++)clips[i]=new AnimatorClipInfo{clip=new AnimationClip{name="actual"+i,Path="Assets/"+i+".anim"},weight=.25f};
var job=new Probe();job.Controllers.Add(new Layer{current=clips,next=new[]{clips[2]}});
var bindings=new JArray();var state=job.ReadStates(bindings)[0];
if((string)state["layerName"]!="sample"||(float)state["layerWeight"]!=.75f||(string)bindings.Single()!="sample"
    ||(string)state["nextClips"]["clips"][0]["name"]!="actual2")throw new Exception("active or next layer evidence lost");
var captured=state["currentClips"];var page=new JObject{["frames"]=new JArray(captured.DeepClone())};PageDetails(page,0);var value=(JObject)page["frames"][0];var rows=(JArray)value["clips"];
if((bool)page["truncated"]||!(bool)page["hasMore"]||!(bool)page["detailTruncated"])throw new Exception("clip pagination must not truncate sample coverage");
var next=new JObject{["frames"]=new JArray(captured.DeepClone())};PageDetails(next,(int)page["nextRequest"]["arguments"]["detailPage"]);if((bool)next["hasMore"]||(string)next["frames"][0]["clips"][1]["name"]!="actual17")throw new Exception("next clip page lost captured data");
if(rows.Count!=16||(int)value["totalCount"]!=18||!(bool)value["truncated"]||(string)rows[0]["assetGuid"]!="guid:Assets/0.anim"||(float)rows[0]["weight"]!=.25f)throw new Exception("actual clip or bounded evidence wrong");
var runtime=ClipSnapshot(new[]{new AnimatorClipInfo{clip=new AnimationClip{name="runtime"}},new AnimatorClipInfo()});
if((string)runtime["clips"][0]["assetIdentity"]!="runtime_no_asset"||(string)runtime["clips"][1]["assetIdentity"]!="missing_clip")throw new Exception("runtime/missing identity wrong");
if((int)ClipSnapshot(Array.Empty<AnimatorClipInfo>())["totalCount"]!=0)throw new Exception("empty evidence wrong");
Console.WriteLine("PASS actual clip array, asset/runtime/null, weight, bound and empty");return 0;}
'''
    cs=tmp_path/"Probe.cs";cs.write_text(seam+"class Probe {"+actual+runner+"}",encoding="utf-8")
    dll=tmp_path/"Probe.dll"
    command=[str(base/"dotnet.exe"),str(compiler),"-nologo","-target:exe","-nostdlib+",f"-out:{dll}"]+[f"-r:{p}" for p in refs.glob("*.dll")]+[f"-r:{newtonsoft}",str(cs)]
    result=subprocess.run(command,capture_output=True,text=True,timeout=60)
    assert result.returncode==0,result.stdout+result.stderr
    shutil.copy2(newtonsoft,tmp_path/"Newtonsoft.Json.dll")
    (tmp_path/"Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions":{"tfm":"net8.0","framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}))
    result=subprocess.run([str(base/"dotnet.exe"),str(dll)],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
