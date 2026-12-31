using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using Object = UnityEngine.Object;
#if UNITY_6000_2_OR_NEWER
using LiveId = UnityEngine.EntityId;
#else
using LiveId = System.Int32;
#endif

namespace VRCForge.Editor
{
    // Editor callbacks publish immutable deltas. Transport threads never call Unity APIs.
    internal static class EngramJournal
    {
        private static readonly object Gate = new();
        private static readonly Queue<(long seq, JObject delta, int size)> Ring = new();
        private static readonly Dictionary<LiveId, Object> Seen = new();
        private static readonly Dictionary<LiveId, JObject> Last = new();
        private static string session;
        private static long editorEpoch, sceneEpoch, seq, floor;
        private static int bytes;
        internal static Action<Component, JObject> World;
        internal static Action<Object, JObject> Avatar;

        internal static void Initialize(string id, long epoch)
        {
            lock (Gate) { session = id; editorEpoch = epoch; }
        }

        internal static LiveId Id(Object item)
        {
#if UNITY_6000_2_OR_NEWER
            return item.GetEntityId();
#else
            return item.GetInstanceID();
#endif
        }

        internal static string Live(Object item) => Id(item).ToString();

        internal static void Detach()
        {
            lock (Gate)
            {
                Ring.Clear();
                floor = ++seq;
                bytes = 0;
            }
            Seen.Clear();
            Last.Clear();
        }

        internal static void SceneBoundary(long epoch)
        {
            lock (Gate)
            {
                EngramRead.Invalidate();
                sceneEpoch = epoch;
                Detach();
            }
        }

        private static void Publish(JObject delta)
        {
            var size = System.Text.Encoding.UTF8.GetByteCount(delta.ToString(Newtonsoft.Json.Formatting.None));
            if (size > 8192)
            {
                delta = new JObject { ["resync"] = true };
                size = 16;
            }
            lock (Gate)
            {
                Ring.Enqueue((++seq, delta, size));
                bytes += size;
                while (Ring.Count > 256 || bytes > 128 * 1024)
                {
                    var old = Ring.Dequeue();
                    floor = old.seq;
                    if (old.delta["node"] is JObject evicted)
                    {
                        var removed = Last.FirstOrDefault(p => ReferenceEquals(p.Value, evicted));
                        if (removed.Value != null) Last.Remove(removed.Key);
                    }
                    bytes -= old.size;
                }
            }
        }

        internal static JObject Since(JObject cursor)
        {
            lock (Gate)
            {
                var valid = session != null && cursor?["session"]?.ToString() == session
                    && cursor?["sceneEpoch"]?.ToString() == sceneEpoch.ToString();
                if (!long.TryParse(cursor?["seq"]?.ToString(), out var start) || !valid || start < floor || start > seq)
                    start = -1;
                var result = new JObject { ["session"] = session, ["editorEpoch"] = editorEpoch,
                    ["sceneEpoch"] = sceneEpoch, ["from"] = start, ["seq"] = seq };
                if (start != seq)
                    result["changes"] = new JArray(Ring.Where(item => item.seq > start).Select(item => item.delta.DeepClone()));
                return result;
            }
        }

        internal static void Modified(UndoPropertyModification[] edits)
        {
            Dirty(edits.Select(e => e.currentValue?.target ?? e.previousValue?.target).Where(o => o).Select(Id));
        }

        private static void Dirty(IEnumerable<LiveId> changed)
        {
            var ids = changed.Distinct().Select(id => id.ToString()).ToArray();
            if (ids.Length == 0) return;
            EngramRead.Invalidate();
            Last.Clear();
            Publish(new JObject { ["dirty"] = new JArray(ids) });
        }

