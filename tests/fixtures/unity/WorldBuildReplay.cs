using System;
using System.Threading.Tasks;
using Newtonsoft.Json.Linq;
using UnityEditor;
using VRC.SDK3.Editor;
using VRC.SDKBase.Editor;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace UnityEditor
{
    class InitializeOnLoadMethodAttribute : Attribute { }
    static class EditorApplication { public static Action delayCall, quitting; }
    static class AssemblyReloadEvents { public static Action beforeAssemblyReload; }
    static class EditorPrefs
    {
        public static int? Value;
        public static bool HasKey(string key) => Value.HasValue;
        public static void DeleteKey(string key) => Value = null;
    }
    static class SessionState
    {
        static readonly System.Collections.Generic.Dictionary<string, string> Data = new();
        public static string GetString(string key, string fallback) => Data.TryGetValue(key, out var s) ? s : fallback;
        public static void SetString(string key, string value) => Data[key] = value;
    }
}
namespace UnityEngine.SceneManagement
{
    static class SceneManager
    {
        public static int sceneCount => 1;
        public static (string path, bool isDirty) GetActiveScene() => ("Assets/Room.unity", false);
    }
}
namespace VRC.SDKBase.Editor
{
    static class VRCSettings
    {
        public const string editorPrefNumClients = "numClients";
        public static int NumClients { get => EditorPrefs.Value ?? 1; set => EditorPrefs.Value = value; }
    }
}
namespace VRC.SDK3.Editor
{
    class IVRCSdkWorldBuilderApi
    {
        public EventHandler<string> OnSdkBuildSuccess, OnSdkBuildError;
        public EventHandler<object> OnSdkBuildStart;
        public TaskCompletionSource<bool> Finish = new();
        public async Task BuildAndTest()
        {
            if (VRCSettings.NumClients != 2) throw new Exception("wrong count");
            OnSdkBuildStart(this, null);
            await Finish.Task;
            OnSdkBuildSuccess(this, typeof(Probe).Assembly.Location);
        }
    }
}
namespace VRCForge.Editor
{
    static class BuildTestJobs
    {
        public static Func<string, bool> Stop;
        public static Func<string, Task<JObject>> Wait;
        public static void Register(string name, Func<string, bool> stop, Func<string, Task<JObject>> wait)
        { Stop = stop; Wait = wait; }
    }
    static class CheckpointPrepareTool
    {
        public static void ValidateProject(JObject args) { }
        public static void EnsureEditorReady() { }
        public static string ProjectRoot() => "G";
    }
    static class InvocationConsoleCapture
    {
        public static long Begin() => 0;
        public static JObject End(long cursor) => new();
    }
    static class WorldBuilderReadiness
    {
        public static bool Ready;
        public static IVRCSdkWorldBuilderApi Builder;
        public static JObject Inspect(string path, int limit, out IVRCSdkWorldBuilderApi builder)
        {
            builder = Builder = new();
            return new JObject { ["ready"] = Ready, ["clientPath"] = "NoFixtureClient.exe" };
        }
    }
}
class Probe
{
    static void Check(bool value) { if (!value) throw new Exception("World settlement failed"); }
    static VRCForgeToolResult Call(JObject args) => (VRCForgeToolResult)WorldBuildTestTool.HandleCommand(args);
    static void Main()
    {
        typeof(WorldBuildTestTool).GetMethod("Register", System.Reflection.BindingFlags.NonPublic |
            System.Reflection.BindingFlags.Static).Invoke(null, null);
        var args = new JObject { ["projectPath"] = "G", ["scenePath"] = "Assets/Room.unity", ["clientCount"] = 2 };
        Check(Call(args).Kind == VRCForgeToolResultKind.Failed && EditorApplication.delayCall == null);
        WorldBuilderReadiness.Ready = true;
        foreach (var mode in new[] { "success", "failed", "stop", "before" })
        {
            int? original = mode == "failed" ? 5 : null;
            EditorPrefs.Value = original;
            var id = (string)((JObject)Call(args).Payload)["jobId"];
            var request = new JObject { ["jobId"] = id };
            var builder = WorldBuilderReadiness.Builder;
            var wait = BuildTestJobs.Wait(id);
            Check(BuildTestJobs.Wait("other") == null && !BuildTestJobs.Stop("other"));
            if (mode == "before") Check(BuildTestJobs.Stop(id));
            EditorApplication.delayCall();
            EditorApplication.delayCall = null;
            if (mode == "stop")
            {
                Check(BuildTestJobs.Stop(id) && wait.Result == null && WorldBuildTestTool.HasActiveWrite);
                var pending = (JObject)Call(request).Payload;
                Check((bool)pending["waitingStopped"] && !(bool)pending["sdkStopRequested"] && !(bool)pending["sdkEnded"]);
            }
            if (mode == "failed") builder.Finish.SetException(new Exception("SDK rejected"));
            else builder.Finish.SetResult(true);
            var result = (JObject)Call(request).Payload;
            Check((string)result["jobId"] == id && !WorldBuildTestTool.HasActiveWrite);
            Check((string)result["status"] == (mode == "failed" ? "failed" : mode == "before" ? "cancelled" : "completed"));
            Check(EditorPrefs.Value == original && builder.OnSdkBuildSuccess == null && builder.OnSdkBuildError == null &&
                builder.OnSdkBuildStart == null && EditorApplication.quitting == null && AssemblyReloadEvents.beforeAssemblyReload == null);
        }
    }
}
