// Run inside the World Editor assembly with a saved scene open and the SDK signed out.
#if UDON
using System;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEngine.SceneManagement;
using VRC.Core;

namespace VRCForge.Editor
{
    internal static class WorldReadinessReplay
    {
        internal static JObject Run()
        {
            var scene = SceneManager.GetActiveScene();
            if (APIUser.IsLoggedIn || string.IsNullOrEmpty(scene.path))
                throw new InvalidOperationException("Expected the signed-out World fixture.");
            var result = WorldBuilderReadiness.Inspect(scene.path, 50, out _);
            if ((bool?)result["sdkLoggedIn"] != false ||
                (bool?)result["panelOpen"] != (VRCSdkControlPanel.window != null) ||
                (bool?)result["sceneDirty"] != scene.isDirty ||
                (bool?)result["ready"] != false ||
                !result["blockingReasons"].Values<string>().Any(message => message.Contains("signed out")))
                throw new InvalidOperationException("Missing signed-out Builder diagnostics.");
            return result;
        }
    }
}
#endif
