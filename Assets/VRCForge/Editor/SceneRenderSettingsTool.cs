using System;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.Rendering;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_get_render_settings", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: read skybox, ambient lighting, fog and baked lighting assets in the active scene. When NOT to use: do not edit scene objects. Negative example: inspect a Light component separately.")]
    public static class GetRenderSettingsTool
    {
        public const string ToolName = "vrc_get_render_settings";
        public sealed class Parameters
        {
            [VRCForgeInput("Optional active scene path.", IsRequired = false)] public string scenePath { get; set; }
        }

        internal static Scene ActiveScene(JObject args)
        {
            var scene = SceneManager.GetActiveScene();
            var path = (string)args["scenePath"];
            if (!scene.IsValid() || !scene.isLoaded)
                throw new InvalidOperationException("No active loaded scene.");
            if (!string.IsNullOrEmpty(path) && !string.Equals(path, scene.path, StringComparison.Ordinal))
                throw new InvalidOperationException($"The active scene is '{scene.path}', expected '{path}'.");
            return scene;
        }

        private static JArray Rgba(Color c) => new JArray(c.r, c.g, c.b, c.a);

        internal static JObject Snapshot() => new JObject
        {
            ["skyboxMaterialPath"] = AssetDatabase.GetAssetPath(RenderSettings.skybox) ?? "",
            ["ambientMode"] = RenderSettings.ambientMode.ToString(),
            ["ambientLight"] = Rgba(RenderSettings.ambientLight),
            ["ambientSkyColor"] = Rgba(RenderSettings.ambientSkyColor),
            ["ambientEquatorColor"] = Rgba(RenderSettings.ambientEquatorColor),
            ["ambientGroundColor"] = Rgba(RenderSettings.ambientGroundColor),
            ["ambientIntensity"] = RenderSettings.ambientIntensity,
            ["fog"] = RenderSettings.fog,
            ["fogColor"] = Rgba(RenderSettings.fogColor),
            ["fogMode"] = RenderSettings.fogMode.ToString(),
            ["fogStartDistance"] = RenderSettings.fogStartDistance,
            ["fogEndDistance"] = RenderSettings.fogEndDistance,
            ["fogDensity"] = RenderSettings.fogDensity
        };

        internal static JObject LightingAssets()
        {
            var maps = LightmapSettings.lightmaps;
            var paths = maps.SelectMany(m => new[] { m.lightmapColor, m.lightmapDir, m.shadowMask })
                .Where(t => t != null).Select(t => AssetDatabase.GetAssetPath(t))
                .Where(path => !string.IsNullOrEmpty(path)).Distinct(StringComparer.Ordinal);
            return new JObject
            {
                ["lightmapCount"] = maps.Length,
                ["lightmapPaths"] = new JArray(paths),
                ["lightingDataAssetPath"] = AssetDatabase.GetAssetPath(Lightmapping.lightingDataAsset) ?? ""
            };
        }

        public static object HandleCommand(JObject args)
        {
            try
            {
                var scene = ActiveScene(args);
                var data = Snapshot();
                data["ok"] = true;
                data["scenePath"] = scene.path;
                data["sceneDirty"] = scene.isDirty;
                data["isBaking"] = Lightmapping.isRunning;
                data.Merge(LightingAssets());
                return VRCForgeToolResult.Completed("Active scene render settings.", data);
            }
            catch (Exception ex) { return VRCForgeToolResult.Failed(ex.Message); }
        }
    }

    [VRCForgeCommand(toolId: "vrc_set_render_settings", Access = VRCForgeCommandAccess.RequiresApproval,
        PreviewMode = VRCForgePreviewMode.Explicit,
        Summary = "When to use: change skybox, ambient light or fog through approval with Unity Undo. When NOT to use: do not save or bake the scene. Negative example: read settings with vrc_get_render_settings.")]
    public static class SetRenderSettingsTool
    {
        public const string ToolName = "vrc_set_render_settings";
        public sealed class Parameters
        {
            [VRCForgeInput("Optional active scene asset path.", IsRequired = false)] public string scenePath { get; set; }
            [VRCForgeInput("Skybox material asset path, empty to clear.", IsRequired = false)] public string skyboxMaterialPath { get; set; }
            [VRCForgeInput("AmbientMode name.", IsRequired = false)] public string ambientMode { get; set; }
            [VRCForgeInput("Flat light RGBA.", IsRequired = false)] public float[] ambientLight { get; set; }
            [VRCForgeInput("Sky RGBA.", IsRequired = false)] public float[] ambientSkyColor { get; set; }
            [VRCForgeInput("Equator RGBA.", IsRequired = false)] public float[] ambientEquatorColor { get; set; }
            [VRCForgeInput("Ground RGBA.", IsRequired = false)] public float[] ambientGroundColor { get; set; }
            [VRCForgeInput("Ambient intensity.", IsRequired = false)] public float? ambientIntensity { get; set; }
            [VRCForgeInput("Enable fog.", IsRequired = false)] public bool? fog { get; set; }
            [VRCForgeInput("Fog mode name.", IsRequired = false)] public string fogMode { get; set; }
            [VRCForgeInput("Fog RGBA.", IsRequired = false)] public float[] fogColor { get; set; }
            [VRCForgeInput("Fog density.", IsRequired = false)] public float? fogDensity { get; set; }
            [VRCForgeInput("Linear fog start.", IsRequired = false)] public float? fogStartDistance { get; set; }
            [VRCForgeInput("Linear fog end.", IsRequired = false)] public float? fogEndDistance { get; set; }
            [VRCForgeInput("Preview only.", IsRequired = false, DefaultLiteral = "true")] public bool? preview { get; set; } = true;
        }

        private static Color ColorValue(JToken value)
        {
            if (!(value is JArray rgba) || rgba.Count != 4)
                throw new ArgumentException("A color requires four RGBA values.");
            return new Color((float)rgba[0], (float)rgba[1], (float)rgba[2], (float)rgba[3]);
        }

        private static void Apply(JObject change)
        {
            foreach (var property in change.Properties())
            {
                var value = property.Value;
                switch (property.Name)
                {
                    case "skyboxMaterialPath":
                        var path = (string)value;
                        var material = string.IsNullOrEmpty(path) ? null : AssetDatabase.LoadAssetAtPath<Material>(path);
                        if (!string.IsNullOrEmpty(path) && !material)
                            throw new ArgumentException($"Skybox material not found: {path}");
                        RenderSettings.skybox = material;
                        break;
                    case "ambientMode": RenderSettings.ambientMode = (AmbientMode)Enum.Parse(typeof(AmbientMode), (string)value, true); break;
                    case "ambientLight": RenderSettings.ambientLight = ColorValue(value); break;
                    case "ambientSkyColor": RenderSettings.ambientSkyColor = ColorValue(value); break;
                    case "ambientEquatorColor": RenderSettings.ambientEquatorColor = ColorValue(value); break;
                    case "ambientGroundColor": RenderSettings.ambientGroundColor = ColorValue(value); break;
                    case "ambientIntensity": RenderSettings.ambientIntensity = (float)value; break;
                    case "fog": RenderSettings.fog = (bool)value; break;
                    case "fogColor": RenderSettings.fogColor = ColorValue(value); break;
                    case "fogMode": RenderSettings.fogMode = (FogMode)Enum.Parse(typeof(FogMode), (string)value, true); break;
                    case "fogDensity": RenderSettings.fogDensity = (float)value; break;
                    case "fogStartDistance": RenderSettings.fogStartDistance = (float)value; break;
                    case "fogEndDistance": RenderSettings.fogEndDistance = (float)value; break;
                }
            }
        }

        public static object HandleCommand(JObject args)
        {
            var result = new JObject { ["ok"] = true, ["mutationStarted"] = false };
            try
            {
                var scene = GetRenderSettingsTool.ActiveScene(args);
                var before = GetRenderSettingsTool.Snapshot();
                var change = new JObject(args.Properties().Where(p => before.Property(p.Name) != null));
                if (!change.HasValues) throw new ArgumentException("Specify the render settings to change.");
                result["scenePath"] = scene.path;
                result["before"] = before;
                result["requested"] = change;
                if ((bool?)args["preview"] != false)
                    return VRCForgeToolResult.Completed("Preview render settings.", result);

                // The public setters are static. Unity stores their Undo state on the active scene's RenderSettings object.
                var settings = typeof(RenderSettings).GetMethod("GetRenderSettings", BindingFlags.Static | BindingFlags.NonPublic)
                    ?.Invoke(null, null) as UnityEngine.Object;
                if (!settings) throw new InvalidOperationException("Unity did not expose the active scene's RenderSettings for Undo.");
                Undo.IncrementCurrentGroup();
                int group = Undo.GetCurrentGroup();
                const string label = "VRCForge: Edit scene render settings";
                Undo.SetCurrentGroupName(label);
                try
                {
                    Undo.RegisterCompleteObjectUndo(settings, label);
                    result["mutationStarted"] = true;
                    Apply(change);
                    Undo.FlushUndoRecordObjects();
                    var after = GetRenderSettingsTool.Snapshot();
                    var changed = !JToken.DeepEquals(before, after);
                    if (changed) EditorSceneManager.MarkSceneDirty(scene);
                    result["after"] = after;
                    result["changed"] = changed;
                    result["executed"] = true;
                    result["verified"] = true;
                    result["sceneDirty"] = scene.isDirty;
                    Undo.CollapseUndoOperations(group);
                    return VRCForgeToolResult.Completed("Read back render settings.", result);
                }
                catch
                {
                    Undo.FlushUndoRecordObjects();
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
