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
        toolId: "vrc_scan_mesh_triangles",
        Summary = "Count triangle indices in scene MeshFilter and SkinnedMeshRenderer meshes.",
        Access = VRCForgeCommandAccess.ReadOnly
    )]
    public static class MeshTriangleScanner
    {
        public sealed class Parameters
        {
            [VRCForgeInput("Optional exact hierarchy path of one scene object. Omit to scan the selected scene or all loaded scenes.", IsRequired = false)]
            public string gameObjectPath { get; set; } = "";

            [VRCForgeInput("Optional exact loaded scene asset path used when scanning whole scenes.", IsRequired = false)]
            public string scenePath { get; set; } = "";

            [VRCForgeInput("Zero-based row offset after descending triangle-count sort.", IsRequired = false)]
            public int offset { get; set; } = 0;

            [VRCForgeInput("Maximum rows to return, from 1 to 200.", IsRequired = false)]
            public int limit { get; set; } = 200;
        }

        private sealed class Row
        {
            public string gameObjectPath;
            public string scenePath;
            public string rendererComponentId;
            public string rendererType;
            public string meshName;
            public string assetPath;
            public long triangleCount;
            public int vertexCount;
            public int blendShapeCount;
        }

        public static object HandleCommand(JObject @params)
        {
            var input = (@params ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
            if (input.offset < 0 || input.limit < 1 || input.limit > 200)
                return VRCForgeToolResult.Failed("offset must be non-negative and limit must be from 1 to 200.",
                    new { code = "mesh_triangle_page_invalid", readOnly = true, mutationStarted = false });
            try
            {
                var rows = ReadRows(input.gameObjectPath, input.scenePath);
                rows = rows.OrderByDescending(item => item.triangleCount)
                    .ThenBy(item => item.gameObjectPath, StringComparer.Ordinal)
                    .ThenBy(item => item.rendererComponentId, StringComparer.Ordinal)
                    .ToList();
                var page = rows.Skip(input.offset).Take(input.limit).ToList();
                var nextOffset = input.offset + page.Count < rows.Count ? input.offset + page.Count : (int?)null;
                return VRCForgeToolResult.Completed(
                    $"Counted triangles in {rows.Count} scene mesh renderer(s).",
                    new
                    {
                        schema = "vrcforge.mesh_triangle_scan.v1",
                        readOnly = true,
                        mutationStarted = false,
                        summary = new
                        {
                            rendererCount = rows.Count,
                            triangleCount = rows.Sum(item => item.triangleCount),
                            offset = input.offset,
                            returned = page.Count,
                            remaining = Math.Max(0, rows.Count - input.offset - page.Count)
                        },
                        rows = page,
                        paging = new
                        {
                            total = rows.Count,
                            offset = input.offset,
                            returned = page.Count,
                            remaining = Math.Max(0, rows.Count - input.offset - page.Count),
                            nextOffset,
                            hasMore = nextOffset.HasValue
                        }
                    });
            }
            catch (Exception exception)
            {
                return VRCForgeToolResult.FailedWithException(
                    "mesh_triangle_scan_failed",
                    "Mesh triangle scan failed: " + ComponentCrudCore.SafeExceptionMessage(exception),
                    exception,
                    new { gameObjectPath = input.gameObjectPath, scenePath = input.scenePath, readOnly = true, mutationStarted = false });
            }
        }

        private static List<Row> ReadRows(string gameObjectPath, string scenePath)
        {
            var roots = new List<Transform>();
            if (!string.IsNullOrWhiteSpace(gameObjectPath))
            {
                var target = ComponentCrudCore.ResolveGameObject(gameObjectPath);
                if (!target.scene.IsValid() || !target.scene.isLoaded)
                    throw new InvalidOperationException("gameObjectPath must resolve to an object in a loaded scene.");
                if (!string.IsNullOrWhiteSpace(scenePath) &&
                    !string.Equals(target.scene.path, scenePath, StringComparison.OrdinalIgnoreCase))
                    throw new InvalidOperationException("gameObjectPath does not belong to scenePath.");
                roots.Add(target.transform);
            }
            else
            {
                var normalizedScenePath = (scenePath ?? "").Replace("\\", "/").Trim();
                var found = false;
                for (var index = 0; index < SceneManager.sceneCount; index++)
                {
                    var scene = SceneManager.GetSceneAt(index);
                    if (!scene.IsValid() || !scene.isLoaded) continue;
                    if (!string.IsNullOrEmpty(normalizedScenePath) &&
                        !string.Equals((scene.path ?? "").Replace("\\", "/"), normalizedScenePath, StringComparison.OrdinalIgnoreCase))
                        continue;
                    found = true;
                    roots.AddRange(scene.GetRootGameObjects().Select(item => item.transform));
                }
                if (!string.IsNullOrEmpty(normalizedScenePath) && !found)
                    throw new InvalidOperationException("scenePath must identify a loaded scene.");
            }

            var renderers = roots.SelectMany(root => root.GetComponentsInChildren<Renderer>(true))
                .Where(item => item != null && item.gameObject.scene.IsValid() && item.gameObject.scene.isLoaded)
                .Distinct()
                .ToList();
            var rows = new List<Row>();
            foreach (var renderer in renderers)
            {
                Mesh mesh;
                int blendShapeCount;
                if (renderer is SkinnedMeshRenderer skinned)
                {
                    mesh = skinned.sharedMesh;
                    blendShapeCount = mesh != null ? mesh.blendShapeCount : 0;
                }
                else if (renderer is MeshRenderer)
                {
                    mesh = renderer.GetComponent<MeshFilter>()?.sharedMesh;
                    blendShapeCount = 0;
                }
                else continue;
                if (mesh == null) continue;
                long triangles = 0;
                for (var submesh = 0; submesh < mesh.subMeshCount; submesh++)
                    if (mesh.GetTopology(submesh) == MeshTopology.Triangles)
                        triangles += mesh.GetIndexCount(submesh) / 3;
                var identity = RendererComponentIdentity.Create(renderer);
                rows.Add(new Row
                {
                    gameObjectPath = identity.rendererPath,
                    scenePath = identity.scenePath,
                    rendererComponentId = identity.componentId,
                    rendererType = identity.componentType,
                    meshName = mesh.name ?? "",
                    assetPath = AssetDatabase.GetAssetPath(mesh) ?? "",
                    triangleCount = triangles,
                    vertexCount = mesh.vertexCount,
                    blendShapeCount = blendShapeCount
                });
            }
            return rows;
        }
    }
}
