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
    static class EditorApplication
    {
        public static Action quitting, update;
        public static bool isPlayingOrWillChangePlaymode, isUpdating, isCompiling;
        public static double timeSinceStartup;
        public static int Opens;
        public static bool ExecuteMenuItem(string path)
        {
            Opens++;
            if (VRC.Core.APIUser.IsLoggedIn) VRCSdkControlPanel.window = new();
            return path == "VRChat SDK/Show Control Panel";
        }
    }
    static class EditorUtility { public static bool scriptCompilationFailed; }
    static class BuildPipeline { public static bool isBuildingPlayer; }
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
        public static Scene GetActiveScene() => new();
        public class Scene
        {
            public string path = "Assets/Room.unity";
            public bool isDirty;
            public Scene[] GetRootGameObjects() => new[] { this };
            public T[] GetComponentsInChildren<T>(bool all) => new[] { (T)(object)Probe.Descriptor };
        }
    }
}
namespace UnityEngine { class Object { public string name = "fixture"; } }
namespace VRC.Core { static class APIUser { public static bool IsLoggedIn; } }
namespace VRC.SDKBase
{
    class VRC_SceneDescriptor : UnityEngine.Object
    {
        public VRC_SceneDescriptor gameObject => this;
        public bool activeInHierarchy => true;
    }
}
namespace UdonSharp { static class UdonSharpProgramAsset { public static bool AnyUdonSharpScriptHasError() => false; } }
static class UpdateLayers
{
    public static bool LayersReady, MatrixReady;
    public static bool AreLayersSetup() => LayersReady;
    public static bool IsCollisionLayerMatrixSetup() => MatrixReady;
}
class VRCSdkControlPanel : UnityEngine.Object
{
    public static VRCSdkControlPanel window;
    private IVRCSdkWorldBuilderApi _selectedBuilder;
    enum PanelTab { Account, Builder }
    public int BuilderSelections;
    void SelectTab(PanelTab tab) { BuilderSelections++; BuilderTab = tab == PanelTab.Builder; }
    public bool BuilderTab, CheckedForIssues;
    public void Select(IVRCSdkWorldBuilderApi builder) => _selectedBuilder = builder;
    public static bool TryGetBuilder(out IVRCSdkWorldBuilderApi builder) { builder = new(); return true; }
    public class Issue { public string issueText; }
    public string Error;
    public Issue[] GetGuiErrorsOrIssuesForItem(UnityEngine.Object item) =>
        item == this && Error != null ? new[] { new Issue { issueText = Error } } : Array.Empty<Issue>();
}
namespace VRC.SDKBase.Editor
{
    enum SdkBuildState { Idle, Building }
    static class SDKClientUtilities { public static string GetSavedVRCInstallPath() => typeof(Probe).Assembly.Location; }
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
        public SdkBuildState BuildState;
        protected VRCSdkControlPanel _builder = VRCSdkControlPanel.window;
        protected VRC.SDKBase.VRC_SceneDescriptor[] _scenes = { Probe.Descriptor };
        public void SetScene(VRC.SDKBase.VRC_SceneDescriptor scene) => _scenes[0] = scene;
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
    static class CompileErrorMonitor { public static JObject ReadCoreInfoSnapshot(int limit) => new(); }
}
class Probe
{
    public static VRC.SDKBase.VRC_SceneDescriptor Descriptor = new();
    static void Check(bool value) { if (!value) throw new Exception("World settlement failed"); }
    static VRCForgeToolResult Call(JObject args) => (VRCForgeToolResult)WorldBuildTestTool.HandleCommand(args);
    static void Main()
    {
        typeof(WorldBuildTestTool).GetMethod("Register", System.Reflection.BindingFlags.NonPublic |
            System.Reflection.BindingFlags.Static).Invoke(null, null);
        var args = new JObject { ["projectPath"] = "G", ["scenePath"] = "Assets/Room.unity", ["clientCount"] = 2 };
        Check(!(bool)WorldBuilderReadiness.Inspect("Assets/Room.unity", 50, out _)["ready"] && EditorApplication.Opens == 0);
        var invalid = (JObject)args.DeepClone();
        invalid["scenePath"] = "Assets/Other.unity";
        Check(Call(invalid).Kind == VRCForgeToolResultKind.Failed && EditorApplication.update == null);
        foreach (var mode in new[] { "cold", "cancel", "signedOut", "timeout", "layers", "matrix", "validation" })
        {
            UpdateLayers.LayersReady = mode != "layers" && mode != "signedOut";
            UpdateLayers.MatrixReady = mode != "matrix" && mode != "signedOut";
            VRCSdkControlPanel.window = null;
            VRC.Core.APIUser.IsLoggedIn = mode == "cold";
            var start = Call(args);
            if (start.Kind == VRCForgeToolResultKind.Failed) throw new Exception("Closed panel rejected before SDK initialization");
            var request = new JObject { ["jobId"] = ((JObject)start.Payload)["jobId"] };
            EditorApplication.update();
            var panel = VRCSdkControlPanel.window ??= new();
            var selected = new IVRCSdkWorldBuilderApi();
            VRC.Core.APIUser.IsLoggedIn = mode != "signedOut";
            void Tick(double seconds = 1) { EditorApplication.timeSinceStartup += seconds; EditorApplication.update?.Invoke(); }
            Check(panel.BuilderSelections == 0);
            Tick(0.5);
            Check(panel.BuilderSelections == 0);
            Tick(0.5);
            Check(EditorPrefs.Value == null && EditorApplication.update != null);
            if (mode == "cancel") { Check(BuildTestJobs.Stop((string)request["jobId"])); Tick(); }
            else if (mode == "cold")
            {
                Check(panel.BuilderTab);
                panel.Select(selected);
                Tick();
                Check(EditorPrefs.Value == null);
                selected.SetScene(new());
                panel.CheckedForIssues = true;
                Tick();
                Check(EditorPrefs.Value == null);
                selected.SetScene(Descriptor);
                Tick();
                Check(EditorPrefs.Value == 2);
                selected.Finish.SetResult(true);
            }
            else if (mode == "validation")
            {
                panel.Select(selected);
                panel.Error = "Invalid spawn point";
                panel.CheckedForIssues = true;
                Tick();
            }
            else
            {
                if (mode == "layers" || mode == "matrix") panel.Select(selected);
                Tick(29);
            }
            var result = (JObject)Call(request).Payload;
            Check(panel.BuilderSelections == (mode == "signedOut" ? 0 : 1));
            Check(EditorApplication.update == null && EditorPrefs.Value == null && !WorldBuildTestTool.HasActiveWrite);
            Check((string)result["status"] == (mode == "cold" ? "completed" : mode == "cancel" ? "cancelled" : "failed"));
            if (mode == "validation") Check((string)result["error"] == panel.Error && !(bool)result["sdkInvoked"]);
            if (mode == "signedOut" || mode == "timeout")
                Check(((string)result["error"]).Contains("signed out") == (mode == "signedOut"));
            if ((string)result["status"] == "failed")
            {
                var message = (string)result["error"];
                Check(message.Contains("VRChat Layers") == (mode == "layers"));
                Check(message.Contains("Collision Matrix") == (mode == "matrix"));
                if (mode == "layers" || mode == "matrix")
                    Check(message.Contains("30 seconds") && message.Contains("no checked cache") && !(bool)result["sdkInvoked"]);
            }
        }
        Check(EditorApplication.Opens == 7);
        foreach (var mode in new[] { "success", "failed", "stop", "before" })
        {
            int? original = mode == "failed" ? 5 : null;
            EditorPrefs.Value = original;
            var panel = VRCSdkControlPanel.window = new() { CheckedForIssues = true };
            var builder = new IVRCSdkWorldBuilderApi();
            panel.Select(builder);
            var id = (string)((JObject)Call(args).Payload)["jobId"];
            var request = new JObject { ["jobId"] = id };
            var wait = BuildTestJobs.Wait(id);
            Check(BuildTestJobs.Wait("other") == null && !BuildTestJobs.Stop("other"));
            if (mode == "before") Check(BuildTestJobs.Stop(id));
            EditorApplication.update();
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
