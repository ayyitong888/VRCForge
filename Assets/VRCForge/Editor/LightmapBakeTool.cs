using System;
using System.Linq;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class LightmapBakeJob
    {
        private const string Key = "VRCForge.LightmapBake.";
        private static JObject active;
        private static bool stopped;

        [InitializeOnLoadMethod]
        private static void Resume()
        {
            var id = SessionState.GetString(Key + "active", "");
            if (id.Length != 0) Watch(JObject.Parse(SessionState.GetString(Key + id, "")));
        }

        private static void Persist()
        {
            SessionState.SetString(Key + (string)active["jobId"], active.ToString(Formatting.None));
        }

        private static void Watch(JObject job)
        {
            active = job;
            stopped = false;
            SessionState.SetString(Key + "active", (string)job["jobId"]);
            Persist();
            Lightmapping.bakeCompleted += OnCompleted;
            EditorApplication.update += Observe;
        }

        private static void OnCompleted()
        {
            active["bakeCompleted"] = true;
            Persist();
        }

        private static void Finish(string status, string error = null)
        {
            EditorApplication.update -= Observe;
            Lightmapping.bakeCompleted -= OnCompleted;
            SessionState.EraseString(Key + "active");
            // A bake updates the scene's LightingData reference. Persist it before the
            // gateway captures the after-state, so the same checkpoint undoes both.
            var saved = new JArray();
            if (status == "completed")
            {
                try
                {
                    foreach (string path in active["loadedScenes"])
                    {
                        var scene = SceneManager.GetSceneByPath(path);
                        if (!scene.isLoaded || !scene.isDirty) continue;
                        if (!EditorSceneManager.SaveScene(scene))
                            throw new InvalidOperationException("Unity could not save the lighting reference in " + path);
                        saved.Add(path);
                    }
                }
                catch (Exception ex)
                {
                    status = "failed";
                    error = ex.Message;
                }
            }
            active["savedScenes"] = saved;
            var done = status == "completed";
            active["pending"] = false;
            active["status"] = status;
            active["verified"] = done;
            active["ok"] = error == null;
            if (done) active["progress"] = 1f;
            if (error != null) active["error"] = error;
            active.Merge(GetRenderSettingsTool.LightingAssets());
            Persist();
            active = null;
        }

        private static void Observe()
        {
            if (Lightmapping.isRunning)
            {
                active["progress"] = Lightmapping.buildProgress;
                stopped = false;
                return;
            }
            // The completion callback and isRunning may change in different editor updates.
            if ((bool?)active["cancelRequested"] == true) Finish("cancelled");
            else if ((bool?)active["bakeCompleted"] == true) Finish("completed");
            else if (stopped) Finish("failed", "Unity stopped baking without reporting bakeCompleted.");
            else stopped = true;
        }

        internal static object Start(JObject args)
        {
            var job = new JObject { ["ok"] = true, ["jobId"] = args["jobId"], ["mutationStarted"] = false };
            try
            {
                var scene = GetRenderSettingsTool.ActiveScene(args);
                if (active != null || Lightmapping.isRunning)
                    throw new InvalidOperationException("Unity already has a lightmap bake in progress.");
                var loaded = Enumerable.Range(0, SceneManager.sceneCount).Select(SceneManager.GetSceneAt)
                    .Where(s => s.isLoaded).ToArray();
                var unsaved = loaded.Where(s => s.isDirty || string.IsNullOrEmpty(s.path))
                    .Select(s => !string.IsNullOrEmpty(s.path) ? s.path : string.IsNullOrEmpty(s.name) ? "Untitled" : s.name)
                    .ToArray();
                if (unsaved.Length > 0)
                    throw new InvalidOperationException("Save these scenes before baking lightmaps: " + string.Join(", ", unsaved));
                job["scenePath"] = scene.path;
                job["saveSceneLighting"] = true;
                job["loadedScenes"] = new JArray(loaded.Select(s => s.path));
                if ((bool?)args["preview"] != false)
                    return VRCForgeToolResult.Completed("Bake lightmaps and save the lighting references in the loaded scenes.", job);

                job["pending"] = true;
                job["verified"] = false;
                job["status"] = "running";
                job["progress"] = 0f;
                Watch(job);
                if (!Lightmapping.BakeAsync())
                    throw new InvalidOperationException("Unity declined to start the lightmap bake. Check Lighting settings and the Unity Console.");
                job["mutationStarted"] = true;
                job["executed"] = true;
                Persist();
                return VRCForgeToolResult.Completed("Lightmap bake started. Poll its jobId for completion.", job.DeepClone());
            }
            catch (Exception ex)
            {
                if (ReferenceEquals(active, job)) Finish("failed", ex.Message);
                job["ok"] = false;
                job["error"] = ex.Message;
                return VRCForgeToolResult.Failed(ex.Message, job);
            }
        }

        internal static object Status(string id)
        {
            if (active != null && (string)active["jobId"] == id)
                return VRCForgeToolResult.Completed("Lightmap bake progress.", active.DeepClone());
            var json = SessionState.GetString(Key + id, "");
            if (string.IsNullOrEmpty(json))
                return VRCForgeToolResult.Failed("Unknown lightmap bake job in this editor session.",
                    new { ok = false, jobId = id, pending = false, status = "not_found" });
            var job = JObject.Parse(json);
            return VRCForgeToolResult.Completed("Lightmap bake " + (string)job["status"] + ".", job);
        }

        internal static object Cancel(JObject args)
        {
            var id = (string)args["jobId"];
            if (active == null || (string)active["jobId"] != id || !Lightmapping.isRunning)
                return VRCForgeToolResult.Failed("No running lightmap bake for this jobId.",
                    new { ok = false, jobId = id, mutationStarted = false });
            if ((bool?)args["preview"] != false)
                return VRCForgeToolResult.Completed("Preview cancellation of the active bake.", active.DeepClone());
            active["cancelRequested"] = true;
            active["status"] = "cancelling";
            Persist();
            Lightmapping.Cancel();
            return VRCForgeToolResult.Completed("Cancellation requested. Poll the original bake until it stops.",
                new { ok = true, jobId = id, cancelRequested = true, executed = true, verified = true,
                      changed = true, isRunning = Lightmapping.isRunning });
        }
    }

    [VRCForgeCommand(toolId: "vrc_start_lightmap_bake", Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "When to use: through approval bake lightmaps with all loaded scenes saved. Only a completed bake saves lighting references. When NOT to use: do not check progress or start a second bake. Negative example: a successful start is not a completed bake.")]
    public static class StartLightmapBakeTool
    {
        public const string ToolName = "vrc_start_lightmap_bake";
        public sealed class Parameters
        {
            [VRCForgeInput("Unique bake job ID.")] public string jobId { get; set; }
            [VRCForgeInput("Optional active scene path.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Preview only.", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
        }
        public static object HandleCommand(JObject args) => LightmapBakeJob.Start(args);
    }

    [VRCForgeCommand(toolId: "vrc_get_lightmap_bake_status", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: read lightmap bake progress or final lighting assets by jobId. When NOT to use: do not start or cancel baking. Negative example: 100 percent progress alone does not confirm success.")]
    public static class GetLightmapBakeStatusTool
    {
        public const string ToolName = "vrc_get_lightmap_bake_status";
        public sealed class Parameters
        {
            [VRCForgeInput("Bake job ID.")] public string jobId { get; set; }
        }
        public static object HandleCommand(JObject args) => LightmapBakeJob.Status((string)args["jobId"]);
    }

    [VRCForgeCommand(toolId: "vrc_cancel_lightmap_bake", Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "When to use: through approval request cancellation of a running lightmap bake by jobId. When NOT to use: do not reverse a completed bake. Negative example: restore its checkpoint instead.")]
    public static class CancelLightmapBakeTool
    {
        public const string ToolName = "vrc_cancel_lightmap_bake";
        public sealed class Parameters
        {
            [VRCForgeInput("Bake job ID.")] public string jobId { get; set; }
            [VRCForgeInput("Preview only.", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
        }
        public static object HandleCommand(JObject args) => LightmapBakeJob.Cancel(args);
    }
}
