using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using PackageInfo = UnityEditor.PackageManager.PackageInfo;
using PackageSource = UnityEditor.PackageManager.PackageSource;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    // Scene write approvals use an event-backed in-memory revision. This is
    // deliberately separate from ScanScopeJournal: scan observations compare
    // content, while write approvals only freeze the open-scene lifetime and
    // count of Unity object-change events.
    [InitializeOnLoad]
    internal static class SceneRevisionTracker
    {
        private sealed class Entry
        {
            internal string lifetime = Guid.NewGuid().ToString("N");
            internal string path = string.Empty;
            internal long revision;
        }

        private static readonly Dictionary<int, Entry> entries = new Dictionary<int, Entry>();
        private static string epoch = Guid.NewGuid().ToString("N");

        static SceneRevisionTracker()
        {
            ObjectChangeEvents.changesPublished += ChangesPublished;
            Undo.postprocessModifications += PostprocessModifications;
            Undo.undoRedoPerformed += UndoRedoPerformed;
            EditorSceneManager.sceneOpened += SceneOpened;
            EditorSceneManager.sceneClosed += SceneClosed;
            EditorSceneManager.newSceneCreated += NewSceneCreated;
            EditorApplication.playModeStateChanged += PlayModeStateChanged;
            for (var index = 0; index < SceneManager.sceneCount; index++)
                Ensure(SceneManager.GetSceneAt(index));
        }

        internal sealed class Snapshot
        {
            internal int Handle;
            internal string Epoch = string.Empty;
            internal string Lifetime = string.Empty;
            internal long Revision;
        }

        internal static Snapshot Capture(Scene scene)
        {
            var entry = Ensure(scene);
            return new Snapshot
            {
                Handle = scene.handle,
                Epoch = epoch,
                Lifetime = entry.lifetime,
                Revision = entry.revision
            };
        }

        internal static void Verify(Scene scene, string expectedEpoch, string expectedLifetime, long expectedRevision)
        {
            if (string.IsNullOrWhiteSpace(expectedEpoch) || string.IsNullOrWhiteSpace(expectedLifetime))
                throw new SceneObjectCopyException("The scene revision approval is incomplete.", false, true);
            if (!string.Equals(expectedEpoch, epoch, StringComparison.Ordinal))
                throw new SceneObjectCopyException("The Unity scene observer epoch changed after approval.", false, true);
            if (!entries.TryGetValue(scene.handle, out var entry)
                || !string.Equals(entry.path, scene.path ?? string.Empty, StringComparison.Ordinal)
                || !string.Equals(entry.lifetime, expectedLifetime, StringComparison.Ordinal))
                throw new SceneObjectCopyException("The approved scene was closed or reopened after approval.", false, true);
            if (entry.revision != expectedRevision)
                throw new SceneObjectCopyException("The approved scene changed in memory after approval.", false, true);
        }

        private static Entry Ensure(Scene scene)
        {
            if (!scene.IsValid() || !scene.isLoaded)
                throw new SceneObjectCopyException("The approved scene is no longer loaded.", false, true);
            if (!entries.TryGetValue(scene.handle, out var entry)
                || !string.Equals(entry.path, scene.path ?? string.Empty, StringComparison.Ordinal))
            {
                entry = new Entry { path = scene.path ?? string.Empty };
                entries[scene.handle] = entry;
            }
            return entry;
        }

        private static void Touch(Scene scene)
        {
            if (!scene.IsValid() || !scene.isLoaded) return;
            Ensure(scene).revision++;
        }

        private static void SceneOpened(Scene scene, OpenSceneMode mode)
        {
            if (scene.IsValid() && scene.isLoaded)
                entries[scene.handle] = new Entry { path = scene.path ?? string.Empty };
        }

        private static void NewSceneCreated(Scene scene, NewSceneSetup setup, NewSceneMode mode)
        {
            if (scene.IsValid() && scene.isLoaded)
                entries[scene.handle] = new Entry { path = scene.path ?? string.Empty };
        }

        private static void SceneClosed(Scene scene)
        {
            entries.Remove(scene.handle);
        }

        private static void PlayModeStateChanged(PlayModeStateChange change)
        {
            if (change == PlayModeStateChange.ExitingEditMode
                || change == PlayModeStateChange.EnteredPlayMode
                || change == PlayModeStateChange.ExitingPlayMode
                || change == PlayModeStateChange.EnteredEditMode)
            {
                epoch = Guid.NewGuid().ToString("N");
                entries.Clear();
                for (var index = 0; index < SceneManager.sceneCount; index++)
                    Ensure(SceneManager.GetSceneAt(index));
            }
        }

        private static UndoPropertyModification[] PostprocessModifications(UndoPropertyModification[] modifications)
        {
            foreach (var modification in modifications)
            {
                var target = modification.currentValue?.target ?? modification.previousValue?.target;
                var gameObject = target as GameObject ?? (target as Component)?.gameObject;
                if (gameObject != null) Touch(gameObject.scene);
            }
            return modifications;
        }

        private static void UndoRedoPerformed()
        {
            // Unity does not provide scene ownership for this callback. The
            // conservative all-open-scenes bump closes that gap for a
            // non-active scene; an unrelated undo may therefore fail closed.
            for (var index = 0; index < SceneManager.sceneCount; index++)
                Touch(SceneManager.GetSceneAt(index));
        }

        private static void ChangesPublished(ref ObjectChangeEventStream stream)
        {
            for (var index = 0; index < stream.length; index++)
            {
                switch (stream.GetEventType(index))
                {
                    case ObjectChangeKind.ChangeScene:
                        stream.GetChangeSceneEvent(index, out var sceneChange);
                        Touch(sceneChange.scene);
                        break;
                    case ObjectChangeKind.ChangeGameObjectOrComponentProperties:
                        stream.GetChangeGameObjectOrComponentPropertiesEvent(index, out var propertyChange);
                        Touch(propertyChange.scene);
                        break;
                    case ObjectChangeKind.ChangeGameObjectStructure:
                        stream.GetChangeGameObjectStructureEvent(index, out var structureChange);
                        Touch(structureChange.scene);
                        break;
                    case ObjectChangeKind.ChangeGameObjectStructureHierarchy:
                        stream.GetChangeGameObjectStructureHierarchyEvent(index, out var hierarchyChange);
                        Touch(hierarchyChange.scene);
                        break;
                    case ObjectChangeKind.CreateGameObjectHierarchy:
                        stream.GetCreateGameObjectHierarchyEvent(index, out var createChange);
                        Touch(createChange.scene);
                        break;
                    case ObjectChangeKind.DestroyGameObjectHierarchy:
                        stream.GetDestroyGameObjectHierarchyEvent(index, out var destroyChange);
                        Touch(destroyChange.scene);
                        break;
                    case ObjectChangeKind.ChangeGameObjectParent:
                        stream.GetChangeGameObjectParentEvent(index, out var parentChange);
                        Touch(parentChange.previousScene);
                        Touch(parentChange.newScene);
                        break;
                    case ObjectChangeKind.ChangeChildrenOrder:
                        stream.GetChangeChildrenOrderEvent(index, out var childrenChange);
                        Touch(childrenChange.scene);
                        break;
                    case ObjectChangeKind.UpdatePrefabInstances:
                        stream.GetUpdatePrefabInstancesEvent(index, out var prefabChange);
                        Touch(prefabChange.scene);
                        break;
                }
            }
        }
    }

    internal class NewSceneSaveAssets : AssetModificationProcessor
    {
        [ThreadStatic] private static string targetPath;

        [ThreadStatic] private static Predicate<string> allowedOutput;

        internal static IDisposable RestrictSaves(Predicate<string> allow)
        {
            return new OutputSaveScope(allow);
        }

        private sealed class OutputSaveScope : IDisposable
        {
            private readonly Predicate<string> previous = allowedOutput;

            internal OutputSaveScope(Predicate<string> allow)
            {
                allowedOutput = path => allow(path) && (previous == null || previous(path));
            }

            public void Dispose() { allowedOutput = previous; }
        }

        internal static bool Save(string path, Func<bool> save)
        {
            var previous = targetPath;
            targetPath = path;
            try { return save(); }
            finally { targetPath = previous; }
        }

        private static string[] OnWillSaveAssets(string[] paths)
        {
            if (targetPath == null && allowedOutput == null) return paths;
            return Array.FindAll(paths, path => (targetPath == null || path == targetPath)
                && (allowedOutput == null || allowedOutput(path)));
        }

        private static IEnumerable<string> DirtyAssetPaths()
        {
            return Resources.FindObjectsOfTypeAll<UnityEngine.Object>()
                .Where(asset => asset != null && EditorUtility.IsPersistent(asset) && EditorUtility.IsDirty(asset))
                .Select(AssetDatabase.GetAssetPath)
                .Where(path => (path.StartsWith("Assets/", StringComparison.Ordinal)
                    || path.StartsWith("Packages/", StringComparison.Ordinal))
                    && !path.EndsWith(".unity", StringComparison.OrdinalIgnoreCase))
                .Distinct(StringComparer.Ordinal);
        }

        private static JObject ReadVpmManifest()
        {
            var path = Path.Combine(Application.dataPath, "../Packages/vpm-manifest.json");
            return File.Exists(path) ? JObject.Parse(File.ReadAllText(path)) : null;
        }

        private static string SaveProtectionReason(string path, JObject vpm)
        {
            if (!path.StartsWith("Packages/", StringComparison.Ordinal)) return null;

            var name = path.Split('/')[1];
            if (name.StartsWith("com.vrchat.", StringComparison.Ordinal)
                || vpm?["locked"]?[name] != null || vpm?["dependencies"]?[name] != null)
                return "VPM 包资产保留在内存中，按 GUID 保存会绕过包的保存保护。";

            // Unity documents only Local and Embedded packages as mutable; every
            // other source, including an unresolvable one, is immutable.
            var package = PackageInfo.FindForAssetPath(path);
            if (package == null) return "Unity 无法确认包资产的来源。";
            if (package.source != PackageSource.Local && package.source != PackageSource.Embedded)
                return $"Unity 包来源 {package.source} 不支持编辑保存。";
            return null;
        }

        internal static JArray RemainingDirtyAssets()
        {
            var paths = DirtyAssetPaths().OrderBy(path => path, StringComparer.Ordinal).ToArray();
            var vpm = paths.Any(path => path.StartsWith("Packages/", StringComparison.Ordinal)) ? ReadVpmManifest() : null;
            var rows = new JArray();
            foreach (var path in paths)
            {
                var row = new JObject { ["path"] = path, ["guid"] = AssetDatabase.AssetPathToGUID(path) };
                var reason = SaveProtectionReason(path, vpm);
                if (reason != null) row["reason"] = reason;
                rows.Add(row);
            }
            return rows;
        }

        internal static bool SaveScene(Scene scene, string path)
        {
            return Save(path, () => EditorSceneManager.SaveScene(scene, path, false));
        }

        internal static VRCForgeToolResult ReadSavedScene(string path, string targetGuid,
            out Scene loaded, out StableAssetEvidence evidence)
        {
            loaded = SceneManager.GetSceneByPath(path);
            evidence = null;
            try
            {
                evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "saved scene asset", includeContentDigests: true, includeMetaDigest: false);
                if (loaded.IsValid() && loaded.isLoaded && !loaded.isDirty
                    && (targetGuid == null || evidence.Guid == targetGuid))
                    return null;
                return SceneReadbackFailed(path, "未能确认写入的场景身份、加载状态和干净状态。");
            }
            catch (Exception ex)
            {
                return SceneReadbackFailed(path, ex.Message);
            }
        }

        private static VRCForgeToolResult SceneReadbackFailed(string path, string detail)
        {
            var why = "场景已写入，保存后的场景读回失败。" + detail;
            return VRCForgeToolResult.FailedWithCode("scene_readback_failed", why, JObject.FromObject(new
            {
                status = "partial", what = "保存场景后未能完成验证。", why,
                next = new { action = "follow_instruction", instruction = "读取当前打开场景的路径和层级，核对磁盘与内存状态后再决定下一步。" },
                changed = true, mutationStarted = true, writeOccurred = true, committed = true, saved = true,
                commitState = "committed", verified = false, sceneSaved = true, sceneVerified = false, scenePath = path,
                savedAssets = new JArray(), remainingDirtyAssets = RemainingDirtyAssets()
            }));
        }

        private static IEnumerable<string> ApprovedAssetGuids(JObject parameters)
        {
            return (parameters["targetAssetGuids"] as JArray ?? new JArray()).Values<string>().Distinct(StringComparer.Ordinal);
        }

        private static JObject UnattemptedAsset(string guid, string path, string status, string reason)
        {
            return new JObject { ["path"] = path, ["guid"] = guid, ["status"] = status, ["reason"] = reason };
        }

        internal static VRCForgeToolResult WithUnattemptedAssets(VRCForgeToolResult sceneFailure, JObject parameters)
        {
            var receipt = (JObject)sceneFailure.Payload;
            receipt["unattemptedAssets"] = new JArray(ApprovedAssetGuids(parameters).Select(guid =>
                UnattemptedAsset(guid, AssetDatabase.GUIDToAssetPath(guid), "scene_readback_failed", "场景读回失败后未尝试保存此资产。")));
            return sceneFailure;
        }

        internal static VRCForgeToolResult Finish(JObject parameters, string message, object sceneReceipt)
        {
            var receipt = JObject.FromObject(sceneReceipt);
            var saved = new JArray();
            var errors = new JArray();
            var unattempted = new JArray();
            var protectedAssets = new JArray();
            var dirty = new HashSet<string>(DirtyAssetPaths(), StringComparer.Ordinal);
            var approved = ApprovedAssetGuids(parameters).ToArray();
            var vpm = dirty.Any(path => path.StartsWith("Packages/", StringComparison.Ordinal)) ? ReadVpmManifest() : null;
            string failure = null;
            receipt["sceneSaved"] = (bool)receipt["changed"];
            receipt["sceneVerified"] = true;
            foreach (var guid in approved)
            {
                var path = AssetDatabase.GUIDToAssetPath(guid);
                if (failure != null)
                {
                    unattempted.Add(UnattemptedAsset(guid, path, "stopped_after_error", "前一个保存目标出错后未尝试保存此资产。"));
                    continue;
                }
                if (string.IsNullOrEmpty(path))
                {
                    unattempted.Add(UnattemptedAsset(guid, path, "target_unavailable", "Unity 无法定位获批的资产。"));
                    continue;
                }
                if (!dirty.Contains(path))
                {
                    unattempted.Add(UnattemptedAsset(guid, path, "not_dirty", "执行时资产已经不在待保存列表中。"));
                    continue;
                }
                var reason = SaveProtectionReason(path, vpm);
                if (reason != null)
                {
                    protectedAssets.Add(new JObject { ["path"] = path, ["guid"] = guid, ["reason"] = reason });
                    continue;
                }
                try
                {
                    string saveError = null;
                    Application.LogCallback observe = (message, stack, type) =>
                    {
                        if ((type == LogType.Error || type == LogType.Assert || type == LogType.Exception)
                            && message.IndexOf(path, StringComparison.OrdinalIgnoreCase) >= 0)
                            saveError = message;
                    };
                    Application.logMessageReceived += observe;
                    try { AssetDatabase.SaveAssetIfDirty(new GUID(guid)); }
                    finally { Application.logMessageReceived -= observe; }
                    if (saveError != null) throw new IOException(saveError);
                    var diskPath = path.StartsWith("Packages/", StringComparison.Ordinal)
                        ? FileUtil.GetPhysicalPath(path) : Path.Combine(Application.dataPath, "..", path);
                    long length;
                    using (var stream = File.OpenRead(diskPath))
                    {
                        length = stream.Length;
                        stream.ReadByte();
                    }
                    if (AssetDatabase.AssetPathToGUID(path) != guid
                        || DirtyAssetPaths().Contains(path, StringComparer.Ordinal))
                        throw new IOException("保存后未能读回同一份已落盘且干净的资产。");
                    saved.Add(new JObject { ["path"] = path, ["guid"] = guid, ["bytes"] = length,
                        ["dirty"] = false });
                }
                catch (Exception ex)
                {
                    failure = ex.Message;
                    errors.Add(new JObject { ["path"] = path, ["guid"] = guid, ["error"] = ex.Message });
                }
            }
            receipt["saveScope"] = "scene_and_approved_assets";
            receipt["savedAssets"] = saved;
            var remaining = RemainingDirtyAssets();
            var targeted = new HashSet<string>(approved, StringComparer.Ordinal);
            foreach (var row in remaining.Where(row => row["reason"] != null && !targeted.Contains((string)row["guid"])))
                protectedAssets.Add(row.DeepClone());
            receipt["remainingDirtyAssets"] = remaining;
            receipt["skippedProtectedAssets"] = protectedAssets;
            receipt["unattemptedAssets"] = unattempted;
            if (saved.Count > 0)
            {
                receipt["changed"] = receipt["mutationStarted"] = true;
                receipt["commitState"] = "committed";
                receipt["cleanNoChange"] = false;
            }
            if (failure == null) return VRCForgeToolResult.Completed(message, receipt);
            receipt["assetSaveErrors"] = errors;
            receipt["status"] = "partial";
            receipt["ok"] = false;
            receipt["verified"] = false;
            receipt["why"] = failure;
            if (errors.Count > 0 && !(bool)receipt["changed"])
            {
                receipt["mutationStarted"] = true;
                receipt["commitState"] = "unknown";
                receipt["requestMayHaveCommitted"] = true;
            }
            return VRCForgeToolResult.FailedWithCode("asset_save_unverified", failure, receipt);
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_save_new_scene",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Preview or CreateNew-save the one active unsaved scene without replacing its contents or overwriting an asset."
    )]
    public static class SaveNewSceneTool
    {
        private const string ResultSchema = "vrcforge.scene_asset_save.v1";
        private const string Operation = "save_new_scene";

        public class Parameters
        {
            [VRCForgeInput("Exact new scene asset path below Assets.", IsRequired = true)] public string scenePath { get; set; } = "";
            [VRCForgeInput("Return a non-mutating CreateNew preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Unity handle of the scene in the approved preview.", IsRequired = false)] public int? previewSceneHandle { get; set; }
            [VRCForgeInput("Asset GUIDs bound to the approved preview.", IsRequired = false)] public string[] targetAssetGuids { get; set; }
            [VRCForgeInput("Expected active Unity project root.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Expected scene handle from the approved preview.", IsRequired = false)] public int? expectedSceneHandle { get; set; }
            [VRCForgeInput("Expected event-backed in-memory scene revision.", IsRequired = false)] public long? expectedSceneRevision { get; set; }
            [VRCForgeInput("Expected scene observer epoch from the approved preview.", IsRequired = false)] public string expectedSceneRevisionEpoch { get; set; } = "";
            [VRCForgeInput("Expected open-scene lifetime token from the approved preview.", IsRequired = false)] public string expectedSceneLifetime { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            try
            {
                CheckpointPrepareTool.EnsureEditorReady();
                var parameters = @params ?? new JObject();
                var preview = parameters["preview"]?.Value<bool?>() ?? false;
                var active = SceneManager.GetActiveScene();
                if ((!preview || parameters["previewSceneHandle"] != null)
                    && parameters.Value<int?>("previewSceneHandle") != active.handle)
                {
                    return VRCForgeToolResult.TargetChanged("The active scene differs from the scene in the approved preview.");
                }
                var snapshot = BuildSnapshot(parameters["scenePath"]?.ToString() ?? string.Empty, active);
                if (preview)
                {
                    return VRCForgeToolResult.Completed(
                        "Validated a new scene asset save without changing the project.",
                        snapshot.ToPayload(true));
                }

                VerifyExpected(parameters, snapshot);
                if (!NewSceneSaveAssets.SaveScene(snapshot.Scene, snapshot.ScenePath))
                {
                    mutationStarted = SceneObjectCopyCore.AssetOrMetaExists(snapshot.ScenePath)
                        || !string.IsNullOrWhiteSpace(snapshot.Scene.path);
                    return MutationFailure(
                        "scene_save_failed",
                        "Unity did not confirm the new scene asset save.",
                        mutationStarted);
                }
                mutationStarted = true;
                var readFailure = NewSceneSaveAssets.ReadSavedScene(snapshot.ScenePath, null, out var loaded, out var evidence);
                if (readFailure != null) return NewSceneSaveAssets.WithUnattemptedAssets(readFailure, parameters);

                return NewSceneSaveAssets.Finish(parameters,
                    "Saved the active unsaved scene as a new scene asset.",
                    new
                    {
                        schema = ResultSchema,
                        operation = Operation,
                        ok = true,
                        preview = false,
                        verified = true,
                        changed = true,
                        saved = true,
                        mutationCount = 1,
                        mutationStarted = true,
                        commitState = "committed",
                        checkpointRestoreRequired = false,
                        projectPath = ProjectRoot(),
                        scenePath = snapshot.ScenePath,
                        sceneGuid = evidence.Guid,
                        sceneHandle = loaded.handle,
                        sceneName = loaded.name ?? string.Empty,
                        sceneWasDirty = snapshot.SceneWasDirty,
                        rootObjectCount = loaded.rootCount,
                        sceneRevision = snapshot.SceneRevision,
                        sceneRevisionEpoch = snapshot.SceneRevisionEpoch,
                        sceneLifetime = snapshot.SceneLifetime,
                        sceneFileIdentity = evidence.File.Identity,
                        sceneFileDigest = evidence.File.Digest,
                        sceneMetaIdentity = evidence.Meta.Identity
                    });
            }
            catch (SceneObjectCopyException exception)
            {
                if (!mutationStarted && exception.TargetChanged)
                {
                    return VRCForgeToolResult.TargetChanged(exception.Message, "write_preflight");
                }
                return VRCForgeToolResult.Failed(
                    "scene_save_rejected",
                    new
                    {
                        schema = ResultSchema,
                        operation = Operation,
                        message = exception.Message,
                        mutationStarted,
                        commitState = mutationStarted ? "unknown" : "not_started",
                        checkpointRestoreRequired = mutationStarted
                    });
            }
            catch (Exception exception)
            {
                return MutationFailure(
                    "scene_save_failed",
                    mutationStarted
                        ? "The new scene save failed after mutation; use the returned checkpoint before retrying."
                        : "The new scene save failed before changing the project.",
                    mutationStarted, exception);
            }
        }

        private static SceneSaveSnapshot BuildSnapshot(string rawScenePath, Scene active)
        {
            var scenePath = SceneObjectCopyCore.NormalizeSceneAssetPath(rawScenePath, "scenePath");
            var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(scenePath);
            var parent = Path.GetDirectoryName(absolute);
            if (string.IsNullOrWhiteSpace(parent) || !Directory.Exists(parent))
            {
                throw new SceneObjectCopyException("The scene destination folder must already exist.");
            }
            if (SceneObjectCopyCore.AssetOrMetaExists(scenePath))
            {
                throw new SceneObjectCopyException("The scene destination or its metadata already exists; overwrite is unsupported.");
            }

            var loaded = CheckpointPrepareTool.LoadedScenes()
                .Where(scene => !CheckpointPrepareTool.IsKnownTransientPreviewScene(scene))
                .ToList();
            if (loaded.Count != 1 || !active.IsValid() || !active.isLoaded || active.handle != loaded[0].handle)
            {
                throw new SceneObjectCopyException("Exactly one active project scene is required for the initial scene save.");
            }
            if (!string.IsNullOrWhiteSpace(active.path))
            {
                throw new SceneObjectCopyException("The active scene is already saved; this create-new tool only accepts an unsaved scene.");
            }

            var snapshot = new SceneSaveSnapshot
            {
                Scene = active,
                ScenePath = scenePath,
                SceneHandle = active.handle,
                SceneName = active.name ?? string.Empty,
                SceneWasDirty = active.isDirty,
                RootObjectCount = active.rootCount,
                ProjectPath = ProjectRoot(),
                Revision = SceneRevisionTracker.Capture(active)
            };
            return snapshot;
        }

        private static void VerifyExpected(JObject parameters, SceneSaveSnapshot snapshot)
        {
            var expectedProjectPath = parameters["expectedProjectPath"]?.ToString() ?? string.Empty;
            if (!string.IsNullOrWhiteSpace(expectedProjectPath)
                && !SceneObjectCopyCore.MatchesCurrentProject(expectedProjectPath))
            {
                throw new SceneObjectCopyException("The active Unity project changed before saving.", false, true);
            }
            var expectedRevision = parameters.Value<long?>("expectedSceneRevision");
            if (!expectedRevision.HasValue)
                throw new SceneObjectCopyException("The scene revision approval is missing.", false, true);
            var expectedHandle = parameters.Value<int?>("expectedSceneHandle");
            if (!expectedHandle.HasValue || expectedHandle.Value != snapshot.SceneHandle)
                throw new SceneObjectCopyException("The target scene handle changed before saving.", false, true);
            SceneRevisionTracker.Verify(
                snapshot.Scene,
                parameters["expectedSceneRevisionEpoch"]?.ToString() ?? string.Empty,
                parameters["expectedSceneLifetime"]?.ToString() ?? string.Empty,
                expectedRevision.Value);
        }

        private static object MutationFailure(string code, string message, bool mutationStarted, Exception exception = null)
        {
            var payload = new
                {
                    schema = ResultSchema,
                    operation = Operation,
                    message,
                    mutationStarted,
                    commitState = mutationStarted ? "unknown" : "not_started",
                    checkpointRestoreRequired = mutationStarted
                };
            return exception == null ? VRCForgeToolResult.FailedWithCode(code, message, payload)
                : VRCForgeToolResult.FailedWithException(code, message + " " + exception.Message, exception, payload);
        }

        private static string ProjectRoot()
        {
            return Path.GetFullPath(Path.Combine(Application.dataPath, ".."))
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                .Replace('\\', '/');
        }

        private sealed class SceneSaveSnapshot
        {
            internal Scene Scene;
            internal string ProjectPath = string.Empty;
            internal string ScenePath = string.Empty;
            internal int SceneHandle;
            internal string SceneName = string.Empty;
            internal bool SceneWasDirty;
            internal int RootObjectCount;
            internal SceneRevisionTracker.Snapshot Revision;

            internal long SceneRevision => Revision?.Revision ?? 0;
            internal string SceneRevisionEpoch => Revision?.Epoch ?? string.Empty;
            internal string SceneLifetime => Revision?.Lifetime ?? string.Empty;

            internal object ToPayload(bool preview)
            {
                return new
                {
                    schema = ResultSchema,
                    operation = Operation,
                    ok = true,
                    preview,
                    verified = true,
                    changed = false,
                    saved = false,
                    mutationCount = 0,
                    mutationStarted = false,
                    commitState = "not_started",
                    checkpointRestoreRequired = false,
                    projectPath = ProjectPath,
                    scenePath = ScenePath,
                    sceneHandle = SceneHandle,
                    sceneName = SceneName,
                    sceneWasDirty = SceneWasDirty,
                    rootObjectCount = RootObjectCount,
                    sceneRevision = SceneRevision,
                    sceneRevisionEpoch = SceneRevisionEpoch,
                    sceneLifetime = SceneLifetime,
                    saveScope = "scene_and_approved_assets",
                    dirtyAssets = NewSceneSaveAssets.RemainingDirtyAssets(),
                    targetExists = false,
                    targetMetaExists = false
                };
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_save_current_scene",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: preview or save the one active dirty saved scene in place after explicit user approval. when-NOT-to-use: do not use for clean, unsaved, multiple, or non-active scenes. Negative example: do not call merely because another tool reports a dirty scene."
    )]
    public static class SaveCurrentSceneTool
    {
        private const string ResultSchema = "vrcforge.current_scene_save.v1";
        private const string Operation = "save_current_scene";

        public class Parameters
        {
            [VRCForgeInput("Exact existing active scene path below Assets.", IsRequired = true)] public string scenePath { get; set; } = "";
            [VRCForgeInput("Return a non-mutating current-scene save preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Asset GUIDs bound to the approved preview.", IsRequired = false)] public string[] targetAssetGuids { get; set; }
            [VRCForgeInput("Expected active Unity project root.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Expected existing scene GUID.", IsRequired = false)] public string expectedSceneGuid { get; set; } = "";
            [VRCForgeInput("Expected active scene handle from the approved preview.", IsRequired = false)] public int? expectedSceneHandle { get; set; }
            [VRCForgeInput("Expected event-backed in-memory scene revision.", IsRequired = false)] public long? expectedSceneRevision { get; set; }
            [VRCForgeInput("Expected scene observer epoch from the approved preview.", IsRequired = false)] public string expectedSceneRevisionEpoch { get; set; } = "";
            [VRCForgeInput("Expected open-scene lifetime token from the approved preview.", IsRequired = false)] public string expectedSceneLifetime { get; set; } = "";
            [VRCForgeInput("Expected SHA-256 of the existing on-disk scene file.", IsRequired = false)] public string expectedSceneFileDigestBefore { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            try
            {
                CheckpointPrepareTool.EnsureEditorReady();
                var parameters = @params ?? new JObject();
                var snapshot = BuildSnapshot(parameters["scenePath"]?.ToString() ?? string.Empty);
                if (parameters["preview"]?.Value<bool?>() ?? false)
                {
                    return VRCForgeToolResult.Completed(
                        "Validated the current dirty scene save without changing the project.",
                        snapshot.ToPreviewPayload());
                }

                VerifyExpected(parameters, snapshot);
                mutationStarted = true;
                if (!NewSceneSaveAssets.SaveScene(snapshot.Scene, snapshot.ScenePath))
                {
                    return MutationFailure(
                        "current_scene_save_failed",
                        "Unity did not confirm the current scene save.",
                        true);
                }
                var readFailure = NewSceneSaveAssets.ReadSavedScene(snapshot.ScenePath, snapshot.SceneGuid, out var loaded, out var evidence);
                if (readFailure != null) return NewSceneSaveAssets.WithUnattemptedAssets(readFailure, parameters);

                return NewSceneSaveAssets.Finish(parameters,
                    "Saved the active dirty scene in place.",
                    new
                    {
                        schema = ResultSchema,
                        operation = Operation,
                        ok = true,
                        preview = false,
                        verified = true,
                        changed = true,
                        saved = true,
                        mutationCount = 1,
                        mutationStarted = true,
                        commitState = "committed",
                        checkpointRestoreRequired = false,
                        manualRecoveryRequired = false,
                        projectPath = ProjectRoot(),
                        scenePath = snapshot.ScenePath,
                        sceneGuid = evidence.Guid,
                        sceneHandle = loaded.handle,
                        sceneName = loaded.name ?? string.Empty,
                        sceneWasDirty = snapshot.SceneWasDirty,
                        sceneIsDirty = loaded.isDirty,
                        openSceneCount = snapshot.OpenSceneCount,
                        rootObjectCount = loaded.rootCount,
                        sceneRevision = snapshot.SceneRevision,
                        sceneRevisionEpoch = snapshot.SceneRevisionEpoch,
                        sceneLifetime = snapshot.SceneLifetime,
                        sceneFileDigestBefore = snapshot.SceneFileDigestBefore,
                        sceneFileIdentityBefore = snapshot.SceneFileIdentityBefore,
                        sceneFileDigestAfter = evidence.File.Digest,
                        sceneFileIdentityAfter = evidence.File.Identity,
                    });
            }
            catch (SceneObjectCopyException exception)
            {
                if (!mutationStarted && exception.TargetChanged)
                {
                    return VRCForgeToolResult.TargetChanged(exception.Message, "write_preflight");
                }
                return VRCForgeToolResult.Failed(
                    "current_scene_save_rejected",
                    new
                    {
                        schema = ResultSchema,
                        operation = Operation,
                        message = exception.Message,
                        mutationStarted,
                        commitState = mutationStarted ? "unknown" : "not_started",
                        checkpointRestoreRequired = false,
                        manualRecoveryRequired = mutationStarted
                    });
            }
            catch (Exception exception)
            {
                return MutationFailure(
                    "current_scene_save_failed",
                    mutationStarted
                        ? "The current scene save failed after persistence began; inspect the scene and Console before retrying."
                        : "The current scene save failed before changing the project.",
                    mutationStarted, exception);
            }
        }

        private static CurrentSceneSaveSnapshot BuildSnapshot(string rawScenePath)
        {
            var scenePath = SceneObjectCopyCore.NormalizeSceneAssetPath(rawScenePath, "scenePath");
            var loaded = CheckpointPrepareTool.LoadedScenes()
                .Where(scene => !CheckpointPrepareTool.IsKnownTransientPreviewScene(scene))
                .ToList();
            var active = SceneManager.GetActiveScene();
            if (loaded.Count != 1 || !active.IsValid() || !active.isLoaded || active.handle != loaded[0].handle)
            {
                throw new SceneObjectCopyException("Exactly one active project scene is required for the current scene save.");
            }
            if (string.IsNullOrWhiteSpace(active.path)
                || !string.Equals(active.path.Replace('\\', '/'), scenePath, StringComparison.Ordinal))
            {
                throw new SceneObjectCopyException("The requested scene is not the active saved scene.");
            }
            if (!active.isDirty)
            {
                throw new SceneObjectCopyException("The active scene has no unsaved changes to persist.");
            }

            var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(scenePath, "current scene asset", includeContentDigests: true, includeMetaDigest: false);
            var snapshot = new CurrentSceneSaveSnapshot
            {
                Scene = active,
                ProjectPath = ProjectRoot(),
                ScenePath = scenePath,
                SceneGuid = evidence.Guid,
                SceneHandle = active.handle,
                SceneName = active.name ?? string.Empty,
                SceneWasDirty = active.isDirty,
                OpenSceneCount = loaded.Count,
                RootObjectCount = active.rootCount,
                Revision = SceneRevisionTracker.Capture(active),
                SceneFileDigestBefore = evidence.File.Digest,
                SceneFileIdentityBefore = evidence.File.Identity,
            };
            return snapshot;
        }

        private static void VerifyExpected(JObject parameters, CurrentSceneSaveSnapshot snapshot)
        {
            var expectedProjectPath = parameters["expectedProjectPath"]?.ToString() ?? string.Empty;
            if (!string.IsNullOrWhiteSpace(expectedProjectPath)
                && !SceneObjectCopyCore.MatchesCurrentProject(expectedProjectPath))
            {
                throw new SceneObjectCopyException("The active Unity project changed before saving.", false, true);
            }
            var expectedGuid = parameters["expectedSceneGuid"]?.ToString() ?? string.Empty;
            var expectedRevision = parameters.Value<long?>("expectedSceneRevision");
            if (!expectedRevision.HasValue)
                throw new SceneObjectCopyException("The scene revision approval is missing.", false, true);
            var expectedHandle = parameters.Value<int?>("expectedSceneHandle");
            if (!expectedHandle.HasValue || expectedHandle.Value != snapshot.SceneHandle)
                throw new SceneObjectCopyException("The target scene handle changed before saving.", false, true);
            SceneRevisionTracker.Verify(
                snapshot.Scene,
                parameters["expectedSceneRevisionEpoch"]?.ToString() ?? string.Empty,
                parameters["expectedSceneLifetime"]?.ToString() ?? string.Empty,
                expectedRevision.Value);
            if (!string.IsNullOrWhiteSpace(expectedGuid)
                && !string.Equals(expectedGuid, snapshot.SceneGuid, StringComparison.OrdinalIgnoreCase))
            {
                throw new SceneObjectCopyException("The target scene GUID changed before saving.", false, true);
            }
            var expectedFileDigest = parameters["expectedSceneFileDigestBefore"]?.ToString() ?? string.Empty;
            if (string.IsNullOrWhiteSpace(expectedFileDigest)
                || !string.Equals(expectedFileDigest, snapshot.SceneFileDigestBefore, StringComparison.OrdinalIgnoreCase))
                throw new SceneObjectCopyException("The on-disk scene file changed before saving.", false, true);
        }

        private static object MutationFailure(string code, string message, bool mutationStarted, Exception exception = null)
        {
            var payload = new
                {
                    schema = ResultSchema,
                    operation = Operation,
                    message,
                    mutationStarted,
                    commitState = mutationStarted ? "unknown" : "not_started",
                    checkpointRestoreRequired = false,
                    manualRecoveryRequired = mutationStarted
                };
            return exception == null ? VRCForgeToolResult.FailedWithCode(code, message, payload)
                : VRCForgeToolResult.FailedWithException(code, message + " " + exception.Message, exception, payload);
        }

        private static bool IsLowerHex(string value, int length)
        {
            return !string.IsNullOrEmpty(value)
                && value.Length == length
                && value.All(character => (character >= '0' && character <= '9')
                    || (character >= 'a' && character <= 'f'));
        }

        private static string ProjectRoot()
        {
            return Path.GetFullPath(Path.Combine(Application.dataPath, ".."))
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                .Replace('\\', '/');
        }

        private sealed class CurrentSceneSaveSnapshot
        {
            internal Scene Scene;
            internal string ProjectPath = string.Empty;
            internal string ScenePath = string.Empty;
            internal string SceneGuid = string.Empty;
            internal int SceneHandle;
            internal string SceneName = string.Empty;
            internal bool SceneWasDirty;
            internal int OpenSceneCount;
            internal int RootObjectCount;
            internal SceneRevisionTracker.Snapshot Revision;
            internal string SceneFileDigestBefore = string.Empty;
            internal string SceneFileIdentityBefore = string.Empty;

            internal long SceneRevision => Revision?.Revision ?? 0;
            internal string SceneRevisionEpoch => Revision?.Epoch ?? string.Empty;
            internal string SceneLifetime => Revision?.Lifetime ?? string.Empty;

            internal object ToPreviewPayload()
            {
                return new
                {
                    dirtyAssets = NewSceneSaveAssets.RemainingDirtyAssets(),
                    schema = ResultSchema,
                    operation = Operation,
                    ok = true,
                    preview = true,
                    verified = true,
                    changed = false,
                    saved = false,
                    mutationCount = 0,
                    mutationStarted = false,
                    commitState = "not_started",
                    checkpointRestoreRequired = false,
                    manualRecoveryRequired = false,
                    projectPath = ProjectPath,
                    scenePath = ScenePath,
                    sceneGuid = SceneGuid,
                    sceneHandle = SceneHandle,
                    sceneName = SceneName,
                    sceneWasDirty = SceneWasDirty,
                    openSceneCount = OpenSceneCount,
                    rootObjectCount = RootObjectCount,
                    sceneRevision = SceneRevision,
                    sceneRevisionEpoch = SceneRevisionEpoch,
                    sceneLifetime = SceneLifetime,
                    sceneFileDigestBefore = SceneFileDigestBefore,
                    sceneFileIdentityBefore = SceneFileIdentityBefore,
                };
            }
        }
    }
}
