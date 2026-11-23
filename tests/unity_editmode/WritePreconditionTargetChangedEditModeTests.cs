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
