using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using VRCForge.Core.MCP;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_apply_clothing_fx",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Author simple clothing toggle FX assets via a predefined VRCForge tool."
    )]
    public static class ClothingFxAuthor
    {
        public class Parameters
        {
            [VRCForgeInput("Optional avatar root hierarchy path; empty is allowed only when selection is unambiguous.", IsRequired = false)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("One or more clothing items. Each item may specify displayName/name, parameterName, animationClipName, sampleObjectPath/objectPath, and writeDefaults for a new layer.", IsRequired = true)]
            public JArray items { get; set; } = new JArray();
        }

        public static object HandleCommand(JObject @params)
        {
            var receipts = new List<TransactionReceipt>();
            var assetDir = "";
            var mutationStarted = false;
            var failurePhase = "preflight";
            try
            {
                var avatarPath = (@params?["avatarPath"]?.ToString() ?? string.Empty).Trim();
                var items = @params?["items"] as JArray;
                if (items == null || items.Count == 0)
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: items");
                }

                var descriptor = ResolveAvatarDescriptor(avatarPath);
                assetDir = GeneratedAssetPaths.ResolveDirectory("", descriptor.name, GeneratedAssetPaths.Animations, "FX");
                var fxController = descriptor.baseAnimationLayers
                    .FirstOrDefault(layer => layer.type == VRCAvatarDescriptor.AnimLayerType.FX)
                    .animatorController as AnimatorController;
                if (fxController == null)
                {
                    return VRCForgeToolResult.Failed("No FX AnimatorController found on the avatar.");
                }

                var parametersAsset = descriptor.expressionParameters;
                if (parametersAsset == null)
                {
                    return VRCForgeToolResult.Failed("No VRCExpressionParameters found on the avatar.");
                }

                var menuAsset = descriptor.expressionsMenu;
                if (menuAsset == null)
                {
                    return VRCForgeToolResult.Failed("No VRCExpressionsMenu found on the avatar.");
                }
                var resolvedPaths = PreflightItems(descriptor.transform, menuAsset, items);
                var newLayerWriteDefaults = ResolveNewLayerWriteDefaults(fxController, descriptor, resolvedPaths.Keys);
                var fxControllerPath = AssetDatabase.GetAssetPath(fxController);
                var parametersPath = AssetDatabase.GetAssetPath(parametersAsset);
                var menuPath = AssetDatabase.GetAssetPath(menuAsset);
                var clipPlans = PlanClips(fxController, resolvedPaths.Keys, assetDir);
                var affectedAssets = clipPlans.Values.SelectMany(plan => new[] { plan.On, plan.Off }).Distinct()
                    .Select(path => AssetDatabase.LoadAssetAtPath<AnimationClip>(path)).Cast<UnityEngine.Object>()
                    .Concat(new UnityEngine.Object[] { fxController, parametersAsset, menuAsset }).ToArray();
                var saveScope = new WardrobeAssetSaveScope(affectedAssets);
                var controllerReceipt = new TransactionReceipt { Asset = fxControllerPath, Before = DescribeAsset(fxController) };
                var parametersReceipt = new TransactionReceipt { Asset = parametersPath, Before = DescribeAsset(parametersAsset) };
                var menuReceipt = new TransactionReceipt { Asset = menuPath, Before = DescribeAsset(menuAsset) };
                receipts.Add(controllerReceipt);
                receipts.Add(parametersReceipt);
                receipts.Add(menuReceipt);

                var created = new List<object>();
                var skipped = new List<object>();
                var authoredClips = new Dictionary<string, (AnimationClip Clip, bool Active, List<string> Paths)>();
                foreach (var item in items.OfType<JObject>())
                {
                    var displayName = FirstNonEmpty(item, "displayName", "name");
                    var clipName = FirstNonEmpty(item, "animationClipName");
                    var objectPath = FirstNonEmpty(item, "sampleObjectPath", "objectPath");
                    if (string.IsNullOrWhiteSpace(displayName))
                    {
                        displayName = "Clothing";
                    }
                    var paramName = ResolveParameterName(item, displayName);
                    if (string.IsNullOrWhiteSpace(clipName))
                    {
                        clipName = "FX_" + SanitizeName(displayName) + "_Toggle";
                    }
                    if (string.IsNullOrWhiteSpace(objectPath))
                    {
                        skipped.Add(new { displayName, parameterName = paramName, reason = "No scene object path; existing menu/parameter controls do not need new active-state clips." });
                        continue;
                    }

                    (var clipOnPath, var clipOffPath) = clipPlans[item];
                    var clipOnReceipt = new TransactionReceipt { Asset = clipOnPath, Before = DescribeAsset(AssetDatabase.LoadAssetAtPath<AnimationClip>(clipOnPath)) };
                    var clipOffReceipt = new TransactionReceipt { Asset = clipOffPath, Before = DescribeAsset(AssetDatabase.LoadAssetAtPath<AnimationClip>(clipOffPath)) };
                    receipts.Add(clipOnReceipt);
                    receipts.Add(clipOffReceipt);
                    mutationStarted = true;
                    failurePhase = "unity_mutation";
                    var clipOn = LoadOrCreateClip(clipOnPath, clipName + "_ON");
                    var clipOff = LoadOrCreateClip(clipOffPath, clipName + "_OFF");
                    var binding = new EditorCurveBinding { path = resolvedPaths[item], type = typeof(GameObject), propertyName = "m_IsActive" };
                    AnimationUtility.SetEditorCurve(clipOn, binding, AnimationCurve.Constant(0f, 0f, 1f));
                    AnimationUtility.SetEditorCurve(clipOff, binding, AnimationCurve.Constant(0f, 0f, 0f));
                    EditorUtility.SetDirty(clipOn);
                    EditorUtility.SetDirty(clipOff);
                    if (!authoredClips.ContainsKey(clipOnPath)) authoredClips.Add(clipOnPath, (clipOn, true, new List<string>()));
                    if (!authoredClips.ContainsKey(clipOffPath)) authoredClips.Add(clipOffPath, (clipOff, false, new List<string>()));
                    authoredClips[clipOnPath].Paths.Add(binding.path);
                    authoredClips[clipOffPath].Paths.Add(binding.path);

                    EnsureFxLayer(fxController, displayName, paramName, clipOn, clipOff, newLayerWriteDefaults);
                    EnsureExpressionParameter(parametersAsset, paramName);
                    EnsureMenuToggle(menuAsset, displayName, paramName);
                    created.Add(new { displayName, parameterName = paramName, sampleObjectPath = objectPath });
                }

                object readback = null;
                if (mutationStarted)
                {
                    var names = resolvedPaths.Keys.Select(ItemParameterName).Distinct().ToArray();
                    var expectedController = WardrobeToggleReadback.DescribeController(fxController, names, names);
                    var expectedExpressionAssets = ExpressionWritePersistence.Capture(parametersAsset);
                    expectedExpressionAssets.Add(menuPath, JToken.Parse(EditorJsonUtility.ToJson(menuAsset)));
                    var expectedCurves = authoredClips.ToDictionary(pair => pair.Key, pair =>
                        WardrobeToggleReadback.CaptureActiveCurves(pair.Value.Clip, pair.Value.Paths, pair.Value.Active));

                    failurePhase = "asset_save";
                    EditorUtility.SetDirty(fxController);
                    EditorUtility.SetDirty(parametersAsset);
                    EditorUtility.SetDirty(menuAsset);
                    saveScope.Save(authoredClips.Values.Select(clip => (UnityEngine.Object)clip.Clip).ToArray());
                    failurePhase = "persisted_readback";
                    var controller = WardrobeToggleReadback.ReadController(fxControllerPath, expectedController, names, names);
                    var expressions = WardrobeToggleReadback.ReadExpressionAssets(expectedExpressionAssets);
                    var curves = expectedCurves.Select(pair => WardrobeToggleReadback.ReadActiveCurves(pair.Key, pair.Value)).ToArray();
                    readback = new { persisted = true, controller, expressions, curves };
                    foreach (var receipt in receipts)
                    {
                        receipt.After = DescribeAsset(AssetDatabase.LoadMainAssetAtPath(receipt.Asset));
                        receipt.Status = "succeeded";
                    }
                }

                return VRCForgeToolResult.Completed(
                    $"Authored {created.Count} clothing FX item(s).",
                    new
                    {
                        schema = "vrcforge.clothing_fx_write.v1",
                        ok = true,
                        preview = false,
                        verified = mutationStarted,
                        persistedReadback = mutationStarted,
                        mutationStarted,
                        mutationApplied = mutationStarted,
                        committed = true,
                        commitState = mutationStarted ? "committed" : "no_change",
                        readback,
                        createdCount = created.Count,
                        skippedCount = skipped.Count,
                        created,
                        skipped,
                        assetDir,
                        transaction = BuildTransaction(receipts, assetDir)
                    });
            }
            catch (Exception ex)
            {
                var failed = receipts.FirstOrDefault(item => item.Status == "not_attempted");
                if (failed != null)
                {
                    failed.Status = "failed";
                    failed.Error = ex.Message;
                }
                return VRCForgeToolResult.FailedWithException($"Clothing FX authoring failed: {ex.Message}\n{ex.StackTrace}",
                    ex,
                    new { schema = "vrcforge.clothing_fx_write.v1", ok = false, verified = false, mutationStarted,
                        committed = false, commitState = mutationStarted ? "unknown" : "not_started", failurePhase,
                        checkpointRecoveryRequired = mutationStarted, retryable = false, transaction = BuildTransaction(receipts, assetDir) });
            }
        }

        private static Dictionary<JObject, (string On, string Off)> PlanClips(AnimatorController controller,
            IEnumerable<JObject> items, string assetDir)
        {
            var result = new Dictionary<JObject, (string On, string Off)>();
            var planned = new Dictionary<string, (string Display, string On, string Off)>(StringComparer.Ordinal);
            var clipDirections = new Dictionary<string, bool>(StringComparer.OrdinalIgnoreCase);
            foreach (var item in items)
            {
                var display = FirstNonEmpty(item, "displayName", "name");
                if (string.IsNullOrWhiteSpace(display)) display = "Clothing";
                var parameter = ResolveParameterName(item, display);
                WardrobeToggleReadback.RequireParameterType(controller, parameter, AnimatorControllerParameterType.Bool);
                if (!planned.TryGetValue(parameter, out var plan))
                {
                    var layers = controller.layers.Where(layer => layer.name == parameter).ToArray();
                    if (layers.Length > 1) throw new InvalidOperationException("Clothing FX layer is ambiguous: " + parameter);
                    var clipName = FirstNonEmpty(item, "animationClipName");
                    if (string.IsNullOrWhiteSpace(clipName)) clipName = "FX_" + SanitizeName(display) + "_Toggle";
                    var onPath = layers.Length == 0 ? GeneratedAssetPaths.ValidateNewAssetPath($"{assetDir}/{clipName}_ON.anim")
                        : ExistingStateClipPath(controller, parameter, display + "_ON");
                    var offPath = layers.Length == 0 ? GeneratedAssetPaths.ValidateNewAssetPath($"{assetDir}/{clipName}_OFF.anim")
                        : ExistingStateClipPath(controller, parameter, display + "_OFF");
                    if (onPath == null || offPath == null)
                        throw new InvalidOperationException("Existing clothing FX layer has no matching editable On/Off clips: " + parameter);
                    AddClipDirection(clipDirections, onPath, true);
                    AddClipDirection(clipDirections, offPath, false);
                    plan = (display, onPath, offPath);
                    planned.Add(parameter, plan);
                }
                if (plan.Display != display)
                    throw new InvalidOperationException("One clothing FX parameter cannot target differently named On/Off states: " + parameter);
                result.Add(item, (plan.On, plan.Off));
            }
            return result;
        }

        private static void AddClipDirection(IDictionary<string, bool> clips, string path, bool active)
        {
            if (clips.TryGetValue(path, out var established) && established != active)
                throw new InvalidOperationException("A clothing animation clip cannot contain both On and Off results: " + path);
            clips[path] = active;
        }

        private static string ItemParameterName(JObject item)
        {
            var display = FirstNonEmpty(item, "displayName", "name");
            return ResolveParameterName(item, string.IsNullOrWhiteSpace(display) ? "Clothing" : display);
        }

        private static object DescribeAsset(UnityEngine.Object asset)
        {
            return asset == null
                ? (object)new { exists = false }
                : new
                {
                    exists = true,
                    assetPath = AssetDatabase.GetAssetPath(asset),
                    value = JToken.Parse(EditorJsonUtility.ToJson(asset))
                };
        }

        private static object BuildTransaction(List<TransactionReceipt> receipts, string assetDir)
        {
            var transactionItems = receipts
                .Where(item => item.Status != "not_attempted")
                .Select(item => new
                {
                    asset = item.Asset,
                    before = item.Before,
                    after = item.After,
                    status = item.Status,
                    error = item.Error,
                    rolled_back = item.RolledBack
                })
                .ToList();
            return new
            {
                assets_touched = transactionItems.Count,
                items = transactionItems.Take(20).ToArray(),
                handle = assetDir
            };
        }

        private sealed class TransactionReceipt
        {
            public string Asset = "";
            public object Before;
            public object After;
            public string Status = "not_attempted";
            public string Error = "";
            public bool RolledBack = false;
        }

        private static Dictionary<JObject, string> PreflightItems(Transform avatarRoot, VRCExpressionsMenu menu, JArray items)
        {
            if (menu.controls == null)
                throw new InvalidOperationException("The expressions menu controls are unavailable.");
            var paths = new Dictionary<JObject, string>();
            var newParameters = new HashSet<string>(StringComparer.Ordinal);
            foreach (var item in items.OfType<JObject>())
            {
                var objectPath = FirstNonEmpty(item, "sampleObjectPath", "objectPath");
                if (string.IsNullOrWhiteSpace(objectPath)) { continue; }
                paths[item] = ResolveRelativeObjectPath(avatarRoot, objectPath);
                var displayName = FirstNonEmpty(item, "displayName", "name");
                if (string.IsNullOrWhiteSpace(displayName)) { displayName = "Clothing"; }
                var parameter = ResolveParameterName(item, displayName);
                if (!menu.controls.Any(control => control.parameter != null && control.parameter.name == parameter))
                    newParameters.Add(parameter);
            }
            if (menu.controls.Count + newParameters.Count > VRCExpressionsMenu.MAX_CONTROLS)
                throw new InvalidOperationException("The expressions menu has insufficient space for the requested clothing toggles.");
            return paths;
        }

        private static string ResolveParameterName(JObject item, string displayName)
        {
            var parameter = FirstNonEmpty(item, "parameterName");
            return string.IsNullOrWhiteSpace(parameter) ? "Cloth_" + SanitizeName(displayName) : parameter;
        }

        private static Dictionary<string, bool> ResolveNewLayerWriteDefaults(AnimatorController controller, VRCAvatarDescriptor avatar,
            IEnumerable<JObject> items)
        {
            var existingLayerNames = new HashSet<string>(controller.layers.Select(layer => layer.name), StringComparer.Ordinal);
            var resolved = new Dictionary<string, bool>(StringComparer.Ordinal);
            foreach (var item in items)
            {
                var displayName = FirstNonEmpty(item, "displayName", "name");
                var layerName = ResolveParameterName(item, string.IsNullOrWhiteSpace(displayName) ? "Clothing" : displayName);
                if (existingLayerNames.Contains(layerName) || resolved.ContainsKey(layerName)) continue;
                var requested = item.Value<bool?>("writeDefaults");
                resolved.Add(layerName, AnimatorWriteDefaults.Resolve(controller, null, requested, avatar: avatar));
            }
            return resolved;
        }

        private static string ResolveRelativeObjectPath(Transform avatarRoot, string rawPath)
        {
            var path = NormalizePath(rawPath);
            var rootPath = NormalizePath(GetTransformPath(avatarRoot));
            var fullPath = path == rootPath || path.StartsWith(rootPath + "/", StringComparison.Ordinal)
                ? path : rootPath + "/" + path;
            var matches = avatarRoot.GetComponentsInChildren<Transform>(true)
                .Where(item => NormalizePath(GetTransformPath(item)) == fullPath).Distinct().ToList();
            if (matches.Count != 1)
                throw new InvalidOperationException($"Clothing object path is missing, outside the Avatar, or ambiguous: '{rawPath}'.");
            return fullPath == rootPath ? string.Empty : fullPath.Substring(rootPath.Length + 1);
        }

        private static AnimationClip LoadOrCreateClip(string path, string clipName)
        {
            var clip = AssetDatabase.LoadAssetAtPath<AnimationClip>(path);
            if (clip == null)
            {
                path = GeneratedAssetPaths.ValidateNewAssetPath(path);
                EnsureAssetFolder(Path.GetDirectoryName(path)?.Replace("\\", "/") ?? "");
                clip = new AnimationClip { name = clipName };
                AssetDatabase.CreateAsset(clip, path);
            }
            else
            {
                clip.name = clipName;
            }

            return clip;
        }

        private static string ExistingStateClipPath(AnimatorController controller, string layerName, string stateName)
        {
            var layer = controller.layers.FirstOrDefault(item => item.name == layerName);
            if (layer?.stateMachine == null) return null;
            var states = layer.stateMachine.states.Where(item => item.state != null && item.state.name == stateName).ToArray();
            var clip = states.Length == 1 ? states[0].state.motion as AnimationClip : null;
            var path = clip != null ? AssetDatabase.GetAssetPath(clip) : "";
            return !string.IsNullOrWhiteSpace(path) && AssetDatabase.LoadMainAssetAtPath(path) == clip ? path : null;
        }

        private static void EnsureAssetFolder(string assetPath)
        {
            var normalized = GeneratedAssetPaths.ValidateNewAssetPath(assetPath);
            var parts = normalized.Split('/');
            if (parts.Length == 0 || parts[0] != "Assets")
            {
                throw new InvalidOperationException($"Generated asset folder must be under Assets: {assetPath}");
            }

            var current = "Assets";
            for (var index = 1; index < parts.Length; index++)
            {
                var next = $"{current}/{parts[index]}";
                if (!AssetDatabase.IsValidFolder(next))
                {
                    AssetDatabase.CreateFolder(current, parts[index]);
                }
                current = next;
            }
        }

        private static void EnsureFxLayer(AnimatorController controller, string displayName, string paramName, AnimationClip clipOn, AnimationClip clipOff,
            IReadOnlyDictionary<string, bool> newLayerWriteDefaults)
        {
            if (!controller.parameters.Any(parameter => parameter.name == paramName))
            {
                controller.AddParameter(paramName, AnimatorControllerParameterType.Bool);
            }
            if (controller.layers.Any(layer => layer.name == paramName))
            {
                return;
            }

            controller.AddLayer(paramName);
            var layers = controller.layers;
            var layer = layers[layers.Length - 1];
            layer.defaultWeight = 1f;
            var stateMachine = layer.stateMachine;
            var stateOn = stateMachine.AddState(displayName + "_ON");
            var stateOff = stateMachine.AddState(displayName + "_OFF");
            stateOn.writeDefaultValues = newLayerWriteDefaults[paramName];
            stateOff.writeDefaultValues = stateOn.writeDefaultValues;
            stateOn.motion = clipOn;
            stateOff.motion = clipOff;

            var transitionOn = stateMachine.AddAnyStateTransition(stateOn);
            transitionOn.hasExitTime = false;
            transitionOn.duration = 0f;
            transitionOn.AddCondition(AnimatorConditionMode.If, 0f, paramName);

            var transitionOff = stateMachine.AddAnyStateTransition(stateOff);
            transitionOff.hasExitTime = false;
            transitionOff.duration = 0f;
            transitionOff.AddCondition(AnimatorConditionMode.IfNot, 0f, paramName);
            controller.layers = layers;
        }

        private static void EnsureExpressionParameter(VRCExpressionParameters asset, string paramName)
        {
            var list = asset.parameters?.ToList() ?? new List<VRCExpressionParameters.Parameter>();
            if (list.Any(parameter => parameter.name == paramName))
            {
                return;
            }

            list.Add(new VRCExpressionParameters.Parameter
            {
                name = paramName,
                valueType = VRCExpressionParameters.ValueType.Bool,
                defaultValue = 1f,
                saved = true,
                networkSynced = true
            });
            asset.parameters = list.ToArray();
        }

        private static void EnsureMenuToggle(VRCExpressionsMenu menu, string displayName, string paramName)
        {
            if (menu.controls != null && menu.controls.Any(control => control.parameter != null && control.parameter.name == paramName))
            {
                return;
            }
            if (menu.controls == null || menu.controls.Count >= VRCExpressionsMenu.MAX_CONTROLS)
            {
                return;
            }

            menu.controls.Add(new VRCExpressionsMenu.Control
            {
                name = displayName,
                type = VRCExpressionsMenu.Control.ControlType.Toggle,
                parameter = new VRCExpressionsMenu.Control.Parameter { name = paramName },
                value = 1f
            });
        }

        private static VRCAvatarDescriptor ResolveAvatarDescriptor(string avatarPath)
        {
            var descriptors = Resources.FindObjectsOfTypeAll<VRCAvatarDescriptor>()
                .Where(item => item != null && item.gameObject.scene.IsValid() && item.gameObject.scene.isLoaded && !EditorUtility.IsPersistent(item))
                .OrderBy(item => item.name)
                .ToList();
            if (descriptors.Count == 0)
            {
                throw new InvalidOperationException("No scene VRChat avatar descriptor was found.");
            }

            var normalizedAvatarPath = NormalizePath(avatarPath);
            var matches = string.IsNullOrEmpty(normalizedAvatarPath)
                ? descriptors
                : descriptors.Where(item => NormalizePath(GetTransformPath(item.transform)) == normalizedAvatarPath).ToList();
            if (matches.Count == 0)
                matches = descriptors.Where(item => item.name.Equals(avatarPath, StringComparison.OrdinalIgnoreCase)).ToList();
            if (matches.Count != 1)
                throw new InvalidOperationException($"Avatar descriptor is missing or ambiguous: {avatarPath}");
            return matches[0];
        }

        private static string FirstNonEmpty(JObject item, params string[] keys)
        {
            foreach (var key in keys)
            {
                var value = (item[key]?.ToString() ?? string.Empty).Trim();
                if (!string.IsNullOrWhiteSpace(value))
                {
                    return value;
                }
            }

            return string.Empty;
        }

        private static string SanitizeName(string value)
        {
            return new string((value ?? string.Empty).Where(char.IsLetterOrDigit).ToArray());
        }

        private static string GetTransformPath(Transform transform)
        {
            var segments = new Stack<string>();
            var current = transform;
            while (current != null)
            {
                segments.Push(current.name);
                current = current.parent;
            }

            return string.Join("/", segments);
        }

        private static string NormalizePath(string value)
        {
            return (value ?? string.Empty).Replace("\\", "/").Trim().Trim('/');
        }
    }
}
