using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using VRCForge.Core.MCP;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_avatar_parameters",
        ReadMode = VRCForgeReadMode.ReportOnly,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Read VRChat avatar expression parameters and build simple optimization suggestions via a predefined VRCForge tool."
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
                var suggestions = BuildSuggestions(parameters);
                var boolCount = parameters.Count(item => string.Equals(item.valueType, "Bool", StringComparison.OrdinalIgnoreCase));
                var intCount = parameters.Count(item => string.Equals(item.valueType, "Int", StringComparison.OrdinalIgnoreCase));
                var floatCount = parameters.Count(item => string.Equals(item.valueType, "Float", StringComparison.OrdinalIgnoreCase));
                var totalCost = parameters.Where(item => item.networkSynced).Sum(item =>
                    string.Equals(item.valueType, "Bool", StringComparison.OrdinalIgnoreCase) ? 1 : 8);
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
                        parameterNames = parameters
                    },
                    mergedParameterUsage,
                    suggestionCount = suggestions.Count,
                    suggestions,
                    note = mergedParameterUsage.available
                        ? "Merged usage uses the same NDMF ParameterInfo.ForUI calculation as MA Information. Final build verification remains a separate check."
                        : "Merged parameter usage is unavailable; source Descriptor values must not be presented as the final merged total."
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

        private static List<ParameterItem> ReadParameters(Component descriptor)
        {
            var asset = GetMemberValue(descriptor, "expressionParameters");
            var parameters = GetMemberValue(asset, "parameters") as IEnumerable;
            var result = new List<ParameterItem>();
            if (parameters == null)
            {
                return result;
            }

            foreach (var parameter in parameters)
            {
                var name = Convert.ToString(GetMemberValue(parameter, "name"), CultureInfo.InvariantCulture) ?? string.Empty;
                if (string.IsNullOrWhiteSpace(name))
                {
                    continue;
                }

                result.Add(new ParameterItem
                {
                    name = name,
                    valueType = Convert.ToString(GetMemberValue(parameter, "valueType"), CultureInfo.InvariantCulture) ?? "",
                    saved = ToBool(GetMemberValue(parameter, "saved")),
                    networkSynced = ToBool(GetMemberValue(parameter, "networkSynced")),
                    defaultValue = ToFloat(GetMemberValue(parameter, "defaultValue"))
                });
            }

            return result;
        }

        private static List<SuggestionItem> BuildSuggestions(List<ParameterItem> parameters)
        {
            return parameters
                .Where(parameter => string.Equals(parameter.valueType, "Int", StringComparison.OrdinalIgnoreCase))
                .Where(parameter =>
                    Math.Abs(parameter.defaultValue) <= 1.0f
                    || ContainsAny(parameter.name, "toggle", "enable", "show", "hide", "onoff", "switch")
                    || parameter.name.StartsWith("is", StringComparison.OrdinalIgnoreCase))
                .Select(parameter => new SuggestionItem
                {
                    name = parameter.name,
                    currentType = parameter.valueType,
                    suggestedType = "Bool",
                    reason = "Heuristic match: this Int parameter looks binary and may be reducible to Bool."
                })
                .ToList();
        }

        private static bool ContainsAny(string value, params string[] keywords)
        {
            return keywords.Any(keyword => value.IndexOf(keyword, StringComparison.OrdinalIgnoreCase) >= 0);
        }

        private static Component ResolveAvatarDescriptor(string avatarPath)
        {
            var descriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor")
                ?? throw new InvalidOperationException("VRC SDK avatar descriptor type was not found.");
            var descriptors = Resources.FindObjectsOfTypeAll(descriptorType)
                .OfType<Component>()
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

        private static object GetMemberValue(object source, string name)
        {
            if (source == null)
            {
                return null;
            }

            var flags = System.Reflection.BindingFlags.Instance
                | System.Reflection.BindingFlags.Public
                | System.Reflection.BindingFlags.NonPublic;
            var type = source.GetType();
            var field = type.GetField(name, flags);
            if (field != null)
            {
                return field.GetValue(source);
            }

            var property = type.GetProperty(name, flags);
            return property != null ? property.GetValue(source) : null;
        }

        private static Type FindType(string fullName)
        {
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                try
                {
                    var type = assembly.GetType(fullName, false);
                    if (type != null)
                    {
                        return type;
                    }
                }
                catch
                {
                    // Ignore transient reflection failures from editor reloads.
                }
            }

            return null;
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

        private static float ToFloat(object value)
        {
            if (value == null)
            {
                return 0f;
            }

            try
            {
                return Convert.ToSingle(value, CultureInfo.InvariantCulture);
            }
            catch
            {
                return 0f;
            }
        }

        private static bool ToBool(object value)
        {
            if (value is bool boolValue)
            {
                return boolValue;
            }

            return string.Equals(Convert.ToString(value, CultureInfo.InvariantCulture), "true", StringComparison.OrdinalIgnoreCase);
        }

        private class ParameterItem
        {
            public string name;
            public string valueType;
            public bool saved;
            public bool networkSynced;
            public float defaultValue;
        }

        private class SuggestionItem
        {
            public string name;
            public string currentType;
            public string suggestedType;
            public string reason;
        }
    }
}
