using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

[assembly: System.Runtime.CompilerServices.InternalsVisibleTo("VRCForge.EditModeTests")]

namespace VRCForge.Editor
{
    /// <summary>
    /// Bounded, Unity-Editor-session in-memory mutation journal for precision scene rollback.
    /// Metadata and HideAndDontSave snapshot object IDs persist in Unity SessionState across
    /// script compilation / C# domain reloads and are cleared only on Unity exit (or eviction
    /// above MaxEntries = 32, scene close, or one-time rollback consumption).
    /// </summary>
    [InitializeOnLoad]
    public static class SceneMutationJournal
    {
        public const int MaxEntries = 32;

        private const string JournalSessionStateKey = "VRCForge.SceneMutationJournal.State.v1";

        private static readonly object JournalGate = new object();
        private static readonly List<JournalEntry> Entries = new List<JournalEntry>();
        private static readonly Dictionary<string, JournalEntry> EntryById =
            new Dictionary<string, JournalEntry>(StringComparer.Ordinal);
        private static bool loadedFromSessionState;

        internal static readonly HashSet<string> SkippedRootSerializedProperties = new HashSet<string>(StringComparer.Ordinal)
        {
            "m_ObjectHideFlags",
            "m_CorrespondingSourceObject",
            "m_PrefabInstance",
            "m_PrefabAsset",
            "m_PrefabInternal",
            "m_GameObject",
            "m_Script"
        };

        static SceneMutationJournal()
        {
            EditorApplication.quitting -= HandleEditorQuitting;
            EditorApplication.quitting += HandleEditorQuitting;
            EditorSceneManager.sceneClosing -= HandleSceneClosing;
            EditorSceneManager.sceneClosing += HandleSceneClosing;
        }

        public static string EffectiveSessionToken => VRCForgeMcpCoreServer.EnsureSessionToken();

        // Compatibility alias so existing tool payloads reporting `coreInstanceId` emit
        // the durable SessionState session token across domain reloads.
        public static string EffectiveInstanceId => EffectiveSessionToken;

        public static int ActiveSnapshotCount
        {
            get
            {
                lock (JournalGate)
                {
                    EnsureLoadedFromSessionStateLocked();
                    var count = 0;
                    foreach (var entry in Entries)
                    {
                        foreach (var record in entry.Records)
                        {
                            count += record.LiveSnapshotCount;
                        }
                    }
                    return count;
                }
            }
        }

        public static int EntryCount
        {
            get
            {
                lock (JournalGate)
                {
                    EnsureLoadedFromSessionStateLocked();
                    return Entries.Count;
                }
            }
        }

        public static void ClearAllSnapshots()
        {
            lock (JournalGate)
            {
                EnsureLoadedFromSessionStateLocked();
                foreach (var entry in Entries)
                {
                    entry.DisposeSnapshots();
                }
                Entries.Clear();
                EntryById.Clear();
                loadedFromSessionState = true;
                EraseSessionStateSafely();
            }
        }

        internal static void DestroySnapshotsForTesting(string journalEntryId)
        {
            if (string.IsNullOrWhiteSpace(journalEntryId))
            {
                return;
            }
            lock (JournalGate)
            {
                EnsureLoadedFromSessionStateLocked();
                if (EntryById.TryGetValue(journalEntryId.Trim(), out var entry))
                {
                    entry.DisposeSnapshots();
                    SaveToSessionStateLocked();
                }
            }
        }

        internal static void SimulateDomainReloadForTesting()
        {
            lock (JournalGate)
            {
                EnsureLoadedFromSessionStateLocked();
                SaveToSessionStateLocked();
                Entries.Clear();
                EntryById.Clear();
                loadedFromSessionState = false;
                EnsureLoadedFromSessionStateLocked();
            }
            VRCForgeMcpCoreServer.SimulateDomainReloadForTesting();
        }

        private static void HandleEditorQuitting()
        {
            ClearAllSnapshots();
        }

        private static void HandleSceneClosing(Scene scene, bool removingScene)
        {
            lock (JournalGate)
            {
                EnsureLoadedFromSessionStateLocked();
                var changed = false;
                foreach (var entry in Entries)
                {
                    if (entry.SceneHandle == scene.handle)
                    {
                        entry.SnapshotDisposedBySceneClose = true;
                        entry.DisposeSnapshots();
                        changed = true;
                    }
                }
                if (changed)
                {
                    SaveToSessionStateLocked();
                }
            }
        }

        private static void EnsureLoadedFromSessionStateLocked()
        {
            if (loadedFromSessionState)
            {
                return;
            }
            loadedFromSessionState = true;
            string raw;
            try
            {
                raw = SessionState.GetString(JournalSessionStateKey, string.Empty);
            }
            catch
            {
                return;
            }
            if (string.IsNullOrWhiteSpace(raw))
            {
                return;
            }
            try
            {
                var root = JObject.Parse(raw);
                var arr = root["entries"] as JArray;
                if (arr == null)
                {
                    return;
                }
                Entries.Clear();
                EntryById.Clear();
                foreach (var item in arr.OfType<JObject>())
                {
                    var entry = JournalEntry.FromJson(item);
                    if (entry != null && !string.IsNullOrEmpty(entry.JournalEntryId))
                    {
                        Entries.Add(entry);
                        EntryById[entry.JournalEntryId] = entry;
                    }
                }
            }
            catch
            {
                Entries.Clear();
                EntryById.Clear();
            }
        }

        private static void SaveToSessionStateLocked()
        {
            try
            {
                if (Entries.Count == 0)
                {
                    SessionState.EraseString(JournalSessionStateKey);
                    return;
                }
                var arr = new JArray();
                foreach (var entry in Entries)
                {
                    arr.Add(entry.ToJson());
                }
                var doc = new JObject
                {
                    ["schema"] = "vrcforge.scene_mutation_journal.v2",
                    ["entries"] = arr
                };
                SessionState.SetString(JournalSessionStateKey, doc.ToString(Newtonsoft.Json.Formatting.None));
            }
            catch
            {
                // Ignore SessionState persistence failures outside Editor main thread.
            }
        }

        private static void EraseSessionStateSafely()
        {
            try
            {
                SessionState.EraseString(JournalSessionStateKey);
            }
            catch
            {
                // Ignore cleanup exceptions outside Editor main thread.
            }
        }

        // ------------------------------------------------------------------
        // Snapshot Handles & Object Identity Persistence
        // ------------------------------------------------------------------

        internal struct ObjectRef
        {
            public int InstanceId;
            public string AssetPath;
            public string Name;
            public string TypeName;

            public static ObjectRef From(UnityEngine.Object obj)
            {
                if (obj == null)
                {
                    return default;
                }
                var path = string.Empty;
                try
                {
                    if (EditorUtility.IsPersistent(obj))
                    {
                        path = AssetDatabase.GetAssetPath(obj) ?? string.Empty;
                    }
                }
                catch
                {
                    path = string.Empty;
                }
                return new ObjectRef
                {
                    InstanceId = obj.GetInstanceID(),
                    AssetPath = path,
                    Name = obj.name ?? string.Empty,
                    TypeName = obj.GetType().AssemblyQualifiedName ?? obj.GetType().FullName ?? string.Empty
                };
            }

            public T Resolve<T>() where T : UnityEngine.Object
            {
                if (InstanceId != 0)
                {
                    var obj = EditorUtility.InstanceIDToObject(InstanceId) as T;
                    if (obj != null)
                    {
                        return obj;
                    }
                }
                if (!string.IsNullOrEmpty(AssetPath))
                {
                    var main = AssetDatabase.LoadMainAssetAtPath(AssetPath) as T;
                    if (main != null && (string.IsNullOrEmpty(Name) || string.Equals(main.name, Name, StringComparison.Ordinal)))
                    {
                        return main;
                    }
                    foreach (var candidate in AssetDatabase.LoadAllAssetsAtPath(AssetPath))
                    {
                        if (candidate is T typed && (string.IsNullOrEmpty(Name) || string.Equals(typed.name, Name, StringComparison.Ordinal)))
                        {
                            return typed;
                        }
                    }
                }
                return null;
            }

            public JObject ToJson()
            {
                return new JObject
                {
                    ["id"] = InstanceId,
                    ["assetPath"] = AssetPath ?? string.Empty,
                    ["name"] = Name ?? string.Empty,
                    ["type"] = TypeName ?? string.Empty
                };
            }

            public static ObjectRef FromJson(JObject obj)
            {
                if (obj == null)
                {
                    return default;
                }
                return new ObjectRef
                {
                    InstanceId = obj["id"]?.Value<int>() ?? 0,
                    AssetPath = obj["assetPath"]?.Value<string>() ?? string.Empty,
                    Name = obj["name"]?.Value<string>() ?? string.Empty,
                    TypeName = obj["type"]?.Value<string>() ?? string.Empty
                };
            }
        }

        private static UnityEngine.Object ResolveByInstanceId(int instanceId, string assetPath = "")
        {
            return new ObjectRef { InstanceId = instanceId, AssetPath = assetPath ?? string.Empty }.Resolve<UnityEngine.Object>();
        }

        public sealed class StructuralSnapshotHandle : IDisposable
        {
            private GameObject _clone;
            internal int CloneInstanceId;
            internal string PrefabAssetPath = string.Empty;
            internal string PrefabAssetGuid = string.Empty;
            internal PropertyModification[] PrefabModifications;
            internal bool HasAddedSubObjectsOrComponents;
            internal SerializedStateSnapshot ComponentSerializedState;
            internal string ComponentJson = string.Empty;
            internal bool Committed;

            internal GameObject Clone
            {
                get
                {
                    if (_clone == null && CloneInstanceId != 0)
                    {
                        _clone = EditorUtility.InstanceIDToObject(CloneInstanceId) as GameObject;
                    }
                    return _clone;
                }
                set
                {
                    _clone = value;
                    CloneInstanceId = value != null ? value.GetInstanceID() : 0;
                }
            }

            internal bool IsLive => Clone != null;

            public void Dispose()
            {
                if (Committed)
                {
                    return;
                }
                DestroyClone();
            }

            internal void DestroyClone()
            {
                var target = Clone;
                if (target != null)
                {
                    try
                    {
                        UnityEngine.Object.DestroyImmediate(target);
                    }
                    catch
                    {
                        // Ignore cleanup exceptions on already-torn-down Unity objects.
                    }
                }
                _clone = null;
                CloneInstanceId = 0;
            }

            internal JObject ToJson()
            {
                var mods = new JArray();
                if (PrefabModifications != null)
                {
                    foreach (var m in PrefabModifications)
                    {
                        if (m == null)
                        {
                            continue;
                        }
                        mods.Add(new JObject
                        {
                            ["propertyPath"] = m.propertyPath ?? string.Empty,
                            ["value"] = m.value ?? string.Empty,
                            ["target"] = ObjectRef.From(m.target).ToJson(),
                            ["objectReference"] = ObjectRef.From(m.objectReference).ToJson()
                        });
                    }
                }
                return new JObject
                {
                    ["cloneInstanceId"] = CloneInstanceId,
                    ["prefabAssetPath"] = PrefabAssetPath ?? string.Empty,
                    ["prefabAssetGuid"] = PrefabAssetGuid ?? string.Empty,
                    ["prefabModifications"] = mods,
                    ["hasAddedSubObjectsOrComponents"] = HasAddedSubObjectsOrComponents,
                    ["componentJson"] = ComponentJson ?? string.Empty,
                    ["componentSerializedState"] = ComponentSerializedState != null ? ComponentSerializedState.ToJson() : null,
                    ["committed"] = Committed
                };
            }

            internal static StructuralSnapshotHandle FromJson(JObject obj)
            {
                if (obj == null)
                {
                    return null;
                }
                var modsList = new List<PropertyModification>();
                if (obj["prefabModifications"] is JArray modsArr)
                {
                    foreach (var mObj in modsArr.OfType<JObject>())
                    {
                        modsList.Add(new PropertyModification
                        {
                            propertyPath = mObj["propertyPath"]?.Value<string>() ?? string.Empty,
                            value = mObj["value"]?.Value<string>() ?? string.Empty,
                            target = ObjectRef.FromJson(mObj["target"] as JObject).Resolve<UnityEngine.Object>(),
                            objectReference = ObjectRef.FromJson(mObj["objectReference"] as JObject).Resolve<UnityEngine.Object>()
                        });
                    }
                }
                return new StructuralSnapshotHandle
                {
                    CloneInstanceId = obj["cloneInstanceId"]?.Value<int>() ?? 0,
                    PrefabAssetPath = obj["prefabAssetPath"]?.Value<string>() ?? string.Empty,
                    PrefabAssetGuid = obj["prefabAssetGuid"]?.Value<string>() ?? string.Empty,
                    PrefabModifications = modsList.Count > 0 ? modsList.ToArray() : null,
                    HasAddedSubObjectsOrComponents = obj["hasAddedSubObjectsOrComponents"]?.Value<bool>() ?? false,
                    ComponentJson = obj["componentJson"]?.Value<string>() ?? string.Empty,
                    ComponentSerializedState = SerializedStateSnapshot.FromJson(obj["componentSerializedState"] as JObject),
                    Committed = obj["committed"]?.Value<bool>() ?? true
                };
            }
        }

        public static StructuralSnapshotHandle CaptureHierarchySnapshot(GameObject source)
        {
            if (source == null)
            {
                throw new ArgumentNullException(nameof(source));
            }
            var clone = UnityEngine.Object.Instantiate(source);
            clone.name = source.name;
            clone.SetActive(false);
            clone.transform.SetParent(null, false);
            SetHideFlagsRecursive(clone, HideFlags.HideAndDontSave);

            var handle = new StructuralSnapshotHandle { Clone = clone };
            var prefabRoot = PrefabUtility.GetOutermostPrefabInstanceRoot(source);
            if (prefabRoot != null && ReferenceEquals(prefabRoot, source))
            {
                var assetPath = PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(source) ?? string.Empty;
                handle.PrefabAssetPath = assetPath;
                handle.PrefabAssetGuid = string.IsNullOrEmpty(assetPath) ? string.Empty : AssetDatabase.AssetPathToGUID(assetPath);
                handle.PrefabModifications = PrefabUtility.GetPropertyModifications(source);
                handle.HasAddedSubObjectsOrComponents =
                    PrefabUtility.GetAddedGameObjects(source).Count > 0
                    || PrefabUtility.GetAddedComponents(source).Count > 0
                    || PrefabUtility.GetRemovedComponents(source).Count > 0;
            }
            return handle;
        }

        public static StructuralSnapshotHandle CaptureComponentSnapshot(Component component)
        {
            if (component == null)
            {
                throw new ArgumentNullException(nameof(component));
            }
            var holder = new GameObject("__VRCForgeComponentSnapshot_" + component.GetType().Name);
            holder.SetActive(false);
            holder.hideFlags = HideFlags.HideAndDontSave;
            SetHideFlagsRecursive(holder, HideFlags.HideAndDontSave);

            return new StructuralSnapshotHandle
            {
                Clone = holder,
                ComponentJson = EditorJsonUtility.ToJson(component),
                ComponentSerializedState = CaptureSerializedComponent(component)
            };
        }

        public static SerializedStateSnapshot CaptureSerializedComponent(Component component)
        {
            return SerializedStateSnapshot.Capture(component);
        }

        // ------------------------------------------------------------------
        // Recording Entry Points
        // ------------------------------------------------------------------

        public static string RecordCreatedGameObject(
            string toolId,
            string operationName,
            Scene scene,
            GameObject createdObject)
        {
            if (createdObject == null)
            {
                return string.Empty;
            }
            var record = new CreatedGameObjectRecord(createdObject);
            return CommitSingleRecord(toolId, operationName, scene, record);
        }

        public static string RecordDeletedGameObject(
            string toolId,
            string operationName,
            Scene scene,
            StructuralSnapshotHandle snapshot,
            Transform originalParent,
            string originalParentPath,
            int originalSiblingIndex,
            string originalPath,
            string originalName,
            bool originalActiveSelf,
            Vector3 originalLocalPos,
            Quaternion originalLocalRot,
            Vector3 originalLocalScale)
        {
            if (snapshot == null || !snapshot.IsLive)
            {
                throw new InvalidOperationException("DeletedGameObject snapshot handle is missing.");
            }
            snapshot.Committed = true;
            var record = new DeletedGameObjectRecord(
                snapshot,
                originalParent,
                originalParentPath,
                originalSiblingIndex,
                originalPath,
                originalName,
                originalActiveSelf,
                originalLocalPos,
                originalLocalRot,
                originalLocalScale);
            return CommitSingleRecord(toolId, operationName, scene, record);
        }

        public static string RecordGameObjectName(
            string toolId,
            string operationName,
            Scene scene,
            GameObject target,
            string beforeName,
            string agentWrittenName)
        {
            if (target == null || string.Equals(beforeName, agentWrittenName, StringComparison.Ordinal))
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new GameObjectNameRecord(target, beforeName, agentWrittenName));
        }

