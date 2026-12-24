using System;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRCForge.Core.MCP;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_get_lightmap_bake_settings", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: read active lightmap resolution, samples, atlas size, CPU/GPU and automatic baking. When NOT to use: do not change settings or start a bake. Negative example: poll an existing job with get_lightmap_bake_status.")]
    public static class GetLightmapBakeSettingsTool
    {
        public const string ToolName = "vrc_get_lightmap_bake_settings";
        public sealed class Parameters
        {
            [VRCForgeInput("Optional active scene path.", IsRequired = false)] public string scenePath { get; set; }
        }

        internal static JObject Snapshot(LightingSettings settings) => new JObject
        {
            ["lightmapResolution"] = settings.lightmapResolution,
            ["directSampleCount"] = settings.directSampleCount,
            ["indirectSampleCount"] = settings.indirectSampleCount,
            ["environmentSampleCount"] = settings.environmentSampleCount,
            ["lightmapMaxSize"] = settings.lightmapMaxSize,
            ["lightmapper"] = settings.lightmapper == LightingSettings.Lightmapper.ProgressiveGPU ? "GPU" : "CPU",
#if UNITY_6000_0_OR_NEWER
            ["autoGenerate"] = Lightmapping.bakeOnSceneLoad != Lightmapping.BakeOnSceneLoadMode.Never,
#else
            ["autoGenerate"] = settings.autoGenerate,
#endif
        };

        public static object HandleCommand(JObject args)
        {
            try
            {
                var scene = GetRenderSettingsTool.ActiveScene(args);
                var assigned = Lightmapping.TryGetLightingSettings(out var settings);
                var result = Snapshot(assigned ? settings : Lightmapping.lightingSettingsDefaults);
                result["ok"] = true;
                result["scenePath"] = scene.path;
                result["sceneDirty"] = scene.isDirty;
                result["usesDefaults"] = !assigned;
                result["lightingSettingsPath"] = assigned ? AssetDatabase.GetAssetPath(settings) : "";
#if UNITY_6000_0_OR_NEWER
                result["autoGenerateMode"] = Lightmapping.bakeOnSceneLoad.ToString();
#else
                result["autoGenerateMode"] = (bool)result["autoGenerate"] ? "OnSceneChange" : "Never";
#endif
                return VRCForgeToolResult.Completed("Active scene lightmap bake settings.", result);
            }
            catch (Exception ex) { return VRCForgeToolResult.Failed(ex.Message); }
        }
    }

    [VRCForgeCommand(toolId: "vrc_set_lightmap_bake_settings", Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "When to use: edit lightmap resolution, samples, atlas size, CPU/GPU or automatic baking through approval with Unity Undo. When NOT to use: do not save or start a bake. Negative example: use get_lightmap_bake_settings for inspection.")]
    public static class SetLightmapBakeSettingsTool
    {
        public const string ToolName = "vrc_set_lightmap_bake_settings";
        public sealed class Parameters
        {
            [VRCForgeInput("Optional active scene path.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Lightmap texels per world unit.", IsRequired = false)] public float? lightmapResolution { get; set; }
            [VRCForgeInput("Direct lighting samples.", IsRequired = false)] public int? directSampleCount { get; set; }
            [VRCForgeInput("Indirect lighting samples.", IsRequired = false)] public int? indirectSampleCount { get; set; }
            [VRCForgeInput("Environment lighting samples.", IsRequired = false)] public int? environmentSampleCount { get; set; }
            [VRCForgeInput("Maximum lightmap dimension in pixels.", IsRequired = false)] public int? lightmapMaxSize { get; set; }
            [VRCForgeInput("Progressive lightmapper: CPU or GPU.", IsRequired = false)] public string lightmapper { get; set; }
            [VRCForgeInput("Automatic baking on scene changes, or on load if data is missing in Unity 6. False disables it.", IsRequired = false)] public bool? autoGenerate { get; set; }
            [VRCForgeInput("Preview only.", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
        }

        private static void Apply(LightingSettings settings, JObject changes)
        {
            if (changes["lightmapResolution"] != null) settings.lightmapResolution = (float)changes["lightmapResolution"];
            if (changes["directSampleCount"] != null) settings.directSampleCount = (int)changes["directSampleCount"];
            if (changes["indirectSampleCount"] != null) settings.indirectSampleCount = (int)changes["indirectSampleCount"];
            if (changes["environmentSampleCount"] != null) settings.environmentSampleCount = (int)changes["environmentSampleCount"];
            if (changes["lightmapMaxSize"] != null) settings.lightmapMaxSize = (int)changes["lightmapMaxSize"];
            if (changes["lightmapper"] != null)
                settings.lightmapper = (string)changes["lightmapper"] == "GPU"
                    ? LightingSettings.Lightmapper.ProgressiveGPU : LightingSettings.Lightmapper.ProgressiveCPU;
            if (changes["autoGenerate"] == null) return;
#if UNITY_6000_0_OR_NEWER
            Lightmapping.bakeOnSceneLoad = (bool)changes["autoGenerate"]
                ? Lightmapping.BakeOnSceneLoadMode.IfMissingLightingData : Lightmapping.BakeOnSceneLoadMode.Never;
#else
            settings.autoGenerate = (bool)changes["autoGenerate"];
#endif
        }

        public static object HandleCommand(JObject args)
        {
            var result = new JObject { ["ok"] = true, ["mutationStarted"] = false };
            try
            {
                var scene = GetRenderSettingsTool.ActiveScene(args);
                var assigned = Lightmapping.TryGetLightingSettings(out var settings);
                var before = GetLightmapBakeSettingsTool.Snapshot(assigned ? settings : Lightmapping.lightingSettingsDefaults);
                var requested = new JObject(args.Properties().Where(p => before.Property(p.Name) != null));
                if (!requested.HasValues) throw new ArgumentException("Specify the lightmap bake settings to change.");
                if (requested["lightmapper"] != null)
                {
                    var device = ((string)requested["lightmapper"])?.ToUpperInvariant();
                    if (device != "CPU" && device != "GPU") throw new ArgumentException("Choose CPU or GPU for lightmapper.");
                    requested["lightmapper"] = device;
                }
                if (requested["lightmapResolution"] != null) requested["lightmapResolution"] = (float)requested["lightmapResolution"];
                foreach (var p in requested.Properties())
                    if ((p.Value.Type == JTokenType.Float || p.Value.Type == JTokenType.Integer) && (double)p.Value <= 0)
                        throw new ArgumentException(p.Name + " must be positive.");
                var changes = new JObject(requested.Properties().Where(p => !JToken.DeepEquals(before[p.Name], p.Value)));
                result["scenePath"] = scene.path;
                result["lightingSettingsPath"] = assigned ? AssetDatabase.GetAssetPath(settings) : "";
                result["before"] = before;
                result["requested"] = requested;
                result["wouldChange"] = changes.HasValues;
                if ((bool?)args["preview"] != false)
                    return VRCForgeToolResult.Completed("Preview lightmap bake settings.", result);
                if (!changes.HasValues)
                {
                    result["after"] = before;
                    result["changed"] = false;
                    result["executed"] = true;
                    result["verified"] = true;
                    result["sceneDirty"] = scene.isDirty;
                    return VRCForgeToolResult.Completed("Lightmap bake settings already match.", result);
                }

                const string label = "VRCForge: Edit lightmap bake settings";
                Undo.IncrementCurrentGroup();
                int group = Undo.GetCurrentGroup();
                Undo.SetCurrentGroupName(label);
                try
                {
                    bool editSettings = true;
                    bool editScene = !assigned;
#if UNITY_6000_0_OR_NEWER
                    editSettings = changes.Properties().Any(p => p.Name != "autoGenerate");
                    editScene |= changes["autoGenerate"] != null;
#endif
                    if (editScene)
                    {
                        // The scene owns both its LightingSettings reference and the Unity 6 bake-on-load mode.
                        var owner = typeof(LightmapEditorSettings).GetMethod("GetLightmapSettings", BindingFlags.NonPublic | BindingFlags.Static)
                            ?.Invoke(null, null) as Object;
                        if (!owner) throw new InvalidOperationException("Unity did not expose the scene's LightmapSettings for Undo.");
                        Undo.RegisterCompleteObjectUndo(owner, label);
                    }
                    result["mutationStarted"] = true;
                    if (editSettings && !assigned)
                    {
                        settings = Object.Instantiate(Lightmapping.lightingSettingsDefaults);
                        settings.name = "Lighting Settings";
                        Undo.RegisterCreatedObjectUndo(settings, label);
                        Lightmapping.lightingSettings = settings;
                    }
                    else if (editSettings) Undo.RegisterCompleteObjectUndo(settings, label);
                    Apply(settings, changes);
                    Undo.FlushUndoRecordObjects();
                    var after = GetLightmapBakeSettingsTool.Snapshot(Lightmapping.TryGetLightingSettings(out var current)
                        ? current : Lightmapping.lightingSettingsDefaults);
                    foreach (var p in changes.Properties())
                        if (!JToken.DeepEquals(after[p.Name], p.Value))
                            throw new InvalidOperationException($"Unity returned {after[p.Name]} for {p.Name}, requested {p.Value}.");
                    if (editSettings) EditorUtility.SetDirty(settings);
                    if (editScene || !EditorUtility.IsPersistent(settings)) EditorSceneManager.MarkSceneDirty(scene);
                    result["after"] = after;
                    result["changed"] = true;
                    result["executed"] = true;
                    result["verified"] = true;
                    result["sceneDirty"] = scene.isDirty;
                    Undo.CollapseUndoOperations(group);
                    return VRCForgeToolResult.Completed("Read back lightmap bake settings.", result);
                }
                catch
                {
                    Undo.RevertAllDownToGroup(group);
                    result["rolledBack"] = true;
                    result["mutationStarted"] = false;
                    throw;
                }
            }
            catch (Exception ex)
            {
                result["ok"] = false;
                result["error"] = ex.Message;
                return VRCForgeToolResult.Failed(ex.Message, result);
            }
        }
    }
}
