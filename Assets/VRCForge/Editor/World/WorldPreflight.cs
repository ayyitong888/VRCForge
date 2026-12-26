using System;
using System.Linq;
using System.Collections.Generic;
using Newtonsoft.Json.Linq;
using UnityEngine;
using UnityEngine.Rendering;
using UnityEditor;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(toolId: "vrc_inspect_world_lighting", Access = VRCForgeCommandAccess.ReadOnly,
        Summary = "When to use: inspect scene lighting, UV, layer collision rules and resource totals before baking. When NOT to use: no repairs or bakes. Negative example: missing GI participation does not prove an authoring error.")]
    public static class WorldPreflight
    {
        public class Parameters
        {
            [VRCForgeInput("Exact saved active scene.")] public string scenePath { get; set; }
            [VRCForgeInput("Optional maximum lights, triangles or textureBytes.",IsRequired=false)] public JObject budgets { get; set; }
        }

        public static object HandleCommand(JObject args)
        {
            var scene = DiagnosticViews.Scene((string)args["scenePath"]);
            var roots = scene.GetRootGameObjects();
            var renderers = roots.SelectMany(x=>x.GetComponentsInChildren<Renderer>(true)).ToArray();
            var lights = roots.SelectMany(x=>x.GetComponentsInChildren<Light>(true)).ToArray();
            var textures = new HashSet<Texture>();
            var rows = new JArray();
            int noUV = 0, noGI = 0, unknownMesh = 0, unknownMaterial = 0;
            long triangles = 0;
            foreach (var renderer in renderers)
            {
                foreach (var material in renderer.sharedMaterials)
                {
                    if (!material || !material.shader) { unknownMaterial++; continue; }
                    foreach (var key in material.GetTexturePropertyNames())
                        if (material.GetTexture(key) is Texture texture) textures.Add(texture);
                }
                var mesh = renderer is SkinnedMeshRenderer skin ? skin.sharedMesh : renderer.GetComponent<MeshFilter>()?.sharedMesh;
                if (!mesh) { unknownMesh++; continue; }
                for (int i=0;i<mesh.subMeshCount;i++)
                {
                    if (mesh.GetTopology(i)==MeshTopology.Triangles) triangles += mesh.GetIndexCount(i)/3;
                    if (mesh.GetTopology(i)==MeshTopology.Quads) triangles += mesh.GetIndexCount(i)/2;
                }
                bool contributes = (GameObjectUtility.GetStaticEditorFlags(renderer.gameObject) & StaticEditorFlags.ContributeGI) != 0;
                bool uv = mesh.HasVertexAttribute(VertexAttribute.TexCoord1);
                bool needsUV = contributes && renderer is MeshRenderer mr && mr.receiveGI == ReceiveGI.Lightmaps;
                if (needsUV && !uv) noUV++;
                if (!contributes) noGI++;
                var source = AssetDatabase.GetAssetPath(mesh);
                var importer = string.IsNullOrEmpty(source) ? null : AssetImporter.GetAtPath(source) as ModelImporter;
                if (rows.Count < 64) rows.Add(new JObject {
                    ["objectPath"]=ComponentCrudCore.GetHierarchyPath(renderer.transform), ["instanceId"]=renderer.GetInstanceID(),
                    ["contributeGI"]=contributes, ["receivesLightmap"]=needsUV, ["hasUV2"]=uv,
                    ["source"]=source, ["generateSecondaryUV"]=importer ? new JValue(importer.generateSecondaryUV) : JValue.CreateNull()
                });
            }
            var ignored = new JArray();
            for (int i=0;i<32;i++)
            {
                uint mask = 0;
                for (int j=0;j<32;j++) if (Physics.GetIgnoreLayerCollision(i,j)) mask |= 1u<<j;
                ignored.Add(mask);
            }
            var limits = args["budgets"] as JObject;
            object Total(string key, long count) => new { count, limit=(long?)limits?[key],
                exceeds=limits?[key] == null ? (bool?)null : count > (long)limits[key] };
            var settings = Lightmapping.TryGetLightingSettings(out var lighting);
            return VRCForgeToolResult.Completed("Read-only scene inventory.", new {
                scenePath=scene.path, hasSettings=settings, bakedGI=settings ? (bool?)lighting.bakedGI : null,
                lights=Total("lights",lights.Length), lightGroups=lights.GroupBy(l=>new { mode=l.lightmapBakeType.ToString(), shadows=l.shadows.ToString(), active=l.isActiveAndEnabled })
                    .Select(g=>new { g.Key, count=g.Count() }).ToArray(),
                triangles=Total("triangles",triangles), textureBytes=Total("textureBytes",textures.Sum(t=>UnityEngine.Profiling.Profiler.GetRuntimeMemorySizeLong(t))),
                textureCount=textures.Count, unknownMaterial, unknownMesh, rendererCount=renderers.Length,
                missingUV2=noUV, unmarkedContributeGICandidates=noGI, renderers=rows, truncated=rows.Count+unknownMesh<renderers.Length,
                layersSetup=global::UpdateLayers.AreLayersSetup(), collisionMatrixSetup=global::UpdateLayers.IsCollisionLayerMatrixSetup(),
                ignoredLayerMasks=ignored, scope="Includes inactive renderers. Per-instance mesh triangles, distinct material texture runtime bytes (not exact VRAM). Static intent, UV overlap, bake outcome and unassigned budgets unknown. Row i bit j means ignored."
            });
        }
    }
}
