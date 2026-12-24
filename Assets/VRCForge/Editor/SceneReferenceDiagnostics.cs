using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.SceneManagement;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_avatar_reference_diagnostics",
        Summary = AvatarCommandDescriptions.ScanAvatarReferenceDiagnostics,
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class SceneReferenceDiagnostics
    {
        public sealed class Parameters
        {
            [VRCForgeInput("Optional exact hierarchy path of any scene object. Omit to scan loaded scenes.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Optional compatibility alias for gameObjectPath.", IsRequired = false)]
            public string avatarPath { get; set; } = "";

            [VRCForgeInput("Optional exact loaded scene asset path when scanning whole scenes.", IsRequired = false)]
            public string scenePath { get; set; } = "";
        }

        private sealed class Finding
        {
            public string kind;
            public string scenePath;
            public string gameObjectPath;
            public string componentType;
            public int? componentIndex;
            public string serializedPropertyPath;
            public string message;
        }

        public static object HandleCommand(JObject @params)
        {
            var p = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
            var gameObjectPath = string.IsNullOrWhiteSpace(p.gameObjectPath) ? p.avatarPath : p.gameObjectPath;
            if (!string.IsNullOrWhiteSpace(p.gameObjectPath) && !string.IsNullOrWhiteSpace(p.avatarPath)
                && !string.Equals(p.gameObjectPath, p.avatarPath, StringComparison.Ordinal))
                return VRCForgeToolResult.Failed("gameObjectPath and avatarPath must identify the same object.");
            try
            {
                var roots = ResolveRoots(gameObjectPath, p.scenePath);
                var findings = new List<Finding>();
                var unresolved = new List<object>();
                var missingScripts = 0;
                var missingReferences = 0;
                var gameObjectCount = 0;
                var componentCount = 0;
                foreach (var root in roots)
                {
                    foreach (var transform in root.GetComponentsInChildren<Transform>(true))
                    {
                        var gameObject = transform.gameObject;
                        gameObjectCount++;
                        var path = ComponentCrudCore.GetHierarchyPath(transform);
                        var currentScenePath = (gameObject.scene.path ?? string.Empty).Replace("\\", "/");
                        var missing = GameObjectUtility.GetMonoBehavioursWithMissingScriptCount(gameObject);
                        missingScripts += missing;
                        if (missing > 0)
                            findings.Add(new Finding
                            {
                                kind = "missing_script_component", scenePath = currentScenePath,
                                gameObjectPath = path,
                                message = "Unity reports " + missing + " missing MonoBehaviour script component(s) on this GameObject."
                            });
                        var components = gameObject.GetComponents<Component>();
                        for (var componentIndex = 0; componentIndex < components.Length; componentIndex++)
                        {
                            var component = components[componentIndex];
                            if (component == null) continue;
                            componentCount++;
                            try
                            {
                                using (var serialized = new SerializedObject(component))
                                {
                                    var property = serialized.GetIterator();
                                    while (property.Next(true))
                                    {
                                        if (property.propertyType != SerializedPropertyType.ObjectReference
                                            || property.objectReferenceValue != null
                                            || property.objectReferenceInstanceIDValue == 0) continue;
                                        missingReferences++;
                                        findings.Add(new Finding
                                        {
                                            kind = "serialized_missing_object_reference", scenePath = currentScenePath,
                                            gameObjectPath = path, componentType = component.GetType().FullName ?? component.GetType().Name,
                                            componentIndex = componentIndex, serializedPropertyPath = property.propertyPath,
                                            message = "Unity reports a null object reference with a non-zero serialized instance ID."
                                        });
                                    }
                                }
                            }
                            catch (Exception exception)
                            {
                                unresolved.Add(new
                                {
                                    scenePath = currentScenePath, gameObjectPath = path,
                                    componentType = component.GetType().FullName ?? component.GetType().Name,
                                    componentIndex, error = ComponentCrudCore.SafeExceptionMessage(exception)
                                });
                            }
                        }
                    }
                }

                var menuEvidence = ReadMenuEvidence(roots, gameObjectPath);
                return VRCForgeToolResult.Completed(
                    $"Scanned {gameObjectCount} scene GameObject(s) and {componentCount} component(s) for Unity-reported missing scripts and serialized missing object-reference signals.",
                    new
                    {
                        schema = "vrcforge.avatar_reference_diagnostics.v1",
                        gameObjectPath = gameObjectPath ?? "",
                        scenePaths = roots.Select(root => (root.gameObject.scene.path ?? string.Empty).Replace("\\", "/"))
                            .Distinct().OrderBy(path => path, StringComparer.Ordinal).ToArray(),
                        readOnly = true,
                        mutationStarted = false,
                        proofStatus = unresolved.Count == 0 ? "complete" : "indeterminate",
                        scannedGameObjectCount = gameObjectCount,
                        scannedComponentCount = componentCount,
                        missingScriptCount = missingScripts,
                        missingObjectReferenceCount = missingReferences,
                        findingCount = findings.Count,
                        problemCount = missingScripts + missingReferences,
                        findings,
                        unresolvedScans = unresolved,
                        menuParameterEvidence = menuEvidence,
                        notes = new[]
                        {
                            "Only object-reference properties with a null resolved value and non-zero serialized instance ID are reported; an ordinary unassigned null reference is not treated as an error.",
                            "Menu parameter declaration facts are read for loaded Avatar targets when the Avatar SDK module is available.",
                            "This scan covers the requested loaded scene hierarchy; it does not scan prefabs, project assets, SDK Builder rules, or runtime behavior."
                        }
                    });
            }
            catch (Exception exception)
            {
                return VRCForgeToolResult.FailedWithException(
                    "avatar_reference_diagnostics_failed",
                    "Scene reference diagnostics could not scan the requested hierarchy: " + ComponentCrudCore.SafeExceptionMessage(exception),
                    exception,
                    new { gameObjectPath, scenePath = p.scenePath, readOnly = true, mutationStarted = false });
            }
        }

        private static List<Transform> ResolveRoots(string gameObjectPath, string scenePath)
        {
            if (!string.IsNullOrWhiteSpace(gameObjectPath))
            {
                var target = ComponentCrudCore.ResolveGameObject(gameObjectPath);
                if (!target.scene.IsValid() || !target.scene.isLoaded)
                    throw new InvalidOperationException("gameObjectPath must resolve to a GameObject in a loaded scene.");
                if (!string.IsNullOrWhiteSpace(scenePath) &&
                    !string.Equals(target.scene.path, scenePath, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("gameObjectPath does not belong to scenePath.");
                return new List<Transform> { target.transform };
            }
            var normalizedScenePath = (scenePath ?? string.Empty).Replace("\\", "/").Trim();
            var roots = new List<Transform>();
            var found = string.IsNullOrEmpty(normalizedScenePath);
            for (var index = 0; index < SceneManager.sceneCount; index++)
            {
                var scene = SceneManager.GetSceneAt(index);
                if (!scene.IsValid() || !scene.isLoaded) continue;
                if (!string.IsNullOrEmpty(normalizedScenePath) &&
                    !string.Equals((scene.path ?? string.Empty).Replace("\\", "/"), normalizedScenePath, StringComparison.OrdinalIgnoreCase))
                    continue;
                found = true;
                roots.AddRange(scene.GetRootGameObjects().Select(gameObject => gameObject.transform));
            }
            if (!found) throw new InvalidOperationException("scenePath must identify a loaded scene.");
            return roots;
        }

        private static object ReadMenuEvidence(IReadOnlyList<Transform> roots, string requestedPath)
        {
            var descriptors = AvatarServices.Descriptors?.Invoke() ?? Array.Empty<Component>();
            var selected = descriptors.Where(component => component != null && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded && roots.Any(root => root.gameObject.scene.handle == component.gameObject.scene.handle
                    && (string.IsNullOrWhiteSpace(requestedPath) || component.transform.IsChildOf(root) || root.IsChildOf(component.transform))))
                .GroupBy(component => component.GetInstanceID()).Select(group => group.First())
                .OrderBy(component => component.gameObject.scene.path, StringComparer.Ordinal)
                .ThenBy(component => ComponentCrudCore.GetHierarchyPath(component.transform), StringComparer.Ordinal).ToArray();
            if (selected.Length == 0)
                return new { status = "not_applicable", avatarCount = 0, avatars = Array.Empty<object>() };
            var reader = AvatarServices.ReadReferenceMenuEvidence;
            if (reader == null)
                return new { status = "unavailable", reasonCode = "avatar_sdk_unavailable", avatarCount = selected.Length, avatars = Array.Empty<object>() };
            return new
            {
                status = "available",
                avatarCount = selected.Length,
                avatars = selected.Select(component => new
                {
                    avatarPath = ComponentCrudCore.GetHierarchyPath(component.transform),
                    scenePath = (component.gameObject.scene.path ?? string.Empty).Replace("\\", "/"),
                    evidence = reader(component)
                }).ToArray()
            };
        }
    }
}
