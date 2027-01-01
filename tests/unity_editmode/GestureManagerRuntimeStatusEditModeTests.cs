using System.Collections;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
using UnityEngine;
using UnityEngine.TestTools;
using VRCForge.Core.MCP;
using VRCForge.Editor;

namespace VRCForge.Tests.EditMode
{
    public sealed class GestureManagerRuntimeStatusEditModeTests
    {
        [TestCase(false, 0, 0, 0, 0, false, "no_components")]
        [TestCase(false, 1, 1, 0, 0, true, "edit_enabled_unbound")]
        [TestCase(true, 1, 1, 0, 0, true, "play_unbound")]
        [TestCase(true, 1, 1, 1, 0, true, "play_bound_other_target")]
        [TestCase(true, 1, 1, 1, 1, true, "play_bound_target")]
        [TestCase(true, 1, 1, 1, 0, false, "play_bound")]
        [TestCase(false, 1, 0, 0, 0, false, "components_disabled_or_inactive")]
        public void ClassifiesSceneAndRuntimeBindingStates(
            bool isPlayMode,
            int sceneManagerCount,
            int enabledManagerCount,
            int boundManagerCount,
            int targetManagerCount,
            bool hasRequestedTarget,
            string expected)
        {
            Assert.AreEqual(expected, GestureManagerRuntimeBridge.ClassifyBindingState(
                isPlayMode,
                sceneManagerCount,
                enabledManagerCount,
                boundManagerCount,
                targetManagerCount,
                hasRequestedTarget));
        }
    }

    public sealed class PlayModeWriteStateTests
    {
        [UnityTearDown]
        public IEnumerator ExitPlayback()
        {
            if (EditorApplication.isPlaying)
                yield return new ExitPlayMode();
        }

        [UnityTest]
        public IEnumerator ConditionalExitPreservesExistingPlayAndRejectsUnrelatedEntry()
        {
            yield return new EnterPlayMode();
            var request = new JObject { ["isPlaying"] = false, ["playModeTransitionId"] = "" };
            var kept = (VRCForgeToolResult)SetPlayModeTool.HandleCommand(request);
            Assert.IsTrue(kept.IsSuccessful);
            Assert.IsTrue((bool)JObject.FromObject(kept.Payload)["playModePreserved"]);
            request["playModeTransitionId"] = "another-entry";
            var rejected = (VRCForgeToolResult)SetPlayModeTool.HandleCommand(request);
            Assert.AreEqual("play_mode_transition_changed", rejected.ErrorCode);
            Assert.IsTrue(EditorApplication.isPlaying);
            Assert.IsTrue(EditorApplication.isPlayingOrWillChangePlaymode);
        }

        [UnityTest]
        public IEnumerator ConnectedManagerShowsAvatarInSceneWithoutChangingSelection()
        {
            yield return new EnterPlayMode();
            var scene = EditorWindow.GetWindow<SceneView>();
            var game = EditorWindow.GetWindow(typeof(EditorWindow).Assembly.GetType("UnityEditor.GameView"));
            var avatar = GameObject.CreatePrimitive(PrimitiveType.Capsule);
            var manager = new GameObject("Manager");
            try
            {
                avatar.transform.position = new Vector3(12, 3, 4);
                Selection.activeGameObject = manager;
                scene.pivot = Vector3.zero;
                scene.size = 80;
                game.Focus();
                var binding = new GestureManagerRuntimeBridge.ManagerBinding {
                    Avatar = avatar, AvatarPath = avatar.name, ManagerPath = manager.name, Module = new object()
                };
                GestureManagerEnterPlayModeTool.Connected(binding, "test", "already_playing");
                yield return null;
                Assert.AreSame(scene, EditorWindow.focusedWindow);
                Assert.Less(Vector3.Distance(scene.pivot, avatar.transform.position), 0.01f);
                Assert.That(scene.size, Is.InRange(1f, 4f));
                Assert.AreSame(manager, Selection.activeGameObject);
            }
            finally
            {
                Object.DestroyImmediate(manager);
                Object.DestroyImmediate(avatar);
            }
        }

        [UnityTest]
        public IEnumerator CheckpointDeclinesBeforeMutationUntilEditMode()
        {
            yield return new EnterPlayMode();
            var result = (VRCForgeToolResult)CheckpointPrepareTool.HandleCommand(new JObject());
            Assert.IsFalse(result.IsSuccessful);
            Assert.AreEqual("checkpoint_play_mode", result.ErrorCode);
            var facts = JObject.FromObject(result.Payload);
            Assert.AreEqual(true, (bool?)facts["blocking"]);
            Assert.AreEqual(true, (bool?)facts["isPlayMode"]);
            Assert.AreEqual(false, (bool?)facts["mutationStarted"]);
            Assert.AreEqual(false, (bool?)facts["saved"]);
            Assert.AreEqual(false, (bool?)facts["committed"]);
            Assert.AreEqual(true, (bool?)facts["safeToRetry"]);
            yield return new ExitPlayMode();
            Assert.DoesNotThrow(CheckpointPrepareTool.EnsureEditorReady);
        }

        [UnityTest]
        public IEnumerator GenericPlayDoesNotProveTargetBinding()
        {
            yield return new EnterPlayMode();
            var request = new JObject
            {
                ["avatarPath"] = "UnboundTestAvatar", ["durationSeconds"] = 1,
                ["frameCount"] = 2, ["width"] = 128, ["height"] = 128
            };
            var result = (VRCForgeToolResult)RuntimeObservation.Start(request);
            Assert.IsFalse(result.IsSuccessful);
            var facts = JObject.FromObject(result.Payload);
            Assert.AreEqual(false, (bool?)facts["mutationStarted"]);
            var details = facts["details"];
            Assert.IsNotNull(details);
            Assert.AreEqual(true, (bool?)details["isPlayMode"]);
            Assert.AreEqual(0, (int?)details["targetManagerCount"]);
            Assert.AreEqual(request["avatarPath"], details["targetAvatarPath"]);
            Assert.IsNotEmpty((string)details["bindingState"]);
        }
    }
}
