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
