using System;
using System.IO;
using System.Linq;
using System.Threading;
using System.Threading.Tasks;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRC.SDK3.Avatars.Components;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class CoreStartupEditModeTests
    {
        [TestCase(InstantiatePrefabTool.ToolName)]
        [TestCase(DeleteGameObjectTool.ToolName)]
        public void SceneMemberCanPreviewWithoutAuthorizingItsWrite(string name)
        {
            VRCForgeMcpCoreServer.Start();
            const System.Reflection.BindingFlags flags =
                System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static;
            var server = typeof(VRCForgeMcpCoreServer);
            var descriptor = server.GetMethod("FindTool", flags).Invoke(null, new object[] { name });
            var preview = server.GetMethod("HasAllowedPreviewRequest", flags);
            var args = new JObject { ["preview"] = true };
            Assert.That(preview.Invoke(null, new[] { descriptor, args }), Is.True);
            args["preview"] = false;
            Assert.That(preview.Invoke(null, new[] { descriptor, args }), Is.False);
        }

        [Test]
        public void CoreCatalogueUsesOwnedDeclarationsAndReportsLiveCount()
        {
            VRCForgeMcpCoreServer.Start();
            Assert.That(VRCForgeMcpCoreServer.IsReady, Is.True);
            var server = typeof(VRCForgeMcpCoreServer);
            const System.Reflection.BindingFlags flags =
                System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static;
            var catalogue = (JObject)server.GetMethod("ToolsListResult", flags)
                .Invoke(null, new object[] { true, "execution" });
            var rows = (JArray)catalogue["tools"];
            var declarations = server.Assembly.GetTypes().Select(type => new
            {
                Type = type,
                Command = (VRCForgeCommandAttribute)Attribute.GetCustomAttribute(
                    type, typeof(VRCForgeCommandAttribute), false),
            }).Where(item => item.Command != null && item.Command.IsDiscoverable).ToArray();
            var registered = declarations.Where(item => item.Type.Name != "Section10BrokenCommand").ToArray();
            Assert.That(rows.Select(row => (string)row["name"]),
                Is.EquivalentTo(registered.Select(item => item.Command.ToolId)));
            foreach (var item in registered)
            {
                var row = rows.Single(candidate => (string)candidate["name"] == item.Command.ToolId);
                Assert.That((bool?)row["annotations"]["readOnlyHint"] == true,
                    Is.EqualTo(item.Command.Access == VRCForgeCommandAccess.ReadOnly), item.Command.ToolId);
            }
            var info = (JObject)server.GetMethod("CoreInfoResult", flags).Invoke(null, null);
            Assert.That((string)info["coreIdentity"], Is.EqualTo("vrcforge.unity-core"));
            Assert.That((string)info["toolContractVersion"], Is.EqualTo("206"));
            Assert.That((int)info["toolCount"], Is.EqualTo(rows.Count));
            Assert.That(rows.Any(row => (string)row["name"] == "section10_external_command"), Is.False);
        }
    }

    [VRCForgeCommand("section10_external_command")]
    public static class Section10ExternalCommand
    {
        public static object HandleCommand(JObject args) => throw new InvalidOperationException("External command");
    }

    public sealed class SceneMutationJournalEditModeTests
    {
        private string _tempAssetDir;
        private string _projectRoot;

        [SetUp]
        public void SetUp()
        {
            SceneMutationJournal.ClearAllSnapshots();
            _projectRoot = Directory.GetParent(Application.dataPath).FullName;
            _tempAssetDir = "Assets/__VRCForgeEditModeTest_" + Guid.NewGuid().ToString("N").Substring(0, 8);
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
        public void WeightedChainValidatesAllSlotsAndRestoresInOneUndoOrJournalEntry()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var root = new GameObject("Body");
            var renderer = root.AddComponent<SkinnedMeshRenderer>();
            Transform[] Chain(string name)
            {
                var parent = new GameObject(name).transform;
                parent.SetParent(root.transform);
                var child = new GameObject("Tip").transform;
                child.SetParent(parent);
                return new[] { parent, child };
            }
            var old = Chain("Old");
            var target = Chain("New");
            var mesh = new Mesh {
                name = "BodyMesh", vertices = new[] { Vector3.zero, Vector3.up },
                bindposes = new[] { Matrix4x4.identity, Matrix4x4.identity },
                boneWeights = new[] { new BoneWeight { boneIndex0 = 0, weight0 = 1f },
                                      new BoneWeight { boneIndex0 = 1, weight0 = 1f } }
            };
            AssetDatabase.CreateAsset(mesh, _tempAssetDir + "/BodyMesh.asset");
            renderer.sharedMesh = mesh;
            renderer.bones = old;
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, _tempAssetDir + "/Chain.unity"));
            var args = JObject.FromObject(new {
                gameObjectPath = "Body", componentIndex = 0, expectedMeshName = "BodyMesh", preview = false,
                items = new[] {
                    new { boneIndex = 0, expectedCurrentBonePath = "Body/Old", targetBonePath = "Body/New" },
                    new { boneIndex = 1, expectedCurrentBonePath = "Body/Stale", targetBonePath = "Body/New/Tip" }
                }
            });
            Assert.IsFalse(((VRCForgeToolResult)RemapSkinnedMeshBoneTool.HandleCommand(args)).IsSuccessful);
            CollectionAssert.AreEqual(old, renderer.bones);
            args["items"][1]["expectedCurrentBonePath"] = "Body/Old/Tip";
            args["preview"] = true;
            CallSuccess(RemapSkinnedMeshBoneTool.HandleCommand, args);
            CollectionAssert.AreEqual(old, renderer.bones);
            args["preview"] = false;
            CallSuccess(RemapSkinnedMeshBoneTool.HandleCommand, args);
            CollectionAssert.AreEqual(target, renderer.bones);
            Undo.PerformUndo();
            CollectionAssert.AreEqual(old, renderer.bones);
            var applied = CallSuccess(RemapSkinnedMeshBoneTool.HandleCommand, args);
            CollectionAssert.AreEqual(target, renderer.bones);
            Rollback(applied.Value<string>("sceneMutationJournalId"));
            CollectionAssert.AreEqual(old, renderer.bones);
        }

        private static JObject CallSuccess(Func<JObject, object> handler, JObject args)
        {
            var raw = handler(args);
            var toolResult = raw as VRCForgeToolResult;
            Assert.NotNull(toolResult, "Expected VRCForgeToolResult");
            Assert.IsTrue(toolResult.IsSuccessful, $"Expected tool success, got error='{toolResult.ErrorCode}' msg='{toolResult.Message}' payload='{toolResult.Payload}'");
            return JObject.FromObject(toolResult.Payload);
        }

        private JObject Rollback(params string[] journalIds)
        {
            return RollbackWithSessionToken(SceneMutationJournal.EffectiveSessionToken, journalIds);
        }

        private JObject RollbackWithSessionToken(string expectedSessionToken, params string[] journalIds)
        {
            var args = new JObject
            {
                ["projectPath"] = _projectRoot,
                ["phase"] = "rollback_scene",
                ["expectedSessionToken"] = expectedSessionToken ?? string.Empty,
                ["checkpointId"] = "ckpt_editmode_test"
            };
            if (journalIds.Length == 1)
            {
                args["journalEntryId"] = journalIds[0];
            }
            else
            {
                args["journalEntryIds"] = new JArray(journalIds);
            }

            var raw = CheckpointReloadTool.HandleCommand(args);
            var toolResult = raw as VRCForgeToolResult;
            Assert.NotNull(toolResult, "Expected VRCForgeToolResult from CheckpointReloadTool");
            var payload = toolResult.Payload != null ? JObject.FromObject(toolResult.Payload) : new JObject();
            payload["_toolSuccess"] = toolResult.IsSuccessful;
            payload["_toolMessage"] = toolResult.Message;
            payload["_toolErrorCode"] = toolResult.ErrorCode;
            return payload;
        }

        private Material CreateTempMaterial(string name, Color color)
        {
            var shader = Shader.Find("Standard") ?? Shader.Find("Unlit/Color");
            var mat = new Material(shader) { color = color };
            var assetPath = $"{_tempAssetDir}/{name}.mat";
            AssetDatabase.CreateAsset(mat, assetPath);
            AssetDatabase.SaveAssets();
            return AssetDatabase.LoadAssetAtPath<Material>(assetPath);
        }

        private GameObject CreateTempPrefab(string name, out string prefabPath, out string prefabGuid)
        {
            var tempGo = new GameObject(name);
            var child = new GameObject("SubPart");
            child.transform.SetParent(tempGo.transform, false);
            var col = child.AddComponent<BoxCollider>();
            col.size = new Vector3(2f, 3f, 4f);
            prefabPath = $"{_tempAssetDir}/{name}.prefab";
            var prefab = PrefabUtility.SaveAsPrefabAsset(tempGo, prefabPath);
            UnityEngine.Object.DestroyImmediate(tempGo);
            AssetDatabase.SaveAssets();
            prefabGuid = AssetDatabase.AssetPathToGUID(prefabPath);
            return prefab;
        }

        [Test]
        public void DirtyAndUntitledSceneWrites_RollBackInMemory_AndPreserveDiskAndUnsavedUserWork()
        {
            // 1) Untitled scene with unsaved user object
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var userUnsaved = new GameObject("UserUnsavedProp");
            userUnsaved.SetActive(true);
            var agentRenamed = new GameObject("BeforeName");

            var toggleRes = CallSuccess(SetGameObjectActiveTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "UserUnsavedProp",
                ["active"] = false
            });
            var renameRes = CallSuccess(RenameGameObjectTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "BeforeName",
                ["newName"] = "AfterName"
            });

            Assert.IsFalse(toggleRes.Value<bool>("sceneSaved"));
            Assert.AreEqual("改动在内存里，场景还没保存", toggleRes.Value<string>("sceneSaveNotice"));
            Assert.IsFalse(userUnsaved.activeSelf);
            Assert.AreEqual("AfterName", agentRenamed.name);

            var rbUntitled = Rollback(
                toggleRes.Value<string>("sceneMutationJournalId"),
                renameRes.Value<string>("sceneMutationJournalId"));
            Assert.IsTrue(rbUntitled.Value<bool>("ok"));
            Assert.AreEqual("rolled_back", rbUntitled.Value<string>("status"));
            Assert.IsFalse(rbUntitled.Value<bool>("sceneSaved"));
            Assert.AreEqual("改动在内存里，场景还没保存", rbUntitled.Value<string>("sceneSaveNotice"));
            Assert.IsTrue(userUnsaved.activeSelf);
            Assert.AreEqual("BeforeName", agentRenamed.name);

            // 2) Saved scene already dirty on disk: disk bytes must remain untouched before & after rollback
            var scenePath = $"{_tempAssetDir}/DirtyScene.unity";
            var savedScene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var avatar = new GameObject("AvatarRoot");
            EditorSceneManager.SaveScene(savedScene, scenePath);
            var originalDiskBytes = File.ReadAllBytes(Path.Combine(_projectRoot, scenePath));

            var userUnsavedMarker = new GameObject("UserUnsavedInDirtyScene");
            userUnsavedMarker.transform.SetParent(avatar.transform, false);
            EditorSceneManager.MarkSceneDirty(savedScene);

            var propSet = CallSuccess(RenameGameObjectTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "AvatarRoot",
                ["newName"] = "RenamedByAgent"
            });
            Assert.IsTrue(File.ReadAllBytes(Path.Combine(_projectRoot, scenePath)).SequenceEqual(originalDiskBytes));

            var rbSaved = Rollback(propSet.Value<string>("sceneMutationJournalId"));
            Assert.IsTrue(rbSaved.Value<bool>("ok"));
            Assert.AreEqual("AvatarRoot", avatar.name);
            Assert.IsNotNull(GameObject.Find("AvatarRoot/UserUnsavedInDirtyScene"));
            Assert.IsTrue(savedScene.isDirty);
            Assert.IsTrue(File.ReadAllBytes(Path.Combine(_projectRoot, scenePath)).SequenceEqual(originalDiskBytes));
        }

        [Test]
        public void UserModifiedSameFieldAfterAgentWrite_SkippedAndListedInReceipt_UntouchedReverted()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var go = new GameObject("SceneLight");
            var light = go.AddComponent<Light>();
            light.intensity = 1.0f;
            light.range = 10.0f;

            var rIntensity = CallSuccess(SetPropertyTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "SceneLight",
                ["componentType"] = "UnityEngine.Light",
                ["componentIndex"] = 0,
                ["propertyPath"] = "intensity",
                ["value"] = 5.0f
            });
            var rRange = CallSuccess(SetPropertyTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "SceneLight",
                ["componentType"] = "UnityEngine.Light",
                ["componentIndex"] = 0,
                ["propertyPath"] = "range",
                ["value"] = 25.0f
            });

            // User later modifies intensity (agent wrote 5 -> user changes to 9), leaves range untouched (25).
            light.intensity = 9.0f;

            var rb = Rollback(
                rIntensity.Value<string>("sceneMutationJournalId"),
                rRange.Value<string>("sceneMutationJournalId"));

            Assert.IsTrue(rb.Value<bool>("ok"));
            Assert.AreEqual("rolled_back_with_skips", rb.Value<string>("status"));
            Assert.AreEqual(9.0f, light.intensity, 1e-4f, "User-modified intensity must NOT be overwritten");
            Assert.AreEqual(10.0f, light.range, 1e-4f, "Untouched range must roll back to 10");

            var reverted = (JArray)rb["revertedItems"];
            var skipped = (JArray)rb["skippedUserEdits"];
            Assert.AreEqual(1, reverted.Count);
            Assert.IsTrue(reverted[0].Value<string>("target").EndsWith(".range", StringComparison.Ordinal));
            Assert.AreEqual(1, skipped.Count);
            Assert.AreEqual("field_modified_by_user", skipped[0].Value<string>("reason"));
            Assert.AreEqual("intensity", skipped[0].Value<string>("propertyPath"));
        }

        [Test]
        public void AgentCreatedGameObject_UntouchedDestroyed_UserAddedChildOrComponentPreserved()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var root = new GameObject("Avatar");

            var rClean = CallSuccess(CreateGameObjectTool.HandleCommand, new JObject
            {
                ["name"] = "CleanEmpty",
                ["parentPath"] = "Avatar"
            });
            var rWithChild = CallSuccess(CreateGameObjectTool.HandleCommand, new JObject
            {
                ["name"] = "HasUserChild",
                ["parentPath"] = "Avatar"
            });
            var rWithComp = CallSuccess(CreateGameObjectTool.HandleCommand, new JObject
            {
                ["name"] = "HasUserComponent",
                ["parentPath"] = "Avatar"
            });

            var objChild = GameObject.Find("Avatar/HasUserChild");
            var userChild = new GameObject("UserRibbon");
            userChild.transform.SetParent(objChild.transform, false);

            var objComp = GameObject.Find("Avatar/HasUserComponent");
            objComp.AddComponent<BoxCollider>();

            var rb = Rollback(
                rClean.Value<string>("sceneMutationJournalId"),
                rWithChild.Value<string>("sceneMutationJournalId"),
                rWithComp.Value<string>("sceneMutationJournalId"));

            Assert.IsTrue(rb.Value<bool>("ok"));
            Assert.AreEqual("rolled_back_with_skips", rb.Value<string>("status"));
            Assert.IsNull(GameObject.Find("Avatar/CleanEmpty"), "Untouched created GameObject must be destroyed");
            Assert.IsNotNull(GameObject.Find("Avatar/HasUserChild/UserRibbon"), "Object with user-added child must be preserved");
            Assert.IsNotNull(GameObject.Find("Avatar/HasUserComponent")?.GetComponent<BoxCollider>(), "Object with user-added component must be preserved");

            var skipped = (JArray)rb["skippedUserEdits"];
            Assert.AreEqual(2, skipped.Count);
            Assert.IsTrue(skipped.All(item => item.Value<string>("reason") == "user_modified_created_object"));
        }

        [Test]
        public void AgentAddedComponent_UntouchedRemoved_UserEditedComponentPreserved()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            new GameObject("TargetUntouched");
            var targetEdited = new GameObject("TargetEdited");

            var addUntouched = CallSuccess(AddComponentTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "TargetUntouched",
                ["componentType"] = "UnityEngine.BoxCollider"
            });
            var addEdited = CallSuccess(AddComponentTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "TargetEdited",
                ["componentType"] = "UnityEngine.BoxCollider"
            });

            var col = targetEdited.GetComponent<BoxCollider>();
            col.size = new Vector3(4f, 5f, 6f);

            var rb = Rollback(
                addUntouched.Value<string>("sceneMutationJournalId"),
                addEdited.Value<string>("sceneMutationJournalId"));

            Assert.IsTrue(rb.Value<bool>("ok"));
            Assert.AreEqual("rolled_back_with_skips", rb.Value<string>("status"));
            Assert.IsNull(GameObject.Find("TargetUntouched").GetComponent<BoxCollider>(), "Untouched added component must be removed");
            var keptCol = targetEdited.GetComponent<BoxCollider>();
            Assert.IsNotNull(keptCol, "User-edited added component must be kept");
            Assert.AreEqual(new Vector3(4f, 5f, 6f), keptCol.size);
        }

        [Test]
        public void RemovedComponent_LegacyRecordRestoresFieldsAndReportsUnverifiedOrder()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var host = new GameObject("LegacyHost");
            var first = host.AddComponent<BoxCollider>();
            first.center = Vector3.right * 3;
            var other = host.AddComponent<BoxCollider>();
            other.center = Vector3.up;
            var removed = CallSuccess(RemoveComponentTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = host.name, ["componentType"] = "UnityEngine.BoxCollider", ["componentIndex"] = 0
            });
            const string key = "VRCForge.SceneMutationJournal.State.v1";
            var legacy = JObject.Parse(SessionState.GetString(key, ""));
            var record = legacy.SelectTokens("$.entries[*].records[*]").OfType<JObject>().Single();
            record.Remove("previewOrder");
            SessionState.SetString(key, legacy.ToString());
            typeof(SceneMutationJournal).GetField("loadedFromSessionState",
                System.Reflection.BindingFlags.NonPublic | System.Reflection.BindingFlags.Static).SetValue(null, false);
            var receipt = Rollback(removed.Value<string>("sceneMutationJournalId"));
            Assert.AreEqual("partial", (string)receipt["status"], receipt.ToString());
            StringAssert.Contains("顺序无法验证", (string)receipt["why"]);
            Assert.IsNotEmpty((string)receipt["next"]["instruction"]);
            var boxes = host.GetComponents<BoxCollider>();
            Assert.AreEqual(2, boxes.Length);
            Assert.AreEqual(Vector3.right * 3, boxes.Single(box => box != other).center);
            Assert.AreEqual(Vector3.up, other.center);
        }

        [TestCase(false)]
        [TestCase(true)]
        public void RemovedComponent_RollbackRestoresOrderAndValues(bool reloadJournal)
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var host = new GameObject("ColliderHost");
            var leading = host.AddComponent<BoxCollider>();
            leading.center = new Vector3(1f, 2f, 3f);
            var middle = host.AddComponent<SphereCollider>();
            var trailing = host.AddComponent<BoxCollider>();
            trailing.center = new Vector3(4f, 5f, 6f);
            var result = CallSuccess(RemoveComponentTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = host.name, ["componentType"] = "UnityEngine.BoxCollider", ["componentIndex"] = 0
            });
            CollectionAssert.AreEqual(new Component[] { host.transform, middle, trailing }, host.GetComponents<Component>());
            if (reloadJournal) SceneMutationJournal.SimulateDomainReloadForTesting();
            var receipt = Rollback(result.Value<string>("sceneMutationJournalId"));
            Assert.AreEqual("rolled_back", (string)receipt["status"], receipt.ToString());
            var restored = host.GetComponents<BoxCollider>()[0];
            Assert.AreEqual(new Vector3(1f, 2f, 3f), restored.center);
            Assert.AreEqual(new Vector3(4f, 5f, 6f), trailing.center);
            CollectionAssert.AreEqual(new Component[] { host.transform, restored, middle, trailing }, host.GetComponents<Component>());
        }

        [Test]
        public void StructuralDeleteAndRemoveComponent_HideAndDontSaveSnapshot_RestoresAndCleansUp()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var parent = new GameObject("Parent");
            var victim = new GameObject("Victim");
            victim.transform.SetParent(parent.transform, false);
            victim.transform.localPosition = new Vector3(1.5f, 2.5f, 3.5f);
            var child = new GameObject("NestedChild");
            child.transform.SetParent(victim.transform, false);
            var col = victim.AddComponent<BoxCollider>();
            col.center = new Vector3(0.25f, 0.5f, 0.75f);

            var standaloneCompHolder = new GameObject("StandaloneCompHolder");
            var standaloneCol = standaloneCompHolder.AddComponent<BoxCollider>();
            standaloneCol.size = new Vector3(7f, 8f, 9f);

            var rRemove = CallSuccess(RemoveComponentTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "StandaloneCompHolder",
                ["componentType"] = "UnityEngine.BoxCollider",
                ["componentIndex"] = 0
            });
            var rDelete = CallSuccess(DeleteGameObjectTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "Parent/Victim"
            });

            Assert.IsNull(standaloneCompHolder.GetComponent<BoxCollider>());
            Assert.IsNull(GameObject.Find("Parent/Victim"));
            Assert.AreEqual(2, SceneMutationJournal.ActiveSnapshotCount, "Both structural ops must hold live HideAndDontSave snapshots");

            var hiddenSnaps = Resources.FindObjectsOfTypeAll<GameObject>()
                .Where(g => g != null && (g.hideFlags & HideFlags.HideAndDontSave) == HideFlags.HideAndDontSave && (g.name == "Victim" || g.name.StartsWith("__VRCForgeComponentSnapshot_", StringComparison.Ordinal)))
                .ToArray();
            Assert.AreEqual(2, hiddenSnaps.Length);

            var rb = Rollback(
                rRemove.Value<string>("sceneMutationJournalId"),
                rDelete.Value<string>("sceneMutationJournalId"));

            Assert.IsTrue(rb.Value<bool>("ok"));
            Assert.AreEqual("rolled_back", rb.Value<string>("status"));

            var restoredVictim = GameObject.Find("Parent/Victim");
            Assert.IsNotNull(restoredVictim, "Deleted GameObject must be restored under Parent");
            Assert.AreEqual(HideFlags.None, restoredVictim.hideFlags);
            Assert.AreEqual(new Vector3(1.5f, 2.5f, 3.5f), restoredVictim.transform.localPosition);
            Assert.IsNotNull(GameObject.Find("Parent/Victim/NestedChild"));
            Assert.AreEqual(new Vector3(0.25f, 0.5f, 0.75f), restoredVictim.GetComponent<BoxCollider>().center);

            var restoredComp = standaloneCompHolder.GetComponent<BoxCollider>();
            Assert.IsNotNull(restoredComp);
            Assert.AreEqual(new Vector3(7f, 8f, 9f), restoredComp.size);

            Assert.AreEqual(0, SceneMutationJournal.ActiveSnapshotCount, "All HideAndDontSave snapshots must be destroyed immediately on rollback consume");
            var remainingSnaps = Resources.FindObjectsOfTypeAll<GameObject>()
                .Count(g => g != null && (g.hideFlags & HideFlags.HideAndDontSave) == HideFlags.HideAndDontSave && g.name.StartsWith("__VRCForgeComponentSnapshot_", StringComparison.Ordinal));
            Assert.AreEqual(0, remainingSnaps);
        }

        [Test]
        public void PrefabInstantiateAndUnpack_RestoresPrefabLink_MultiStepAndUserEdits()
        {
            CreateTempPrefab("TestOutfitPrefab", out var prefabPath, out _);

            // Case A: Standalone UnpackPrefabTool rollback -> restores PrefabUtility instance link & overrides
            var sceneA = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var avatarA = new GameObject("AvatarA");
            var instA = CallSuccess(InstantiatePrefabTool.HandleCommand, new JObject
            {
                ["assetPath"] = prefabPath,
                ["parentPath"] = "AvatarA",
                ["name"] = "OutfitInstance"
            });
            var instGoA = GameObject.Find("AvatarA/OutfitInstance");
            instGoA.transform.localPosition = new Vector3(0f, 1.25f, 0f);
            Assert.IsTrue(PrefabUtility.IsPartOfPrefabInstance(instGoA));

            var unpackA = CallSuccess(UnpackPrefabTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "AvatarA/OutfitInstance",
                ["mode"] = "completely"
            });
            Assert.IsFalse(PrefabUtility.IsPartOfPrefabInstance(GameObject.Find("AvatarA/OutfitInstance")));

            var rbUnpack = Rollback(unpackA.Value<string>("sceneMutationJournalId"));
            Assert.IsTrue(rbUnpack.Value<bool>("ok"));
            var restoredPrefabGo = GameObject.Find("AvatarA/OutfitInstance");
            Assert.IsNotNull(restoredPrefabGo);
            Assert.IsTrue(PrefabUtility.IsPartOfPrefabInstance(restoredPrefabGo), "Prefab link must be restored after UnpackPrefab rollback");
            Assert.AreEqual(prefabPath, PrefabUtility.GetPrefabAssetPathOfNearestInstanceRoot(restoredPrefabGo));
            Assert.AreEqual(new Vector3(0f, 1.25f, 0f), restoredPrefabGo.transform.localPosition);

            // Clean up instA's journal entry as well (or test multi-step B cleanly)
            SceneMutationJournal.ClearAllSnapshots();

            // Case B: Multi-step Instantiate + Unpack rollback -> clean untouched tears down completely
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            new GameObject("AvatarB");
            var instB = CallSuccess(InstantiatePrefabTool.HandleCommand, new JObject
            {
                ["assetPath"] = prefabPath,
                ["parentPath"] = "AvatarB",
                ["name"] = "ChainOutfit"
            });
            var unpackB = CallSuccess(UnpackPrefabTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "AvatarB/ChainOutfit",
                ["mode"] = "outermost"
            });
            var rbChain = Rollback(
                instB.Value<string>("sceneMutationJournalId"),
                unpackB.Value<string>("sceneMutationJournalId"));
            Assert.IsTrue(rbChain.Value<bool>("ok"));
            Assert.AreEqual("rolled_back", rbChain.Value<string>("status"));
            Assert.IsNull(GameObject.Find("AvatarB/ChainOutfit"), "Chained Instantiate+Unpack rollback must cleanly remove the created outfit");
            Assert.AreEqual(0, SceneMutationJournal.ActiveSnapshotCount);

            // Case C: Multi-step Instantiate + Unpack followed by user adding a child -> BOTH steps skip & preserve user edit
            var instC = CallSuccess(InstantiatePrefabTool.HandleCommand, new JObject
            {
                ["assetPath"] = prefabPath,
                ["parentPath"] = "AvatarB",
                ["name"] = "UserTouchedOutfit"
            });
            var unpackC = CallSuccess(UnpackPrefabTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "AvatarB/UserTouchedOutfit",
                ["mode"] = "outermost"
            });
            var unpackedCGo = GameObject.Find("AvatarB/UserTouchedOutfit");
            var userExtra = new GameObject("UserCustomPin");
            userExtra.transform.SetParent(unpackedCGo.transform, false);

            var rbUserTouched = Rollback(
                instC.Value<string>("sceneMutationJournalId"),
                unpackC.Value<string>("sceneMutationJournalId"));
            Assert.IsTrue(rbUserTouched.Value<bool>("ok"));
            Assert.AreEqual("rolled_back_with_skips", rbUserTouched.Value<string>("status"));
            Assert.IsNotNull(GameObject.Find("AvatarB/UserTouchedOutfit/UserCustomPin"));
            Assert.IsFalse(PrefabUtility.IsPartOfPrefabInstance(GameObject.Find("AvatarB/UserTouchedOutfit")), "Preserved unpacked object must not overwrite user's added child");
        }

        [Test]
        public void BlendshapeAndMaterialSlotAndAvatarDescriptor_SelectiveRollbackPreservesUserEdits()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);

            // Renderer material slot
            var matDefault = CreateTempMaterial("MatDefault", Color.white);
            var matAgent = CreateTempMaterial("MatAgent", Color.red);
            var matUser = CreateTempMaterial("MatUser", Color.blue);

            var avatar = new GameObject("AvatarRoot");
            var descriptor = avatar.AddComponent<VRCAvatarDescriptor>();
            descriptor.ViewPosition = new Vector3(0f, 1.4f, 0.1f);
            descriptor.lipSync = VRCAvatarDescriptor.LipSyncStyle.Default;

            var meshGo = new GameObject("Body");
            meshGo.transform.SetParent(avatar.transform, false);
            var mesh = new Mesh { name = "BodyMesh" };
            mesh.vertices = new[] { Vector3.zero, Vector3.right, Vector3.up };
            mesh.triangles = new[] { 0, 1, 2 };
            mesh.AddBlendShapeFrame("Smile", 100f, new[] { Vector3.zero, Vector3.zero, Vector3.zero }, null, null);
            mesh.AddBlendShapeFrame("Blink", 100f, new[] { Vector3.zero, Vector3.zero, Vector3.zero }, null, null);
            var smr = meshGo.AddComponent<SkinnedMeshRenderer>();
            smr.sharedMesh = mesh;
            smr.sharedMaterials = new[] { matDefault };
            smr.SetBlendShapeWeight(0, 0f);
            smr.SetBlendShapeWeight(1, 0f);

            var rBlend = CallSuccess(BlendshapeApplier.HandleCommand, new JObject
            {
                ["avatarPath"] = "AvatarRoot",
                ["adjustments"] = new JArray
                {
                    new JObject { ["rendererPath"] = "AvatarRoot/Body", ["blendshapeName"] = "Smile", ["targetWeight"] = 60f },
                    new JObject { ["rendererPath"] = "AvatarRoot/Body", ["blendshapeName"] = "Blink", ["targetWeight"] = 80f }
                },
                ["saveAssets"] = false
            });
            var previewMat = CallSuccess(RendererMaterialSlotTool.HandleCommand, new JObject
            {
                ["rendererPath"] = "AvatarRoot/Body",
                ["slotIndex"] = 0,
                ["newMaterialAssetPath"] = AssetDatabase.GetAssetPath(matAgent),
                ["expectedProjectPath"] = _projectRoot,
                ["preview"] = true
            });
            var beforeMatEvidence = (JObject)previewMat["beforeMaterial"];
            var newMatEvidence = (JObject)previewMat["newMaterial"];
            var rMat = CallSuccess(RendererMaterialSlotTool.HandleCommand, new JObject
            {
                ["rendererPath"] = "AvatarRoot/Body",
                ["rendererComponentId"] = previewMat.Value<string>("rendererComponentId"),
                ["slotIndex"] = 0,
                ["newMaterialAssetPath"] = AssetDatabase.GetAssetPath(matAgent),
                ["expectedProjectPath"] = _projectRoot,
                ["expectedScenePath"] = previewMat.Value<string>("scenePath") ?? string.Empty,
                ["expectedSceneGuid"] = previewMat.Value<string>("sceneGuid"),
                ["expectedSceneHandle"] = previewMat.Value<int>("sceneHandle"),
                ["expectedRendererComponentType"] = previewMat.Value<string>("rendererComponentType"),
                ["expectedRendererComponentIndex"] = previewMat.Value<int>("rendererComponentIndex"),
                ["expectedBeforeMaterialAssetPath"] = beforeMatEvidence.Value<string>("assetPath"),
                ["expectedBeforeMaterialGuid"] = beforeMatEvidence.Value<string>("assetGuid"),
                ["expectedBeforeMaterialLocalId"] = beforeMatEvidence.Value<long>("assetLocalId"),
                ["expectedNewMaterialGuid"] = newMatEvidence.Value<string>("assetGuid"),
                ["expectedNewMaterialLocalId"] = newMatEvidence.Value<long>("assetLocalId"),
                ["preview"] = false
            });
            var rDesc = CallSuccess(WriteAvatarDescriptorTool.HandleCommand, new JObject
            {
                ["avatarPath"] = "AvatarRoot",
                ["viewPosition"] = new JObject { ["x"] = 0f, ["y"] = 1.6f, ["z"] = 0.2f },
                ["lipSync"] = "JawFlapBone"
            });

            // User tweaks Smile -> 33 (while Blink stays 80), swaps material -> matUser, tweaks ViewPosition.y -> 1.75 (while lipSync stays JawFlapBone)
            smr.SetBlendShapeWeight(0, 33f);
            smr.sharedMaterials = new[] { matUser };
            descriptor.ViewPosition = new Vector3(0f, 1.75f, 0.2f);

            var rb = Rollback(
                rBlend.Value<string>("sceneMutationJournalId"),
                rMat.Value<string>("sceneMutationJournalId"),
                rDesc.Value<string>("sceneMutationJournalId"));

            Assert.IsTrue(rb.Value<bool>("ok"));
            Assert.AreEqual("rolled_back_with_skips", rb.Value<string>("status"));
            Assert.AreEqual(33f, smr.GetBlendShapeWeight(0), 1e-3f, "User-modified blendshape Smile must stay");
            Assert.AreEqual(0f, smr.GetBlendShapeWeight(1), 1e-3f, "Untouched blendshape Blink must roll back");
            Assert.AreEqual(matUser, smr.sharedMaterials[0], "User-changed material slot must stay");
            Assert.AreEqual(1.75f, descriptor.ViewPosition.y, 1e-4f, "User-edited ViewPosition.y must stay");
            Assert.AreEqual(VRCAvatarDescriptor.LipSyncStyle.Default, descriptor.lipSync, "Untouched lipSync field must roll back");
        }

        [Test]
        public void SnapshotLostOrUnityRestartOrCapacityEviction_FailsClosedWithZeroPartialRestore()
        {
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var go = new GameObject("LightHost");
            var light = go.AddComponent<Light>();
            light.intensity = 1f;
            var victim = new GameObject("Victim");

            var rProp = CallSuccess(SetPropertyTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "LightHost",
                ["componentType"] = "UnityEngine.Light",
                ["componentIndex"] = 0,
                ["propertyPath"] = "intensity",
                ["value"] = 8f
            });
            var rDel = CallSuccess(DeleteGameObjectTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "Victim"
            });
            var idProp = rProp.Value<string>("sceneMutationJournalId");
            var idDel = rDel.Value<string>("sceneMutationJournalId");
            Assert.AreEqual(SceneMutationJournal.EffectiveSessionToken, rProp.Value<string>("coreInstanceId"));

            // A) Unity restarted / different SessionState sessionToken -> zero partial restore
            var restartFail = RollbackWithSessionToken("sess_previous_unity_process", idProp, idDel);
            Assert.IsFalse(restartFail.Value<bool>("_toolSuccess"));
            Assert.IsFalse(restartFail.Value<bool>("ok"));
            Assert.AreEqual("not_executed", restartFail.Value<string>("status"));
            Assert.AreEqual("快照已丢失", restartFail.Value<string>("reason"));
            Assert.AreEqual("scene_snapshot_lost", restartFail.Value<string>("errorCode"));
            Assert.IsFalse(restartFail.Value<bool>("partialRestore"));
            Assert.IsTrue(restartFail.Value<bool>("snapshotLost"));
            StringAssert.Contains("快照已丢失", restartFail.Value<string>("message"));
            Assert.AreEqual(8f, light.intensity, 1e-4f, "Pre-flight abort must NOT partially roll back idProp");

            // B) Snapshot clone destroyed while entry still registered -> fails closed with zero partial restore
            SceneMutationJournal.DestroySnapshotsForTesting(idDel);
            var lostFail = Rollback(idProp, idDel);
            Assert.IsFalse(lostFail.Value<bool>("_toolSuccess"));
            Assert.AreEqual("not_executed", lostFail.Value<string>("status"));
            Assert.AreEqual("快照已丢失", lostFail.Value<string>("reason"));
            Assert.AreEqual("scene_snapshot_lost", lostFail.Value<string>("errorCode"));
            Assert.IsFalse(lostFail.Value<bool>("partialRestore"));
            StringAssert.Contains("快照已丢失", lostFail.Value<string>("message"));
            Assert.AreEqual(8f, light.intensity, 1e-4f, "Pre-flight snapshot loss must NOT partially restore idProp");

            // C) Bounded capacity eviction (> MaxEntries = 32) without any 15-minute time expiry
            for (var i = 0; i < SceneMutationJournal.MaxEntries; i++)
            {
                CallSuccess(SetPropertyTool.HandleCommand, new JObject
                {
                    ["gameObjectPath"] = "LightHost",
                    ["componentType"] = "UnityEngine.Light",
                    ["componentIndex"] = 0,
                    ["propertyPath"] = "intensity",
                    ["value"] = 20f + i
                });
            }
            var evictedFail = Rollback(idProp);
            Assert.IsFalse(evictedFail.Value<bool>("_toolSuccess"));
            Assert.AreEqual("not_executed", evictedFail.Value<string>("status"));
            Assert.AreEqual("快照已丢失", evictedFail.Value<string>("reason"));
            Assert.AreEqual("scene_snapshot_lost", evictedFail.Value<string>("errorCode"));
            StringAssert.Contains("快照已丢失", evictedFail.Value<string>("message"));

            // D) Consumed one-time rollback cannot replay
            light.intensity = 2f;
            var rSingle = CallSuccess(SetPropertyTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "LightHost",
                ["componentType"] = "UnityEngine.Light",
                ["componentIndex"] = 0,
                ["propertyPath"] = "intensity",
                ["value"] = 6f
            });
            var singleId = rSingle.Value<string>("sceneMutationJournalId");
            Assert.IsTrue(Rollback(singleId).Value<bool>("ok"));
            Assert.AreEqual(2f, light.intensity, 1e-4f);

            light.intensity = 12f;
            var secondAttempt = Rollback(singleId);
            Assert.IsFalse(secondAttempt.Value<bool>("_toolSuccess"));
            Assert.AreEqual("not_executed", secondAttempt.Value<string>("status"));
            Assert.AreEqual("scene_rollback_already_consumed", secondAttempt.Value<string>("errorCode"));
            Assert.AreEqual(12f, light.intensity, 1e-4f);
        }

        [Test]
        public void DomainReload_PreservesSessionTokenAndSnapshotsInSessionState_AndRollsBackCleanly()
        {
            CreateTempPrefab("ReloadPrefab", out var prefabPath, out _);
            var scenePath = $"{_tempAssetDir}/DomainReloadScene.unity";
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);

            var lightGo = new GameObject("ReloadLightHost");
            var light = lightGo.AddComponent<Light>();
            light.intensity = 1.5f;

            var victim = new GameObject("ReloadVictim");
            victim.transform.localPosition = new Vector3(1f, 2f, 3f);
            victim.AddComponent<BoxCollider>().size = new Vector3(4f, 5f, 6f);

            var prefabAsset = AssetDatabase.LoadAssetAtPath<GameObject>(prefabPath);
            var prefabInst = (GameObject)PrefabUtility.InstantiatePrefab(prefabAsset);
            prefabInst.name = "ReloadPrefabInst";

            EditorSceneManager.SaveScene(scene, scenePath);

            var rProp = CallSuccess(SetPropertyTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "ReloadLightHost",
                ["componentType"] = "UnityEngine.Light",
                ["componentIndex"] = 0,
                ["propertyPath"] = "intensity",
                ["value"] = 9f
            });
            var rCreate = CallSuccess(CreateGameObjectTool.HandleCommand, new JObject
            {
                ["name"] = "ReloadCreated",
                ["parentPath"] = "ReloadLightHost"
            });
            var rDelete = CallSuccess(DeleteGameObjectTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "ReloadVictim"
            });
            var rUnpack = CallSuccess(UnpackPrefabTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "ReloadPrefabInst",
                ["mode"] = "completely"
            });

            Assert.IsFalse(PrefabUtility.IsPartOfPrefabInstance(GameObject.Find("ReloadPrefabInst")));
            Assert.IsNull(GameObject.Find("ReloadVictim"));
            var tokenBefore = SceneMutationJournal.EffectiveSessionToken;
            var snapsBefore = SceneMutationJournal.ActiveSnapshotCount;
            Assert.IsFalse(string.IsNullOrEmpty(tokenBefore));
            Assert.GreaterOrEqual(snapsBefore, 2, "Delete and unpack mutations must hold HideAndDontSave snapshots");

            // Simulate C# compilation / Domain Reload: in-memory static caches cleared, SessionState retained.
            VRCForgeMcpCoreServer.SimulateDomainReloadForTesting();
            SceneMutationJournal.SimulateDomainReloadForTesting();

            Assert.AreEqual(tokenBefore, SceneMutationJournal.EffectiveSessionToken, "Session token must survive domain reload via SessionState");
            Assert.AreEqual(snapsBefore, SceneMutationJournal.ActiveSnapshotCount, "HideAndDontSave clone IDs must re-resolve from SessionState");

            var rb = RollbackWithSessionToken(
                tokenBefore,
                rProp.Value<string>("sceneMutationJournalId"),
                rCreate.Value<string>("sceneMutationJournalId"),
                rDelete.Value<string>("sceneMutationJournalId"),
                rUnpack.Value<string>("sceneMutationJournalId"));

            Assert.IsTrue(rb.Value<bool>("ok"), $"Expected domain-reload rollback to succeed: {rb}");
            Assert.AreEqual("rolled_back", rb.Value<string>("status"));
            Assert.AreEqual(4, rb.Value<int>("revertedCount"));
            Assert.AreEqual(1.5f, light.intensity, 1e-4f);
            Assert.IsNull(GameObject.Find("ReloadLightHost/ReloadCreated"));
            var restoredVictim = GameObject.Find("ReloadVictim");
            Assert.NotNull(restoredVictim);
            Assert.AreEqual(new Vector3(1f, 2f, 3f), restoredVictim.transform.localPosition);
            Assert.AreEqual(new Vector3(4f, 5f, 6f), restoredVictim.GetComponent<BoxCollider>().size);
            var restoredPrefab = GameObject.Find("ReloadPrefabInst");
            Assert.NotNull(restoredPrefab);
            Assert.IsTrue(PrefabUtility.IsPartOfPrefabInstance(restoredPrefab), "Unpacked prefab must restore back to prefab instance after domain reload");
            Assert.AreEqual(0, SceneMutationJournal.ActiveSnapshotCount);
        }

        [Test]
        public void HandshakePairingAndSessionToken_ResumesAfterDomainReload_AndRehandshakesOnRestart()
        {
            var projectId = VRCForgeMcpCoreServer.CurrentProjectId;
            VRCForgeMcpCoreServer.Stop();
            VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
            try
            {
                VRCForgeMcpCoreServer.Start();
                var initialInstanceId = VRCForgeMcpCoreServer.CurrentInstanceId;

                JObject BuildDiscover(string instanceId, string sessionToken = null)
                {
                    var meta = new JObject
                    {
                        ["io.modelcontextprotocol/protocolVersion"] = "2026-07-28",
                        ["io.vrcforge/protocolRange"] = new JObject
                        {
                            ["minimum"] = "2026-07-28",
                            ["maximum"] = "2026-07-28"
                        },
                        ["io.modelcontextprotocol/clientCapabilities"] = new JObject(),
                        ["io.modelcontextprotocol/clientInfo"] = new JObject
                        {
                            ["name"] = "Fixture source client",
                            ["version"] = VRCForgeMcpToolContract.ProductVersion
                        },
                        ["io.vrcforge/projectBinding"] = new JObject
                        {
                            ["projectId"] = projectId,
                            ["instanceId"] = instanceId
                        }
                    };
                    if (!string.IsNullOrEmpty(sessionToken))
                    {
                        meta["io.vrcforge/sessionToken"] = sessionToken;
                    }
                    return new JObject
                    {
                        ["jsonrpc"] = "2.0",
                        ["id"] = 1,
                        ["method"] = "server/discover",
                        ["params"] = new JObject { ["_meta"] = meta }
                    };
                }

                object session1 = null;
                var pairedResp = VRCForgeMcpCoreServer.HandleMessageForTesting(BuildDiscover(initialInstanceId), ref session1);
                var pairedResult = (JObject)pairedResp["result"];
                Assert.NotNull(pairedResult);
                Assert.IsFalse(pairedResult.Value<bool>("sessionResumed"));
                var pairedToken = pairedResult.Value<string>("sessionToken");
                Assert.IsFalse(string.IsNullOrEmpty(pairedToken));
                Assert.AreEqual(pairedToken, SceneMutationJournal.EffectiveSessionToken);

                // Domain reload preserves the rollback session for the current descriptor.
                VRCForgeMcpCoreServer.Stop();
                SessionState.SetString("VRCForge.McpCore.DescriptorInstanceId", "reloaded-instance-2");
                VRCForgeMcpCoreServer.SimulateDomainReloadForTesting();
                VRCForgeMcpCoreServer.Start();
                Assert.AreEqual("reloaded-instance-2", VRCForgeMcpCoreServer.CurrentInstanceId);

                object resumedSession = null;
                var resumedResp = VRCForgeMcpCoreServer.HandleMessageForTesting(
                    BuildDiscover("reloaded-instance-2", pairedToken), ref resumedSession);
                var resumedResult = (JObject)resumedResp["result"];
                Assert.NotNull(resumedResult, $"Expected resume result, got error: {resumedResp["error"]}");
                Assert.IsTrue(resumedResult.Value<bool>("sessionResumed"));
                Assert.AreEqual(pairedToken, resumedResult.Value<string>("sessionToken"));
                Assert.AreEqual("reloaded-instance-2", resumedResult.Value<string>("instanceId"));

                // A fresh connection can pair using the current descriptor.
                object backendRestartSession = null;
                var rePairedResp = VRCForgeMcpCoreServer.HandleMessageForTesting(
                    BuildDiscover("reloaded-instance-2"), ref backendRestartSession);
                var rePairedResult = (JObject)rePairedResp["result"];
                Assert.NotNull(rePairedResult);
                Assert.IsFalse(rePairedResult.Value<bool>("sessionResumed"));
                Assert.AreEqual(pairedToken, rePairedResult.Value<string>("sessionToken"));

                // A fresh Editor session rejects the previous instance and issues a new rollback session token.
                VRCForgeMcpCoreServer.Stop();
                VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
                VRCForgeMcpCoreServer.Start();
                var restartedInstanceId = VRCForgeMcpCoreServer.CurrentInstanceId;

                object staleSession = null;
                var staleResp = VRCForgeMcpCoreServer.HandleMessageForTesting(
                    BuildDiscover("reloaded-instance-2", pairedToken), ref staleSession);
                Assert.NotNull(staleResp["error"]);
                Assert.AreEqual("core_project_binding_mismatch", staleResp["error"]["data"].Value<string>("reason"));

                object freshSession = null;
                var freshResp = VRCForgeMcpCoreServer.HandleMessageForTesting(
                    BuildDiscover(restartedInstanceId), ref freshSession);
                var freshResult = (JObject)freshResp["result"];
                Assert.NotNull(freshResult);
                Assert.IsFalse(freshResult.Value<bool>("sessionResumed"));
                Assert.AreNotEqual(pairedToken, freshResult.Value<string>("sessionToken"));
            }
            finally
            {
                VRCForgeMcpCoreServer.Stop();
                VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
            }
        }

        [Test]
        public void SceneClose_DisposesHideAndDontSaveSnapshots_AndFailsClosed()
        {
            var scenePath = $"{_tempAssetDir}/CloseTestScene.unity";
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            new GameObject("ClosingVictim");
            EditorSceneManager.SaveScene(scene, scenePath);

            var rDel = CallSuccess(DeleteGameObjectTool.HandleCommand, new JObject
            {
                ["gameObjectPath"] = "ClosingVictim"
            });
            Assert.AreEqual(1, SceneMutationJournal.ActiveSnapshotCount);

            // Closing the scene (switching to a new scene) must release its HideAndDontSave snapshots
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            Assert.AreEqual(0, SceneMutationJournal.ActiveSnapshotCount, "Closing target scene must dispose HideAndDontSave clones");

            var fail = Rollback(rDel.Value<string>("sceneMutationJournalId"));
            Assert.IsFalse(fail.Value<bool>("_toolSuccess"));
            Assert.AreEqual("not_executed", fail.Value<string>("status"));
            Assert.AreEqual("快照已丢失", fail.Value<string>("reason"));
            Assert.AreEqual("scene_snapshot_lost", fail.Value<string>("errorCode"));
            StringAssert.Contains("快照已丢失", fail.Value<string>("message"));
        }

        [UnityEngine.TestTools.UnityTest]
        public System.Collections.IEnumerator ReadsWhileUnityIsCompiling_OvertakeQueuedWrite_ThenWriteCompletes()
        {
            var projectId = VRCForgeMcpCoreServer.CurrentProjectId;
            VRCForgeMcpCoreServer.Stop();
            VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var go = new GameObject("CompileTarget");
            var light = go.AddComponent<Light>();
            light.intensity = 1f;

            try
            {
                VRCForgeMcpCoreServer.Start();
                var instanceId = VRCForgeMcpCoreServer.CurrentInstanceId;
                object session = null;
                var discoverResp = VRCForgeMcpCoreServer.HandleMessageForTesting(new JObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = 1,
                    ["method"] = "server/discover",
                    ["params"] = new JObject
                    {
                        ["_meta"] = new JObject
                        {
                            ["io.modelcontextprotocol/protocolVersion"] = "2026-07-28",
                            ["io.vrcforge/protocolRange"] = new JObject { ["minimum"] = "2026-07-28", ["maximum"] = "2026-07-28" },
                            ["io.modelcontextprotocol/clientCapabilities"] = new JObject(),
                            ["io.modelcontextprotocol/clientInfo"] = new JObject { ["name"] = "Fixture source client", ["version"] = VRCForgeMcpToolContract.ProductVersion },
                            ["io.vrcforge/projectBinding"] = new JObject { ["projectId"] = projectId, ["instanceId"] = instanceId },
                        }
                    }
                }, ref session);
                var sessionToken = discoverResp["result"].Value<string>("sessionToken");

                var args = new JObject
                {
                    ["gameObjectPath"] = "CompileTarget",
                    ["componentType"] = "UnityEngine.Light",
                    ["componentIndex"] = 0,
                    ["propertyPath"] = "intensity",
                    ["value"] = 9.5f
                };
                var writeRequest = new JObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = 2,
                    ["method"] = "tools/call",
                    ["params"] = new JObject
                    {
                        ["name"] = "vrc_set_property",
                        ["arguments"] = args,
                        ["_meta"] = new JObject
                        {
                            ["io.modelcontextprotocol/protocolVersion"] = "2026-07-28",
                            ["io.vrcforge/protocolRange"] = new JObject { ["minimum"] = "2026-07-28", ["maximum"] = "2026-07-28" },
                            ["io.modelcontextprotocol/clientCapabilities"] = new JObject(),
                            ["io.modelcontextprotocol/clientInfo"] = new JObject { ["name"] = "Fixture source client", ["version"] = VRCForgeMcpToolContract.ProductVersion },
                            ["io.vrcforge/projectBinding"] = new JObject { ["projectId"] = projectId, ["instanceId"] = instanceId },
                            ["io.vrcforge/sessionToken"] = sessionToken,
                            ["io.vrcforge/approvedExecution"] = new JObject
                            {
                                ["lane"] = "approved_write",
                                ["executionId"] = "exec_compile_wait_" + Guid.NewGuid().ToString("N"),
                                ["approvalId"] = "appr_compile_wait",
                                ["checkpointId"] = "ckpt_compile_wait",
                                ["targetTool"] = "vrc_set_property",
                                ["unityToolName"] = "vrc_set_property",
                                ["projectId"] = projectId,
                                ["instanceId"] = instanceId,
                                ["sessionToken"] = sessionToken
                            }
                        }
                    }
                };

                VRCForgeMcpCoreServer.SimulateIsCompilingForTesting = true;
                var writeTask = Task.Run(() => VRCForgeMcpCoreServer.HandleMessageForTesting(writeRequest, ref session));
                Assert.IsTrue(
                    SpinWait.SpinUntil(() => VRCForgeMcpCoreServer.PendingInvocationCountForTesting > 0, TimeSpan.FromSeconds(5)),
                    "Write request should enter the write queue");

                var readRequest = (JObject)writeRequest.DeepClone();
                readRequest["id"] = 3;
                readRequest["params"]["name"] = "vrc_get_property";
                readRequest["params"]["arguments"] = new JObject
                {
                    ["gameObjectPath"] = "CompileTarget",
                    ["componentType"] = "UnityEngine.Light",
                    ["componentIndex"] = 0,
                    ["propertyPath"] = "intensity"
                };
                var readTask = Task.Run(() => VRCForgeMcpCoreServer.HandleMessageForTesting(readRequest, ref session));
                Assert.IsTrue(SpinWait.SpinUntil(() => VRCForgeMcpCoreServer.PendingInvocationCountForTesting == 2, TimeSpan.FromSeconds(5)));

                VRCForgeMcpCoreServer.DrainForTesting();
                Assert.IsTrue(readTask.Wait(TimeSpan.FromSeconds(5)), "Read must pass the compiling write");
                Assert.IsFalse(readTask.Result["result"].Value<bool>("isError"), readTask.Result.ToString());
                Assert.IsTrue(readTask.Result["result"]["structuredContent"]["editorState"].Value<bool>("isCompiling"));
                Assert.IsFalse(writeTask.IsCompleted, "Write must stay queued while Unity is compiling");
                Assert.AreEqual(1, VRCForgeMcpCoreServer.PendingInvocationCountForTesting);
                Assert.AreEqual(1f, light.intensity, 1e-4f);

                // Release the simulated compile gate without blocking real editor updates.
                VRCForgeMcpCoreServer.SimulateIsCompilingForTesting = false;
                // A real compilation or an active write can defer a drain. Let the editor advance.
                var deadline = EditorApplication.timeSinceStartup + 5;
                while (!writeTask.IsCompleted && EditorApplication.timeSinceStartup < deadline)
                {
                    VRCForgeMcpCoreServer.DrainForTesting();
                    if (!writeTask.IsCompleted) yield return null;
                }
                Assert.IsTrue(writeTask.IsCompleted, "Write should complete once compilation finishes");
                var resp = writeTask.Result;
                Assert.IsFalse(resp["result"].Value<bool>("isError"), $"Unexpected error: {resp}");
                Assert.AreEqual(9.5f, light.intensity, 1e-4f);
            }
            finally
            {
                VRCForgeMcpCoreServer.SimulateIsCompilingForTesting = false;
                VRCForgeMcpCoreServer.Stop();
                VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
            }
        }

        [UnityEngine.TestTools.UnityTest]
        public System.Collections.IEnumerator ApprovedExecution_ExecutesCjkFloatAndNestedArrayPayloads_WithoutHashOrExpiry()
        {
            VRCForgeMcpCoreServer.Stop();
            VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
            var projectId = VRCForgeMcpCoreServer.CurrentProjectId;
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var go = new GameObject("衣装テスト_中文");
            var light = go.AddComponent<Light>();
            light.intensity = 1f;

            try
            {
                VRCForgeMcpCoreServer.Start();
                var instanceId = VRCForgeMcpCoreServer.CurrentInstanceId;
                object session = null;
                var discoverResp = VRCForgeMcpCoreServer.HandleMessageForTesting(new JObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = 1,
                    ["method"] = "server/discover",
                    ["params"] = new JObject
                    {
                        ["_meta"] = new JObject
                        {
                            ["io.modelcontextprotocol/protocolVersion"] = "2026-07-28",
                            ["io.vrcforge/protocolRange"] = new JObject { ["minimum"] = "2026-07-28", ["maximum"] = "2026-07-28" },
                            ["io.modelcontextprotocol/clientCapabilities"] = new JObject(),
                            ["io.modelcontextprotocol/clientInfo"] = new JObject { ["name"] = "Fixture source client", ["version"] = VRCForgeMcpToolContract.ProductVersion },
                            ["io.vrcforge/projectBinding"] = new JObject { ["projectId"] = projectId, ["instanceId"] = instanceId },
                        }
                    }
                }, ref session);
                Assert.IsNotNull(discoverResp["result"], $"Unexpected discovery response: {discoverResp}");
                var sessionToken = discoverResp["result"].Value<string>("sessionToken");

                var args = new JObject
                {
                    ["gameObjectPath"] = "衣装テスト_中文",
                    ["componentType"] = "UnityEngine.Light",
                    ["componentIndex"] = 0,
                    ["propertyPath"] = "intensity",
                    ["value"] = 0.125,
                    ["extraFloats"] = new JArray { 0.125, -0.0, 1.5 },
                    ["nestedPayloads"] = new JArray
                    {
                        new JArray { 1, 2.5 },
                        new JArray { "髪", new JObject { ["k"] = new JArray { 0.5, true } } }
                    }
                };
                var writeRequest = new JObject
                {
                    ["jsonrpc"] = "2.0",
                    ["id"] = 2,
                    ["method"] = "tools/call",
                    ["params"] = new JObject
                    {
                        ["name"] = "vrc_set_property",
                        ["arguments"] = args,
                        ["_meta"] = new JObject
                        {
                            ["io.modelcontextprotocol/protocolVersion"] = "2026-07-28",
                            ["io.vrcforge/protocolRange"] = new JObject { ["minimum"] = "2026-07-28", ["maximum"] = "2026-07-28" },
                            ["io.modelcontextprotocol/clientCapabilities"] = new JObject(),
                            ["io.modelcontextprotocol/clientInfo"] = new JObject { ["name"] = "Fixture source client", ["version"] = VRCForgeMcpToolContract.ProductVersion },
                            ["io.vrcforge/projectBinding"] = new JObject { ["projectId"] = projectId, ["instanceId"] = instanceId },
                            ["io.vrcforge/sessionToken"] = sessionToken,
                            ["io.vrcforge/approvedExecution"] = new JObject
                            {
                                ["lane"] = "approved_write",
                                ["executionId"] = "exec_cjk_float_" + Guid.NewGuid().ToString("N"),
                                ["approvalId"] = "appr_cjk_float",
                                ["checkpointId"] = "ckpt_cjk_float",
                                ["targetTool"] = "vrc_set_property",
                                ["unityToolName"] = "vrc_set_property",
                                ["projectId"] = projectId,
                                ["instanceId"] = instanceId,
                                ["sessionToken"] = sessionToken
                            }
                        }
                    }
                };

                var writeTask = Task.Run(() => VRCForgeMcpCoreServer.HandleMessageForTesting(writeRequest, ref session));
                Assert.IsTrue(
                    SpinWait.SpinUntil(() => VRCForgeMcpCoreServer.PendingInvocationCountForTesting > 0, TimeSpan.FromSeconds(5)),
                    "Write request should enter the write queue");
                // A real compilation or an active write can defer a drain. Let the editor advance.
                var deadline = EditorApplication.timeSinceStartup + 5;
                while (!writeTask.IsCompleted && EditorApplication.timeSinceStartup < deadline)
                {
                    VRCForgeMcpCoreServer.DrainForTesting();
                    if (!writeTask.IsCompleted) yield return null;
                }
                Assert.IsTrue(writeTask.IsCompleted, "Write should execute on main thread");
                var resp = writeTask.Result;
                Assert.IsFalse(resp["result"].Value<bool>("isError"), $"Unexpected error: {resp}");
                Assert.AreEqual(0.125f, light.intensity, 1e-5f);
            }
            finally
            {
                VRCForgeMcpCoreServer.Stop();
                VRCForgeMcpCoreServer.ResetSessionStateForTesting(clearDescriptorInstanceId: true);
            }
        }

        [Test]
        public void SyncInCallFailure_UsesRevertAllDownToGroup_WithoutLeakingSnapshots()
        {
            CreateTempPrefab("SyncFailPrefab", out var prefabPath, out _);
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var host = new GameObject("Host");
            host.AddComponent<BoxCollider>();

            var failUnpack = UnpackPrefabTool.HandleCommand(new JObject
            {
                ["gameObjectPath"] = "Host",
                ["mode"] = "outermost"
            }) as VRCForgeToolResult;
            Assert.NotNull(failUnpack);
            Assert.IsFalse(failUnpack.IsSuccessful);
            Assert.AreEqual(0, SceneMutationJournal.ActiveSnapshotCount);

            // Uncommitted StructuralSnapshotHandle must dispose HideAndDontSave clone if exception aborts call
            try
            {
                using (var snap = SceneMutationJournal.CaptureHierarchySnapshot(host))
                {
                    Assert.IsNotNull(snap);
                    throw new InvalidOperationException("Simulated synchronous failure");
                }
            }
            catch (InvalidOperationException)
            {
                // expected
            }

            var leaked = Resources.FindObjectsOfTypeAll<GameObject>()
                .Count(g => g != null && (g.hideFlags & HideFlags.HideAndDontSave) == HideFlags.HideAndDontSave && g.name == "Host");
            Assert.AreEqual(0, leaked, "Uncommitted StructuralSnapshotHandle must dispose HideAndDontSave clone on failure");
            Assert.AreEqual(0, SceneMutationJournal.ActiveSnapshotCount);
        }

        [Test]
        public void DirectPathAndGlobalObjectId_GetAndSetProperty_ResolvesDirectlyAndListsCandidatesOnAmbiguity()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var scenePath = Path.Combine(_tempAssetDir, "DirectTargetScene.unity").Replace('\\', '/');
            Directory.CreateDirectory(Path.Combine(Directory.GetCurrentDirectory(), _tempAssetDir));
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));

            var parent = new GameObject("Parent");
            var unique = new GameObject("UniqueTarget");
            unique.transform.SetParent(parent.transform);
            var uniqueLight = unique.AddComponent<Light>();
            uniqueLight.intensity = 1.0f;

            var dupA = new GameObject("DuplicateItem");
            dupA.AddComponent<Light>().intensity = 2.0f;
            var dupB = new GameObject("DuplicateItem");
            dupB.AddComponent<Light>().intensity = 3.0f;
            EditorSceneManager.SaveScene(scene, scenePath);
            var uniqueGid = GlobalObjectId.GetGlobalObjectIdSlow(unique).ToString();

            var getByPath = GetPropertyTool.HandleCommand(new JObject
            {
                ["scenePath"] = scenePath,
                ["gameObjectPath"] = "Parent/UniqueTarget",
                ["componentType"] = "UnityEngine.Light",
                ["propertyPath"] = "intensity",
            }) as VRCForgeToolResult;
            Assert.NotNull(getByPath);
            Assert.IsTrue(getByPath.IsSuccessful);
            Assert.AreEqual(1.0f, JObject.FromObject(getByPath.Payload)["propertyValue"].Value<float>(), 1e-4f);

            var setByPath = SetPropertyTool.HandleCommand(new JObject
            {
                ["scenePath"] = scenePath,
                ["gameObjectPath"] = "Parent/UniqueTarget",
                ["componentType"] = "UnityEngine.Light",
                ["propertyPath"] = "intensity",
                ["value"] = 0.25,
            }) as VRCForgeToolResult;
            Assert.NotNull(setByPath);
            Assert.IsTrue(setByPath.IsSuccessful, setByPath.Message);
            Assert.AreEqual(0.25f, uniqueLight.intensity, 1e-4f);

            var getByGid = GetPropertyTool.HandleCommand(new JObject
            {
                ["globalObjectId"] = uniqueGid,
                ["componentType"] = "UnityEngine.Light",
                ["propertyPath"] = "intensity",
            }) as VRCForgeToolResult;
            Assert.NotNull(getByGid);
            Assert.IsTrue(getByGid.IsSuccessful, getByGid.Message);
            Assert.AreEqual(0.25f, JObject.FromObject(getByGid.Payload)["propertyValue"].Value<float>(), 1e-4f);

            var ambiguous = GetPropertyTool.HandleCommand(new JObject
            {
                ["scenePath"] = scenePath,
                ["gameObjectPath"] = "DuplicateItem",
                ["componentType"] = "UnityEngine.Light",
                ["propertyPath"] = "intensity",
            }) as VRCForgeToolResult;
            Assert.NotNull(ambiguous);
            Assert.IsFalse(ambiguous.IsSuccessful);
            var ambPayload = JObject.FromObject(ambiguous.Payload);
            Assert.AreEqual("not_executed", ambPayload.Value<string>("status"));
            Assert.AreEqual("target_ambiguous", ambPayload.Value<string>("reason"));
            Assert.AreEqual(2, ((JArray)ambPayload["candidates"]).Count);

            var missing = SetPropertyTool.HandleCommand(new JObject
            {
                ["scenePath"] = scenePath,
                ["gameObjectPath"] = "MissingObject",
                ["componentType"] = "UnityEngine.Light",
                ["propertyPath"] = "intensity",
                ["value"] = 0.5,
            }) as VRCForgeToolResult;
            Assert.NotNull(missing);
            Assert.IsFalse(missing.IsSuccessful);
            var missPayload = JObject.FromObject(missing.Payload);
            Assert.AreEqual("not_executed", missPayload.Value<string>("status"));
            Assert.AreEqual("target_not_found", missPayload.Value<string>("reason"));
        }

        [Test]
        public void BatchVisibilityToggleCollapsesIntoSingleUndoGroupAndSupportsRestoreItemsAndRollback()
        {
            var root = new GameObject("BatchAvatar");
            var outfitA = new GameObject("OutfitA");
            var outfitB = new GameObject("OutfitB");
            var outfitC = new GameObject("OutfitC");
            outfitA.transform.SetParent(root.transform, false);
            outfitB.transform.SetParent(root.transform, false);
            outfitC.transform.SetParent(root.transform, false);
            outfitA.SetActive(true);
            outfitB.SetActive(false);
            outfitC.SetActive(true);

            var batch = CallSuccess(SceneObjectToggler.HandleCommand, new JObject
            {
                ["items"] = new JArray
                {
                    new JObject { ["objectPath"] = "BatchAvatar/OutfitA", ["active"] = false },
                    new JObject { ["objectPath"] = "BatchAvatar/OutfitB", ["active"] = true },
                    new JObject { ["objectPath"] = "BatchAvatar/OutfitC", ["active"] = false },
                }
            });
            Assert.IsTrue(batch.Value<bool>("batch"));
            Assert.IsTrue(batch.Value<bool>("editModePreview"));
            Assert.IsTrue(batch.Value<bool>("singleUndoRestoreSupported"));
            Assert.AreEqual(3, batch.Value<int>("itemCount"));
            Assert.AreEqual(3, batch.Value<int>("changedCount"));
            Assert.AreEqual(3, ((JArray)batch["restoreItems"]).Count);
            Assert.IsFalse(outfitA.activeSelf);
            Assert.IsTrue(outfitB.activeSelf);
            Assert.IsFalse(outfitC.activeSelf);

            // A single Undo must restore the entire batch at once.
            Undo.PerformUndo();
            Assert.IsTrue(outfitA.activeSelf);
            Assert.IsFalse(outfitB.activeSelf);
            Assert.IsTrue(outfitC.activeSelf);

            // Second batch via SetGameObjectActiveTool rolls back cleanly via SceneMutationJournal.
            var journalBatch = CallSuccess(SetGameObjectActiveTool.HandleCommand, new JObject
            {
                ["editModePreview"] = true,
                ["items"] = new JArray
                {
                    new JObject { ["gameObjectPath"] = "BatchAvatar/OutfitA", ["active"] = false },
                    new JObject { ["gameObjectPath"] = "BatchAvatar/OutfitB", ["active"] = true },
                }
            });
            Assert.IsFalse(outfitA.activeSelf);
            Assert.IsTrue(outfitB.activeSelf);

            var rb = Rollback(journalBatch.Value<string>("sceneMutationJournalId"));
            Assert.IsTrue(rb.Value<bool>("ok"));
            Assert.IsTrue(outfitA.activeSelf);
            Assert.IsFalse(outfitB.activeSelf);

            // Invalid/missing item in batch must fail before mutating any object.
            var missing = SetGameObjectActiveTool.HandleCommand(new JObject
            {
                ["items"] = new JArray
                {
                    new JObject { ["gameObjectPath"] = "BatchAvatar/OutfitA", ["active"] = false },
                    new JObject { ["gameObjectPath"] = "BatchAvatar/DoesNotExist", ["active"] = true },
                }
            }) as VRCForgeToolResult;
            Assert.NotNull(missing);
            Assert.IsFalse(missing.IsSuccessful);
            Assert.IsTrue(outfitA.activeSelf);

            // Duplicate resolved item must be rejected before mutation.
            var dup = SetGameObjectActiveTool.HandleCommand(new JObject
            {
                ["items"] = new JArray
                {
                    new JObject { ["gameObjectPath"] = "BatchAvatar/OutfitA", ["active"] = false },
                    new JObject { ["gameObjectPath"] = "BatchAvatar/OutfitA", ["active"] = true },
                }
            }) as VRCForgeToolResult;
            Assert.NotNull(dup);
            Assert.IsFalse(dup.IsSuccessful);
            Assert.IsTrue(outfitA.activeSelf);
        }
    }
}
