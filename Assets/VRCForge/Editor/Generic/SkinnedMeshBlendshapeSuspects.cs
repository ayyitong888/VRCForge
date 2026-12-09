using System;
using System.Collections.Generic;
using System.Linq;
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

            var posedVertices = PoseMaps(renderer, mesh, eligibleIndices);
            if (posedVertices.Count == 0) return Array.Empty<Suspect>();
            var lowerDeltas = new Vector3[mesh.vertexCount];
            var upperDeltas = new Vector3[mesh.vertexCount];
            var suspects = new List<Suspect>();
            foreach (var (index, weight) in active)
            {
                if (!TryFrameSegment(mesh, index, weight, out var lower, out var upper, out var mix)) continue;
                // Unity extrapolates the last frame without a negative contribution
                // from its predecessor. The signed first-frame factor is kept.
                var useLower = lower >= 0 && mix < 1f;
                var useUpper = mix != 0f;
                if (useLower) mesh.GetBlendShapeFrameVertices(index, lower, lowerDeltas, null, null);
                if (useUpper) mesh.GetBlendShapeFrameVertices(index, upper, upperDeltas, null, null);

                var samples = 0;
                var affected = 0;
                var sumSquared = 0d;
                var maxSquared = 0d;
                foreach (var (vertex, worldFromBind) in posedVertices)
                {
                    var delta = (useLower ? lowerDeltas[vertex] * (1f - mix) : Vector3.zero) +
                                (useUpper ? upperDeltas[vertex] * mix : Vector3.zero);
                    var world = worldFromBind.MultiplyVector(delta);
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
                        name = mesh.GetBlendShapeName(index), currentWeight = weight, affectedVertexCount = affected,
                        rmsDisplacementMeters = Math.Sqrt(sumSquared / samples), maximumDisplacementMeters = Math.Sqrt(maxSquared)
                    });
            }
            return suspects.OrderByDescending(item => item.rmsDisplacementMeters)
                .ThenBy(item => item.name, StringComparer.Ordinal).Take(5).ToArray();
        }

        private static bool TryFrameSegment(Mesh mesh, int shape, float weight, out int lower, out int upper, out float mix)
        {
            lower = -1;
            upper = 0;
            mix = 0f;
            var frameCount = mesh.GetBlendShapeFrameCount(shape);
            if (frameCount == 0) return false;
            var first = mesh.GetBlendShapeFrameWeight(shape, 0);
            if (frameCount == 1 || weight < first)
            {
                if (!Finite(first) || first == 0f) return false;
                mix = weight / first;
                return Finite(mix);
            }

            upper = 1;
            while (upper < frameCount - 1 && mesh.GetBlendShapeFrameWeight(shape, upper) < weight) upper++;
            lower = upper - 1;
            var low = mesh.GetBlendShapeFrameWeight(shape, lower);
            var high = mesh.GetBlendShapeFrameWeight(shape, upper);
            if (!Finite(low) || !Finite(high) || high <= low) return false;
            mix = (weight - low) / (high - low);
            return Finite(mix);
        }

        private static List<(int vertex, Matrix4x4 worldFromBind)> PoseMaps(
            SkinnedMeshRenderer renderer, Mesh mesh, IEnumerable<int> eligibleIndices)
        {
            var eligible = new HashSet<int>(eligibleIndices);
            var result = new List<(int, Matrix4x4)>(eligible.Count);
            if (eligible.Count == 0) return result;
            var bones = renderer.bones;
            var bindposes = mesh.bindposes;
            var skin = new Matrix4x4[Math.Min(bones.Length, bindposes.Length)];
            for (var i = 0; i < skin.Length; i++)
                if (bones[i] != null) skin[i] = bones[i].localToWorldMatrix * bindposes[i];

            var rendererToWorld = renderer.localToWorldMatrix;
            var counts = mesh.GetBonesPerVertex();
            var weights = mesh.GetAllBoneWeights();
            var limit = renderer.quality == SkinQuality.Auto ? (int)QualitySettings.skinWeights : (int)renderer.quality;
            var cursor = 0;
            for (var vertex = 0; vertex < mesh.vertexCount; vertex++)
            {
                var count = vertex < counts.Length ? (int)counts[vertex] : 0;
                var start = cursor;
                cursor += count;
                if (!eligible.Contains(vertex)) continue;
                if (count == 0)
                {
                    result.Add((vertex, rendererToWorld));
                    continue;
                }

                var x = Vector4.zero;
                var y = Vector4.zero;
                var z = Vector4.zero;
                var sum = 0f;
                var end = start + Math.Min(count, limit);
                for (var i = start; i < end; i++)
                {
                    var influence = weights[i];
                    if (influence.weight <= 0f) continue;
                    var bone = influence.boneIndex;
                    if (bone < 0 || bone >= skin.Length || bones[bone] == null || !Finite(influence.weight))
                    {
                        sum = 0f;
                        break;
                    }
                    var map = skin[bone];
                    x += map.GetColumn(0) * influence.weight;
                    y += map.GetColumn(1) * influence.weight;
                    z += map.GetColumn(2) * influence.weight;
                    sum += influence.weight;
                }
                if (sum > 0f)
                    result.Add((vertex, new Matrix4x4(x / sum, y / sum, z / sum, Vector4.zero)));
            }
            return result;
        }

        private static bool Finite(float value) => !float.IsNaN(value) && !float.IsInfinity(value);
    }
}
