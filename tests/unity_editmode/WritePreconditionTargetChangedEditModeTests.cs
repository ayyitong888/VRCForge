using System;
using System.IO;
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
    public sealed class WritePreconditionTargetChangedEditModeTests
    {
        private string _tempAssetDir;
        private string _projectRoot;

        [SetUp]
        public void SetUp()
        {
            SceneMutationJournal.ClearAllSnapshots();
            _projectRoot = Directory.GetParent(Application.dataPath).FullName;
            _tempAssetDir = "Assets/__VRCForgeEditModeTargetTest_" + Guid.NewGuid().ToString("N").Substring(0, 8);
            Directory.CreateDirectory(Path.Combine(_projectRoot, _tempAssetDir));
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
        }

        [TearDown]
        public void TearDown()
        {
            SceneMutationJournal.ClearAllSnapshots();
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            if (!string.IsNullOrEmpty(_tempAssetDir) && AssetDatabase.IsValidFolder(_tempAssetDir))
            {
                AssetDatabase.DeleteAsset(_tempAssetDir);
            }
            var fullDir = string.IsNullOrEmpty(_tempAssetDir) ? "" : Path.Combine(_projectRoot, _tempAssetDir);
            if (!string.IsNullOrEmpty(fullDir) && Directory.Exists(fullDir))
            {
                Directory.Delete(fullDir, true);
            }
            var meta = fullDir + ".meta";
            if (!string.IsNullOrEmpty(fullDir) && File.Exists(meta))
            {
                File.Delete(meta);
            }
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
        }

        [TestCase(false)]
        [TestCase(true)]
        public void SaveNewScene_UsesPreviewSceneWhenActiveSceneChanges(bool replacementSaved)
        {
            var first = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var destination = _tempAssetDir + "/Approved.unity";
            var request = new JObject { ["scenePath"] = destination, ["preview"] = true };
            var preview = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(request);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            request["previewSceneHandle"] = JObject.FromObject(preview.Payload)["sceneHandle"];
            Assert.AreEqual(first.handle, request.Value<int>("previewSceneHandle"));
            request["preview"] = false;
            var replacement = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            if (replacementSaved)
                Assert.IsTrue(EditorSceneManager.SaveScene(replacement, _tempAssetDir + "/Other.unity"));
            Assert.AreNotEqual(first.handle, replacement.handle);

            var result = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(request);
            var receipt = JObject.FromObject(result.Payload);
            Assert.AreEqual("not_executed", receipt.Value<string>("status"));
            Assert.AreEqual("target_changed", receipt.Value<string>("reason"));
            Assert.AreEqual(false, receipt.Value<bool?>("mutationStarted"));
            Assert.IsFalse(File.Exists(Path.Combine(_projectRoot, destination)));
            Assert.IsFalse(File.Exists(Path.Combine(_projectRoot, destination + ".meta")));
        }

        [Test]
        public void SaveNewScene_PersistsOnlyApprovedScene()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var materialPath = _tempAssetDir + "/Unrelated.mat";
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, materialPath);
            AssetDatabase.SaveAssetIfDirty(material);
            var diskPath = Path.Combine(_projectRoot, materialPath);
            var before = File.ReadAllBytes(diskPath);
            var destination = _tempAssetDir + "/Approved.unity";
            var request = new JObject { ["scenePath"] = destination, ["preview"] = true };
            var preview = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(request);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            request["previewSceneHandle"] = JObject.FromObject(preview.Payload)["sceneHandle"];
            request["preview"] = false;
            material.color = Color.magenta;
            EditorUtility.SetDirty(material);
            var root = new GameObject("AfterPreview");
            EditorSceneManager.MarkSceneDirty(scene);

            var result = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(request);
            Assert.IsTrue(result.IsSuccessful, result.Message);
            Assert.AreEqual(destination, scene.path);
            Assert.IsTrue(File.Exists(Path.Combine(_projectRoot, destination)));
            Assert.AreEqual(scene.handle, root.scene.handle);
            CollectionAssert.AreEqual(before, File.ReadAllBytes(diskPath));
            Assert.IsTrue(EditorUtility.IsDirty(material));
            Assert.AreEqual("scene_only", JObject.FromObject(result.Payload).Value<string>("saveScope"));
            var receipt = JObject.FromObject(result.Payload);
            var unsaved = (JArray)receipt["remainingDirtyAssets"];
            Assert.NotNull(unsaved);
            var row = System.Linq.Enumerable.Single(unsaved, item => (string)item["path"] == materialPath);
            Assert.AreEqual(AssetDatabase.AssetPathToGUID(materialPath), (string)row["guid"]);
            Assert.AreEqual("未确认", (string)row["attribution"]);
            Assert.IsTrue(File.ReadAllText(Path.Combine(_projectRoot, destination)).Contains("AfterPreview"));
            Assert.IsTrue(File.Exists(Path.Combine(_projectRoot, destination + ".meta")));
            AssetDatabase.SaveAssets();
            CollectionAssert.AreNotEqual(before, File.ReadAllBytes(diskPath));
            Assert.IsFalse(EditorUtility.IsDirty(material));
        }

        [Test]
        public void SaveNewScene_ExceptionReleasesSaveScope()
        {
            var type = typeof(SaveNewSceneTool).Assembly.GetType("VRCForge.Editor.NewSceneSaveAssets");
            Assert.NotNull(type);
            var save = type.GetMethod("Save", System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static);
            var matPath = _tempAssetDir + "/AfterFailure.mat";
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, matPath);
            AssetDatabase.SaveAssetIfDirty(material);
            var before = File.ReadAllBytes(Path.Combine(_projectRoot, matPath));
            material.color = Color.magenta;
            EditorUtility.SetDirty(material);
            Func<bool> interrupted = () => { AssetDatabase.SaveAssets(); throw new InvalidOperationException("interrupted"); };
            var error = Assert.Throws<System.Reflection.TargetInvocationException>(() =>
                save.Invoke(null, new object[] { _tempAssetDir + "/Only.unity", interrupted }));
            Assert.IsInstanceOf<InvalidOperationException>(error.InnerException);
            CollectionAssert.AreEqual(before, File.ReadAllBytes(Path.Combine(_projectRoot, matPath)));
            Assert.IsTrue(EditorUtility.IsDirty(material));
            AssetDatabase.SaveAssets();
            CollectionAssert.AreNotEqual(before, File.ReadAllBytes(Path.Combine(_projectRoot, matPath)));
            Assert.IsFalse(EditorUtility.IsDirty(material));
        }

        [Test]
        public void MaterialShaderTool_ApplySucceedsAfterAssetRefreshAndUnrelatedObjectEdit()
        {
            var initialShader = Shader.Find("Standard");
            var targetShader = Shader.Find("Unlit/Color");
            Assert.NotNull(initialShader, "Expected Standard shader in test project.");
            Assert.NotNull(targetShader, "Expected Unlit/Color shader in test project.");

            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var unrelated = GameObject.CreatePrimitive(PrimitiveType.Cube);
            unrelated.name = "UnrelatedCube";
            var scenePath = _tempAssetDir + "/ShaderTestScene.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath, false));

            var matPath = _tempAssetDir + "/TestMaterial.mat";
            var material = new Material(initialShader);
            AssetDatabase.CreateAsset(material, matPath);
            AssetDatabase.SaveAssets();
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);

            var previewRaw = MaterialShaderTool.HandleCommand(new JObject
            {
                ["materialAssetPath"] = matPath,
                ["shaderName"] = targetShader.name,
                ["preview"] = true
            });
            var previewResult = previewRaw as VRCForgeToolResult;
            Assert.NotNull(previewResult);
            Assert.IsTrue(previewResult.IsSuccessful, $"Preview failed: {previewResult.Message}");
            var previewPayload = JObject.FromObject(previewResult.Payload);
            var materialGuid = previewPayload["materialAssetGuid"]?.ToString();
            Assert.IsFalse(string.IsNullOrEmpty(materialGuid));

            // Refresh assets and modify an unrelated scene object between preview and apply.
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            unrelated.name = "UnrelatedCubeEdited";
            unrelated.transform.position = new Vector3(2f, 3f, 4f);
            EditorSceneManager.MarkSceneDirty(scene);

            var applyRaw = MaterialShaderTool.HandleCommand(new JObject
            {
                ["materialAssetPath"] = matPath,
                ["shaderName"] = targetShader.name,
                ["expectedMaterialAssetGuid"] = materialGuid,
                ["expectedBeforeShader"] = initialShader.name,
                ["preview"] = false,
                ["saveAssets"] = true
            });
            var applyResult = applyRaw as VRCForgeToolResult;
            Assert.NotNull(applyResult);
            Assert.IsTrue(applyResult.IsSuccessful, $"Expected apply to succeed after unrelated edits, got: {applyResult.ErrorCode} / {applyResult.Message}");

            var reloaded = AssetDatabase.LoadAssetAtPath<Material>(matPath);
            Assert.NotNull(reloaded);
            Assert.AreEqual(targetShader.name, reloaded.shader.name);
        }

        [Test]
        public void MaterialShaderTool_ManualTargetChangeBeforeApplyReturnsNotExecutedTargetChanged()
        {
            var initialShader = Shader.Find("Standard");
            var requestedShader = Shader.Find("Unlit/Color");
            var manualShader = Shader.Find("Unlit/Texture");
            Assert.NotNull(initialShader);
            Assert.NotNull(requestedShader);
            Assert.NotNull(manualShader);

            var matPath = _tempAssetDir + "/ManualChangeMaterial.mat";
            var material = new Material(initialShader);
            AssetDatabase.CreateAsset(material, matPath);
            AssetDatabase.SaveAssets();
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);

            var previewRaw = MaterialShaderTool.HandleCommand(new JObject
            {
                ["materialAssetPath"] = matPath,
                ["shaderName"] = requestedShader.name,
                ["preview"] = true
            });
            var previewResult = previewRaw as VRCForgeToolResult;
            Assert.NotNull(previewResult);
            Assert.IsTrue(previewResult.IsSuccessful);
            var materialGuid = JObject.FromObject(previewResult.Payload)["materialAssetGuid"]?.ToString();

            // Simulate the user manually changing the target shader before clicking Approve.
            material.shader = manualShader;
            EditorUtility.SetDirty(material);
            AssetDatabase.SaveAssets();
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);

            var applyRaw = MaterialShaderTool.HandleCommand(new JObject
            {
                ["materialAssetPath"] = matPath,
                ["shaderName"] = requestedShader.name,
                ["expectedMaterialAssetGuid"] = materialGuid,
                ["expectedBeforeShader"] = initialShader.name,
                ["preview"] = false,
                ["saveAssets"] = true
            });
            var applyResult = applyRaw as VRCForgeToolResult;
            Assert.NotNull(applyResult);
            Assert.IsFalse(applyResult.IsSuccessful);

            var payload = JObject.FromObject(applyResult.Payload);
            Assert.AreEqual("not_executed", payload["status"]?.ToString());
            Assert.AreEqual("target_changed", payload["reason"]?.ToString());
            Assert.AreEqual(false, payload["mutationStarted"]?.Value<bool>());

            var reloaded = AssetDatabase.LoadAssetAtPath<Material>(matPath);
            Assert.NotNull(reloaded);
            Assert.AreEqual(manualShader.name, reloaded.shader.name, "User's manual shader change must not be overwritten.");
        }

        [Test]
        public void SceneSaveTool_SavesDirtySceneDirectlyWithoutDigestPreconditions()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var go = new GameObject("DirtyTarget");
            var scenePath = _tempAssetDir + "/DirectSaveScene.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath, false));

            go.transform.position = new Vector3(1f, 0f, 0f);
            EditorSceneManager.MarkSceneDirty(scene);
            Assert.IsTrue(scene.isDirty);

            var raw = SceneSaveTool.HandleCommand(new JObject
            {
                ["action"] = "save",
                ["scenePath"] = scenePath,
                ["preview"] = false
            });
            var toolResult = raw as VRCForgeToolResult;
            Assert.NotNull(toolResult);
            Assert.IsTrue(toolResult.IsSuccessful, $"SceneSaveTool failed: {toolResult.ErrorCode} / {toolResult.Message}");
            Assert.IsFalse(SceneManager.GetSceneByPath(scenePath).isDirty);
        }
    }
}
