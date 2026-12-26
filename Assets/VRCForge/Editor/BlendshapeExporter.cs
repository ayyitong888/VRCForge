using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using VRCForge.Core.MCP;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEditor.SceneManagement;
using UnityEngine;
using UnityEngine.SceneManagement;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_export_blendshapes",
        ReadMode = VRCForgeReadMode.PayloadOnly,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Export all VRChat avatar blendshapes in the open scenes to JSON for LLM semantic matching."
    )]
    public static class BlendshapeExporter
    {
        public const string ToolName = "vrc_export_blendshapes";
        public const string DefaultOutputPath = "Assets/VRCForge/blendshapes_export.json";

        public class Parameters
        {
            [VRCForgeInput("Asset-relative or absolute export path.", IsRequired = false)]
            public string outputPath { get; set; } = DefaultOutputPath;

            [VRCForgeInput("Refresh the Unity AssetDatabase after writing JSON.", IsRequired = false)]
            public bool? refreshAssets { get; set; } = true;

            [VRCForgeInput("Return the inventory without writing a file. FastAPI read lane only.", IsRequired = false)]
            public bool? returnPayloadOnly { get; set; } = false;

            [VRCForgeInput("Exact renderer paths for read-only target inventory.", IsRequired = false)]
            public JArray rendererPaths { get; set; }
        }

        [MenuItem("VRCForge/Export Blendshapes")]
        public static void ExportFromMenu()
        {
            ExportToDisk(DefaultOutputPath, true, out _, out _);
            Debug.Log($"[{ToolName}] Export complete: {DefaultOutputPath}");
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();

            try
            {
                if (parameters.returnPayloadOnly == true)
                {
                    var payload = parameters.rendererPaths == null ? BuildPayload() :
                        BuildInventory(new HashSet<string>(parameters.rendererPaths.Values<string>(), StringComparer.Ordinal));
                    return VRCForgeToolResult.Completed(
                        $"Read {payload.summary.blendshapeCount} blendshapes from {payload.summary.rendererCount} renderers.",
                        payload);
                }
                var exportResult = ExportToDisk(
                    string.IsNullOrWhiteSpace(parameters.outputPath) ? DefaultOutputPath : parameters.outputPath,
                    parameters.refreshAssets ?? true,
                    out var before,
                    out var after);

                return VRCForgeToolResult.Completed(
                    $"Exported {exportResult.summary.blendshapeCount} blendshapes from {exportResult.summary.rendererCount} renderers.",
                    new
                    {
                        exportResult.generatedAtUtc,
                        exportResult.summary,
                        exportResult.outputPath,
                        exportResult.absoluteOutputPath,
                        before,
                        after,
                        affected = new
                        {
                            count = 1,
                            items = new[] { exportResult.outputPath },
                            handle = exportResult.outputPath
                        }
                    });
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Blendshape export failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static ExportPayload ExportToDisk(
            string requestedPath,
            bool refreshAssets,
            out JObject beforeSnapshot,
            out JObject afterSnapshot)
        {
            var payload = BuildPayload();
            var absolutePath = ResolveToAbsolutePath(requestedPath);
            var parentDirectory = Path.GetDirectoryName(absolutePath);

            if (string.IsNullOrEmpty(parentDirectory))
            {
                throw new InvalidOperationException($"Cannot resolve parent folder for export path: {requestedPath}");
            }

            Directory.CreateDirectory(parentDirectory);
            var before = ReadFileSnapshot(absolutePath);
            File.WriteAllText(absolutePath, JsonConvert.SerializeObject(payload, Formatting.Indented));
            AssetDatabase.SaveAssets();
            var after = ReadFileSnapshot(absolutePath);
            beforeSnapshot = before;
            afterSnapshot = after;

            if (refreshAssets)
            {
                AssetDatabase.Refresh();
            }

            payload.outputPath = ToAssetRelativePath(absolutePath);
            payload.absoluteOutputPath = absolutePath.Replace("\\", "/");
            return payload;
        }

        private static JObject ReadFileSnapshot(string absolutePath)
        {
            if (!File.Exists(absolutePath))
            {
                return new JObject
                {
                    ["exists"] = false,
                    ["absolutePath"] = absolutePath.Replace("\\", "/")
                };
            }

            var text = File.ReadAllText(absolutePath);
            JToken content;
            try
            {
                content = JToken.Parse(text);
            }
            catch (JsonReaderException)
            {
                content = new JValue(text);
            }

            return new JObject
            {
                ["exists"] = true,
                ["absolutePath"] = absolutePath.Replace("\\", "/"),
                ["length"] = new FileInfo(absolutePath).Length,
                ["content"] = content
            };
        }

        private static ExportPayload BuildPayload() => BuildInventory(null);

        private static ExportPayload BuildInventory(HashSet<string> targets)
        {
            var renderers = Resources.FindObjectsOfTypeAll<SkinnedMeshRenderer>();

            var avatarGroups = new Dictionary<string, AvatarExport>();
            var avatarRoots = new Dictionary<string, Transform>();
            var blendshapeCount = 0;
            var rendererCount = 0;
            var sceneNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            var descriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor");
            if (descriptorType != null)
            {
                foreach (var descriptor in Resources.FindObjectsOfTypeAll(descriptorType).OfType<Component>()
                    .Where(item => IsAuthoredSceneObject(item)))
                {
                    AddAvatarRoot(avatarGroups, avatarRoots, descriptor.transform);
                    sceneNames.Add(descriptor.gameObject.scene.name);
                }
            }

            foreach (var renderer in renderers.Where(IsSceneObject))
            {
                if (renderer.sharedMesh == null || renderer.sharedMesh.blendShapeCount == 0)
                {
                    continue;
                }

                var path = GetTransformPath(renderer.transform);
                if (targets != null && !targets.Contains(path))
                    continue;

                rendererCount++;
                sceneNames.Add(renderer.gameObject.scene.name);

                var avatarRoot = FindAvatarRoot(renderer.transform);
                var avatarExport = AddAvatarRoot(avatarGroups, avatarRoots, avatarRoot);

                var rendererExport = new RendererExport
                {
                    rendererName = renderer.name,
                    rendererPath = path,
                    relativeRendererPath = GetRelativePath(avatarRoot, renderer.transform),
                    meshName = renderer.sharedMesh.name,
                    blendshapeCount = renderer.sharedMesh.blendShapeCount,
                    blendshapes = new List<BlendshapeExport>()
                };

                for (var index = 0; index < renderer.sharedMesh.blendShapeCount; index++)
                {
                    var weight = renderer.GetBlendShapeWeight(index);
                    if (weight != 0f)
                        rendererExport.nonZeroCount++;
                    var frames = renderer.sharedMesh.GetBlendShapeFrameCount(index);
                    rendererExport.blendshapes.Add(new BlendshapeExport
                    {
                        index = index,
                        name = renderer.sharedMesh.GetBlendShapeName(index),
                        currentWeight = weight,
                        frameWeights = Enumerable.Range(0, frames)
                            .Select(frame => renderer.sharedMesh.GetBlendShapeFrameWeight(index, frame)).ToArray(),
                        normalizedWeight = Mathf.Clamp01(weight / 100f)
                    });
                    blendshapeCount++;
                }

                avatarExport.renderers.Add(rendererExport);
            }

            if (targets == null)
            {
                foreach (var pair in avatarRoots)
                {
                    foreach (var renderer in pair.Value.GetComponentsInChildren<Renderer>(true))
                    {
                        if (!IsAuthoredSceneObject(renderer) || FindAvatarRoot(renderer.transform) != pair.Value)
                            continue;
                        var skin = renderer as SkinnedMeshRenderer;
                        if (skin && skin.sharedMesh && skin.sharedMesh.blendShapeCount > 0) continue;
                        avatarGroups[pair.Key].excludedRenderers.Add(new ExcludedRenderer
                        {
                            rendererPath = GetTransformPath(renderer.transform),
                            status = skin && skin.sharedMesh ? "no_blendshapes" : "not_exported"
                        });
                    }
                }
            }

            return new ExportPayload
            {
                generatedAtUtc = DateTime.UtcNow.ToString("O"),
                unityProject = Directory.GetParent(Application.dataPath)?.Name ?? "UnknownProject",
                scenes = sceneNames.OrderBy(name => name).ToList(),
                avatars = avatarGroups.Values.OrderBy(item => item.avatarPath).ToList(),
                summary = new ExportSummary
                {
                    avatarCount = avatarGroups.Count,
                    rendererCount = rendererCount,
                    blendshapeCount = blendshapeCount
                }
            };
        }

        private static AvatarExport AddAvatarRoot(
            Dictionary<string, AvatarExport> avatars,
            Dictionary<string, Transform> roots,
            Transform root)
        {
            var path = GetTransformPath(root);
            if (roots.TryGetValue(path, out var existingRoot))
            {
                if (existingRoot != root)
                    throw new InvalidOperationException($"Avatar hierarchy path is ambiguous across loaded scene objects: {path}. Give the roots unique hierarchy paths before scanning.");
                return avatars[path];
            }
            var avatar = new AvatarExport
            {
                avatarName = root.name,
                avatarPath = path,
                sceneName = root.gameObject.scene.name,
                scenePath = root.gameObject.scene.path,
                isVrChatAvatar = HasVrChatAvatarDescriptor(root)
            };
            roots.Add(path, root);
            avatars.Add(path, avatar);
            return avatar;
        }

        private static bool IsSceneObject(SkinnedMeshRenderer renderer)
        {
            return IsAuthoredSceneObject(renderer);
        }

        private static bool IsAuthoredSceneObject(Component component)
        {
            if (component == null || component.gameObject == null
                || !component.gameObject.scene.IsValid()
                || !component.gameObject.scene.isLoaded
                || EditorSceneManager.IsPreviewScene(component.gameObject.scene)
                || EditorUtility.IsPersistent(component))
            {
                return false;
            }

            // Editor preview proxies are transient scene objects. Their DontSaveInEditor
            // flag is the generic ownership boundary; keep inactive authored objects.
            if (HasDontSaveInEditor(component) || HasDontSaveInEditor(component.gameObject))
            {
                return false;
            }

            for (var current = component.transform; current != null; current = current.parent)
            {
                if (HasDontSaveInEditor(current.gameObject))
                {
                    return false;
                }
            }

            return true;
        }

        private static bool HasDontSaveInEditor(UnityEngine.Object target)
        {
            return target != null && (target.hideFlags & HideFlags.DontSaveInEditor) != 0;
        }

        private static Transform FindAvatarRoot(Transform source)
        {
            var current = source;
            Transform fallback = source.root;

            while (current != null)
            {
                if (HasVrChatAvatarDescriptor(current))
                {
                    return current;
                }

                if (current.GetComponent<Animator>() != null)
                {
                    fallback = current;
                }

                current = current.parent;
            }

            return fallback;
        }

        private static bool HasVrChatAvatarDescriptor(Transform transform)
        {
            var descriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor");
            return descriptorType != null && transform.GetComponent(descriptorType) != null;
        }

        private static Type FindType(string fullName)
        {
            foreach (var assembly in AppDomain.CurrentDomain.GetAssemblies())
            {
                try
                {
                    var match = assembly.GetType(fullName, false);
                    if (match != null)
                    {
                        return match;
                    }
                }
                catch
                {
                    // Ignore transient reflection failures from editor reloads.
                }
            }

            return null;
        }

        private static string ResolveToAbsolutePath(string requestedPath)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "Blendshape export");
        }

        private static string ToAssetRelativePath(string absolutePath)
        {
            return VRCForgeOutputPathGuard.ToAssetRelativePath(absolutePath);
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

        private static string GetRelativePath(Transform root, Transform child)
        {
            if (root == child)
            {
                return child.name;
            }

            var childPath = GetTransformPath(child);
            var rootPath = GetTransformPath(root);
            return childPath.StartsWith(rootPath + "/", StringComparison.Ordinal)
                ? childPath.Substring(rootPath.Length + 1)
                : childPath;
        }

        [Serializable]
        private class ExportPayload
        {
            public string generatedAtUtc;
            public string unityProject;
            public List<string> scenes;
            public List<AvatarExport> avatars;
            public ExportSummary summary;
            public string outputPath;
            public string absoluteOutputPath;
        }

        [Serializable]
        private class ExportSummary
        {
            public int avatarCount;
            public int rendererCount;
            public int blendshapeCount;
        }

        [Serializable]
        private class AvatarExport
        {
            public string avatarName;
            public string avatarPath;
            public string sceneName;
            public string scenePath;
            public bool isVrChatAvatar;
            public List<ExcludedRenderer> excludedRenderers = new List<ExcludedRenderer>();
            public List<RendererExport> renderers = new List<RendererExport>();
        }

        [Serializable]
        private class ExcludedRenderer
        {
            public string rendererPath;
            public string status;
        }

        [Serializable]
        private class RendererExport
        {
            public string rendererName;
            public string rendererPath;
            public string relativeRendererPath;
            public string meshName;
            public int blendshapeCount;
            public int nonZeroCount;
            public List<BlendshapeExport> blendshapes;
        }

        [Serializable]
        private class BlendshapeExport
        {
            public int index;
            public string name;
            public float currentWeight;
            public float[] frameWeights;
            public float normalizedWeight;
        }
    }
}
