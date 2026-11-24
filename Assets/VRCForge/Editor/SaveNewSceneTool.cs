using System;
using System.Globalization;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal class NewSceneSaveAssets : AssetModificationProcessor
    {
        [ThreadStatic] private static string targetPath;

        internal static bool Save(string path, Func<bool> save)
        {
            var previous = targetPath;
            targetPath = path;
            try { return save(); }
            finally { targetPath = previous; }
        }

        private static string[] OnWillSaveAssets(string[] paths)
        {
            return targetPath == null ? paths : Array.FindAll(paths, path => path == targetPath);
        }

        internal static JArray RemainingDirtyAssets()
        {
            var paths = Resources.FindObjectsOfTypeAll<UnityEngine.Object>()
                .Where(asset => asset != null && EditorUtility.IsPersistent(asset) && EditorUtility.IsDirty(asset))
                .Select(AssetDatabase.GetAssetPath)
                .Where(path => (path.StartsWith("Assets/", StringComparison.Ordinal)
                    || path.StartsWith("Packages/", StringComparison.Ordinal))
                    && !path.EndsWith(".unity", StringComparison.OrdinalIgnoreCase))
                .Distinct(StringComparer.Ordinal).OrderBy(path => path, StringComparer.Ordinal);
            var rows = new JArray();
            foreach (var path in paths)
            {
                var row = new JObject { ["path"] = path, ["guid"] = AssetDatabase.AssetPathToGUID(path),
                    ["attribution"] = "未确认" };
                if (path.StartsWith("Packages/", StringComparison.Ordinal))
                {
                    var package = path.Split('/')[1];
                    var manifestPath = Path.Combine(Application.dataPath, "../Packages/vpm-manifest.json");
                    var manifest = File.Exists(manifestPath) ? JObject.Parse(File.ReadAllText(manifestPath)) : null;
                    if (package.StartsWith("com.vrchat.", StringComparison.Ordinal)
                        || manifest?["locked"]?[package] != null || manifest?["dependencies"]?[package] != null)
                        row["reason"] = "VPM 包资产保留在内存中，按 GUID 保存会绕过包的保存保护。";
                }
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
                evidence = SceneObjectCopyCore.ReadStableAssetEvidence(path, "saved scene asset", includeContentDigests: false);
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
            return VRCForgeToolResult.FailedWithCode("scene_readback_failed", why, new
            {
                status = "partial", what = "保存场景后未能完成验证。", why,
                next = new { action = "follow_instruction", instruction = "读取当前打开场景的路径和层级，核对磁盘与内存状态后再决定下一步。" },
                changed = true, mutationStarted = true, writeOccurred = true, committed = true, saved = true,
                commitState = "committed", verified = false, scenePath = path,
                savedAssets = new JArray(), remainingDirtyAssets = RemainingDirtyAssets()
            });
        }

        internal static VRCForgeToolResult Finish(JObject parameters, string message, object sceneReceipt)
        {
            var receipt = JObject.FromObject(sceneReceipt);
            var saved = new JArray();
            var errors = new JArray();
            var dirty = RemainingDirtyAssets().ToDictionary(row => (string)row["guid"], StringComparer.Ordinal);
            foreach (var guid in (parameters["targetAssetGuids"] as JArray ?? new JArray()).Values<string>().Distinct())
            {
                if (!dirty.TryGetValue(guid, out var row) || row["reason"] != null) continue;
                var path = AssetDatabase.GUIDToAssetPath(guid);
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
                    var package = UnityEditor.PackageManager.PackageInfo.FindForAssetPath(path);
                    var diskPath = package == null ? path : Path.Combine(package.resolvedPath, path.Substring(package.assetPath.Length + 1));
                    long length;
                    using (var stream = File.OpenRead(diskPath))
                    {
                        length = stream.Length;
                        stream.ReadByte();
                    }
                    if (AssetDatabase.AssetPathToGUID(path) != guid
                        || RemainingDirtyAssets().Any(item => (string)item["guid"] == guid))
                        throw new IOException("保存后未能读回同一份已落盘且干净的资产。");
                    saved.Add(new JObject { ["path"] = path, ["guid"] = guid, ["bytes"] = length,
                        ["dirty"] = false });
                }
                catch (Exception ex)
                {
                    errors.Add(new JObject { ["path"] = path, ["guid"] = guid, ["error"] = ex.Message });
                    break;
                }
            }
            receipt["saveScope"] = "scene_and_approved_assets";
            receipt["savedAssets"] = saved;
            receipt["remainingDirtyAssets"] = RemainingDirtyAssets();
            if (saved.Count > 0)
            {
                receipt["changed"] = receipt["mutationStarted"] = true;
                receipt["commitState"] = "committed";
                receipt["cleanNoChange"] = false;
            }
            if (errors.Count == 0) return VRCForgeToolResult.Completed(message, receipt);
            receipt["assetSaveErrors"] = errors;
            receipt["status"] = (bool)receipt["changed"] ? "partial" : "failed";
            receipt["verified"] = false;
            return VRCForgeToolResult.FailedWithCode("asset_save_unverified", (string)errors[0]["error"], receipt);
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_save_new_scene",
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

                VerifyExpected(parameters);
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
                if (readFailure != null) return readFailure;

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
                        dirtyAssetCount = snapshot.DirtyAssetPaths.Count,
                        dirtyAssetPaths = snapshot.DirtyAssetPaths,
                        dirtyAssetDigest = snapshot.DirtyAssetDigest,
                        rootObjectCount = loaded.rootCount,
                        sceneHierarchyDigest = ComputeSceneHierarchyDigest(loaded),
                        sceneFileDigest = evidence.File.Digest,
                        sceneFileIdentity = evidence.File.Identity,
                        sceneMetaDigest = evidence.Meta.Digest,
                        sceneMetaIdentity = evidence.Meta.Identity,
                        previewDigest = snapshot.PreviewDigest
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
                SceneHierarchyDigest = ComputeSceneHierarchyDigest(active),
                DirtyAssetPaths = CaptureDirtyAssetPaths(),
                ProjectPath = ProjectRoot()
            };
            snapshot.DirtyAssetDigest = ComputeDirtyAssetDigest(snapshot.DirtyAssetPaths);
            snapshot.PreviewDigest = ComputePreviewDigest(snapshot);
            return snapshot;
        }

        private static void VerifyExpected(JObject parameters)
        {
            var expectedProjectPath = parameters["expectedProjectPath"]?.ToString() ?? string.Empty;
            if (!string.IsNullOrWhiteSpace(expectedProjectPath)
                && !SceneObjectCopyCore.MatchesCurrentProject(expectedProjectPath))
            {
                throw new SceneObjectCopyException("The active Unity project changed before saving.", false, true);
            }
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

        private static string ComputeSceneHierarchyDigest(Scene scene)
        {
            var value = new StringBuilder();
            AppendDigestField(value, "vrcforge.unsaved_scene_hierarchy.v1");
            var roots = scene.GetRootGameObjects();
            AppendDigestField(value, roots.Length.ToString(CultureInfo.InvariantCulture));
            for (var index = 0; index < roots.Length; index++)
            {
                AppendDigestField(value, index.ToString(CultureInfo.InvariantCulture));
                AppendDigestField(value, SceneObjectCopyCore.ComputeHierarchyDigest(roots[index]));
            }
            return Sha256(value.ToString());
        }

        private static string ComputePreviewDigest(SceneSaveSnapshot snapshot)
        {
            var value = new StringBuilder();
            AppendDigestField(value, ResultSchema);
            AppendDigestField(value, Operation);
            AppendDigestField(value, "true");
            AppendDigestField(value, "true");
            AppendDigestField(value, "true");
            AppendDigestField(value, "false");
            AppendDigestField(value, "false");
            AppendDigestField(value, "0");
            AppendDigestField(value, snapshot.ProjectPath);
            AppendDigestField(value, snapshot.ScenePath);
            AppendDigestField(value, snapshot.SceneHandle.ToString(CultureInfo.InvariantCulture));
            AppendDigestField(value, snapshot.SceneName);
            AppendDigestField(value, snapshot.SceneWasDirty ? "true" : "false");
            AppendDigestField(value, snapshot.RootObjectCount.ToString(CultureInfo.InvariantCulture));
            AppendDigestField(value, snapshot.SceneHierarchyDigest);
            AppendDigestField(value, snapshot.DirtyAssetPaths.Count.ToString(CultureInfo.InvariantCulture));
            foreach (var path in snapshot.DirtyAssetPaths) AppendDigestField(value, path);
            AppendDigestField(value, snapshot.DirtyAssetDigest);
            AppendDigestField(value, "false");
            AppendDigestField(value, "false");
            return Sha256(value.ToString());
        }

        private static List<string> CaptureDirtyAssetPaths()
        {
            return NewSceneSaveAssets.RemainingDirtyAssets()
                .Select(row => (string)row["path"])
                .Where(path => path.StartsWith("Assets/", StringComparison.Ordinal))
                .ToList();
        }

        private static string ComputeDirtyAssetDigest(IEnumerable<string> paths)
        {
            var value = new StringBuilder();
            AppendDigestField(value, "vrcforge.dirty_asset_set.v1");
            foreach (var path in paths) AppendDigestField(value, path);
            return Sha256(value.ToString());
        }

        private static void AppendDigestField(StringBuilder target, string value)
        {
            var bytes = Encoding.UTF8.GetBytes(value ?? string.Empty);
            target.Append(bytes.Length.ToString(CultureInfo.InvariantCulture));
            target.Append(':');
            target.Append(value ?? string.Empty);
        }

        private static string Sha256(string value)
        {
            using (var sha = SHA256.Create())
            {
                return string.Concat(sha.ComputeHash(Encoding.UTF8.GetBytes(value ?? string.Empty))
                    .Select(item => item.ToString("x2", CultureInfo.InvariantCulture)));
            }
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

        private sealed class SceneSaveSnapshot
        {
            internal Scene Scene;
            internal string ProjectPath = string.Empty;
            internal string ScenePath = string.Empty;
            internal int SceneHandle;
            internal string SceneName = string.Empty;
            internal bool SceneWasDirty;
            internal int RootObjectCount;
            internal string SceneHierarchyDigest = string.Empty;
            internal List<string> DirtyAssetPaths = new List<string>();
            internal string DirtyAssetDigest = string.Empty;
            internal string PreviewDigest = string.Empty;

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
                    sceneHierarchyDigest = SceneHierarchyDigest,
                    dirtyAssetCount = DirtyAssetPaths.Count,
                    dirtyAssetPaths = DirtyAssetPaths,
                    dirtyAssetDigest = DirtyAssetDigest,
                    saveScope = "scene_and_approved_assets",
                    dirtyAssets = NewSceneSaveAssets.RemainingDirtyAssets(),
                    targetExists = false,
                    targetMetaExists = false,
                    previewDigest = PreviewDigest
                };
            }
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_save_current_scene",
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
                if (readFailure != null) return readFailure;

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
                        sceneHierarchyDigest = ComputeSceneHierarchyDigest(loaded),
                        sceneFileDigestAfter = evidence.File.Digest,
                        sceneFileIdentityAfter = evidence.File.Identity,
                        sceneMetaDigestAfter = evidence.Meta.Digest,
                        sceneMetaIdentityAfter = evidence.Meta.Identity,
                        previewDigest = snapshot.PreviewDigest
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

            var evidence = SceneObjectCopyCore.ReadStableAssetEvidence(scenePath, "current scene asset");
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
                SceneHierarchyDigest = ComputeSceneHierarchyDigest(active),
                SceneFileDigestBefore = evidence.File.Digest,
                SceneFileIdentityBefore = evidence.File.Identity,
                SceneMetaDigestBefore = evidence.Meta.Digest,
                SceneMetaIdentityBefore = evidence.Meta.Identity
            };
            snapshot.PreviewDigest = ComputePreviewDigest(snapshot);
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
            if (!string.IsNullOrWhiteSpace(expectedGuid)
                && !string.Equals(expectedGuid, snapshot.SceneGuid, StringComparison.OrdinalIgnoreCase))
            {
                throw new SceneObjectCopyException("The target scene GUID changed before saving.", false, true);
            }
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

        private static string ComputeSceneHierarchyDigest(Scene scene)
        {
            var value = new StringBuilder();
            AppendDigestField(value, "vrcforge.current_scene_hierarchy.v1");
            var roots = scene.GetRootGameObjects();
            AppendDigestField(value, roots.Length.ToString(CultureInfo.InvariantCulture));
            for (var index = 0; index < roots.Length; index++)
            {
                AppendDigestField(value, index.ToString(CultureInfo.InvariantCulture));
                AppendDigestField(value, SceneObjectCopyCore.ComputeHierarchyDigest(roots[index]));
            }
            return Sha256(value.ToString());
        }

        private static string ComputePreviewDigest(CurrentSceneSaveSnapshot snapshot)
        {
            var value = new StringBuilder();
            foreach (var field in new[]
            {
                ResultSchema, Operation, "true", "true", "true", "false", "false", "0",
                snapshot.ProjectPath, snapshot.ScenePath, snapshot.SceneGuid,
                snapshot.SceneHandle.ToString(CultureInfo.InvariantCulture), snapshot.SceneName,
                snapshot.SceneWasDirty ? "true" : "false",
                snapshot.OpenSceneCount.ToString(CultureInfo.InvariantCulture),
                snapshot.RootObjectCount.ToString(CultureInfo.InvariantCulture),
                snapshot.SceneHierarchyDigest, snapshot.SceneFileDigestBefore,
                snapshot.SceneFileIdentityBefore, snapshot.SceneMetaDigestBefore,
                snapshot.SceneMetaIdentityBefore
            })
            {
                AppendDigestField(value, field);
            }
            return Sha256(value.ToString());
        }

        private static void AppendDigestField(StringBuilder target, string value)
        {
            var bytes = Encoding.UTF8.GetBytes(value ?? string.Empty);
            target.Append(bytes.Length.ToString(CultureInfo.InvariantCulture));
            target.Append(':');
            target.Append(value ?? string.Empty);
        }

        private static string Sha256(string value)
        {
            using (var sha = SHA256.Create())
            {
                return string.Concat(sha.ComputeHash(Encoding.UTF8.GetBytes(value ?? string.Empty))
                    .Select(item => item.ToString("x2", CultureInfo.InvariantCulture)));
            }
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
            internal string SceneHierarchyDigest = string.Empty;
            internal string SceneFileDigestBefore = string.Empty;
            internal string SceneFileIdentityBefore = string.Empty;
            internal string SceneMetaDigestBefore = string.Empty;
            internal string SceneMetaIdentityBefore = string.Empty;
            internal string PreviewDigest = string.Empty;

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
                    sceneHierarchyDigest = SceneHierarchyDigest,
                    sceneFileDigestBefore = SceneFileDigestBefore,
                    sceneFileIdentityBefore = SceneFileIdentityBefore,
                    sceneMetaDigestBefore = SceneMetaDigestBefore,
                    sceneMetaIdentityBefore = SceneMetaIdentityBefore,
                    previewDigest = PreviewDigest
                };
            }
        }
    }
}
