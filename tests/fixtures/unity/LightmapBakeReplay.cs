using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using VRCForge.Editor;
using UnityEngine;

namespace UnityEngine
{
    class Object
    {
        public string name;
        public static implicit operator bool(Object value) => value != null;
        public static T Instantiate<T>(T original) where T : Object => (T)original.MemberwiseClone();
    }
    class LightingSettings : Object
    {
        public enum Lightmapper { ProgressiveCPU, ProgressiveGPU }
        public Lightmapper lightmapper;
        public float lightmapResolution = 40;
        public int directSampleCount = 32, indirectSampleCount = 512, environmentSampleCount = 256, lightmapMaxSize = 1024;
        public bool autoGenerate;
    }
}
namespace UnityEngine.SceneManagement
{
    class Scene
    {
        public string path, name;
        public bool isDirty, isLoaded = true;
    }
    static class SceneManager
    {
        public static Scene[] Scenes = { new() { path = "Assets/Room.unity" }, new() { path = "Assets/Garden.unity" } };
        public static int sceneCount => Scenes.Length;
        public static Scene GetSceneAt(int i) => Scenes[i];
        public static Scene GetSceneByPath(string path) => Scenes.Single(s => s.path == path);
    }
}
namespace UnityEditor.SceneManagement
{
    static class EditorSceneManager
    {
        public static List<string> Saved = new();
        public static bool SaveScene(Scene scene) { Saved.Add(scene.path); scene.isDirty = false; return true; }
        public static void MarkSceneDirty(Scene scene) => scene.isDirty = true;
    }
}
namespace UnityEditor
{
    class InitializeOnLoadMethodAttribute : Attribute { }
    static class EditorApplication { public static Action update; }
    static class AssetDatabase { public static string GetAssetPath(LightingSettings settings) => ""; }
    static class EditorUtility
    {
        public static bool IsPersistent(LightingSettings settings) => false;
        public static void SetDirty(LightingSettings settings) { }
    }
    static class LightmapEditorSettings { static UnityEngine.Object GetLightmapSettings() => new(); }
    static class Undo
    {
        public static void IncrementCurrentGroup() { }
        public static int GetCurrentGroup() => 1;
        public static void SetCurrentGroupName(string name) { }
        public static void RegisterCompleteObjectUndo(UnityEngine.Object o, string name) { }
        public static void RegisterCreatedObjectUndo(UnityEngine.Object o, string name) { }
        public static void FlushUndoRecordObjects() { }
        public static void CollapseUndoOperations(int group) { }
        public static void RevertAllDownToGroup(int group) { }
    }
    static class SessionState
    {
        static Dictionary<string, string> data = new();
        public static string GetString(string key, string fallback) => data.GetValueOrDefault(key, fallback);
        public static void SetString(string key, string value) => data[key] = value;
        public static void EraseString(string key) => data.Remove(key);
    }
    static class Lightmapping
    {
        public enum BakeOnSceneLoadMode { Never, IfMissingLightingData }
        public static BakeOnSceneLoadMode bakeOnSceneLoad;
        public static LightingSettings lightingSettings, lightingSettingsDefaults = new();
        public static bool TryGetLightingSettings(out LightingSettings settings) => settings = lightingSettings;
        public static bool isRunning;
        public static float buildProgress => 1f;
        public static Action bakeCompleted;
        public static bool BakeAsync() => isRunning = true;
        public static void Cancel() => isRunning = false;
    }
}
namespace VRCForge.Editor
{
    static class GetRenderSettingsTool
    {
        public static Scene ActiveScene(JObject args) => SceneManager.GetSceneAt(0);
        public static JObject LightingAssets() => new();
    }
}
class Replay
{
    static void Main()
    {
        var room = SceneManager.GetSceneAt(0);
        var garden = SceneManager.GetSceneAt(1);
        var args = new JObject { ["jobId"] = "job", ["preview"] = false };
        var unchanged = (VRCForgeToolResult)SetLightmapBakeSettingsTool.HandleCommand(
            new JObject { ["preview"] = false, ["autoGenerate"] = false });
        if (!unchanged.IsSuccessful || (bool)((JObject)unchanged.Payload)["changed"] || room.isDirty || Lightmapping.lightingSettings)
            throw new Exception("Disabling an already-disabled option must not dirty the scene or copy defaults.");
        garden.isDirty = true;
        var rejected = (VRCForgeToolResult)LightmapBakeJob.Start(args);
        if (rejected.IsSuccessful || !rejected.Message.Contains(garden.path) || Lightmapping.isRunning)
            throw new Exception("Unsaved changes in an additive scene must prevent baking.");
        garden.isDirty = false;
        foreach (var status in new[] { "cancelled", "failed", "completed" })
        {
            room.isDirty = false;
            if (!((VRCForgeToolResult)LightmapBakeJob.Start(args)).IsSuccessful) throw new Exception("Start");
            room.isDirty = true;
            if (status == "cancelled") LightmapBakeJob.Cancel(args);
            Lightmapping.isRunning = false;
            if (status != "failed") Lightmapping.bakeCompleted();
            EditorApplication.update();
            EditorApplication.update?.Invoke();
            var result = (JObject)((VRCForgeToolResult)LightmapBakeJob.Status("job")).Payload;
            var expected = status == "completed" ? new[] { room.path } : Array.Empty<string>();
            if ((string)result["status"] != status || !EditorSceneManager.Saved.SequenceEqual(expected)
                || !result["savedScenes"].Values<string>().SequenceEqual(expected))
                throw new Exception(status + " erroneously saved or lost a scene: " + result);
        }
        var edit = new JObject { ["preview"] = false, ["lightmapper"] = "GPU", ["lightmapResolution"] = 12.5,
            ["directSampleCount"] = 16, ["autoGenerate"] = true };
        var written = (VRCForgeToolResult)SetLightmapBakeSettingsTool.HandleCommand(edit);
        var read = (JObject)((VRCForgeToolResult)GetLightmapBakeSettingsTool.HandleCommand(new JObject())).Payload;
        if (!written.IsSuccessful || (string)read["lightmapper"] != "GPU" || (float)read["lightmapResolution"] != 12.5f
            || !(bool)read["autoGenerate"] || (int)read["directSampleCount"] != 16 || (int)read["indirectSampleCount"] != 512
            || Lightmapping.lightingSettingsDefaults.directSampleCount != 32 || !room.isDirty || EditorSceneManager.Saved.Count != 1)
            throw new Exception("Editing lighting settings changed defaults, saved the scene or lost values: " + read);
    }
}
