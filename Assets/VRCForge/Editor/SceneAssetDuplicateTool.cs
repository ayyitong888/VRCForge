using System;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Threading;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_duplicate_scene_asset",
        PreviewMode = VRCForgePreviewMode.Explicit,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "when-to-use: preview and create-new duplicate one exact saved Assets scene, optionally opening the copy as the only active scene. when-NOT-to-use: do not overwrite, move, rename, merge, save dirty scenes, or copy arbitrary files. Negative example: do not call it with an existing destination scene."
    )]
    public static class SceneAssetDuplicateTool
    {
        internal const string ToolName = "vrc_duplicate_scene_asset";
        internal const string ResultSchema = "vrcforge.scene_asset_duplicate.v1";
        internal const string Operation = "duplicate_scene_asset";
        private const int StableReadAttempts = 3;
        private const int StableReadRetryDelayMilliseconds = 75;

        public class Parameters
        {
            [VRCForgeInput("Exact existing source scene path below Assets.", IsRequired = true)] public string sourceScenePath { get; set; } = "";
            [VRCForgeInput("Exact absent destination scene path below Assets.", IsRequired = true)] public string destinationScenePath { get; set; } = "";
            [VRCForgeInput("After copying, open the copy as the only active scene.", IsRequired = false)] public bool? openAsOnlyActiveScene { get; set; } = false;
            [VRCForgeInput("Return a non-mutating create-new preview.", IsRequired = false)] public bool? preview { get; set; } = false;
            [VRCForgeInput("Must remain false; overwrite is unsupported.", IsRequired = false)] public bool? overwrite { get; set; } = false;
            [VRCForgeInput("Expected active Unity project root.", IsRequired = false)] public string expectedProjectPath { get; set; } = "";
            [VRCForgeInput("Expected source scene GUID.", IsRequired = false)] public string expectedSourceGuid { get; set; } = "";
            [VRCForgeInput("Approved source scene file SHA-256, required for apply.", IsRequired = false)] public string expectedSourceFileDigest { get; set; } = "";
            [VRCForgeInput("Approved source scene .meta SHA-256, required for apply.", IsRequired = false)] public string expectedSourceMetaDigest { get; set; } = "";
            [VRCForgeInput("Expected destination parent folder path.", IsRequired = false)] public string expectedDestinationParentPath { get; set; } = "";
            [VRCForgeInput("Expected destination-absent assertion.", IsRequired = false)] public bool? expectedDestinationAbsent { get; set; }
            [VRCForgeInput("Expected requested open behavior.", IsRequired = false)] public bool? expectedOpenAsOnlyActiveScene { get; set; }
        }

        public static object HandleCommand(JObject @params)
        {
            var mutationStarted = false;
            var sceneSetupChanged = false;
            StableAssetEvidence createdEvidence = null;
            SceneDuplicateSnapshot snapshot = null;
            try
            {
                CheckpointPrepareTool.EnsureEditorReady();
                var parameters = @params ?? new JObject();
                if (parameters["overwrite"]?.Value<bool?>() ?? false)
                {
                    throw new SceneObjectCopyException("Scene overwrite is not supported.");
                }

                var openAsOnlyActiveScene = parameters["openAsOnlyActiveScene"]?.Value<bool?>() ?? false;
                var preview = parameters["preview"]?.Value<bool?>() ?? false;
                snapshot = BuildSnapshot(
                    parameters["sourceScenePath"]?.ToString() ?? string.Empty,
                    parameters["destinationScenePath"]?.ToString() ?? string.Empty,
                    openAsOnlyActiveScene, preview);
                if (preview)
                {
                    return VRCForgeToolResult.Completed(
                        "Validated one create-new scene asset duplicate without changing the project.",
                        snapshot.ToPreviewPayload());
                }

                VerifyExpected(parameters, snapshot);
                if (!AssetDatabase.CopyAsset(snapshot.SourcePath, snapshot.DestinationPath))
                {
                    throw new SceneObjectCopyException("Unity AssetDatabase refused the create-new scene copy.");
                }
                mutationStarted = true;
                AssetDatabase.ImportAsset(
                    snapshot.DestinationPath,
                    ImportAssetOptions.ForceSynchronousImport | ImportAssetOptions.ForceUpdate);
                AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);

                var created = ReadCreatedEvidenceWithRetry(snapshot.DestinationPath);
                VerifyCreatedScene(snapshot, created);
                createdEvidence = created;

                Scene openedScene = default(Scene);
                if (snapshot.OpenAsOnlyActiveScene)
                {
                    sceneSetupChanged = true;
                    openedScene = EditorSceneManager.OpenScene(
                        snapshot.DestinationPath,
                        OpenSceneMode.Single);
                    if (!openedScene.IsValid()
                        || !openedScene.isLoaded
                        || openedScene.isDirty
                        || !string.Equals(
                            (openedScene.path ?? string.Empty).Replace('\\', '/'),
                            snapshot.DestinationPath,
                            StringComparison.Ordinal)
                        || SceneManager.sceneCount != 1
                        || SceneManager.GetActiveScene().handle != openedScene.handle)
                    {
                        throw new SceneObjectCopyException(
                            "The copied scene did not become the only loaded active scene.");
                    }
                }

                var target = TargetPayload(snapshot, createdEvidence, openedScene);
                return VRCForgeToolResult.Completed(
                    snapshot.OpenAsOnlyActiveScene
                        ? "Created, verified, and opened one independent scene asset copy."
                        : "Created and verified one independent scene asset copy.",
                    new
                    {
                        schema = ResultSchema,
                        ok = true,
                        operation = Operation,
                        preview = false,
                        verified = true,
                        changed = true,
                        saved = true,
                        mutationCount = snapshot.OpenAsOnlyActiveScene ? 2 : 1,
                        mutationStarted = true,
                        commitState = "committed",
                        checkpointRestoreRequired = false,
                        manualRecoveryRequired = false,
                        source = SourcePayload(snapshot),
                        target,
                        before = new
                        {
                            source = SourcePayload(snapshot),
                            target = new { assetPath = snapshot.DestinationPath, exists = false }
                        },
                        after = target,
                        affected = new
                        {
                            count = 1,
                            items = new[] { snapshot.DestinationPath },
                            handle = createdEvidence.Guid
                        },
                        cleanupRequired = false
                    });
            }
            catch (Exception exception)
            {
                if (!mutationStarted || snapshot == null)
                {
                    return Failure(exception, false, false, "validation");
                }
                var restored = Rollback(snapshot, createdEvidence, sceneSetupChanged);
                return Failure(exception, true, !restored, "apply");
            }
        }

        private static SceneDuplicateSnapshot BuildSnapshot(
            string rawSourcePath,
            string rawDestinationPath,
            bool openAsOnlyActiveScene,
            bool preview)
        {
            var sourcePath = SceneObjectCopyCore.NormalizeSceneAssetPath(rawSourcePath, "sourceScenePath");
            var destinationPath = SceneObjectCopyCore.NormalizeSceneAssetPath(rawDestinationPath, "destinationScenePath");
            if (string.Equals(sourcePath, destinationPath, StringComparison.Ordinal))
            {
                throw new SceneObjectCopyException("The source and destination scene paths are identical.");
            }
            if (SceneObjectCopyCore.AssetOrMetaExists(destinationPath))
            {
                throw new SceneObjectCopyException(
                    "The destination scene or its metadata already exists; overwrite is unsupported.");
            }
            var parentPath = (Path.GetDirectoryName(destinationPath) ?? string.Empty).Replace('\\', '/');
            if (string.IsNullOrWhiteSpace(parentPath) || !AssetDatabase.IsValidFolder(parentPath))
            {
                throw new SceneObjectCopyException("The destination scene folder must already exist.");
            }

            var sourceAsset = AssetDatabase.LoadAssetAtPath<SceneAsset>(sourcePath);
            var sourceType = AssetDatabase.GetMainAssetTypeAtPath(sourcePath);
            if (sourceAsset == null || sourceType != typeof(SceneAsset))
            {
                throw new SceneObjectCopyException("The source Unity scene asset is unavailable.");
            }
            var loaded = CheckpointPrepareTool.LoadedScenes();
            var loadedSourcePath = AssetDatabase.GetAssetPath(sourceAsset);
            var sourceLoaded = loaded.FirstOrDefault(scene => string.Equals(
                (scene.path ?? string.Empty).Replace('\\', '/'),
                loadedSourcePath,
                StringComparison.Ordinal));
            if (sourceLoaded.IsValid() && sourceLoaded.isDirty)
            {
                throw new SceneObjectCopyException(
                    "The source scene has unsaved changes. Save the source scene before duplicating it.");
            }
            if (openAsOnlyActiveScene && loaded.Any(scene => scene.isDirty || string.IsNullOrWhiteSpace(scene.path)))
            {
                throw new SceneObjectCopyException(
                    "Opening the copy as the only scene requires every loaded scene to be saved and clean.");
            }

            var setup = !preview && openAsOnlyActiveScene ? EditorSceneManager.GetSceneManagerSetup() : null;
            var snapshot = new SceneDuplicateSnapshot
            {
                ProjectPath = ProjectRoot(),
                SourcePath = sourcePath,
                DestinationPath = destinationPath,
                DestinationParentPath = parentPath,
                SourceEvidence = SceneObjectCopyCore.ReadStableAssetEvidence(sourcePath, "source scene asset"),
                SourceLoaded = sourceLoaded.IsValid() && sourceLoaded.isLoaded,
                OpenAsOnlyActiveScene = openAsOnlyActiveScene,
                OriginalSceneSetup = setup
            };
            return snapshot;
        }

        private static void VerifyExpected(JObject parameters, SceneDuplicateSnapshot snapshot)
        {
            var expectedProjectPath = parameters["expectedProjectPath"]?.ToString() ?? string.Empty;
            if (!string.IsNullOrWhiteSpace(expectedProjectPath)
                && !SceneObjectCopyCore.MatchesCurrentProject(expectedProjectPath))
            {
                throw new VRCForgeTargetChangedException("The active Unity project changed before duplicating the scene.");
            }
            var expectedSourceGuid = parameters["expectedSourceGuid"]?.ToString() ?? string.Empty;
            if (!string.IsNullOrWhiteSpace(expectedSourceGuid)
                && !string.Equals(expectedSourceGuid, snapshot.SourceEvidence.Guid, StringComparison.OrdinalIgnoreCase))
            {
                throw new VRCForgeTargetChangedException("The source scene GUID changed before duplicating the scene.");
            }
            var expectedParent = parameters["expectedDestinationParentPath"]?.ToString();
            if (!string.IsNullOrWhiteSpace(expectedParent) && expectedParent != snapshot.DestinationParentPath)
            {
                throw new VRCForgeTargetChangedException("The destination parent path changed before duplicating the scene.");
            }
            if (parameters["expectedDestinationAbsent"]?.Type == JTokenType.Boolean
                && !parameters["expectedDestinationAbsent"].Value<bool>())
            {
                throw new SceneObjectCopyException("expectedDestinationAbsent must be true when provided.");
            }
            if (parameters["expectedOpenAsOnlyActiveScene"]?.Type == JTokenType.Boolean
                && parameters["expectedOpenAsOnlyActiveScene"].Value<bool>() != snapshot.OpenAsOnlyActiveScene)
            {
                throw new SceneObjectCopyException("openAsOnlyActiveScene mismatch.");
            }
            if (RequiredString(parameters, "expectedSourceFileDigest") != snapshot.SourceEvidence.File.Digest)
            {
                throw new VRCForgeTargetChangedException("The source scene file contents changed after preview. Request a new approval.");
            }
            if (RequiredString(parameters, "expectedSourceMetaDigest") != snapshot.SourceEvidence.Meta.Digest)
            {
                throw new VRCForgeTargetChangedException("The source scene .meta contents changed after preview. Request a new approval.");
            }
        }

        private static void VerifyCreatedScene(
            SceneDuplicateSnapshot snapshot,
            StableAssetEvidence createdEvidence)
        {
            var destinationAsset = AssetDatabase.LoadAssetAtPath<SceneAsset>(snapshot.DestinationPath);
            var destinationType = AssetDatabase.GetMainAssetTypeAtPath(snapshot.DestinationPath);
            if (createdEvidence == null
                || destinationAsset == null
                || destinationType != typeof(SceneAsset)
                || createdEvidence.Guid == snapshot.SourceEvidence.Guid
                || createdEvidence.File.Digest != snapshot.SourceEvidence.File.Digest)
            {
                throw new SceneObjectCopyException(
                    "The created scene copy failed independent persisted readback verification.");
            }
        }

        private static StableAssetEvidence ReadCreatedEvidenceWithRetry(string assetPath)
        {
            Exception lastError = null;
            for (var attempt = 1; attempt <= StableReadAttempts; attempt++)
            {
                try
                {
                    return SceneObjectCopyCore.ReadStableAssetEvidence(
                        assetPath,
                        "created scene asset copy");
                }
                catch (Exception exception)
                {
                    lastError = exception;
                    if (attempt < StableReadAttempts)
                    {
                        Thread.Sleep(StableReadRetryDelayMilliseconds);
                    }
                }
            }
            throw new SceneObjectCopyException(
                "The created scene copy could not be read stably after "
                + StableReadAttempts.ToString(CultureInfo.InvariantCulture)
                + " attempts. Last reason: "
                + (lastError?.Message ?? "unknown"));
        }

        private static bool Rollback(
            SceneDuplicateSnapshot snapshot,
            StableAssetEvidence createdEvidence,
            bool sceneSetupChanged)
        {
            try
            {
                if (sceneSetupChanged)
                {
                    EditorSceneManager.RestoreSceneManagerSetup(snapshot.OriginalSceneSetup);
                    if (!SceneSetupsMatch(snapshot.OriginalSceneSetup, EditorSceneManager.GetSceneManagerSetup()))
                    {
                        return false;
                    }
                }
                if (!SceneObjectCopyCore.AssetOrMetaExists(snapshot.DestinationPath))
                {
                    return true;
                }
                return createdEvidence != null
                    && SceneObjectCopyCore.DeleteOwnedAsset(
                        snapshot.DestinationPath,
                        createdEvidence);
            }
            catch
            {
                return false;
            }
        }

        private static JObject SourcePayload(SceneDuplicateSnapshot snapshot, bool includeFingerprints = false)
        {
            var source = new JObject
            {
                ["assetPath"] = snapshot.SourcePath,
                ["guid"] = snapshot.SourceEvidence.Guid,
                ["mainAssetType"] = typeof(SceneAsset).FullName,
                ["loaded"] = snapshot.SourceLoaded
            };
            if (includeFingerprints)
            {
                source["fileDigest"] = snapshot.SourceEvidence.File.Digest;
                source["metaDigest"] = snapshot.SourceEvidence.Meta.Digest;
            }
            return source;
        }

        private static object TargetPayload(
            SceneDuplicateSnapshot snapshot,
            StableAssetEvidence evidence,
            Scene openedScene)
        {
            var opened = openedScene.IsValid() && openedScene.isLoaded;
            return new
            {
                assetPath = snapshot.DestinationPath,
                guid = evidence.Guid,
                mainAssetType = typeof(SceneAsset).FullName,
                bytesIdenticalToSource = evidence.File.Digest == snapshot.SourceEvidence.File.Digest,
                createNew = true,
                readbackVerified = true,
                openAsOnlyActiveScene = snapshot.OpenAsOnlyActiveScene,
                opened,
                active = opened && SceneManager.GetActiveScene().handle == openedScene.handle,
                openSceneCount = SceneManager.sceneCount,
                sceneHandle = opened ? openedScene.handle : 0,
                sceneName = opened ? (openedScene.name ?? string.Empty) : string.Empty
            };
        }

        private static bool SceneSetupsMatch(SceneSetup[] before, SceneSetup[] after)
        {
            return before.Length == after.Length && before.Zip(after, (left, right) =>
                left.path == right.path && left.isLoaded == right.isLoaded && left.isActive == right.isActive).All(matches => matches);
        }

        private static string RequiredString(JObject parameters, string name)
        {
            var token = parameters[name];
            if (token?.Type != JTokenType.String || string.IsNullOrWhiteSpace(token.Value<string>()))
            {
                throw new SceneObjectCopyException(name + " is required from preview.");
            }
            return token.Value<string>();
        }

        private static string ProjectRoot()
        {
            return Path.GetFullPath(Path.Combine(Application.dataPath, ".."))
                .TrimEnd(Path.DirectorySeparatorChar, Path.AltDirectorySeparatorChar)
                .Replace('\\', '/');
        }

        private static object Failure(
            Exception exception,
            bool mutationStarted,
            bool cleanupRequired,
            string failurePhase)
        {
            if (!mutationStarted && exception is VRCForgeTargetChangedException)
            {
                return VRCForgeToolResult.TargetChanged(exception.Message, failurePhase);
            }
            return VRCForgeToolResult.FailedWithCode(
                cleanupRequired
                    ? "scene_duplicate_cleanup_unverified"
                    : "scene_duplicate_failed",
                exception.Message,
                new
                {
                    schema = ResultSchema,
                    ok = false,
                    operation = Operation,
                    failureLayer = mutationStarted ? "unity_mutation" : "unity_validation",
                    failurePhase,
                    mutationStarted,
                    writeOccurred = mutationStarted,
                    committed = false,
                    commitState = cleanupRequired ? "unknown" : "not_committed",
                    requestMayHaveCommitted = cleanupRequired,
                    cleanupRequired,
                    checkpointRestoreRequired = cleanupRequired,
                    manualRecoveryRequired = cleanupRequired
                });
        }

        private sealed class SceneDuplicateSnapshot
        {
            internal string ProjectPath = string.Empty;
            internal string SourcePath = string.Empty;
            internal string DestinationPath = string.Empty;
            internal string DestinationParentPath = string.Empty;
            internal StableAssetEvidence SourceEvidence;
            internal bool SourceLoaded;
            internal bool OpenAsOnlyActiveScene;
            internal SceneSetup[] OriginalSceneSetup = new SceneSetup[0];

            internal object ToPreviewPayload()
            {
                return new
                {
                    schema = ResultSchema,
                    ok = true,
                    operation = Operation,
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
                        source = SourcePayload(this, includeFingerprints: true),
                    target = new
                    {
                        assetPath = DestinationPath,
                        parentPath = DestinationParentPath,
                        assetExists = false,
                        metaExists = false,
                        createNew = true,
                        openAsOnlyActiveScene = OpenAsOnlyActiveScene,
                        willBecomeOnlyActiveScene = OpenAsOnlyActiveScene
                    },
                    cleanupRequired = false
                };
            }
        }
    }
}
