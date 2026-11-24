using System;
using System.IO;
using System.Linq;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.Animations;
using UnityEditor.SceneManagement;
using UnityEngine;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class AtomicReferenceRenameEditModeTests
    {
        private string _projectRoot;
        private string _tempAssetDir;

        [SetUp]
        public void SetUp()
        {
            _projectRoot = Directory.GetParent(Application.dataPath).FullName;
            _tempAssetDir = "Assets/__VRCForgeAtomicRenameTest_" + Guid.NewGuid().ToString("N").Substring(0, 8);
            Directory.CreateDirectory(Path.Combine(_projectRoot, _tempAssetDir));
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
        }

        [TearDown]
        public void TearDown()
        {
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

        private string CreateFixtureScene(out AnimatorController controller, out AnimationClip clip, out string notesAssetPath, out GameObject oldHat)
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var avatar = new GameObject("Avatar");
            var descriptor = avatar.AddComponent<VRCAvatarDescriptor>();
            var wardrobe = new GameObject("Wardrobe");
            wardrobe.transform.SetParent(avatar.transform, false);
            oldHat = new GameObject("OldHat");
            oldHat.transform.SetParent(wardrobe.transform, false);
            var charm = new GameObject("Charm");
            charm.transform.SetParent(oldHat.transform, false);

            var controllerPath = _tempAssetDir + "/FX.controller";
            controller = AnimatorController.CreateAnimatorControllerAtPath(controllerPath);
            clip = new AnimationClip { name = "ToggleOldHat" };
            var clipPath = _tempAssetDir + "/ToggleOldHat.anim";
            AssetDatabase.CreateAsset(clip, clipPath);
            AnimationUtility.SetEditorCurve(
                clip,
                EditorCurveBinding.FloatCurve("Wardrobe/OldHat", typeof(GameObject), "m_IsActive"),
                AnimationCurve.Constant(0f, 1f, 1f));
            controller.AddMotion(clip);
            EditorUtility.SetDirty(clip);
            EditorUtility.SetDirty(controller);
            AssetDatabase.SaveAssetIfDirty(clip);
            AssetDatabase.SaveAssetIfDirty(controller);

            descriptor.customizeAnimationLayers = true;
            var serializedDescriptor = new SerializedObject(descriptor);
            var baseLayers = serializedDescriptor.FindProperty("baseAnimationLayers");
            Assert.NotNull(baseLayers, "VRCAvatarDescriptor.baseAnimationLayers missing");
            if (baseLayers.arraySize == 0)
            {
                baseLayers.arraySize = 1;
            }
            var fxSlot = baseLayers.GetArrayElementAtIndex(baseLayers.arraySize - 1);
            fxSlot.FindPropertyRelative("isDefault").boolValue = false;
            fxSlot.FindPropertyRelative("isEnabled").boolValue = true;
            fxSlot.FindPropertyRelative("animatorController").objectReferenceValue = controller;
            serializedDescriptor.ApplyModifiedPropertiesWithoutUndo();

            notesAssetPath = _tempAssetDir + "/UnrelatedNotes.txt";
            File.WriteAllText(Path.Combine(_projectRoot, notesAssetPath), "User notes mentioning OldHat directly.");
            AssetDatabase.ImportAsset(notesAssetPath, ImportAssetOptions.ForceSynchronousImport);

            var scenePath = _tempAssetDir + "/TestScene.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
            return scenePath;
        }

        [Test]
        public void Rename_RefusesSamePathReplacementBeforeAnyReferenceWrite()
        {
            var path = CreateFixtureScene(out _, out var clip, out _, out var original);
            var args = new JObject { ["operationKind"] = "game_object", ["scenePath"] = path,
                ["avatarPath"] = "Avatar", ["targetObjectPath"] = "Avatar/Wardrobe/OldHat",
                ["newName"] = "NewHat", ["preview"] = true, ["saveScene"] = false };
            var preview = (VRCForgeToolResult)AtomicReferenceRenameTool.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            args["previewTargetObjectId"] = JObject.FromObject(preview.Payload)["target"]["objectId"];
            original.name = "MovedByUser";
            var replacement = new GameObject("OldHat");
            replacement.transform.SetParent(original.transform.parent, false);
            args["preview"] = false;
            args["saveScene"] = true;
            var result = (VRCForgeToolResult)AtomicReferenceRenameTool.HandleCommand(args);
            Assert.AreEqual("target_changed", result.ErrorCode);
            var facts = JObject.FromObject(result.Payload);
            Assert.AreEqual("not_executed", (string)facts["status"]);
            Assert.AreEqual(false, (bool?)facts["mutationStarted"]);
            Assert.AreEqual("OldHat", replacement.name);
            Assert.AreEqual("MovedByUser", original.name);
            CollectionAssert.AreEqual(new[] { "Wardrobe/OldHat" }, AnimationUtility.GetCurveBindings(clip).Select(b => b.path));
        }

        [TestCase(true)]
        [TestCase(false)]
        public void Rename_ChecksPreviewInstanceUntilSceneReopens(bool reopen)
        {
            var path = CreateFixtureScene(out _, out var clip, out _, out var original);
            var args = new JObject { ["operationKind"] = "game_object", ["scenePath"] = path,
                ["avatarPath"] = "Avatar", ["targetObjectPath"] = "Avatar/Wardrobe/OldHat",
                ["newName"] = "NewHat", ["preview"] = true, ["saveScene"] = false };
            var result = (VRCForgeToolResult)AtomicReferenceRenameTool.HandleCommand(args);
            Assert.IsTrue(result.IsSuccessful, result.Message);
            var target = JObject.FromObject(result.Payload)["target"];
            args["previewTargetObjectId"] = target["objectId"];
            args["previewInstances"] = target["previewInstances"];
            var oldId = original.GetInstanceID();
            GameObject current;
            if (reopen)
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                EditorSceneManager.OpenScene(path);
                current = GameObject.Find("Avatar/Wardrobe/OldHat");
            }
            else
            {
                var parent = original.transform.parent;
                UnityEngine.Object.DestroyImmediate(original);
                current = new GameObject("OldHat");
                current.transform.SetParent(parent, false);
            }
            Assert.AreNotEqual(oldId, current.GetInstanceID());
            args["preview"] = false;
            args["saveScene"] = true;
            result = (VRCForgeToolResult)AtomicReferenceRenameTool.HandleCommand(args);
            if (reopen) Assert.IsTrue(result.IsSuccessful, result.Message);
            else
            {
                Assert.AreEqual("target_changed", result.ErrorCode, result.Message);
                StringAssert.Contains("预览时的物体已删除，现在这个是新建的", result.Message);
                Assert.AreEqual(false, (bool?)JObject.FromObject(result.Payload)["mutationStarted"]);
            }
            Assert.AreEqual(reopen ? "NewHat" : "OldHat", current.name);
            CollectionAssert.AreEqual(new[] { reopen ? "Wardrobe/NewHat" : "Wardrobe/OldHat" },
                AnimationUtility.GetCurveBindings(clip).Select(b => b.path));
        }

        [TestCase(true)]
        [TestCase(false)]
        public void Rename_UsesPreviewParameterDefinitionGuid(bool replace)
        {
            var path = CreateFixtureScene(out var controller, out _, out _, out var hat);
            controller.AddParameter("OldFlag", AnimatorControllerParameterType.Bool);
            AssetDatabase.SaveAssetIfDirty(controller);
            var descriptor = hat.GetComponentInParent<VRCAvatarDescriptor>();
            var definitions = ScriptableObject.CreateInstance<VRCExpressionParameters>();
            definitions.parameters = new[] { new VRCExpressionParameters.Parameter { name = "OldFlag" } };
            AssetDatabase.CreateAsset(definitions, _tempAssetDir + "/Original.asset");
            descriptor.expressionParameters = definitions;
            var args = new JObject { ["operationKind"] = "parameter", ["scenePath"] = path,
                ["avatarPath"] = "Avatar", ["oldParameterName"] = "OldFlag", ["newParameterName"] = "NewFlag",
                ["preview"] = true, ["saveScene"] = false };
            var preview = (VRCForgeToolResult)AtomicReferenceRenameTool.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            args["previewDefinitionAssetGuid"] = JObject.FromObject(preview.Payload)["target"]["definitionAssetGuid"];
            if (replace)
            {
                var other = UnityEngine.Object.Instantiate(definitions);
                AssetDatabase.CreateAsset(other, _tempAssetDir + "/Other.asset");
                descriptor.expressionParameters = other;
            }
            args["preview"] = false;
            args["saveScene"] = true;
            var result = (VRCForgeToolResult)AtomicReferenceRenameTool.HandleCommand(args);
            if (replace)
            {
                Assert.AreEqual("target_changed", result.ErrorCode);
                Assert.AreEqual(false, (bool?)JObject.FromObject(result.Payload)["mutationStarted"]);
                Assert.AreEqual("OldFlag", definitions.parameters.Single().name);
                Assert.AreEqual("OldFlag", descriptor.expressionParameters.parameters.Single().name);
                Assert.AreEqual("OldFlag", controller.parameters.Single().name);
            }
            else
            {
                Assert.IsTrue(result.IsSuccessful, result.Message);
                Assert.AreEqual("NewFlag", definitions.parameters.Single().name);
                Assert.AreEqual("NewFlag", controller.parameters.Single().name);
            }
        }

        [Test]
        public void ObjectRename_LiveScansReferenceAddedAfterPreview_ReportsUnhandledFile_AndAllowsDirtyScene()
        {
            var scenePath = CreateFixtureScene(out var controller, out var clip, out var notesAssetPath, out var oldHat);

            var previewRaw = AtomicReferenceRenameTool.HandleCommand(new JObject
            {
                ["operationKind"] = "game_object",
                ["scenePath"] = scenePath,
                ["avatarPath"] = "Avatar",
                ["targetObjectPath"] = "Avatar/Wardrobe/OldHat",
                ["newName"] = "NewHat",
                ["preview"] = true,
                ["saveScene"] = false
            }) as VRCForgeToolResult;
            Assert.NotNull(previewRaw);
            Assert.IsTrue(previewRaw.IsSuccessful, previewRaw.Message);
            var previewPayload = JObject.FromObject(previewRaw.Payload);
            Assert.IsTrue(previewPayload.Value<int>("unhandledFileCount") >= 1);
            var previewUnhandled = previewPayload["unhandledFiles"].Values<string>().ToList();
            CollectionAssert.Contains(previewUnhandled, notesAssetPath);
            Assert.AreEqual(2, previewPayload["references"].Count(), "Preview should list m_Name + initial clip binding");

            // Simulate work happening between preview and apply:
            // 1. Add a second animation binding to OldHat/Charm
            // 2. Make an unrelated scene object dirty
            AnimationUtility.SetEditorCurve(
                clip,
                EditorCurveBinding.FloatCurve("Wardrobe/OldHat/Charm", typeof(GameObject), "m_IsActive"),
                AnimationCurve.Constant(0f, 1f, 1f));
            EditorUtility.SetDirty(clip);
            AssetDatabase.SaveAssetIfDirty(clip);
            var unrelatedObj = new GameObject("UnrelatedDirtyMarker");
            EditorUtility.SetDirty(unrelatedObj);

            var applyRaw = AtomicReferenceRenameTool.HandleCommand(new JObject
            {
                ["previewTargetObjectId"] = previewPayload["target"]["objectId"],
                ["operationKind"] = "game_object",
                ["scenePath"] = scenePath,
                ["avatarPath"] = "Avatar",
                ["targetObjectPath"] = "Avatar/Wardrobe/OldHat",
                ["newName"] = "NewHat",
                ["preview"] = false,
                ["saveScene"] = true,
                ["expectedProjectPath"] = _projectRoot,
                ["expectedSceneGuid"] = previewPayload["scene"].Value<string>("guid"),
                ["expectedAvatarObjectId"] = previewPayload["avatar"].Value<string>("objectId")
            }) as VRCForgeToolResult;

            Assert.NotNull(applyRaw);
            Assert.IsTrue(applyRaw.IsSuccessful, applyRaw.Message);
            var applyPayload = JObject.FromObject(applyRaw.Payload);
            Assert.IsTrue(applyPayload.Value<bool>("verified"));
            Assert.IsTrue(applyPayload.Value<bool>("saved"));
            Assert.AreEqual(3, applyPayload["references"].Count(), "Apply must live-scan and rename all 3 references including the one added after preview");
            var appliedPaths = applyPayload["references"].Select(r => r.Value<string>("after")).ToList();
            CollectionAssert.Contains(appliedPaths, "Avatar/Wardrobe/NewHat");
            CollectionAssert.Contains(appliedPaths, "Avatar/Wardrobe/NewHat/Charm");
            CollectionAssert.Contains(applyPayload["unhandledFiles"].Values<string>().ToList(), notesAssetPath);

            Assert.AreEqual("NewHat", oldHat.name);
            var updatedBindings = AnimationUtility.GetCurveBindings(clip).Select(b => b.path).OrderBy(p => p).ToArray();
            CollectionAssert.AreEqual(new[] { "Wardrobe/NewHat", "Wardrobe/NewHat/Charm" }, updatedBindings);
        }

        [Test]
        public void ObjectRename_WhenTargetManuallyChangedBeforeApply_ReturnsNotExecutedTargetChanged()
        {
            var scenePath = CreateFixtureScene(out _, out _, out _, out var oldHat);

            var previewRaw = AtomicReferenceRenameTool.HandleCommand(new JObject
            {
                ["operationKind"] = "game_object",
                ["scenePath"] = scenePath,
                ["avatarPath"] = "Avatar",
                ["targetObjectPath"] = "Avatar/Wardrobe/OldHat",
                ["newName"] = "NewHat",
                ["preview"] = true,
                ["saveScene"] = false
            }) as VRCForgeToolResult;
            Assert.NotNull(previewRaw);
            Assert.IsTrue(previewRaw.IsSuccessful, previewRaw.Message);
            var previewPayload = JObject.FromObject(previewRaw.Payload);

            // Simulate user manually renaming OldHat before apply
            oldHat.name = "UserManualHat";
            EditorUtility.SetDirty(oldHat);

            var applyRaw = AtomicReferenceRenameTool.HandleCommand(new JObject
            {
                ["previewTargetObjectId"] = previewPayload["target"]["objectId"],
                ["operationKind"] = "game_object",
                ["scenePath"] = scenePath,
                ["avatarPath"] = "Avatar",
                ["targetObjectPath"] = "Avatar/Wardrobe/OldHat",
                ["newName"] = "NewHat",
                ["preview"] = false,
                ["saveScene"] = true,
                ["expectedProjectPath"] = _projectRoot,
                ["expectedSceneGuid"] = previewPayload["scene"].Value<string>("guid"),
                ["expectedAvatarObjectId"] = previewPayload["avatar"].Value<string>("objectId")
            }) as VRCForgeToolResult;

            Assert.NotNull(applyRaw);
            Assert.IsFalse(applyRaw.IsSuccessful);
            Assert.AreEqual("target_changed", applyRaw.ErrorCode);
            var failurePayload = JObject.FromObject(applyRaw.Payload);
            Assert.AreEqual("not_executed", failurePayload.Value<string>("status"));
            Assert.AreEqual("target_changed", failurePayload.Value<string>("reason"));
            Assert.IsFalse(failurePayload.Value<bool>("mutationStarted"));
            Assert.AreEqual("UserManualHat", oldHat.name, "User's manual rename must not be overwritten");
        }
    }
}
