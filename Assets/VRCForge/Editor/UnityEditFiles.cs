using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    internal sealed partial class UnityEditPlan
    {
        readonly SortedSet<string> existing = new(StringComparer.Ordinal);
        readonly SortedSet<string> absent = new(StringComparer.Ordinal);
        readonly SortedSet<string> directories = new(StringComparer.Ordinal);
        readonly HashSet<string> paths = new(StringComparer.OrdinalIgnoreCase);
        readonly JObject witnesses = new();
        readonly Dictionary<string, byte[]> original = new();
        readonly Dictionary<string, byte[]> owned = new();
        readonly List<string> createdAssetPaths = new();
        readonly List<Object> transient = new();
        readonly List<(string id, string path, Action save)> create = new();
        readonly List<(string id, string path, Action save)> prefabs = new();
        readonly Dictionary<string, Object> saveAssets = new();
        readonly bool applying;

        JObject Scope() => new JObject { ["existing"] = new JArray(existing), ["absent"] = new JArray(absent),
            ["directories"] = new JArray(directories), ["files"] = witnesses };

        void Track(string path, bool isNew)
        {
            Need(GeneratedAssetPaths.ValidateNewAssetPath(path) == path && paths.Add(path), "Repeated or invalid asset path: " + path);
            if (!isNew)
            {
                var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "transaction input",
                    maxFileBytes: int.MaxValue, captureFileBytes: applying ? bytes => original.Add(path, bytes) : (Action<byte[]>)null);
                witnesses[path] = new JArray(evidence.Guid, evidence.File.Digest, evidence.Meta.Digest);
                existing.Add(path);
                existing.Add(path + ".meta");
                return;
            }
            SceneObjectCopyCore.ValidateRecoveryDiskPath(Path.GetFullPath(path), Application.dataPath, allowAbsent: true);
            Need(!SceneObjectCopyCore.AssetOrMetaExists(path) && !Directory.Exists(path), "Destination occupied: " + path);
            absent.Add(path);
            absent.Add(path + ".meta");
            for (string dir = Path.GetDirectoryName(path).Replace('\\', '/'); dir != "Assets" && !Directory.Exists(dir);
                dir = Path.GetDirectoryName(dir).Replace('\\', '/'))
            {
                Need(!File.Exists(dir + ".meta") && !File.Exists(dir), "Parent occupied: " + dir);
                directories.Add(dir);
                absent.Add(dir + ".meta");
            }
        }

        void Save(string path, Object obj, bool isNew)
        {
            if (isNew)
            {
                transient.Add(obj);
                create.Add((step, path, () => AssetDatabase.CreateAsset(obj, path)));
            }
            else saveAssets.Add(path, obj);
        }

        void Witness(string path)
        {
            if (!File.Exists(path)) return;
            owned[path] = File.ReadAllBytes(path);
            if (absent.Contains(path) && !createdAssetPaths.Contains(path)) createdAssetPaths.Add(path);
        }

        void Persist()
        {
            Stopped();
            foreach (var directory in directories)
            {
                Need(!Directory.Exists(directory) && !File.Exists(directory + ".meta"), "Directory appeared: " + directory);
                try
                {
                    string guid = AssetDatabase.CreateFolder(Path.GetDirectoryName(directory).Replace('\\', '/'), Path.GetFileName(directory));
                    Need(AssetDatabase.GUIDToAssetPath(guid) == directory, "Could not create " + directory);
                }
                finally { Witness(directory + ".meta"); }
            }
            foreach (var batch in new[] { create, prefabs })
            {
                if (batch.Count == 0) continue;
                var started = new List<string>();
                AssetDatabase.StartAssetEditing();
                try
                {
                    foreach (var item in batch)
                    {
                        step = item.id;
                        Stopped();
                        Need(!SceneObjectCopyCore.AssetOrMetaExists(item.path) && !Directory.Exists(item.path),
                            "Destination changed: " + item.path);
                        started.Add(item.path);
                        try { item.save(); }
                        finally
                        {
                            Witness(item.path);
                            Witness(item.path + ".meta");
                        }
                    }
                }
                finally
                {
                    try { AssetDatabase.StopAssetEditing(); }
                    finally
                    {
                        foreach (var path in started)
                        {
                            if (!owned.ContainsKey(path)) Witness(path);
                            if (!owned.ContainsKey(path + ".meta")) Witness(path + ".meta");
                        }
                    }
                }
                foreach (var path in started)
                    Need(AssetDatabase.LoadMainAssetAtPath(path) && owned.ContainsKey(path + ".meta"), "Import failed: " + path);
            }
            foreach (var pair in saveAssets)
            {
                Stopped();
                Need(File.ReadAllBytes(pair.Key).SequenceEqual(original[pair.Key]), "File changed before save: " + pair.Key);
                EditorUtility.SetDirty(pair.Value);
                try { AssetDatabase.SaveAssetIfDirty(pair.Value); }
                finally { Witness(pair.Key); }
                Need(!EditorUtility.IsDirty(pair.Value), "Asset still dirty: " + pair.Key);
            }
            if (sceneChanged)
            {
                Stopped();
                Need(Scene == SceneManager.GetActiveScene() && File.ReadAllBytes(Scene.path).SequenceEqual(original[Scene.path]),
                    "Scene changed on disk.");
                try { Need(NewSceneSaveAssets.SaveScene(Scene, Scene.path), "Scene save failed."); }
                finally { Witness(Scene.path); }
                Need(!Scene.isDirty && Scene == SceneManager.GetActiveScene(), "Saved scene changed.");
            }
        }

        void Restore(JArray errors)
        {
            foreach (var pair in owned.Reverse())
            {
                try
                {
                    var path = pair.Key;
                    if (directories.Any(d => d + ".meta" == path)) continue;
                    if (!File.Exists(path) && absent.Contains(path)) continue;
                    Need(File.ReadAllBytes(path).SequenceEqual(pair.Value), "Preserved changed file: " + path);
                    if (original.TryGetValue(path, out var bytes))
                    {
                        var temp = path + "." + Guid.NewGuid().ToString("N") + "~";
                        try { File.WriteAllBytes(temp, bytes); File.Replace(temp, path, null); }
                        finally { if (File.Exists(temp)) File.Delete(temp); }
                        AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                        Need(File.ReadAllBytes(path).SequenceEqual(bytes), "Restore mismatch: " + path);
                    }
                    else if (path.EndsWith(".meta", StringComparison.Ordinal))
                    {
                        var asset = path.Substring(0, path.Length - 5);
                        if (!File.Exists(asset)) File.Delete(path);
                        else
                        {
                            Need(owned.TryGetValue(asset, out var saved) && File.ReadAllBytes(asset).SequenceEqual(saved),
                                "Preserved changed asset: " + asset);
                            Need(AssetDatabase.DeleteAsset(asset), "Could not remove " + asset);
                        }
                    }
                    else if (absent.Contains(path) && !File.Exists(path + ".meta"))
                    {
                        File.Delete(path);
                    }
                }
                catch (Exception error) { errors.Add(error.Message); }
            }
            foreach (var dir in directories.Reverse())
            {
                try
                {
                    if (owned.TryGetValue(dir + ".meta", out var meta) && !Directory.EnumerateFileSystemEntries(dir).Any()
                        && File.ReadAllBytes(dir + ".meta").SequenceEqual(meta)) AssetDatabase.DeleteAsset(dir);
                }
                catch (Exception error) { errors.Add(error.Message); }
            }
            foreach (var path in absent.Where(File.Exists).Concat(directories.Where(Directory.Exists)))
                errors.Add("Residual: " + path);
        }
    }
}
