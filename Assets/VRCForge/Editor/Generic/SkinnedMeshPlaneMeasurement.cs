using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEngine;
using static VRCForge.Editor.SkinnedMeshRegionInspection;

namespace VRCForge.Editor
{
    // Generic signed-distance facts. The caller supplies the region mask,
    // plane and exact outer renderers; no anatomical direction is inferred.
    internal static class SkinnedMeshPlaneMeasurement
    {
        internal static (Vector3 origin, Vector3 normal) ReadPlane(JObject plane)
        {
            var origin = ReadPlaneVector(plane, "point");
            var normal = ReadPlaneVector(plane, "normal").normalized;
            if (!Finite(normal) || normal == Vector3.zero)
                throw new ArgumentException("referencePlane.normal must have a direction.");
            return (origin, normal);
        }

        internal static object Measure(SkinnedMeshRenderer body, Transform regionBone, Vector3[] baked,
            bool[] regionMask, bool[] covered, (Vector3 origin, Vector3 normal) plane,
            List<Renderer> layers, SampleMeshes samples)
        {
            float Distance(Vector3 point) => Vector3.Dot(point - plane.origin, plane.normal);
            var region = Enumerable.Range(0, baked.Length)
                .Where(i => covered[i] && regionMask[i])
                .Select(i => body.transform.TransformPoint(baked[i])).Where(Finite).Select(Distance);
            var outer = new List<object>();
            if (layers != null)
            {
                foreach (var renderer in layers)
                {
                    var distances = Enumerable.Empty<float>();
                    if (renderer.enabled && renderer.gameObject.activeInHierarchy)
                    {
                        var mesh = renderer is SkinnedMeshRenderer skin ? skin.sharedMesh :
                            renderer.GetComponent<MeshFilter>()?.sharedMesh;
                        if (!mesh) throw new ArgumentException($"Outer renderer needs a mesh: {ComponentCrudCore.GetHierarchyPath(renderer.transform)}");
                        var points = renderer is SkinnedMeshRenderer skinned
                            ? BakeVertices(skinned, sample: samples) : SourceVectors(mesh);
                        distances = SurfaceVertices(mesh, points, renderer.transform).Select(vertex => Distance(vertex.point));
                    }
                    outer.Add(Summary(renderer, distances.ToArray()));
                }
            }
            return new
            {
                geometryKind = "signed_region_plane",
                regionBonePath = ComponentCrudCore.GetHierarchyPath(regionBone),
                referencePlane = new { point = VectorPayload(plane.origin), normal = VectorPayload(plane.normal) },
                region = Summary(body, region.ToArray()),
                outerRenderers = outer,
                scope = "Signed distances for finite triangle vertices in the selected region and on each active outer renderer."
            };
        }

        private static object Summary(Renderer renderer, float[] distances)
        {
            return new
            {
                rendererPath = ComponentCrudCore.GetHierarchyPath(renderer.transform),
                activeInHierarchy = renderer.gameObject.activeInHierarchy,
                rendererEnabled = renderer.enabled,
                sampleCount = distances.Length,
                minimumDistanceMeters = distances.Length == 0 ? (float?)null : distances.Min(),
                maximumDistanceMeters = distances.Length == 0 ? (float?)null : distances.Max(),
                negativeCount = distances.Count(value => value < 0f),
                zeroCount = distances.Count(value => value == 0f),
                positiveCount = distances.Count(value => value > 0f)
            };
        }

        private static Vector3 ReadPlaneVector(JObject plane, string key)
        {
            if (!(plane[key] is JObject vector) || new[] { "x", "y", "z" }.Any(axis =>
                    vector[axis] == null || vector[axis].Type != JTokenType.Float && vector[axis].Type != JTokenType.Integer))
                throw new ArgumentException($"referencePlane.{key} must contain numeric x, y and z.");
            var value = new Vector3(vector.Value<float>("x"), vector.Value<float>("y"), vector.Value<float>("z"));
            if (!Finite(value)) throw new ArgumentException($"referencePlane.{key} must be finite.");
            return value;
        }
    }
}
