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
    /// Bounded, session-scoped in-memory mutation journal for precision scene rollback.
    /// Rollback inspects live fields before writing old values so later user edits are
    /// preserved and listed in the receipt, while structural mutations rely on
    /// HideAndDontSave clones cleaned up on consume, expiry, eviction, scene close,
    /// assembly reload, or editor quit.
    /// </summary>
    [InitializeOnLoad]
    public static class SceneMutationJournal
    {
        public const int MaxEntries = 32;
        public static readonly TimeSpan DefaultTtl = TimeSpan.FromMinutes(15);

        private static readonly string FallbackDomainInstanceId = "domain_" + Guid.NewGuid().ToString("N");
        private static readonly object JournalGate = new object();
        private static readonly List<JournalEntry> Entries = new List<JournalEntry>();
        private static readonly Dictionary<string, JournalEntry> EntryById =
            new Dictionary<string, JournalEntry>(StringComparer.Ordinal);

        private static readonly HashSet<string> SkippedRootSerializedProperties = new HashSet<string>(StringComparer.Ordinal)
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
            AssemblyReloadEvents.beforeAssemblyReload -= HandleBeforeDomainOrQuit;
            AssemblyReloadEvents.beforeAssemblyReload += HandleBeforeDomainOrQuit;
            EditorApplication.quitting -= HandleBeforeDomainOrQuit;
            EditorApplication.quitting += HandleBeforeDomainOrQuit;
            EditorSceneManager.sceneClosing -= HandleSceneClosing;
            EditorSceneManager.sceneClosing += HandleSceneClosing;
        }

        public static string EffectiveInstanceId
        {
            get
            {
                var coreId = VRCForgeMcpCoreServer.CurrentInstanceId;
                return !string.IsNullOrWhiteSpace(coreId) ? coreId.Trim() : FallbackDomainInstanceId;
            }
        }

        public static int ActiveSnapshotCount
        {
            get
            {
                lock (JournalGate)
                {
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
                    return Entries.Count;
                }
            }
        }

        public static void ClearAllSnapshots()
        {
            lock (JournalGate)
            {
                foreach (var entry in Entries)
                {
                    entry.DisposeSnapshots();
                }
                Entries.Clear();
                EntryById.Clear();
            }
        }

        public static void PruneExpired(DateTime? nowUtc = null)
        {
            var now = nowUtc ?? DateTime.UtcNow;
            lock (JournalGate)
            {
                for (var i = Entries.Count - 1; i >= 0; i--)
                {
                    var entry = Entries[i];
                    if (now > entry.ExpiresAtUtc)
                    {
                        entry.DisposeSnapshots();
                        EntryById.Remove(entry.JournalEntryId);
                        Entries.RemoveAt(i);
                    }
                }
            }
        }

        internal static void ExpireEntryForTesting(string journalEntryId)
        {
            if (string.IsNullOrWhiteSpace(journalEntryId))
            {
                return;
            }
            lock (JournalGate)
            {
                if (EntryById.TryGetValue(journalEntryId.Trim(), out var entry))
                {
                    entry.ExpiresAtUtc = DateTime.UtcNow.AddSeconds(-5);
                }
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
                if (EntryById.TryGetValue(journalEntryId.Trim(), out var entry))
                {
                    entry.DisposeSnapshots();
                }
            }
        }

        private static void HandleBeforeDomainOrQuit()
        {
            ClearAllSnapshots();
        }

        private static void HandleSceneClosing(Scene scene, bool removingScene)
        {
            lock (JournalGate)
            {
                foreach (var entry in Entries)
                {
                    if (entry.SceneHandle == scene.handle)
                    {
                        entry.SnapshotDisposedBySceneClose = true;
                        entry.DisposeSnapshots();
                    }
                }
            }
        }

        public sealed class StructuralSnapshotHandle : IDisposable
        {
            internal GameObject Clone;
            internal string PrefabAssetPath = string.Empty;
            internal string PrefabAssetGuid = string.Empty;
            internal PropertyModification[] PrefabModifications;
            internal bool HasAddedSubObjectsOrComponents;
            internal SerializedStateSnapshot ComponentSerializedState;
            internal string ComponentJson = string.Empty;
            internal bool Committed;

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
                if (Clone != null)
                {
                    try
                    {
                        UnityEngine.Object.DestroyImmediate(Clone);
                    }
                    catch
                    {
                        // Ignore cleanup exceptions on already-torn-down Unity objects.
                    }
                    Clone = null;
                }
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
            int expectedCountAfterRemove)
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
                new RemovedComponentRecord(host, snapshot, componentType, expectedCountAfterRemove));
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

        public static string RecordSkinnedMeshBone(
            string toolId,
            string operationName,
            Scene scene,
            SkinnedMeshRenderer renderer,
            int boneIndex,
            Transform beforeBone,
            Transform agentWrittenBone)
        {
            if (renderer == null || beforeBone == agentWrittenBone)
            {
                return string.Empty;
            }
            return CommitSingleRecord(
                toolId,
                operationName,
                scene,
                new SkinnedMeshBoneRecord(renderer, boneIndex, beforeBone, agentWrittenBone));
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
            snapshot.Committed = true;
            return CommitSingleRecord(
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
        }

        private static string CommitSingleRecord(string toolId, string operationName, Scene scene, MutationRecord record)
        {
            return CommitRecords(toolId, operationName, scene, new[] { record });
        }

        private static string CommitRecords(string toolId, string operationName, Scene scene, IEnumerable<MutationRecord> records)
        {
            PruneExpired();
            var id = "smj_" + Guid.NewGuid().ToString("N");
            var now = DateTime.UtcNow;
            var scenePath = scene.IsValid() ? (scene.path ?? string.Empty).Replace("\\", "/") : string.Empty;
            var sceneGuid = !string.IsNullOrEmpty(scenePath)
                ? AssetDatabase.AssetPathToGUID(scenePath)
                : (scene.IsValid() ? "untitled:" + scene.handle.ToString(CultureInfo.InvariantCulture) : string.Empty);

            var entry = new JournalEntry
            {
                JournalEntryId = id,
                CoreInstanceId = EffectiveInstanceId,
                ToolId = toolId ?? string.Empty,
                OperationName = string.IsNullOrWhiteSpace(operationName) ? "Scene Change" : operationName.Trim(),
                ScenePath = scenePath,
                SceneGuid = sceneGuid ?? string.Empty,
                SceneHandle = scene.IsValid() ? scene.handle : 0,
                CreatedAtUtc = now,
                ExpiresAtUtc = now + DefaultTtl
            };
            entry.Records.AddRange(records);

            lock (JournalGate)
            {
                while (Entries.Count >= MaxEntries)
                {
                    var oldest = Entries[0];
                    oldest.DisposeSnapshots();
                    EntryById.Remove(oldest.JournalEntryId);
                    Entries.RemoveAt(0);
                }
                Entries.Add(entry);
                EntryById[id] = entry;
            }
            return id;
        }

        // ------------------------------------------------------------------
        // Rollback Execution (Atomic Pre-Flight + Selective Writeback)
        // ------------------------------------------------------------------

        public static VRCForgeToolResult Rollback(
            IReadOnlyList<string> journalEntryIds,
            string expectedCoreInstanceId = "",
            string checkpointId = "")
        {
            if (journalEntryIds == null || journalEntryIds.Count == 0)
            {
                return RollbackFailed(
                    "scene_snapshot_lost",
                    "rollback_failed / 快照已丢失：未提供任何内存场景回滚记录 ID，未执行部分恢复。",
                    checkpointId,
                    Array.Empty<string>(),
                    expectedCoreInstanceId);
            }

            if (!string.IsNullOrWhiteSpace(expectedCoreInstanceId)
                && !string.Equals(expectedCoreInstanceId.Trim(), EffectiveInstanceId, StringComparison.Ordinal))
            {
                return RollbackFailed(
                    "scene_snapshot_lost",
                    "rollback_failed / 快照已丢失：Unity 已重启或发生域重载，内存快照已丢失，未执行部分恢复。",
                    checkpointId,
                    journalEntryIds,
                    expectedCoreInstanceId);
            }

            List<JournalEntry> orderedEntries;
            lock (JournalGate)
            {
                orderedEntries = new List<JournalEntry>(journalEntryIds.Count);
                foreach (var rawId in journalEntryIds)
                {
                    var id = (rawId ?? string.Empty).Trim();
                    if (string.IsNullOrEmpty(id) || !EntryById.TryGetValue(id, out var entry))
                    {
                        return RollbackFailed(
                            "scene_snapshot_lost",
                            "rollback_failed / 快照已丢失：找不到对应的内存场景回滚快照（Unity 可能已重启），未执行部分恢复。",
                            checkpointId,
                            journalEntryIds,
                            expectedCoreInstanceId);
                    }
                    if (entry.Consumed)
                    {
                        return RollbackFailed(
                            "scene_rollback_already_consumed",
                            "rollback_failed：该一次性场景回滚点已被使用，不能重复回滚。",
                            checkpointId,
                            journalEntryIds,
                            expectedCoreInstanceId,
                            snapshotLost: false);
                    }
                    if (DateTime.UtcNow > entry.ExpiresAtUtc)
                    {
                        entry.DisposeSnapshots();
                        EntryById.Remove(entry.JournalEntryId);
                        Entries.Remove(entry);
                        return RollbackFailed(
                            "scene_snapshot_expired",
                            "rollback_failed / 快照已丢失：场景回滚点已超过 15 分钟有效期并已清理，未执行部分恢复。",
                            checkpointId,
                            journalEntryIds,
                            expectedCoreInstanceId);
                    }
                    if (entry.SnapshotDisposedBySceneClose)
                    {
                        return RollbackFailed(
                            "scene_snapshot_lost",
                            "rollback_failed / 快照已丢失：目标场景在回滚前已关闭，内存快照已释放，未执行部分恢复。",
                            checkpointId,
                            journalEntryIds,
                            expectedCoreInstanceId);
                    }
                    foreach (var record in entry.Records)
                    {
                        if (!record.HasRequiredLiveSnapshots(out var lostReason))
                        {
                            return RollbackFailed(
                                "scene_snapshot_lost",
                                $"rollback_failed / 快照已丢失：{lostReason}，未执行部分恢复。",
                                checkpointId,
                                journalEntryIds,
                                expectedCoreInstanceId);
                        }
                    }
                    if (!orderedEntries.Contains(entry))
                    {
                        orderedEntries.Add(entry);
                    }
                }
            }
            PruneExpired();

            var targetScenes = new HashSet<Scene>();
            foreach (var entry in orderedEntries)
            {
                var liveScene = FindScene(entry.SceneHandle, entry.ScenePath);
                if (!liveScene.IsValid() || !liveScene.isLoaded)
                {
                    return RollbackFailed(
                        "scene_snapshot_lost",
                        "rollback_failed / 快照已丢失：目标场景未加载，无法执行内存回滚。",
                        checkpointId,
                        journalEntryIds,
                        expectedCoreInstanceId);
                }
                targetScenes.Add(liveScene);
            }

            var context = new RollbackExecutionContext(targetScenes.FirstOrDefault());
            var primaryOp = orderedEntries[orderedEntries.Count - 1].OperationName;
            var undoGroupName = $"VRCForge: Rollback {primaryOp}";

            Undo.IncrementCurrentGroup();
            var undoGroup = Undo.GetCurrentGroup();
            Undo.SetCurrentGroupName(undoGroupName);

            for (var e = orderedEntries.Count - 1; e >= 0; e--)
            {
                var entry = orderedEntries[e];
                for (var r = entry.Records.Count - 1; r >= 0; r--)
                {
                    entry.Records[r].ApplyRollback(context);
                }
            }

            Undo.FlushUndoRecordObjects();
            if (context.RevertedItems.Count > 0)
            {
                foreach (var scene in context.TouchedScenes.Concat(targetScenes).Where(s => s.IsValid() && s.isLoaded).Distinct())
                {
                    EditorSceneManager.MarkSceneDirty(scene);
                }
            }
            Undo.CollapseUndoOperations(undoGroup);

            lock (JournalGate)
            {
                foreach (var entry in orderedEntries)
                {
                    entry.Consumed = true;
                    entry.DisposeSnapshots();
                }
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
                coreInstanceId = EffectiveInstanceId,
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
            return VRCForgeToolResult.Completed(summary, payload);
        }

        private static VRCForgeToolResult RollbackFailed(
            string errorCode,
            string message,
            string checkpointId,
            IReadOnlyList<string> journalEntryIds,
            string expectedCoreInstanceId,
            bool snapshotLost = true)
        {
            return VRCForgeToolResult.FailedWithCode(
                errorCode,
                message,
                new
                {
                    ok = false,
                    phase = "rollback_scene",
                    status = "rollback_failed",
                    errorCode,
                    message,
                    snapshotLost,
                    partialRestore = false,
                    mutationStarted = false,
                    sceneSaved = false,
                    saved = false,
                    checkpointId = checkpointId ?? string.Empty,
                    journalEntryIds = (journalEntryIds ?? Array.Empty<string>()).ToArray(),
                    expectedCoreInstanceId = expectedCoreInstanceId ?? string.Empty,
                    actualCoreInstanceId = EffectiveInstanceId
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

        // ------------------------------------------------------------------
        // Supporting Data Structures & Subtree Baseline
        // ------------------------------------------------------------------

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
            public string CoreInstanceId = string.Empty;
            public string ToolId = string.Empty;
            public string OperationName = string.Empty;
            public string ScenePath = string.Empty;
            public string SceneGuid = string.Empty;
            public int SceneHandle;
            public DateTime CreatedAtUtc;
            public DateTime ExpiresAtUtc;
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
        }

        private sealed class RollbackExecutionContext
        {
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
                public Transform Parent;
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
                        Parent = t.parent,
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
                    if (t.parent != expectedTransform.Parent)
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
                    if (iter.propertyType == SerializedPropertyType.ArraySize)
                    {
                        leaves.Add(new KeyValuePair<string, SerializedLeafValue>(
                            iter.propertyPath, SerializedLeafValue.Read(iter)));
                    }
                    else if (SerializedLeafValue.IsSupportedLeaf(iter.propertyType))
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
                    if (!string.Equals(a.ElementLeaves[i].Key, b.ElementLeaves[i].Key, StringComparison.Ordinal))
                    {
                        return false;
                    }
                    if (!SerializedLeafValue.AreEqual(a.ElementLeaves[i].Value, b.ElementLeaves[i].Value))
                    {
                        return false;
                    }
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
                    if (child == null)
                    {
                        continue;
                    }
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
            public UnityEngine.Object ObjectValue;
            public Keyframe[] CurveKeys;
            public WrapMode CurvePreWrap;
            public WrapMode CurvePostWrap;
            public GradientColorKey[] GradientColors;
            public GradientAlphaKey[] GradientAlphas;
            public GradientMode GradientMode;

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
                    case SerializedPropertyType.Boolean:
                        v.BoolValue = prop.boolValue;
                        break;
                    case SerializedPropertyType.Integer:
                        if (v.RawNumericType == "long" || v.RawNumericType == "ulong") v.LongValue = prop.longValue;
                        else v.IntValue = prop.intValue;
                        break;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character:
                        v.IntValue = prop.intValue;
                        break;
                    case SerializedPropertyType.Enum:
                        v.IntValue = prop.enumValueIndex;
                        break;
                    case SerializedPropertyType.Float:
                        if (v.RawNumericType == "double") v.DoubleValue = prop.doubleValue;
                        else v.FloatValue = prop.floatValue;
                        break;
                    case SerializedPropertyType.String:
                        v.StringValue = prop.stringValue;
                        break;
                    case SerializedPropertyType.Color:
                        v.ColorValue = prop.colorValue;
                        break;
                    case SerializedPropertyType.Vector2:
                        v.Vector2Value = prop.vector2Value;
                        break;
                    case SerializedPropertyType.Vector3:
                        v.Vector3Value = prop.vector3Value;
                        break;
                    case SerializedPropertyType.Vector4:
                        v.Vector4Value = prop.vector4Value;
                        break;
                    case SerializedPropertyType.Quaternion:
                        v.QuaternionValue = prop.quaternionValue;
                        break;
                    case SerializedPropertyType.Rect:
                        v.RectValue = prop.rectValue;
                        break;
                    case SerializedPropertyType.Bounds:
                        v.BoundsValue = prop.boundsValue;
                        break;
                    case SerializedPropertyType.Vector2Int:
                        v.Vector2IntValue = prop.vector2IntValue;
                        break;
                    case SerializedPropertyType.Vector3Int:
                        v.Vector3IntValue = prop.vector3IntValue;
                        break;
                    case SerializedPropertyType.RectInt:
                        v.RectIntValue = prop.rectIntValue;
                        break;
                    case SerializedPropertyType.BoundsInt:
                        v.BoundsIntValue = prop.boundsIntValue;
                        break;
                    case SerializedPropertyType.ObjectReference:
                        v.ObjectValue = prop.objectReferenceValue;
                        break;
                    case SerializedPropertyType.ExposedReference:
                        v.ObjectValue = prop.exposedReferenceValue;
                        break;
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
                    case SerializedPropertyType.Boolean:
                        prop.boolValue = BoolValue;
                        break;
                    case SerializedPropertyType.Integer:
                        if (RawNumericType == "long" || RawNumericType == "ulong") prop.longValue = LongValue;
                        else prop.intValue = IntValue;
                        break;
                    case SerializedPropertyType.ArraySize:
                    case SerializedPropertyType.LayerMask:
                    case SerializedPropertyType.Character:
                        prop.intValue = IntValue;
                        break;
                    case SerializedPropertyType.Enum:
                        prop.enumValueIndex = IntValue;
                        break;
                    case SerializedPropertyType.Float:
                        if (RawNumericType == "double") prop.doubleValue = DoubleValue;
                        else prop.floatValue = FloatValue;
                        break;
                    case SerializedPropertyType.String:
                        prop.stringValue = StringValue;
                        break;
                    case SerializedPropertyType.Color:
                        prop.colorValue = ColorValue;
                        break;
                    case SerializedPropertyType.Vector2:
                        prop.vector2Value = Vector2Value;
                        break;
                    case SerializedPropertyType.Vector3:
                        prop.vector3Value = Vector3Value;
                        break;
                    case SerializedPropertyType.Vector4:
                        prop.vector4Value = Vector4Value;
                        break;
                    case SerializedPropertyType.Quaternion:
                        prop.quaternionValue = QuaternionValue;
                        break;
                    case SerializedPropertyType.Rect:
                        prop.rectValue = RectValue;
                        break;
                    case SerializedPropertyType.Bounds:
                        prop.boundsValue = BoundsValue;
                        break;
                    case SerializedPropertyType.Vector2Int:
                        prop.vector2IntValue = Vector2IntValue;
                        break;
                    case SerializedPropertyType.Vector3Int:
                        prop.vector3IntValue = Vector3IntValue;
                        break;
                    case SerializedPropertyType.RectInt:
                        prop.rectIntValue = RectIntValue;
                        break;
                    case SerializedPropertyType.BoundsInt:
                        prop.boundsIntValue = BoundsIntValue;
                        break;
                    case SerializedPropertyType.ObjectReference:
                        prop.objectReferenceValue = ObjectValue;
                        break;
                    case SerializedPropertyType.ExposedReference:
                        prop.exposedReferenceValue = ObjectValue;
                        break;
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
                    case SerializedPropertyType.Enum:
                        return a.IntValue == b.IntValue;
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
                    case SerializedPropertyType.Vector3:
                        return VectorsApproxEqual(a.Vector3Value, b.Vector3Value);
                    case SerializedPropertyType.Vector4:
                        return Mathf.Abs(a.Vector4Value.x - b.Vector4Value.x) <= 1e-4f
                            && Mathf.Abs(a.Vector4Value.y - b.Vector4Value.y) <= 1e-4f
                            && Mathf.Abs(a.Vector4Value.z - b.Vector4Value.z) <= 1e-4f
                            && Mathf.Abs(a.Vector4Value.w - b.Vector4Value.w) <= 1e-4f;
                    case SerializedPropertyType.Quaternion:
                        return QuaternionsApproxEqual(a.QuaternionValue, b.QuaternionValue);
                    case SerializedPropertyType.Rect:
                        return a.RectValue.Equals(b.RectValue);
                    case SerializedPropertyType.Bounds:
                        return a.BoundsValue.Equals(b.BoundsValue);
                    case SerializedPropertyType.Vector2Int:
                        return a.Vector2IntValue.Equals(b.Vector2IntValue);
                    case SerializedPropertyType.Vector3Int:
                        return a.Vector3IntValue.Equals(b.Vector3IntValue);
                    case SerializedPropertyType.RectInt:
                        return a.RectIntValue.Equals(b.RectIntValue);
                    case SerializedPropertyType.BoundsInt:
                        return a.BoundsIntValue.Equals(b.BoundsIntValue);
                    case SerializedPropertyType.ObjectReference:
                    case SerializedPropertyType.ExposedReference:
                        return a.ObjectValue == b.ObjectValue;
                    case SerializedPropertyType.AnimationCurve:
                        return CurvesEqual(a, b);
                    case SerializedPropertyType.Gradient:
                        return GradientsEqual(a, b);
                    default:
                        return false;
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
        }

        // ------------------------------------------------------------------
        // Mutation Records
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
        }

        private sealed class CreatedGameObjectRecord : MutationRecord
        {
            private readonly GameObject _target;
            private readonly string _targetPath;
            private readonly SubtreeBaseline _baseline;

            public CreatedGameObjectRecord(GameObject target)
            {
                _target = target;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                _baseline = SubtreeBaseline.Capture(target);
            }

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
                    current = _target;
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
            private readonly Transform _originalParent;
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
            {
                _snapshot = snapshot;
                _originalParent = originalParent;
                _originalParentPath = originalParentPath ?? string.Empty;
                _originalSiblingIndex = originalSiblingIndex;
                _originalPath = originalPath ?? string.Empty;
                _originalName = originalName ?? string.Empty;
                _originalActiveSelf = originalActiveSelf;
                _originalLocalPos = originalLocalPos;
                _originalLocalRot = originalLocalRot;
                _originalLocalScale = originalLocalScale;
            }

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
                if (!string.IsNullOrEmpty(_originalParentPath) && _originalParent == null)
                {
                    context.AddSkipped("deleted_gameobject", _originalPath, "original_parent_deleted_by_user");
                    return;
                }

                var targetScene = _originalParent != null ? _originalParent.gameObject.scene : context.DefaultScene;
                var occupied = _originalParent != null
                    ? FindDirectChild(_originalParent, _originalName)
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

                restored.transform.SetParent(_originalParent, false);
                restored.name = _originalName;
                restored.transform.localPosition = _originalLocalPos;
                restored.transform.localRotation = _originalLocalRot;
                restored.transform.localScale = _originalLocalScale;
                restored.SetActive(_originalActiveSelf);
                var siblingCount = _originalParent != null ? _originalParent.childCount : targetScene.rootCount;
                restored.transform.SetSiblingIndex(Mathf.Clamp(_originalSiblingIndex, 0, Math.Max(0, siblingCount - 1)));
                Undo.RegisterCreatedObjectUndo(restored, "VRCForge: Restore Deleted GameObject");
                EditorUtility.SetDirty(restored);
                context.TouchedScenes.Add(restored.scene);
                context.AddReverted("deleted_gameobject", _originalPath, "Restored deleted GameObject from HideAndDontSave snapshot.");
            }
        }

        private sealed class GameObjectNameRecord : MutationRecord
        {
            private readonly GameObject _target;
            private readonly string _beforeName;
            private readonly string _agentWrittenName;
            private readonly string _targetPath;

            public GameObjectNameRecord(GameObject target, string beforeName, string agentWrittenName)
            {
                _target = target;
                _beforeName = beforeName;
                _agentWrittenName = agentWrittenName;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform);
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_target == null)
                {
                    context.AddSkipped("gameobject_name", _targetPath, "object_deleted_by_user");
                    return;
                }
                if (!string.Equals(_target.name, _agentWrittenName, StringComparison.Ordinal))
                {
                    context.AddSkipped("gameobject_name", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["field"] = "name",
                        ["beforeValue"] = _beforeName,
                        ["agentWrittenValue"] = _agentWrittenName,
                        ["currentValue"] = _target.name
                    });
                    return;
                }
                Undo.RecordObject(_target, "Rollback GameObject Name");
                _target.name = _beforeName;
                EditorUtility.SetDirty(_target);
                context.TouchedScenes.Add(_target.scene);
                context.AddReverted("gameobject_name", ComponentCrudCore.GetHierarchyPath(_target.transform), $"Restored name '{_agentWrittenName}' -> '{_beforeName}'.");
            }
        }

        private sealed class GameObjectActiveRecord : MutationRecord
        {
            private readonly GameObject _target;
            private readonly bool _beforeActive;
            private readonly bool _agentWrittenActive;
            private readonly string _targetPath;

            public GameObjectActiveRecord(GameObject target, bool beforeActive, bool agentWrittenActive)
            {
                _target = target;
                _beforeActive = beforeActive;
                _agentWrittenActive = agentWrittenActive;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform);
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_target == null)
                {
                    context.AddSkipped("gameobject_active", _targetPath, "object_deleted_by_user");
                    return;
                }
                if (_target.activeSelf != _agentWrittenActive)
                {
                    context.AddSkipped("gameobject_active", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["field"] = "activeSelf",
                        ["beforeValue"] = _beforeActive,
                        ["agentWrittenValue"] = _agentWrittenActive,
                        ["currentValue"] = _target.activeSelf
                    });
                    return;
                }
                Undo.RecordObject(_target, "Rollback GameObject Active");
                _target.SetActive(_beforeActive);
                EditorUtility.SetDirty(_target);
                context.TouchedScenes.Add(_target.scene);
                context.AddReverted("gameobject_active", _targetPath, $"Restored activeSelf {_agentWrittenActive} -> {_beforeActive}.");
            }
        }

        private sealed class GameObjectParentRecord : MutationRecord
        {
            private readonly GameObject _target;
            private readonly Transform _beforeParent;
            private readonly string _beforeParentPath;
            private readonly int _beforeSiblingIndex;
            private readonly Vector3 _beforeLocalPos;
            private readonly Quaternion _beforeLocalRot;
            private readonly Vector3 _beforeLocalScale;
            private readonly Transform _agentParent;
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
            {
                _target = target;
                _beforeParent = beforeParent;
                _beforeParentPath = beforeParentPath ?? string.Empty;
                _beforeSiblingIndex = beforeSiblingIndex;
                _beforeLocalPos = beforeLocalPos;
                _beforeLocalRot = beforeLocalRot;
                _beforeLocalScale = beforeLocalScale;
                _agentParent = target.transform.parent;
                _agentSiblingIndex = target.transform.GetSiblingIndex();
                _agentLocalPos = target.transform.localPosition;
                _agentLocalRot = target.transform.localRotation;
                _agentLocalScale = target.transform.localScale;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform);
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_target == null)
                {
                    context.AddSkipped("gameobject_parent", _targetPath, "object_deleted_by_user");
                    return;
                }
                var t = _target.transform;
                if (t.parent != _agentParent
                    || t.GetSiblingIndex() != _agentSiblingIndex
                    || !VectorsApproxEqual(t.localPosition, _agentLocalPos)
                    || !QuaternionsApproxEqual(t.localRotation, _agentLocalRot)
                    || !VectorsApproxEqual(t.localScale, _agentLocalScale))
                {
                    context.AddSkipped("gameobject_parent", _targetPath, "transform_modified_by_user");
                    return;
                }
                if (!string.IsNullOrEmpty(_beforeParentPath) && _beforeParent == null)
                {
                    context.AddSkipped("gameobject_parent", _targetPath, "original_parent_deleted_by_user");
                    return;
                }
                Undo.SetTransformParent(t, _beforeParent, false, "Rollback GameObject Parent");
                Undo.RecordObject(t, "Rollback GameObject Local Transform");
                t.localPosition = _beforeLocalPos;
                t.localRotation = _beforeLocalRot;
                t.localScale = _beforeLocalScale;
                var maxCount = _beforeParent != null ? _beforeParent.childCount : _target.scene.rootCount;
                Undo.SetSiblingIndex(t, Mathf.Clamp(_beforeSiblingIndex, 0, Math.Max(0, maxCount - 1)), "Rollback Sibling Index");
                EditorUtility.SetDirty(_target);
                context.TouchedScenes.Add(_target.scene);
                context.AddReverted("gameobject_parent", ComponentCrudCore.GetHierarchyPath(t), "Restored original parent, sibling index, and local transform.");
            }
        }

        private sealed class CreatedComponentRecord : MutationRecord
        {
            private readonly GameObject _host;
            private readonly Component _created;
            private readonly string _componentTypeName;
            private readonly string _agentWrittenJson;
            private readonly string _targetPath;

            public CreatedComponentRecord(GameObject host, Component created)
            {
                _host = host;
                _created = created;
                _componentTypeName = created.GetType().FullName ?? created.GetType().Name;
                _agentWrittenJson = EditorJsonUtility.ToJson(created);
                _targetPath = ComponentCrudCore.GetHierarchyPath(host.transform) + "#" + _componentTypeName;
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_host == null || _created == null)
                {
                    context.AddSkipped("created_component", _targetPath, "already_removed_by_user");
                    return;
                }
                var currentJson = EditorJsonUtility.ToJson(_created);
                if (!string.Equals(currentJson, _agentWrittenJson, StringComparison.Ordinal))
                {
                    context.AddSkipped("created_component", _targetPath, "component_modified_by_user");
                    return;
                }
                context.TouchedScenes.Add(_host.scene);
                Undo.DestroyObjectImmediate(_created);
                EditorUtility.SetDirty(_host);
                context.AddReverted("created_component", _targetPath, $"Removed untouched agent-added {_componentTypeName}.");
            }
        }

        private sealed class RemovedComponentRecord : MutationRecord
        {
            private readonly GameObject _host;
            private readonly StructuralSnapshotHandle _snapshot;
            private readonly Type _componentType;
            private readonly int _expectedCountAfterRemove;
            private readonly string _targetPath;

            public RemovedComponentRecord(
                GameObject host,
                StructuralSnapshotHandle snapshot,
                Type componentType,
                int expectedCountAfterRemove)
            {
                _host = host;
                _snapshot = snapshot;
                _componentType = componentType;
                _expectedCountAfterRemove = expectedCountAfterRemove;
                _targetPath = ComponentCrudCore.GetHierarchyPath(host.transform) + "#" + (componentType.FullName ?? componentType.Name);
            }

            public override int LiveSnapshotCount => _snapshot != null && _snapshot.IsLive ? 1 : 0;

            public override bool HasRequiredLiveSnapshots(out string reason)
            {
                if (_snapshot == null || !_snapshot.IsLive)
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
                if (_host == null)
                {
                    context.AddSkipped("removed_component", _targetPath, "host_deleted_by_user");
                    return;
                }
                if (_host.GetComponents(_componentType).Length != _expectedCountAfterRemove)
                {
                    context.AddSkipped("removed_component", _targetPath, "user_modified_components_of_type");
                    return;
                }
                var restored = Undo.AddComponent(_host, _componentType);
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
                ComponentCrudCore.RecordPropertyPrefabOverride(restored);
                EditorUtility.SetDirty(restored);
                EditorUtility.SetDirty(_host);
                context.TouchedScenes.Add(_host.scene);
                context.AddReverted("removed_component", _targetPath, $"Restored removed {_componentType.Name} component.");
            }
        }

        private sealed class ComponentPropertyRecord : MutationRecord
        {
            private readonly Component _target;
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
            {
                _target = target;
                _isSerializedPath = isSerializedPath;
                _propertyPath = propertyPath;
                _beforeValue = beforeValue;
                _agentWrittenValue = agentWrittenValue;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform) + "." + propertyPath;
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_target == null)
                {
                    context.AddSkipped("component_property", _targetPath, "component_deleted_by_user");
                    return;
                }
                object currentValue;
                if (_isSerializedPath)
                {
                    using (var serialized = new SerializedObject(_target))
                    {
                        var prop = ComponentCrudCore.ResolveSerializedProperty(serialized, _propertyPath);
                        currentValue = ComponentCrudCore.ReadSerializedPropertyValue(prop);
                        if (!ComponentCrudCore.ValuesEqual(currentValue, _agentWrittenValue))
                        {
                            context.AddSkipped("component_property", _targetPath, "field_modified_by_user", new JObject
                            {
                                ["propertyPath"] = _propertyPath,
                                ["agentWrittenValue"] = SafeJsonDescribe(_agentWrittenValue),
                                ["currentValue"] = SafeJsonDescribe(currentValue)
                            });
                            return;
                        }
                        Undo.RecordObject(_target, "Rollback Component SerializedProperty");
                        ComponentCrudCore.WriteSerializedPropertyValue(prop, _beforeValue);
                        serialized.ApplyModifiedProperties();
                    }
                }
                else
                {
                    var member = ComponentCrudCore.ResolveMember(_target.GetType(), _propertyPath);
                    currentValue = ComponentCrudCore.GetMemberValue(_target, member);
                    if (!ComponentCrudCore.ValuesEqual(currentValue, _agentWrittenValue))
                    {
                        context.AddSkipped("component_property", _targetPath, "field_modified_by_user", new JObject
                        {
                            ["propertyPath"] = _propertyPath,
                            ["agentWrittenValue"] = SafeJsonDescribe(_agentWrittenValue),
                            ["currentValue"] = SafeJsonDescribe(currentValue)
                        });
                        return;
                    }
                    Undo.RecordObject(_target, "Rollback Component Property");
                    ComponentCrudCore.SetMemberValue(_target, member, _beforeValue);
                }

                ComponentCrudCore.RecordPropertyPrefabOverride(_target);
                EditorUtility.SetDirty(_target);
                EditorUtility.SetDirty(_target.gameObject);
                context.TouchedScenes.Add(_target.gameObject.scene);
                context.AddReverted("component_property", _targetPath, $"Restored {_target.GetType().Name}.{_propertyPath}.");
            }

            private static JToken SafeJsonDescribe(object value)
            {
                var desc = ComponentCrudCore.DescribeValue(value);
                return desc == null ? JValue.CreateNull() : JToken.FromObject(desc);
            }
        }

        private sealed class BlendshapeWeightRecord : MutationRecord
        {
            private readonly SkinnedMeshRenderer _renderer;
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
            {
                _renderer = renderer;
                _index = index;
                _blendshapeName = blendshapeName ?? string.Empty;
                _beforeWeight = beforeWeight;
                _agentWrittenWeight = agentWrittenWeight;
                _targetPath = ComponentCrudCore.GetHierarchyPath(renderer.transform) + "." + _blendshapeName;
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_renderer == null || _renderer.sharedMesh == null || _index < 0 || _index >= _renderer.sharedMesh.blendShapeCount)
                {
                    context.AddSkipped("blendshape_weight", _targetPath, "renderer_or_blendshape_missing");
                    return;
                }
                var current = _renderer.GetBlendShapeWeight(_index);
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
                Undo.RecordObject(_renderer, "Rollback Blendshape Weight");
                _renderer.SetBlendShapeWeight(_index, _beforeWeight);
                ComponentCrudCore.RecordPropertyPrefabOverride(_renderer);
                EditorUtility.SetDirty(_renderer);
                context.TouchedScenes.Add(_renderer.gameObject.scene);
                context.AddReverted("blendshape_weight", _targetPath, $"Restored blendshape '{_blendshapeName}' {_agentWrittenWeight} -> {_beforeWeight}.");
            }
        }

        private sealed class MaterialSlotRecord : MutationRecord
        {
            private readonly Renderer _renderer;
            private readonly int _slotIndex;
            private readonly Material _beforeMaterial;
            private readonly Material _agentWrittenMaterial;
            private readonly string _targetPath;

            public MaterialSlotRecord(
                Renderer renderer,
                int slotIndex,
                Material beforeMaterial,
                Material agentWrittenMaterial)
            {
                _renderer = renderer;
                _slotIndex = slotIndex;
                _beforeMaterial = beforeMaterial;
                _agentWrittenMaterial = agentWrittenMaterial;
                _targetPath = $"{ComponentCrudCore.GetHierarchyPath(renderer.transform)}.sharedMaterials[{slotIndex}]";
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_renderer == null)
                {
                    context.AddSkipped("material_slot", _targetPath, "renderer_deleted_by_user");
                    return;
                }
                var slots = _renderer.sharedMaterials;
                if (_slotIndex < 0 || _slotIndex >= slots.Length)
                {
                    context.AddSkipped("material_slot", _targetPath, "slot_index_out_of_range");
                    return;
                }
                if (slots[_slotIndex] != _agentWrittenMaterial)
                {
                    context.AddSkipped("material_slot", _targetPath, "field_modified_by_user", new JObject
                    {
                        ["slotIndex"] = _slotIndex,
                        ["agentWrittenMaterial"] = _agentWrittenMaterial != null ? _agentWrittenMaterial.name : null,
                        ["currentMaterial"] = slots[_slotIndex] != null ? slots[_slotIndex].name : null
                    });
                    return;
                }
                Undo.RegisterCompleteObjectUndo(_renderer, "Rollback Renderer Material Slot");
                slots[_slotIndex] = _beforeMaterial;
                _renderer.sharedMaterials = slots;
                EditorUtility.SetDirty(_renderer);
                context.TouchedScenes.Add(_renderer.gameObject.scene);
                context.AddReverted("material_slot", _targetPath, $"Restored material slot {_slotIndex}.");
            }
        }

        private sealed class SkinnedMeshBoneRecord : MutationRecord
        {
            private readonly SkinnedMeshRenderer _renderer;
            private readonly int _boneIndex;
            private readonly Transform _beforeBone;
            private readonly Transform _agentWrittenBone;
            private readonly string _targetPath;

            public SkinnedMeshBoneRecord(
                SkinnedMeshRenderer renderer,
                int boneIndex,
                Transform beforeBone,
                Transform agentWrittenBone)
            {
                _renderer = renderer;
                _boneIndex = boneIndex;
                _beforeBone = beforeBone;
                _agentWrittenBone = agentWrittenBone;
                _targetPath = $"{ComponentCrudCore.GetHierarchyPath(renderer.transform)}.bones[{boneIndex}]";
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_renderer == null)
                {
                    context.AddSkipped("skinned_mesh_bone", _targetPath, "renderer_deleted_by_user");
                    return;
                }
                var bones = _renderer.bones;
                if (_boneIndex < 0 || _boneIndex >= bones.Length)
                {
                    context.AddSkipped("skinned_mesh_bone", _targetPath, "bone_index_out_of_range");
                    return;
                }
                if (bones[_boneIndex] != _agentWrittenBone)
                {
                    context.AddSkipped("skinned_mesh_bone", _targetPath, "field_modified_by_user");
                    return;
                }
                Undo.RecordObject(_renderer, "Rollback SkinnedMesh Bone");
                bones[_boneIndex] = _beforeBone;
                _renderer.bones = bones;
                EditorUtility.SetDirty(_renderer);
                context.TouchedScenes.Add(_renderer.gameObject.scene);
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

            private readonly Component _target;
            private readonly string _targetPath;
            private readonly List<LeafDiff> _leafDiffs;
            private readonly List<ArrayDiff> _arrayDiffs;

            public bool HasChanges => _leafDiffs.Count > 0 || _arrayDiffs.Count > 0;

            private ComponentSerializedDiffRecord(
                Component target,
                List<LeafDiff> leafDiffs,
                List<ArrayDiff> arrayDiffs)
            {
                _target = target;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform) + "#" + target.GetType().Name;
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
                return new ComponentSerializedDiffRecord(target, leafDiffs, arrayDiffs);
            }

            public override void ApplyRollback(RollbackExecutionContext context)
            {
                if (_target == null)
                {
                    context.AddSkipped("component_fields", _targetPath, "component_deleted_by_user");
                    return;
                }
                var anyApplied = false;
                Undo.RecordObject(_target, "Rollback Component Fields");
                using (var serialized = new SerializedObject(_target))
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
                        ComponentCrudCore.RecordPropertyPrefabOverride(_target);
                        EditorUtility.SetDirty(_target);
                        EditorUtility.SetDirty(_target.gameObject);
                        context.TouchedScenes.Add(_target.gameObject.scene);
                    }
                }
            }
        }

        private sealed class UnpackedPrefabRecord : MutationRecord
        {
            private readonly StructuralSnapshotHandle _snapshot;
            private readonly GameObject _unpackedTarget;
            private readonly Transform _beforeParent;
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
            {
                _snapshot = snapshot;
                _unpackedTarget = unpackedTarget;
                _beforeParent = beforeParent;
                _beforeSiblingIndex = beforeSiblingIndex;
                _beforeName = beforeName ?? string.Empty;
                _beforeActiveSelf = beforeActiveSelf;
                _beforeLocalPos = beforeLocalPos;
                _beforeLocalRot = beforeLocalRot;
                _beforeLocalScale = beforeLocalScale;
                _targetPath = ComponentCrudCore.GetHierarchyPath(unpackedTarget.transform);
                _postUnpackBaseline = SubtreeBaseline.Capture(unpackedTarget);
            }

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
                    current = _unpackedTarget;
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
                restored.transform.SetParent(_beforeParent, false);
                restored.name = _beforeName;
                restored.transform.localPosition = _beforeLocalPos;
                restored.transform.localRotation = _beforeLocalRot;
                restored.transform.localScale = _beforeLocalScale;
                restored.SetActive(_beforeActiveSelf);
                var siblingCount = _beforeParent != null ? _beforeParent.childCount : targetScene.rootCount;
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
            private readonly GameObject _target;
            private readonly Transform _beforeParent;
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
            {
                _snapshot = snapshot;
                _target = target;
                _beforeParent = beforeParent;
                _beforeSiblingIndex = beforeSiblingIndex;
                _beforeName = beforeName ?? string.Empty;
                _beforeActiveSelf = beforeActiveSelf;
                _beforeLocalPos = beforeLocalPos;
                _beforeLocalRot = beforeLocalRot;
                _beforeLocalScale = beforeLocalScale;
                _targetPath = ComponentCrudCore.GetHierarchyPath(target.transform);
                _postBaseline = SubtreeBaseline.Capture(target);
            }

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
                if (_target == null)
                {
                    context.AddSkipped("hierarchy_subtree", _targetPath, "object_deleted_by_user");
                    return;
                }
                var modifications = _postBaseline.FindUserModifications(_target);
                if (modifications.Count > 0)
                {
                    context.UserProtectedPaths.Add(_targetPath);
                    context.AddSkipped("hierarchy_subtree", _targetPath, "user_modified_subtree", new JObject
                    {
                        ["userAdditionsOrEdits"] = new JArray(modifications.Take(20).ToArray())
                    });
                    return;
                }

                var targetScene = _target.scene;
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

                restored.transform.SetParent(_beforeParent, false);
                restored.name = _beforeName;
                restored.transform.localPosition = _beforeLocalPos;
                restored.transform.localRotation = _beforeLocalRot;
                restored.transform.localScale = _beforeLocalScale;
                restored.SetActive(_beforeActiveSelf);
                var siblingCount = _beforeParent != null ? _beforeParent.childCount : targetScene.rootCount;
                restored.transform.SetSiblingIndex(Mathf.Clamp(_beforeSiblingIndex, 0, Math.Max(0, siblingCount - 1)));
                Undo.RegisterCreatedObjectUndo(restored, "VRCForge: Restore Pre-Operation Subtree");
                Undo.DestroyObjectImmediate(_target);
                EditorUtility.SetDirty(restored);
                context.TouchedScenes.Add(restored.scene);
                context.BatchRestoredPaths.Add(_targetPath);
                context.BatchRestoredTargets[_targetPath] = restored;
                context.AddReverted("hierarchy_subtree", _targetPath, "Restored subtree hierarchy from HideAndDontSave snapshot.");
            }
        }
    }
}