        public static string RecordGameObjectLayer(
            string toolId,
            string operationName,
            Scene scene,
            GameObject target,
            int beforeLayer,
            int agentWrittenLayer)
        {
            if (target == null)
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new GameObjectLayerRecord(target, beforeLayer, agentWrittenLayer));
        }

        public static string RecordGameObjectActive(
            string toolId,
            string operationName,
            Scene scene,
            GameObject target,
            bool beforeActive,
            bool agentWrittenActive)
        {
            if (target == null)
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new GameObjectActiveRecord(target, beforeActive, agentWrittenActive));
        }

        public static string RecordGameObjectActiveBatch(
            string toolId,
            string operationName,
            Scene scene,
            IEnumerable<GameObjectActiveChange> changes)
        {
            var records = new List<MutationRecord>();
            if (changes != null)
            {
                foreach (var change in changes)
                {
                    if (change.Target != null && change.BeforeActive != change.AgentWrittenActive)
                    {
                        records.Add(new GameObjectActiveRecord(
                            change.Target,
                            change.BeforeActive,
                            change.AgentWrittenActive));
                    }
                }
            }
            return records.Count == 0 ? string.Empty : CommitRecords(toolId, operationName, scene, records);
        }

        public static string RecordGameObjectParent(
            string toolId,
            string operationName,
            Scene scene,
            GameObject target,
            Transform beforeParent,
            string beforeParentPath,
            int beforeSiblingIndex,
            Vector3 beforeLocalPos,
            Quaternion beforeLocalRot,
            Vector3 beforeLocalScale)
        {
            if (target == null)
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new GameObjectParentRecord(
                    target,
                    beforeParent,
                    beforeParentPath,
                    beforeSiblingIndex,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale));
        }

        public static string RecordCreatedComponent(
            string toolId,
            string operationName,
            Scene scene,
            GameObject host,
            Component created)
        {
            if (host == null || created == null)
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new CreatedComponentRecord(host, created));
        }

        public static string RecordRemovedComponent(
            string toolId,
            string operationName,
            Scene scene,
            GameObject host,
            StructuralSnapshotHandle snapshot,
            Type componentType,
            int expectedCountAfterRemove, JObject previewOrder = null)
        {
            if (snapshot == null || !snapshot.IsLive)
            {
                throw new InvalidOperationException("RemovedComponent snapshot handle is missing.");
            }
            snapshot.Committed = true;
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new RemovedComponentRecord(host, snapshot, componentType, expectedCountAfterRemove, previewOrder));
        }

        public static string RecordComponentProperty(
            string toolId,
            string operationName,
            Scene scene,
            Component target,
            bool isSerializedPath,
            string propertyPath,
            object beforeValue,
            object agentWrittenValue)
        {
            if (target == null)
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new ComponentPropertyRecord(target, isSerializedPath, propertyPath, beforeValue, agentWrittenValue));
        }

        internal static string RecordComponentFields(string toolId, string operationName, Component target,
            IEnumerable<(System.Reflection.FieldInfo field, object before, object after)> changes)
        {
            return CommitRecords(toolId, operationName, target.gameObject.scene, changes.Select(change =>
                new ComponentPropertyRecord(target, false, change.field.Name, change.before, change.after)));
        }

        public static string RecordBlendshapeWeights(
            string toolId,
            string operationName,
            Scene scene,
            IEnumerable<BlendshapeWeightChange> changes)
        {
            var records = new List<MutationRecord>();
            if (changes != null)
            {
                foreach (var change in changes)
                {
                    if (change.Renderer != null && !Mathf.Approximately(change.BeforeWeight, change.AgentWrittenWeight))
                    {
                        records.Add(new BlendshapeWeightRecord(
                            change.Renderer,
                            change.BlendshapeIndex,
                            change.BlendshapeName,
                            change.BeforeWeight,
                            change.AgentWrittenWeight));
                    }
                }
            }
            return records.Count == 0 ? string.Empty : CommitRecords(toolId, operationName, scene, records);
        }

        public static string RecordMaterialSlots(
            string toolId,
            string operationName,
            Scene scene,
            IEnumerable<MaterialSlotChange> changes)
        {
            var records = new List<MutationRecord>();
            if (changes != null)
            {
                foreach (var change in changes)
                {
                    if (change.Renderer != null && change.BeforeMaterial != change.AgentWrittenMaterial)
                    {
                        records.Add(new MaterialSlotRecord(
                            change.Renderer,
                            change.SlotIndex,
                            change.BeforeMaterial,
                            change.AgentWrittenMaterial));
                    }
                }
            }
            return records.Count == 0 ? string.Empty : CommitRecords(toolId, operationName, scene, records);
        }

        public static string RecordSkinnedMeshBones(
            string toolId, string operationName, Scene scene, SkinnedMeshRenderer renderer,
            Transform[] before, Transform[] written)
        {
            var records = new List<MutationRecord>();
            for (var i = 0; i < before.Length; i++)
                if (before[i] != written[i])
                    records.Add(new SkinnedMeshBoneRecord(renderer, i, before[i], written[i]));
            return CommitRecords(toolId, operationName, scene, records);
        }

        public static string RecordComponentSerializedDiff(
            string toolId,
            string operationName,
            Scene scene,
            Component target,
            SerializedStateSnapshot beforeSnapshot)
        {
            if (target == null || beforeSnapshot == null)
            {
                return string.Empty;
            }
            var afterSnapshot = CaptureSerializedComponent(target);
            var diffRecord = ComponentSerializedDiffRecord.Build(target, beforeSnapshot, afterSnapshot);
            if (diffRecord == null || !diffRecord.HasChanges)
            {
                return string.Empty;
            }
            return CommitSingleRecord(toolId, operationName, scene, diffRecord);
        }

        public static string RecordUnpackedPrefab(
            string toolId,
            string operationName,
            Scene scene,
            StructuralSnapshotHandle snapshot,
            GameObject unpackedTarget,
            Transform beforeParent,
            int beforeSiblingIndex,
            string beforeName,
            bool beforeActiveSelf,
            Vector3 beforeLocalPos,
            Quaternion beforeLocalRot,
            Vector3 beforeLocalScale)
        {
            if (snapshot == null || !snapshot.IsLive || unpackedTarget == null)
            {
                throw new InvalidOperationException("UnpackedPrefab snapshot or target is missing.");
            }
            snapshot.Committed = true;
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new UnpackedPrefabRecord(
                    snapshot,
                    unpackedTarget,
                    beforeParent,
                    beforeSiblingIndex,
                    beforeName,
                    beforeActiveSelf,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale));
        }

        public static string RecordHierarchySubtreeSnapshot(
            string toolId,
            string operationName,
            Scene scene,
            StructuralSnapshotHandle snapshot,
            GameObject target,
            Transform beforeParent,
            int beforeSiblingIndex,
            string beforeName,
            bool beforeActiveSelf,
            Vector3 beforeLocalPos,
            Quaternion beforeLocalRot,
            Vector3 beforeLocalScale)
        {
            if (snapshot == null || !snapshot.IsLive || target == null)
            {
                throw new InvalidOperationException("HierarchySubtree snapshot or target is missing.");
            }
            var id = CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new HierarchySubtreeSnapshotRecord(
                    snapshot,
                    target,
                    beforeParent,
                    beforeSiblingIndex,
                    beforeName,
                    beforeActiveSelf,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale));
            snapshot.Committed = true;
            return id;
        }

        private static string CommitSingleRecord(string toolId, string operationName, Scene scene, MutationRecord record)
        {
            return CommitRecords(toolId, operationName, scene, new[] { record });
        }

        private static string CommitRecords(string toolId, string operationName, Scene scene, IEnumerable<MutationRecord> records)
        {
            var id = "smj_" + Guid.NewGuid().ToString("N");
            var scenePath = scene.IsValid() ? (scene.path ?? string.Empty).Replace("\\", "/") : string.Empty;
            var sceneGuid = !string.IsNullOrEmpty(scenePath)
                ? AssetDatabase.AssetPathToGUID(scenePath)
                : (scene.IsValid() ? "untitled:" + scene.handle.ToString(CultureInfo.InvariantCulture) : string.Empty);

            var entry = new JournalEntry
            {
                JournalEntryId = id,
                SessionToken = EffectiveSessionToken,
                ToolId = toolId ?? string.Empty,
                OperationName = string.IsNullOrWhiteSpace(operationName) ? "Scene Change" : operationName.Trim(),
                ScenePath = scenePath,
                SceneGuid = sceneGuid ?? string.Empty,
                SceneHandle = scene.IsValid() ? scene.handle : 0,
                CreatedAtUtc = DateTime.UtcNow
            };
            entry.Records.AddRange(records);

            lock (JournalGate)
            {
                EnsureLoadedFromSessionStateLocked();
                while (Entries.Count >= MaxEntries)
                {
                    var oldest = Entries[0];
                    oldest.DisposeSnapshots();
                    EntryById.Remove(oldest.JournalEntryId);
                    Entries.RemoveAt(0);
                }
                Entries.Add(entry);
                EntryById[id] = entry;
                SaveToSessionStateLocked();
            }
            return id;
        }

        // ------------------------------------------------------------------
        // Rollback Execution (Atomic Pre-Flight + Selective Writeback)
        // ------------------------------------------------------------------

        public static VRCForgeToolResult Rollback(
            IReadOnlyList<string> journalEntryIds,
            string expectedSessionToken = "",
            string checkpointId = "")
        {
            if (journalEntryIds == null || journalEntryIds.Count == 0)
            {
                return RollbackNotExecuted(
                    "scene_snapshot_lost",
                    "快照已丢失",
                    "not_executed / 快照已丢失：未提供任何内存场景回滚记录 ID，未执行回滚。",
                    checkpointId,
                    Array.Empty<string>(),
                    expectedSessionToken);
            }

            if (!string.IsNullOrWhiteSpace(expectedSessionToken)
                && !string.Equals(expectedSessionToken.Trim(), EffectiveSessionToken, StringComparison.Ordinal))
            {
                return RollbackNotExecuted(
                    "scene_snapshot_lost",
                    "快照已丢失",
                    "not_executed / 快照已丢失：Unity 会话令牌已失效（Unity 已重启），内存快照已丢失，未执行回滚。",
                    checkpointId,
                    journalEntryIds,
                    expectedSessionToken);
            }

            List<JournalEntry> orderedEntries;
            lock (JournalGate)
            {
                EnsureLoadedFromSessionStateLocked();
                orderedEntries = new List<JournalEntry>(journalEntryIds.Count);
                foreach (var rawId in journalEntryIds)
                {
                    var id = (rawId ?? string.Empty).Trim();
                    if (string.IsNullOrEmpty(id) || !EntryById.TryGetValue(id, out var entry))
                    {
                        return RollbackNotExecuted(
                            "scene_snapshot_lost",
                            "快照已丢失",
                            "not_executed / 快照已丢失：找不到对应的内存场景回滚快照（Unity 可能已重启或超出 32 条上限被清理），未执行回滚。",
                            checkpointId,
                            journalEntryIds,
                            expectedSessionToken);
                    }
                    if (entry.Consumed)
                    {
                        return RollbackNotExecuted(
                            "scene_rollback_already_consumed",
                            "该一次性场景回滚点已被使用",
                            "not_executed：该一次性场景回滚点已被使用，未执行回滚。",
                            checkpointId,
                            journalEntryIds,
                            expectedSessionToken,
                            snapshotLost: false);
                    }
                    if (entry.SnapshotDisposedBySceneClose)
                    {
                        return RollbackNotExecuted(
                            "scene_snapshot_lost",
                            "快照已丢失",
                            "not_executed / 快照已丢失：目标场景在回滚前已关闭，内存快照已释放，未执行回滚。",
                            checkpointId,
                            journalEntryIds,
                            expectedSessionToken);
                    }
                    foreach (var record in entry.Records)
                    {
                        if (!record.HasRequiredLiveSnapshots(out var lostReason))
                        {
                            return RollbackNotExecuted(
                                "scene_snapshot_lost",
                                "快照已丢失",
                                $"not_executed / 快照已丢失：{lostReason}，未执行回滚。",
                                checkpointId,
                                journalEntryIds,
                                expectedSessionToken);
                        }
                    }
                    if (!orderedEntries.Contains(entry))
                    {
                        orderedEntries.Add(entry);
                    }
                }
            }

            var targetScenes = new HashSet<Scene>();
            foreach (var entry in orderedEntries)
            {
                var liveScene = FindScene(entry.SceneHandle, entry.ScenePath);
                if (!liveScene.IsValid() || !liveScene.isLoaded)
                {
                    return RollbackNotExecuted(
                        "scene_snapshot_lost",
                        "快照已丢失",
                        "not_executed / 快照已丢失：目标场景未加载，无法执行内存回滚。",
                        checkpointId,
                        journalEntryIds,
                        expectedSessionToken);
                }
                targetScenes.Add(liveScene);
            }

            // Apply mutations in reverse chronological order so chained operations (e.g.
            // InstantiatePrefab -> UnpackPrefab) roll back cleanly from newest to oldest.
            var context = new RollbackExecutionContext(targetScenes.First());
            var undoGroupName = "VRCForge: Rollback Scene Edits";
            Undo.IncrementCurrentGroup();
            var undoGroup = Undo.GetCurrentGroup();
            Undo.SetCurrentGroupName(undoGroupName);

            try
            {
                for (var entryIndex = orderedEntries.Count - 1; entryIndex >= 0; entryIndex--)
                {
                    var entry = orderedEntries[entryIndex];
                    for (var recIndex = entry.Records.Count - 1; recIndex >= 0; recIndex--)
                    {
                        entry.Records[recIndex].ApplyRollback(context);
                    }
                }
            }
            catch (Exception ex)
            {
                Undo.CollapseUndoOperations(undoGroup);
                Undo.FlushUndoRecordObjects();
                var affectedFiles = targetScenes
                    .Select(s => (s.path ?? string.Empty).Replace("\\", "/"))
                    .Where(p => !string.IsNullOrEmpty(p))
                    .Distinct(StringComparer.Ordinal)
                    .ToArray();
                return RollbackPartialFailure(
                    ex,
                    checkpointId,
                    journalEntryIds,
                    expectedSessionToken,
                    affectedFiles,
                    context);
            }

            foreach (var touched in context.TouchedScenes)
            {
                if (touched.IsValid() && touched.isLoaded)
                {
                    EditorSceneManager.MarkSceneDirty(touched);
                }
            }
            Undo.CollapseUndoOperations(undoGroup);
            Undo.FlushUndoRecordObjects();

            lock (JournalGate)
            {
                foreach (var entry in orderedEntries)
                {
                    entry.Consumed = true;
                    entry.DisposeSnapshots();
                }
                SaveToSessionStateLocked();
            }

            var revertedArray = context.RevertedItems.ToArray();
            var skippedArray = context.SkippedUserEdits.ToArray();
            var status = skippedArray.Length > 0 ? "rolled_back_with_skips" : "rolled_back";
            var summary = skippedArray.Length > 0
                ? $"已精准回滚 {revertedArray.Length} 项场景改动，并保留了 {skippedArray.Length} 项用户后续改动（{SceneObjectCopyCore.SceneNotSavedNotice}）。"
                : $"已精准回滚 {revertedArray.Length} 项场景改动（{SceneObjectCopyCore.SceneNotSavedNotice}）。";

            var payload = new
            {
                ok = true,
                phase = "rollback_scene",
                status,
                checkpointId = checkpointId ?? string.Empty,
                journalEntryIds = orderedEntries.Select(e => e.JournalEntryId).ToArray(),
                sessionToken = EffectiveSessionToken,
                coreInstanceId = EffectiveSessionToken,
                revertedItems = revertedArray,
                revertedCount = revertedArray.Length,
                skippedUserEdits = skippedArray,
                skippedCount = skippedArray.Length,
                partialRestore = false,
                snapshotLost = false,
                mutationStarted = revertedArray.Length > 0,
                sceneSaved = false,
                saved = false,
                persistenceState = "in_memory",
                sceneSaveNotice = SceneObjectCopyCore.SceneNotSavedNotice,
                note = SceneObjectCopyCore.SceneNotSavedNotice,
                undoGroupName
            };
            if (context.UnverifiedComponentOrder)
            {
                var partial = JObject.FromObject(payload);
                partial["status"] = "partial";
                partial["partialRestore"] = true;
                partial["what"] = "组件及字段已恢复。";
                partial["why"] = "旧删除日志未记录原组件位置，顺序无法验证。";
                partial["next"] = new JObject { ["action"] = "follow_instruction",
                    ["instruction"] = "请读回当前组件顺序，参照原场景记录核对位置。" };
                return VRCForgeToolResult.Completed("组件及字段已恢复，顺序无法验证。", partial);
            }
            return VRCForgeToolResult.Completed(summary, payload);
        }

        private static VRCForgeToolResult RollbackNotExecuted(
            string errorCode,
            string reason,
            string message,
            string checkpointId,
            IReadOnlyList<string> journalEntryIds,
            string expectedSessionToken,
            bool snapshotLost = true)
        {
            var nextInstruction = string.Equals(errorCode, "scene_rollback_already_consumed", StringComparison.Ordinal)
                ? "请先读回当前场景状态，如仍需还原请手动调整或重新创建检查点。"
                : "请先读回当前场景状态确认对象与属性，再决定是否重新调整。";
            return VRCForgeToolResult.FailedWithCode(
                errorCode,
                message,
                new
                {
                    ok = false,
                    phase = "rollback_scene",
                    status = "not_executed",
                    reason,
                    errorCode,
                    code = errorCode,
                    error = message,
                    message,
                    what = "场景内存回滚未执行。",
                    why = message,
                    next = new { action = "follow_instruction", instruction = nextInstruction },
                    snapshotLost,
                    partialRestore = false,
                    mutationStarted = false,
                    sceneSaved = false,
                    saved = false,
                    checkpointId = checkpointId ?? string.Empty,
                    journalEntryIds = journalEntryIds?.ToArray() ?? Array.Empty<string>(),
                    expectedSessionToken = expectedSessionToken ?? string.Empty,
                    actualSessionToken = EffectiveSessionToken,
                    expectedCoreInstanceId = expectedSessionToken ?? string.Empty,
                    actualCoreInstanceId = EffectiveSessionToken
                });
        }

        private static VRCForgeToolResult RollbackPartialFailure(
            Exception exception,
            string checkpointId,
            IReadOnlyList<string> journalEntryIds,
            string expectedSessionToken,
            string[] affectedFiles,
            RollbackExecutionContext context)
        {
            var reason = "回滚中途异常，场景状态不确定";
            var message = $"rollback_failed / {reason}：{exception.Message}";
            return VRCForgeToolResult.FailedWithCode(
                "scene_rollback_partial_failure",
                message,
                new
                {
                    ok = false,
                    phase = "rollback_scene",
                    status = "rollback_failed",
                    reason,
                    errorCode = "scene_rollback_partial_failure",
                    code = "scene_rollback_partial_failure",
                    error = message,
                    message,
                    what = "场景内存回滚执行中途失败，场景状态不确定。",
                    why = message,
                    next = new { action = "follow_instruction", instruction = "请先检查受影响的场景和 Undo 记录并读回对象状态，再决定如何恢复。" },
                    affectedFiles = affectedFiles ?? Array.Empty<string>(),
                    revertedItems = context.RevertedItems.ToArray(),
                    revertedCount = context.RevertedItems.Count,
                    snapshotLost = false,
                    partialRestore = true,
                    mutationStarted = true,
                    sceneSaved = false,
                    saved = false,
                    checkpointId = checkpointId ?? string.Empty,
                    journalEntryIds = journalEntryIds?.ToArray() ?? Array.Empty<string>(),
                    expectedSessionToken = expectedSessionToken ?? string.Empty,
                    actualSessionToken = EffectiveSessionToken,
                    expectedCoreInstanceId = expectedSessionToken ?? string.Empty,
                    actualCoreInstanceId = EffectiveSessionToken
                });
        }

        private static Scene FindScene(int handle, string scenePath)
        {
            for (var i = 0; i < SceneManager.sceneCount; i++)
            {
                var candidate = SceneManager.GetSceneAt(i);
                if (candidate.IsValid() && candidate.isLoaded)
                {
                    if (handle != 0 && candidate.handle == handle)
                    {
                        return candidate;
                    }
                    if (!string.IsNullOrEmpty(scenePath)
                        && string.Equals((candidate.path ?? string.Empty).Replace("\\", "/"), scenePath, StringComparison.Ordinal))
                    {
                        return candidate;
                    }
                }
            }
            return default;
        }

        private static void SetHideFlagsRecursive(GameObject root, HideFlags flags)
        {
            if (root == null)
            {
                return;
            }
            foreach (var t in root.GetComponentsInChildren<Transform>(true))
            {
                if (t == null)
                {
                    continue;
                }
                t.gameObject.hideFlags = flags;
                foreach (var comp in t.GetComponents<Component>())
                {
                    if (comp != null)
                    {
                        comp.hideFlags = flags;
                    }
                }
            }
        }

        private static GameObject FindChildWithSameNameAtRoot(Scene scene, string name)
        {
            if (!scene.IsValid() || !scene.isLoaded)
            {
                return null;
            }
            foreach (var root in scene.GetRootGameObjects())
            {
                if (root != null && string.Equals(root.name, name, StringComparison.Ordinal))
                {
                    return root;
                }
            }
            return null;
        }

        private static GameObject FindDirectChild(Transform parent, string name)
        {
            for (var i = 0; i < parent.childCount; i++)
            {
                var child = parent.GetChild(i);
                if (child != null && string.Equals(child.name, name, StringComparison.Ordinal))
                {
                    return child.gameObject;
                }
            }
            return null;
        }

        private static bool VectorsApproxEqual(Vector3 a, Vector3 b)
        {
            return Mathf.Abs(a.x - b.x) <= 1e-4f
                && Mathf.Abs(a.y - b.y) <= 1e-4f
                && Mathf.Abs(a.z - b.z) <= 1e-4f;
        }

        private static bool QuaternionsApproxEqual(Quaternion a, Quaternion b)
        {
            return (Mathf.Abs(a.x - b.x) <= 1e-4f
                    && Mathf.Abs(a.y - b.y) <= 1e-4f
                    && Mathf.Abs(a.z - b.z) <= 1e-4f
                    && Mathf.Abs(a.w - b.w) <= 1e-4f)
                || (Mathf.Abs(a.x + b.x) <= 1e-4f
                    && Mathf.Abs(a.y + b.y) <= 1e-4f
                    && Mathf.Abs(a.z + b.z) <= 1e-4f
                    && Mathf.Abs(a.w + b.w) <= 1e-4f);
        }

        private static JArray WriteVec2(Vector2 v) => new JArray(v.x, v.y);
        private static JArray WriteVec3(Vector3 v) => new JArray(v.x, v.y, v.z);
        private static JArray WriteVec4(Vector4 v) => new JArray(v.x, v.y, v.z, v.w);
        private static JArray WriteQuat(Quaternion q) => new JArray(q.x, q.y, q.z, q.w);
        private static JArray WriteColor(Color c) => new JArray(c.r, c.g, c.b, c.a);
        private static JArray WriteRect(Rect r) => new JArray(r.x, r.y, r.width, r.height);
        private static JArray WriteBounds(Bounds b) => new JArray(b.center.x, b.center.y, b.center.z, b.size.x, b.size.y, b.size.z);
        private static JArray WriteVec2Int(Vector2Int v) => new JArray(v.x, v.y);
        private static JArray WriteVec3Int(Vector3Int v) => new JArray(v.x, v.y, v.z);
        private static JArray WriteRectInt(RectInt r) => new JArray(r.x, r.y, r.width, r.height);
        private static JArray WriteBoundsInt(BoundsInt b) => new JArray(b.position.x, b.position.y, b.position.z, b.size.x, b.size.y, b.size.z);

        private static Vector2 ReadVec2(JToken t) => t is JArray a && a.Count >= 2 ? new Vector2((float)a[0], (float)a[1]) : Vector2.zero;
        private static Vector3 ReadVec3(JToken t) => t is JArray a && a.Count >= 3 ? new Vector3((float)a[0], (float)a[1], (float)a[2]) : Vector3.zero;
        private static Vector4 ReadVec4(JToken t) => t is JArray a && a.Count >= 4 ? new Vector4((float)a[0], (float)a[1], (float)a[2], (float)a[3]) : Vector4.zero;
        private static Quaternion ReadQuat(JToken t) => t is JArray a && a.Count >= 4 ? new Quaternion((float)a[0], (float)a[1], (float)a[2], (float)a[3]) : Quaternion.identity;
        private static Color ReadColor(JToken t) => t is JArray a && a.Count >= 4 ? new Color((float)a[0], (float)a[1], (float)a[2], (float)a[3]) : Color.clear;
        private static Rect ReadRect(JToken t) => t is JArray a && a.Count >= 4 ? new Rect((float)a[0], (float)a[1], (float)a[2], (float)a[3]) : default;
        private static Bounds ReadBounds(JToken t) => t is JArray a && a.Count >= 6 ? new Bounds(new Vector3((float)a[0], (float)a[1], (float)a[2]), new Vector3((float)a[3], (float)a[4], (float)a[5])) : default;
        private static Vector2Int ReadVec2Int(JToken t) => t is JArray a && a.Count >= 2 ? new Vector2Int((int)a[0], (int)a[1]) : Vector2Int.zero;
        private static Vector3Int ReadVec3Int(JToken t) => t is JArray a && a.Count >= 3 ? new Vector3Int((int)a[0], (int)a[1], (int)a[2]) : Vector3Int.zero;
        private static RectInt ReadRectInt(JToken t) => t is JArray a && a.Count >= 4 ? new RectInt((int)a[0], (int)a[1], (int)a[2], (int)a[3]) : default;
        private static BoundsInt ReadBoundsInt(JToken t) => t is JArray a && a.Count >= 6 ? new BoundsInt(new Vector3Int((int)a[0], (int)a[1], (int)a[2]), new Vector3Int((int)a[3], (int)a[4], (int)a[5])) : default;

        private static JObject EncodeTypedValue(object value)
        {
            if (value == null) return new JObject { ["kind"] = "null" };
            if (value is bool b) return new JObject { ["kind"] = "bool", ["v"] = b };
            if (value is int i) return new JObject { ["kind"] = "int", ["v"] = i };
            if (value is long l) return new JObject { ["kind"] = "long", ["v"] = l };
            if (value is float f) return new JObject { ["kind"] = "float", ["v"] = f };
            if (value is double d) return new JObject { ["kind"] = "double", ["v"] = d };
            if (value is string s) return new JObject { ["kind"] = "string", ["v"] = s };
            if (value is Vector2 v2) return new JObject { ["kind"] = "vec2", ["v"] = WriteVec2(v2) };
            if (value is Vector3 v3) return new JObject { ["kind"] = "vec3", ["v"] = WriteVec3(v3) };
            if (value is Vector4 v4) return new JObject { ["kind"] = "vec4", ["v"] = WriteVec4(v4) };
            if (value is Quaternion q) return new JObject { ["kind"] = "quat", ["v"] = WriteQuat(q) };
            if (value is Color c) return new JObject { ["kind"] = "color", ["v"] = WriteColor(c) };
            if (value is Color32 c32) return new JObject { ["kind"] = "color32", ["v"] = WriteColor(c32) };
            if (value is Rect r) return new JObject { ["kind"] = "rect", ["v"] = WriteRect(r) };
            if (value is Bounds bo) return new JObject { ["kind"] = "bounds", ["v"] = WriteBounds(bo) };
            if (value is Vector2Int v2i) return new JObject { ["kind"] = "vec2i", ["v"] = WriteVec2Int(v2i) };
            if (value is Vector3Int v3i) return new JObject { ["kind"] = "vec3i", ["v"] = WriteVec3Int(v3i) };
            if (value is RectInt ri) return new JObject { ["kind"] = "recti", ["v"] = WriteRectInt(ri) };
            if (value is BoundsInt bi) return new JObject { ["kind"] = "boundsi", ["v"] = WriteBoundsInt(bi) };
            if (value is LayerMask lm) return new JObject { ["kind"] = "layermask", ["v"] = lm.value };
            if (value is UnityEngine.Object uo)
            {
                return new JObject { ["kind"] = "uobj", ["ref"] = ObjectRef.From(uo).ToJson() };
            }
            if (value.GetType().IsEnum)
            {
                return new JObject
                {
                    ["kind"] = "enum",
                    ["type"] = value.GetType().AssemblyQualifiedName,
                    ["v"] = Convert.ToInt64(value, CultureInfo.InvariantCulture)
                };
            }
            return new JObject
            {
                ["kind"] = "json",
                ["type"] = value.GetType().AssemblyQualifiedName,
                ["v"] = JToken.FromObject(value)
            };
        }

        private static object DecodeTypedValue(JObject obj)
        {
            if (obj == null) return null;
            switch (obj["kind"]?.Value<string>())
            {
                case "null": return null;
                case "bool": return obj["v"]?.Value<bool>() ?? false;
                case "int": return obj["v"]?.Value<int>() ?? 0;
                case "long": return obj["v"]?.Value<long>() ?? 0L;
                case "float": return obj["v"]?.Value<float>() ?? 0f;
                case "double": return obj["v"]?.Value<double>() ?? 0d;
                case "string": return obj["v"]?.Value<string>();
                case "vec2": return ReadVec2(obj["v"]);
                case "vec3": return ReadVec3(obj["v"]);
                case "vec4": return ReadVec4(obj["v"]);
                case "quat": return ReadQuat(obj["v"]);
                case "color": return ReadColor(obj["v"]);
                case "color32": return (Color32)ReadColor(obj["v"]);
                case "rect": return ReadRect(obj["v"]);
                case "bounds": return ReadBounds(obj["v"]);
                case "vec2i": return ReadVec2Int(obj["v"]);
                case "vec3i": return ReadVec3Int(obj["v"]);
                case "recti": return ReadRectInt(obj["v"]);
                case "boundsi": return ReadBoundsInt(obj["v"]);
                case "layermask": return (LayerMask)(obj["v"]?.Value<int>() ?? 0);
                case "uobj": return ObjectRef.FromJson(obj["ref"] as JObject).Resolve<UnityEngine.Object>();
                case "enum":
                    var enumType = Type.GetType(obj["type"]?.Value<string>() ?? string.Empty);
                    var rawEnumVal = obj["v"]?.Value<long>() ?? 0L;
                    return enumType != null ? Enum.ToObject(enumType, rawEnumVal) : (object)(int)rawEnumVal;
                case "json":
                    var jsonType = Type.GetType(obj["type"]?.Value<string>() ?? string.Empty);
                    var tok = obj["v"];
                    if (tok == null || jsonType == null) return null;
                    return tok.ToObject(jsonType);
                default: return null;
            }
        }

        // ------------------------------------------------------------------
        // Supporting Data Structures & Subtree Baseline
        // ------------------------------------------------------------------

        public struct GameObjectActiveChange
        {
            public GameObject Target;
            public bool BeforeActive;
            public bool AgentWrittenActive;
        }

        public struct BlendshapeWeightChange
        {
            public SkinnedMeshRenderer Renderer;
            public int BlendshapeIndex;
            public string BlendshapeName;
            public float BeforeWeight;
            public float AgentWrittenWeight;
        }

        public struct MaterialSlotChange
        {
            public Renderer Renderer;
            public int SlotIndex;
            public Material BeforeMaterial;
            public Material AgentWrittenMaterial;
        }

        private sealed class JournalEntry
        {
            public string JournalEntryId = string.Empty;
            public string SessionToken = string.Empty;
            public string ToolId = string.Empty;
            public string OperationName = string.Empty;
            public string ScenePath = string.Empty;
            public string SceneGuid = string.Empty;
            public int SceneHandle;
            public DateTime CreatedAtUtc;
            public bool Consumed;
            public bool SnapshotDisposedBySceneClose;
            public readonly List<MutationRecord> Records = new List<MutationRecord>();

            public void DisposeSnapshots()
            {
                foreach (var record in Records)
                {
                    record.DisposeSnapshots();
                }
            }

            public JObject ToJson()
            {
                var recs = new JArray();
                foreach (var r in Records)
                {
                    recs.Add(r.ToJson());
                }
                return new JObject
                {
                    ["id"] = JournalEntryId ?? string.Empty,
                    ["sessionToken"] = SessionToken ?? string.Empty,
                    ["toolId"] = ToolId ?? string.Empty,
                    ["operationName"] = OperationName ?? string.Empty,
                    ["scenePath"] = ScenePath ?? string.Empty,
                    ["sceneGuid"] = SceneGuid ?? string.Empty,
                    ["sceneHandle"] = SceneHandle,
                    ["createdAtTicks"] = CreatedAtUtc.Ticks,
                    ["consumed"] = Consumed,
                    ["snapshotDisposedBySceneClose"] = SnapshotDisposedBySceneClose,
                    ["records"] = recs
                };
            }

            public static JournalEntry FromJson(JObject obj)
            {
                if (obj == null) return null;
                var entry = new JournalEntry
                {
                    JournalEntryId = obj["id"]?.Value<string>() ?? string.Empty,
                    SessionToken = obj["sessionToken"]?.Value<string>() ?? string.Empty,
                    ToolId = obj["toolId"]?.Value<string>() ?? string.Empty,
                    OperationName = obj["operationName"]?.Value<string>() ?? string.Empty,
                    ScenePath = obj["scenePath"]?.Value<string>() ?? string.Empty,
                    SceneGuid = obj["sceneGuid"]?.Value<string>() ?? string.Empty,
                    SceneHandle = obj["sceneHandle"]?.Value<int>() ?? 0,
                    CreatedAtUtc = new DateTime(obj["createdAtTicks"]?.Value<long>() ?? DateTime.UtcNow.Ticks, DateTimeKind.Utc),
                    Consumed = obj["consumed"]?.Value<bool>() ?? false,
                    SnapshotDisposedBySceneClose = obj["snapshotDisposedBySceneClose"]?.Value<bool>() ?? false
                };
                if (obj["records"] is JArray arr)
                {
                    foreach (var rObj in arr.OfType<JObject>())
                    {
                        var rec = MutationRecord.FromJson(rObj);
                        if (rec != null)
                        {
                            entry.Records.Add(rec);
                        }
                    }
                }
                return entry;
            }
        }

        private sealed class RollbackExecutionContext
        {
            public bool UnverifiedComponentOrder;
            public readonly Scene DefaultScene;
            public readonly List<JObject> RevertedItems = new List<JObject>();
            public readonly List<JObject> SkippedUserEdits = new List<JObject>();
            public readonly HashSet<Scene> TouchedScenes = new HashSet<Scene>();
            public readonly HashSet<string> UserProtectedPaths = new HashSet<string>(StringComparer.Ordinal);
            public readonly HashSet<string> BatchRestoredPaths = new HashSet<string>(StringComparer.Ordinal);
            public readonly Dictionary<string, GameObject> BatchRestoredTargets =
                new Dictionary<string, GameObject>(StringComparer.Ordinal);

            public RollbackExecutionContext(Scene defaultScene)
            {
                DefaultScene = defaultScene;
            }

            public void AddReverted(string kind, string target, string detail)
            {
                RevertedItems.Add(new JObject
                {
                    ["kind"] = kind,
                    ["target"] = target ?? string.Empty,
                    ["detail"] = detail ?? string.Empty
                });
            }

            public void AddSkipped(string kind, string target, string reason, JObject details = null)
            {
                var entry = new JObject
                {
                    ["kind"] = kind,
                    ["target"] = target ?? string.Empty,
                    ["reason"] = reason
                };
                if (details != null)
                {
                    foreach (var prop in details.Properties())
                    {
                        entry[prop.Name] = prop.Value.DeepClone();
                    }
                }
                SkippedUserEdits.Add(entry);
            }
        }

        private sealed class SubtreeBaseline
        {
            private readonly string RootRelativePath;
            private readonly Dictionary<int, TransformNodeBaseline> Transforms = new Dictionary<int, TransformNodeBaseline>();
            private readonly Dictionary<int, ComponentBaseline> Components = new Dictionary<int, ComponentBaseline>();

            private sealed class TransformNodeBaseline
            {
                public string Name;
                public bool ActiveSelf;
                public int ParentId;
                public int SiblingIndex;
                public Vector3 LocalPosition;
                public Quaternion LocalRotation;
                public Vector3 LocalScale;
            }

            private sealed class ComponentBaseline
            {
                public string TypeName;
                public string Json;
            }

            private SubtreeBaseline(string rootRelativePath)
            {
                RootRelativePath = rootRelativePath ?? string.Empty;
            }

            private SubtreeBaseline(GameObject root)
            {
                RootRelativePath = ComponentCrudCore.GetHierarchyPath(root.transform);
                foreach (var t in root.GetComponentsInChildren<Transform>(true))
                {
                    if (t == null)
                    {
                        continue;
                    }
                    Transforms[t.GetInstanceID()] = new TransformNodeBaseline
                    {
                        Name = t.name,
                        ActiveSelf = t.gameObject.activeSelf,
                        ParentId = t.parent != null ? t.parent.GetInstanceID() : 0,
                        SiblingIndex = t.GetSiblingIndex(),
                        LocalPosition = t.localPosition,
                        LocalRotation = t.localRotation,
                        LocalScale = t.localScale
                    };
                    foreach (var comp in t.GetComponents<Component>())
                    {
                        if (comp == null || comp is Transform)
                        {
                            continue;
                        }
                        Components[comp.GetInstanceID()] = new ComponentBaseline
                        {
                            TypeName = comp.GetType().FullName ?? comp.GetType().Name,
                            Json = EditorJsonUtility.ToJson(comp)
                        };
                    }
                }
            }

            public static SubtreeBaseline Capture(GameObject root)
            {
                return new SubtreeBaseline(root);
            }

            public List<string> FindUserModifications(GameObject root)
            {
                var findings = new List<string>();
                if (root == null)
                {
                    findings.Add("root_missing");
                    return findings;
                }

                var seenTransforms = new HashSet<int>();
                var seenComponents = new HashSet<int>();

                foreach (var t in root.GetComponentsInChildren<Transform>(true))
                {
                    if (t == null)
                    {
                        continue;
                    }
                    var tid = t.GetInstanceID();
                    var currentPath = ComponentCrudCore.GetHierarchyPath(t);
                    if (!Transforms.TryGetValue(tid, out var expectedTransform))
                    {
                        findings.Add("addedChild:" + currentPath);
                        continue;
                    }
                    seenTransforms.Add(tid);
                    if (!string.Equals(t.name, expectedTransform.Name, StringComparison.Ordinal))
                    {
                        findings.Add($"renamed:{currentPath}(was '{expectedTransform.Name}')");
                    }
                    if (t.gameObject.activeSelf != expectedTransform.ActiveSelf)
                    {
                        findings.Add($"activeChanged:{currentPath}");
                    }
                    var currentParentId = t.parent != null ? t.parent.GetInstanceID() : 0;
                    if (currentParentId != expectedTransform.ParentId)
                    {
                        findings.Add($"reparented:{currentPath}");
                    }
                    if (!VectorsApproxEqual(t.localPosition, expectedTransform.LocalPosition)
                        || !QuaternionsApproxEqual(t.localRotation, expectedTransform.LocalRotation)
                        || !VectorsApproxEqual(t.localScale, expectedTransform.LocalScale))
                    {
                        findings.Add($"transformEdited:{currentPath}");
                    }

                    foreach (var comp in t.GetComponents<Component>())
                    {
                        if (comp == null || comp is Transform)
                        {
                            continue;
                        }
                        var cid = comp.GetInstanceID();
                        if (!Components.TryGetValue(cid, out var expectedComp))
                        {
                            findings.Add($"addedComponent:{comp.GetType().Name}@{currentPath}");
                            continue;
                        }
                        seenComponents.Add(cid);
                        var currentJson = EditorJsonUtility.ToJson(comp);
                        if (!string.Equals(currentJson, expectedComp.Json, StringComparison.Ordinal))
                        {
                            findings.Add($"modifiedComponent:{comp.GetType().Name}@{currentPath}");
                        }
                    }
                }

                if (seenTransforms.Count != Transforms.Count)
                {
                    findings.Add($"removedOriginalChildren:{Transforms.Count - seenTransforms.Count}");
                }
                if (seenComponents.Count != Components.Count)
                {
                    findings.Add($"removedOriginalComponents:{Components.Count - seenComponents.Count}");
                }

                return findings;
            }

            public JObject ToJson()
            {
                var tArr = new JArray();
                foreach (var pair in Transforms)
                {
                    tArr.Add(new JObject
                    {
                        ["id"] = pair.Key,
                        ["name"] = pair.Value.Name ?? string.Empty,
                        ["active"] = pair.Value.ActiveSelf,
                        ["parentId"] = pair.Value.ParentId,
                        ["sibling"] = pair.Value.SiblingIndex,
                        ["pos"] = WriteVec3(pair.Value.LocalPosition),
                        ["rot"] = WriteQuat(pair.Value.LocalRotation),
                        ["scale"] = WriteVec3(pair.Value.LocalScale)
                    });
                }
                var cArr = new JArray();
                foreach (var pair in Components)
                {
                    cArr.Add(new JObject
                    {
                        ["id"] = pair.Key,
                        ["type"] = pair.Value.TypeName ?? string.Empty,
                        ["json"] = pair.Value.Json ?? string.Empty
                    });
                }
                return new JObject
                {
                    ["root"] = RootRelativePath ?? string.Empty,
                    ["transforms"] = tArr,
                    ["components"] = cArr
                };
            }

            public static SubtreeBaseline FromJson(JObject obj)
            {
                if (obj == null) return null;
                var b = new SubtreeBaseline(obj["root"]?.Value<string>() ?? string.Empty);
                if (obj["transforms"] is JArray tArr)
                {
                    foreach (var item in tArr.OfType<JObject>())
                    {
                        b.Transforms[item["id"]?.Value<int>() ?? 0] = new TransformNodeBaseline
                        {
                            Name = item["name"]?.Value<string>() ?? string.Empty,
                            ActiveSelf = item["active"]?.Value<bool>() ?? true,
                            ParentId = item["parentId"]?.Value<int>() ?? 0,
                            SiblingIndex = item["sibling"]?.Value<int>() ?? 0,
                            LocalPosition = ReadVec3(item["pos"]),
                            LocalRotation = ReadQuat(item["rot"]),
                            LocalScale = ReadVec3(item["scale"])
                        };
                    }
                }
                if (obj["components"] is JArray cArr)
                {
                    foreach (var item in cArr.OfType<JObject>())
                    {
                        b.Components[item["id"]?.Value<int>() ?? 0] = new ComponentBaseline
                        {
                            TypeName = item["type"]?.Value<string>() ?? string.Empty,
                            Json = item["json"]?.Value<string>() ?? string.Empty
                        };
                    }
                }
                return b;
            }
        }

        // ------------------------------------------------------------------
        // SerializedObject Snapshot & Diff Support
        // ------------------------------------------------------------------

        public sealed class SerializedStateSnapshot
        {
            internal readonly Dictionary<string, SerializedLeafValue> Leaves =
                new Dictionary<string, SerializedLeafValue>(StringComparer.Ordinal);
            internal readonly Dictionary<string, SerializedArrayValue> Arrays =
                new Dictionary<string, SerializedArrayValue>(StringComparer.Ordinal);

            internal static SerializedStateSnapshot Capture(Component component)
            {
                var snapshot = new SerializedStateSnapshot();
                if (component == null)
                {
                    return snapshot;
                }
                using (var serialized = new SerializedObject(component))
                {
                    serialized.UpdateIfRequiredOrScript();
                    var prop = serialized.GetIterator();
                    var enterChildren = true;
                    while (prop.Next(enterChildren))
                    {
                        enterChildren = false;
                        if (prop.depth == 0 && SkippedRootSerializedProperties.Contains(prop.name))
                        {
                            continue;
                        }
                        if (prop.isArray && prop.propertyType != SerializedPropertyType.String)
                        {
                            snapshot.Arrays[prop.propertyPath] = SerializedArrayValue.Read(prop);
                            continue;
                        }
                        if (SerializedLeafValue.IsSupportedLeaf(prop.propertyType))
                        {
                            snapshot.Leaves[prop.propertyPath] = SerializedLeafValue.Read(prop);
                            continue;
                        }
                        if (prop.propertyType == SerializedPropertyType.Generic)
                        {
                            enterChildren = true;
                        }
                    }
                }
                return snapshot;
            }

            internal void ApplyFullRestore(Component target)
            {
                if (target == null)
                {
                    return;
                }
                using (var serialized = new SerializedObject(target))
                {
                    serialized.UpdateIfRequiredOrScript();
                    foreach (var pair in Arrays)
                    {
                        var prop = serialized.FindProperty(pair.Key);
                        if (prop != null && prop.isArray && prop.propertyType != SerializedPropertyType.String)
                        {
                            pair.Value.Write(serialized, prop);
                        }
                    }
                    foreach (var pair in Leaves)
                    {
                        var prop = serialized.FindProperty(pair.Key);
                        if (prop != null && SerializedLeafValue.IsSupportedLeaf(prop.propertyType))
                        {
                            pair.Value.Write(prop);
                        }
                    }
                    serialized.ApplyModifiedPropertiesWithoutUndo();
                }
            }

            internal JObject ToJson()
            {
                var leavesObj = new JObject();
                foreach (var pair in Leaves) leavesObj[pair.Key] = pair.Value.ToJson();
                var arraysObj = new JObject();
                foreach (var pair in Arrays) arraysObj[pair.Key] = pair.Value.ToJson();
                return new JObject { ["leaves"] = leavesObj, ["arrays"] = arraysObj };
            }

            internal static SerializedStateSnapshot FromJson(JObject obj)
            {
                if (obj == null) return null;
                var snap = new SerializedStateSnapshot();
                if (obj["leaves"] is JObject leavesObj)
                {
                    foreach (var prop in leavesObj.Properties())
                    {
                        var leaf = SerializedLeafValue.FromJson(prop.Value as JObject);
                        if (leaf != null) snap.Leaves[prop.Name] = leaf;
                    }
                }
                if (obj["arrays"] is JObject arraysObj)
                {
                    foreach (var prop in arraysObj.Properties())
                    {
                        var arr = SerializedArrayValue.FromJson(prop.Value as JObject);
                        if (arr != null) snap.Arrays[prop.Name] = arr;
                    }
                }
                return snap;
            }
        }

        internal sealed class SerializedArrayValue
        {
            public readonly int Size;
            public readonly List<KeyValuePair<string, SerializedLeafValue>> ElementLeaves;

            private SerializedArrayValue(int size, List<KeyValuePair<string, SerializedLeafValue>> elementLeaves)
            {
                Size = size;
                ElementLeaves = elementLeaves;
            }

            public static SerializedArrayValue Read(SerializedProperty arrayProp)
            {
                var size = arrayProp.arraySize;
                var leaves = new List<KeyValuePair<string, SerializedLeafValue>>();
                var iter = arrayProp.Copy();
                var end = arrayProp.GetEndProperty();
                var enterChildren = true;
                while (iter.Next(enterChildren) && !SerializedProperty.EqualContents(iter, end))
                {
                    enterChildren = false;
                    if (iter.propertyType == SerializedPropertyType.ArraySize
                        || SerializedLeafValue.IsSupportedLeaf(iter.propertyType))
                    {
                        leaves.Add(new KeyValuePair<string, SerializedLeafValue>(
                            iter.propertyPath, SerializedLeafValue.Read(iter)));
                    }
                    else if (iter.propertyType == SerializedPropertyType.Generic)
                    {
                        enterChildren = true;
                    }
                }
                return new SerializedArrayValue(size, leaves);
            }

            public static bool AreEqual(SerializedArrayValue a, SerializedArrayValue b)
            {
                if (ReferenceEquals(a, b)) return true;
                if (a == null || b == null) return false;
                if (a.Size != b.Size || a.ElementLeaves.Count != b.ElementLeaves.Count) return false;
                for (var i = 0; i < a.ElementLeaves.Count; i++)
                {
                    if (!string.Equals(a.ElementLeaves[i].Key, b.ElementLeaves[i].Key, StringComparison.Ordinal)) return false;
                    if (!SerializedLeafValue.AreEqual(a.ElementLeaves[i].Value, b.ElementLeaves[i].Value)) return false;
                }
                return true;
            }

            public void Write(SerializedObject serialized, SerializedProperty arrayProp, bool recordUndo = false)
            {
                arrayProp.arraySize = Size;
                if (recordUndo) serialized.ApplyModifiedProperties();
                else serialized.ApplyModifiedPropertiesWithoutUndo();
                serialized.Update();
                foreach (var item in ElementLeaves)
                {
                    var child = serialized.FindProperty(item.Key);
                    if (child == null) continue;
                    if (child.propertyType == SerializedPropertyType.ArraySize)
                    {
                        child.intValue = item.Value.IntValue;
                    }
                    else if (SerializedLeafValue.IsSupportedLeaf(child.propertyType))
                    {
                        item.Value.Write(child);
                    }
                }
            }

            public JObject ToJson()
            {
                var items = new JArray();
                foreach (var pair in ElementLeaves)
                {
                    items.Add(new JObject { ["k"] = pair.Key, ["v"] = pair.Value.ToJson() });
                }
                return new JObject { ["size"] = Size, ["elements"] = items };
            }

            public static SerializedArrayValue FromJson(JObject obj)
            {
                if (obj == null) return null;
                var list = new List<KeyValuePair<string, SerializedLeafValue>>();
                if (obj["elements"] is JArray arr)
                {
                    foreach (var item in arr.OfType<JObject>())
                    {
                        list.Add(new KeyValuePair<string, SerializedLeafValue>(
                            item["k"]?.Value<string>() ?? string.Empty,
                            SerializedLeafValue.FromJson(item["v"] as JObject)));
                    }
                }
                return new SerializedArrayValue(obj["size"]?.Value<int>() ?? 0, list);
            }
        }

        internal sealed class SerializedLeafValue
        {
            public SerializedPropertyType PropertyType;
            public string RawNumericType = string.Empty;
            public bool BoolValue;
            public int IntValue;
            public long LongValue;
            public float FloatValue;
            public double DoubleValue;
            public string StringValue;
            public Color ColorValue;
            public Vector2 Vector2Value;
            public Vector3 Vector3Value;
            public Vector4 Vector4Value;
            public Quaternion QuaternionValue;
            public Rect RectValue;
            public Bounds BoundsValue;
            public Vector2Int Vector2IntValue;
            public Vector3Int Vector3IntValue;
            public RectInt RectIntValue;
            public BoundsInt BoundsIntValue;
            public ObjectRef ObjectRefValue;
            public Keyframe[] CurveKeys;
            public WrapMode CurvePreWrap;
            public WrapMode CurvePostWrap;
            public GradientColorKey[] GradientColors;
            public GradientAlphaKey[] GradientAlphas;
            public GradientMode GradientMode;

            public UnityEngine.Object ObjectValue => ObjectRefValue.Resolve<UnityEngine.Object>();

            public static bool IsSupportedLeaf(SerializedPropertyType type)
            {
                switch (type)
                {
                    case SerializedPropertyType.Integer:
                    case SerializedPropertyType.Boolean:
                    case SerializedPropertyType.Float:
                    case SerializedPropertyType.String:
                    case SerializedPropertyType.Color:
                    case SerializedPropertyType.ObjectReference:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Enum:
                    case SerializedPropertyType.Vector2:
                    case SerializedPropertyType.Vector3:
                    case SerializedPropertyType.Vector4:
                    case SerializedPropertyType.Rect:
                    case SerializedPropertyType.Character:
                    case SerializedPropertyType.AnimationCurve:
                    case SerializedPropertyType.Bounds:
                    case SerializedPropertyType.Gradient:
                    case SerializedPropertyType.Quaternion:
                    case SerializedPropertyType.ExposedReference:
                    case SerializedPropertyType.Vector2Int:
                    case SerializedPropertyType.Vector3Int:
                    case SerializedPropertyType.RectInt:
                    case SerializedPropertyType.BoundsInt:
                    case SerializedPropertyType.ArraySize:
                        return true;
                    default:
                        return false;
                }
            }

            public static SerializedLeafValue Read(SerializedProperty prop)
            {
                var v = new SerializedLeafValue
                {
                    PropertyType = prop.propertyType,
                    RawNumericType = prop.type ?? string.Empty
                };
                switch (prop.propertyType)
                {
                    case SerializedPropertyType.Boolean: v.BoolValue = prop.boolValue; break;
                    case SerializedPropertyType.Integer:
                        if (v.RawNumericType == "long" || v.RawNumericType == "ulong") v.LongValue = prop.longValue;
                        else v.IntValue = prop.intValue;
                        break;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character: v.IntValue = prop.intValue; break;
                    case SerializedPropertyType.Enum: v.IntValue = prop.enumValueIndex; break;
                    case SerializedPropertyType.Float:
                        if (v.RawNumericType == "double") v.DoubleValue = prop.doubleValue;
                        else v.FloatValue = prop.floatValue;
                        break;
                    case SerializedPropertyType.String: v.StringValue = prop.stringValue; break;
                    case SerializedPropertyType.Color: v.ColorValue = prop.colorValue; break;
                    case SerializedPropertyType.Vector2: v.Vector2Value = prop.vector2Value; break;
                    case SerializedPropertyType.Vector3: v.Vector3Value = prop.vector3Value; break;
                    case SerializedPropertyType.Vector4: v.Vector4Value = prop.vector4Value; break;
                    case SerializedPropertyType.Quaternion: v.QuaternionValue = prop.quaternionValue; break;
                    case SerializedPropertyType.Rect: v.RectValue = prop.rectValue; break;
                    case SerializedPropertyType.Bounds: v.BoundsValue = prop.boundsValue; break;
                    case SerializedPropertyType.Vector2Int: v.Vector2IntValue = prop.vector2IntValue; break;
                    case SerializedPropertyType.Vector3Int: v.Vector3IntValue = prop.vector3IntValue; break;
                    case SerializedPropertyType.RectInt: v.RectIntValue = prop.rectIntValue; break;
                    case SerializedPropertyType.BoundsInt: v.BoundsIntValue = prop.boundsIntValue; break;
                    case SerializedPropertyType.ObjectReference: v.ObjectRefValue = ObjectRef.From(prop.objectReferenceValue); break;
                    case SerializedPropertyType.ExposedReference: v.ObjectRefValue = ObjectRef.From(prop.exposedReferenceValue); break;
                    case SerializedPropertyType.AnimationCurve:
                        var curve = prop.animationCurveValue;
                        if (curve != null)
                        {
                            v.CurveKeys = curve.keys;
                            v.CurvePreWrap = curve.preWrapMode;
                            v.CurvePostWrap = curve.postWrapMode;
                        }
                        break;
                    case SerializedPropertyType.Gradient:
                        var grad = prop.gradientValue;
                        if (grad != null)
                        {
                            v.GradientColors = grad.colorKeys;
                            v.GradientAlphas = grad.alphaKeys;
                            v.GradientMode = grad.mode;
                        }
                        break;
                }
                return v;
            }

            public void Write(SerializedProperty prop)
            {
                switch (PropertyType)
                {
                    case SerializedPropertyType.Boolean: prop.boolValue = BoolValue; break;
                    case SerializedPropertyType.Integer:
                        if (RawNumericType == "long" || RawNumericType == "ulong") prop.longValue = LongValue;
                        else prop.intValue = IntValue;
                        break;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character: prop.intValue = IntValue; break;
                    case SerializedPropertyType.Enum: prop.enumValueIndex = IntValue; break;
                    case SerializedPropertyType.Float:
                        if (RawNumericType == "double") prop.doubleValue = DoubleValue;
                        else prop.floatValue = FloatValue;
                        break;
                    case SerializedPropertyType.String: prop.stringValue = StringValue; break;
                    case SerializedPropertyType.Color: prop.colorValue = ColorValue; break;
                    case SerializedPropertyType.Vector2: prop.vector2Value = Vector2Value; break;
                    case SerializedPropertyType.Vector3: prop.vector3Value = Vector3Value; break;
                    case SerializedPropertyType.Vector4: prop.vector4Value = Vector4Value; break;
                    case SerializedPropertyType.Quaternion: prop.quaternionValue = QuaternionValue; break;
                    case SerializedPropertyType.Rect: prop.rectValue = RectValue; break;
                    case SerializedPropertyType.Bounds: prop.boundsValue = BoundsValue; break;
                    case SerializedPropertyType.Vector2Int: prop.vector2IntValue = Vector2IntValue; break;
                    case SerializedPropertyType.Vector3Int: prop.vector3IntValue = Vector3IntValue; break;
                    case SerializedPropertyType.RectInt: prop.rectIntValue = RectIntValue; break;
                    case SerializedPropertyType.BoundsInt: prop.boundsIntValue = BoundsIntValue; break;
                    case SerializedPropertyType.ObjectReference: prop.objectReferenceValue = ObjectValue; break;
                    case SerializedPropertyType.ExposedReference: prop.exposedReferenceValue = ObjectValue; break;
                    case SerializedPropertyType.AnimationCurve:
                        if (CurveKeys != null)
                        {
                            prop.animationCurveValue = new AnimationCurve(CurveKeys)
                            {
                                preWrapMode = CurvePreWrap,
                                postWrapMode = CurvePostWrap
                            };
                        }
                        break;
                    case SerializedPropertyType.Gradient:
                        if (GradientColors != null && GradientAlphas != null)
                        {
                            var g = new Gradient { mode = GradientMode };
                            g.SetKeys(GradientColors, GradientAlphas);
                            prop.gradientValue = g;
                        }
                        break;
                }
            }

            public static bool AreEqual(SerializedLeafValue a, SerializedLeafValue b)
            {
                if (ReferenceEquals(a, b)) return true;
                if (a == null || b == null || a.PropertyType != b.PropertyType) return false;
                switch (a.PropertyType)
                {
                    case SerializedPropertyType.Boolean: return a.BoolValue == b.BoolValue;
                    case SerializedPropertyType.Integer:
                        return (a.RawNumericType == "long" || a.RawNumericType == "ulong")
                            ? a.LongValue == b.LongValue
                            : a.IntValue == b.IntValue;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character:
                    case SerializedPropertyType.Enum: return a.IntValue == b.IntValue;
                    case SerializedPropertyType.Float:
                        return a.RawNumericType == "double"
                            ? Math.Abs(a.DoubleValue - b.DoubleValue) <= 1e-9d
                            : Mathf.Abs(a.FloatValue - b.FloatValue) <= 1e-5f;
                    case SerializedPropertyType.String:
                        return string.Equals(a.StringValue ?? string.Empty, b.StringValue ?? string.Empty, StringComparison.Ordinal);
                    case SerializedPropertyType.Color:
                        return Mathf.Abs(a.ColorValue.r - b.ColorValue.r) <= 1e-4f
                            && Mathf.Abs(a.ColorValue.g - b.ColorValue.g) <= 1e-4f
                            && Mathf.Abs(a.ColorValue.b - b.ColorValue.b) <= 1e-4f
                            && Mathf.Abs(a.ColorValue.a - b.ColorValue.a) <= 1e-4f;
                    case SerializedPropertyType.Vector2:
                        return Mathf.Abs(a.Vector2Value.x - b.Vector2Value.x) <= 1e-4f
                            && Mathf.Abs(a.Vector2Value.y - b.Vector2Value.y) <= 1e-4f;
                    case SerializedPropertyType.Vector3: return VectorsApproxEqual(a.Vector3Value, b.Vector3Value);
                    case SerializedPropertyType.Vector4:
                        return Mathf.Abs(a.Vector4Value.x - b.Vector4Value.x) <= 1e-4f
                            && Mathf.Abs(a.Vector4Value.y - b.Vector4Value.y) <= 1e-4f
                            && Mathf.Abs(a.Vector4Value.z - b.Vector4Value.z) <= 1e-4f
                            && Mathf.Abs(a.Vector4Value.w - b.Vector4Value.w) <= 1e-4f;
                    case SerializedPropertyType.Quaternion: return QuaternionsApproxEqual(a.QuaternionValue, b.QuaternionValue);
                    case SerializedPropertyType.Rect: return a.RectValue.Equals(b.RectValue);
                    case SerializedPropertyType.Bounds: return a.BoundsValue.Equals(b.BoundsValue);
                    case SerializedPropertyType.Vector2Int: return a.Vector2IntValue.Equals(b.Vector2IntValue);
                    case SerializedPropertyType.Vector3Int: return a.Vector3IntValue.Equals(b.Vector3IntValue);
                    case SerializedPropertyType.RectInt: return a.RectIntValue.Equals(b.RectIntValue);
                    case SerializedPropertyType.BoundsInt: return a.BoundsIntValue.Equals(b.BoundsIntValue);
                    case SerializedPropertyType.ObjectReference:
                    case SerializedPropertyType.ExposedReference:
                        return a.ObjectRefValue.InstanceId == b.ObjectRefValue.InstanceId && a.ObjectValue == b.ObjectValue;
                    case SerializedPropertyType.AnimationCurve: return CurvesEqual(a, b);
                    case SerializedPropertyType.Gradient: return GradientsEqual(a, b);
                    default: return false;
                }
            }

            private static bool CurvesEqual(SerializedLeafValue a, SerializedLeafValue b)
            {
                if (a.CurvePreWrap != b.CurvePreWrap || a.CurvePostWrap != b.CurvePostWrap) return false;
                if (a.CurveKeys == null || b.CurveKeys == null) return ReferenceEquals(a.CurveKeys, b.CurveKeys);
                if (a.CurveKeys.Length != b.CurveKeys.Length) return false;
                for (var i = 0; i < a.CurveKeys.Length; i++)
                {
                    if (!a.CurveKeys[i].Equals(b.CurveKeys[i])) return false;
                }
                return true;
            }

            private static bool GradientsEqual(SerializedLeafValue a, SerializedLeafValue b)
            {
                if (a.GradientMode != b.GradientMode) return false;
                if ((a.GradientColors?.Length ?? 0) != (b.GradientColors?.Length ?? 0)
                    || (a.GradientAlphas?.Length ?? 0) != (b.GradientAlphas?.Length ?? 0))
                    return false;
                if (a.GradientColors != null)
                {
                    for (var i = 0; i < a.GradientColors.Length; i++)
                    {
                        if (!a.GradientColors[i].Equals(b.GradientColors[i])) return false;
                    }
                }
                if (a.GradientAlphas != null)
                {
                    for (var i = 0; i < a.GradientAlphas.Length; i++)
                    {
                        if (!a.GradientAlphas[i].Equals(b.GradientAlphas[i])) return false;
                    }
                }
                return true;
            }

            public JObject ToJson()
            {
                var obj = new JObject
                {
                    ["pt"] = (int)PropertyType,
                    ["nt"] = RawNumericType ?? string.Empty
                };
                switch (PropertyType)
                {
                    case SerializedPropertyType.Boolean: obj["b"] = BoolValue; break;
                    case SerializedPropertyType.Integer:
                        if (RawNumericType == "long" || RawNumericType == "ulong") obj["l"] = LongValue;
                        else obj["i"] = IntValue;
                        break;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character:
                    case SerializedPropertyType.Enum: obj["i"] = IntValue; break;
                    case SerializedPropertyType.Float:
                        if (RawNumericType == "double") obj["d"] = DoubleValue;
                        else obj["f"] = FloatValue;
                        break;
                    case SerializedPropertyType.String: obj["s"] = StringValue; break;
                    case SerializedPropertyType.Color: obj["c"] = WriteColor(ColorValue); break;
                    case SerializedPropertyType.Vector2: obj["v2"] = WriteVec2(Vector2Value); break;
                    case SerializedPropertyType.Vector3: obj["v3"] = WriteVec3(Vector3Value); break;
                    case SerializedPropertyType.Vector4: obj["v4"] = WriteVec4(Vector4Value); break;
                    case SerializedPropertyType.Quaternion: obj["q"] = WriteQuat(QuaternionValue); break;
                    case SerializedPropertyType.Rect: obj["r"] = WriteRect(RectValue); break;
                    case SerializedPropertyType.Bounds: obj["bo"] = WriteBounds(BoundsValue); break;
                    case SerializedPropertyType.Vector2Int: obj["v2i"] = WriteVec2Int(Vector2IntValue); break;
                    case SerializedPropertyType.Vector3Int: obj["v3i"] = WriteVec3Int(Vector3IntValue); break;
                    case SerializedPropertyType.RectInt: obj["ri"] = WriteRectInt(RectIntValue); break;
                    case SerializedPropertyType.BoundsInt: obj["bi"] = WriteBoundsInt(BoundsIntValue); break;
                    case SerializedPropertyType.ObjectReference:
                    case SerializedPropertyType.ExposedReference:
                        obj["or"] = ObjectRefValue.ToJson();
                        break;
                    case SerializedPropertyType.AnimationCurve:
                        obj["pre"] = (int)CurvePreWrap;
                        obj["post"] = (int)CurvePostWrap;
                        var keys = new JArray();
                        if (CurveKeys != null)
                        {
                            foreach (var k in CurveKeys)
                            {
                                keys.Add(new JArray(k.time, k.value, k.inTangent, k.outTangent, k.inWeight, k.outWeight, (int)k.weightedMode));
                            }
                        }
                        obj["keys"] = keys;
                        break;
                    case SerializedPropertyType.Gradient:
                        obj["gm"] = (int)GradientMode;
                        var ck = new JArray();
                        if (GradientColors != null)
                        {
                            foreach (var c in GradientColors) ck.Add(new JObject { ["c"] = WriteColor(c.color), ["t"] = c.time });
                        }
                        var ak = new JArray();
                        if (GradientAlphas != null)
                        {
                            foreach (var a in GradientAlphas) ak.Add(new JObject { ["a"] = a.alpha, ["t"] = a.time });
                        }
                        obj["ck"] = ck;
                        obj["ak"] = ak;
                        break;
                }
                return obj;
            }

            public static SerializedLeafValue FromJson(JObject obj)
            {
                if (obj == null) return null;
                var v = new SerializedLeafValue
                {
                    PropertyType = (SerializedPropertyType)(obj["pt"]?.Value<int>() ?? 0),
                    RawNumericType = obj["nt"]?.Value<string>() ?? string.Empty
                };
                switch (v.PropertyType)
                {
                    case SerializedPropertyType.Boolean: v.BoolValue = obj["b"]?.Value<bool>() ?? false; break;
                    case SerializedPropertyType.Integer:
                        if (v.RawNumericType == "long" || v.RawNumericType == "ulong") v.LongValue = obj["l"]?.Value<long>() ?? 0L;
                        else v.IntValue = obj["i"]?.Value<int>() ?? 0;
                        break;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character:
                    case SerializedPropertyType.Enum: v.IntValue = obj["i"]?.Value<int>() ?? 0; break;
                    case SerializedPropertyType.Float:
                        if (v.RawNumericType == "double") v.DoubleValue = obj["d"]?.Value<double>() ?? 0d;
                        else v.FloatValue = obj["f"]?.Value<float>() ?? 0f;
                        break;
                    case SerializedPropertyType.String: v.StringValue = obj["s"]?.Value<string>(); break;
                    case SerializedPropertyType.Color: v.ColorValue = ReadColor(obj["c"]); break;
                    case SerializedPropertyType.Vector2: v.Vector2Value = ReadVec2(obj["v2"]); break;
                    case SerializedPropertyType.Vector3: v.Vector3Value = ReadVec3(obj["v3"]); break;
                    case SerializedPropertyType.Vector4: v.Vector4Value = ReadVec4(obj["v4"]); break;
                    case SerializedPropertyType.Quaternion: v.QuaternionValue = ReadQuat(obj["q"]); break;
                    case SerializedPropertyType.Rect: v.RectValue = ReadRect(obj["r"]); break;
                    case SerializedPropertyType.Bounds: v.BoundsValue = ReadBounds(obj["bo"]); break;
                    case SerializedPropertyType.Vector2Int: v.Vector2IntValue = ReadVec2Int(obj["v2i"]); break;
                    case SerializedPropertyType.Vector3Int: v.Vector3IntValue = ReadVec3Int(obj["v3i"]); break;
                    case SerializedPropertyType.RectInt: v.RectIntValue = ReadRectInt(obj["ri"]); break;
                    case SerializedPropertyType.BoundsInt: v.BoundsIntValue = ReadBoundsInt(obj["bi"]); break;
                    case SerializedPropertyType.ObjectReference:
                    case SerializedPropertyType.ExposedReference:
                        v.ObjectRefValue = ObjectRef.FromJson(obj["or"] as JObject);
                        break;
                    case SerializedPropertyType.AnimationCurve:
                        v.CurvePreWrap = (WrapMode)(obj["pre"]?.Value<int>() ?? 0);
                        v.CurvePostWrap = (WrapMode)(obj["post"]?.Value<int>() ?? 0);
                        if (obj["keys"] is JArray keys)
                        {
                            var ks = new List<Keyframe>(keys.Count);
                            foreach (var item in keys.OfType<JArray>())
                            {
                                if (item.Count < 4) continue;
                                var kf = new Keyframe((float)item[0], (float)item[1], (float)item[2], (float)item[3]);
                                if (item.Count >= 7)
                                {
                                    kf.inWeight = (float)item[4];
                                    kf.outWeight = (float)item[5];
                                    kf.weightedMode = (WeightedMode)(int)item[6];
                                }
                                ks.Add(kf);
                            }
                            v.CurveKeys = ks.ToArray();
                        }
                        break;
                    case SerializedPropertyType.Gradient:
                        v.GradientMode = (GradientMode)(obj["gm"]?.Value<int>() ?? 0);
                        if (obj["ck"] is JArray ck)
                        {
                            v.GradientColors = ck.OfType<JObject>()
                                .Select(c => new GradientColorKey(ReadColor(c["c"]), c["t"]?.Value<float>() ?? 0f))
                                .ToArray();
                        }
                        if (obj["ak"] is JArray ak)
                        {
                            v.GradientAlphas = ak.OfType<JObject>()
                                .Select(a => new GradientAlphaKey(a["a"]?.Value<float>() ?? 1f, a["t"]?.Value<float>() ?? 0f))
                                .ToArray();
                        }
                        break;
                }
                return v;
            }
        }

        // ------------------------------------------------------------------
        // Mutation Records (Object IDs Persisted in SessionState)
        // ------------------------------------------------------------------

        private abstract class MutationRecord
        {
            public virtual int LiveSnapshotCount => 0;
            public virtual bool HasRequiredLiveSnapshots(out string reason)
            {
                reason = string.Empty;
                return true;
            }
            public virtual void DisposeSnapshots() { }
            public abstract void ApplyRollback(RollbackExecutionContext context);
            public abstract JObject ToJson();

            public static MutationRecord FromJson(JObject obj)
            {
                if (obj == null) return null;
                switch (obj["kind"]?.Value<string>())
                {
                    case "created_go": return CreatedGameObjectRecord.FromJson(obj);
                    case "deleted_go": return DeletedGameObjectRecord.FromJson(obj);
                    case "go_name": return GameObjectNameRecord.FromJson(obj);
                    case "go_layer": return GameObjectLayerRecord.FromJson(obj);
                    case "go_active": return GameObjectActiveRecord.FromJson(obj);
                    case "go_parent": return GameObjectParentRecord.FromJson(obj);
                    case "created_comp": return CreatedComponentRecord.FromJson(obj);
                    case "removed_comp": return RemovedComponentRecord.FromJson(obj);
                    case "comp_prop": return ComponentPropertyRecord.FromJson(obj);
                    case "blendshape": return BlendshapeWeightRecord.FromJson(obj);
                    case "mat_slot": return MaterialSlotRecord.FromJson(obj);
                    case "mesh_bone": return SkinnedMeshBoneRecord.FromJson(obj);
                    case "comp_diff": return ComponentSerializedDiffRecord.FromJson(obj);
                    case "unpack_prefab": return UnpackedPrefabRecord.FromJson(obj);
                    case "subtree_snap": return HierarchySubtreeSnapshotRecord.FromJson(obj);
                    default: return null;
                }
            }
        }

        private sealed class CreatedGameObjectRecord : MutationRecord
        {
            private readonly int _targetId;
            private readonly string _targetPath;
            private readonly SubtreeBaseline _baseline;

            public CreatedGameObjectRecord(GameObject target)
                : this(target.GetInstanceID(), ComponentCrudCore.GetHierarchyPath(target.transform), SubtreeBaseline.Capture(target))
            {
            }

            private CreatedGameObjectRecord(int targetId, string targetPath, SubtreeBaseline baseline)
            {
                _targetId = targetId;
                _targetPath = targetPath ?? string.Empty;
                _baseline = baseline;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "created_go",
                ["targetId"] = _targetId,
                ["targetPath"] = _targetPath,
                ["baseline"] = _baseline?.ToJson()
            };

            public new static CreatedGameObjectRecord FromJson(JObject obj) => new CreatedGameObjectRecord(
                obj["targetId"]?.Value<int>() ?? 0,
                obj["targetPath"]?.Value<string>() ?? string.Empty,
                SubtreeBaseline.FromJson(obj["baseline"] as JObject));

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (context.UserProtectedPaths.Contains(_targetPath))
                {
                    context.AddSkipped("created_gameobject", _targetPath, "preserved_due_to_later_user_edits");
                    return;
                }
                GameObject current = null;
                if (context.BatchRestoredPaths.Contains(_targetPath)
                    && context.BatchRestoredTargets.TryGetValue(_targetPath, out var chainedTarget)
                    && chainedTarget != null)
                {
                    current = chainedTarget;
                }
                else
                {
                    current = ResolveByInstanceId(_targetId) as GameObject;
                }

                if (current == null)
                {
                    context.AddSkipped("created_gameobject", _targetPath, "already_deleted_by_user");
                    return;
                }

                if (!context.BatchRestoredPaths.Contains(_targetPath))
                {
                    var modifications = _baseline.FindUserModifications(current);
                    if (modifications.Count > 0)
                    {
                        context.UserProtectedPaths.Add(_targetPath);
                        context.AddSkipped("created_gameobject", _targetPath, "user_modified_created_object", new JObject
                        {
                            ["userAdditionsOrEdits"] = new JArray(modifications.Take(20).ToArray())
                        });
                        return;
                    }
                }

                context.TouchedScenes.Add(current.scene);
                Undo.DestroyObjectImmediate(current);
                context.BatchRestoredTargets.Remove(_targetPath);
                context.AddReverted("created_gameobject", _targetPath, "Destroyed untouched agent-created GameObject.");
            }
        }

        private sealed class DeletedGameObjectRecord : MutationRecord
        {
            private readonly StructuralSnapshotHandle _snapshot;
            private readonly int _originalParentId;
            private readonly string _originalParentPath;
            private readonly int _originalSiblingIndex;
            private readonly string _originalPath;
            private readonly string _originalName;
            private readonly bool _originalActiveSelf;
            private readonly Vector3 _originalLocalPos;
            private readonly Quaternion _originalLocalRot;
            private readonly Vector3 _originalLocalScale;

            public DeletedGameObjectRecord(
                StructuralSnapshotHandle snapshot,
                Transform originalParent,
                string originalParentPath,
                int originalSiblingIndex,
                string originalPath,
                string originalName,
                bool originalActiveSelf,
                Vector3 originalLocalPos,
                Quaternion originalLocalRot,
                Vector3 originalLocalScale)
                : this(
                    snapshot,
                    originalParent != null ? originalParent.GetInstanceID() : 0,
                    originalParentPath,
                    originalSiblingIndex,
                    originalPath,
                    originalName,
                    originalActiveSelf,
                    originalLocalPos,
                    originalLocalRot,
                    originalLocalScale)
            {
            }

            private DeletedGameObjectRecord(
                StructuralSnapshotHandle snapshot,
                int originalParentId,
                string originalParentPath,
                int originalSiblingIndex,
                string originalPath,
                string originalName,
                bool originalActiveSelf,
                Vector3 originalLocalPos,
                Quaternion originalLocalRot,
                Vector3 originalLocalScale)
            {
                _snapshot = snapshot;
                _originalParentId = originalParentId;
                _originalParentPath = originalParentPath ?? string.Empty;
                _originalSiblingIndex = originalSiblingIndex;
                _originalPath = originalPath ?? string.Empty;
                _originalName = originalName ?? string.Empty;
                _originalActiveSelf = originalActiveSelf;
                _originalLocalPos = originalLocalPos;
                _originalLocalRot = originalLocalRot;
                _originalLocalScale = originalLocalScale;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "deleted_go",
                ["snapshot"] = _snapshot?.ToJson(),
                ["parentId"] = _originalParentId,
                ["parentPath"] = _originalParentPath,
                ["sibling"] = _originalSiblingIndex,
                ["originalPath"] = _originalPath,
                ["originalName"] = _originalName,
                ["active"] = _originalActiveSelf,
                ["pos"] = WriteVec3(_originalLocalPos),
                ["rot"] = WriteQuat(_originalLocalRot),
                ["scale"] = WriteVec3(_originalLocalScale)
            };

            public new static DeletedGameObjectRecord FromJson(JObject obj) => new DeletedGameObjectRecord(
                StructuralSnapshotHandle.FromJson(obj["snapshot"] as JObject),
                obj["parentId"]?.Value<int>() ?? 0,
                obj["parentPath"]?.Value<string>() ?? string.Empty,
                obj["sibling"]?.Value<int>() ?? 0,
                obj["originalPath"]?.Value<string>() ?? string.Empty,
                obj["originalName"]?.Value<string>() ?? string.Empty,
                obj["active"]?.Value<bool>() ?? true,
                ReadVec3(obj["pos"]),
                ReadQuat(obj["rot"]),
                ReadVec3(obj["scale"]));

            public override int LiveSnapshotCount => _snapshot != null && _snapshot.IsLive ? 1 : 0;

            public override bool HasRequiredLiveSnapshots(out string reason)
            {
                if (_snapshot == null || !_snapshot.IsLive)
                {
                    reason = $"删除对象 '{_originalPath}' 的结构快照已失效";
                    return false;
                }
                reason = string.Empty;
                return true;
            }

            public override void DisposeSnapshots()
            {
                _snapshot?.DestroyClone();
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var originalParent = _originalParentId != 0 ? ResolveByInstanceId(_originalParentId) as Transform : null;
                if (!string.IsNullOrEmpty(_originalParentPath) && originalParent == null)
                {
                    context.AddSkipped("deleted_gameobject", _originalPath, "original_parent_deleted_by_user");
                    return;
                }

                var targetScene = originalParent != null ? originalParent.gameObject.scene : context.DefaultScene;
                var occupied = originalParent != null
                    ? FindDirectChild(originalParent, _originalName)
                    : FindChildWithSameNameAtRoot(targetScene, _originalName);
                if (occupied != null)
                {
                    context.AddSkipped("deleted_gameobject", _originalPath, "destination_occupied_by_user");
                    return;
                }

                GameObject restored = null;
                if (!string.IsNullOrEmpty(_snapshot.PrefabAssetPath) && !_snapshot.HasAddedSubObjectsOrComponents)
                {
                    var prefabAsset = AssetDatabase.LoadMainAssetAtPath(_snapshot.PrefabAssetPath) as GameObject;
                    if (prefabAsset != null)
                    {
                        restored = PrefabUtility.InstantiatePrefab(prefabAsset, targetScene) as GameObject;
                        if (restored != null && _snapshot.PrefabModifications != null && _snapshot.PrefabModifications.Length > 0)
                        {
                            PrefabUtility.SetPropertyModifications(restored, _snapshot.PrefabModifications);
                        }
                    }
                }
                if (restored == null)
                {
                    restored = UnityEngine.Object.Instantiate(_snapshot.Clone);
                    SetHideFlagsRecursive(restored, HideFlags.None);
                    if (restored.scene != targetScene && targetScene.IsValid() && targetScene.isLoaded)
                    {
                        SceneManager.MoveGameObjectToScene(restored, targetScene);
                    }
                }

                restored.transform.SetParent(originalParent, false);
                restored.name = _originalName;
                restored.transform.localPosition = _originalLocalPos;
                restored.transform.localRotation = _originalLocalRot;
                restored.transform.localScale = _originalLocalScale;
                restored.SetActive(_originalActiveSelf);
                var siblingCount = originalParent != null ? originalParent.childCount : targetScene.rootCount;
                restored.transform.SetSiblingIndex(Mathf.Clamp(_originalSiblingIndex, 0, Math.Max(0, siblingCount - 1)));
                Undo.RegisterCreatedObjectUndo(restored, "VRCForge: Restore Deleted GameObject");
                EditorUtility.SetDirty(restored);
                context.TouchedScenes.Add(restored.scene);
                context.AddReverted("deleted_gameobject", _originalPath, "Restored deleted GameObject from HideAndDontSave snapshot.");
            }
        }

        private sealed class GameObjectNameRecord : MutationRecord
        {
            private readonly int _targetId;
            private readonly string _beforeName;
            private readonly string _agentWrittenName;
            private readonly string _targetPath;

            public GameObjectNameRecord(GameObject target, string beforeName, string agentWrittenName)
                : this(target.GetInstanceID(), beforeName, agentWrittenName, ComponentCrudCore.GetHierarchyPath(target.transform))
            {
            }

            private GameObjectNameRecord(int targetId, string beforeName, string agentWrittenName, string targetPath)
            {
                _targetId = targetId;
                _beforeName = beforeName;
                _agentWrittenName = agentWrittenName;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "go_name",
                ["targetId"] = _targetId,
                ["beforeName"] = _beforeName ?? string.Empty,
                ["agentWrittenName"] = _agentWrittenName ?? string.Empty,
                ["targetPath"] = _targetPath
            };

            public new static GameObjectNameRecord FromJson(JObject obj) => new GameObjectNameRecord(
                obj["targetId"]?.Value<int>() ?? 0,
                obj["beforeName"]?.Value<string>() ?? string.Empty,
                obj["agentWrittenName"]?.Value<string>() ?? string.Empty,
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var target = ResolveByInstanceId(_targetId) as GameObject;
                if (target == null)
                {
                    context.AddSkipped("gameobject_name", _targetPath, "object_deleted_by_user");
                    return;
                }
                if (!string.Equals(target.name, _agentWrittenName, StringComparison.Ordinal))
                {
                    context.AddSkipped("gameobject_name", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["field"] = "name",
                        ["beforeValue"] = _beforeName,
                        ["agentWrittenValue"] = _agentWrittenName,
                        ["currentValue"] = target.name
                    });
                    return;
                }
                Undo.RecordObject(target, "Rollback GameObject Name");
                target.name = _beforeName;
                EditorUtility.SetDirty(target);
                context.TouchedScenes.Add(target.scene);
                context.AddReverted("gameobject_name", ComponentCrudCore.GetHierarchyPath(target.transform), $"Restored name '{_agentWrittenName}' -> '{_beforeName}'.");
            }
        }

        private sealed class GameObjectLayerRecord : MutationRecord
        {
            private readonly int _targetId;
            private readonly int _beforeLayer;
            private readonly int _agentWrittenLayer;
            private readonly string _targetPath;

            public GameObjectLayerRecord(GameObject target, int beforeLayer, int agentWrittenLayer)
                : this(target.GetInstanceID(), beforeLayer, agentWrittenLayer, ComponentCrudCore.GetHierarchyPath(target.transform))
            {
            }

            private GameObjectLayerRecord(int targetId, int beforeLayer, int agentWrittenLayer, string targetPath)
            {
                _targetId = targetId;
                _beforeLayer = beforeLayer;
                _agentWrittenLayer = agentWrittenLayer;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "go_layer",
                ["targetId"] = _targetId,
                ["beforeLayer"] = _beforeLayer,
                ["agentWrittenLayer"] = _agentWrittenLayer,
                ["targetPath"] = _targetPath
            };

            public new static GameObjectLayerRecord FromJson(JObject obj) => new GameObjectLayerRecord(
                obj["targetId"]?.Value<int>() ?? 0,
                obj["beforeLayer"]?.Value<int>() ?? -1,
                obj["agentWrittenLayer"]?.Value<int>() ?? -1,
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var target = ResolveByInstanceId(_targetId) as GameObject;
                if (target == null)
                {
                    context.AddSkipped("gameobject_layer", _targetPath, "object_deleted_by_user");
                    return;
                }
                if (target.layer != _agentWrittenLayer)
                {
                    context.AddSkipped("gameobject_layer", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["field"] = "layer",
                        ["beforeValue"] = _beforeLayer,
                        ["agentWrittenValue"] = _agentWrittenLayer,
                        ["currentValue"] = target.layer
                    });
                    return;
                }
                Undo.RecordObject(target, "Rollback GameObject Layer");
                target.layer = _beforeLayer;
                if (PrefabUtility.IsPartOfPrefabInstance(target)) PrefabUtility.RecordPrefabInstancePropertyModifications(target);
                EditorUtility.SetDirty(target);
                context.TouchedScenes.Add(target.scene);
                context.AddReverted("gameobject_layer", _targetPath, $"Restored layer {_agentWrittenLayer} -> {_beforeLayer}.");
            }
        }

        private sealed class GameObjectActiveRecord : MutationRecord
        {
            private readonly int _targetId;
            private readonly bool _beforeActive;
            private readonly bool _agentWrittenActive;
            private readonly string _targetPath;

            public GameObjectActiveRecord(GameObject target, bool beforeActive, bool agentWrittenActive)
                : this(target.GetInstanceID(), beforeActive, agentWrittenActive, ComponentCrudCore.GetHierarchyPath(target.transform))
            {
            }

            private GameObjectActiveRecord(int targetId, bool beforeActive, bool agentWrittenActive, string targetPath)
            {
                _targetId = targetId;
                _beforeActive = beforeActive;
                _agentWrittenActive = agentWrittenActive;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "go_active",
                ["targetId"] = _targetId,
                ["beforeActive"] = _beforeActive,
                ["agentWrittenActive"] = _agentWrittenActive,
                ["targetPath"] = _targetPath
            };

            public new static GameObjectActiveRecord FromJson(JObject obj) => new GameObjectActiveRecord(
                obj["targetId"]?.Value<int>() ?? 0,
                obj["beforeActive"]?.Value<bool>() ?? true,
                obj["agentWrittenActive"]?.Value<bool>() ?? true,
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var target = ResolveByInstanceId(_targetId) as GameObject;
                if (target == null)
                {
                    context.AddSkipped("gameobject_active", _targetPath, "object_deleted_by_user");
                    return;
                }
                if (target.activeSelf != _agentWrittenActive)
                {
                    context.AddSkipped("gameobject_active", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["field"] = "activeSelf",
                        ["beforeValue"] = _beforeActive,
                        ["agentWrittenValue"] = _agentWrittenActive,
                        ["currentValue"] = target.activeSelf
                    });
                    return;
                }
                Undo.RecordObject(target, "Rollback GameObject Active");
                target.SetActive(_beforeActive);
                EditorUtility.SetDirty(target);
                context.TouchedScenes.Add(target.scene);
                context.AddReverted("gameobject_active", _targetPath, $"Restored activeSelf {_agentWrittenActive} -> {_beforeActive}.");
            }
        }

        private sealed class GameObjectParentRecord : MutationRecord
        {
            private readonly int _targetId;
            private readonly int _beforeParentId;
            private readonly string _beforeParentPath;
            private readonly int _beforeSiblingIndex;
            private readonly Vector3 _beforeLocalPos;
            private readonly Quaternion _beforeLocalRot;
            private readonly Vector3 _beforeLocalScale;
            private readonly int _agentParentId;
            private readonly int _agentSiblingIndex;
            private readonly Vector3 _agentLocalPos;
            private readonly Quaternion _agentLocalRot;
            private readonly Vector3 _agentLocalScale;
            private readonly string _targetPath;

            public GameObjectParentRecord(
                GameObject target,
                Transform beforeParent,
                string beforeParentPath,
                int beforeSiblingIndex,
                Vector3 beforeLocalPos,
                Quaternion beforeLocalRot,
                Vector3 beforeLocalScale)
                : this(
                    target.GetInstanceID(),
                    beforeParent != null ? beforeParent.GetInstanceID() : 0,
                    beforeParentPath,
                    beforeSiblingIndex,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale,
                    target.transform.parent != null ? target.transform.parent.GetInstanceID() : 0,
                    target.transform.GetSiblingIndex(),
                    target.transform.localPosition,
                    target.transform.localRotation,
                    target.transform.localScale,
                    ComponentCrudCore.GetHierarchyPath(target.transform))
            {
            }

            private GameObjectParentRecord(
                int targetId,
                int beforeParentId,
                string beforeParentPath,
                int beforeSiblingIndex,
                Vector3 beforeLocalPos,
                Quaternion beforeLocalRot,
                Vector3 beforeLocalScale,
                int agentParentId,
                int agentSiblingIndex,
                Vector3 agentLocalPos,
                Quaternion agentLocalRot,
                Vector3 agentLocalScale,
                string targetPath)
            {
                _targetId = targetId;
                _beforeParentId = beforeParentId;
                _beforeParentPath = beforeParentPath ?? string.Empty;
                _beforeSiblingIndex = beforeSiblingIndex;
                _beforeLocalPos = beforeLocalPos;
                _beforeLocalRot = beforeLocalRot;
                _beforeLocalScale = beforeLocalScale;
                _agentParentId = agentParentId;
                _agentSiblingIndex = agentSiblingIndex;
                _agentLocalPos = agentLocalPos;
                _agentLocalRot = agentLocalRot;
                _agentLocalScale = agentLocalScale;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "go_parent",
                ["targetId"] = _targetId,
                ["beforeParentId"] = _beforeParentId,
                ["beforeParentPath"] = _beforeParentPath,
                ["beforeSibling"] = _beforeSiblingIndex,
                ["beforePos"] = WriteVec3(_beforeLocalPos),
                ["beforeRot"] = WriteQuat(_beforeLocalRot),
                ["beforeScale"] = WriteVec3(_beforeLocalScale),
                ["agentParentId"] = _agentParentId,
                ["agentSibling"] = _agentSiblingIndex,
                ["agentPos"] = WriteVec3(_agentLocalPos),
                ["agentRot"] = WriteQuat(_agentLocalRot),
                ["agentScale"] = WriteVec3(_agentLocalScale),
                ["targetPath"] = _targetPath
            };

            public new static GameObjectParentRecord FromJson(JObject obj) => new GameObjectParentRecord(
                obj["targetId"]?.Value<int>() ?? 0,
                obj["beforeParentId"]?.Value<int>() ?? 0,
                obj["beforeParentPath"]?.Value<string>() ?? string.Empty,
                obj["beforeSibling"]?.Value<int>() ?? 0,
                ReadVec3(obj["beforePos"]),
                ReadQuat(obj["beforeRot"]),
                ReadVec3(obj["beforeScale"]),
                obj["agentParentId"]?.Value<int>() ?? 0,
                obj["agentSibling"]?.Value<int>() ?? 0,
                ReadVec3(obj["agentPos"]),
                ReadQuat(obj["agentRot"]),
                ReadVec3(obj["agentScale"]),
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var target = ResolveByInstanceId(_targetId) as GameObject;
                if (target == null)
                {
                    context.AddSkipped("gameobject_parent", _targetPath, "object_deleted_by_user");
                    return;
                }
                var t = target.transform;
                var currentParentId = t.parent != null ? t.parent.GetInstanceID() : 0;
                if (currentParentId != _agentParentId
                    || t.GetSiblingIndex() != _agentSiblingIndex
                    || !VectorsApproxEqual(t.localPosition, _agentLocalPos)
                    || !QuaternionsApproxEqual(t.localRotation, _agentLocalRot)
                    || !VectorsApproxEqual(t.localScale, _agentLocalScale))
                {
                    context.AddSkipped("gameobject_parent", _targetPath, "transform_modified_by_user");
                    return;
                }
                var beforeParent = _beforeParentId != 0 ? ResolveByInstanceId(_beforeParentId) as Transform : null;
                if (!string.IsNullOrEmpty(_beforeParentPath) && beforeParent == null)
                {
                    context.AddSkipped("gameobject_parent", _targetPath, "original_parent_deleted_by_user");
                    return;
                }
                Undo.SetTransformParent(t, beforeParent, false, "Rollback GameObject Parent");
                Undo.RecordObject(t, "Rollback GameObject Local Transform");
                t.localPosition = _beforeLocalPos;
                t.localRotation = _beforeLocalRot;
                t.localScale = _beforeLocalScale;
                var maxCount = beforeParent != null ? beforeParent.childCount : target.scene.rootCount;
                Undo.SetSiblingIndex(t, Mathf.Clamp(_beforeSiblingIndex, 0, Math.Max(0, maxCount - 1)), "Rollback Sibling Index");
                EditorUtility.SetDirty(target);
                context.TouchedScenes.Add(target.scene);
                context.AddReverted("gameobject_parent", ComponentCrudCore.GetHierarchyPath(t), "Restored original parent, sibling index, and local transform.");
            }
        }

        private sealed class CreatedComponentRecord : MutationRecord
        {
            private readonly int _hostId;
            private readonly int _createdId;
            private readonly string _componentTypeName;
            private readonly string _agentWrittenJson;
            private readonly string _targetPath;

            public CreatedComponentRecord(GameObject host, Component created)
                : this(
                    host.GetInstanceID(),
                    created.GetInstanceID(),
                    created.GetType().FullName ?? created.GetType().Name,
                    EditorJsonUtility.ToJson(created),
                    ComponentCrudCore.GetHierarchyPath(host.transform) + "#" + (created.GetType().FullName ?? created.GetType().Name))
            {
            }

            private CreatedComponentRecord(int hostId, int createdId, string componentTypeName, string agentWrittenJson, string targetPath)
            {
                _hostId = hostId;
                _createdId = createdId;
                _componentTypeName = componentTypeName ?? string.Empty;
                _agentWrittenJson = agentWrittenJson ?? string.Empty;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "created_comp",
                ["hostId"] = _hostId,
                ["createdId"] = _createdId,
                ["typeName"] = _componentTypeName,
                ["agentJson"] = _agentWrittenJson,
                ["targetPath"] = _targetPath
            };

            public new static CreatedComponentRecord FromJson(JObject obj) => new CreatedComponentRecord(
                obj["hostId"]?.Value<int>() ?? 0,
                obj["createdId"]?.Value<int>() ?? 0,
                obj["typeName"]?.Value<string>() ?? string.Empty,
                obj["agentJson"]?.Value<string>() ?? string.Empty,
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var host = ResolveByInstanceId(_hostId) as GameObject;
                var created = ResolveByInstanceId(_createdId) as Component;
                if (host == null || created == null)
                {
                    context.AddSkipped("created_component", _targetPath, "already_removed_by_user");
                    return;
                }
                var currentJson = EditorJsonUtility.ToJson(created);
                if (!string.Equals(currentJson, _agentWrittenJson, StringComparison.Ordinal))
                {
                    context.AddSkipped("created_component", _targetPath, "component_modified_by_user");
                    return;
                }
                context.TouchedScenes.Add(host.scene);
                Undo.DestroyObjectImmediate(created);
                EditorUtility.SetDirty(host);
                context.AddReverted("created_component", _targetPath, $"Removed untouched agent-added {_componentTypeName}.");
            }
        }

        private sealed class RemovedComponentRecord : MutationRecord
        {
            private readonly int _hostId;
            private readonly StructuralSnapshotHandle _snapshot;
            private readonly Type _componentType;
            private readonly string _componentTypeAssemblyQualifiedName;
            private readonly int _expectedCountAfterRemove;
            private readonly string _targetPath;

            private readonly JObject _previewOrder;

            public RemovedComponentRecord(
                GameObject host,
                StructuralSnapshotHandle snapshot,
                Type componentType,
                int expectedCountAfterRemove, JObject previewOrder)
                : this(
                    host.GetInstanceID(),
                    snapshot,
                    componentType,
                    componentType.AssemblyQualifiedName ?? componentType.FullName ?? string.Empty,
                    expectedCountAfterRemove, previewOrder,
                    ComponentCrudCore.GetHierarchyPath(host.transform) + "#" + (componentType.FullName ?? componentType.Name))
            {
            }

            private RemovedComponentRecord(
                int hostId,
                StructuralSnapshotHandle snapshot,
                Type componentType,
                string componentTypeAqn,
                int expectedCountAfterRemove, JObject previewOrder,
                string targetPath)
            {
                _hostId = hostId;
                _snapshot = snapshot;
                _componentType = componentType ?? Type.GetType(componentTypeAqn ?? string.Empty);
                _componentTypeAssemblyQualifiedName = componentTypeAqn ?? string.Empty;
                _expectedCountAfterRemove = expectedCountAfterRemove;
                _previewOrder = previewOrder;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "removed_comp",
                ["hostId"] = _hostId,
                ["snapshot"] = _snapshot?.ToJson(),
                ["typeAqn"] = _componentTypeAssemblyQualifiedName,
                ["expectedCount"] = _expectedCountAfterRemove,
                ["previewOrder"] = _previewOrder,
                ["targetPath"] = _targetPath
            };

            public new static RemovedComponentRecord FromJson(JObject obj)
            {
                var typeAqn = obj["typeAqn"]?.Value<string>() ?? string.Empty;
                return new RemovedComponentRecord(
                    obj["hostId"]?.Value<int>() ?? 0,
                    StructuralSnapshotHandle.FromJson(obj["snapshot"] as JObject),
                    Type.GetType(typeAqn),
                    typeAqn,
                    obj["expectedCount"]?.Value<int>() ?? 0,
                    obj["previewOrder"] as JObject,
                    obj["targetPath"]?.Value<string>() ?? string.Empty);
            }

            public override int LiveSnapshotCount => _snapshot != null && _snapshot.IsLive ? 1 : 0;

            public override bool HasRequiredLiveSnapshots(out string reason)
            {
                if (_snapshot == null || !_snapshot.IsLive || _componentType == null)
                {
                    reason = $"移除组件 '{_targetPath}' 的内存快照已失效";
                    return false;
                }
                reason = string.Empty;
                return true;
            }

            public override void DisposeSnapshots()
            {
                _snapshot?.DestroyClone();
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var host = ResolveByInstanceId(_hostId) as GameObject;
                if (host == null)
                {
                    context.AddSkipped("removed_component", _targetPath, "host_deleted_by_user");
                    return;
                }
                if (host.GetComponents(_componentType).Length != _expectedCountAfterRemove)
                {
                    context.AddSkipped("removed_component", _targetPath, "user_modified_components_of_type");
                    return;
                }
                var remaining = host.GetComponents<Component>().ToList();
                var oldOrderUnknown = _previewOrder == null && remaining.Count > 1;
                var slot = Math.Min((int?)_previewOrder?["previewIndex"] ?? remaining.Count, remaining.Count);
                var next = (int?)_previewOrder?["previewNextId"];
                var previous = (int?)_previewOrder?["previewPreviousId"];
                var nextSlot = remaining.FindIndex(item => item != null && item.GetInstanceID() == next);
                var previousSlot = remaining.FindIndex(item => item != null && item.GetInstanceID() == previous);
                if (nextSlot >= 0) slot = nextSlot;
                else if (previousSlot >= 0) slot = previousSlot + 1;
                var restored = Undo.AddComponent(host, _componentType);
                if (restored == null)
                {
                    context.AddSkipped("removed_component", _targetPath, "unity_refused_readd_component");
                    return;
                }
                if (!string.IsNullOrEmpty(_snapshot.ComponentJson))
                {
                    EditorJsonUtility.FromJsonOverwrite(_snapshot.ComponentJson, restored);
                }
                _snapshot.ComponentSerializedState?.ApplyFullRestore(restored);
                remaining.Insert(slot, restored);
                var actualSlot = Array.IndexOf(host.GetComponents<Component>(), restored);
                while (actualSlot > slot && UnityEditorInternal.ComponentUtility.MoveComponentUp(restored))
                    actualSlot--;
                if (!host.GetComponents<Component>().SequenceEqual(remaining))
                    throw new InvalidOperationException("已重新添加组件，但实际组件顺序与恢复位置不符。");
                ComponentCrudCore.RecordPropertyPrefabOverride(restored);
                EditorUtility.SetDirty(restored);
                EditorUtility.SetDirty(host);
                context.TouchedScenes.Add(host.scene);
                if (oldOrderUnknown)
                    context.UnverifiedComponentOrder = true;
                context.AddReverted("removed_component", _targetPath, oldOrderUnknown
                    ? "组件及字段已恢复，旧日志未记录原位置，顺序无法验证。"
                    : $"Restored removed {_componentType.Name} component.");
            }
        }

        private sealed class ComponentPropertyRecord : MutationRecord
        {
            private readonly int _targetId;
            private readonly bool _isSerializedPath;
            private readonly string _propertyPath;
            private readonly object _beforeValue;
            private readonly object _agentWrittenValue;
            private readonly string _targetPath;

            public ComponentPropertyRecord(
                Component target,
                bool isSerializedPath,
                string propertyPath,
                object beforeValue,
                object agentWrittenValue)
                : this(
                    target.GetInstanceID(),
                    isSerializedPath,
                    propertyPath,
                    beforeValue,
                    agentWrittenValue,
                    ComponentCrudCore.GetHierarchyPath(target.transform) + "." + propertyPath)
            {
            }

            private ComponentPropertyRecord(
                int targetId,
                bool isSerializedPath,
                string propertyPath,
                object beforeValue,
                object agentWrittenValue,
                string targetPath)
            {
                _targetId = targetId;
                _isSerializedPath = isSerializedPath;
                _propertyPath = propertyPath ?? string.Empty;
                _beforeValue = beforeValue;
                // The Inspector may edit the same object or list in place.
                _agentWrittenValue = SnapshotWrittenValue(agentWrittenValue);
                _targetPath = targetPath ?? string.Empty;
            }

            private static object SnapshotWrittenValue(object value)
            {
                if (value == null || value is UnityEngine.Object || value is string || value.GetType().IsPrimitive)
                    return value;
                if (!(value is IList list))
                    return DecodeTypedValue(EncodeTypedValue(value));
                var copy = list is Array array ? (IList)array.Clone() : (IList)Activator.CreateInstance(list.GetType());
                for (var i = 0; i < list.Count; ++i)
                {
                    var snapshot = SnapshotWrittenValue(list[i]);
                    if (list is Array) copy[i] = snapshot;
                    else copy.Add(snapshot);
                }
                return copy;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "comp_prop",
                ["targetId"] = _targetId,
                ["serialized"] = _isSerializedPath,
                ["propertyPath"] = _propertyPath,
                ["before"] = EncodeTypedValue(_beforeValue),
                ["agentWritten"] = EncodeTypedValue(_agentWrittenValue),
                ["targetPath"] = _targetPath
            };

            public new static ComponentPropertyRecord FromJson(JObject obj) => new ComponentPropertyRecord(
                obj["targetId"]?.Value<int>() ?? 0,
                obj["serialized"]?.Value<bool>() ?? false,
                obj["propertyPath"]?.Value<string>() ?? string.Empty,
                DecodeTypedValue(obj["before"] as JObject),
                DecodeTypedValue(obj["agentWritten"] as JObject),
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var target = ResolveByInstanceId(_targetId) as Component;
                if (target == null)
                {
                    context.AddSkipped("component_property", _targetPath, "component_deleted_by_user");
                    return;
                }
                object currentValue;
                if (_isSerializedPath)
                {
                    using (var serialized = new SerializedObject(target))
                    {
                        var prop = ComponentCrudCore.ResolveSerializedProperty(serialized, _propertyPath);
                        currentValue = ComponentCrudCore.ReadSerializedPropertyValue(prop);
                        if (!ComponentCrudCore.ValuesExactlyEqual(currentValue, _agentWrittenValue))
                        {
                            context.AddSkipped("component_property", _targetPath, "field_modified_by_user", new JObject
                            {
                                ["propertyPath"] = _propertyPath,
                                ["agentWrittenValue"] = SafeJsonDescribe(_agentWrittenValue),
                                ["currentValue"] = SafeJsonDescribe(currentValue)
                            });
                            return;
                        }
                        Undo.RecordObject(target, "Rollback Component SerializedProperty");
                        ComponentCrudCore.WriteSerializedPropertyValue(prop, _beforeValue);
                        serialized.ApplyModifiedProperties();
                    }
                }
                else
                {
                    var member = ComponentCrudCore.ResolveMember(target.GetType(), _propertyPath);
                    currentValue = ComponentCrudCore.GetMemberValue(target, member);
                    if (!ComponentCrudCore.ValuesExactlyEqual(currentValue, _agentWrittenValue))
                    {
                        context.AddSkipped("component_property", _targetPath, "field_modified_by_user", new JObject
                        {
                            ["propertyPath"] = _propertyPath,
                            ["agentWrittenValue"] = SafeJsonDescribe(_agentWrittenValue),
                            ["currentValue"] = SafeJsonDescribe(currentValue)
                        });
                        return;
                    }
                    Undo.RecordObject(target, "Rollback Component Property");
                    ComponentCrudCore.SetMemberValue(target, member, _beforeValue);
                }

                ComponentCrudCore.RecordPropertyPrefabOverride(target);
                EditorUtility.SetDirty(target);
                EditorUtility.SetDirty(target.gameObject);
                context.TouchedScenes.Add(target.gameObject.scene);
                context.AddReverted("component_property", _targetPath, $"Restored {target.GetType().Name}.{_propertyPath}.");
            }

            private static JToken SafeJsonDescribe(object value)
            {
                var desc = ComponentCrudCore.DescribePropertyValue(value);
                return desc == null ? JValue.CreateNull() : JToken.FromObject(desc);
            }
        }

        private sealed class BlendshapeWeightRecord : MutationRecord
        {
            private readonly int _rendererId;
            private readonly int _index;
            private readonly string _blendshapeName;
            private readonly float _beforeWeight;
            private readonly float _agentWrittenWeight;
            private readonly string _targetPath;

            public BlendshapeWeightRecord(
                SkinnedMeshRenderer renderer,
                int index,
                string blendshapeName,
                float beforeWeight,
                float agentWrittenWeight)
                : this(
                    renderer.GetInstanceID(),
                    index,
                    blendshapeName,
                    beforeWeight,
                    agentWrittenWeight,
                    ComponentCrudCore.GetHierarchyPath(renderer.transform) + "." + (blendshapeName ?? string.Empty))
            {
            }

            private BlendshapeWeightRecord(int rendererId, int index, string blendshapeName, float beforeWeight, float agentWrittenWeight, string targetPath)
            {
                _rendererId = rendererId;
                _index = index;
                _blendshapeName = blendshapeName ?? string.Empty;
                _beforeWeight = beforeWeight;
                _agentWrittenWeight = agentWrittenWeight;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "blendshape",
                ["rendererId"] = _rendererId,
                ["index"] = _index,
                ["name"] = _blendshapeName,
                ["before"] = _beforeWeight,
                ["agentWritten"] = _agentWrittenWeight,
                ["targetPath"] = _targetPath
            };

            public new static BlendshapeWeightRecord FromJson(JObject obj) => new BlendshapeWeightRecord(
                obj["rendererId"]?.Value<int>() ?? 0,
                obj["index"]?.Value<int>() ?? 0,
                obj["name"]?.Value<string>() ?? string.Empty,
                obj["before"]?.Value<float>() ?? 0f,
                obj["agentWritten"]?.Value<float>() ?? 0f,
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var renderer = ResolveByInstanceId(_rendererId) as SkinnedMeshRenderer;
                if (renderer == null || renderer.sharedMesh == null || _index < 0 || _index >= renderer.sharedMesh.blendShapeCount)
                {
                    context.AddSkipped("blendshape_weight", _targetPath, "renderer_or_blendshape_missing");
                    return;
                }
                var current = renderer.GetBlendShapeWeight(_index);
                if (Mathf.Abs(current - _agentWrittenWeight) > 1e-3f)
                {
                    context.AddSkipped("blendshape_weight", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["blendshapeName"] = _blendshapeName,
                        ["agentWrittenWeight"] = _agentWrittenWeight,
                        ["currentWeight"] = current
                    });
                    return;
                }
                Undo.RecordObject(renderer, "Rollback Blendshape Weight");
                renderer.SetBlendShapeWeight(_index, _beforeWeight);
                ComponentCrudCore.RecordPropertyPrefabOverride(renderer);
                EditorUtility.SetDirty(renderer);
                context.TouchedScenes.Add(renderer.gameObject.scene);
                context.AddReverted("blendshape_weight", _targetPath, $"Restored blendshape '{_blendshapeName}' {_agentWrittenWeight} -> {_beforeWeight}.");
            }
        }

        private sealed class MaterialSlotRecord : MutationRecord
        {
            private readonly int _rendererId;
            private readonly int _slotIndex;
            private readonly ObjectRef _beforeMaterialRef;
            private readonly ObjectRef _agentWrittenMaterialRef;
            private readonly string _targetPath;

            public MaterialSlotRecord(
                Renderer renderer,
                int slotIndex,
                Material beforeMaterial,
                Material agentWrittenMaterial)
                : this(
                    renderer.GetInstanceID(),
                    slotIndex,
                    ObjectRef.From(beforeMaterial),
                    ObjectRef.From(agentWrittenMaterial),
                    $"{ComponentCrudCore.GetHierarchyPath(renderer.transform)}.sharedMaterials[{slotIndex}]")
            {
            }

            private MaterialSlotRecord(int rendererId, int slotIndex, ObjectRef beforeRef, ObjectRef agentWrittenRef, string targetPath)
            {
                _rendererId = rendererId;
                _slotIndex = slotIndex;
                _beforeMaterialRef = beforeRef;
                _agentWrittenMaterialRef = agentWrittenRef;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "mat_slot",
                ["rendererId"] = _rendererId,
                ["slotIndex"] = _slotIndex,
                ["beforeRef"] = _beforeMaterialRef.ToJson(),
                ["agentRef"] = _agentWrittenMaterialRef.ToJson(),
                ["targetPath"] = _targetPath
            };

            public new static MaterialSlotRecord FromJson(JObject obj) => new MaterialSlotRecord(
                obj["rendererId"]?.Value<int>() ?? 0,
                obj["slotIndex"]?.Value<int>() ?? 0,
                ObjectRef.FromJson(obj["beforeRef"] as JObject),
                ObjectRef.FromJson(obj["agentRef"] as JObject),
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var renderer = ResolveByInstanceId(_rendererId) as Renderer;
                if (renderer == null)
                {
                    context.AddSkipped("material_slot", _targetPath, "renderer_deleted_by_user");
                    return;
                }
                var slots = renderer.sharedMaterials;
                if (_slotIndex < 0 || _slotIndex >= slots.Length)
                {
                    context.AddSkipped("material_slot", _targetPath, "slot_index_out_of_range");
                    return;
                }
                var agentWrittenMaterial = _agentWrittenMaterialRef.Resolve<Material>();
                var beforeMaterial = _beforeMaterialRef.Resolve<Material>();
                if (slots[_slotIndex] != agentWrittenMaterial)
                {
                    context.AddSkipped("material_slot", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["slotIndex"] = _slotIndex,
                        ["agentWrittenMaterial"] = agentWrittenMaterial != null ? agentWrittenMaterial.name : null,
                        ["currentMaterial"] = slots[_slotIndex] != null ? slots[_slotIndex].name : null
                    });
                    return;
                }
                Undo.RegisterCompleteObjectUndo(renderer, "Rollback Renderer Material Slot");
                slots[_slotIndex] = beforeMaterial;
                renderer.sharedMaterials = slots;
                EditorUtility.SetDirty(renderer);
                context.TouchedScenes.Add(renderer.gameObject.scene);
                context.AddReverted("material_slot", _targetPath, $"Restored material slot {_slotIndex}.");
            }
        }

        private sealed class SkinnedMeshBoneRecord : MutationRecord
        {
            private readonly int _rendererId;
            private readonly int _boneIndex;
            private readonly int _beforeBoneId;
            private readonly int _agentWrittenBoneId;
            private readonly string _targetPath;

            public SkinnedMeshBoneRecord(
                SkinnedMeshRenderer renderer,
                int boneIndex,
                Transform beforeBone,
                Transform agentWrittenBone)
                : this(
                    renderer.GetInstanceID(),
                    boneIndex,
                    beforeBone != null ? beforeBone.GetInstanceID() : 0,
                    agentWrittenBone != null ? agentWrittenBone.GetInstanceID() : 0,
                    $"{ComponentCrudCore.GetHierarchyPath(renderer.transform)}.bones[{boneIndex}]")
            {
            }

            private SkinnedMeshBoneRecord(int rendererId, int boneIndex, int beforeBoneId, int agentWrittenBoneId, string targetPath)
            {
                _rendererId = rendererId;
                _boneIndex = boneIndex;
                _beforeBoneId = beforeBoneId;
                _agentWrittenBoneId = agentWrittenBoneId;
                _targetPath = targetPath ?? string.Empty;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "mesh_bone",
                ["rendererId"] = _rendererId,
                ["boneIndex"] = _boneIndex,
                ["beforeBoneId"] = _beforeBoneId,
                ["agentBoneId"] = _agentWrittenBoneId,
                ["targetPath"] = _targetPath
            };

            public new static SkinnedMeshBoneRecord FromJson(JObject obj) => new SkinnedMeshBoneRecord(
                obj["rendererId"]?.Value<int>() ?? 0,
                obj["boneIndex"]?.Value<int>() ?? 0,
                obj["beforeBoneId"]?.Value<int>() ?? 0,
                obj["agentBoneId"]?.Value<int>() ?? 0,
                obj["targetPath"]?.Value<string>() ?? string.Empty);

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var renderer = ResolveByInstanceId(_rendererId) as SkinnedMeshRenderer;
                if (renderer == null)
                {
                    context.AddSkipped("skinned_mesh_bone", _targetPath, "renderer_deleted_by_user");
                    return;
                }
                var bones = renderer.bones;
                if (_boneIndex < 0 || _boneIndex >= bones.Length)
                {
                    context.AddSkipped("skinned_mesh_bone", _targetPath, "bone_index_out_of_range");
                    return;
                }
                var agentWrittenBone = _agentWrittenBoneId != 0 ? ResolveByInstanceId(_agentWrittenBoneId) as Transform : null;
                var beforeBone = _beforeBoneId != 0 ? ResolveByInstanceId(_beforeBoneId) as Transform : null;
                if (bones[_boneIndex] != agentWrittenBone)
                {
                    context.AddSkipped("skinned_mesh_bone", _targetPath, "field_modified_by_user");
                    return;
                }
                Undo.RecordObject(renderer, "Rollback SkinnedMesh Bone");
                bones[_boneIndex] = beforeBone;
                renderer.bones = bones;
                EditorUtility.SetDirty(renderer);
                context.TouchedScenes.Add(renderer.gameObject.scene);
                context.AddReverted("skinned_mesh_bone", _targetPath, $"Restored bone slot {_boneIndex}.");
            }
        }

        private sealed class ComponentSerializedDiffRecord : MutationRecord
        {
            private sealed class LeafDiff
            {
                public string PropertyPath;
                public SerializedLeafValue Before;
                public SerializedLeafValue AgentWritten;
            }

            private sealed class ArrayDiff
            {
                public string PropertyPath;
                public SerializedArrayValue Before;
                public SerializedArrayValue AgentWritten;
            }

            private readonly int _targetId;
            private readonly string _targetPath;
            private readonly List<LeafDiff> _leafDiffs;
            private readonly List<ArrayDiff> _arrayDiffs;

            public bool HasChanges => _leafDiffs.Count > 0 || _arrayDiffs.Count > 0;

            private ComponentSerializedDiffRecord(
                int targetId,
                string targetPath,
                List<LeafDiff> leafDiffs,
                List<ArrayDiff> arrayDiffs)
            {
                _targetId = targetId;
                _targetPath = targetPath ?? string.Empty;
                _leafDiffs = leafDiffs;
                _arrayDiffs = arrayDiffs;
            }

            public static ComponentSerializedDiffRecord Build(
                Component target,
                SerializedStateSnapshot before,
                SerializedStateSnapshot after)
            {
                var leafDiffs = new List<LeafDiff>();
                var arrayDiffs = new List<ArrayDiff>();

                foreach (var pair in after.Leaves)
                {
                    before.Leaves.TryGetValue(pair.Key, out var beforeLeaf);
                    if (beforeLeaf != null && !SerializedLeafValue.AreEqual(beforeLeaf, pair.Value))
                    {
                        leafDiffs.Add(new LeafDiff
                        {
                            PropertyPath = pair.Key,
                            Before = beforeLeaf,
                            AgentWritten = pair.Value
                        });
                    }
                }
                foreach (var pair in after.Arrays)
                {
                    before.Arrays.TryGetValue(pair.Key, out var beforeArray);
                    if (beforeArray != null && !SerializedArrayValue.AreEqual(beforeArray, pair.Value))
                    {
                        arrayDiffs.Add(new ArrayDiff
                        {
                            PropertyPath = pair.Key,
                            Before = beforeArray,
                            AgentWritten = pair.Value
                        });
                    }
                }
                return new ComponentSerializedDiffRecord(
                    target.GetInstanceID(),
                    ComponentCrudCore.GetHierarchyPath(target.transform) + "#" + target.GetType().Name,
                    leafDiffs,
                    arrayDiffs);
            }

            public override JObject ToJson()
            {
                var lArr = new JArray();
                foreach (var d in _leafDiffs)
                {
                    lArr.Add(new JObject { ["p"] = d.PropertyPath, ["b"] = d.Before.ToJson(), ["a"] = d.AgentWritten.ToJson() });
                }
                var aArr = new JArray();
                foreach (var d in _arrayDiffs)
                {
                    aArr.Add(new JObject { ["p"] = d.PropertyPath, ["b"] = d.Before.ToJson(), ["a"] = d.AgentWritten.ToJson() });
                }
                return new JObject
                {
                    ["kind"] = "comp_diff",
                    ["targetId"] = _targetId,
                    ["targetPath"] = _targetPath,
                    ["leaves"] = lArr,
                    ["arrays"] = aArr
                };
            }

            public new static ComponentSerializedDiffRecord FromJson(JObject obj)
            {
                var leafDiffs = new List<LeafDiff>();
                if (obj["leaves"] is JArray lArr)
                {
                    foreach (var d in lArr.OfType<JObject>())
                    {
                        leafDiffs.Add(new LeafDiff
                        {
                            PropertyPath = d["p"]?.Value<string>() ?? string.Empty,
                            Before = SerializedLeafValue.FromJson(d["b"] as JObject),
                            AgentWritten = SerializedLeafValue.FromJson(d["a"] as JObject)
                        });
                    }
                }
                var arrayDiffs = new List<ArrayDiff>();
                if (obj["arrays"] is JArray aArr)
                {
                    foreach (var d in aArr.OfType<JObject>())
                    {
                        arrayDiffs.Add(new ArrayDiff
                        {
                            PropertyPath = d["p"]?.Value<string>() ?? string.Empty,
                            Before = SerializedArrayValue.FromJson(d["b"] as JObject),
                            AgentWritten = SerializedArrayValue.FromJson(d["a"] as JObject)
                        });
                    }
                }
                return new ComponentSerializedDiffRecord(
                    obj["targetId"]?.Value<int>() ?? 0,
                    obj["targetPath"]?.Value<string>() ?? string.Empty,
                    leafDiffs,
                    arrayDiffs);
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                var target = ResolveByInstanceId(_targetId) as Component;
                if (target == null)
                {
                    context.AddSkipped("component_fields", _targetPath, "component_deleted_by_user");
                    return;
                }
                var anyApplied = false;
                Undo.RecordObject(target, "Rollback Component Fields");
                using (var serialized = new SerializedObject(target))
                {
                    serialized.UpdateIfRequiredOrScript();

                    foreach (var diff in _arrayDiffs)
                    {
                        var prop = serialized.FindProperty(diff.PropertyPath);
                        if (prop == null || !prop.isArray || prop.propertyType == SerializedPropertyType.String)
                        {
                            context.AddSkipped("component_field", _targetPath + "." + diff.PropertyPath, "property_unavailable");
                            continue;
                        }
                        var current = SerializedArrayValue.Read(prop);
                        if (!SerializedArrayValue.AreEqual(current, diff.AgentWritten))
                        {
                            context.AddSkipped("component_field", _targetPath + "." + diff.PropertyPath, "field_modified_by_user");
                            continue;
                        }
                        diff.Before.Write(serialized, prop, recordUndo: true);
                        anyApplied = true;
                        context.AddReverted("component_field", _targetPath + "." + diff.PropertyPath, "Restored array field.");
                    }

                    foreach (var diff in _leafDiffs)
                    {
                        var prop = serialized.FindProperty(diff.PropertyPath);
                        if (prop == null || !SerializedLeafValue.IsSupportedLeaf(prop.propertyType))
                        {
                            context.AddSkipped("component_field", _targetPath + "." + diff.PropertyPath, "property_unavailable");
                            continue;
                        }
                        var current = SerializedLeafValue.Read(prop);
                        if (!SerializedLeafValue.AreEqual(current, diff.AgentWritten))
                        {
                            context.AddSkipped("component_field", _targetPath + "." + diff.PropertyPath, "field_modified_by_user");
                            continue;
                        }
                        diff.Before.Write(prop);
                        anyApplied = true;
                        context.AddReverted("component_field", _targetPath + "." + diff.PropertyPath, "Restored field value.");
                    }

                    if (anyApplied)
                    {
                        serialized.ApplyModifiedProperties();
                        ComponentCrudCore.RecordPropertyPrefabOverride(target);
                        EditorUtility.SetDirty(target);
                        EditorUtility.SetDirty(target.gameObject);
                        context.TouchedScenes.Add(target.gameObject.scene);
                    }
                }
            }
        }

        private sealed class UnpackedPrefabRecord : MutationRecord
        {
            private readonly StructuralSnapshotHandle _snapshot;
            private readonly int _unpackedTargetId;
            private readonly int _beforeParentId;
            private readonly int _beforeSiblingIndex;
            private readonly string _beforeName;
            private readonly bool _beforeActiveSelf;
            private readonly Vector3 _beforeLocalPos;
            private readonly Quaternion _beforeLocalRot;
            private readonly Vector3 _beforeLocalScale;
            private readonly string _targetPath;
            private readonly SubtreeBaseline _postUnpackBaseline;

            public UnpackedPrefabRecord(
                StructuralSnapshotHandle snapshot,
                GameObject unpackedTarget,
                Transform beforeParent,
                int beforeSiblingIndex,
                string beforeName,
                bool beforeActiveSelf,
                Vector3 beforeLocalPos,
                Quaternion beforeLocalRot,
                Vector3 beforeLocalScale)
                : this(
                    snapshot,
                    unpackedTarget.GetInstanceID(),
                    beforeParent != null ? beforeParent.GetInstanceID() : 0,
                    beforeSiblingIndex,
                    beforeName,
                    beforeActiveSelf,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale,
                    ComponentCrudCore.GetHierarchyPath(unpackedTarget.transform),
                    SubtreeBaseline.Capture(unpackedTarget))
            {
            }

            private UnpackedPrefabRecord(
                StructuralSnapshotHandle snapshot,
                int unpackedTargetId,
                int beforeParentId,
                int beforeSiblingIndex,
                string beforeName,
                bool beforeActiveSelf,
                Vector3 beforeLocalPos,
                Quaternion beforeLocalRot,
                Vector3 beforeLocalScale,
                string targetPath,
                SubtreeBaseline postUnpackBaseline)
            {
                _snapshot = snapshot;
                _unpackedTargetId = unpackedTargetId;
                _beforeParentId = beforeParentId;
                _beforeSiblingIndex = beforeSiblingIndex;
                _beforeName = beforeName ?? string.Empty;
                _beforeActiveSelf = beforeActiveSelf;
                _beforeLocalPos = beforeLocalPos;
                _beforeLocalRot = beforeLocalRot;
                _beforeLocalScale = beforeLocalScale;
                _targetPath = targetPath ?? string.Empty;
                _postUnpackBaseline = postUnpackBaseline;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "unpack_prefab",
                ["snapshot"] = _snapshot?.ToJson(),
                ["targetId"] = _unpackedTargetId,
                ["beforeParentId"] = _beforeParentId,
                ["beforeSibling"] = _beforeSiblingIndex,
                ["beforeName"] = _beforeName,
                ["active"] = _beforeActiveSelf,
                ["pos"] = WriteVec3(_beforeLocalPos),
                ["rot"] = WriteQuat(_beforeLocalRot),
                ["scale"] = WriteVec3(_beforeLocalScale),
                ["targetPath"] = _targetPath,
                ["baseline"] = _postUnpackBaseline?.ToJson()
            };

            public new static UnpackedPrefabRecord FromJson(JObject obj) => new UnpackedPrefabRecord(
                StructuralSnapshotHandle.FromJson(obj["snapshot"] as JObject),
                obj["targetId"]?.Value<int>() ?? 0,
                obj["beforeParentId"]?.Value<int>() ?? 0,
                obj["beforeSibling"]?.Value<int>() ?? 0,
                obj["beforeName"]?.Value<string>() ?? string.Empty,
                obj["active"]?.Value<bool>() ?? true,
                ReadVec3(obj["pos"]),
                ReadQuat(obj["rot"]),
                ReadVec3(obj["scale"]),
                obj["targetPath"]?.Value<string>() ?? string.Empty,
                SubtreeBaseline.FromJson(obj["baseline"] as JObject));

            public override int LiveSnapshotCount => _snapshot != null && _snapshot.IsLive ? 1 : 0;

            public override bool HasRequiredLiveSnapshots(out string reason)
            {
                if (_snapshot == null || !_snapshot.IsLive)
                {
                    reason = $"Prefab 解包 '{_targetPath}' 的内存快照已失效";
                    return false;
                }
                if (string.IsNullOrEmpty(_snapshot.PrefabAssetPath)
                    || !(AssetDatabase.LoadMainAssetAtPath(_snapshot.PrefabAssetPath) is GameObject))
                {
                    reason = $"Prefab 解包 '{_targetPath}' 对应的原 Prefab 资产已不可用";
                    return false;
                }
                reason = string.Empty;
                return true;
            }

            public override void DisposeSnapshots()
            {
                _snapshot?.DestroyClone();
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (context.UserProtectedPaths.Contains(_targetPath))
                {
                    context.AddSkipped("unpacked_prefab", _targetPath, "preserved_due_to_later_user_edits");
                    return;
                }

                GameObject current = null;
                if (context.BatchRestoredPaths.Contains(_targetPath)
                    && context.BatchRestoredTargets.TryGetValue(_targetPath, out var chainedTarget)
                    && chainedTarget != null)
                {
                    current = chainedTarget;
                }
                else
                {
                    current = ResolveByInstanceId(_unpackedTargetId) as GameObject;
                }

                if (current == null)
                {
                    context.AddSkipped("unpacked_prefab", _targetPath, "object_deleted_by_user");
                    return;
                }

                if (!context.BatchRestoredPaths.Contains(_targetPath))
                {
                    var modifications = _postUnpackBaseline.FindUserModifications(current);
                    if (modifications.Count > 0)
                    {
                        context.UserProtectedPaths.Add(_targetPath);
                        context.AddSkipped("unpacked_prefab", _targetPath, "user_modified_unpacked_prefab", new JObject
                        {
                            ["userAdditionsOrEdits"] = new JArray(modifications.Take(20).ToArray())
                        });
                        return;
                    }
                }

                var beforeParent = _beforeParentId != 0 ? ResolveByInstanceId(_beforeParentId) as Transform : null;
                var prefabAsset = AssetDatabase.LoadMainAssetAtPath(_snapshot.PrefabAssetPath) as GameObject;
                var targetScene = current.scene;
                var restored = PrefabUtility.InstantiatePrefab(prefabAsset, targetScene) as GameObject;
                if (restored == null)
                {
                    context.AddSkipped("unpacked_prefab", _targetPath, "unity_refused_prefab_reinstantiate");
                    return;
                }
                if (_snapshot.PrefabModifications != null && _snapshot.PrefabModifications.Length > 0)
                {
                    PrefabUtility.SetPropertyModifications(restored, _snapshot.PrefabModifications);
                }
                restored.transform.SetParent(beforeParent, false);
                restored.name = _beforeName;
                restored.transform.localPosition = _beforeLocalPos;
                restored.transform.localRotation = _beforeLocalRot;
                restored.transform.localScale = _beforeLocalScale;
                restored.SetActive(_beforeActiveSelf);
                var siblingCount = beforeParent != null ? beforeParent.childCount : targetScene.rootCount;
                restored.transform.SetSiblingIndex(Mathf.Clamp(_beforeSiblingIndex, 0, Math.Max(0, siblingCount - 1)));
                Undo.RegisterCreatedObjectUndo(restored, "VRCForge: Restore Pre-Unpack Prefab");
                Undo.DestroyObjectImmediate(current);
                EditorUtility.SetDirty(restored);
                context.TouchedScenes.Add(restored.scene);
                context.BatchRestoredPaths.Add(_targetPath);
                context.BatchRestoredTargets[_targetPath] = restored;
                context.AddReverted("unpacked_prefab", _targetPath, "Restored prefab instance link prior to unpack.");
            }
        }

        private sealed class HierarchySubtreeSnapshotRecord : MutationRecord
        {
            private readonly StructuralSnapshotHandle _snapshot;
            private readonly int _targetId;
            private readonly int _beforeParentId;
            private readonly int _beforeSiblingIndex;
            private readonly string _beforeName;
            private readonly bool _beforeActiveSelf;
            private readonly Vector3 _beforeLocalPos;
            private readonly Quaternion _beforeLocalRot;
            private readonly Vector3 _beforeLocalScale;
            private readonly string _targetPath;
            private readonly SubtreeBaseline _postBaseline;

            public HierarchySubtreeSnapshotRecord(
                StructuralSnapshotHandle snapshot,
                GameObject target,
                Transform beforeParent,
                int beforeSiblingIndex,
                string beforeName,
                bool beforeActiveSelf,
                Vector3 beforeLocalPos,
                Quaternion beforeLocalRot,
                Vector3 beforeLocalScale)
                : this(
                    snapshot,
                    target.GetInstanceID(),
                    beforeParent != null ? beforeParent.GetInstanceID() : 0,
                    beforeSiblingIndex,
                    beforeName,
                    beforeActiveSelf,
                    beforeLocalPos,
                    beforeLocalRot,
                    beforeLocalScale,
                    ComponentCrudCore.GetHierarchyPath(target.transform),
                    SubtreeBaseline.Capture(target))
            {
            }

            private HierarchySubtreeSnapshotRecord(
                StructuralSnapshotHandle snapshot,
                int targetId,
                int beforeParentId,
                int beforeSiblingIndex,
                string beforeName,
                bool beforeActiveSelf,
                Vector3 beforeLocalPos,
                Quaternion beforeLocalRot,
                Vector3 beforeLocalScale,
                string targetPath,
                SubtreeBaseline postBaseline)
            {
                _snapshot = snapshot;
                _targetId = targetId;
                _beforeParentId = beforeParentId;
                _beforeSiblingIndex = beforeSiblingIndex;
                _beforeName = beforeName ?? string.Empty;
                _beforeActiveSelf = beforeActiveSelf;
                _beforeLocalPos = beforeLocalPos;
                _beforeLocalRot = beforeLocalRot;
                _beforeLocalScale = beforeLocalScale;
                _targetPath = targetPath ?? string.Empty;
                _postBaseline = postBaseline;
            }

            public override JObject ToJson() => new JObject
            {
                ["kind"] = "subtree_snap",
                ["snapshot"] = _snapshot?.ToJson(),
                ["targetId"] = _targetId,
                ["beforeParentId"] = _beforeParentId,
                ["beforeSibling"] = _beforeSiblingIndex,
                ["beforeName"] = _beforeName,
                ["active"] = _beforeActiveSelf,
                ["pos"] = WriteVec3(_beforeLocalPos),
                ["rot"] = WriteQuat(_beforeLocalRot),
                ["scale"] = WriteVec3(_beforeLocalScale),
                ["targetPath"] = _targetPath,
                ["baseline"] = _postBaseline?.ToJson()
            };

            public new static HierarchySubtreeSnapshotRecord FromJson(JObject obj) => new HierarchySubtreeSnapshotRecord(
                StructuralSnapshotHandle.FromJson(obj["snapshot"] as JObject),
                obj["targetId"]?.Value<int>() ?? 0,
                obj["beforeParentId"]?.Value<int>() ?? 0,
                obj["beforeSibling"]?.Value<int>() ?? 0,
                obj["beforeName"]?.Value<string>() ?? string.Empty,
                obj["active"]?.Value<bool>() ?? true,
                ReadVec3(obj["pos"]),
                ReadQuat(obj["rot"]),
                ReadVec3(obj["scale"]),
                obj["targetPath"]?.Value<string>() ?? string.Empty,
                SubtreeBaseline.FromJson(obj["baseline"] as JObject));

            public override int LiveSnapshotCount => _snapshot != null && _snapshot.IsLive ? 1 : 0;

            public override bool HasRequiredLiveSnapshots(out string reason)
            {
                if (_snapshot == null || !_snapshot.IsLive)
                {
                    reason = $"层级结构改动 '{_targetPath}' 的内存快照已失效";
                    return false;
                }
                reason = string.Empty;
                return true;
            }

            public override void DisposeSnapshots()
            {
                _snapshot?.DestroyClone();
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (context.UserProtectedPaths.Contains(_targetPath))
                {
                    context.AddSkipped("hierarchy_subtree", _targetPath, "preserved_due_to_later_user_edits");
                    return;
                }
                var target = ResolveByInstanceId(_targetId) as GameObject;
                if (target == null)
                {
                    context.AddSkipped("hierarchy_subtree", _targetPath, "object_deleted_by_user");
                    return;
                }
                var modifications = _postBaseline.FindUserModifications(target);
                if (modifications.Count > 0)
                {
                    context.UserProtectedPaths.Add(_targetPath);
                    context.AddSkipped("hierarchy_subtree", _targetPath, "user_modified_subtree", new JObject
                    {
                        ["userAdditionsOrEdits"] = new JArray(modifications.Take(20).ToArray())
                    });
                    return;
                }

                var beforeParent = _beforeParentId != 0 ? ResolveByInstanceId(_beforeParentId) as Transform : null;
                var targetScene = target.scene;
                GameObject restored = null;
                if (!string.IsNullOrEmpty(_snapshot.PrefabAssetPath) && !_snapshot.HasAddedSubObjectsOrComponents)
                {
                    var prefabAsset = AssetDatabase.LoadMainAssetAtPath(_snapshot.PrefabAssetPath) as GameObject;
                    if (prefabAsset != null)
                    {
                        restored = PrefabUtility.InstantiatePrefab(prefabAsset, targetScene) as GameObject;
                        if (restored != null && _snapshot.PrefabModifications != null && _snapshot.PrefabModifications.Length > 0)
                        {
                            PrefabUtility.SetPropertyModifications(restored, _snapshot.PrefabModifications);
                        }
                    }
                }
                if (restored == null)
                {
                    restored = UnityEngine.Object.Instantiate(_snapshot.Clone);
                    SetHideFlagsRecursive(restored, HideFlags.None);
                    if (restored.scene != targetScene && targetScene.IsValid() && targetScene.isLoaded)
                    {
                        SceneManager.MoveGameObjectToScene(restored, targetScene);
                    }
                }

                restored.transform.SetParent(beforeParent, false);
                restored.name = _beforeName;
                restored.transform.localPosition = _beforeLocalPos;
                restored.transform.localRotation = _beforeLocalRot;
                restored.transform.localScale = _beforeLocalScale;
                restored.SetActive(_beforeActiveSelf);
                var siblingCount = beforeParent != null ? beforeParent.childCount : targetScene.rootCount;
                restored.transform.SetSiblingIndex(Mathf.Clamp(_beforeSiblingIndex, 0, Math.Max(0, siblingCount - 1)));
                Undo.RegisterCreatedObjectUndo(restored, "VRCForge: Restore Pre-Operation Subtree");
                Undo.DestroyObjectImmediate(target);
                EditorUtility.SetDirty(restored);
                context.TouchedScenes.Add(restored.scene);
                context.BatchRestoredPaths.Add(_targetPath);
                context.BatchRestoredTargets[_targetPath] = restored;
                context.AddReverted("hierarchy_subtree", _targetPath, "Restored subtree hierarchy from HideAndDontSave snapshot.");
            }
        }
    }
}
