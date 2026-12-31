using System;
using System.Linq;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRC.SDK3.ClientSim;
using VRC.SDKBase;
using VRC.Udon;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [InitializeOnLoad]
    [VRCForgeCommand(toolId:"vrc_observe_world_batch", Access=VRCForgeCommandAccess.RequiresApproval,
        UsesContinuation=true, ContinuationAction="vrc_get_world_observation", ContinuationTimeoutSeconds=90,
        Summary="When to use: run an approved local ClientSim sequence in a saved scene. When NOT to use: do not take over Play, save edits or claim remote evidence. Negative example: a local event cannot verify replication.")]
    public static class WorldObservation
    {
        public class Parameters
        {
            [VRCForgeInput("Exact active saved scene.")] public string scenePath { get; set; }
            [VRCForgeInput("Exact scene objects with optional fields.")] public JArray objects { get; set; }
            [VRCForgeInput("Finite ordered actions.")] public JArray steps { get; set; }
            [VRCForgeInput("World-space cameras. Use [] only for named field reads on every object.")] public JArray views { get; set; }
            [VRCForgeInput("App-generated unique observation job.")] public string jobId { get; set; }
        }

        const string Tool="vrc_observe_world_batch", Key="VRCForge.WorldObservation.";
        static JObject job;
        static volatile string activeId;
        static volatile bool stopped;
        static int progress=-1, due=-1;
        internal static bool HasActiveWrite => job != null;
        static JObject Result => (JObject)job["result"];
        static string Phase { get => (string)job["phase"]; set => job["phase"]=value; }

        static WorldObservation()
        {
            BuildTestJobs.Register(Tool, Stop, _=>null);
            var saved=SessionState.GetString(Key,"");
            if (saved.Length>0)
            {
                job=JObject.Parse(saved);
                activeId=(string)Result["jobId"];
                VRCForgeMcpCoreServer.ResumeWriteOwner(Tool,(JObject)job["owner"]);
                stopped=job.Value<bool>("stop");
                if (Phase=="running") { stopped=true; Result["error"]="Interrupted by script reload."; }
                Subscribe();
            }
        }

        static bool Stop(string id)
        {
            if (id==null || activeId!=id) return false;
            stopped=true;
            return true;
        }

        static void Persist()
        {
            if (job==null) return;
            job["stop"]=stopped;
            SessionState.SetString(Key,job.ToString(Formatting.None));
        }

        static void Subscribe()
        {
            EditorApplication.playModeStateChanged+=Changed;
            EditorApplication.update+=Tick;
            AssemblyReloadEvents.beforeAssemblyReload+=Reload;
            progress=Progress.Start("Local ClientSim observation",null,Progress.Options.Indefinite);
            Progress.RegisterCancelCallback(progress,()=>Stop(activeId));
        }

        static void Reload()
        {
            Persist();
            if (progress>=0) Progress.Remove(progress);
        }

        public static object HandleCommand(JObject args)
        {
            var scene=DiagnosticViews.Scene((string)args["scenePath"]);
            var id=(string)args["jobId"];
            if (job!=null || EditorApplication.isPlayingOrWillChangePlaymode || EditorApplication.isPlaying ||
                !ClientSimSettings.Instance.enableClientSim || scene.isDirty || EditorSceneManagerBusy() ||
                (EditorSettings.enterPlayModeOptionsEnabled && (EditorSettings.enterPlayModeOptions & EnterPlayModeOptions.DisableDomainReload)!=0))
                return VRCForgeToolResult.RejectedBeforeMutation("play_unavailable","Requires idle Edit Mode, saved scenes, ClientSim and domain reload.","world_observation","preflight");
            var descriptors=scene.GetRootGameObjects().SelectMany(root=>root.GetComponentsInChildren<VRC_SceneDescriptor>()).ToArray();
            if (descriptors.Length!=1 || descriptors[0].spawns==null || descriptors[0].spawns.Length==0 || !descriptors[0].spawns[0])
                return VRCForgeToolResult.RejectedBeforeMutation("clientsim_scene_descriptor","ClientSim requires one active scene descriptor with a first spawn.","world_observation","preflight");
            if (args["objects"] is not JArray objects || objects.Count is <1 or >32 || args["steps"] is not JArray steps ||
                steps.Count is <1 or >16 || args["views"] is not JArray views || views.Count*steps.Count>16 ||
                SessionState.GetString(Key+id,"")!="") throw new ArgumentException("Invalid batch size or reused job.");
            if (views.Count == 0 && objects.Any(o => o["fields"] is not JArray names || names.Count == 0))
                throw new ArgumentException("Zero-camera observation requires named fields on every object.");
            foreach (JObject o in objects) DiagnosticViews.Resolve(scene,(string)o["objectPath"]);
            foreach (JObject step in steps) Act(scene,step,false);
            foreach (JObject view in views)
                if (DiagnosticViews.Vector(view["position"])==DiagnosticViews.Vector(view["target"])) throw new ArgumentException("Invalid camera direction.");
            var result=DiagnosticViews.Begin(scene.path,id);
            result["source"]="ClientSim (local only)";
            result["samples"]=new JArray();
            result["status"]="pending";
            result["initialPlayMode"]=false;
            var owner=new JObject(VRCForgeMcpCoreServer.CurrentWriteOwner) { ["jobId"]=id };
            job=new JObject { ["owner"]=owner, ["args"]=args, ["result"]=result, ["phase"]="entering",
                ["deadline"]=EditorApplication.timeSinceStartup+75 };
            activeId=id;
            stopped=false;
            due=-1;
            try
            {
                Subscribe();
                Persist();
                EditorApplication.EnterPlaymode();
                return VRCForgeToolResult.Completed("Local observation scheduled.",result);
            }
            catch (Exception ex) { End(ex.Message); throw; }
        }

        static bool EditorSceneManagerBusy()
        {
            for (int i=0;i<SceneManager.sceneCount;i++) if (SceneManager.GetSceneAt(i).isDirty) return true;
            return EditorApplication.isCompiling || EditorApplication.isUpdating;
        }

        static void Changed(PlayModeStateChange state)
        {
            if (job==null) return;
            if (state==PlayModeStateChange.EnteredPlayMode && Phase=="entering") { Phase="running"; Persist(); }
            if (state==PlayModeStateChange.ExitingPlayMode && Phase!="exiting")
            {
                Result["error"]="Play exited externally.";
                Phase="exiting";
                Persist();
            }
            if (state==PlayModeStateChange.EnteredEditMode) Finish();
        }

        static void End(string error)
        {
            if (error!=null) Result["error"]=error;
            Phase="exiting";
            Persist();
            if (EditorApplication.isPlayingOrWillChangePlaymode || EditorApplication.isPlaying) EditorApplication.ExitPlaymode();
            else Finish();
        }

        static void Finish()
        {
            var r=Result;
            r["finalPlayMode"]=EditorApplication.isPlaying;
            var scene=SceneManager.GetActiveScene();
            r["finalScenePath"]=scene.path;
            r["finalSceneDirty"]=scene.isDirty;
            if (scene.path!=(string)r["scenePath"]) r["error"]="Original scene was not restored.";
            if (stopped && r["error"]==null) r["error"]="cancelled_by_user";
            var args=job["args"];
            var samples=(JArray)r["samples"];
            int steps=((JArray)args["steps"]).Count;
            int expectedImages=steps*((JArray)args["views"]).Count;
            int captured=((JArray)r["frames"]).Count;
            bool complete=!EditorApplication.isPlaying && r["error"]==null && samples.Count==steps;
            bool fieldsRequested=args["objects"].Any(o => o["fields"] is JArray names && names.Count>0);
            bool fieldsComplete=complete && samples.All(sample => sample.Value<bool>("fieldsVerified"));
            bool imagesComplete=complete && captured==expectedImages;
            r["fieldCoverage"]=new JObject { ["requested"]=fieldsRequested,
                ["verified"]=fieldsRequested ? new JValue(fieldsComplete) : JValue.CreateNull() };
            r["visualCoverage"]=new JObject { ["requestedFrames"]=expectedImages, ["capturedFrames"]=captured,
                ["verified"]=expectedImages>0 ? new JValue(imagesComplete) : JValue.CreateNull() };
            if (complete && !fieldsComplete) r["error"]="Requested Udon field evidence is incomplete.";
            r["ok"]=r["verified"]=fieldsComplete && imagesComplete;
            r["status"]=(bool)r["verified"]?"completed":stopped?"cancelled":"partial";
            SessionState.SetString(Key+activeId,r.ToString(Formatting.None));
            SessionState.EraseString(Key);
            job=null;
            activeId=null;
            EditorApplication.update-=Tick;
            EditorApplication.playModeStateChanged-=Changed;
            AssemblyReloadEvents.beforeAssemblyReload-=Reload;
            if (progress>=0) Progress.Remove(progress);
        }

        static void Tick()
        {
            if (job==null) return;
            try
            {
                if (Phase=="exiting")
                {
                    if (!EditorApplication.isPlayingOrWillChangePlaymode && !EditorApplication.isPlaying) Finish();
                    return;
                }
                if (stopped || EditorApplication.timeSinceStartup>(double)job["deadline"])
                { End((string)Result["error"]??(stopped?"cancelled_by_user":"ClientSim timeout")); return; }
                if (Phase!="running" || !EditorApplication.isPlaying || !ClientSimMain.HasInstance() ||
                    !Networking.IsNetworkSettled || Networking.LocalPlayer==null || !Networking.LocalPlayer.IsValid()) return;
                var scene=DiagnosticViews.Scene((string)Result["scenePath"]);
                var args=job["args"];
                var samples=(JArray)Result["samples"];
                var step=(JObject)args["steps"][samples.Count];
                if (due<0)
                {
                    foreach (JObject o in args["objects"])
                        if (DiagnosticViews.Resolve(scene,(string)o["objectPath"]).GetComponents<UdonBehaviour>()
                            .Any(u=>u.isActiveAndEnabled && !u.IsInitialized)) return;
                    Act(scene,step,true);
                    due=Time.frameCount+Mathf.Clamp(step.Value<int?>("waitFrames")??2,1,120);
                    return;
                }
                if (Time.frameCount<due) return;
                var states=new JArray();
                foreach (var o in args["objects"]) states.Add(WorldRuntimeState.Observe(scene,o.ToObject<WorldRuntimeState.Parameters>()));
                int i=0;
                foreach (JObject view in args["views"])
                {
                    if (stopped) { End("cancelled_by_user"); return; }
                    DiagnosticViews.Capture(Result,view,samples.Count,i++);
                }
                samples.Add(new JObject { ["sampleIndex"]=samples.Count, ["action"]=step, ["objects"]=states,
                    ["fieldsVerified"]=states.All(state => state.Value<bool>("fieldsVerified")),
                    ["frame"]=Time.frameCount, ["playerPosition"]=DiagnosticViews.XYZ(Networking.LocalPlayer.GetPosition()) });
                due=-1;
                if (samples.Count==((JArray)args["steps"]).Count) End(null);
            }
            catch (Exception ex) { End(ex.Message); }
        }

        static void Act(Scene scene, JObject step, bool execute)
        {
            var action=(string)step["action"];
            if (action=="observe") return;
            if (action=="teleport")
            {
                var pos=DiagnosticViews.Vector(step["position"]);
                var rot=Quaternion.Euler(DiagnosticViews.Vector(step["rotation"]));
                if (execute) Networking.LocalPlayer.TeleportTo(pos,rot);
                return;
            }
            var target=DiagnosticViews.Resolve(scene,(string)step["objectPath"]);
            if (action=="useStation" || action=="exitStation")
            {
                var station=target.GetComponents<VRCStation>().Single();
                if (!execute) return;
                if (action=="useStation") station.UseStation(Networking.LocalPlayer);
                else station.ExitStation(Networking.LocalPlayer);
                return;
            }
            var behaviours=target.GetComponents<UdonBehaviour>();
            int index=step.Value<int?>("componentIndex")??(behaviours.Length==1?0:-1);
            if (index<0 || index>=behaviours.Length) throw new ArgumentException("Select an exact UdonBehaviour componentIndex.");
            var behaviour=behaviours[index];
            if (execute && !behaviour.IsInitialized) throw new InvalidOperationException("Udon target is not initialized.");
            if (action=="interact") { if (execute) behaviour.Interact(); }
            else if (action=="event" && !string.IsNullOrWhiteSpace((string)step["eventName"]))
            { if (execute) behaviour.SendCustomEvent((string)step["eventName"]); }
            else throw new ArgumentException("Unsupported action.");
        }

        internal static object Read(string id,string path)
        {
            if (!Guid.TryParseExact(id,"N",out _)) throw new ArgumentException("Expected a job id.");
            var saved=SessionState.GetString(Key+id,"");
            var r=id==activeId ? Result : saved=="" ? null : JObject.Parse(saved);
            if (r==null || path!=(string)r["scenePath"]) return VRCForgeToolResult.Failed("No matching scene observation.");
            return VRCForgeToolResult.Completed("Local observation status.",r);
        }
    }

    [VRCForgeCommand(toolId:"vrc_get_world_observation", Access=VRCForgeCommandAccess.ReadOnly,
        Summary="When to use: read one scene observation by job ID. When NOT to use: do not start Play. Negative example: no remote join evidence.")]
    public static class WorldObservationStatus
    {
        public class Parameters
        {
            [VRCForgeInput("Original scene.")] public string scenePath { get; set; }
            [VRCForgeInput("Original job.")] public string jobId { get; set; }
        }
        public static object HandleCommand(JObject args) => WorldObservation.Read((string)args["jobId"],(string)args["scenePath"]);
    }
}
