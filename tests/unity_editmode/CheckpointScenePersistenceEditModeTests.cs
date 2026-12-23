using System;
using System.IO;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class CheckpointScenePersistenceEditModeTests
    {
        private const string SetupDirectory = "Assets/VRCForge/Setup";
        private string projectRoot;
        private string stem;
        private bool setupDirectoryExisted;

        private static class ExternalSaveProcessor
        {
            private static string[] OnWillSaveAssets(string[] paths) => paths;
        }

        [Test]
        public void SaveScopeDistinguishesOwnedAndExternalSaveCallbacks()
        {
            Assert.IsFalse(NewSceneSaveAssets.HasExternalSaveCallbacks(new[] { typeof(NewSceneSaveAssets) }));
            Assert.IsTrue(NewSceneSaveAssets.HasExternalSaveCallbacks(
                new[] { typeof(NewSceneSaveAssets), typeof(ExternalSaveProcessor) }));
        }

        [Test]
        public void ExactScopeIncludesPackageAndProjectSettingsFilesWithoutMetadata()
        {
            var paths = CheckpointPrepareTool.ExactFileScope(
                new JArray("Packages/manifest.json", "ProjectSettings/ProjectSettings.asset"));
            Assert.AreEqual(2, paths.Count);
            Assert.Throws<InvalidOperationException>(() => CheckpointPrepareTool.ExactFileScope(
                new JArray("Packages/../Library/secret")));
        }

        [Test]
        public void EmptyObjectAndPrimitiveKeepBindableIdentityAcrossSingleSceneReload()
        {
            var path = $"Assets/{stem}.unity";
            try
            {
                Assert.IsTrue(EditorSceneManager.SaveScene(SceneManager.GetActiveScene(), path));
                var empty = (VRCForgeToolResult)CreateGameObjectTool.HandleCommand(new JObject { ["name"] = "Lamp" });
                Assert.IsTrue(empty.IsSuccessful, empty.Message);
                Assert.IsNull(GameObject.Find("Lamp").GetComponent<MeshFilter>());
                var floor = (VRCForgeToolResult)CreateGameObjectTool.HandleCommand(new JObject {
                    ["name"] = "Floor", ["primitiveType"] = "Cube" });
                Assert.IsTrue(floor.IsSuccessful, floor.Message);
                Assert.AreEqual(1, GameObject.Find("Floor").GetComponents<Collider>().Length);
                Assert.IsTrue(EditorSceneManager.SaveScene(SceneManager.GetActiveScene()));
                var reload = (VRCForgeToolResult)SceneTransitionTool.HandleCommand(new JObject {
                    ["action"] = "reload_saved", ["scenePath"] = path, ["expectedProjectPath"] = projectRoot,
                    ["expectedSceneGuid"] = AssetDatabase.AssetPathToGUID(path) });
                Assert.IsTrue(reload.IsSuccessful, reload.Message);
                Assert.AreEqual(path, SceneManager.GetActiveScene().path);
                var found = (VRCForgeToolResult)ExecutionTargetInspector.HandleCommand(new JObject {
                    ["scope"] = "object", ["sceneSearch"] = true, ["name"] = "Floor" });
                Assert.IsTrue(found.IsSuccessful, found.Message);
                var page = (JObject)found.Payload;
                var identity = page["targets"].Single();
                var exact = (VRCForgeToolResult)ExecutionTargetInspector.HandleCommand(new JObject {
                    ["scope"] = "object", ["objectGlobalObjectId"] = identity["object"]["globalObjectId"] });
                Assert.IsTrue(exact.IsSuccessful, exact.Message);
                Assert.IsTrue(JToken.DeepEquals(identity, (JObject)exact.Payload));
                Assert.IsNotNull(page["observations"][0]["bounds"]);
            }
            finally
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                AssetDatabase.DeleteAsset(path);
            }
        }

        [SetUp]
        public void SetUp()
        {
            projectRoot = Directory.GetParent(Application.dataPath).FullName;
            stem = "CheckpointFixture_" + Guid.NewGuid().ToString("N");
            setupDirectoryExisted = Directory.Exists(Path.Combine(projectRoot, SetupDirectory));
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
        }

        [TearDown]
        public void TearDown()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            foreach (var suffix in new[] { "", "_2" })
                AssetDatabase.DeleteAsset($"{SetupDirectory}/{stem}{suffix}.unity");
            if (!setupDirectoryExisted && AssetDatabase.IsValidFolder(SetupDirectory)
                && !Directory.EnumerateFileSystemEntries(Path.Combine(projectRoot, SetupDirectory)).Any())
                AssetDatabase.DeleteAsset(SetupDirectory);
        }

        [Test]
        public void ExactAssetRestoreRetainsUnsavedSceneAndBlocksDirtyTargetAssets()
        {
            var scene = SceneManager.GetActiveScene();
            var marker = new GameObject("Retain this unsaved object");
            EditorSceneManager.MarkSceneDirty(scene);
            var material = new Material(Shader.Find("Standard"));
            var materialPath = $"Assets/{stem}.mat";
            AssetDatabase.CreateAsset(material, materialPath);
            EditorUtility.SetDirty(material);
            try
            {
                var arguments = new JObject { ["projectPath"] = projectRoot, ["phase"] = "prepare_restore",
                    ["checkpointFiles"] = new JArray("Assets/ExistingFolder/Fixture.txt.meta") };
                var prepared = (VRCForgeToolResult)CheckpointReloadTool.HandleCommand(arguments);
                Assert.That(prepared.IsSuccessful, Is.True, prepared.Message);
                var payload = JObject.FromObject(prepared.Payload);
                Assert.That(payload["scenes"].HasValues, Is.False);
                Assert.That((bool)payload["mutationStarted"], Is.False);

                arguments["checkpointFiles"] = new JArray(materialPath + ".meta");
                var blocked = (VRCForgeToolResult)CheckpointReloadTool.HandleCommand(arguments);
                Assert.That(blocked.ErrorCode, Is.EqualTo("checkpoint_restore_dirty_assets"));
                Assert.That(SceneManager.GetActiveScene().handle, Is.EqualTo(scene.handle));
                Assert.That(scene.isDirty, Is.True);
                Assert.That(scene.GetRootGameObjects(), Does.Contain(marker));
            }
            finally
            {
                AssetDatabase.DeleteAsset(materialPath);
            }
        }

        [Test]
        public void SavesUntitledSceneWithTheSameLiveIdentityAndKeepsOrdinaryPreparationReadOnly()
        {
            var scene = SceneManager.GetActiveScene();
            var root = new GameObject("Pending root");
            var instanceId = root.GetInstanceID();
            var untitledObjectId = GlobalObjectId.GetGlobalObjectIdSlow(root).ToString();
            EditorSceneManager.MarkSceneDirty(scene);
            var before = (VRCForgeToolResult)CheckpointPrepareTool.HandleCommand(new JObject { ["projectPath"] = projectRoot });
            Assert.That(before.IsSuccessful, Is.True, before.Message);
            Assert.That(scene.path, Is.Empty);
            Assert.That(JObject.FromObject(before.Payload)["unsavedScenes"].HasValues, Is.True);

            var path = $"{SetupDirectory}/{stem}.unity";
            var result = Persist();
            Assert.That(result.IsSuccessful, Is.True, result.Message);
            var payload = JObject.FromObject(result.Payload);
            Assert.That((string)payload["phase"], Is.EqualTo("persist_open_scenes"));
            Assert.That((bool)payload["saved"], Is.True);
            var row = ((JArray)payload["savedScenes"])[0];
            Assert.That((int)row["sceneHandle"], Is.EqualTo(scene.handle));
            Assert.That((string)row["oldGuid"], Is.EqualTo("untitled:" + scene.handle));
            Assert.That((string)row["oldPath"], Is.Empty);
            Assert.That((string)row["path"], Is.EqualTo(path));
            Assert.That((string)row["guid"], Is.EqualTo(AssetDatabase.AssetPathToGUID(path)).And.Not.Empty);
            Assert.That(SceneManager.GetActiveScene().handle, Is.EqualTo(scene.handle));
            Assert.That(scene.path, Is.EqualTo(path));
            Assert.That(scene.isDirty, Is.False);
            Assert.That(root == scene.GetRootGameObjects()[0], Is.True, "The live root object was retained.");
            Assert.That(root.GetInstanceID(), Is.EqualTo(instanceId));
            Assert.That(GlobalObjectId.GetGlobalObjectIdSlow(root).ToString(), Is.Not.EqualTo(untitledObjectId));
            Assert.That(File.Exists(Path.Combine(projectRoot, path + ".meta")), Is.True);

            var reopened = EditorSceneManager.OpenScene(path);
            Assert.That(reopened.GetRootGameObjects()[0].name, Is.EqualTo("Pending root"));
        }

        [Test]
        public void SavesDirtySavedSceneAndChoosesUnusedDestinationForUntitledScene()
        {
            var path = $"{SetupDirectory}/{stem}.unity";
            Directory.CreateDirectory(Path.Combine(projectRoot, SetupDirectory));
            var saved = SceneManager.GetActiveScene();
            var before = new GameObject("Before");
            Assert.That(EditorSceneManager.SaveScene(saved, path, false), Is.True);
            var guid = AssetDatabase.AssetPathToGUID(path);
            before.name = "Persisted dirty edit";
            EditorSceneManager.MarkSceneDirty(saved);
            var untitled = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Additive);
            var activeHandle = SceneManager.GetActiveScene().handle;

            var result = Persist();
            Assert.That(result.IsSuccessful, Is.True, result.Message);
            var rows = (JArray)JObject.FromObject(result.Payload)["savedScenes"];
            Assert.That(rows.Count, Is.EqualTo(2));
            var other = $"{SetupDirectory}/{stem}_2.unity";
            Assert.That(untitled.path, Is.EqualTo(other));
            Assert.That(untitled.isDirty, Is.False);
            Assert.That(saved.isDirty, Is.False);
            Assert.That(SceneManager.GetActiveScene().handle, Is.EqualTo(activeHandle));
            Assert.That(AssetDatabase.AssetPathToGUID(path), Is.EqualTo(guid));
            Assert.That(AssetDatabase.AssetPathToGUID(other), Is.Not.EqualTo(guid));
            var reopened = EditorSceneManager.OpenScene(path);
            Assert.That(reopened.GetRootGameObjects()[0].name, Is.EqualTo("Persisted dirty edit"));
        }

        [Test]
        public void FalseSaveReturnBlocksTheCheckpointWithItsExactDestination()
        {
            var first = SceneManager.GetActiveScene();
            var expected = $"{SetupDirectory}/{stem}.unity";
            var attempts = 0;
            Func<Scene, string, bool> save = (scene, path) =>
            {
                attempts++;
                Assert.That(scene.handle, Is.EqualTo(first.handle));
                Assert.That(path, Is.EqualTo(expected));
                Assert.That(Directory.Exists(Path.Combine(projectRoot, SetupDirectory)), Is.True);
                return false;
            };
            var helper = typeof(CheckpointPrepareTool).Assembly.GetType("VRCForge.Editor.CheckpointScenePersistence");
            Assert.That(helper, Is.Not.Null);
            var method = helper.GetMethod("Persist", BindingFlags.Static | BindingFlags.NonPublic);
            var result = (VRCForgeToolResult)method.Invoke(null, new object[] { stem, save });
            Assert.That(result.IsSuccessful, Is.False);
            Assert.That(result.ErrorCode, Is.EqualTo("checkpoint_scene_save_failed"));
            var payload = JObject.FromObject(result.Payload);
            Assert.That((bool)payload["blocking"], Is.True);
            Assert.That((bool)payload["saved"], Is.False);
            Assert.That((string)payload["failedScenePath"], Is.EqualTo(expected));
            Assert.That(first.path, Is.Empty);
            Assert.That(attempts, Is.EqualTo(1));
            Assert.That(Directory.Exists(Path.Combine(projectRoot, SetupDirectory)), Is.EqualTo(setupDirectoryExisted));
        }

        [Test]
        public void PersistencePhaseRejectsMixedCheckpointAndNoncanonicalNames()
        {
            var method = typeof(VRCForgeMcpCoreServer).GetMethod("IsStrictSafetyControlRequest", BindingFlags.NonPublic | BindingFlags.Static);
            var request = Parameters();
            Assert.That(method.Invoke(null, new object[] { "vrc_prepare_checkpoint", request }), Is.True);
            request["recoveryEvidenceOnly"] = true;
            Assert.That(method.Invoke(null, new object[] { "vrc_prepare_checkpoint", request }), Is.False);
            request.Remove("recoveryEvidenceOnly");
            request["sceneNameStem"] = "../Unapproved";
            var result = (VRCForgeToolResult)CheckpointPrepareTool.HandleCommand(request);
            Assert.That(result.ErrorCode, Is.EqualTo("checkpoint_scene_name_invalid"));
            Assert.That(SceneManager.GetActiveScene().path, Is.Empty);
        }

        private VRCForgeToolResult Persist() => (VRCForgeToolResult)CheckpointPrepareTool.HandleCommand(Parameters());

        private JObject Parameters() => new JObject {
            ["projectPath"] = projectRoot, ["persistOpenScenes"] = true, ["sceneNameStem"] = stem
        };
    }
}
