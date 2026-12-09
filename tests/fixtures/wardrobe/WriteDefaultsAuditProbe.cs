using System;
using System.IO;
using System.Linq;
using System.Reflection;
using nadena.dev.modular_avatar.core;
using nadena.dev.ndmf;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRC.SDK3.Avatars.Components;
using VRCForge.Editor;
using Object = UnityEngine.Object;

namespace VRCForge.Tests.Wardrobe
{
    public static class WriteDefaultsAuditProbe
    {
        public static void Run()
        {
            string scenePath = RequiredEnvironment("VRCFORGE_WD_AUDIT_SCENE");
            string avatarName = RequiredEnvironment("VRCFORGE_WD_AUDIT_AVATAR");
            string outputPath = RequiredEnvironment("VRCFORGE_WD_AUDIT_OUTPUT");
            var report = new JObject { ["unityVersion"] = Application.unityVersion, ["scene"] = scenePath };
            Scene authoredScene = default;
            Scene testScene = default;
            GameObject clone = null;
            int[] originalNonPreviewScenes = Array.Empty<int>();
            int exitCode = 0;
            try
            {
                authoredScene = EditorSceneManager.OpenScene(scenePath, OpenSceneMode.Single);
                originalNonPreviewScenes = NonPreviewHandles(LoadedScenes());
                var original = authoredScene.GetRootGameObjects().Single(obj => obj.name == avatarName && obj.GetComponent<VRCAvatarDescriptor>());
                report["authoredFx"] = Controller(GetFx(original));
                report["authoredMergeAnimators"] = new JArray(
                    original.GetComponentsInChildren<ModularAvatarMergeAnimator>(true).Select(component =>
                    {
                        var source = PrefabUtility.GetCorrespondingObjectFromSource(component);
                        string sourcePath = null;
                        long? sourceId = null;
                        if (source && AssetDatabase.TryGetGUIDAndLocalFileIdentifier(source, out string guid, out long id))
                        {
                            sourcePath = AssetDatabase.GUIDToAssetPath(guid);
                            sourceId = id;
                        }
                        return new JObject
                        {
                            ["object"] = AnimationUtility.CalculateTransformPath(component.transform, original.transform),
                            ["enabled"] = component.enabled,
                            ["activeInHierarchy"] = component.gameObject.activeInHierarchy,
                            ["sourcePrefab"] = sourcePath,
                            ["sourceComponentId"] = sourceId,
                            ["layerType"] = component.layerType.ToString(),
                            ["mergeMode"] = component.mergeAnimatorMode.ToString(),
                            ["layerPriority"] = component.layerPriority,
                            ["matchAvatarWriteDefaults"] = component.matchAvatarWriteDefaults,
                            ["controller"] = component.animator ? Controller(component.animator) : JValue.CreateNull()
                        };
                    }));
                testScene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Additive);
                SceneManager.SetActiveScene(testScene);
                clone = Object.Instantiate(original);
                if (clone.scene != testScene) SceneManager.MoveGameObjectToScene(clone, testScene);
                clone.name = "VRCForge_WriteDefaultsAuditClone";
                using (new OverrideTemporaryDirectoryScope(null))
                    AvatarProcessor.ProcessAvatar(clone);
                report["processedInMemoryFx"] = Controller(GetFx(clone));
                report["processedRemainingMergeAnimators"] = clone.GetComponentsInChildren<ModularAvatarMergeAnimator>(true).Length;
            }
            catch (Exception ex)
            {
                exitCode = 6;
                report["error"] = ex.ToString();
                Debug.LogException(ex);
            }
            finally
            {
                if (clone) Object.DestroyImmediate(clone);
                if (authoredScene.IsValid()) SceneManager.SetActiveScene(authoredScene);
                bool testSceneClosed = !testScene.IsValid() || EditorSceneManager.CloseScene(testScene, true);
                var loaded = LoadedScenes();
                var remainingNonPreviewScenes = NonPreviewHandles(loaded);
                bool authoredScenesRestored = originalNonPreviewScenes.SequenceEqual(remainingNonPreviewScenes);
                bool cloneSceneRemoved = testSceneClosed && !loaded.Contains(testScene);
                bool clean = authoredScene.IsValid() && authoredScene.isLoaded && !authoredScene.isDirty &&
                    SceneManager.GetActiveScene() == authoredScene && authoredScenesRestored && cloneSceneRemoved && !clone;
                report["cleanup"] = new JObject
                {
                    ["scene"] = SceneManager.GetActiveScene().path,
                    ["sceneDirty"] = !authoredScene.IsValid() || authoredScene.isDirty,
                    ["loadedScenes"] = new JArray(loaded.Select(scene => new JObject
                    {
                        ["path"] = scene.path, ["handle"] = scene.handle, ["transientPreview"] = IsPreview(scene)
                    })),
                    ["initialNonPreviewSceneHandles"] = new JArray(originalNonPreviewScenes),
                    ["finalNonPreviewSceneHandles"] = new JArray(remainingNonPreviewScenes),
                    ["authoredScenesRestored"] = authoredScenesRestored,
                    ["cloneSceneRemoved"] = cloneSceneRemoved,
                    ["cloneDestroyed"] = !clone,
                    ["clean"] = clean
                };
                File.WriteAllText(outputPath, report.ToString());
                EditorApplication.Exit(clean ? exitCode : 6);
            }
        }

