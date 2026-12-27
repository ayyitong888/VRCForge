using System;
using System.Collections.Generic;
using System.Linq;
using UnityEditor.SceneManagement;
using UnityEngine;

namespace VRCForge.Editor
{
    internal static class SkinnedMeshBlendshapeSuspects
    {
        internal sealed class Suspect
        {
            public string name { get; set; }
            public float currentWeight { get; set; }
            public int affectedVertexCount { get; set; }
            public double rmsDisplacementMeters { get; set; }
            public double maximumDisplacementMeters { get; set; }
        }

        internal static Suspect[] Measure(SkinnedMeshRenderer renderer, IEnumerable<int> eligibleIndices,
            bool include, bool anomalous)
        {
            if (!include || !anomalous) return Array.Empty<Suspect>();
            var mesh = renderer.sharedMesh;
            var active = new List<(int index, float weight)>();
            for (var index = 0; index < mesh.blendShapeCount; index++)
            {
                var weight = renderer.GetBlendShapeWeight(index);
                if (Finite(weight) && weight != 0f) active.Add((index, weight));
            }
            if (active.Count == 0) return Array.Empty<Suspect>();

            var scope = eligibleIndices.Where(i => i >= 0 && i < mesh.vertexCount).Distinct().ToArray();
            if (scope.Length == 0) return Array.Empty<Suspect>();

            var scene = EditorSceneManager.NewPreviewScene();
            Mesh isolated = null, baked = null;
            try
            {
                var rig = new SkinnedMeshLayerFit.PoseRig(scene);
                var probe = rig.Copy(renderer.transform).gameObject.AddComponent<SkinnedMeshRenderer>();
                probe.bones = renderer.bones.Select(rig.Copy).ToArray();
                probe.rootBone = rig.Copy(renderer.rootBone);
                probe.quality = renderer.quality;
                isolated = UnityEngine.Object.Instantiate(mesh);
                isolated.hideFlags = HideFlags.HideAndDontSave;
                isolated.ClearBlendShapes();
                baked = new Mesh { hideFlags = HideFlags.HideAndDontSave };
                probe.sharedMesh = isolated;
                probe.BakeMesh(baked, true);
                var neutral = baked.vertices;
                var current = new List<Vector3>(mesh.vertexCount);
                var deltas = new Vector3[mesh.vertexCount];
                var suspects = new List<Suspect>();
                foreach (var (index, weight) in active)
                {
                    // A zero weight can still interpolate signed frames. Give Unity only this shape.
                    probe.sharedMesh = null;
                    isolated.ClearBlendShapes();
                    var name = mesh.GetBlendShapeName(index);
                    var frames = mesh.GetBlendShapeFrameCount(index);
                    for (var frame = 0; frame < frames; frame++)
                    {
                        mesh.GetBlendShapeFrameVertices(index, frame, deltas, null, null);
                        isolated.AddBlendShapeFrame(name, mesh.GetBlendShapeFrameWeight(index, frame), deltas, null, null);
                    }
                    probe.sharedMesh = isolated;
                    probe.SetBlendShapeWeight(0, weight);
                    probe.BakeMesh(baked, true);
                    baked.GetVertices(current);

                    var samples = 0;
                    var affected = 0;
                    var sumSquared = 0d;
                    var maxSquared = 0d;
                    foreach (var vertex in scope)
                    {
                        var world = renderer.transform.TransformVector(current[vertex] - neutral[vertex]);
                        if (!Finite(world.x) || !Finite(world.y) || !Finite(world.z)) continue;
                        var squared = (double)world.x * world.x + (double)world.y * world.y + (double)world.z * world.z;
                        samples++;
                        if (squared == 0d) continue;
                        affected++;
                        sumSquared += squared;
                        maxSquared = Math.Max(maxSquared, squared);
                    }
                    if (affected > 0)
                        suspects.Add(new Suspect
                        {
                            name = name, currentWeight = weight, affectedVertexCount = affected,
                            rmsDisplacementMeters = Math.Sqrt(sumSquared / samples), maximumDisplacementMeters = Math.Sqrt(maxSquared)
                        });
                }
                return suspects.OrderByDescending(item => item.rmsDisplacementMeters)
                    .ThenBy(item => item.name, StringComparer.Ordinal).Take(5).ToArray();
            }
            finally
            {
                EditorSceneManager.ClosePreviewScene(scene);
                UnityEngine.Object.DestroyImmediate(baked);
                UnityEngine.Object.DestroyImmediate(isolated);
            }
        }

        private static bool Finite(float value) => !float.IsNaN(value) && !float.IsInfinity(value);
    }
}
