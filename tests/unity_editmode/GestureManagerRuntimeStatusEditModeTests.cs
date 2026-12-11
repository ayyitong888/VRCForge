using NUnit.Framework;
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
}
