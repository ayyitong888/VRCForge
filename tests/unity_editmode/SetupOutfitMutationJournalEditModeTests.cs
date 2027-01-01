using System;
using System.Collections;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.TestTools;
using VRC.SDK3.Avatars.Components;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class SetupOutfitMutationJournalEditModeTests
    {
        private string scenePath;

        [TearDown]
        public void CleanScene()
        {
            SceneMutationJournal.ClearAllSnapshots();
            EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            if (scenePath != null) AssetDatabase.DeleteAsset(scenePath);
        }

        [UnityTest]
        public IEnumerator FailedSetupRetainsItsSnapshotUntilRollback()
        {
            var scene = EditorSceneManager.NewScene(NewSceneSetup.EmptyScene, NewSceneMode.Single);
            var avatar = new GameObject("Avatar");
            avatar.AddComponent<VRCAvatarDescriptor>();
            var target = new GameObject("Part");
            target.transform.SetParent(avatar.transform);
            scenePath = "Assets/SetupFailure-" + Guid.NewGuid().ToString("N") + ".unity";
            Assert.IsTrue(EditorSceneManager.SaveScene(scene, scenePath));
            // Missing bones make the plug-in decline setup after the job started its edit.
            var pending = (VRCForgeToolResult)SetupOutfitTool.HandleCommand(new JObject {
                ["avatarPath"] = avatar.name, ["outfitPath"] = "Avatar/Part", ["preview"] = false,
                ["targetGlobalObjectId"] = GlobalObjectId.GetGlobalObjectIdSlow(target).ToString(),
            });
            Assert.IsTrue(pending.IsSuccessful, pending.Message);
            var query = new JObject { ["jobId"] = ((JObject)pending.Payload)["jobId"] };
            JObject receipt;
            var deadline = EditorApplication.timeSinceStartup + 15;
            do
            {
                yield return null;
                receipt = (JObject)((VRCForgeToolResult)SetupOutfitTool.HandleCommand(query)).Payload;
                Assert.Less(EditorApplication.timeSinceStartup, deadline);
            } while (receipt.Value<bool>("pending"));
            Assert.IsFalse(receipt.Value<bool>("ok"));
            Assert.IsTrue(receipt.Value<bool>("checkpointRecoveryRequired"), receipt.ToString());
            var entry = receipt.Value<string>("sceneMutationJournalId");
            Assert.IsFalse(string.IsNullOrEmpty(entry), receipt.ToString());
            Assert.IsTrue(receipt.Value<bool>("mutationStarted"));
            Assert.AreEqual(scenePath, receipt.Value<string>("scenePath"));
            Assert.AreEqual(SceneMutationJournal.EffectiveSessionToken, receipt.Value<string>("coreInstanceId"));
            target.name = "LaterEdit";
            var result = SceneMutationJournal.Rollback(new[] { entry }, receipt.Value<string>("coreInstanceId"));
            Assert.IsTrue(result.IsSuccessful, result.Message);
            Assert.AreEqual(1, JObject.FromObject(result.Payload).Value<int>("skippedCount"));
            Assert.IsTrue(avatar.transform.Find("LaterEdit") != null);
            Assert.IsFalse(SceneMutationJournal.Rollback(new[] { entry }).IsSuccessful);
        }
    }
}
