"""Execute actual production scheduling/finish methods; Unity objects are explicit test seams."""
import json,os,shutil,subprocess
from pathlib import Path
import pytest
from test_curve_fx_authoring_runtime_contract import method
ROOT=Path(__file__).resolve().parents[1]

def test_actual_schedule_and_cleanup_faults(tmp_path):
    base=Path(os.environ.get("DOTNET_ROOT") or (Path.home()/"AppData/Local/Programs/dotnet8"))
    compilers=sorted((base/"sdk").glob("8.*/Roslyn/bincore/csc.dll"));refs=sorted((base/"packs/Microsoft.NETCore.App.Ref").glob("8.*/ref/net8.0"));dotnet=str(base/"dotnet.exe") if (base/"dotnet.exe").exists() else shutil.which("dotnet")
    if not dotnet or not compilers or not refs:pytest.skip("SDK/reference pack required")
    compiler=compilers[-1];newtonsoft=compiler.parents[2]/"Newtonsoft.Json.dll"
    source=(ROOT/"Assets/VRCForge/Editor/RuntimeObservationTool.cs").read_text(encoding="utf-8")
    top="\n".join(method(source,s) for s in ("internal static void PageDetails", "internal static void ValidateLimits", "internal static int DueIndex", "internal static string Digest"))
    actual="\n".join(method(source,s) for s in ("internal void RecordWatch", "private void CaptureTimed", "internal void Tick", "internal void Cleanup", "internal void Finish", "private void DescribeSeries", "internal JObject Result"))
    seams=r'''using System;using System.IO;using System.Linq;using System.Collections.Generic;using System.Security.Cryptography;using Newtonsoft.Json.Linq;
namespace UnityEngine {class Object {public static int Destroyed; public static void DestroyImmediate(object o){Destroyed++;}}}
    class Obj {public static implicit operator bool(Obj o)=>o!=null;public int GetInstanceID()=>0;}
class Texture2D:Obj {public bool Fail;public byte[] EncodeToPNG(){if(Fail)throw new IOException("encode fault");return new byte[]{1,2,3};}}
class Camera:Obj {public object targetTexture;}
class Target:Obj {public void Release(){}}
class Pump:Obj {public Action Tick,Lost;}
static class EditorApplication {public static double timeSinceStartup;public static bool isPlaying=true,isPaused=false;}
static class Application {public static bool isFocused=true;}
static class Time {public static int frameCount;}
'''
    body=r'''internal const int MaxFrames=32;internal const int MaxObservationEdge=2048;internal const long MaxObservationPixelSamples=8388608L;static Job active;static void ReleaseOwner(){active=null;}
    class ParameterStep {internal double TimeSeconds;internal string Name,Type;internal float Value;internal object Parameter;}
    static class GestureManagerRuntimeBridge {internal static object Param=new object();internal static bool Mismatch;internal static bool TryReadParameter(object m,string n,out object p,out float v,out string t){p=Param;v=Mismatch?2:0;t="Float";return true;} internal static void SetParameter(object m,object p,float v){} }
    class ManagerStub {internal string AvatarPath="avatar",ManagerPath="manager";}
    class RendererProbe {internal JObject Request=new JObject();}
    class StateBatch {
        public JArray StateIndices=new JArray(0), Restoration=new JArray();
        public JObject Request=new JObject{["viewIndices"]=new JArray(0)};
        public double TriggerTime;
        public bool Cancelled;public int AppliedFrame;public void Restore(){} public void Describe(JObject result){} public void Applying(string name){ AppliedFrame=Time.frameCount; TriggerTime=EditorApplication.timeSinceStartup; }}
    class Controller {public int GetLayerCount()=>1; public bool IsInTransition(int i)=>false;}
    class Job {
        internal Job[] Series; internal double ArtifactElapsedMs; internal int TaskIndex,AvatarId,AnimatorId; internal string ScenePath="scene";
        internal bool Waiting; internal void Begin(){Waiting=false;Started=true;StartTime=EditorApplication.timeSinceStartup;}
        internal StateBatch Batch;internal List<Controller> Controllers=new List<Controller>();internal List<JObject> Images=new List<JObject>();internal bool Done,Started=true,FailIdentity;internal string Id="job",Error="",Output,ParameterName="param",Identity="identity";internal double Deadline=12,StartTime,Duration=.5,SettleDelaySeconds=1.1,BaselineElapsedMs,SamplingElapsedMs,RegionElapsedMs,SettleWaitElapsedMs,settlingSince=-1;internal double LastWatchTime,LastTickTime,LastCaptureStartTime,LastCaptureEndTime,DeadlineElapsed,LastProbeElapsedMs,LastRenderElapsedMs,LastReadPixelsElapsedMs;internal int LastWatchFrame=-1,LastTickFrame=-1,LastCaptureStartFrame=-1,LastCaptureEndFrame=-1;internal string LastPhase="created",LastCapturePhase="none";internal bool DiagnosticFrozen,DiagnosticIsPlaying,DiagnosticIsPaused,DiagnosticIsFocused;internal int DiagnosticFrame=-1;internal int LastFrame=-1,Count=6,Next,Captures,Width=128,Height=128;internal float Requested;internal object Before=0f;internal Obj Avatar=new Obj(),Animator=new Obj();internal ManagerStub Manager=new ManagerStub();internal List<RendererProbe> Probes=new List<RendererProbe>();internal List<ParameterStep> Steps=new List<ParameterStep>();internal int NextStep;internal JArray StepReceipts=new JArray();
internal Pump Pump=new Pump();internal Camera Camera=new Camera();internal Target Target=new Target();internal Obj CameraObject=new Obj();
internal List<Texture2D> Pixels=new List<Texture2D>();internal JArray Frames=new JArray();
internal void AssertIdentity(){if(FailIdentity)throw new Exception("identity changed");}
internal double CaptureDelay,RegionDelay; internal void Capture(int i,double e){EditorApplication.timeSinceStartup+=CaptureDelay+RegionDelay;Captures++;Pixels.Add(new Texture2D());Frames.Add(new JObject{["sampleIndex"]=i,["regionElapsedMs"]=RegionDelay*1000});Images.Add((JObject)Frames.Last);}
'''
    runner=r'''
static void Check(bool value,string name){if(!value)throw new Exception(name);Console.WriteLine("PASS "+name);}
static Job Make(){return new Job{Output=Path.Combine(Path.GetTempPath(),Guid.NewGuid().ToString("N"))};}
public static int Main(){
Check(DueIndex(.31,.5,6)==3,"late frame skips missed deadlines rather than bursts");
bool rejected=false;try{ValidateLimits(.5,32,512,512);}catch(ArgumentException){rejected=true;}Check(rejected,"baseline counts against raw pixel budget");
bool portraitAccepted=true;try{ValidateLimits(.5,3,640,1280);}catch(ArgumentException){portraitAccepted=false;}Check(portraitAccepted,"portrait capture fits while preserving the aggregate raw pixel budget");
bool longEdgeAccepted=true;try{ValidateLimits(.5,2,2048,128);}catch(ArgumentException){longEdgeAccepted=false;}Check(longEdgeAccepted,"custom observation dimensions allow a 2048-pixel long edge");
bool overBudgetRejected=false;try{ValidateLimits(.5,32,1280,720);}catch(ArgumentException){overBudgetRejected=true;}Check(overBudgetRejected,"large frame batches remain bounded by 24 MiB raw pixels");
var j=Make();active=j;Time.frameCount=1;EditorApplication.timeSinceStartup=.1;j.Tick();j.Tick();Check(j.Captures==1,"duplicate frame does not sample twice");
Time.frameCount=2;EditorApplication.timeSinceStartup=.5;j.Tick();Check(j.Done&&j.Captures==2&&active==null,"finite job ends and releases owner");
Check(j.Pixels.Count==0&&j.Pump.Tick==null&&j.Pump.Lost==null,"buffer and callback cleanup");
j=Make();j.Capture(0,0);j.Pixels[0].Fail=true;active=j;j.Finish("");Check(j.Error.Contains("encode fault")&&j.Pixels.Count==0&&active==null,"encode fault still cleans resources");
j=Make();Directory.CreateDirectory(j.Output);var user=Path.Combine(j.Output,"user.txt");File.WriteAllText(user,"user");j.Capture(0,0);j.Finish("");Check(File.ReadAllText(user)=="user"&&j.Error.Contains("another operation"),"unknown directory contents preserved");
    j=Make();j.FailIdentity=true;active=j;Time.frameCount=3;j.Tick();Check(j.Done&&j.Captures==0&&j.Error=="identity changed","identity drift aborts before sample");
    j=Make();j.Steps.Add(new ParameterStep{TimeSeconds=.1,Name="A",Value=1,Type="Float",Parameter=GestureManagerRuntimeBridge.Param});j.FailIdentity=true;active=j;Time.frameCount=4;j.Tick();Check(j.StepReceipts.Count==1&&(string)j.StepReceipts[0]["status"]=="not_applied","identity failure records remaining steps");
    j=Make();j.Steps.Add(new ParameterStep{TimeSeconds=.1,Name="A",Value=1,Type="Float",Parameter=GestureManagerRuntimeBridge.Param});GestureManagerRuntimeBridge.Mismatch=true;active=j;Time.frameCount=5;EditorApplication.timeSinceStartup=.1;j.Tick();Check(j.StepReceipts.Count==1&&(string)j.StepReceipts[0]["status"]=="failed"&&(float)j.StepReceipts[0]["afterValue"]==2,"readback mismatch preserves observed after value");
    j=Make();j.StartTime=1;j.Deadline=2;active=j;Time.frameCount=9;EditorApplication.timeSinceStartup=2.1;j.RecordWatch();var diagnostics=(JObject)j.Result()["diagnostics"];Check(j.Done&&j.Error=="sampling_deadline_expired"&&(double)diagnostics["deadlineElapsed"]==1.1&&(int)diagnostics["lastWatchFrame"]==9&&(bool)diagnostics["isPlaying"]&&!((bool)diagnostics["isPaused"]),"deadline captures watch timing and editor state");
    EditorApplication.isPaused=true;EditorApplication.isPlaying=false;Application.isFocused=false;Time.frameCount=22;diagnostics=(JObject)j.Result()["diagnostics"];Check((int)diagnostics["frameCount"]==9&&(bool)diagnostics["isPlaying"]&&!((bool)diagnostics["isPaused"])&&(bool)diagnostics["isFocused"],"terminal diagnostics stay frozen across later editor changes");
    j=Make();j.Batch=new StateBatch();j.Count=3;j.Steps.AddRange(new[]{new ParameterStep{TimeSeconds=.01,Name="A",Type="Float",Parameter=GestureManagerRuntimeBridge.Param},new ParameterStep{TimeSeconds=.02,Name="B",Type="Float",Parameter=GestureManagerRuntimeBridge.Param}});
    GestureManagerRuntimeBridge.Mismatch=false;
    Time.frameCount=31;j.Tick();Check(j.NextStep==1&&j.Captures==1,"batch observes the first state before overdue steps");
    Time.frameCount=32;j.Tick();Time.frameCount=33;j.Tick();Check(j.Done&&j.Captures==3&&j.NextStep==2,"batch does not skip or merge overdue states");
    j=Make();j.Batch=new StateBatch{Cancelled=true};j.RecordWatch();Check(j.Done&&j.Error=="cancelled_by_user","watch cancellation works without a frame");
    j=Make();var next=Make();next.Started=false;next.Id="second";j.Duration=next.Duration=10;
    j.Batch=new StateBatch();next.Batch=new StateBatch();j.Count=4;next.Count=2;next.TaskIndex=1;
    j.Series=next.Series=new[]{j,next};active=j;
    j.Steps.Add(new ParameterStep{TimeSeconds=1.1,Name="param",Type="Float",Parameter=GestureManagerRuntimeBridge.Param});
    void Sample(double t){Time.frameCount++;EditorApplication.timeSinceStartup=t;j.Tick();}
    Sample(.05);Sample(.9);Check(j.Captures==1&&j.NextStep==0,"no early follow-up or extra write");
    Sample(1.5);Sample(1.55);Sample(2.61);
    Check(j.Captures==4&&j.NextStep==1&&active==next&&next.Waiting&&(string)j.Result()["status"]=="pending","both pairs preserved and owner transferred");
    next.Batch.Cancelled=true;next.RecordWatch();
    Check(active==null&&!next.Started&&(string)j.Result()["runStatus"]=="partial"&&!(bool)j.Result()["verified"],"between-task cancellation stops run before next mutation");
    j=Make();j.Batch=new StateBatch();j.Count=2;j.Duration=10;j.Series=new[]{j};active=j;
    Sample(.1);Sample(1.2);Check(j.Done&&active==null&&(string)j.Result()["runStatus"]=="completed","paired task completes");
    j=Make();j.Batch=new StateBatch();j.Count=2;j.Duration=10;j.Series=new[]{j};j.CaptureDelay=8;active=j;
    Sample(.006);Sample(8.185);
    Check(j.Done&&j.Captures==2&&j.Error=="sampling_deadline_expired"&&(string)j.Result()["runStatus"]=="partial"&&!(bool)j.Result()["verified"],"final paired capture crossing the sampling deadline cannot be certified");
    // Replay a timed eight-state observation. The last measured region finished
    // after the original 12 s watchdog, before the eighth state could be sampled.
    j=Make();j.Batch=new StateBatch();j.Count=8;j.Duration=10;j.Deadline=12;active=j;
    foreach(double offset in new[]{1.2,2.5,3.8,5,5.2,6.4,7.7})
        j.Steps.Add(new ParameterStep{TimeSeconds=offset,Name="param",Type="Float",Parameter=GestureManagerRuntimeBridge.Param});
    var starts=new[]{.0618493,1.647976,4.2679183,6.4047799,7.924796,9.5512816,11.231594};
    var measured=new[]{1.557177,2.5690666,2.088427,1.4896475,1.5968608,1.647537,1.9016997};
    for(int i=0;i<starts.Length;i++){j.RegionDelay=measured[i];Sample(starts[i]);}
    EditorApplication.timeSinceStartup=13.1573735;
    j.RecordWatch();
    Check(!j.Done&&j.Next==7&&j.NextStep==7,"measured region time does not consume the sampling window");
    j.RegionDelay=0;Sample(13.18);
    var receipt=j.Result();
    Check(j.Done&&j.Captures==8&&j.Error==""&&(string)receipt["observationRunId"]==j.Id
        &&(double)receipt["diagnostics"]["regionElapsedMs"]>12800,"timed run keeps its binding and measured cost");
    return 0;}
'''
    program=seams+"class Probe {"+top+body+actual+"}"+runner+"}"
    cs=tmp_path/"Probe.cs";cs.write_text(program,encoding="utf-8");dll=tmp_path/"Probe.dll"
    cmd=[dotnet,str(compiler),"-nologo","-target:exe","-nostdlib+","-langversion:8.0",f"-out:{dll}"]+[f"-r:{p}" for p in refs[-1].glob("*.dll")]+[f"-r:{newtonsoft}",str(cs)]
    compiled=subprocess.run(cmd,capture_output=True,text=True,timeout=60)
    assert compiled.returncode==0,compiled.stdout+compiled.stderr
    shutil.copy2(newtonsoft,tmp_path/"Newtonsoft.Json.dll")
    (tmp_path/"Probe.runtimeconfig.json").write_text(json.dumps({"runtimeOptions":{"tfm":"net8.0","framework":{"name":"Microsoft.NETCore.App","version":"8.0.0"}}}),encoding="utf-8")
    result=subprocess.run([dotnet,str(dll)],capture_output=True,text=True,timeout=30)
    assert result.returncode==0,result.stdout+result.stderr
    assert result.stdout.count("PASS ")==25
