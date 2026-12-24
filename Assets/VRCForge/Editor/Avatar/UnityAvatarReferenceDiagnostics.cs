using System;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    public static class UnityAvatarReferenceDiagnostics
    {
        public const string ToolName = "vrc_scan_avatar_reference_diagnostics";

        // Preserve the old C# entry point for in-package callers while keeping the shared scan in Core.
        public static object HandleCommand(JObject @params)
        {
            return SceneReferenceDiagnostics.HandleCommand(@params);
        }

        public static object ReadMenuParameterEvidence(GameObject avatar)
        {
            var scanResult = AvatarControlScanner.HandleCommand(new JObject
            {
                ["avatarPath"] = ComponentCrudCore.GetHierarchyPath(avatar.transform),
                ["outputPath"] = ""
            }) as VRCForgeToolResult;
            if (scanResult == null || !scanResult.IsSuccessful || scanResult.Payload == null)
            {
                return new
                {
                    status = "unavailable",
                    reason = scanResult == null ? "control_scan_result_unavailable" : scanResult.Message,
                    controls = new object[0],
                    unmatchedCount = (int?)null
                };
            }

            var payload = JObject.FromObject(scanResult.Payload);
            var declaredParameters = new HashSet<string>(StringComparer.Ordinal);
            foreach (var item in payload["expressionParameterNames"] as JArray ?? new JArray())
            {
                var name = item.Value<string>();
                if (!string.IsNullOrWhiteSpace(name)) declaredParameters.Add(name);
            }

            var controls = new List<object>();
            var unmatchedCount = 0;
            foreach (var item in payload["items"] as JArray ?? new JArray())
            {
                if (!string.Equals((string)item["source"], "menu_control", StringComparison.Ordinal)) continue;
                var parameterName = ((string)item["parameterName"] ?? "").Trim();
                if (string.IsNullOrEmpty(parameterName)) continue;
                var explicitlyDeclared = declaredParameters.Contains(parameterName);
                if (!explicitlyDeclared) unmatchedCount++;
                controls.Add(new
                {
                    menuPath = (string)item["menuPath"] ?? "",
                    parameterName,
                    explicitlyDeclaredInExpressionParameters = explicitlyDeclared,
                    interpretation = explicitlyDeclared ? "declared" : "not_declared; may be an SDK built-in"
                });
            }

            var configuration = payload["descriptorConfiguration"] as JObject;
            return new
            {
                status = "available",
                descriptorPresent = configuration?["descriptorPresent"]?.Value<bool?>(),
                expressionsMenuAssigned = configuration?["expressionsMenuAssigned"]?.Value<bool?>(),
                expressionParametersAssigned = configuration?["expressionParametersAssigned"]?.Value<bool?>(),
                menuTraversalComplete = payload["menuTraversalComplete"]?.Value<bool?>(),
                controls,
                unmatchedCount,
                unmatchedInterpretation = "These names are not in the declared expression-parameters asset; this is evidence only, not a validation error, because SDK built-in parameters may be implicit."
            };
        }

    }
}