        private static string RequiredEnvironment(string name)
        {
            var value = Environment.GetEnvironmentVariable(name);
            return string.IsNullOrWhiteSpace(value)
                ? throw new InvalidOperationException($"Set {name} before running this audit fixture.")
                : value;
        }

        // Reuse the editor assembly's preview classifier from this separate fixture assembly.
        private static readonly Func<Scene, bool> KnownTransientPreview =
            (Func<Scene, bool>)typeof(CheckpointPrepareTool)
                .GetMethod("IsKnownTransientPreviewScene", BindingFlags.NonPublic | BindingFlags.Static)
                .CreateDelegate(typeof(Func<Scene, bool>));

        private static Scene[] LoadedScenes() => Enumerable.Range(0, SceneManager.sceneCount)
            .Select(SceneManager.GetSceneAt).Where(scene => scene.IsValid() && scene.isLoaded).ToArray();

        private static bool IsPreview(Scene scene) => EditorSceneManager.IsPreviewScene(scene) || KnownTransientPreview(scene);

        private static int[] NonPreviewHandles(Scene[] scenes) => scenes.Where(scene => !IsPreview(scene))
            .Select(scene => scene.handle).OrderBy(handle => handle).ToArray();

        private static RuntimeAnimatorController GetFx(GameObject obj) => obj.GetComponent<VRCAvatarDescriptor>()
            .baseAnimationLayers.Single(slot => slot.type == VRCAvatarDescriptor.AnimLayerType.FX).animatorController;

        private static JObject Controller(RuntimeAnimatorController asset)
        {
            if (!(asset is AnimatorController controller))
                throw new InvalidOperationException("Expected an AnimatorController for " + (asset ? asset.name : "null"));
            var layers = new JArray(controller.layers.Select((layer, index) =>
            {
                var states = new JArray();
                ReadStates(layer.stateMachine, string.Empty, states);
                int on = states.Count(row => row.Value<bool>("writeDefaults"));
                return new JObject
                {
                    ["index"] = index, ["name"] = layer.name, ["stateCount"] = states.Count,
                    ["on"] = on, ["off"] = states.Count - on,
                    ["blendMode"] = layer.blendingMode.ToString(), ["syncedLayerIndex"] = layer.syncedLayerIndex,
                    ["states"] = states
                };
            }));
            return new JObject
            {
                ["name"] = controller.name, ["assetPath"] = AssetDatabase.GetAssetPath(asset),
                ["layerCount"] = layers.Count, ["on"] = layers.Sum(row => row.Value<int>("on")),
                ["off"] = layers.Sum(row => row.Value<int>("off")), ["layers"] = layers
            };
        }

        private static void ReadStates(AnimatorStateMachine machine, string path, JArray sink)
        {
            if (!machine) return;
            foreach (var child in machine.states)
                if (child.state)
                    sink.Add(new JObject
                    {
                        ["name"] = path + child.state.name, ["writeDefaults"] = child.state.writeDefaultValues
                    });
            foreach (var child in machine.stateMachines)
                if (child.stateMachine) ReadStates(child.stateMachine, path + child.stateMachine.name + "/", sink);
        }
    }
}
