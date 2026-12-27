using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using VRCForge.Core.MCP;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.Animations;
using UnityEngine;
using VRC.SDK3.Avatars.Components;
using VRC.SDK3.Avatars.ScriptableObjects;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_avatar_parameters",
        ReadMode = VRCForgeReadMode.ReportOnly,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = AvatarCommandDescriptions.ScanAvatarParameters
    )]
    public static class AvatarParameterScanner
    {
        public class Parameters
        {
            [VRCForgeInput("Optional avatar root hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Optional JSON output path; leave empty for read-only payload.", IsRequired = false)] public string outputPath { get; set; } = "";
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var avatarPath = (@params?["avatarPath"]?.ToString() ?? string.Empty).Trim();
                var descriptor = ResolveAvatarDescriptor(avatarPath);
                var parameters = ReadParameters(descriptor);
                var referenceFacts = BuildReferenceFacts(descriptor, parameters);
                var boolCount = parameters.Count(item => string.Equals(item.valueType, "Bool", StringComparison.OrdinalIgnoreCase));
                var intCount = parameters.Count(item => string.Equals(item.valueType, "Int", StringComparison.OrdinalIgnoreCase));
                var floatCount = parameters.Count(item => string.Equals(item.valueType, "Float", StringComparison.OrdinalIgnoreCase));
                var asset = descriptor.expressionParameters;
                int? totalCost = asset != null && asset.parameters != null ? asset.CalcTotalCost() : (int?)null;
                var mergedParameterUsage = NdmfParameterUsageBridge.Inspect(descriptor.gameObject);
                var outputPath = (@params?["outputPath"]?.ToString() ?? string.Empty).Trim();
                var payload = new
                {
                    avatarPath = GetTransformPath(descriptor.transform),
                    avatarName = descriptor.name,
                    inspectionStage = "ndmf_parameter_introspection",
                    sourceDescriptorUsage = new
                    {
                        boolCount,
                        intCount,
                        floatCount,
                        totalParameters = parameters.Count,
                        totalBitUsage = totalCost,
                        remainingBits = VRCExpressionParameters.MAX_PARAMETER_COST - totalCost,
                        parameterNames = parameters
                    },
                    referenceValueDomains = referenceFacts,
                    mergedParameterUsage,
                    note = mergedParameterUsage.available
                        ? "Menu and Animator references are observed declarations. Merged usage reflects NDMF introspection before build."
                        : "Merged usage is unavailable. Source declarations do not establish the final merged total."
                };
                var jsonPath = WriteJsonIfRequested(outputPath, payload);
                var response = JObject.FromObject(payload);
                if (!string.IsNullOrWhiteSpace(jsonPath))
                {
                    response["jsonPath"] = jsonPath;
                }

                return VRCForgeToolResult.Completed(
                    mergedParameterUsage.available
                        ? $"Scanned {parameters.Count} source parameter(s) and {mergedParameterUsage.totalParameters} merged parameter declaration(s)."
                        : $"Scanned {parameters.Count} source parameter(s); merged usage is unavailable.",
                    response);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Avatar parameter scan failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static List<ParameterItem> ReadParameters(VRCAvatarDescriptor descriptor)
        {
            var result = new List<ParameterItem>();
            var parametersAsset = descriptor.expressionParameters;
            if (parametersAsset == null || parametersAsset.parameters == null)
            {
                return result;
            }

            foreach (var parameter in parametersAsset.parameters)
            {
                var name = parameter?.name ?? string.Empty;
                if (string.IsNullOrWhiteSpace(name))
                {
                    continue;
                }

                result.Add(new ParameterItem
                {
                    name = name,
                    valueType = parameter.valueType.ToString(),
                    saved = parameter.saved,
                    networkSynced = parameter.networkSynced,
                    defaultValue = parameter.defaultValue
                });
            }

            return result;
        }

        private static List<ReferenceFact> BuildReferenceFacts(
            VRCAvatarDescriptor descriptor,
            List<ParameterItem> parameters)
        {
            var menuReferences = ReadMenuReferences(descriptor.expressionsMenu).ToLookup(item => item.parameterName, StringComparer.Ordinal);
            var animatorConditions = ReadAnimatorConditions(descriptor).ToLookup(item => item.parameter, StringComparer.Ordinal);
            return parameters.Select(parameter =>
            {
                var parameterMenuReferences = menuReferences[parameter.name].ToList();
                var parameterAnimatorConditions = animatorConditions[parameter.name].ToList();
                return new ReferenceFact
                {
                    name = parameter.name,
                    valueType = parameter.valueType,
                    defaultValue = parameter.defaultValue,
                    menuValues = parameterMenuReferences
                        .Where(reference => string.Equals(reference.referenceKind, "parameter", StringComparison.Ordinal))
                        .Where(reference => reference.value.HasValue)
                        .Select(reference => reference.value.Value)
                        .Distinct()
                        .OrderBy(value => value)
                        .ToArray(),
                    animatorValues = parameterAnimatorConditions
                        .Where(condition => string.Equals(condition.mode, "Equals", StringComparison.OrdinalIgnoreCase))
                        .Select(condition => condition.threshold)
                        .Distinct()
                        .OrderBy(value => value)
                        .ToArray(),
                    animatorConditionModes = parameterAnimatorConditions
                        .Select(condition => condition.mode)
                        .Where(mode => !string.IsNullOrWhiteSpace(mode))
                        .Distinct(StringComparer.Ordinal)
                        .OrderBy(mode => mode, StringComparer.Ordinal)
                        .ToArray(),
                    menuReferences = parameterMenuReferences,
                    animatorConditions = parameterAnimatorConditions
                };
            }).ToList();
        }

        private static List<MenuReferenceFact> ReadMenuReferences(VRCExpressionsMenu root)
        {
            var result = new List<MenuReferenceFact>();
            var active = new HashSet<VRCExpressionsMenu>();
            WalkMenuReferences(root, "menu", active, result);
            return result;
        }

        private static void WalkMenuReferences(
            VRCExpressionsMenu menu,
            string menuPath,
            ISet<VRCExpressionsMenu> active,
            ICollection<MenuReferenceFact> result)
        {
            if (menu == null || !active.Add(menu))
            {
                return;
            }

            var controls = menu.controls ?? new List<VRCExpressionsMenu.Control>();
            for (var index = 0; index < controls.Count; index++)
            {
                var control = controls[index];
                if (control == null)
                {
                    continue;
                }

                var controlPath = menuPath + "/" + index.ToString(CultureInfo.InvariantCulture);
                if (control.parameter != null && !string.IsNullOrWhiteSpace(control.parameter.name))
                {
                    result.Add(new MenuReferenceFact
                    {
                        parameterName = control.parameter.name,
                        referenceKind = "parameter",
                        controlType = control.type.ToString(),
                        menuPath = controlPath,
                        value = control.value
                    });
                }

                foreach (var subParameter in control.subParameters ?? Array.Empty<VRCExpressionsMenu.Control.Parameter>())
                {
                    if (subParameter == null || string.IsNullOrWhiteSpace(subParameter.name))
                    {
                        continue;
                    }

                    result.Add(new MenuReferenceFact
                    {
                        parameterName = subParameter.name,
                        referenceKind = "subParameter",
                        controlType = control.type.ToString(),
                        menuPath = controlPath,
                        value = null
                    });
                }

                if (control.type == VRCExpressionsMenu.Control.ControlType.SubMenu)
                    WalkMenuReferences(control.subMenu, controlPath, active, result);
            }

            active.Remove(menu);
        }

        private static List<AnimatorConditionFact> ReadAnimatorConditions(VRCAvatarDescriptor descriptor)
        {
            var result = new List<AnimatorConditionFact>();
            ReadControllerLayers(descriptor.baseAnimationLayers, "base", result);
            ReadControllerLayers(descriptor.specialAnimationLayers, "special", result);
            return result;
        }

        private static void ReadControllerLayers(
            VRCAvatarDescriptor.CustomAnimLayer[] customLayers, string group, List<AnimatorConditionFact> result)
        {
            foreach (var customLayer in customLayers ?? Array.Empty<VRCAvatarDescriptor.CustomAnimLayer>())
            {
                var runtime = customLayer.animatorController;
                if (runtime is AnimatorOverrideController overrides) runtime = overrides.runtimeAnimatorController;
                if (!(runtime is AnimatorController controller)) continue;
                foreach (var layer in controller.layers)
                {
                    var visited = new HashSet<AnimatorStateMachine>();
                    void Read(IEnumerable<AnimatorTransitionBase> transitions, string kind, string path)
                    {
                        foreach (var transition in transitions)
                        {
                            if (!transition) continue;
                            foreach (var condition in transition.conditions)
                            {
                                if (string.IsNullOrWhiteSpace(condition.parameter)) continue;
                                result.Add(new AnimatorConditionFact
                                {
                                    group = group, controllerName = controller.name, layerName = layer.name,
                                    sourceKind = kind, sourcePath = path, parameter = condition.parameter,
                                    mode = condition.mode.ToString(), threshold = condition.threshold
                                });
                            }
                        }
                    }

                    void Visit(AnimatorStateMachine machine, string path)
                    {
                        if (!machine || !visited.Add(machine)) return;
                        Read(machine.anyStateTransitions, "any_state", path);
                        Read(machine.entryTransitions, "entry", path);
                        foreach (var child in machine.states)
                            if (child.state) Read(child.state.transitions, "state", path + "/" + child.state.name);
                        foreach (var child in machine.stateMachines)
                        {
                            if (!child.stateMachine) continue;
                            var childPath = path + "/" + child.stateMachine.name;
                            Read(machine.GetStateMachineTransitions(child.stateMachine), "state_machine", childPath);
                            Visit(child.stateMachine, childPath);
                        }
                    }
                    Visit(layer.stateMachine, layer.name);
                }
            }
        }

        private static VRCAvatarDescriptor ResolveAvatarDescriptor(string avatarPath)
        {
            var descriptors = Resources.FindObjectsOfTypeAll<VRCAvatarDescriptor>()
                .Where(IsSceneComponent)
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

        private static bool IsSceneComponent(Component component)
        {
            return component != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component);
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

        private static string WriteJsonIfRequested(string outputPath, object payload)
        {
            if (string.IsNullOrWhiteSpace(outputPath))
            {
                return "";
            }

            var absolutePath = ResolveToAbsolutePath(outputPath);
            var directory = Path.GetDirectoryName(absolutePath);
            if (!string.IsNullOrEmpty(directory))
            {
                Directory.CreateDirectory(directory);
            }

            File.WriteAllText(
                absolutePath,
                JsonConvert.SerializeObject(payload, Formatting.Indented),
                Encoding.UTF8);
            AssetDatabase.Refresh();
            return absolutePath.Replace("\\", "/");
        }

        private static string ResolveToAbsolutePath(string requestedPath)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "Avatar parameter scan");
        }

        private class ParameterItem
        {
            public string name;
            public string valueType;
            public bool saved;
            public bool networkSynced;
            public float defaultValue;
        }

        private class ReferenceFact
        {
            public string name;
            public string valueType;
            public float defaultValue;
            public float[] menuValues;
            public float[] animatorValues;
            public string[] animatorConditionModes;
            public List<MenuReferenceFact> menuReferences;
            public List<AnimatorConditionFact> animatorConditions;
        }

        private class MenuReferenceFact
        {
            public string parameterName;
            public string referenceKind;
            public string controlType;
            public string menuPath;
            public float? value;
        }

        private class AnimatorConditionFact
        {
            public string group;
            public string controllerName;
            public string layerName;
            public string sourceKind;
            public string sourcePath;
            public string parameter;
            public string mode;
            public float threshold;
        }
    }
}
