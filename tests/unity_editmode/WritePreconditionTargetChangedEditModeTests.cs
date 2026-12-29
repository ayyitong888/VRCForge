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

        private static JObject RequireSuccess(object raw)
        {
            var result = (VRCForgeToolResult)raw;
            Assert.IsTrue(result.IsSuccessful, result.Message);
            return JObject.FromObject(result.Payload);
        }

        [Test]
        public void GenericSceneTools_UseExactSourceAndParentAcrossDuplicatePaths()
        {
            var sceneA = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var other = new GameObject("Object");
            Assert.IsTrue(EditorSceneManager.SaveScene(sceneA, _tempAssetDir + "/Other.unity"));
            var sceneB = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Additive);
            SceneManager.SetActiveScene(sceneB);
            var source = new GameObject("Object");
            var wrongParent = new GameObject("Parent");
            var parent = new GameObject("Parent");
            var scenePath = _tempAssetDir + "/Target.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(sceneB, scenePath));
            var sourceId = GlobalObjectId.GetGlobalObjectIdSlow(source).ToString();
            var parentId = GlobalObjectId.GetGlobalObjectIdSlow(parent).ToString();

            var ambiguous = (VRCForgeToolResult)RenameGameObjectTool.HandleCommand(new JObject {
                ["gameObjectPath"] = "Object", ["newName"] = "WouldBeWrong" });
            Assert.IsFalse(ambiguous.IsSuccessful);
            Assert.AreEqual(2, ((JArray)JObject.FromObject(ambiguous.Payload)["candidates"]).Count);
            RequireSuccess(AddComponentTool.HandleCommand(new JObject { ["gameObjectPath"] = "Object",
                ["scenePath"] = scenePath, ["componentType"] = typeof(CanvasGroup).FullName }));
            Assert.IsNull(other.GetComponent<CanvasGroup>());
            Assert.IsNotNull(source.GetComponent<CanvasGroup>());
            RequireSuccess(RenameGameObjectTool.HandleCommand(new JObject { ["globalObjectId"] = sourceId, ["newName"] = "Renamed" }));
            RequireSuccess(SetGameObjectActiveTool.HandleCommand(new JObject { ["globalObjectId"] = sourceId, ["active"] = false }));
            var moved = RequireSuccess(ReparentGameObjectTool.HandleCommand(new JObject { ["globalObjectId"] = sourceId,
                ["newParentGlobalObjectId"] = parentId, ["newParentScenePath"] = scenePath }));
            Assert.AreEqual(parentId, (string)moved["newParentGlobalObjectId"]);
            Assert.AreEqual(parent.transform, source.transform.parent);
            Assert.IsFalse(source.activeSelf);
            Assert.AreEqual("Object", other.name);
            Assert.AreEqual(0, wrongParent.transform.childCount);
            RequireSuccess(RemoveComponentTool.HandleCommand(new JObject { ["globalObjectId"] = sourceId,
                ["componentType"] = typeof(CanvasGroup).FullName }));
            Assert.IsNull(source.GetComponent<CanvasGroup>());
        }

        [Test]
        public void ComponentFieldBatchValidatesBeforeWritingAndPreservesAnEditedListElement()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var owner = new GameObject("Owner").AddComponent<SceneSerializedLeafTestComponent>();
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, _tempAssetDir + "/Batch.unity"));
            var args = new JObject { ["gameObjectPath"] = "Owner", ["componentType"] = owner.GetType().FullName,
                ["changes"] = new JArray(
                    new JObject { ["propertyPath"] = "count", ["value"] = 3 },
                    new JObject { ["propertyPath"] = "missing", ["value"] = new JArray(new JObject { ["weight"] = 0.5f }) }) };
            Assert.IsFalse(((VRCForgeToolResult)SetPropertyTool.HandleCommand(args)).IsSuccessful);
            Assert.AreEqual(0, owner.count);
            args["changes"][1]["propertyPath"] = "entries";
            var receipt = RequireSuccess(SetPropertyTool.HandleCommand(args));
            Assert.AreEqual(0.5f, (float)receipt["changes"][1]["after"][0]["weight"]);
            Assert.AreEqual(3, owner.count);
            owner.entries[0].weight = 0.5000001f;
            var rollback = RequireSuccess(SceneMutationJournal.Rollback(new[] { (string)receipt["sceneMutationJournalId"] }));
            Assert.AreEqual(1, (int)rollback["revertedCount"]);
            Assert.AreEqual(1, (int)rollback["skippedCount"]);
            Assert.AreEqual(0, owner.count);
            Assert.AreEqual(0.5000001f, owner.entries[0].weight);
        }

        [Test]
        public void CleanSceneSavePreviewCannotWriteLaterSceneEdits()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var path = _tempAssetDir + "/Clean.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, path));
            var request = new JObject { ["action"] = "save", ["scenePath"] = path, ["preview"] = true };
            var preview = RequireSuccess(SceneSaveTool.HandleCommand(request));
            Assert.IsFalse((bool)preview["effect"]["saveCallbacksMayAffectOtherAssets"]);
            request.Merge(preview["applyBinding"]);
            request["preview"] = false;
            var original = File.ReadAllBytes(path);
            new GameObject("New user edit");
            EditorSceneManager.MarkSceneDirty(scene);
            var save = (VRCForgeToolResult)SceneSaveTool.HandleCommand(request);
            Assert.AreEqual("target_changed", save.ErrorCode);
            Assert.IsTrue(scene.isDirty);
            CollectionAssert.AreEqual(original, File.ReadAllBytes(path));
        }

        [Test]
        public void GenericSceneTools_WriteOnlyExistingManagedReferenceLeafWithUndo()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var owner = new GameObject("Owner").AddComponent<SceneSerializedLeafTestComponent>();
            var scenePath = _tempAssetDir + "/Leaf.unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));
            var args = new JObject { ["gameObjectPath"] = "Owner", ["scenePath"] = scenePath,
                ["componentType"] = typeof(SceneSerializedLeafTestComponent).FullName,
                ["serializedPropertyPath"] = "settings.weight", ["value"] = 0.75f };
            var scopeRequest = (JObject)args.DeepClone();
            scopeRequest["includeCheckpointScope"] = true;
            var scope = RequireSuccess(GetPropertyTool.HandleCommand(scopeRequest));
            Assert.AreEqual("project", (string)scope["checkpointScope"]["archiveScope"]);
            var receipt = RequireSuccess(SetPropertyTool.HandleCommand(args));
            Assert.IsTrue((bool)receipt["readbackVerified"]);
            Assert.IsNotEmpty((string)receipt["sceneMutationJournalId"]);
            Assert.AreEqual(0.75f, owner.settings.weight);
            Undo.PerformUndo();
            Assert.AreEqual(0.25f, owner.settings.weight);
            args["serializedPropertyPath"] = "settings";
            Assert.IsFalse(((VRCForgeToolResult)SetPropertyTool.HandleCommand(args)).IsSuccessful);
        }

        [Test]
        public void RendererMaterials_AlreadySatisfiedSingleAndBatchAvoidUndoAndDirtyScene()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var renderer = new GameObject("Renderer").AddComponent<MeshRenderer>();
            var redPath = _tempAssetDir + "/Red.mat";
            var bluePath = _tempAssetDir + "/Blue.mat";
            var red = new Material(Shader.Find("Standard"));
            var blue = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(red, redPath);
            AssetDatabase.CreateAsset(blue, bluePath);
            renderer.sharedMaterials = new[] { red, red };
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, _tempAssetDir + "/Materials.unity"));
            var undoBefore = Undo.GetCurrentGroup();
            var single = new JObject { ["rendererPath"] = "Renderer", ["slotIndex"] = 0,
                ["newMaterialAssetPath"] = redPath, ["preview"] = true };
            var singlePreview = RequireSuccess(RendererMaterialSlotTool.HandleCommand(single));
            Assert.IsFalse((bool)singlePreview["changed"]);
            single["rendererComponentId"] = singlePreview["rendererComponentId"];
            single["preview"] = false;
            var unchanged = RequireSuccess(RendererMaterialSlotTool.HandleCommand(single));
            Assert.AreEqual("no_change", (string)unchanged["commitState"]);
            Assert.AreEqual(undoBefore, Undo.GetCurrentGroup());
            Assert.IsFalse(scene.isDirty);

            var assignments = new JArray(
                new JObject { ["rendererPath"] = "Renderer", ["rendererComponentId"] = single["rendererComponentId"], ["slotIndex"] = 0, ["newMaterialAssetPath"] = redPath },
                new JObject { ["rendererPath"] = "Renderer", ["rendererComponentId"] = single["rendererComponentId"], ["slotIndex"] = 1, ["newMaterialAssetPath"] = bluePath });
            JObject RunBatch()
            {
                var batch = new JObject { ["assignments"] = assignments, ["preview"] = true };
                var plan = RequireSuccess(RendererMaterialSlotTool.HandleCommand(batch))["plan"];
                batch["preview"] = false;
                batch["previewScene"] = plan["scene"];
                batch["previewAssignments"] = plan["assignments"];
                return RequireSuccess(RendererMaterialSlotTool.HandleCommand(batch));
            }
            var mixed = RunBatch();
            Assert.AreEqual(1, (int)mixed["changedAssignmentCount"]);
            CollectionAssert.AreEqual(new[] { red, blue }, renderer.sharedMaterials);
            var finalUndo = Undo.GetCurrentGroup();
            var noChange = RunBatch();
            Assert.AreEqual(0, (int)noChange["changedAssignmentCount"]);
            Assert.AreEqual("no_change", (string)noChange["commitState"]);
            Assert.AreEqual(finalUndo, Undo.GetCurrentGroup());
        }

        [Test]
        public void ParameterPackingReadsInstalledCompressorCapability()
        {
            var method = typeof(ParameterBitPackingTool).GetMethod("CaptureCapability",
                System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic);
            var package = UnityEditor.PackageManager.PackageInfo.FindForAssetPath("Packages/com.vrcfury.vrcfury/package.json");
            if (package == null)
            {
                var error = Assert.Throws<System.Reflection.TargetInvocationException>(() => method.Invoke(null, null));
                StringAssert.Contains("package", error.InnerException.Message);
                return;
            }
            var result = method.Invoke(null, null);
            var payload = result.GetType().GetMethod("ToPayload",
                System.Reflection.BindingFlags.Instance | System.Reflection.BindingFlags.NonPublic).Invoke(result, null);
            var facts = JObject.FromObject(payload);
            Assert.AreEqual(package.version, (string)facts["packageVersion"]);
            Assert.AreEqual("VF.Hooks.ParameterCompressorHook", (string)facts["registeredHookType"]);
            Assert.AreEqual(1, (int)facts["registeredHookCount"]);
        }

        [SetUp]
        public void SetUp()
        {
            SceneMutationJournal.ClearAllSnapshots();
            _projectRoot = Directory.GetParent(Application.dataPath).FullName;
            _tempAssetDir = "Assets/__VRCForgeEditModeTargetTest_" + Guid.NewGuid().ToString("N").Substring(0, 8);
            Directory.CreateDirectory(Path.Combine(_projectRoot, _tempAssetDir));
            AssetDatabase.Refresh(ImportAssetOptions.ForceSynchronousImport);
        }

        [Test]
        public void ApprovalPreview_RestoreBackedUpBytesOnlyOnApply()
        {
            var path = _tempAssetDir + "/restore.txt";
            var disk = Path.Combine(_projectRoot, path);
            File.WriteAllText(disk, "before");
            AssetDatabase.ImportAsset(path);
            var saved = (VRCForgeToolResult)ConsoleTools.HandleCommand(new JObject {
                ["assetPaths"] = new JArray(path), ["includeOpenScenes"] = false
            });
            Assert.IsTrue(saved.IsSuccessful, saved.Message);
            var args = new JObject { ["backupPath"] = JObject.FromObject(saved.Payload)["backup_path"],
                ["assetPaths"] = new JArray(path), ["allowOverwriteChanged"] = true, ["refreshAssets"] = false,
                ["preview"] = true };
            File.WriteAllText(disk, "after");
            var preview = (VRCForgeToolResult)PrefabTools.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            Assert.AreEqual("after", File.ReadAllText(disk));
            args["preview"] = false;
            var applied = (VRCForgeToolResult)PrefabTools.HandleCommand(args);
            Assert.IsTrue(applied.IsSuccessful, applied.Message);
            Assert.AreEqual("before", File.ReadAllText(disk));
        }

        [Test]
        public void LivePage_ReadsRenamedChildAtContinuation()
        {
            var avatar = new GameObject("AvatarPage", typeof(MeshRenderer));
            try
            {
                var child = new GameObject("OldChild");
                child.transform.SetParent(avatar.transform);
                var request = new JObject { ["avatarPath"] = avatar.name, ["outputPath"] = "",
                    ["refreshAssets"] = false, ["maxItems"] = 1 };
                var first = (VRCForgeToolResult)GameObjectTools.HandleCommand(request);
                Assert.IsTrue(first.IsSuccessful, first.Message);
                var next = (JObject)JObject.FromObject(first.Payload)["nextRequest"];
                child.name = "RenamedChild";
                var second = (VRCForgeToolResult)GameObjectTools.HandleCommand(next);
                Assert.IsTrue(second.IsSuccessful, second.Message);
                Assert.AreEqual(child.name, (string)JObject.FromObject(second.Payload)["items"][0]["object_name"]);
            }
            finally { UnityEngine.Object.DestroyImmediate(avatar); }
        }

        [Test]
        public void LargePage_PrefabOffsetBeyond4096ReturnsCurrentRows()
        {
            var path = _tempAssetDir + "/paged.prefab";
            var obj = new GameObject("Page", typeof(MeshRenderer));
            try { PrefabUtility.SaveAsPrefabAsset(obj, path); }
            finally { UnityEngine.Object.DestroyImmediate(obj); }
            var result = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(new JObject {
                ["assetPath"] = path, ["includeObjects"] = true, ["includeRendererMaterials"] = true,
                ["objectOffset"] = 4097, ["rendererOffset"] = 4097 });
            Assert.IsTrue(result.IsSuccessful, result.Message);
            var data = JObject.FromObject(result.Payload);
            Assert.IsEmpty((JArray)data["rendererMaterialListing"]["renderers"]);
            Assert.IsEmpty((JArray)data["objectListing"]["objects"]);
        }

        [Test]
        public void LargePage_ReadsAllSlotsFromLargePrefab()
        {
            var path = _tempAssetDir + "/slots.prefab";
            var obj = new GameObject("Slots", typeof(MeshRenderer));
            try
            {
                obj.GetComponent<MeshRenderer>().sharedMaterials = new Material[12000];
                PrefabUtility.SaveAsPrefabAsset(obj, path);
            }
            finally { UnityEngine.Object.DestroyImmediate(obj); }
            var args = new JObject { ["assetPath"] = path, ["includeRendererMaterials"] = true };
            var count = 0;
            do
            {
                var result = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(args);
                Assert.IsTrue(result.IsSuccessful, result.Message);
                var page = JObject.FromObject(result.Payload);
                Assert.AreEqual("UnityEngine.GameObject", (string)page["assetType"]);
                Assert.IsNotNull(page["isOpenInEditor"]);
                var slots = (JArray)page["rendererMaterialListing"]["renderers"][0]["materials"];
                Assert.IsNotEmpty(slots);
                foreach (var slot in slots) Assert.AreEqual(count++, (int)slot["slotIndex"]);
                args = page["nextRequest"]?["arguments"] as JObject;
                Assert.AreEqual(args != null, page.Value<bool>("hasMore"));
                Assert.AreEqual(args != null, page.Value<bool>("truncated"));
            } while (args != null);
            Assert.AreEqual(12000, count);
        }

        [Test]
        public void LargePage_ObservationContinuesCapturedClips()
        {
            var runtime = typeof(RuntimeObservationStatusTool).Assembly.GetType("VRCForge.Editor.RuntimeObservation");
            var flags = System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static;
            var clipInfo = new AnimatorClipInfo[18];
            var capture = (JObject)runtime.GetMethod("ClipSnapshot", flags).Invoke(null, new object[] {clipInfo});
            Assert.AreEqual(18, ((JArray)capture["clips"]).Count);
            var project = runtime.GetMethod("PageDetails", flags);
            for (int page = 0; page < 2; page++)
            {
                var receipt = new JObject { ["jobId"] = "job", ["avatarPath"] = "Avatar",
                    ["frames"] = new JArray(new JObject { ["currentClips"] = capture.DeepClone() }) };
                project.Invoke(null, new object[] { receipt, page });
                Assert.AreEqual(page == 0 ? 16 : 2, ((JArray)receipt["frames"][0]["currentClips"]["clips"]).Count);
                Assert.AreEqual(page == 0, receipt.Value<bool>("hasMore"));
                if (page == 0) Assert.AreEqual(1, (int)receipt["nextRequest"]["arguments"]["detailPage"]);
            }
        }

        [Test]
        public void LargePage_ImportedTextMatchesContinueAfterThirtyTwo()
        {
            var path = _tempAssetDir + "/children.asset";
            var main = new AnimationClip();
            AssetDatabase.CreateAsset(main, path);
            var text = new TextAsset(new string('x', 4 * 1024 * 1024) + new string('y', 38));
            AssetDatabase.AddObjectToAsset(text, main);
            AssetDatabase.SaveAssetIfDirty(main);
            Assert.IsTrue(AssetDatabase.TryGetGUIDAndLocalFileIdentifier(text, out string guid, out long id));
            var args = new JObject { ["assetPath"] = path, ["localFileId"] = id.ToString(),
                ["importedTextSearch"] = new JObject { ["literal"] = "y", ["maxMatches"] = 32 } };
            int count = 0;
            do
            {
                var output = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(args);
                Assert.IsTrue(output.IsSuccessful, output.Message);
                var page = JObject.FromObject(output.Payload);
                foreach (var row in (JArray)page["importedTextSearch"]["matches"])
                    Assert.AreEqual(4 * 1024 * 1024 + count++, (int)row["matchStartCharacter"]);
                args = page["nextRequest"]?["arguments"] as JObject;
                Assert.AreEqual(args != null, page.Value<bool>("hasMore"));
            } while (args != null);
            Assert.AreEqual(38, count);
        }

        [Test]
        public void Carbon63_SetupPreviewAcceptsTargetIdentity()
        {
            var method = typeof(VRCForgeMcpCoreServer).GetMethod("HasStrictSetupOutfitPreviewRequest",
                System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic);
            var args = new JObject { ["avatarPath"] = "Avatar", ["outfitPath"] = "Avatar/Coat",
                ["preview"] = true, ["saveScene"] = false, ["targetGlobalObjectId"] = "the-bound-id" };
            Assert.IsTrue((bool)method.Invoke(null, new object[]{args}));
            args["preview"] = false;
            Assert.IsFalse((bool)method.Invoke(null, new object[]{args}));
        }

        private Shader ImportKeywordTestShader()
        {
            var path = _tempAssetDir + "/Scoped.shader";
            File.WriteAllText(path, @"Shader ""Hidden/VRCForge/ScopedKeyword"" {
Properties { _MainTex (""Texture"", 2D) = ""white"" {} }
SubShader { Pass { CGPROGRAM
#pragma vertex vert
#pragma fragment frag
#pragma shader_feature_local _EMISSION
float4 vert(float4 pos : POSITION) : SV_POSITION { return pos; }
float4 frag() : SV_Target { return 1; }
ENDCG } } }");
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            return AssetDatabase.LoadAssetAtPath<Shader>(path);
        }

        [Test]
        public void Carbon63_DirtyMaterialTexturePreviewPreservesUnsavedQueue()
        {
            var material = new Material(ImportKeywordTestShader());
            var path = _tempAssetDir + "/dirty.mat";
            var texturePath = _tempAssetDir + "/tex.asset";
            AssetDatabase.CreateAsset(material, path);
            AssetDatabase.CreateAsset(new Texture2D(2, 2), texturePath);
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            material = AssetDatabase.LoadAssetAtPath<Material>(path);
            material.renderQueue = 2987;
            EditorUtility.SetDirty(material);
            Assert.AreEqual(2987, material.renderQueue, "dirty queue before preview");
            var args = new JObject { ["materialAssetPath"] = path, ["propertyName"] = "_MainTex",
                ["textureAssetPath"] = texturePath, ["preview"] = true };
            var result = (VRCForgeToolResult)MaterialTextureTool.HandleCommand(args);
            Assert.IsTrue(result.IsSuccessful, result.Message);
            Assert.AreEqual(2987, material.renderQueue);
            Assert.IsTrue(EditorUtility.IsDirty(material));
        }

        [TestCase(false)]
        [TestCase(true)]
        public void Carbon63_KeywordChecksOnlyTheEditedKeyword(bool editKeyword)
        {
            var shader = ImportKeywordTestShader();
            var material = new Material(shader);
            var path = _tempAssetDir + "/keyword.mat";
            AssetDatabase.CreateAsset(material, path);
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            material = AssetDatabase.LoadAssetAtPath<Material>(path);
            var args = new JObject { ["preview"] = true, ["materialAssetPath"] = path, ["expectedProjectPath"] = _projectRoot,
                ["keywordChanges"] = new JArray(new JObject { ["keyword"] = "_EMISSION", ["enabled"] = true }) };
            var preview = (VRCForgeToolResult)UnityMaterialKeywordEdit.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            args["expectedKeywordEvidence"] = JObject.FromObject(preview.Payload)["before"];
            args["preview"] = false;
            material.renderQueue = 2981;
            if (editKeyword) material.EnableKeyword("_EMISSION");
            EditorUtility.SetDirty(material);
            var result = (VRCForgeToolResult)UnityMaterialKeywordEdit.HandleCommand(args);
            if (editKeyword)
            {
                Assert.IsFalse(result.IsSuccessful);
                StringAssert.Contains("target_changed", JObject.FromObject(result.Payload).ToString());
            }
            else
            {
                Assert.IsTrue(result.IsSuccessful, result.Message);
                material = AssetDatabase.LoadAssetAtPath<Material>(path);
                Assert.IsTrue(material.IsKeywordEnabled("_EMISSION"), "enabled in independently reloaded material");
            }
            Assert.AreEqual(2981, material.renderQueue);
        }

        [TestCase(false)]
        [TestCase(true)]
        public void Carbon63_UnchangedMaterialFieldKeepsOtherUnsavedEdits(bool keyword)
        {
            var path = _tempAssetDir + "/unchanged.mat";
            var texturePath = _tempAssetDir + "/source.asset";
            var texture = new Texture2D(2, 2);
            AssetDatabase.CreateAsset(texture, texturePath);
            var material = new Material(ImportKeywordTestShader());
            material.SetTexture("_MainTex", texture);
            AssetDatabase.CreateAsset(material, path);
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            material = AssetDatabase.LoadAssetAtPath<Material>(path);
            var bytes = File.ReadAllBytes(path);
            material.renderQueue = 2993;
            EditorUtility.SetDirty(material);
            var args = new JObject { ["preview"] = true, ["materialAssetPath"] = path, ["expectedProjectPath"] = _projectRoot };
            if (keyword) args["keywordChanges"] = new JArray(new JObject { ["keyword"] = "_EMISSION", ["enabled"] = false });
            else { args["propertyName"] = "_MainTex"; args["textureAssetPath"] = texturePath; }
            var preview = (VRCForgeToolResult)(keyword ? UnityMaterialKeywordEdit.HandleCommand(args) : MaterialTextureTool.HandleCommand(args));
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            if (keyword) args["expectedKeywordEvidence"] = JObject.FromObject(preview.Payload)["before"];
            args["preview"] = false;
            var result = (VRCForgeToolResult)(keyword ? UnityMaterialKeywordEdit.HandleCommand(args) : MaterialTextureTool.HandleCommand(args));
            Assert.IsTrue(result.IsSuccessful, result.Message);
            CollectionAssert.AreEqual(bytes, File.ReadAllBytes(path));
            Assert.AreEqual(2993, material.renderQueue);
            Assert.IsTrue(EditorUtility.IsDirty(material));
            Assert.AreEqual(true, (bool)JObject.FromObject(result.Payload)["persistedReadback"]);
        }

        [TestCase(false)]
        [TestCase(true)]
        public void Carbon63_PackingSaveScopePreservesDirtyOriginal(bool fail)
        {
            var sourcePath = _tempAssetDir + "/original.anim";
            var outputPath = _tempAssetDir + "/built.anim";
            var source = new AnimationClip { frameRate = 24 };
            var output = new AnimationClip { frameRate = 24 };
            AssetDatabase.CreateAsset(source, sourcePath);
            AssetDatabase.CreateAsset(output, outputPath);
            var before = File.ReadAllBytes(sourcePath);
            var beforeOutput = File.ReadAllBytes(outputPath);
            source.frameRate = 43;
            output.frameRate = 53;
            EditorUtility.SetDirty(source);
            EditorUtility.SetDirty(output);
            var type = typeof(SaveNewSceneTool).Assembly.GetType("VRCForge.Editor.NewSceneSaveAssets");
            var restrict = type.GetMethod("RestrictSaves", System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic);
            Assert.NotNull(restrict, "packing save filter");
            Predicate<string> allowed = path => path == outputPath;
            try
            {
                using (new FileStream(sourcePath, FileMode.Open, FileAccess.Read, FileShare.Read))
                using ((IDisposable)restrict.Invoke(null, new object[] { allowed }))
                {
                    AssetDatabase.SaveAssets();
                    if (fail) throw new OperationCanceledException();
                }
            }
            catch (OperationCanceledException) when (fail) { }
            CollectionAssert.AreEqual(before, File.ReadAllBytes(sourcePath));
            Assert.IsTrue(EditorUtility.IsDirty(source));
            Assert.AreEqual(43, source.frameRate);
            CollectionAssert.AreNotEqual(beforeOutput, File.ReadAllBytes(outputPath));
            AssetDatabase.SaveAssets();
            CollectionAssert.AreNotEqual(before, File.ReadAllBytes(sourcePath));
            Assert.IsFalse(EditorUtility.IsDirty(source));
        }

        [UnityEngine.TestTools.UnityTest]
        public System.Collections.IEnumerator Carbon64_ImportJobKeepsVerifiedInputUntilItFinishes()
        {
            var path = _tempAssetDir + "/job-input.txt";
            var source = Path.Combine(_projectRoot, "Temp", "carbon-original-job.unitypackage");
            try
            {
                File.WriteAllText(path, "native job bytes");
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                AssetDatabase.ExportPackage(path, source, ExportPackageOptions.Default);
                Assert.IsTrue(AssetDatabase.DeleteAsset(path));
                var call = (VRCForgeToolResult)UnityPackageImporterTool.HandleCommand(new JObject {
                    ["projectPath"] = _projectRoot, ["unityPackagePath"] = source,
                    ["expectedAssetPaths"] = new JArray(path), ["interactive"] = false });
                Assert.IsNotNull(call.Payload, call.Message);
                var facts = JObject.FromObject(call.Payload);
                var id = (string)facts["jobId"];
                Assert.IsNotEmpty(id, facts.ToString());
                var staged = Path.Combine(Path.GetTempPath(), "VRCForge-import-" + id, Path.GetFileName(source));
                File.Delete(source);
                var deadline = EditorApplication.timeSinceStartup + 30;
                while (facts.Value<bool>("pending") && EditorApplication.timeSinceStartup < deadline)
                {
                    Assert.IsTrue(File.Exists(staged));
                    yield return null;
                    call = (VRCForgeToolResult)UnityPackageImporterTool.HandleCommand(new JObject { ["jobId"] = id });
                    facts = JObject.FromObject(call.Payload);
                }
                Assert.IsTrue(facts.Value<bool>("ok"), facts.ToString());
                Assert.IsFalse(facts.Value<bool>("pending"), facts.ToString());
                Assert.AreEqual("native job bytes", File.ReadAllText(path));
                Assert.IsFalse(File.Exists(staged));
            }
            finally { File.Delete(source); }
        }

        [UnityEngine.TestTools.UnityTest]
        public System.Collections.IEnumerator Carbon64_PreparesActualExportForNativeImport()
        {
            var path = _tempAssetDir + "/package-text.txt";
            var source = Path.Combine(_projectRoot, "Temp", "carbon-packing-source.unitypackage");
            var verified = Path.Combine(_projectRoot, "Temp", "carbon-packing-verified.unitypackage");
            try
            {
                File.WriteAllText(path, "current approved file");
                AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
                AssetDatabase.ExportPackage(path, source, ExportPackageOptions.Default);
                var method = typeof(UnityPackageImporterTool).GetMethod("PrepareImportArchive",
                    System.Reflection.BindingFlags.Static | System.Reflection.BindingFlags.NonPublic);
                Assert.IsNotNull(method);
                method.Invoke(null, new object[] { source, verified, new[] { path },
                    new UnityPackageImporterTool.ImportUnityPackageParameters(), _projectRoot });
                File.Delete(source);
                Assert.IsTrue(AssetDatabase.DeleteAsset(path));
                AssetDatabase.ImportPackage(verified, false);
                var deadline = EditorApplication.timeSinceStartup + 30;
                while (!File.Exists(path) && EditorApplication.timeSinceStartup < deadline) yield return null;
                Assert.IsTrue(File.Exists(path), "Native package import did not restore the exported asset.");
                Assert.AreEqual("current approved file", File.ReadAllText(path));
            }
            finally
            {
                File.Delete(source);
                File.Delete(verified);
            }
        }

        [Test]
        public void Carbon64_ReimportReadsCurrentFileByGuidAndImporter()
        {
            var path = _tempAssetDir + "/current.txt";
            File.WriteAllText(path, "first");
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            var guid = AssetDatabase.AssetPathToGUID(path);
            var items = new JArray(new JObject { ["assetPath"] = path, ["guid"] = guid,
                ["expectedImporterType"] = AssetDatabase.GetDefaultImporter(path).FullName });
            var prepare = typeof(AssetDatabaseRefreshTool).GetMethod("PrepareReimportAssets",
                System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static);
            var approved = (JArray)prepare.Invoke(null, new object[] { items, false });
            File.WriteAllText(path, "second");
            prepare.Invoke(null, new object[] { approved, true });
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            Assert.AreEqual(guid, AssetDatabase.AssetPathToGUID(path));
            Assert.AreEqual("second", AssetDatabase.LoadAssetAtPath<TextAsset>(path).text);
        }

        [Test]
        public void Carbon63_LongSubassetNameRemainsReadable()
        {
            var path = _tempAssetDir + "/objects.asset";
            var main = new AnimationClip();
            var child = new TextAsset("x") { name = new string('q', 8300) };
            AssetDatabase.CreateAsset(main, path);
            AssetDatabase.AddObjectToAsset(child, main);
            AssetDatabase.SaveAssetIfDirty(main);
            var result = (VRCForgeToolResult)GetAssetInfoTool.HandleCommand(new JObject {
                ["assetPath"] = path, ["includeObjects"] = true });
            Assert.IsTrue(result.IsSuccessful, result.Message);
            StringAssert.Contains(child.name, JObject.FromObject(result.Payload)["objectListing"].ToString());
            Assert.IsNull(JObject.FromObject(result.Payload)["objectListing"]["objectLayoutDigest"]);
        }

        [TestCase(false)]
        [TestCase(true)]
        public void CurveWrite_PreservesUnrelatedDirtyCurve(bool targetEdited)
        {
            var path = _tempAssetDir + "/Dirty.anim";
            var clip = new AnimationClip();
            AssetDatabase.CreateAsset(clip, path);
            var other = EditorCurveBinding.FloatCurve("", typeof(Transform), "m_LocalPosition.y");
            AnimationUtility.SetEditorCurve(clip, other, AnimationCurve.Constant(0, 1, 7));
            EditorUtility.SetDirty(clip);
            var request = new JObject { ["assetOnly"] = true, ["clipPath"] = path,
                ["componentType"] = "Transform", ["propertyName"] = "m_LocalPosition.x",
                ["constantFloat"] = 3, ["preview"] = true };
            var preview = (VRCForgeToolResult)WriteAnimationCurveTool.HandleCommand(request);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            request["previewClips"] = JObject.FromObject(preview.Payload)["clipFiles"];
            request["preview"] = false;
            var target = EditorCurveBinding.FloatCurve("", typeof(Transform), "m_LocalPosition.x");
            if (targetEdited) AnimationUtility.SetEditorCurve(clip, target, AnimationCurve.Constant(0, 1, 9));
            var applied = (VRCForgeToolResult)WriteAnimationCurveTool.HandleCommand(request);
            if (targetEdited)
            {
                Assert.AreEqual("target_changed", JObject.FromObject(applied.Payload).Value<string>("reason"));
                Assert.AreEqual(9, AnimationUtility.GetEditorCurve(clip, target).Evaluate(0));
                return;
            }
            Assert.IsTrue(applied.IsSuccessful, applied.Message);
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceSynchronousImport);
            var saved = AssetDatabase.LoadAssetAtPath<AnimationClip>(path);
            Assert.AreEqual(3, AnimationUtility.GetEditorCurve(saved, target).Evaluate(0));
            Assert.AreEqual(7, AnimationUtility.GetEditorCurve(saved, other).Evaluate(0));
        }

        [TestCase(true)]
        [TestCase(false)]
        public void ScalarWrite_UsesOnlyPreviewedProperty(bool changeTarget)
        {
            var path = _tempAssetDir + "/scalar.mat";
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, path);
            var args = new JObject { ["materialAssetPath"] = path, ["expectedProjectPath"] = _projectRoot, ["preview"] = true,
                ["propertyChanges"] = new JArray(new JObject { ["propertyName"] = "_Glossiness", ["value"] = 0.25 }) };
            var preview = (VRCForgeToolResult)MaterialShaderTool.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            args["expectedPropertyEvidence"] = JObject.FromObject(preview.Payload)["before"];
            args["preview"] = false;
            material.SetFloat(changeTarget ? "_Glossiness" : "_Metallic", 0.75f);
            EditorUtility.SetDirty(material);
            var result = (VRCForgeToolResult)MaterialShaderTool.HandleCommand(args);
            if (changeTarget)
            {
                Assert.AreEqual("target_changed", JObject.FromObject(result.Payload).Value<string>("reason"));
                Assert.AreEqual(0.75f, material.GetFloat("_Glossiness"));
                return;
            }
            Assert.IsTrue(result.IsSuccessful, result.Message);
            var saved = AssetDatabase.LoadAssetAtPath<Material>(path);
            Assert.AreEqual(0.25f, saved.GetFloat("_Glossiness"));
            Assert.AreEqual(0.75f, saved.GetFloat("_Metallic"));
        }

        [TestCase(false)]
        [TestCase(true)]
        public void Flatten_BindsParentIdentity(bool replaceParent)
        {
            var path = _tempAssetDir + "/variant.mat";
            var parent = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(parent, _tempAssetDir + "/parent.mat");
            var variant = new Material(parent) { parent = parent };
            AssetDatabase.CreateAsset(variant, path);
            var args = new JObject { ["assetPath"] = path, ["preview"] = true };
            var preview = (VRCForgeToolResult)UnityMaterialVariantFlattenTool.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            args["previewParentGuid"] = AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(parent));
            args["expectedGuid"] = AssetDatabase.AssetPathToGUID(path);
            if (replaceParent)
            {
                var other = new Material(parent.shader);
                AssetDatabase.CreateAsset(other, _tempAssetDir + "/other.mat");
                variant.parent = other;
                EditorUtility.SetDirty(variant);
            }
            else
            {
                parent.SetFloat("_Metallic", 0.75f);
                EditorUtility.SetDirty(parent);
            }
            args["preview"] = false;
            var result = (VRCForgeToolResult)UnityMaterialVariantFlattenTool.HandleCommand(args);
            if (replaceParent)
            {
                Assert.AreEqual("target_changed", JObject.FromObject(result.Payload).Value<string>("reason"));
                Assert.AreEqual("other", variant.parent.name);
                return;
            }
            Assert.IsTrue(result.IsSuccessful, result.Message);
            Assert.IsNull(variant.parent);
            Assert.AreEqual(0.75f, variant.GetFloat("_Metallic"));
            Assert.IsTrue(EditorUtility.IsDirty(parent));
        }

        [Test]
        public void Relocate_UsesSourceGuidAfterMaterialEdit()
        {
            const string from = "Assets/VRCForge/Generated";
            const string to = "Assets/VRCForgeGenerated";
            if (!AssetDatabase.IsValidFolder(from)) AssetDatabase.CreateFolder("Assets/VRCForge", "Generated");
            var name = Guid.NewGuid().ToString("N") + ".mat";
            var source = from + "/" + name;
            var destination = to + "/" + name;
            try
            {
                var material = new Material(Shader.Find("Standard"));
                AssetDatabase.CreateAsset(material, source);
                var guid = AssetDatabase.AssetPathToGUID(source);
                var request = new JObject { ["expectedProjectPath"] = _projectRoot, ["preview"] = true,
                    ["entries"] = new JArray(new JObject { ["sourceAssetPath"] = source,
                        ["destinationAssetPath"] = destination, ["expectedGuid"] = guid }) };
                var preview = (VRCForgeToolResult)RelocateGeneratedAssetsTool.HandleCommand(request);
                Assert.IsTrue(preview.IsSuccessful, preview.Message);
                material.SetFloat("_Metallic", 0.63f);
                EditorUtility.SetDirty(material);
                AssetDatabase.SaveAssetIfDirty(material);
                request["preview"] = false;
                var result = (VRCForgeToolResult)RelocateGeneratedAssetsTool.HandleCommand(request);
                Assert.IsTrue(result.IsSuccessful, result.Message);
                Assert.AreEqual(destination, AssetDatabase.GUIDToAssetPath(guid));
                Assert.AreEqual(0.63f, AssetDatabase.LoadAssetAtPath<Material>(destination).GetFloat("_Metallic"));
            }
            finally { AssetDatabase.DeleteAsset(source); AssetDatabase.DeleteAsset(destination); }
        }

        [TestCase(false)]
        [TestCase(true)]
        public void BatchTexture_UsesOnlyTargetedValues(bool changeTarget)
        {
            var material = new Material(Shader.Find("Standard"));
            var path = _tempAssetDir + "/M.mat";
            var image = _tempAssetDir + "/T.asset";
            AssetDatabase.CreateAsset(material, path);
            AssetDatabase.CreateAsset(new Texture2D(2, 2), image);
            var args = new JObject { ["expectedProjectPath"] = _projectRoot, ["preview"] = true, ["assignments"] = new JArray(
                new JObject { ["materialAssetPath"] = path, ["propertyName"] = "_MainTex", ["textureAssetPath"] = image,
                    ["textureScale"] = new JObject { ["x"] = 2f, ["y"] = 3f } }) };
            var preview = (VRCForgeToolResult)MaterialTextureTool.HandleCommand(args);
            Assert.IsTrue(preview.IsSuccessful, preview.Message);
            args["previewAssignments"] = JObject.FromObject(preview.Payload)["assignments"];
            args["preview"] = false;
            material.SetTextureOffset("_MainTex", new Vector2(0.3f, 0.5f));
            if (changeTarget) material.SetTextureScale("_MainTex", Vector2.zero);
            EditorUtility.SetDirty(material);
            var result = (VRCForgeToolResult)MaterialTextureTool.HandleCommand(args);
            if (changeTarget)
            {
                Assert.IsFalse(result.IsSuccessful);
                StringAssert.Contains("target_changed", JObject.FromObject(result).ToString());
                Assert.AreEqual(Vector2.zero, material.GetTextureScale("_MainTex"));
                Assert.IsNull(material.GetTexture("_MainTex"));
            }
            else
            {
                Assert.IsTrue(result.IsSuccessful, result.Message);
                Assert.AreEqual(new Vector2(2f, 3f), material.GetTextureScale("_MainTex"));
                Assert.AreEqual(image, AssetDatabase.GetAssetPath(material.GetTexture("_MainTex")));
            }
            Assert.AreEqual(new Vector2(0.3f, 0.5f), material.GetTextureOffset("_MainTex"));
        }

        [Test]
        public void MaterialRecovery_RestoresUnsavedQueueWithoutResaving()
        {
            var path = _tempAssetDir + "/Dirty.mat";
            var material = new Material(Shader.Find("Standard"));
            AssetDatabase.CreateAsset(material, path);
            var disk = File.ReadAllBytes(path);
            material.renderQueue = 2401;
            EditorUtility.SetDirty(material);
            var before = MaterialShaderTool.CaptureDirtyMaterial(material);
            material.renderQueue = 2650;
            AssetDatabase.ImportAsset(path, ImportAssetOptions.ForceUpdate);
            material = AssetDatabase.LoadAssetAtPath<Material>(path);
            Assert.IsTrue(MaterialShaderTool.RestoreDirtyMaterial(material, before));
            Assert.AreEqual(2401, material.renderQueue);
            Assert.IsTrue(EditorUtility.IsDirty(material));
            CollectionAssert.AreEqual(disk, File.ReadAllBytes(path));
        }

        [Test]
        public void CurveRecovery_RestoresUserDirtyCurveAndOriginalDisk()
        {
            var path = _tempAssetDir + "/Rollback.anim";
            var clip = new AnimationClip();
            AssetDatabase.CreateAsset(clip, path);
            var binding = EditorCurveBinding.FloatCurve("", typeof(Transform), "m_LocalPosition.x");
            AnimationUtility.SetEditorCurve(clip, binding, AnimationCurve.Constant(0, 1, 1));
            AssetDatabase.SaveAssetIfDirty(clip);
            var originalDisk = File.ReadAllBytes(path);
            AnimationUtility.SetEditorCurve(clip, binding, AnimationCurve.Constant(0, 1, 5));
            EditorUtility.SetDirty(clip);
            var recovery = new WriteAnimationCurveTool.AssetEditRecovery();
            recovery.Capture(path);
            recovery.Begin();
            Undo.RegisterCompleteObjectUndo(clip, "Test curve write");
            AnimationUtility.SetEditorCurve(clip, binding, AnimationCurve.Constant(0, 1, 3));
            AssetDatabase.SaveAssetIfDirty(clip);
            Assert.IsTrue(recovery.Restore());
            CollectionAssert.AreEqual(originalDisk, File.ReadAllBytes(path));
            var restored = AssetDatabase.LoadAssetAtPath<AnimationClip>(path);
            Assert.AreEqual(5, AnimationUtility.GetEditorCurve(restored, binding).Evaluate(0));
            Assert.IsTrue(EditorUtility.IsDirty(restored));
        }

        [Test]
        public void Continuation_UsesLiveObjectIdAfterReopeningScene()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var outfit = new GameObject("Outfit");
            var other = new GameObject("Other");
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, _tempAssetDir + "/Resume.unity"));
            var id = GlobalObjectId.GetGlobalObjectIdSlow(outfit).ToString();
            Assert.IsTrue(VRCForgeApprovedObjectReceipt.Matches(id, outfit));
            Assert.IsFalse(VRCForgeApprovedObjectReceipt.Matches(id, other));
            EditorSceneManager.OpenScene(scene.path, OpenSceneMode.Single);
            Assert.IsTrue(VRCForgeApprovedObjectReceipt.Matches(id, GameObject.Find("Outfit")));
            Assert.IsFalse(VRCForgeApprovedObjectReceipt.Matches(id, GameObject.Find("Other")));
        }

        [Test]
        public void CarbonFx_UsesLiveDirtyController()
        {
            var path = _tempAssetDir + "/Fx.controller";
            var controller = UnityEditor.Animations.AnimatorController.CreateAnimatorControllerAtPath(path);
            var machine = controller.layers[0].stateMachine;
            machine.AddState("Idle");
            AssetDatabase.SaveAssets();
            machine.AddState("UserEdit");
            EditorUtility.SetDirty(machine);
            var args = new JObject { ["controllerPath"] = path, ["edits"] = new JArray(new JObject {
                ["action"] = "update_state", ["layerName"] = controller.layers[0].name,
                ["stateName"] = "Idle", ["speed"] = 2f }) };
            var result = (VRCForgeToolResult)UnityFxAnimatorBatch.HandleCommand(args);
            Assert.IsTrue(result.IsSuccessful, result.Message);
            var states = AssetDatabase.LoadAssetAtPath<UnityEditor.Animations.AnimatorController>(path).layers[0].stateMachine.states;
            Assert.IsTrue(Array.Exists(states, row => row.state.name == "UserEdit"));
            Assert.IsTrue(Array.Exists(states, row => row.state.name == "Idle" && row.state.speed == 2f));
        }

        [Test]
        public void CarbonTexture_UsesPreviewGuidAndCurrentPixels()
        {
            var source = _tempAssetDir + "/Source.png";
            var output = _tempAssetDir + "/Output.png";
            var tex = new Texture2D(2, 2, TextureFormat.RGBA32, false);
            try
            {
                tex.SetPixels(new[] { Color.white, Color.white, Color.white, Color.white });
                tex.Apply();
                File.WriteAllBytes(source, tex.EncodeToPNG());
                AssetDatabase.ImportAsset(source);
                var args = new JObject { ["sourceTexturePath"] = source, ["targetTexturePath"] = output,
                    ["preview"] = true, ["region"] = new JArray(0, 0, 1, 1), ["red"] = 255, ["green"] = 0,
                    ["blue"] = 0, ["alpha"] = 255, ["opacity"] = 1, ["featherPixels"] = 0 };
                var preview = (VRCForgeToolResult)TexturePatchTool.HandleCommand(args);
                Assert.IsTrue(preview.IsSuccessful, preview.Message);
                var data = JObject.FromObject(preview.Payload);
                Assert.IsNull(data["sourceFileHash"]);
                args["previewSourceGuid"] = data["sourceTextureGuid"];
                tex.SetPixel(1, 1, Color.green);
                tex.Apply();
                File.WriteAllBytes(source, tex.EncodeToPNG());
                AssetDatabase.ImportAsset(source);
                args["preview"] = false;
                var result = (VRCForgeToolResult)TexturePatchTool.HandleCommand(args);
                Assert.IsTrue(result.IsSuccessful, result.Message);
                tex.LoadImage(File.ReadAllBytes(output));
                Assert.AreEqual((Color32)Color.green, (Color32)tex.GetPixel(1, 1));
                Assert.AreEqual((Color32)Color.red, (Color32)tex.GetPixel(0, 0));
            }
            finally { UnityEngine.Object.DestroyImmediate(tex); }
        }

        [Test]
        public void ProjectCopy_ReadsCurrentSourceByGuid()
        {
            var path = _tempAssetDir + "/source.anim";
            var clip = new AnimationClip();
            AssetDatabase.CreateAsset(clip, path);
            var destination = "Assets/VRCForgeGenerated/" + Guid.NewGuid().ToString("N") + ".anim";
            try
            {
                var args = new JObject { ["sourceAssetPath"] = path, ["destinationAssetPath"] = destination, ["preview"] = true };
                var preview = (VRCForgeToolResult)DuplicateProjectAssetTool.HandleCommand(args);
                Assert.IsTrue(preview.IsSuccessful, preview.Message);
                var source = JObject.FromObject(preview.Payload)["source"];
                Assert.IsNull(source["objectLayoutDigest"]);
                Assert.IsNull(source["fileDigest"]);
                args["expectedSourceGuid"] = source["guid"];
                args["preview"] = false;
                var binding = EditorCurveBinding.FloatCurve("", typeof(Transform), "m_LocalPosition.x");
                AnimationUtility.SetEditorCurve(clip, binding, AnimationCurve.Constant(0, 1, 6));
                AssetDatabase.SaveAssetIfDirty(clip);
                var result = (VRCForgeToolResult)DuplicateProjectAssetTool.HandleCommand(args);
                Assert.IsTrue(result.IsSuccessful, result.Message);
                var copied = AssetDatabase.LoadAssetAtPath<AnimationClip>(destination);
                Assert.AreEqual(6, AnimationUtility.GetEditorCurve(copied, binding).Evaluate(0));
                Assert.AreNotEqual(AssetDatabase.AssetPathToGUID(path), AssetDatabase.AssetPathToGUID(destination));
            }
            finally { AssetDatabase.DeleteAsset(destination); }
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
            Assert.IsTrue(EditorUtility.IsDirty(material));
            Assert.IsTrue(File.ReadAllText(Path.Combine(_projectRoot, destination)).Contains("AfterPreview"));
            Assert.IsTrue(File.Exists(Path.Combine(_projectRoot, destination + ".meta")));
            AssetDatabase.SaveAssets();
            CollectionAssert.AreNotEqual(before, File.ReadAllBytes(diskPath));
            Assert.IsFalse(EditorUtility.IsDirty(material));
        }

        [Test]
        public void SaveNewScene_DoesNotSaveDirtyBuiltInPackageAsset()
        {
            const string builtInPath = "Packages/com.unity.ugui/Runtime/EventSystem/EventSystem.cs";
            var package = UnityEditor.PackageManager.PackageInfo.FindForAssetPath(builtInPath);
            Assert.AreEqual(UnityEditor.PackageManager.PackageSource.BuiltIn, package?.source);
            var script = AssetDatabase.LoadAssetAtPath<MonoScript>(builtInPath);
            Assert.IsNotNull(script);
            var wasDirty = EditorUtility.IsDirty(script);
            if (!wasDirty) EditorUtility.SetDirty(script);
            try
            {
                EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
                var scenePath = _tempAssetDir + "/Approved.unity";
                var request = new JObject { ["scenePath"] = scenePath, ["preview"] = true };
                var preview = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(request);
                Assert.IsTrue(preview.IsSuccessful, preview.Message);
                var facts = JObject.FromObject(preview.Payload);
                var dirtyAsset = System.Linq.Enumerable.Single((JArray)facts["dirtyAssets"], row =>
                    (string)row["path"] == builtInPath);

                request["previewSceneHandle"] = facts["sceneHandle"];
                request["preview"] = false;
                request["targetAssetGuids"] = new JArray(dirtyAsset["guid"]);
                var result = (VRCForgeToolResult)SaveNewSceneTool.HandleCommand(request);
                Assert.IsTrue(result.IsSuccessful, result.Message);
                Assert.IsNotEmpty((string)dirtyAsset["reason"]);
                var receipt = JObject.FromObject(result.Payload);
                Assert.IsTrue(receipt.Value<bool>("verified"));
                Assert.IsEmpty((JArray)receipt["savedAssets"]);
                Assert.IsTrue(EditorUtility.IsDirty(script));
                Assert.IsTrue(File.Exists(Path.Combine(_projectRoot, scenePath)));
            }
            finally
            {
                if (!wasDirty) EditorUtility.ClearDirty(script);
            }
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
