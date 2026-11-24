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

        [TestCase("source")]
        [TestCase("weight")]
        [TestCase("unrelated")]
        [TestCase("replacement")]
        [TestCase("reopen")]
        [TestCase("componentReplacement")]
        [TestCase("deleted")]
        [TestCase("beforeReplacement")]
        public void ConstraintWrite_UsesLiveSourcesAndWeights(string edit)
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var host = new GameObject("Host");
            var first = new GameObject("First").transform;
            var second = new GameObject("Second").transform;
            var desired = new GameObject("Desired").transform;
            var type = Type.GetType("VRC.SDK3.Dynamics.Constraint.Components.VRCPositionConstraint, VRC.SDK3.Dynamics.Constraint", true);
            var component = host.AddComponent(type);
            using (var data = new SerializedObject(component))
            {
                data.FindProperty("Sources.totalLength").intValue = 1;
                data.FindProperty("Sources.source0.SourceTransform").objectReferenceValue = first;
                data.FindProperty("Sources.source0.Weight").floatValue = 0.25f;
                data.ApplyModifiedPropertiesWithoutUndo();
            }
            var path = _tempAssetDir + "/Constraint.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
            var bytes = File.ReadAllBytes(path);
            var args = new JObject { ["scenePath"] = path, ["gameObjectPath"] = host.name,
                ["constraintKind"] = "position", ["componentIndex"] = 0, ["preview"] = true,
                ["sources"] = new JArray(new JObject { ["sourcePath"] = "Desired", ["weight"] = 1f }) };
            var preview = (VRCForgeToolResult)ConstraintSourceTool.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            var facts = JObject.FromObject(preview.Payload);
            args["previewSources"] = new JArray(new JObject {
                ["sourceObjectId"] = facts["beforeSources"][0]["sourceObjectId"],
                ["previewSourcePath"] = facts["beforeSources"][0]["sourcePath"], ["weight"] = 0.25f });
            args["targetSourceObjectIds"] = new JArray(facts["targetSources"][0]["sourceObjectId"]);
            args["previewInstances"] = facts["previewInstances"];
            args["expectedComponentGlobalId"] = facts["componentGlobalId"];
            args["preview"] = false;
            using (var data = new SerializedObject(component))
            {
                if (edit == "source") data.FindProperty("Sources.source0.SourceTransform").objectReferenceValue = second;
                if (edit == "weight") data.FindProperty("Sources.source0.Weight").floatValue = 0.5f;
                data.ApplyModifiedPropertiesWithoutUndo();
            }
            if (edit == "componentReplacement")
            {
                UnityEngine.Object.DestroyImmediate(component);
                component = host.AddComponent(type);
                using (var data = new SerializedObject(component))
                {
                    data.FindProperty("Sources.totalLength").intValue = 1;
                    data.FindProperty("Sources.source0.SourceTransform").objectReferenceValue = first;
                    data.FindProperty("Sources.source0.Weight").floatValue = 0.25f;
                    data.ApplyModifiedPropertiesWithoutUndo();
                }
            }
            if (edit == "beforeReplacement")
            {
                UnityEngine.Object.DestroyImmediate(first.gameObject);
                first = new GameObject("First").transform;
                using (var data = new SerializedObject(component))
                {
                    data.FindProperty("Sources.source0.SourceTransform").objectReferenceValue = first;
                    data.ApplyModifiedPropertiesWithoutUndo();
                }
            }
            if (edit == "deleted") UnityEngine.Object.DestroyImmediate(desired.gameObject);
            if (edit == "replacement")
            {
                UnityEngine.Object.DestroyImmediate(desired.gameObject);
                var replacement = new GameObject("Desired");
                TestContext.WriteLine("Preview GlobalObjectId {0}; replacement GlobalObjectId {1}",
                    args["targetSourceObjectIds"][0], GlobalObjectId.GetGlobalObjectIdSlow(replacement.transform));
            }
            if (edit == "reopen")
            {
                var oldId = desired.GetInstanceID();
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                EditorSceneManager.OpenScene(path);
                component = GameObject.Find("Host").GetComponent(type);
                desired = GameObject.Find("Desired").transform;
                Assert.AreNotEqual(oldId, desired.GetInstanceID());
            }
            if (edit == "unrelated") second.name = "Unrelated manual edit";
            var result = (VRCForgeToolResult)ConstraintSourceTool.HandleCommand(args);
            if (edit == "unrelated" || edit == "reopen") Assert.IsTrue(result.IsSuccessful, result.Message);
            else
            {
                Assert.AreEqual("target_changed", result.ErrorCode, result.Message + " " + JObject.FromObject(result.Payload));
                if (edit == "deleted") Assert.AreEqual("预览时的物体已删除", result.Message);
                if (edit == "replacement" || edit == "componentReplacement" || edit == "beforeReplacement")
                    StringAssert.Contains("预览时的物体已删除，现在这个是新建的", result.Message);
                Assert.AreEqual("not_executed", (string)JObject.FromObject(result.Payload)["status"]);
                Assert.AreEqual(false, (bool?)JObject.FromObject(result.Payload)["mutationStarted"]);
            }
            using (var data = new SerializedObject(component))
            {
                Assert.AreEqual(edit == "unrelated" || edit == "reopen" ? desired : edit == "source" ? second : first,
                    data.FindProperty("Sources.source0.SourceTransform").objectReferenceValue);
                Assert.AreEqual(edit == "unrelated" || edit == "reopen" ? 1f : edit == "weight" ? 0.5f : 0.25f,
                    data.FindProperty("Sources.source0.Weight").floatValue);
            }
            CollectionAssert.AreEqual(bytes, File.ReadAllBytes(path));
        }

        [TestCase(false)]
        [TestCase(true)]
        public void PrefabWrite_AfterMaterialEdit(bool unpack)
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, _tempAssetDir + "/Appearance.mat");
            var source = GameObject.CreatePrimitive(PrimitiveType.Cube);
            source.GetComponent<Renderer>().sharedMaterial = material;
            var path = _tempAssetDir + "/Cube.prefab";
            var prefab = PrefabUtility.SaveAsPrefabAsset(source, path);
            UnityEngine.Object.DestroyImmediate(source);
            if (unpack) ((GameObject)PrefabUtility.InstantiatePrefab(prefab)).name = "Target";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, _tempAssetDir + "/Scene.unity"));
            var args = new JObject { ["assetPath"] = path, ["name"] = "Target", ["gameObjectPath"] = "Target", ["preview"] = true };
            VRCForgeToolResult Run() => (VRCForgeToolResult)(unpack ? UnpackPrefabTool.HandleCommand(args) : InstantiatePrefabTool.HandleCommand(args));
            var preview = Run();
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            var facts = JObject.FromObject(preview.Payload);
            args["expectedPrefabGuid"] = facts["prefabGuid"];
            if (unpack) args["expectedGlobalObjectId"] = facts["globalObjectId"];
            if (facts["dependencyHash"] != null) args["expectedAssetDependencyHash"] = facts["dependencyHash"];
            material.color = Color.red;
            EditorUtility.SetDirty(material);
            AssetDatabase.SaveAssetIfDirty(material);
            AssetDatabase.ImportAsset(_tempAssetDir + "/Appearance.mat", ImportAssetOptions.ForceUpdate);
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceUpdate);
            args["preview"] = false;
            var result = Run();
            Assert.IsTrue(result.IsSuccessful, result.Message);
            var actual = GameObject.Find("Target");
            Assert.IsNotNull(actual);
            Assert.AreEqual(!unpack, PrefabUtility.IsPartOfPrefabInstance(actual));
            Assert.IsNull(facts["dependencyHash"]);
            Assert.AreEqual(material, actual.GetComponent<Renderer>().sharedMaterial);
            Assert.AreEqual(Color.red, actual.GetComponent<Renderer>().sharedMaterial.color);
        }

        [Test]
        public void DeleteRecovery_ReadDistinguishesPresentFromMissing()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var target = new GameObject("DeleteRecoveryProbe");
            var args = new JObject { ["gameObjectPath"] = target.name };
            var present = (VRCForgeToolResult)GetGameObjectTool.HandleCommand(args);
            Assert.IsTrue(present.IsSuccessful, present.Message);
            Assert.AreEqual(target.name, (string)JObject.FromObject(present.Payload)["gameObjectPath"]);
            UnityEngine.Object.DestroyImmediate(target);
            var missing = (VRCForgeToolResult)GetGameObjectTool.HandleCommand(args);
            Assert.IsFalse(missing.IsSuccessful);
            Assert.AreEqual("gameobject_not_found", missing.ErrorCode);
        }

        [TestCase(false)]
        [TestCase(true)]
        public void OpenAssetSummary_ReachChildPropertyInMemory(bool prefab)
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var root = new GameObject("InspectionRoot");
            var child = new GameObject("InvisibleToSummary");
            child.transform.SetParent(root.transform, false);
            child.AddComponent<SphereCollider>();
            var path = _tempAssetDir + (prefab ? "/InspectionRoot.prefab" : "/Inspection.unity");
            if (prefab)
            {
                PrefabUtility.SaveAsPrefabAsset(root, path);
                UnityEngine.Object.DestroyImmediate(root);
                root = PrefabStageUtility.OpenPrefab(path).prefabContentsRoot;
            }
            else Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
            try
            {
                var collider = root.GetComponentInChildren<SphereCollider>();
                collider.radius = 3.75f;
                var asset = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(new JObject
                    { ["assetPath"] = path, ["includeLiveInspection"] = true });
                Assert.IsTrue(asset.IsSuccessful, asset.Message);
                var summary = JObject.FromObject(asset.Payload)["liveInspection"];
                Assert.IsNotNull(summary);
                StringAssert.DoesNotContain("3.75", summary.ToString());
                var node = (VRCForgeToolResult)GetGameObjectTool.HandleCommand(new JObject { ["gameObjectPath"] = root.name });
                Assert.IsTrue(node.IsSuccessful, node.Message);
                StringAssert.Contains("InvisibleToSummary", JObject.FromObject(node.Payload)["children"].ToString());
                var read = (VRCForgeToolResult)GetPropertyTool.HandleCommand(new JObject
                    { ["gameObjectPath"] = root.name + "/InvisibleToSummary", ["componentType"] = "UnityEngine.SphereCollider",
                      ["propertyPath"] = "radius" });
                Assert.IsTrue(read.IsSuccessful, read.Message);
                Assert.AreEqual(3.75f, (float)JObject.FromObject(read.Payload)["propertyValue"]);
            }
            finally { if (prefab) StageUtility.GoToMainStage(); }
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
            Assert.AreEqual("scene_and_approved_assets", JObject.FromObject(result.Payload).Value<string>("saveScope"));
            Assert.IsEmpty((JArray)JObject.FromObject(result.Payload)["savedAssets"]);
            var receipt = JObject.FromObject(result.Payload);
            foreach (var field in new[] { "sceneHierarchyDigest", "previewDigest", "dirtyAssetDigest", "dirtyAssetPaths", "dirtyAssetCount" })
            {
                Assert.IsNull(JObject.FromObject(preview.Payload)[field], field);
                Assert.IsNull(receipt[field], field);
            }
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

        [TestCase("first", true)]
        [TestCase("current", false)]
        [TestCase("save", false)]
        [TestCase("clean", false)]
        [TestCase("save_as", false)]
        [TestCase("save", true)]
        [TestCase("clean", true)]
        [TestCase("save_as", true)]
        public void ScopedSave_WritesApprovedMaterialAndLeavesUserMaterialDirty(string route, bool projectSwitch)
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var destination = _tempAssetDir + "/Target.unity";
            if (route != "first")
                Assert.IsTrue(EditorSceneManager.SaveScene(scene, destination));
            var ownedPath = _tempAssetDir + "/Owned.mat";
            var userPath = _tempAssetDir + "/User.mat";
            var owned = new Material(Shader.Find("Standard"));
            var user = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(owned, ownedPath);
            AssetDatabase.CreateAsset(user, userPath);
            AssetDatabase.SaveAssets();
            var ownedBefore = File.ReadAllBytes(Path.Combine(_projectRoot, ownedPath));
            var userBefore = File.ReadAllBytes(Path.Combine(_projectRoot, userPath));
            owned.color = Color.green;
            user.color = Color.magenta;
            EditorUtility.SetDirty(owned);
            EditorUtility.SetDirty(user);
            if (route != "clean")
            {
                new GameObject("SavedRoot");
                EditorSceneManager.MarkSceneDirty(scene);
            }
            var guid = AssetDatabase.AssetPathToGUID(ownedPath);
            var request = new JObject { ["action"] = "save", ["scenePath"] = destination,
                ["targetAssetGuids"] = new JArray(guid), ["previewSceneHandle"] = scene.handle };
            if (route == "save_as")
            {
                destination = _tempAssetDir + "/Copy.unity";
                request["action"] = "save_as";
                request["destinationScenePath"] = destination;
            }
            request["saveProjectAssets"] = projectSwitch;
            var source = (string)request["scenePath"];
            var sourceBytes = route == "save_as" || route == "clean" ? File.ReadAllBytes(source) : null;
            var sceneWrites = 0;
            void CountSave(Scene written)
            {
                Assert.AreEqual(destination, written.path);
                sceneWrites++;
            }
            EditorSceneManager.sceneSaved += CountSave;
            VRCForgeToolResult result;
            try
            {
                result = (VRCForgeToolResult)(route == "first" ? SaveNewSceneTool.HandleCommand(request)
                    : route == "current" ? SaveCurrentSceneTool.HandleCommand(request) : SceneSaveTool.HandleCommand(request));
            }
            finally { EditorSceneManager.sceneSaved -= CountSave; }
            Assert.IsTrue(result.IsSuccessful, result.Message);
            Assert.AreEqual(route == "clean" ? 0 : 1, sceneWrites);
            Assert.AreEqual(destination, SceneManager.GetActiveScene().path);
            Assert.IsFalse(SceneManager.GetActiveScene().isDirty);
            if (sourceBytes != null) CollectionAssert.AreEqual(sourceBytes, File.ReadAllBytes(source));
            CollectionAssert.AreNotEqual(ownedBefore, File.ReadAllBytes(Path.Combine(_projectRoot, ownedPath)), ownedPath);
            CollectionAssert.AreEqual(userBefore, File.ReadAllBytes(Path.Combine(_projectRoot, userPath)), userPath);
            Assert.IsFalse(EditorUtility.IsDirty(owned));
            Assert.IsTrue(EditorUtility.IsDirty(user));
            if (route != "clean")
                StringAssert.Contains("SavedRoot", File.ReadAllText(Path.Combine(_projectRoot, destination)));
            var receipt = JObject.FromObject(result.Payload);
            Assert.AreEqual(AssetDatabase.AssetPathToGUID(destination),
                (string)(receipt["sceneGuid"] ?? receipt["readback"]["guid"]));
            Assert.IsTrue(System.Linq.Enumerable.Any((JArray)receipt["savedAssets"], row =>
                (string)row["guid"] == guid && (string)row["path"] == ownedPath));
            Assert.IsTrue(System.Linq.Enumerable.Any((JArray)receipt["remainingDirtyAssets"], row =>
                (string)row["guid"] == AssetDatabase.AssetPathToGUID(userPath) && (string)row["path"] == userPath));
        }

        [TestCase("first", false)]
        [TestCase("current", false)]
        [TestCase("save", false)]
        [TestCase("first", true)]
        [TestCase("current", true)]
        [TestCase("save", true)]
        public void ScopedSave_ReportsSceneWrittenWhenLoadedReadbackFails(string route, bool lockFile)
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var destination = _tempAssetDir + "/Readback.unity";
            if (route != "first") Assert.IsTrue(EditorSceneManager.SaveScene(scene, destination));
            new GameObject("PersistedMarker");
            EditorSceneManager.MarkSceneDirty(scene);
            FileStream held = null;
            void ChangeAfterSave(Scene written)
            {
                if (lockFile)
                {
                    held = File.Open(written.path, FileMode.Open, FileAccess.Read, FileShare.None);
                    return;
                }
                new GameObject("OnlyInMemory");
                EditorSceneManager.MarkSceneDirty(written);
            }
            var args = new JObject { ["scenePath"] = destination, ["action"] = "save", ["previewSceneHandle"] = scene.handle };
            EditorSceneManager.sceneSaved += ChangeAfterSave;
            VRCForgeToolResult result;
            try
            {
                result = (VRCForgeToolResult)(route == "first" ? SaveNewSceneTool.HandleCommand(args)
                    : route == "current" ? SaveCurrentSceneTool.HandleCommand(args) : SceneSaveTool.HandleCommand(args));
            }
            finally
            {
                EditorSceneManager.sceneSaved -= ChangeAfterSave;
                held?.Dispose();
            }
            StringAssert.Contains("PersistedMarker", File.ReadAllText(destination));
            StringAssert.DoesNotContain("OnlyInMemory", File.ReadAllText(destination));
            Assert.AreEqual(!lockFile, scene.isDirty);
            var receipt = JObject.FromObject(result.Payload);
            Assert.AreEqual("partial", (string)receipt["status"]);
            Assert.AreEqual(true, (bool?)receipt["writeOccurred"]);
            Assert.AreEqual(false, (bool?)receipt["verified"]);
            StringAssert.Contains("读回", (string)receipt["why"]);
            Assert.AreEqual("follow_instruction", (string)receipt["next"]["action"]);
            Assert.IsNotEmpty((string)receipt["next"]["instruction"]);
        }

        [Test]
        public void ScopedSave_LeavesApprovedVpmMaterialDirtyWithReason()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var path = "Packages/com.vrchat.base/" + Guid.NewGuid().ToString("N") + ".mat";
            var mat = new Material(Shader.Find("Standard"));
            try
            {
                AssetDatabase.CreateAsset(mat, path);
                var before = File.ReadAllBytes(path);
                var guid = AssetDatabase.AssetPathToGUID(path);
                mat.color = Color.magenta;
                EditorUtility.SetDirty(mat);
                var result = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(new JObject {
                    ["scenePath"] = _tempAssetDir + "/PackageCase.unity",
                    ["previewSceneHandle"] = scene.handle, ["targetAssetGuids"] = new JArray(guid) });
                Assert.IsTrue(result.IsSuccessful, result.Message);
                CollectionAssert.AreEqual(before, File.ReadAllBytes(path));
                Assert.IsTrue(EditorUtility.IsDirty(mat));
                var receipt = JObject.FromObject(result.Payload);
                Assert.IsEmpty((JArray)receipt["savedAssets"]);
                var row = System.Linq.Enumerable.Single((JArray)receipt["remainingDirtyAssets"], r => (string)r["guid"] == guid);
                Assert.AreEqual(path, (string)row["path"]);
                StringAssert.Contains("VPM", (string)row["reason"]);
            }
            finally { AssetDatabase.DeleteAsset(path); }
        }

        [Test]
        public void ScopedSave_ReportsPartialWhenAnAssetCannotBeReadBack()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var path = _tempAssetDir + "/Locked.mat";
            var mat = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(mat, path);
            var guid = AssetDatabase.AssetPathToGUID(path);
            mat.color = Color.green;
            EditorUtility.SetDirty(mat);
            new GameObject("CommittedBeforeAsset");
            var destination = _tempAssetDir + "/Partial.unity";
            var diskBefore = File.ReadAllBytes(path);
            using (File.Open(path, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                var saveError = new System.Text.RegularExpressions.Regex(
                    "^File " + System.Text.RegularExpressions.Regex.Escape(path) + " couldn't be written\\.");
                UnityEngine.TestTools.LogAssert.Expect(LogType.Error, saveError);
                UnityEngine.TestTools.LogAssert.Expect(LogType.Error, saveError);
                var result = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(new JObject {
                    ["scenePath"] = destination, ["previewSceneHandle"] = scene.handle,
                    ["targetAssetGuids"] = new JArray(guid) });
                var receipt = JObject.FromObject(result.Payload);
                CollectionAssert.AreEqual(diskBefore, File.ReadAllBytes(path));
                Assert.AreEqual("partial", (string)receipt["status"]);
                Assert.IsTrue((bool)receipt["changed"]);
                Assert.AreEqual(guid, (string)receipt["assetSaveErrors"][0]["guid"]);
                Assert.IsEmpty((JArray)receipt["savedAssets"]);
                StringAssert.Contains("CommittedBeforeAsset", File.ReadAllText(destination));
            }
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
