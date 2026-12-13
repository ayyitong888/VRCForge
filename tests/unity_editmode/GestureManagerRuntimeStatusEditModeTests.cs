using System.Collections;
using Newtonsoft.Json.Linq;
using NUnit.Framework;
using UnityEditor;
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
