using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Security.Cryptography;
using System.Text;
using VRCForge.Core.MCP;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_avatar_items",
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Scan avatar GameObjects and renderer-backed items into a read-only hierarchy inventory."
    )]
    public static class GameObjectTools
    {
        public const string ScanAvatarItemsToolName = "vrc_scan_avatar_items";
        public const string DefaultOutputPath = "Assets/VRCForge/avatar_items_inventory.json";

        private static readonly string[] WardrobeKeywords =
        {
            "cloth", "clothes", "clothing", "outfit", "wardrobe", "dress", "shirt", "skirt",
            "pants", "jacket", "coat", "hood", "hat", "shoe", "socks", "accessory", "acc",
            "top", "bottom", "costume", "toggle", "wear", "glasses", "bag", "mask"
        };

        public class ScanAvatarItemsParameters
        {
            [VRCForgeInput("Optional avatar root hierarchy path. If empty, all scene avatar roots are scanned.", IsRequired = false)]
            public string avatarPath { get; set; } = "";

            [VRCForgeInput("Asset-relative or absolute output path. Leave empty to skip writing JSON.", IsRequired = false)]
            public string outputPath { get; set; } = DefaultOutputPath;

            [VRCForgeInput("Maximum number of hierarchy items to return.", IsRequired = false)]
            public int? maxItems { get; set; } = 500;

            [VRCForgeInput("Zero-based page offset. Continue with paging.nextOffset.", IsRequired = false)]
            public int? offset { get; set; } = 0;

            [VRCForgeInput("SHA256 digest from the preceding page; rejects a changed avatar snapshot.", IsRequired = false)]
            public string expectedSnapshotDigest { get; set; }

            [VRCForgeInput("Refresh the Unity AssetDatabase after writing JSON.", IsRequired = false)]
            public bool? refreshAssets { get; set; } = true;
        }

        [MenuItem("VRCForge/Scan Avatar Items")]
        public static void ScanAvatarItemsFromMenu()
        {
            var payload = BuildAvatarItemsPayload("", 500, 0, null, null);
            var absolutePath = WriteJson(DefaultOutputPath, payload, true, out _, out _);
            Debug.Log($"[{ScanAvatarItemsToolName}] Avatar item scan complete: {absolutePath}");
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<ScanAvatarItemsParameters>()
                ?? new ScanAvatarItemsParameters();

            try
            {
                var maxItems = Mathf.Clamp(parameters.maxItems ?? 500, 1, 2000);
                var offset = Math.Max(parameters.offset ?? 0, 0);
                var payload = BuildAvatarItemsPayload(parameters.avatarPath ?? "", maxItems, offset, parameters.expectedSnapshotDigest, @params);
                var requestedPath = parameters.outputPath ?? "";
                if (!string.IsNullOrWhiteSpace(requestedPath))
                {
                    var absolutePath = WriteJson(requestedPath, payload, parameters.refreshAssets ?? true, out var beforeSnapshot, out var afterSnapshot);
                    payload.outputPath = ToAssetRelativePath(absolutePath);
                    payload.absoluteOutputPath = absolutePath.Replace("\\", "/");
                    payload.before = beforeSnapshot;
                    payload.after = afterSnapshot;
                    payload.affected = new { count = 1, items = new[] { payload.outputPath }, handle = payload.outputPath };
                }

                return VRCForgeToolResult.Completed(
                    $"Scanned {payload.summary.itemCount} avatar item(s) from {payload.summary.avatarCount} avatar(s).",
                    payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Avatar item scan failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        private static AvatarItemsPayload BuildAvatarItemsPayload(string avatarPath, int maxItems, int offset, string expectedSnapshotDigest, JObject requestArguments)
        {
            var normalizedAvatarPath = NormalizePath(avatarPath);
            var avatars = ResolveAvatarRoots(normalizedAvatarPath);
            var items = new List<AvatarItem>();
            var sceneNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);

            foreach (var avatarRoot in avatars.OrderBy(GetTransformPath))
            {
                sceneNames.Add(avatarRoot.gameObject.scene.name);
                var avatarPathValue = GetTransformPath(avatarRoot);
                var transforms = avatarRoot.GetComponentsInChildren<Transform>(true)
                    .Where(item => item != null)
                    .OrderBy(item => GetTransformPath(item))
                    .ToList();
                foreach (var transform in transforms)
                {
                    var renderers = transform.GetComponentsInChildren<Renderer>(true)
                        .Where(IsSceneObject)
                        .ToList();
                    var directRenderers = transform.GetComponents<Renderer>().Where(IsSceneObject).ToList();
                    var meshNames = renderers
                        .Select(GetMeshName)
                        .Where(value => !string.IsNullOrWhiteSpace(value))
                        .Distinct(StringComparer.OrdinalIgnoreCase)
                        .OrderBy(value => value)
                        .ToList();
                    var materialNames = renderers
                        .SelectMany(renderer => renderer.sharedMaterials ?? Array.Empty<Material>())
                        .Where(material => material != null)
                        .Select(material => material.name)
                        .Where(value => !string.IsNullOrWhiteSpace(value))
                        .Distinct(StringComparer.OrdinalIgnoreCase)
                        .OrderBy(value => value)
                        .ToList();
                    var shaderNames = renderers
                        .SelectMany(renderer => renderer.sharedMaterials ?? Array.Empty<Material>())
                        .Where(material => material != null && material.shader != null)
                        .Select(material => material.shader.name)
                        .Where(value => !string.IsNullOrWhiteSpace(value))
                        .Distinct(StringComparer.OrdinalIgnoreCase)
                        .OrderBy(value => value)
                        .ToList();
                    var objectPath = GetTransformPath(transform);
                    var relativePath = GetRelativePath(avatarRoot, transform);
                    var category = DetectCategory(objectPath, string.Join(" ", meshNames), string.Join(" ", materialNames));

                    items.Add(new AvatarItem
                    {
                        item_id = StableId("item", objectPath),
                        avatar_name = avatarRoot.name,
                        avatar_path = avatarPathValue,
                        object_name = transform.name,
                        object_path = objectPath,
                        relative_path = relativePath,
                        active_self = transform.gameObject.activeSelf,
                        active_in_hierarchy = transform.gameObject.activeInHierarchy,
                        direct_child_count = transform.childCount,
                        component_types = transform.GetComponents<Component>()
                            .Where(component => component != null)
                            .Select(component => component.GetType().Name)
                            .Distinct(StringComparer.OrdinalIgnoreCase)
                            .OrderBy(value => value)
                            .ToList(),
                        renderer_count = renderers.Count,
                        direct_renderer_count = directRenderers.Count,
                        skinned_renderer_count = renderers.Count(renderer => renderer is SkinnedMeshRenderer),
                        mesh_summary = new MeshSummary
                        {
                            mesh_count = meshNames.Count,
                            mesh_names = meshNames
                        },
                        material_summary = new MaterialSummary
                        {
                            material_slot_count = renderers.Sum(renderer => (renderer.sharedMaterials ?? Array.Empty<Material>()).Length),
                            material_names = materialNames,
                            shader_names = shaderNames
                        },
                        likely_category = category,
                        wardrobe_related = IsWardrobeRelated(category, objectPath, string.Join(" ", meshNames), string.Join(" ", materialNames))
                    });
                }
            }

            var orderedItems = items
                .OrderBy(item => item.avatar_path, StringComparer.OrdinalIgnoreCase)
                .ThenBy(item => item.object_path, StringComparer.OrdinalIgnoreCase)
                .ToList();
            var snapshotDigest = ComputeSnapshotDigest(orderedItems);
            if (!string.IsNullOrWhiteSpace(expectedSnapshotDigest)
                && !string.Equals(expectedSnapshotDigest, snapshotDigest, StringComparison.OrdinalIgnoreCase))
            {
                throw new VRCForgeToolException("snapshot_digest_mismatch", "Avatar item snapshot changed; restart the scan from offset 0 before continuing.");
            }

            var page = PageItems(orderedItems, offset, maxItems);
            var nextOffset = offset + page.Count;
            var hasMore = nextOffset < orderedItems.Count;
            var nextRequest = hasMore ? (requestArguments ?? new JObject()).DeepClone() as JObject : null;
            if (nextRequest != null)
            {
                nextRequest["avatarPath"] = normalizedAvatarPath;
                nextRequest["outputPath"] = "";
                nextRequest["maxItems"] = maxItems;
                nextRequest["refreshAssets"] = false;
                nextRequest["offset"] = nextOffset;
                nextRequest["expectedSnapshotDigest"] = snapshotDigest;
            }

            return new AvatarItemsPayload
            {
                type = "avatar_items_snapshot",
                version = "0.1",
                id = $"items_{DateTime.UtcNow:yyyyMMdd_HHmmss}",
                created_at = DateTime.UtcNow.ToString("O"),
                unity_project = Directory.GetParent(Application.dataPath)?.Name ?? "UnknownProject",
                requested_avatar_path = normalizedAvatarPath,
                scenes = sceneNames.OrderBy(name => name).ToList(),
                items = page,
                snapshotDigest = snapshotDigest,
                offset = offset,
                maxItems = maxItems,
                totalCount = orderedItems.Count,
                hasMore = hasMore,
                nextOffset = hasMore ? (int?)nextOffset : null,
                nextRequest = nextRequest,
                paging = new JObject
                {
                    ["offset"] = offset,
                    ["maxItems"] = maxItems,
                    ["totalCount"] = orderedItems.Count,
                    ["hasMore"] = hasMore,
                    ["nextOffset"] = hasMore ? new JValue(nextOffset) : JValue.CreateNull(),
                    ["nextRequest"] = nextRequest
                },
                summary = new AvatarItemsSummary
                {
                    avatarCount = avatars.Count,
                    itemCount = page.Count,
                    rendererBackedItemCount = page.Count(item => item.renderer_count > 0),
                    wardrobeCandidateCount = page.Count(item => item.wardrobe_related),
                    truncated = hasMore
                }
            };
        }

        private static string ComputeSnapshotDigest(List<AvatarItem> items)
        {
            using (var hash = SHA256.Create())
            {
                var canonical = JsonConvert.SerializeObject(items, Formatting.None);
                return BitConverter.ToString(hash.ComputeHash(Encoding.UTF8.GetBytes(canonical))).Replace("-", "").ToLowerInvariant();
            }
        }

        private static List<AvatarItem> PageItems(List<AvatarItem> orderedItems, int offset, int maxItems)
        {
            return orderedItems.Skip(offset).Take(maxItems).ToList();
        }

        private static List<Transform> ResolveAvatarRoots(string normalizedAvatarPath)
        {
            var roots = new Dictionary<string, Transform>(StringComparer.OrdinalIgnoreCase);
            var descriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor");
            if (descriptorType != null)
            {
                foreach (var descriptor in Resources.FindObjectsOfTypeAll(descriptorType).OfType<Component>().Where(IsSceneObject))
                {
                    AddRootIfMatches(roots, descriptor.transform, normalizedAvatarPath);
                }
            }

            if (roots.Count == 0)
            {
                foreach (var renderer in Resources.FindObjectsOfTypeAll<Renderer>().Where(IsSceneObject))
                {
                    AddRootIfMatches(roots, FindAvatarRoot(renderer.transform), normalizedAvatarPath);
                }
            }

            if (roots.Count == 0 && !string.IsNullOrEmpty(normalizedAvatarPath))
            {
                throw new InvalidOperationException($"Could not locate avatar root: {normalizedAvatarPath}");
            }

            return roots.Values.ToList();
        }

        private static void AddRootIfMatches(Dictionary<string, Transform> roots, Transform root, string normalizedAvatarPath)
        {
            if (root == null)
            {
                return;
            }

            var path = NormalizePath(GetTransformPath(root));
            if (!string.IsNullOrEmpty(normalizedAvatarPath)
                && !string.Equals(path, normalizedAvatarPath, StringComparison.OrdinalIgnoreCase)
                && !path.EndsWith("/" + normalizedAvatarPath, StringComparison.OrdinalIgnoreCase)
                && !root.name.Equals(normalizedAvatarPath, StringComparison.OrdinalIgnoreCase))
            {
                return;
            }

            if (roots.TryGetValue(path, out var existingRoot))
            {
                if (existingRoot != root)
                    throw new InvalidOperationException($"Avatar hierarchy path is ambiguous across loaded scene objects: {path}. Give the roots unique hierarchy paths before scanning.");
                return;
            }
            roots.Add(path, root);
        }

        private static Transform FindAvatarRoot(Transform source)
        {
            var current = source;
            Transform fallback = source.root;
            var avatarDescriptorType = FindType("VRC.SDK3.Avatars.Components.VRCAvatarDescriptor");

            while (current != null)
            {
                if (avatarDescriptorType != null && current.GetComponent(avatarDescriptorType) != null)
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

        private static string DetectCategory(params string[] values)
        {
            var text = string.Join(" ", values.Where(value => !string.IsNullOrWhiteSpace(value))).ToLowerInvariant();

            if (ContainsAny(text, "face", "skin", "body", "head"))
            {
                return "body";
            }

            if (ContainsAny(text, "eye", "iris", "pupil"))
            {
                return "eyes";
            }

            if (ContainsAny(text, "hair", "bang", "twin", "ponytail"))
            {
                return "hair";
            }

            if (ContainsAny(text, "cloth", "clothes", "hoodie", "shirt", "skirt", "dress", "pants", "shoe", "coat", "jacket"))
            {
                return "clothes";
            }

            if (ContainsAny(text, "accessory", "acc", "ring", "glasses", "hat", "bag", "mask"))
            {
                return "accessory";
            }

            if (ContainsAny(text, "physbone", "collider", "spring", "constraint"))
            {
                return "physics";
            }

            return "unknown";
        }

        private static bool IsWardrobeRelated(string category, params string[] values)
        {
            if (category == "clothes" || category == "accessory")
            {
                return true;
            }

            return values.Any(value => WardrobeKeywords.Any(keyword =>
                !string.IsNullOrWhiteSpace(value)
                && value.IndexOf(keyword, StringComparison.OrdinalIgnoreCase) >= 0));
        }

        private static bool ContainsAny(string haystack, params string[] needles)
        {
            return needles.Any(needle => haystack.Contains(needle));
        }

        private static bool IsSceneObject(Component component)
        {
            return component != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component);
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

        private static string GetMeshName(Renderer renderer)
        {
            if (renderer is SkinnedMeshRenderer skinned && skinned.sharedMesh != null)
            {
                return skinned.sharedMesh.name;
            }

            var filter = renderer.GetComponent<MeshFilter>();
            return filter != null && filter.sharedMesh != null ? filter.sharedMesh.name : "";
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

        private static string StableId(string prefix, string value)
        {
            using (var sha1 = SHA1.Create())
            {
                var bytes = sha1.ComputeHash(Encoding.UTF8.GetBytes(NormalizePath(value)));
                var hex = BitConverter.ToString(bytes).Replace("-", "").ToLowerInvariant();
                return $"{prefix}_{hex.Substring(0, 16)}";
            }
        }

        private static string WriteJson(string requestedPath, object payload, bool refreshAssets, out JObject beforeSnapshot, out JObject afterSnapshot)
        {
            var absolutePath = ResolveToAbsolutePath(requestedPath);
            var directory = Path.GetDirectoryName(absolutePath);
            if (string.IsNullOrEmpty(directory))
            {
                throw new InvalidOperationException($"Cannot resolve parent folder for item scan path: {requestedPath}");
            }

            Directory.CreateDirectory(directory);
            var before = ReadFileSnapshot(absolutePath);
            File.WriteAllText(absolutePath, JsonConvert.SerializeObject(payload, Formatting.Indented), Encoding.UTF8);
            AssetDatabase.SaveAssets();
            var after = ReadFileSnapshot(absolutePath);
            beforeSnapshot = before;
            afterSnapshot = after;

            if (refreshAssets)
            {
                AssetDatabase.Refresh();
            }

            return absolutePath;
        }

        private static JObject ReadFileSnapshot(string absolutePath)
        {
            if (!File.Exists(absolutePath))
            {
                return new JObject { ["exists"] = false, ["absolutePath"] = absolutePath.Replace("\\", "/") };
            }
            var text = File.ReadAllText(absolutePath, Encoding.UTF8);
            JToken content;
            try { content = JToken.Parse(text); }
            catch (JsonReaderException) { content = new JValue(text); }
            return new JObject
            {
                ["exists"] = true,
                ["absolutePath"] = absolutePath.Replace("\\", "/"),
                ["length"] = new FileInfo(absolutePath).Length,
                ["content"] = content
            };
        }

        private static string ResolveToAbsolutePath(string requestedPath)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "Avatar item scan");
        }

        private static string ToAssetRelativePath(string absolutePath)
        {
            return VRCForgeOutputPathGuard.ToAssetRelativePath(absolutePath);
        }

        [Serializable]
        private class AvatarItemsPayload
        {
            public string type;
            public string version;
            public string id;
            public string created_at;
            public string unity_project;
            public string requested_avatar_path;
            public List<string> scenes;
            public List<AvatarItem> items;
            public string snapshotDigest;
            public int offset;
            public int maxItems;
            public int totalCount;
            public bool hasMore;
            public int? nextOffset;
            public JObject nextRequest;
            public JObject paging;
            public AvatarItemsSummary summary;
            public string outputPath;
            public string absoluteOutputPath;
            public object before;
            public object after;
            public object affected;
        }

        [Serializable]
        private class AvatarItemsSummary
        {
            public int avatarCount;
            public int itemCount;
            public int rendererBackedItemCount;
            public int wardrobeCandidateCount;
            public bool truncated;
        }

        [Serializable]
        private class AvatarItem
        {
            public string item_id;
            public string avatar_name;
            public string avatar_path;
            public string object_name;
            public string object_path;
            public string relative_path;
            public bool active_self;
            public bool active_in_hierarchy;
            public int direct_child_count;
            public List<string> component_types;
            public int renderer_count;
            public int direct_renderer_count;
            public int skinned_renderer_count;
            public MeshSummary mesh_summary;
            public MaterialSummary material_summary;
            public string likely_category;
            public bool wardrobe_related;
        }

        [Serializable]
        private class MeshSummary
        {
            public int mesh_count;
            public List<string> mesh_names;
        }

        [Serializable]
        private class MaterialSummary
        {
            public int material_slot_count;
            public List<string> material_names;
            public List<string> shader_names;
        }
    }
}
