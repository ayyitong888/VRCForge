using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine.SceneManagement;
using VRC.Core;
#if UDON
using VRC.SDK3.Editor;
#endif
using VRC.SDKBase;
using VRC.SDKBase.Editor;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_world_build_readiness", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: read World Builder blockers. When NOT to use: do not build or auto-fix.",
        Category = "diagnostics")]
    public static class WorldBuilderReadiness
    {
        public sealed class Parameters
        {
            [VRCForgeInput("Exact saved scene asset path.")] public string scenePath { get; set; }
            [VRCForgeInput("Compiler entry limit.", IsRequired = false)] public int maxErrors { get; set; } = 50;
        }

        public static object HandleCommand(JObject args)
        {
#if !UDON
            return VRCForgeToolResult.Completed("World Builder unavailable.",
                new { ready = false, builderAvailable = false, blockingReasons = new[] { "SDK World Builder requires UDON." } });
#else
            var p = args.ToObject<Parameters>();
            return VRCForgeToolResult.Completed("World Builder prerequisites and cached alerts.",
                Inspect(p.scenePath, p.maxErrors, out _));
#endif
        }

#if UDON
        internal static JObject Inspect(string path, int limit, out IVRCSdkWorldBuilderApi builder)
            => Inspect(path, limit, out builder, out _);

        internal static JObject Inspect(string path, int limit, out IVRCSdkWorldBuilderApi builder, out bool initializing)
        {
            var scene = SceneManager.GetActiveScene();
            var reasons = new JArray();
            if (string.IsNullOrEmpty(path) || scene.path != path)
                reasons.Add("The requested saved World scene is not active.");
            if (SceneManager.sceneCount != 1) reasons.Add("More than one scene is open.");
            if (scene.isDirty) reasons.Add("The active scene has unsaved changes.");
            if (EditorApplication.isPlayingOrWillChangePlaymode || EditorApplication.isUpdating ||
                EditorApplication.isCompiling || BuildPipeline.isBuildingPlayer)
                reasons.Add("Editor busy or in Play.");
            var descriptors = scene.GetRootGameObjects()
                .SelectMany(root => root.GetComponentsInChildren<VRC_SceneDescriptor>(true)).ToArray();
            if (descriptors.Length != 1 || !descriptors[0].gameObject.activeInHierarchy)
                reasons.Add("The active scene needs exactly one active World descriptor.");
            var compile = CompileErrorMonitor.ReadCoreInfoSnapshot(limit);
            if (EditorUtility.scriptCompilationFailed || (bool?)compile["hasErrors"] == true)
                reasons.Add("Unity script compilation failed.");
            var udonErrors = UdonSharp.UdonSharpProgramAsset.AnyUdonSharpScriptHasError();
            if (udonErrors) reasons.Add("UdonSharp compilation errors. Inspect Unity Console.");
            var client = SDKClientUtilities.GetSavedVRCInstallPath();
            if (!File.Exists(client)) reasons.Add("SDK client executable missing. Check Installed Client Path.");
            var panel = VRCSdkControlPanel.window;
            var loggedIn = APIUser.IsLoggedIn;
            // Both legacy and V3 register the same API. TryGetBuilder returns the first
            // match and can populate the registry. Only the selected instance runs validations.
            const BindingFlags flags = BindingFlags.Instance | BindingFlags.NonPublic;
            builder = panel == null ? null : typeof(VRCSdkControlPanel).GetField("_selectedBuilder", flags)
                ?.GetValue(panel) as IVRCSdkWorldBuilderApi;
            initializing = reasons.Count == 0;
            var alerts = new JArray();
            var checkedScene = false;
            if (panel == null) reasons.Add("The SDK panel is closed.");
            else if (builder == null) reasons.Add("The SDK panel has not selected a World Builder.");
            else
            {
                if (builder.BuildState == SdkBuildState.Building)
                {
                    reasons.Add("SDK build already active.");
                    initializing = false;
                }
                // SDK 3.10.7 validates the cached first descriptor, not an argument to BuildAndTest.
                var cached = builder.GetType().GetField("_scenes", flags)?.GetValue(builder) as VRC_SceneDescriptor[];
                checkedScene = panel.CheckedForIssues && descriptors.Length == 1 && cached?.Length == 1
                    && cached[0] == descriptors[0] && ReferenceEquals(panel,
                        builder.GetType().GetField("_builder", flags)?.GetValue(builder));
                if (!checkedScene) reasons.Add("SDK Builder has no checked cache for this scene.");
                else
                {
                    foreach (var item in new UnityEngine.Object[] { panel, descriptors[0] })
                    {
                        foreach (var issue in panel.GetGuiErrorsOrIssuesForItem(item))
                        {
                            alerts.Add(new JObject { ["target"] = item.name, ["severity"] = "error", ["message"] = issue.issueText });
                            reasons.Add(issue.issueText);
                        }
                    }
                }
            }
            if (!loggedIn)
                reasons.Add("The SDK is signed out. Sign in to the VRChat SDK.");
            initializing &= !loggedIn || !checkedScene;
            if (alerts.Count != 0) initializing = false;
            return new JObject
            {
                ["sdkLoggedIn"] = loggedIn, ["panelOpen"] = panel != null, ["sceneCount"] = SceneManager.sceneCount,
                ["projectPath"] = CheckpointPrepareTool.ProjectRoot(), ["scenePath"] = scene.path,
                ["requestedScenePath"] = path, ["sceneDirty"] = scene.isDirty, ["descriptorCount"] = descriptors.Length,
                ["clientPath"] = client, ["clientExists"] = File.Exists(client), ["compile"] = compile,
                ["udonSharpErrors"] = udonErrors, ["builderAvailable"] = builder != null,
                ["checkedScene"] = checkedScene, ["alerts"] = alerts, ["alertScope"] = "cached blocking errors only",
                ["ready"] = reasons.Count == 0, ["blockingReasons"] = reasons
            };
        }
#endif
    }
}
