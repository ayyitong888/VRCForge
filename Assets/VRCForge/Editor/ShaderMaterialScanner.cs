using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using UnityEditor;
using UnityEngine;
using UnityEngine.Profiling;
using UnityEngine.Rendering;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_scan_avatar_materials",
        ReadMode = VRCForgeReadMode.ReportWithoutRefresh,
        Access = VRCForgeCommandAccess.RequiresApproval,
        Summary = "Scan avatar renderers and shared materials into a read-only material inventory snapshot."
    )]
    public static class ShaderMaterialScanner
    {
        public const string ToolName = "vrc_scan_avatar_materials";
        public const string DefaultOutputPath = "Assets/VRCForge/material_inventory.json";

        public class Parameters
        {
            [VRCForgeInput("Optional hierarchy path of an Avatar or any scene object. Omit to scan all scene roots.", IsRequired = false)]
            public string avatarPath { get; set; } = "";

            [VRCForgeInput("Asset-relative or absolute output path.", IsRequired = false)]
            public string outputPath { get; set; } = DefaultOutputPath;

            [VRCForgeInput("Refresh the Unity AssetDatabase after writing JSON.", IsRequired = false)]
            public bool? refreshAssets { get; set; } = true;

            [VRCForgeInput("Optional exact material IDs to return. When omitted, all material slots are returned.", IsRequired = false)]
            public List<string> materialIds { get; set; }

            [VRCForgeInput("Include texture dependency metadata in the response.", IsRequired = false)]
            public bool? includeTextures { get; set; } = true;
        }

        [MenuItem("VRCForge/Scan Shader Materials")]
        public static void ScanFromMenu()
        {
            var payload = BuildPayload("");
            WritePayload(DefaultOutputPath, payload, true, out _, out _);
            Debug.Log($"[{ToolName}] Material scan complete: {DefaultOutputPath}");
        }

        public static object HandleCommand(JObject @params)
        {
            var parameters = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();

            try
            {
                var payload = BuildPayload(
                    parameters.avatarPath ?? "",
                    parameters.materialIds,
                    parameters.includeTextures ?? true);
                var requestedPath = parameters.outputPath ?? "";
                if (!string.IsNullOrWhiteSpace(requestedPath))
                {
                    var absolutePath = WritePayload(
                        requestedPath,
                        payload,
                        parameters.refreshAssets ?? true,
                        out var beforeSnapshot,
                        out var afterSnapshot);
                    payload.outputPath = ToAssetRelativePath(absolutePath);
                    payload.absoluteOutputPath = absolutePath.Replace("\\", "/");
                    payload.before = beforeSnapshot;
                    payload.after = afterSnapshot;
                    payload.affected = new
                    {
                        count = 1,
                        items = new[] { payload.outputPath },
                        handle = payload.outputPath
                    };
                }

                return VRCForgeToolResult.Completed(
                    $"Scanned {payload.summary.materialCount} material slot(s) from {payload.summary.rendererCount} renderer(s).",
                    payload);
            }
            catch (Exception ex)
            {
                return VRCForgeToolResult.FailedWithException($"Material scan failed: {ex.Message}\n{ex.StackTrace}", ex);
            }
        }

        public static MaterialInventoryPayload BuildPayload(
            string avatarPath,
            IEnumerable<string> materialIds = null,
            bool includeTextures = true)
        {
            var normalizedAvatarPath = NormalizePath(avatarPath);
            var avatars = ResolveAvatarRoots(avatarPath);
            var materials = new List<MaterialInventoryItem>();
            var selectedMaterialIds = materialIds == null
                ? null
                : new HashSet<string>(
                    materialIds.Where(value => !string.IsNullOrWhiteSpace(value)).Select(value => value.Trim()),
                    StringComparer.OrdinalIgnoreCase);
            var rendererCount = 0;
            var sceneNames = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            var rendererComponentIds = new HashSet<string>(StringComparer.Ordinal);

            foreach (var avatarRoot in avatars)
            {
                sceneNames.Add(avatarRoot.gameObject.scene.name);
                var renderers = QueryRenderers(avatarRoot)
                    .Select(renderer => new
                    {
                        renderer,
                        identity = RendererComponentIdentity.Create(renderer)
                    })
                    .OrderBy(item => item.identity.rendererPath, StringComparer.Ordinal)
                    .ThenBy(item => item.identity.componentId, StringComparer.Ordinal)
                    .ToList();

                foreach (var rendererEntry in renderers)
                {
                    var renderer = rendererEntry.renderer;
                    var rendererIdentity = rendererEntry.identity;
                    if (!rendererComponentIds.Add(rendererIdentity.componentId))
                    {
                        throw new InvalidOperationException("Material inventory contains a duplicate renderer component identity.");
                    }
                    rendererCount++;
                    var rendererPath = rendererIdentity.rendererPath;
                    var meshName = GetMeshName(renderer);
                    var rendererId = MaterialInventoryIdentity.CreateRendererId(rendererPath);
                    var sharedMaterials = renderer.sharedMaterials ?? Array.Empty<Material>();

                    for (var slotIndex = 0; slotIndex < sharedMaterials.Length; slotIndex++)
                    {
                        var material = sharedMaterials[slotIndex];
                        if (material == null)
                        {
                            continue;
                        }

                        var shaderName = material.shader != null ? material.shader.name : "";
                        var materialName = material.name ?? "";
                        var adapter = ShaderAdapterRegistry.GetAdapter(material);
                        var shaderFamily = adapter != null ? adapter.ShaderFamily : "Unsupported";
                        var dissolveReadiness = GetDissolveReadiness(material);
                        var materialId = MaterialInventoryIdentity.CreateMaterialId(
                            rendererPath,
                            slotIndex,
                            materialName,
                            shaderName);
                        if (selectedMaterialIds != null && !selectedMaterialIds.Contains(materialId))
                        {
                            continue;
                        }

                        materials.Add(new MaterialInventoryItem
                        {
                            material_id = materialId,
                            avatar_name = avatarRoot.name,
                            avatar_path = GetTransformPath(avatarRoot),
                            item_path = rendererPath,
                            renderer_id = rendererId,
                            renderer_component_id = rendererIdentity.componentId,
                            renderer_component_type = rendererIdentity.componentType,
                            renderer_component_index = rendererIdentity.componentIndex,
                            renderer_scene_path = rendererIdentity.scenePath,
                            renderer_scene_guid = rendererIdentity.sceneGuid,
                            renderer_scene_handle = rendererIdentity.sceneHandle,
                            renderer_name = renderer.name,
                            renderer_path = rendererPath,
                            mesh_name = meshName,
                            slot_index = slotIndex,
                            material_name = materialName,
                            material_asset_path = AssetDatabase.GetAssetPath(material) ?? "",
                            material_asset_guid = AssetDatabase.AssetPathToGUID(AssetDatabase.GetAssetPath(material) ?? ""),
                            shader_name = shaderName,
                            shader_family = shaderFamily,
                            render_mode = dissolveReadiness.renderingMode,
                            dissolve_properties_present = dissolveReadiness.propertiesPresent,
                            dissolve_rendering_mode = dissolveReadiness.renderingMode,
                            dissolve_feature_status = dissolveReadiness.featureStatus,
                            dissolve_readiness = dissolveReadiness.readiness,
                            dissolve_preparation = dissolveReadiness.preparation,
                            shader_keywords = material.shaderKeywords ?? Array.Empty<string>(),
                            render_queue = material.renderQueue,
                            src_blend = ReadBlendValue(material, "_SrcBlend"),
                            dst_blend = ReadBlendValue(material, "_DstBlend"),
                            render_type = material.GetTag("RenderType", false),
                            category = "unknown",
                            shared_material_key = $"{materialName}|{shaderName}",
                            textures = includeTextures
                                ? ReadTextureDependencies(material)
                                : new List<MaterialTextureDependency>(),
                            supported_properties = adapter != null
                                ? adapter.ReadSupportedProperties(material)
                                : new Dictionary<string, MaterialPropertyValue>()
                        });
                    }
                }
            }

            var ambiguousMaterialIds = new HashSet<string>(
                materials.GroupBy(item => item.material_id, StringComparer.OrdinalIgnoreCase)
                    .Where(group => group.Count() > 1)
                    .Select(group => group.Key),
                StringComparer.OrdinalIgnoreCase);
            var ambiguousRendererIds = new HashSet<string>(
                materials.GroupBy(item => item.renderer_id, StringComparer.OrdinalIgnoreCase)
                    .Where(group => group.Select(item => item.renderer_component_id).Distinct(StringComparer.Ordinal).Count() > 1)
                    .Select(group => group.Key),
                StringComparer.OrdinalIgnoreCase);
            foreach (var material in materials)
            {
                material.material_id_ambiguous = ambiguousMaterialIds.Contains(material.material_id);
                material.renderer_id_ambiguous = ambiguousRendererIds.Contains(material.renderer_id);
            }

            return new MaterialInventoryPayload
            {
                type = "material_inventory_snapshot",
                version = "0.2",
                id = $"inv_{DateTime.UtcNow:yyyyMMdd_HHmmss}",
                created_at = DateTime.UtcNow.ToString("O"),
                unity_project = Directory.GetParent(Application.dataPath)?.Name ?? "UnknownProject",
                requested_avatar_path = normalizedAvatarPath,
                scenes = sceneNames.OrderBy(name => name).ToList(),
                materials = materials,
                sceneTextures = includeTextures && string.IsNullOrEmpty(normalizedAvatarPath) && selectedMaterialIds == null
                    ? ReadSceneTextures()
                    : new List<MaterialTextureDependency>(),
                summary = new MaterialInventorySummary
                {
                    avatarCount = avatars.Count,
                    rendererCount = rendererCount,
                    materialCount = materials.Count,
                    lilToonCount = materials.Count(item => item.shader_family == "lilToon"),
                    poiyomiCount = materials.Count(item => item.shader_family == "Poiyomi"),
                    genericCount = materials.Count(item => item.shader_family == "Generic"),
                    unsupportedCount = materials.Count(item => item.shader_family == "Unsupported")
                }
            };
        }

        private static List<MaterialTextureDependency> ReadTextureDependencies(Material material)
        {
            if (material == null)
            {
                return new List<MaterialTextureDependency>();
            }

            return material.GetTexturePropertyNames()
                .OrderBy(propertyName => propertyName, StringComparer.Ordinal)
                .Select(propertyName => new { propertyName, texture = material.GetTexture(propertyName) })
                .Where(item => item.texture != null)
                .Select(item => CreateTextureDependency(item.texture, item.propertyName, "material"))
                .ToList();
        }

        private static List<MaterialTextureDependency> ReadSceneTextures()
        {
            var textures = new List<MaterialTextureDependency>();
            foreach (var lightmap in LightmapSettings.lightmaps ?? Array.Empty<LightmapData>())
            {
                if (lightmap == null) continue;
                textures.Add(CreateTextureDependency(lightmap.lightmapColor, "lightmapColor", "lightmap"));
                textures.Add(CreateTextureDependency(lightmap.lightmapDir, "lightmapDir", "lightmap"));
                textures.Add(CreateTextureDependency(lightmap.shadowMask, "shadowMask", "lightmap"));
            }

            var skybox = RenderSettings.skybox;
            if (skybox != null)
            {
                foreach (var propertyName in skybox.GetTexturePropertyNames().OrderBy(value => value, StringComparer.Ordinal))
                    textures.Add(CreateTextureDependency(skybox.GetTexture(propertyName), propertyName, "skybox"));
            }

            return textures.Where(item => item != null).ToList();
        }

        private static MaterialTextureDependency CreateTextureDependency(Texture texture, string propertyName, string sourceKind)
        {
            if (texture == null) return null;
            var assetPath = AssetDatabase.GetAssetPath(texture) ?? "";
            var importer = string.IsNullOrWhiteSpace(assetPath)
                ? null
                : AssetImporter.GetAtPath(assetPath) as TextureImporter;
            return new MaterialTextureDependency
            {
                propertyName = propertyName ?? "",
                sourceKind = sourceKind ?? "",
                textureName = texture.name ?? "",
                assetPath = assetPath,
                assetGuid = string.IsNullOrWhiteSpace(assetPath) ? "" : AssetDatabase.AssetPathToGUID(assetPath),
                width = texture.width,
                height = texture.height,
                bytes = Profiler.GetRuntimeMemorySizeLong(texture),
                importerType = importer != null ? importer.textureType.ToString() : "",
                importerMaxTextureSize = importer != null ? importer.maxTextureSize : 0
            };
        }

        private static string WritePayload(
            string requestedPath,
            MaterialInventoryPayload payload,
            bool refreshAssets,
            out JObject beforeSnapshot,
            out JObject afterSnapshot)
        {
            var absolutePath = ResolveToAbsolutePath(requestedPath);
            var parentDirectory = Path.GetDirectoryName(absolutePath);
            if (string.IsNullOrEmpty(parentDirectory))
            {
                throw new InvalidOperationException($"Cannot resolve parent folder for material scan path: {requestedPath}");
            }

            Directory.CreateDirectory(parentDirectory);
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
                return new JObject
                {
                    ["exists"] = false,
                    ["absolutePath"] = absolutePath.Replace("\\", "/")
                };
            }

            var text = File.ReadAllText(absolutePath, Encoding.UTF8);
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

        internal static Renderer[] QueryRenderers(Transform avatarRoot)
        {
            var scopeIsAvatarRoot = ReferenceEquals(FindAvatarRoot(avatarRoot), avatarRoot);
            return avatarRoot.GetComponentsInChildren<Renderer>(true)
                .Where(IsSceneObject)
                .Where(renderer => !scopeIsAvatarRoot || ReferenceEquals(FindAvatarRoot(renderer.transform), avatarRoot))
                .ToArray();
        }

        internal static List<Transform> ResolveAvatarRoots(string avatarPath)
        {
            var normalizedAvatarPath = NormalizePath(avatarPath);
            var renderers = Resources.FindObjectsOfTypeAll<Renderer>().Where(IsSceneObject).ToList();
            var roots = new Dictionary<int, Transform>();

            if (!string.IsNullOrEmpty(normalizedAvatarPath))
            {
                var exactScopes = Resources.FindObjectsOfTypeAll<Transform>()
                    .Where(IsSceneObject)
                    .Where(transform => string.Equals(
                        NormalizePath(GetTransformPath(transform)),
                        normalizedAvatarPath,
                        StringComparison.OrdinalIgnoreCase))
                    .Where(transform => transform.GetComponentsInChildren<Renderer>(true).Any(IsSceneObject))
                    .OrderBy(transform => (transform.gameObject.scene.path ?? string.Empty).Replace("\\", "/"), StringComparer.Ordinal)
                    .ThenBy(transform => transform.gameObject.scene.handle)
                    .ThenBy(transform => transform.GetInstanceID())
                    .ToList();
                if (exactScopes.Count > 0)
                {
                    return exactScopes;
                }
            }

            foreach (var renderer in renderers)
            {
                var root = FindAvatarRoot(renderer.transform);
                var path = NormalizePath(GetTransformPath(root));
                if (!string.IsNullOrEmpty(normalizedAvatarPath)
                    && !string.Equals(path, normalizedAvatarPath, StringComparison.OrdinalIgnoreCase)
                    && !path.EndsWith("/" + normalizedAvatarPath, StringComparison.OrdinalIgnoreCase)
                    && !root.name.Equals(normalizedAvatarPath, StringComparison.OrdinalIgnoreCase))
                {
                    continue;
                }

                var rootInstanceId = root.GetInstanceID();
                if (!roots.ContainsKey(rootInstanceId))
                {
                    roots.Add(rootInstanceId, root);
                }
            }

            if (roots.Count == 0 && !string.IsNullOrEmpty(normalizedAvatarPath))
            {
                throw new InvalidOperationException($"Could not locate scene object: {normalizedAvatarPath}");
            }

            return roots.Values
                .OrderBy(root => (root.gameObject.scene.path ?? string.Empty).Replace("\\", "/"), StringComparer.Ordinal)
                .ThenBy(root => root.gameObject.scene.handle)
                .ThenBy(root => GetTransformPath(root), StringComparer.Ordinal)
                .ThenBy(root => root.GetInstanceID())
                .ToList();
        }

        private static bool IsSceneObject(Component component)
        {
            return component != null
                && component.gameObject.scene.IsValid()
                && component.gameObject.scene.isLoaded
                && !EditorUtility.IsPersistent(component);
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

            var filter = QueryMeshFilter(renderer);
            return filter != null && filter.sharedMesh != null ? filter.sharedMesh.name : "";
        }

        internal static MeshFilter QueryMeshFilter(Renderer renderer)
        {
            return renderer is SkinnedMeshRenderer skinned && skinned.sharedMesh != null
                ? null : renderer.GetComponent<MeshFilter>();
        }

        internal static JObject DescribeMaterialReference(Material material, object reference)
        {
            var row = JObject.FromObject(reference);
            row["renderMode"] = RenderMode(material);
            return row;
        }

        internal static string RenderMode(Material material)
        {
            var src = ReadBlendValue(material, "_SrcBlend");
            var dst = ReadBlendValue(material, "_DstBlend");
            var tag = material.GetTag("RenderType", false);
            if (dst.HasValue && dst.Value != (float)BlendMode.Zero || tag == "Transparent")
                return "Transparent";
            if (material.IsKeywordEnabled("_ALPHATEST_ON") || tag == "TransparentCutout")
                return "Cutout";
            // A queue sets draw order. Without any render state it cannot
            // establish the shader's alpha behaviour.
            if (src == (float)BlendMode.One && dst == (float)BlendMode.Zero)
            {
                if (material.renderQueue == (int)RenderQueue.AlphaTest) return "Cutout";
                if (material.renderQueue == (int)RenderQueue.Transparent) return "Transparent";
            }
            return tag == "Opaque" ? "Opaque" : "Unknown";
        }

        private static DissolveReadiness GetDissolveReadiness(Material material)
        {
            var propertiesPresent = material.HasProperty("_DissolveParams") && material.HasProperty("_DissolvePos");
            return ClassifyDissolveReadiness(propertiesPresent, RenderMode(material));
        }

        internal static DissolveReadiness ClassifyDissolveReadiness(bool propertiesPresent, string renderingMode)
        {
            // Variant names and arbitrary keyword spellings do not prove that
            // the pass implements a feature. Report the enabled keywords separately.
            if (!propertiesPresent)
                return new DissolveReadiness(false, renderingMode, "dissolve_properties_missing", "needs_preparation",
                    "The material does not expose both _DissolveParams and _DissolvePos.");
            if (renderingMode == "Opaque")
                return new DissolveReadiness(true, renderingMode, "unverified", "needs_preparation",
                    "The observed render mode is opaque.");
            return new DissolveReadiness(true, renderingMode, "unverified", "needs_feature_verification",
                "The dissolve properties exist. The active shader pass and visual effect are unverified.");
        }

        private static float? ReadBlendValue(Material material, string propertyName)
        {
            return material != null && material.HasFloat(propertyName)
                ? material.GetFloat(propertyName)
                : (float?)null;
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

        private static string ResolveToAbsolutePath(string requestedPath)
        {
            return VRCForgeOutputPathGuard.ResolveManagedProjectOutputPath(requestedPath, "Material scan");
        }

        private static string ToAssetRelativePath(string absolutePath)
        {
            return VRCForgeOutputPathGuard.ToAssetRelativePath(absolutePath);
        }
    }

    [Serializable]
    public class MaterialInventoryPayload
    {
        public string type;
        public string version;
        public string id;
        public string created_at;
        public string unity_project;
        public string requested_avatar_path;
        public List<string> scenes;
        public List<MaterialInventoryItem> materials;
        public List<MaterialTextureDependency> sceneTextures;
        public MaterialInventorySummary summary;
        public string outputPath;
        public string absoluteOutputPath;
        public object before;
        public object after;
        public object affected;
    }

    [Serializable]
    public class MaterialInventorySummary
    {
        public int avatarCount;
        public int rendererCount;
        public int materialCount;
        public int lilToonCount;
        public int poiyomiCount;
        public int genericCount;
        public int unsupportedCount;
    }

    [Serializable]
    public class MaterialInventoryItem
    {
        public string material_id;
        public string avatar_name;
        public string avatar_path;
        public string item_path;
        public string renderer_id;
        public bool renderer_id_ambiguous;
        public string renderer_component_id;
        public string renderer_component_type;
        public int renderer_component_index;
        public string renderer_scene_path;
        public string renderer_scene_guid;
        public int renderer_scene_handle;
        public string renderer_name;
        public string renderer_path;
        public string mesh_name;
        public int slot_index;
        public string material_name;
        public bool material_id_ambiguous;
        public string material_asset_path;
        public string material_asset_guid;
        public string shader_name;
        public string shader_family;
        public string render_mode;
        public bool dissolve_properties_present;
        public string dissolve_rendering_mode;
        public string dissolve_feature_status;
        public string dissolve_readiness;
        public string dissolve_preparation;
        public string[] shader_keywords;
        public int render_queue;
        public float? src_blend;
        public float? dst_blend;
        public string render_type;
        public string category;
        public string shared_material_key;
        public List<MaterialTextureDependency> textures;
        public Dictionary<string, MaterialPropertyValue> supported_properties;
    }

    public sealed class DissolveReadiness
    {
        public bool propertiesPresent;
        public string renderingMode;
        public string featureStatus;
        public string readiness;
        public string preparation;

        public DissolveReadiness(bool propertiesPresent, string renderingMode, string featureStatus, string readiness, string preparation)
        {
            this.propertiesPresent = propertiesPresent;
            this.renderingMode = renderingMode;
            this.featureStatus = featureStatus;
            this.readiness = readiness;
            this.preparation = preparation;
        }
    }

    [Serializable]
    public class MaterialTextureDependency
    {
        public string sourceKind;
        public string propertyName;
        public string textureName;
        public string assetPath;
        public string assetGuid;
        public int width;
        public int height;
        public long bytes;
        public string importerType;
        public int importerMaxTextureSize;
    }

    [Serializable]
    public class MaterialPropertyValue
    {
        public string type;
        public object value;
        public bool writable;
    }
}
