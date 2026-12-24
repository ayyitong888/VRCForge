using System;
using System.Collections.Concurrent;
using System.IO;
using System.Reflection;
using VRC.Core;
using System.Diagnostics;
using System.Threading.Tasks;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine.SceneManagement;
#if UDON
using VRC.SDK3.Editor;
#endif
using VRC.SDKBase.Editor;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_build_test_world", JobPollLane = "app_build_test_poll",
        Access = VRCForgeCommandAccess.RequiresApproval, Category = "diagnostics",
        Summary = "When to use: local World Build & Test through approval. When NOT to use: never publish or upload.",
        UsesContinuation = true, ContinuationAction = "status", ContinuationTimeoutSeconds = 900)]
    public static class WorldBuildTestTool
    {
#if !UDON
        // SDK 3.10.7 excludes the entire World Builder assembly until UDON is defined.
        public static object HandleCommand(JObject args) => VRCForgeToolResult.FailedWithCode(
            "world_builder_unavailable", "The SDK World Builder requires UDON.",
            new { mutationStarted = false, writeOccurred = false });
#else
        private const string Tool = "vrc_build_test_world";
        private const string Prefix = "VRCForge.WorldBuild.";
        private static readonly ConcurrentDictionary<string, Job> Jobs = new ConcurrentDictionary<string, Job>();
        private static volatile Job active;
        internal static bool HasActiveWrite => active != null;

        public sealed class Parameters
        {
            [VRCForgeInput("Exact project root.")] public string projectPath { get; set; }
            [VRCForgeInput("Exact saved World scene.")] public string scenePath { get; set; }
            [VRCForgeInput("Local client count, 1 through 8.")] public int clientCount { get; set; }
            [VRCForgeInput("Existing job; poll with this field alone.", IsRequired = false)] public string jobId { get; set; }
        }

        private sealed class Job
        {
            internal readonly string Id = Guid.NewGuid().ToString("N");
            internal readonly TaskCompletionSource<JObject> Completion =
                new TaskCompletionSource<JObject>(TaskCreationOptions.RunContinuationsAsynchronously);
            internal readonly JObject State = new JObject();
            internal volatile bool StopWaiting;
            internal IVRCSdkWorldBuilderApi Builder;
            internal bool HadCount;
            internal int Original;
            internal bool Changed;

            internal void Succeeded(object sender, string path) => State["bundlePath"] = path;
            internal void Failed(object sender, string message) => State["sdkError"] = message;
            internal void Started(object sender, object target) => State["buildStarted"] = true;

            internal void Cleanup()
            {
                AssemblyReloadEvents.beforeAssemblyReload -= Interrupted;
                EditorApplication.quitting -= Interrupted;
                EditorApplication.update -= Probe;
                if (Builder == null) return;
                Builder.OnSdkBuildSuccess -= Succeeded;
                Builder.OnSdkBuildError -= Failed;
                Builder.OnSdkBuildStart -= Started;
                if (!Changed) return;
                if (HadCount) VRCSettings.NumClients = Original;
                else EditorPrefs.DeleteKey(VRCSettings.editorPrefNumClients);
                Changed = false;
                State["clientCountRestored"] = VRCSettings.NumClients == Original &&
                    EditorPrefs.HasKey(VRCSettings.editorPrefNumClients) == HadCount;
            }

            private double deadline;
            private double nextProbe;
            private bool builderTabSelected;

            internal void Begin()
            {
                deadline = EditorApplication.timeSinceStartup + 30;
                EditorApplication.update += Probe;
            }

            private void Probe()
            {
                try
                {
                    if (StopWaiting) throw new OperationCanceledException("Stopped before SDK dispatch.");
                    var now = EditorApplication.timeSinceStartup;
                    if (now < nextProbe && now < deadline) return;
                    nextProbe = now + 1;
                    if (VRCSdkControlPanel.window == null && State["panelRequested"] == null)
                    {
                        State["panelRequested"] = true;
                        if (!EditorApplication.ExecuteMenuItem("VRChat SDK/Show Control Panel"))
                            throw new InvalidOperationException("The installed VRChat SDK control-panel menu could not be opened.");
                        return;
                    }
                    var panel = VRCSdkControlPanel.window;
                    if (panel != null && APIUser.IsLoggedIn && !builderTabSelected)
                    {
                        // SDK 3.10.7 mounts its validation scheduler only on the Builder tab.
                        var select = typeof(VRCSdkControlPanel).GetMethod("SelectTab", BindingFlags.Instance | BindingFlags.NonPublic);
                        if (select == null) throw new MissingMethodException("SDK panel SelectTab is unavailable.");
                        select.Invoke(panel, new[] { Enum.Parse(select.GetParameters()[0].ParameterType, "Builder") });
                        builderTabSelected = true;
                    }
                    var inspection = WorldBuilderReadiness.Inspect((string)State["scenePath"], 50, out var builder, out var initializing);
                    if (initializing && now < deadline) return;
                    EditorApplication.update -= Probe;
                    if (!(bool)inspection["ready"] || now > deadline)
                    {
                        State["readiness"] = inspection;
                        var reasons = (JArray)inspection["blockingReasons"];
                        // The SDK skips scene validation until project layer setup is complete.
                        if (initializing && panel != null && APIUser.IsLoggedIn)
                        {
                            if (!UpdateLayers.AreLayersSetup()) reasons.Add("VRChat Layers are not configured.");
                            if (!UpdateLayers.IsCollisionLayerMatrixSetup()) reasons.Add("The VRChat Collision Matrix is not configured.");
                        }
                        var reason = string.Join(" ", reasons.Values<string>());
                        throw new InvalidOperationException((now >= deadline ? "SDK World Builder timed out after 30 seconds. " : "") + reason);
                    }
                    Builder = builder;
                    State["clientPath"] = inspection["clientPath"];
                    Run(this);
                }
                catch (Exception error)
                {
                    Cleanup();
                    State["status"] = error is OperationCanceledException ? "cancelled" : "failed";
                    State["ok"] = false;
                    State["sdkEnded"] = null;
                    State["error"] = error.GetBaseException().Message;
                    State["commitState"] = "not_started";
                    State["requestMayHaveCommitted"] = false;
                    Finish();
                }
            }

            internal void Interrupted()
            {
                Cleanup();
                State["status"] = "interrupted";
                State["ok"] = false;
                State["sdkEnded"] = null;
                State["error"] = "Editor closing or reloading. SDK outcome unconfirmed.";
                Finish();
            }

            internal void Finish()
            {
                State["waitingStopped"] = StopWaiting;
                State["completedAt"] = DateTime.UtcNow.ToString("o");
                SessionState.SetString(Prefix + Id, State.ToString(Newtonsoft.Json.Formatting.None));
                active = null;
                Completion.TrySetResult((JObject)State.DeepClone());
                Jobs.TryRemove(Id, out _);
            }
        }

        [InitializeOnLoadMethod]
        private static void Register() => BuildTestJobs.Register(Tool, Stop,
            id => Jobs.TryGetValue(id, out var job) ? job.Completion.Task : null);

        private static bool Stop(string id)
        {
            if (!Jobs.TryGetValue(id, out var job)) return false;
            // The public World API only cancels uploads. Release the wait, retain the write owner.
            job.StopWaiting = true;
            return job.Completion.TrySetResult(null);
        }

        public static object HandleCommand(JObject args)
        {
            if (args["jobId"] != null)
            {
                var id = (string)args["jobId"];
                if (!Guid.TryParseExact(id, "N", out _)) return VRCForgeToolResult.Failed("Invalid World jobId.");
                if (Jobs.TryGetValue(id, out var job)) return Pending(job);
                var saved = SessionState.GetString(Prefix + id, "");
                if (saved.Length == 0) return VRCForgeToolResult.Failed("Unknown World jobId.");
                var result = JObject.Parse(saved);
                return (bool)result["ok"] ? VRCForgeToolResult.Completed("World build finished.", result)
                    : VRCForgeToolResult.FailedWithCode("world_build_failed", (string)result["error"], result);
            }
            try
            {
                CheckpointPrepareTool.ValidateProject(args);
                CheckpointPrepareTool.EnsureEditorReady();
                var p = args.ToObject<Parameters>();
                if (active != null || string.IsNullOrWhiteSpace(p.projectPath) ||
                    args["clientCount"]?.Type != JTokenType.Integer || p.clientCount < 1 || p.clientCount > 8)
                    throw new InvalidOperationException("Expected an idle builder, exact project and 1–8 clients.");
                var inspection = WorldBuilderReadiness.Inspect(p.scenePath, 50, out _, out var initializing);
                if (!initializing && !(bool)inspection["ready"])
                {
                    inspection["mutationStarted"] = inspection["writeOccurred"] = false;
                    return VRCForgeToolResult.FailedWithCode("world_not_ready", string.Join(" ", inspection["blockingReasons"].Values<string>()), inspection);
                }
                var next = new Job();
                next.State.Merge(new JObject
                {
                    ["jobId"] = next.Id, ["buildTool"] = Tool, ["projectPath"] = CheckpointPrepareTool.ProjectRoot(),
                    ["clientPath"] = inspection["clientPath"], ["scenePath"] = p.scenePath, ["clientCount"] = p.clientCount, ["status"] = "pending",
                    ["localOnly"] = true, ["mutationStarted"] = false, ["writeOccurred"] = false,
                    ["sdkInvoked"] = false, ["sdkStopSupported"] = false, ["sdkStopRequested"] = false, ["sdkEnded"] = false,
                    ["launchConfirmed"] = null, ["instanceConfirmed"] = null,
                    ["createdAt"] = DateTime.UtcNow.ToString("o")
                });
                active = next;
                Jobs[next.Id] = next;
                AssemblyReloadEvents.beforeAssemblyReload += next.Interrupted;
                EditorApplication.quitting += next.Interrupted;
                next.Begin();
                return Pending(next);
            }
            catch (Exception error)
            {
                return VRCForgeToolResult.FailedWithCode("world_build_rejected", error.Message,
                    new { mutationStarted = false, writeOccurred = false });
            }
        }

        private static object Pending(Job job)
        {
            var state = (JObject)job.State.DeepClone();
            state["waitingStopped"] = job.StopWaiting;
            return VRCForgeToolResult.Waiting("World Build & Test pending.", 1.0, state);
        }

        // A new matching process is a candidate for an authorized desktop observation.
        // It proves neither SDK ownership nor a successful join. Never operate on it here.
        private static JObject ObserveLaunch(string executable, DateTime started)
        {
            var candidates = new JArray();
            var evidence = new JObject { ["newProcessCandidates"] = candidates, ["unreadable"] = 0 };
            try
            {
                foreach (var process in Process.GetProcessesByName(Path.GetFileNameWithoutExtension(executable)))
                {
                    using (process)
                    {
                        try
                        {
                            var created = process.StartTime.ToUniversalTime();
                            if (created < started || !string.Equals(process.MainModule?.FileName, executable,
                                StringComparison.OrdinalIgnoreCase)) continue;
                            candidates.Add(new JObject { ["processId"] = process.Id, ["startedAt"] = created.ToString("o") });
                        }
                        catch (Exception) { evidence["unreadable"] = (int)evidence["unreadable"] + 1; }
                    }
                }
            }
            catch (Exception error) { evidence["unavailable"] = error.Message; }
            evidence["observedAt"] = DateTime.UtcNow.ToString("o");
            return evidence;
        }

        private static async void Run(Job job)
        {
            var state = job.State;
            var cursor = InvocationConsoleCapture.Begin();
            var started = DateTime.UtcNow;
            try
            {
                if (job.StopWaiting) throw new OperationCanceledException("Stopped before SDK dispatch.");
                var scene = SceneManager.GetActiveScene();
                if (scene.path != (string)state["scenePath"] || scene.isDirty || SceneManager.sceneCount != 1)
                    throw new InvalidOperationException("Active World changed before dispatch.");
                job.HadCount = EditorPrefs.HasKey(VRCSettings.editorPrefNumClients);
                job.Original = VRCSettings.NumClients;
                job.Builder.OnSdkBuildSuccess += job.Succeeded;
                job.Builder.OnSdkBuildError += job.Failed;
                job.Builder.OnSdkBuildStart += job.Started;
                job.Changed = true;
                state["mutationStarted"] = state["writeOccurred"] = true;
                VRCSettings.NumClients = (int)state["clientCount"];
                state["configuredClientCount"] = VRCSettings.NumClients;
                if (VRCSettings.NumClients != (int)state["clientCount"])
                    throw new InvalidOperationException("SDK client count readback failed.");
                state["status"] = "building";
                state["sdkInvoked"] = true;
                await job.Builder.BuildAndTest();
                state["buildTaskCompleted"] = true;
                state["bundleExists"] = File.Exists((string)state["bundlePath"]);
                if (!(bool)state["bundleExists"] || state["sdkError"] != null)
                    throw new InvalidOperationException((string)state["sdkError"] ?? "SDK returned without a confirmed bundle.");
                state["ok"] = true;
                state["status"] = "completed";
            }
            catch (Exception error)
            {
                state["ok"] = false;
                state["status"] = error is OperationCanceledException ? "cancelled" : "failed";
                state["error"] = error.Message;
            }
            finally
            {
                job.Cleanup();
                if ((bool?)state["clientCountRestored"] == false)
                {
                    state["ok"] = false;
                    state["status"] = "failed";
                    state["error"] = "SDK client count was not restored.";
                }
                if ((bool?)state["sdkInvoked"] == true)
                {
                    state["sdkEnded"] = true;
                    state["launchEvidence"] = ObserveLaunch((string)state["clientPath"], started);
                }
                else state["sdkEnded"] = null;
                state["sceneDirtyAfter"] = SceneManager.GetActiveScene().isDirty;
                state["console"] = InvocationConsoleCapture.End(cursor);
                state["commitState"] = (bool)state["mutationStarted"] ? "unknown" : "not_started";
                state["requestMayHaveCommitted"] = state["mutationStarted"];
                job.Finish();
            }
        }
#endif
    }
}
