using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    internal static class CheckpointScenePersistence
    {
        private const string SetupDirectory = "Assets/VRCForge/Setup";
        private const string Phase = "persist_open_scenes";
        private static readonly char[] InvalidStemCharacters = "<>:\"/\\|?*".ToCharArray();

        internal static VRCForgeToolResult Persist(string sceneNameStem, Func<Scene, string, bool> saveScene)
        {
            var savedScenes = new List<object>();
            if (string.IsNullOrWhiteSpace(sceneNameStem) || sceneNameStem.Length > 96
                || sceneNameStem.Trim().Length != sceneNameStem.Length || sceneNameStem.EndsWith(".", StringComparison.Ordinal)
                || sceneNameStem.IndexOfAny(InvalidStemCharacters) >= 0 || sceneNameStem.Any(char.IsControl))
            {
                return Failure("checkpoint_scene_name_invalid", "The checkpoint's new scene filename stem is invalid.",
                    "", false, false, savedScenes);
            }

            var activeScene = SceneManager.GetActiveScene();
            var loaded = CheckpointPrepareTool.LoadedScenes()
                .Where(scene => !EditorSceneManager.IsPreviewScene(scene) && !CheckpointPrepareTool.IsKnownTransientPreviewScene(scene))
                .OrderByDescending(scene => scene == activeScene).ToArray();
            foreach (var scene in loaded)
            {
                if (!string.IsNullOrEmpty(scene.path) && !scene.path.StartsWith("Assets/", StringComparison.Ordinal))
                {
                    return Failure("scene_outside_project_assets", "A loaded scene is outside the project's Assets folder.",
                        scene.path, false, false, savedScenes);
                }
            }

            foreach (var scene in loaded)
            {
                var oldPath = scene.path;
                if (!string.IsNullOrEmpty(oldPath) && !scene.isDirty) continue;

                var path = string.IsNullOrEmpty(oldPath) ? $"{SetupDirectory}/{sceneNameStem}.unity" : oldPath;
                var attempted = false;
                var saveSucceeded = false;
                string createdSetupGuid = null;
                try
                {
                    var oldGuid = string.IsNullOrEmpty(oldPath)
                        ? "untitled:" + scene.handle.ToString(CultureInfo.InvariantCulture)
                        : SceneObjectCopyCore.ReadAssetGuid(oldPath, "open scene");
                    if (string.IsNullOrEmpty(oldPath))
                    {
                        createdSetupGuid = EnsureSetupDirectory();
                        path = AvailableNewScenePath(sceneNameStem);
                    }

                    attempted = true;
                    saveSucceeded = saveScene(scene, path);
                    if (!saveSucceeded)
                    {
                        return Failure("checkpoint_scene_save_failed", "Unity SaveScene returned false.",
                            path, true, false, savedScenes);
                    }
                    var readback = NewSceneSaveAssets.ReadSavedScene(path,
                        string.IsNullOrEmpty(oldPath) ? null : oldGuid, out var saved, out var evidence);
                    if (readback != null || saved.handle != scene.handle)
                    {
                        return Failure("checkpoint_scene_save_unverified",
                            readback?.Message ?? "The saved file no longer identifies the same loaded scene.",
                            path, true, true, savedScenes);
                    }
                    savedScenes.Add(new { oldPath, oldGuid, path, guid = evidence.Guid, sceneHandle = saved.handle });
                }
                catch (Exception ex)
                {
                    return Failure("checkpoint_scene_save_failed", ex.Message, path, attempted, saveSucceeded, savedScenes);
                }
                finally
                {
                    if (!saveSucceeded && !string.IsNullOrEmpty(createdSetupGuid))
                        RemoveEmptyOwnedSetupDirectory(createdSetupGuid);
                }
            }

            return VRCForgeToolResult.Completed("Open scenes are saved before checkpoint creation.", new
            {
                ok = true, phase = Phase, projectPath = CheckpointPrepareTool.ProjectRoot(),
                saved = savedScenes.Count != 0, mutationStarted = savedScenes.Count != 0, savedScenes
            });
        }

        private static string EnsureSetupDirectory()
        {
            var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(SetupDirectory);
            if (Directory.Exists(absolute)) return null;
            if (SceneObjectCopyCore.AssetOrMetaExists(SetupDirectory))
                throw new IOException($"The scene directory '{SetupDirectory}' is occupied.");
            var guid = AssetDatabase.CreateFolder("Assets/VRCForge", "Setup");
            if (string.IsNullOrEmpty(guid) || AssetDatabase.GUIDToAssetPath(guid) != SetupDirectory)
                throw new IOException($"Unity could not create the exact scene directory '{SetupDirectory}'.");
            return guid;
        }

        private static void RemoveEmptyOwnedSetupDirectory(string guid)
        {
            try
            {
                if (AssetDatabase.GUIDToAssetPath(guid) != SetupDirectory) return;
                var absolute = SceneObjectCopyCore.ToAbsoluteAssetPath(SetupDirectory);
                if (Directory.Exists(absolute) && !Directory.EnumerateFileSystemEntries(absolute).Any())
                    AssetDatabase.DeleteAsset(SetupDirectory);
            }
            catch (IOException) { /* Keep the original SaveScene failure if directory inspection failed. */ }
            catch (UnauthorizedAccessException) { /* Leave the directory for inspection. */ }
        }

        private static string AvailableNewScenePath(string stem)
        {
            for (var suffix = 1; ; suffix++)
            {
                var name = suffix == 1 ? stem : stem + "_" + suffix.ToString(CultureInfo.InvariantCulture);
                var path = $"{SetupDirectory}/{name}.unity";
                if (!SceneObjectCopyCore.AssetOrMetaExists(path)
                    && !Directory.Exists(SceneObjectCopyCore.ToAbsoluteAssetPath(path))) return path;
            }
        }

        private static VRCForgeToolResult Failure(string code, string reason, string path, bool attempted,
            bool saveSucceeded, List<object> savedScenes)
        {
            var detail = path.Length == 0 ? reason : $"Could not prepare scene '{path}': {reason}";
            return VRCForgeToolResult.FailedWithCode(code, detail, new
            {
                ok = false, phase = Phase, blocking = true, failedScenePath = path, error = detail,
                saved = saveSucceeded || savedScenes.Count != 0,
                mutationStarted = attempted || savedScenes.Count != 0,
                savedScenes
            });
        }
    }
}
