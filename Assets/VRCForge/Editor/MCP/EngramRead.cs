using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using Object = UnityEngine.Object;

namespace VRCForge.Editor
{
    // Only the authenticated direct-read lane calls this on the editor thread.
    internal static class EngramRead
    {
        internal const string Method = "server/engram";
        private static readonly HashSet<string> Types = new(StringComparer.OrdinalIgnoreCase)
            { ".anim", ".controller", ".overrideController", ".mat", ".prefab", ".asset", ".fbx", ".unity" };
        private static string[] paths;
        private static HashSet<string> available;
        private static readonly Stack<Transform> SceneObjects = new();
        private static string run, payload;
        private static int offset, position;
        private static long revision, initialRevision;
        internal static void Invalidate() => revision++;

        internal static JObject Read(JObject args)
        {
            var phase = (string)args["phase"];
            if (EditorApplication.isPlayingOrWillChangePlaymode || EditorApplication.isCompiling)
                return new JObject { ["error"] = "editor_busy" };
            if (phase == "start")
            {
                run = Guid.NewGuid().ToString("N");
                initialRevision = revision;
                paths = AssetDatabase.GetAllAssetPaths().Where(p => p.StartsWith("Assets/", StringComparison.Ordinal)
                    && Types.Contains(Path.GetExtension(p)) && !AssetDatabase.IsValidFolder(p)).ToArray();
                available = new HashSet<string>(paths, StringComparer.Ordinal);
                position = 0;
                payload = null;
                SceneObjects.Clear();
                return new JObject { ["run"] = run, ["count"] = paths.Length };
            }
            if (run == null || (string)args["run"] != run || initialRevision != revision)
                return new JObject { ["error"] = "snapshot_changed" };
            if (phase == "manifest")
            {
                var entries = new JArray();
                var end = Math.Min(paths.Length, position + 96);
                while (position < end)
                {
                    var path = paths[position++];
                    var main = AssetDatabase.LoadMainAssetAtPath(path);
                    entries.Add(new JObject { ["goid"] = EngramFacts.Persistent(main), ["path"] = path,
                        ["hash"] = AssetDatabase.GetAssetDependencyHash(path).ToString(),
                        ["dirty"] = main && EditorUtility.IsDirty(main) });
                }
                return new JObject { ["entries"] = entries, ["more"] = position < paths.Length };
            }
            if (phase == "assets")
            {
                if (!(args["paths"] is JArray requested) || requested.Count > 16)
                    return new JObject { ["error"] = "invalid_asset_page" };
                var files = new JArray();
                foreach (string path in requested)
                {
                    if (!available.Contains(path))
                        return new JObject { ["error"] = "invalid_asset_path" };
                    var hash = AssetDatabase.GetAssetDependencyHash(path).ToString();
                    var nodes = new JArray();
                    var file = new JObject { ["path"] = path, ["hash"] = hash, ["nodes"] = nodes };
                    files.Add(file);
                    try
                    {
                        var root = AssetDatabase.LoadMainAssetAtPath(path);
                        if (root is SceneAsset)
                        {
                            var scene = EngramFacts.Node(root, path, hash);
                            scene["root"] = path;
                            scene["partial"] = true; // unopened scenes have dependencies, no live bindings
                            nodes.Add(scene);
                        }
                        else if (root is GameObject prefab && path.EndsWith(".prefab", StringComparison.OrdinalIgnoreCase))
                        {
                            foreach (var transform in prefab.GetComponentsInChildren<Transform>(true))
                                AddObject(nodes, transform.gameObject, path, hash);
                        }
                        else
                        {
                            foreach (var value in AssetDatabase.LoadAllAssetsAtPath(path))
                                if (value && (value == root || value is AnimationClip || value is Material))
                                    Add(nodes, value, path, hash);
                        }
                        if (nodes.Count == 0) file["partial"] = true;
                    }
                    catch (Exception e) { file["partial"] = true; file["error"] = e.GetType().Name; }
                }
                return Begin(new JObject { ["files"] = files });
            }
            if (phase == "scene" || phase == "objects")
            {
                if (phase == "scene")
                {
                    SceneObjects.Clear();
                    for (var i = 0; i < SceneManager.sceneCount; i++)
                    {
                        var scene = SceneManager.GetSceneAt(i);
                        if (scene.isLoaded)
                            foreach (var root in scene.GetRootGameObjects()) SceneObjects.Push(root.transform);
                    }
                }
                var nodes = new JArray();
                var partial = false;
                for (var i = 0; i < 32 && SceneObjects.Count != 0; i++)
                {
                    var t = SceneObjects.Pop();
                    if (!t) { partial = true; continue; }
                    foreach (Transform child in t) SceneObjects.Push(child);
                    try { AddObject(nodes, t.gameObject, null, null); }
                    catch (Exception) { partial = true; }
                }
                return Begin(new JObject { ["nodes"] = nodes, ["partial"] = partial, ["more"] = SceneObjects.Count > 0 });
            }
            if (phase == "chunk" && payload != null && (int?)args["offset"] == offset) return Chunk();
            if (phase == "finish")
            {
                available = null;
                paths = null;
                run = payload = null;
                SceneObjects.Clear();
                return new JObject { ["ok"] = true };
            }
            return new JObject { ["error"] = "invalid_page" };
        }

        private static void AddObject(JArray nodes, GameObject go, string path, string hash)
        {
            Add(nodes, go, path, hash);
            foreach (var component in go.GetComponents<Component>())
                if (component && !(component is Transform)) Add(nodes, component, path, hash);
        }

        private static void Add(JArray nodes, Object item, string path, string hash)
        {
            var node = EngramFacts.Read(item, path, hash);
            if (node != null) nodes.Add(node);
        }

        private static JObject Begin(JObject data)
        {
            payload = data.ToString(Formatting.None);
            offset = 0;
            return Chunk();
        }

        private static JObject Chunk()
        {
            var count = Math.Min(24576, payload.Length - offset);
            if (char.IsHighSurrogate(payload[offset + count - 1])) count--;
            var result = new JObject { ["json"] = payload.Substring(offset, count) };
            offset += count;
            if (offset < payload.Length) result["offset"] = offset;
            else payload = null;
            return result;
        }
    }
}