        internal static void Changes(ref ObjectChangeEventStream stream)
        {
            var ids = new HashSet<LiveId>();
            for (var i = 0; i < stream.length; i++)
            {
                switch (stream.GetEventType(i))
                {
                    case ObjectChangeKind.ChangeGameObjectOrComponentProperties:
                        stream.GetChangeGameObjectOrComponentPropertiesEvent(i, out var property);
#if UNITY_6000_4_OR_NEWER
                        ids.Add(property.entityId);
#else
                        ids.Add(property.instanceId);
#endif
                        break;
                    case ObjectChangeKind.ChangeGameObjectParent:
                        stream.GetChangeGameObjectParentEvent(i, out var parent);
#if UNITY_6000_4_OR_NEWER
                        ids.Add(parent.entityId); ids.Add(parent.previousParentEntityId); ids.Add(parent.newParentEntityId);
#else
                        ids.Add(parent.instanceId); ids.Add(parent.previousParentInstanceId); ids.Add(parent.newParentInstanceId);
#endif
                        break;
                    case ObjectChangeKind.DestroyGameObjectHierarchy:
                        stream.GetDestroyGameObjectHierarchyEvent(i, out var destroy);
#if UNITY_6000_4_OR_NEWER
                        ids.Add(destroy.entityId);
#else
                        ids.Add(destroy.instanceId);
#endif
                        break;
                    case ObjectChangeKind.ChangeGameObjectStructure:
                        stream.GetChangeGameObjectStructureEvent(i, out var structure);
#if UNITY_6000_4_OR_NEWER
                        ids.Add(structure.entityId);
#else
                        ids.Add(structure.instanceId);
#endif
                        break;
                    case ObjectChangeKind.ChangeAssetObjectProperties:
                        stream.GetChangeAssetObjectPropertiesEvent(i, out var asset);
#if UNITY_6000_4_OR_NEWER
                        ids.Add(asset.entityId);
#else
                        ids.Add(asset.instanceId);
#endif
                        break;
                    case ObjectChangeKind.CreateGameObjectHierarchy:
                        stream.GetCreateGameObjectHierarchyEvent(i, out var created);
#if UNITY_6000_4_OR_NEWER
                        ids.Add(created.entityId);
#else
                        ids.Add(created.instanceId);
#endif
                        break;
                    case ObjectChangeKind.UpdatePrefabInstances:
                        stream.GetUpdatePrefabInstancesEvent(i, out var update);
#if UNITY_6000_4_OR_NEWER
                        foreach (var id in update.entityIds) ids.Add(id);
#else
                        foreach (var id in update.instanceIds) ids.Add(id);
#endif
                        break;
                    default:
                        // A scene-wide change cannot be attributed to any particular object.
                        EngramRead.Invalidate();
                        Last.Clear();
                        Publish(new JObject { ["sceneReset"] = true, ["resync"] = true });
                        return;
                }
            }
            Dirty(ids);
        }

        internal static void Imported(params string[][] changes)
        {
            var paths = changes.SelectMany(group => group).Distinct().ToArray();
            if (paths.Length == 0) return;
            EngramRead.Invalidate();
            Last.Clear();
            Publish(new JObject { ["paths"] = new JArray(paths) });
        }

        internal static void Saved(Scene scene)
        {
            var saved = Seen.Values.OfType<GameObject>().Where(go => go && go.scene == scene).ToArray();
            foreach (var go in saved) Seen.Remove(Id(go));
            ObserveRoots(saved);
        }

        internal static void ConfirmAssets(IEnumerable<Object> roots)
        {
            try
            {
                foreach (var item in roots)
                {
                    if (!item) continue;
                    if (!EditorUtility.IsPersistent(item) || EditorUtility.IsDirty(item))
                    {
                        ObserveRoots(new[] { item });
                        continue;
                    }
                    var path = AssetDatabase.GetAssetPath(item);
                    var key = EngramFacts.Persistent(item);
                    if (key == null || string.IsNullOrEmpty(path)) continue;
                    Publish(new JObject { ["asset"] = new JObject { ["goid"] = key, ["id"] = Live(item),
                        ["hash"] = AssetDatabase.GetAssetDependencyHash(path).ToString() } });
                }
            }
            catch (Exception) { Detach(); }
        }

        internal static void ObserveRoots(IEnumerable<Object> roots)
        {
            try
            {
                foreach (var item in roots)
                {
                    if (!item) continue;
                    if (EditorUtility.IsPersistent(item) && !EditorUtility.IsDirty(item))
                    {
                        ConfirmAssets(new[] { item });
                        continue;
                    }
                    if (!(item is GameObject))
                    {
                        Publish(new JObject { ["dirty"] = new JArray(Live(item)), ["resync"] = true });
                        continue;
                    }
                    var node = EngramFacts.Read(item);
                    if (node == null) continue;
                    var id = Id(item);
                    if (Last.TryGetValue(id, out var prior) && JToken.DeepEquals(prior, node)) continue;
                    if (item is GameObject && node["goid"]?.Type == JTokenType.Null) Seen[id] = item;
                    if (((JArray)node["edges"]).Count > 32)
                    {
                        Publish(new JObject { ["resync"] = true });
                        continue;
                    }
                    Last[id] = node;
                    Publish(new JObject { ["node"] = node });
                }
            }
            catch (Exception) { Detach(); } // Optional evidence cannot change the tool result.
        }
    }
}
