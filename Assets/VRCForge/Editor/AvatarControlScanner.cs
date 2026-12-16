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
using UnityEditor.SceneManagement;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_avatar_controls",
        ReadMode = VRCForgeReadMode.ReportOnly,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Scan a VRChat avatar expression menu, expression parameters, and scene clothing-like objects via a predefined VRCForge tool."
    )]
    public static class AvatarControlScanner
    {
        public class Parameters
        {
            [VRCForgeInput("Optional avatar root hierarchy path.", IsRequired = false)] public string avatarPath { get; set; } = "";
            [VRCForgeInput("Optional JSON output path; leave empty for read-only payload.", IsRequired = false)] public string outputPath { get; set; } = "";
        }

        private static readonly string[] WardrobeKeywords =
        {
            "cloth", "clothes", "clothing", "outfit", "wear", "wardrobe", "dress", "shirt", "skirt",
            "pants", "jacket", "coat", "hood", "hat", "shoe", "socks", "accessory", "acc", "top", "bottom",
            "costume", "toggle", "衣装", "服", "洋服", "着替", "靴", "帽子", "上着", "スカート", "パンツ",
            "コート", "ジャケット", "アクセ", "饰品", "衣服", "衣柜", "换装", "外套", "裙", "鞋", "帽"
        };

        public static object HandleCommand(JObject @params)
        {
            try
            {
                var avatarPath = (@params?["avatarPath"]?.ToString() ?? string.Empty).Trim();
                var descriptor = ResolveAvatarDescriptor(avatarPath);
                var resolvedAvatarPath = GetTransformPath(descriptor.transform);
                var descriptorConfiguration = new
                {
                    descriptorPresent = true,
                    expressionsMenuAssigned = GetMemberValue(descriptor, "expressionsMenu") != null,
                    expressionParametersAssigned = GetMemberValue(descriptor, "expressionParameters") != null
                };
                var parameterMap = ReadExpressionParameters(descriptor);
                var menuTraversalWarnings = new List<string>();
                var menuItems = ReadExpressionMenuItems(descriptor, parameterMap, menuTraversalWarnings);
                var parameterItems = ReadParameterOnlyItems(parameterMap, menuItems);
                var sceneItems = ReadSceneObjectCandidates(descriptor.transform);

                var items = menuItems
                    .Concat(parameterItems)
                    .Concat(sceneItems)
                    .GroupBy(item => $"{item.source}:{item.parameterName}:{item.objectPath}:{item.menuPath}")
                    .Select(group => group.First())
                    .OrderBy(item => SourceRank(item.source))
                    .ThenBy(item => item.displayName, StringComparer.OrdinalIgnoreCase)
                    .ToList();
                var outputPath = (@params?["outputPath"]?.ToString() ?? string.Empty).Trim();
                var payload = new
                {
                    avatarPath = resolvedAvatarPath,
                    avatarName = descriptor.name,
                    descriptorConfiguration,
                    expressionParameterNames = parameterMap.Keys.OrderBy(value => value, StringComparer.Ordinal).ToArray(),
                    menuTraversalComplete = menuTraversalWarnings.Count == 0,
                    menuTraversalWarnings,
                    itemCount = items.Count,
                    items
                };
                var jsonPath = WriteJsonIfRequested(outputPath, payload);
                var response = JObject.FromObject(payload);
                if (!string.IsNullOrWhiteSpace(jsonPath))
                {
                    response["jsonPath"] = jsonPath;
                }

                return VRCForgeToolResult.Completed(
                    $"Scanned {items.Count} avatar control item(s).",
                    response);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Avatar control scan failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static Component ResolveAvatarDescriptor(string avatarPath)
        {
            return AvatarAuthoringCrudCore.ResolveAvatarDescriptor(avatarPath);
        }

        private static Dictionary<string, ParameterInfo> ReadExpressionParameters(Component descriptor)
        {
            var result = new Dictionary<string, ParameterInfo>(StringComparer.Ordinal);
            var asset = GetMemberValue(descriptor, "expressionParameters");
            var parameters = GetMemberValue(asset, "parameters") as IEnumerable;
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

                result[name] = new ParameterInfo
                {
                    name = name,
                    valueType = Convert.ToString(GetMemberValue(parameter, "valueType"), CultureInfo.InvariantCulture) ?? "",
                    defaultValue = ToFloat(GetMemberValue(parameter, "defaultValue")),
                    saved = ToBool(GetMemberValue(parameter, "saved")),
                    networkSynced = ToBool(GetMemberValue(parameter, "networkSynced"))
                };
            }

            return result;
        }

        internal static object ReadAuthorMenu(Component source, string avatarPath)
        {
            var warnings = new List<string>();
            var items = ReadExpressionMenuItems(source, ReadExpressionParameters(source), warnings);
            return new
            {
                avatarPath,
                prefabPath = AssetDatabase.GetAssetPath(source),
                menuPath = AssetDatabase.GetAssetPath(GetMemberValue(source, "expressionsMenu") as UnityEngine.Object),
                menuTraversalComplete = warnings.Count == 0,
                items
            };
        }

        private static List<ControlItem> ReadExpressionMenuItems(Component descriptor, Dictionary<string, ParameterInfo> parameterMap, List<string> warnings)
        {
            var allControls = new List<ControlItem>();
            var rootMenu = GetMemberValue(descriptor, "expressionsMenu");
            TraverseMenu(rootMenu, "", parameterMap, allControls, new HashSet<int>(), 0, warnings);
            return allControls;
        }

        private static void TraverseMenu(
            object menu,
            string parentPath,
            Dictionary<string, ParameterInfo> parameterMap,
            List<ControlItem> items,
            HashSet<int> visited,
            int depth,
            List<string> warnings = null)
        {
            if (menu == null)
            {
                return;
            }
            if (depth > 8)
            {
                warnings?.Add($"Menu depth limit reached at '{parentPath}'; descendants were not scanned.");
                return;
            }

            var unityObject = menu as UnityEngine.Object;
            if (unityObject != null && !visited.Add(unityObject.GetInstanceID()))
            {
                warnings?.Add($"Menu cycle skipped at '{parentPath}'; this menu already occurs on the current path.");
                return;
            }

            var controls = GetMemberValue(menu, "controls") as IEnumerable;
            if (controls == null)
            {
                if (unityObject != null) visited.Remove(unityObject.GetInstanceID());
                return;
            }

            foreach (var control in controls)
            {
                var name = Convert.ToString(GetMemberValue(control, "name"), CultureInfo.InvariantCulture) ?? "";
                var type = Convert.ToString(GetMemberValue(control, "type"), CultureInfo.InvariantCulture) ?? "";
                var parameterName = ReadControlParameterName(control);
                var controlValue = ToFloat(GetMemberValue(control, "value"));
                var subParameters = ReadControlSubParameterNames(control);
                var menuPath = string.IsNullOrWhiteSpace(parentPath) ? name : $"{parentPath}/{name}";
                var parameter = !string.IsNullOrWhiteSpace(parameterName) && parameterMap.TryGetValue(parameterName, out var info)
                    ? info
                    : null;

                if (!string.IsNullOrWhiteSpace(name) || !string.IsNullOrWhiteSpace(parameterName))
                {
                    items.Add(new ControlItem
                    {
                        name = string.IsNullOrWhiteSpace(name) ? parameterName : name,
                        displayName = string.IsNullOrWhiteSpace(name) ? parameterName : name,
                        source = "menu_control",
                        menuPath = menuPath,
                        objectPath = "",
                        active = parameter != null && parameter.defaultValue == controlValue,
                        canToggleSceneObject = false,
                        parameterName = parameterName,
                        subParameters = subParameters,
                        controlType = type,
                        value = controlValue,
                        valueType = parameter?.valueType ?? "",
                        defaultValue = parameter?.defaultValue ?? 0f,
                        saved = parameter?.saved ?? false,
                        networkSynced = parameter?.networkSynced ?? false
                    });
                }

                var subMenu = GetMemberValue(control, "subMenu");
                if (subMenu != null)
                {
                    TraverseMenu(subMenu, menuPath, parameterMap, items, visited, depth + 1, warnings);
                }
            }
            if (unityObject != null) visited.Remove(unityObject.GetInstanceID());
        }

        private static List<ControlItem> ReadParameterOnlyItems(
            Dictionary<string, ParameterInfo> parameterMap,
            List<ControlItem> menuItems)
        {
            var menuParameterNames = new HashSet<string>(
                menuItems.Select(item => item.parameterName).Where(value => !string.IsNullOrWhiteSpace(value)),
                StringComparer.Ordinal);

            return parameterMap.Values
                .Where(parameter => !menuParameterNames.Contains(parameter.name))
                .Where(parameter => IsWardrobeCandidate(parameter.name, parameter.name, ""))
                .Select(parameter => new ControlItem
                {
                    name = parameter.name,
                    displayName = parameter.name,
                    source = "parameter",
                    menuPath = "",
                    objectPath = "",
                    active = parameter.defaultValue >= 0.5f,
                    canToggleSceneObject = false,
                    parameterName = parameter.name,
                    controlType = "",
                    valueType = parameter.valueType,
                    defaultValue = parameter.defaultValue,
                    saved = parameter.saved,
                    networkSynced = parameter.networkSynced
                })
                .ToList();
        }

        private static List<ControlItem> ReadSceneObjectCandidates(Transform avatarRoot)
        {
            return avatarRoot
                .GetComponentsInChildren<Transform>(true)
                .Where(item => item != null && item != avatarRoot)
                .Where(item => item.GetComponent<Renderer>() != null || item.GetComponentInChildren<Renderer>(true) != null)
                .Where(item => IsWardrobeCandidate(item.name, "", GetTransformPath(item)))
                .Select(item => new ControlItem
                {
                    name = item.name,
                    displayName = item.name,
                    source = "scene_object",
                    menuPath = "",
                    objectPath = GetTransformPath(item),
                    active = item.gameObject.activeSelf,
                    canToggleSceneObject = true,
                    parameterName = "",
                    controlType = "SceneObject",
                    valueType = "",
                    defaultValue = item.gameObject.activeSelf ? 1f : 0f,
                    saved = false,
                    networkSynced = false
                })
                .ToList();
        }

        private static string ReadControlParameterName(object control)
        {
            var parameter = GetMemberValue(control, "parameter");
            if (parameter == null)
            {
                return "";
            }

            return Convert.ToString(GetMemberValue(parameter, "name"), CultureInfo.InvariantCulture) ?? "";
        }

        private static string[] ReadControlSubParameterNames(object control)
        {
            var subParameters = GetMemberValue(control, "subParameters") as IEnumerable;
            if (subParameters == null)
            {
                return Array.Empty<string>();
            }

            return subParameters
                .Cast<object>()
                .Select(item => Convert.ToString(GetMemberValue(item, "name"), CultureInfo.InvariantCulture) ?? "")
                .Where(name => !string.IsNullOrWhiteSpace(name))
                .Distinct(StringComparer.Ordinal)
                .ToArray();
        }

        private static bool IsWardrobeCandidate(params string[] values)
        {
            foreach (var value in values)
            {
                if (string.IsNullOrWhiteSpace(value))
                {
                    continue;
                }

                foreach (var keyword in WardrobeKeywords)
                {
                    if (value.IndexOf(keyword, StringComparison.OrdinalIgnoreCase) >= 0)
                    {
                        return true;
                    }
                }
            }

            return false;
        }

        private static int SourceRank(string source)
        {
            if (source == "menu_control")
            {
                return 0;
            }
            if (source == "parameter")
            {
                return 1;
            }
            return 2;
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
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "Avatar control scan");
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

        private class ParameterInfo
        {
            public string name;
            public string valueType;
            public float defaultValue;
            public bool saved;
            public bool networkSynced;
        }

        private class ControlItem
        {
            public string name;
            public string displayName;
            public string source;
            public string menuPath;
            public string objectPath;
            public bool active;
            public bool canToggleSceneObject;
            public string parameterName;
            public string[] subParameters = Array.Empty<string>();
            public string controlType;
            public float value;
            public string valueType;
            public float defaultValue;
            public bool saved;
            public bool networkSynced;
        }
    }

    [VRCForgeCommand(
        toolId: "vrc_toggle_scene_object",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Toggle one or a batch of scene GameObjects active state in memory within a single Undo group (edit-mode preview)."
    )]
    public static class SceneObjectToggler
    {
        public class Parameters
        {
            [VRCForgeInput("Exact loaded scene hierarchy path.", IsRequired = false)] public string objectPath { get; set; } = "";
            [VRCForgeInput("Requested active-self state.", IsRequired = false)] public bool? active { get; set; }
            [VRCForgeInput("Optional batch list of {objectPath/gameObjectPath, active} entries toggled in a single Undo group (1-64 items).", IsRequired = false)] public JArray items { get; set; }
            [VRCForgeInput("Mark this toggle as an edit-mode preview intended to be restored before saving (defaults to true in batch mode).", IsRequired = false)] public bool? editModePreview { get; set; }
            [VRCForgeInput("Save and verify only the target scene after the change.", IsRequired = false)] public bool? saveAssets { get; set; } = true;
        }

        public static object HandleCommand(JObject @params)
        {
            try
            {
                if (@params?["items"] != null)
                {
                    if (@params["objectPath"] != null || @params["active"] != null)
                    {
                        return VRCForgeToolResult.Failed("Batch 'items' cannot be combined with top-level objectPath or active.");
                    }
                    if (!(@params["items"] is JArray rawItems) || rawItems.Count == 0 || rawItems.Count > 64)
                    {
                        return VRCForgeToolResult.Failed("Batch 'items' must be a non-empty array with at most 64 entries.");
                    }
                    if (@params["editModePreview"] != null && @params["editModePreview"].Type != JTokenType.Boolean)
                    {
                        return VRCForgeToolResult.Failed("editModePreview must be a boolean.");
                    }
                    var editModePreview = @params["editModePreview"]?.Value<bool>() ?? true;
                    var batchItems = new JArray();
                    for (var index = 0; index < rawItems.Count; index++)
                    {
                        if (!(rawItems[index] is JObject itemObj))
                        {
                            return VRCForgeToolResult.Failed($"Batch item at index {index} must be an object.");
                        }
                        var itemPath = (itemObj["objectPath"] ?? itemObj["gameObjectPath"])?.ToString() ?? string.Empty;
                        if (string.IsNullOrWhiteSpace(itemPath))
                        {
                            return VRCForgeToolResult.Failed($"Missing required objectPath in batch item at index {index}.");
                        }
                        if (itemObj["active"]?.Type != JTokenType.Boolean)
                        {
                            return VRCForgeToolResult.Failed($"Batch item at index {index} active must be an explicit boolean.");
                        }
                        var forwardItem = new JObject
                        {
                            ["gameObjectPath"] = NormalizePath(itemPath),
                            ["active"] = itemObj["active"].Value<bool>()
                        };
                        if (itemObj["scenePath"] != null) forwardItem["scenePath"] = itemObj["scenePath"];
                        if (itemObj["globalObjectId"] != null) forwardItem["globalObjectId"] = itemObj["globalObjectId"];
                        batchItems.Add(forwardItem);
                    }
                    var batchOutcome = (VRCForgeToolResult)SetGameObjectActiveTool.HandleCommand(
                        new JObject { ["items"] = batchItems, ["editModePreview"] = editModePreview });
                    if (!batchOutcome.IsSuccessful) return batchOutcome;
                    var batchInMemory = JObject.FromObject(batchOutcome.Payload);
                    if (batchInMemory["inMemoryReadback"]?.Value<bool>() != true
                        || batchInMemory["readbackVerified"]?.Value<bool>() != true)
                        return VRCForgeToolResult.Failed("Batch active-state update did not provide verified in-memory readback.", batchInMemory);
                    batchInMemory["schema"] = "vrcforge.scene_object_active.v1";
                    batchInMemory["batch"] = true;
                    batchInMemory["editModePreview"] = editModePreview;
                    batchInMemory["saved"] = false;
                    batchInMemory["sceneSaved"] = false;
                    batchInMemory["inMemoryReadback"] = true;
                    batchInMemory["readbackVerified"] = true;
                    batchInMemory["persistedReadback"] = false;
                    batchInMemory["persistenceState"] = "in_memory";
                    batchInMemory["pending"] = false;
                    batchInMemory["verified"] = true;
                    batchInMemory["sceneSaveNotice"] = SceneObjectCopyCore.SceneNotSavedNotice;
                    batchInMemory["note"] = SceneObjectCopyCore.SceneNotSavedNotice;
                    batchInMemory["readback"] = new JObject
                    {
                        ["persisted"] = false,
                        ["inMemory"] = true,
                        ["verified"] = true,
                        ["batch"] = true,
                        ["data"] = new JObject
                        {
                            ["items"] = batchInMemory["items"],
                            ["scenePath"] = batchInMemory["scenePath"],
                            ["sceneGuid"] = batchInMemory["sceneGuid"],
                            ["sceneHandle"] = batchInMemory["sceneHandle"]
                        }
                    };
                    return VRCForgeToolResult.Completed(
                        $"Toggled {batchItems.Count} scene objects in memory (edit-mode preview; {SceneObjectCopyCore.SceneNotSavedNotice}).",
                        batchInMemory);
                }

                var objectPath = @params?["objectPath"]?.ToString() ?? string.Empty;
                var active = @params?["active"]?.Value<bool?>() ?? false;
                var saveAssets = @params?["saveAssets"]?.Value<bool?>() ?? true;
                if (string.IsNullOrWhiteSpace(objectPath))
                {
                    return VRCForgeToolResult.Failed("Missing required parameter: objectPath");
                }
                if (@params?["active"]?.Type != JTokenType.Boolean)
                {
                    return VRCForgeToolResult.Failed("active must be an explicit boolean.");
                }

                var normalized = NormalizePath(objectPath);
                var outcome = (VRCForgeToolResult)SetGameObjectActiveTool.HandleCommand(
                    new JObject { ["gameObjectPath"] = normalized, ["active"] = active });
                if (!outcome.IsSuccessful) return outcome;
                var inMemory = JObject.FromObject(outcome.Payload);
                if (inMemory["inMemoryReadback"]?.Value<bool>() != true
                    || inMemory["readbackVerified"]?.Value<bool>() != true)
                    return VRCForgeToolResult.Failed("Active-state update did not provide verified in-memory readback.", inMemory);
                inMemory["schema"] = "vrcforge.scene_object_active.v1";
                inMemory["objectPath"] = inMemory["gameObjectPath"];
                inMemory["active"] = inMemory["newActive"];
                inMemory["before"] = inMemory["oldActive"];
                inMemory["after"] = inMemory["newActive"];
                inMemory["saved"] = false;
                inMemory["sceneSaved"] = false;
                inMemory["inMemoryReadback"] = true;
                inMemory["readbackVerified"] = true;
                inMemory["persistedReadback"] = false;
                inMemory["persistenceState"] = "in_memory";
                inMemory["pending"] = false;
                inMemory["verified"] = true;
                inMemory["sceneSaveNotice"] = SceneObjectCopyCore.SceneNotSavedNotice;
                inMemory["note"] = SceneObjectCopyCore.SceneNotSavedNotice;
                inMemory["readback"] = new JObject
                {
                    ["persisted"] = false,
                    ["inMemory"] = true,
                    ["verified"] = true,
                    ["data"] = new JObject
                    {
                        ["objectPath"] = inMemory["objectPath"],
                        ["active"] = inMemory["active"],
                        ["scenePath"] = inMemory["scenePath"],
                        ["sceneGuid"] = inMemory["sceneGuid"],
                        ["sceneHandle"] = inMemory["sceneHandle"]
                    }
                };
                return VRCForgeToolResult.Completed(
                    $"Set {objectPath} active={active} in memory（{SceneObjectCopyCore.SceneNotSavedNotice}）.",
                    inMemory);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Scene object toggle failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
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
            return (value ?? string.Empty).Replace("\\", "/").Trim('/');
        }
    }
}
