using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using UnityEngine;
using VRCForge.Core.MCP;

namespace VRCForge.Editor
{
    [VRCForgeCommand(
        toolId: "vrc_inspect_blendshape_impact",
        Summary = "when-to-use: measure blendshape vertex displacement, humanoid regions, effect direction, and same-renderer geometric overlap on one scene avatar. when-NOT-to-use: do not use for runtime animation drivers or to change blendshape weights or assets. Negative example: a name match alone is not evidence of geometric overlap.",
        Access = VRCForgeCommandAccess.ReadOnly)]
    public static class BlendshapeImpactInspector
    {
        public const string ToolName = "vrc_inspect_blendshape_impact";
        private const float DisplacementThreshold = 0.0001f;
        private const float OverlapThreshold = 0.35f;
        private const int MaximumOverlapComparisons = 64;

        public sealed class Parameters
        {
            [VRCForgeInput("Exact scene hierarchy path to the avatar root.", IsRequired = true)]
            public string avatarPath { get; set; } = "";
            [VRCForgeInput("Optional exact blendshape names to analyze, including zero-weight shapes.", IsRequired = false)]
            public string[] blendshapeNames { get; set; }
            [VRCForgeInput("Optional exact full scene hierarchy paths to renderers.", IsRequired = false)]
            public string[] rendererPaths { get; set; }
            [VRCForgeInput("Include zero-weight shapes when no explicit names are supplied.", IsRequired = false)]
            public bool? includeZeroShapes { get; set; }
            [VRCForgeInput("Zero-based offset into selected shape analyses.", IsRequired = false)]
            public int? offset { get; set; }
            [VRCForgeInput("Maximum shape analyses returned, from 1 to 32.", IsRequired = false)]
            public int? limit { get; set; }
        }

        private sealed class ShapeData
        {
            public SkinnedMeshRenderer renderer;
            public string rendererPath;
            public int index;
            public string name;
            public float weight;
            public HashSet<int> vertices;
            public Dictionary<string, int> regions;
            public Dictionary<Transform, int> bones;
            public string effectKind;
        }

        private sealed class RendererData
        {
            public SkinnedMeshRenderer renderer;
            public string path;
            public Mesh mesh;
            public Vector3[] baseVertices;
            public BoneWeight[] weights;
            public Transform[] bones;
            public Vector3[] bindCenters;
            public Dictionary<Transform, string> boneRegions;
            public Vector3[] frameDeltas;
        }

        public static object HandleCommand(JObject parameters)
        {
            var p = (parameters ?? new JObject()).ToObject<Parameters>() ?? new Parameters();
            try
            {
                var avatar = ComponentCrudCore.ResolveGameObject(p.avatarPath);
                if (!avatar.scene.IsValid() || !avatar.scene.isLoaded)
                    throw new InvalidOperationException("avatarPath must resolve to a GameObject in a loaded scene.");
                var offset = Math.Max(0, p.offset ?? 0);
                var limit = Mathf.Clamp(p.limit ?? 16, 1, 32);
                var explicitNames = p.blendshapeNames == null ? new HashSet<string>(StringComparer.Ordinal)
                    : new HashSet<string>(p.blendshapeNames.Where(name => !string.IsNullOrWhiteSpace(name)), StringComparer.Ordinal);
                var requestedPaths = p.rendererPaths == null ? new HashSet<string>(StringComparer.Ordinal)
                    : new HashSet<string>(p.rendererPaths.Where(path => !string.IsNullOrWhiteSpace(path)), StringComparer.Ordinal);
                var renderers = avatar.GetComponentsInChildren<SkinnedMeshRenderer>(true)
                    .Where(renderer => renderer.sharedMesh != null && renderer.sharedMesh.blendShapeCount > 0)
                    .Select(renderer => new { renderer, path = ComponentCrudCore.GetHierarchyPath(renderer.transform) })
                    .Where(item => requestedPaths.Count == 0 || requestedPaths.Contains(item.path))
                    .Select(item => new RendererData
                    {
                        renderer = item.renderer, path = item.path, mesh = item.renderer.sharedMesh
                    }).ToList();
                var selected = new List<ShapeData>();
                var coverage = new List<object>();
                foreach (var item in renderers)
                {
                    var mesh = item.mesh;
                    var candidateCount = 0;
                    var activeSiblings = new List<object>();
                    for (var index = 0; index < mesh.blendShapeCount; index++)
                    {
                        var name = mesh.GetBlendShapeName(index);
                        var weight = item.renderer.GetBlendShapeWeight(index);
                        var active = weight != 0f;
                        var isRequested = explicitNames.Contains(name);
                        if (active) activeSiblings.Add(new { name, index, currentWeight = weight });
                        if (!active && !isRequested && p.includeZeroShapes != true) continue;
                        candidateCount++;
                        selected.Add(new ShapeData { renderer = item.renderer, rendererPath = item.path, index = index, name = name, weight = weight });
                    }
                    coverage.Add(new { rendererPath = item.path, blendshapeCount = mesh.blendShapeCount,
                        selectedShapeCount = candidateCount, activeSiblingCount = activeSiblings.Count,
                        activeSiblingsComplete = true, activeSiblings = activeSiblings.ToArray() });
                }
                var page = selected.Skip(offset).Take(limit).ToList();
                var analyses = new List<object>();
                foreach (var pageGroup in page.GroupBy(shape => shape.renderer))
                {
                    var item = renderers.First(renderer => renderer.renderer == pageGroup.Key);
                    item.baseVertices = item.mesh.vertices;
                    item.weights = item.mesh.boneWeights;
                    item.bones = item.renderer.bones;
                    if (item.weights.Length != item.baseVertices.Length || !item.weights.Any(weight => DominantBone(weight) >= 0))
                        throw new InvalidOperationException($"Cannot measure BlendShape impact on '{item.path}': bone weights are missing.");
                    var bindPoses = item.mesh.bindposes;
                    if (bindPoses.Length == 0 || bindPoses.Length != item.bones.Length ||
                        bindPoses.Any(pose => pose.determinant == 0f || float.IsNaN(pose.determinant) || float.IsInfinity(pose.determinant)))
                        throw new InvalidOperationException($"Cannot measure BlendShape impact on '{item.path}': bind poses are missing or invalid.");
                    item.bindCenters = bindPoses.Select(pose => pose.inverse.MultiplyPoint3x4(Vector3.zero)).ToArray();
                    item.boneRegions = BuildBoneRegions(item.renderer.GetComponentInParent<Animator>());
                    item.frameDeltas = new Vector3[item.mesh.vertexCount];
                    var candidates = pageGroup.Concat(selected.Where(shape => shape.renderer == item.renderer &&
                            (shape.weight != 0f || explicitNames.Contains(shape.name))))
                        .Distinct().Take(MaximumOverlapComparisons + 2).ToList();
                    var comparisons = candidates.Take(MaximumOverlapComparisons + 1)
                        .Select(shape => Analyze(item, shape.index, shape.name, shape.weight)).ToList();
                    foreach (var shape in comparisons.Take(pageGroup.Count()))
                        analyses.Add(new
                        {
                            rendererPath = shape.rendererPath, shapeName = shape.name, index = shape.index,
                            currentWeight = shape.weight, movedVertexCount = shape.vertices.Count,
                            affectedRegions = shape.regions.Select(pair => new { region = pair.Key, vertexCount = pair.Value }).ToArray(),
                            affectedBones = shape.bones.Select(pair => new
                            {
                                bonePath = ComponentCrudCore.GetHierarchyPath(pair.Key), vertexCount = pair.Value
                            }).ToArray(),
                            effectKind = shape.effectKind, overlapGroups = Overlaps(shape, comparisons),
                            overlapChecksTruncated = candidates.Count > comparisons.Count
                        });
                }
                var more = offset + page.Count < selected.Count;
                var payload = new
                {
                    schema = "vrcforge.blendshape_impact.v1", avatarPath = ComponentCrudCore.GetHierarchyPath(avatar.transform),
                    ok = true, readOnly = true, mutationStarted = false, totalShapeCount = selected.Count,
                    analyzedShapeCount = page.Count, offset, limit, hasMore = more,
                    nextOffset = more ? (int?)(offset + page.Count) : null,
                    rendererCoverage = coverage, analyses,
                    notes = new[] { "Regions are inferred from Humanoid bone weights and bone positions; unmapped or non-humanoid vertices are grouped as unclassified.", "Effect direction compares measured shape deltas with the dominant weighted bone center and is a geometric heuristic." }
                };
                return VRCForgeToolResult.Completed("Measured selected blendshape displacement and same-renderer overlap on one avatar.", payload);
            }
            catch (Exception exception)
            {
                return VRCForgeToolResult.FailedWithException("blendshape_impact_failed", "Blendshape impact inspection failed: " + ComponentCrudCore.SafeExceptionMessage(exception), exception,
                    new { avatarPath = p.avatarPath, readOnly = true, mutationStarted = false });
            }
        }

        private static ShapeData Analyze(RendererData data, int index, string name, float weight)
        {
            var mesh = data.mesh;
            var frames = mesh.GetBlendShapeFrameCount(index);
            Array.Clear(data.frameDeltas, 0, data.frameDeltas.Length);
            var regions = new Dictionary<string, int>(StringComparer.Ordinal);
            var bones = new Dictionary<Transform, int>();
            var affected = new HashSet<int>();
            var inward = 0f;
            var outward = 0f;
            for (var frame = 0; frame < frames; frame++)
            {
                mesh.GetBlendShapeFrameVertices(index, frame, data.frameDeltas, null, null);
                for (var vertex = 0; vertex < data.frameDeltas.Length; vertex++)
                {
                    var delta = data.frameDeltas[vertex];
                    if (delta.sqrMagnitude <= DisplacementThreshold * DisplacementThreshold) continue;
                    affected.Add(vertex);
                    var boneIndex = DominantBone(data.weights[vertex]);
                    if (boneIndex < 0 || boneIndex >= data.bindCenters.Length || data.bones[boneIndex] == null)
                        throw new InvalidOperationException($"Cannot measure BlendShape impact on '{data.path}': an affected vertex has no valid bone weight and bind pose.");
                    var center = data.bindCenters[boneIndex];
                    var radial = data.baseVertices[vertex] - center;
                    var projection = Vector3.Dot(delta.normalized, radial.normalized);
                    inward += Mathf.Max(0, -projection);
                    outward += Mathf.Max(0, projection);
                }
            }
            foreach (var vertex in affected)
            {
                var bone = data.bones[DominantBone(data.weights[vertex])];
                bones.TryGetValue(bone, out var boneCount);
                bones[bone] = boneCount + 1;
                var region = Region(bone, data.boneRegions);
                regions.TryGetValue(region, out var count);
                regions[region] = count + 1;
            }
            var magnitude = inward + outward;
            var effect = affected.Count < 3 || magnitude < 0.5f ? "micro_adjust"
                : inward > outward * 1.25f ? "collapse_or_shrink"
                : outward > inward * 1.25f ? "reshape_expand" : "micro_adjust";
            return new ShapeData { renderer = data.renderer, rendererPath = data.path, index = index, name = name, weight = weight, vertices = affected, regions = regions, bones = bones, effectKind = effect };
        }

        private static object[] Overlaps(ShapeData source, List<ShapeData> candidates)
        {
            var comparisons = candidates.Where(other => other.index != source.index && other.vertices.Count > 0 && source.vertices.Count > 0);
            return comparisons.Select(other =>
                {
                    var smaller = source.vertices.Count <= other.vertices.Count ? source.vertices : other.vertices;
                    var larger = ReferenceEquals(smaller, source.vertices) ? other.vertices : source.vertices;
                    var intersection = smaller.Count(vertex => larger.Contains(vertex));
                    var union = source.vertices.Count + other.vertices.Count - intersection;
                    return new { other, score = union == 0 ? 0f : (float)intersection / union };
                })
                .Where(item => item.score >= OverlapThreshold)
                .Select(item => (object)new { shapes = new[] { new { name = source.name, index = source.index }, new { name = item.other.name, index = item.other.index } }, jaccard = item.score }).ToArray();
        }

        private static int DominantBone(BoneWeight weight)
        {
            var index = weight.boneIndex0; var value = weight.weight0;
            if (weight.weight1 > value) { index = weight.boneIndex1; value = weight.weight1; }
            if (weight.weight2 > value) { index = weight.boneIndex2; value = weight.weight2; }
            if (weight.weight3 > value) { index = weight.boneIndex3; value = weight.weight3; }
            return value > 0 ? index : -1;
        }

        private static Dictionary<Transform, string> BuildBoneRegions(Animator animator)
        {
            var regions = new Dictionary<Transform, string>();
            if (animator == null || !animator.isHuman) return regions;
            var mapping = new[]
            {
                (HumanBodyBones.Head, "head_face"), (HumanBodyBones.Neck, "neck"), (HumanBodyBones.UpperChest, "chest"),
                (HumanBodyBones.Chest, "chest"), (HumanBodyBones.Spine, "upper_torso"), (HumanBodyBones.Hips, "waist_hip"),
                (HumanBodyBones.LeftUpperArm, "upper_arm_left"), (HumanBodyBones.RightUpperArm, "upper_arm_right"),
                (HumanBodyBones.LeftLowerArm, "forearm_left"), (HumanBodyBones.RightLowerArm, "forearm_right"),
                (HumanBodyBones.LeftHand, "hand_left"), (HumanBodyBones.RightHand, "hand_right"),
                (HumanBodyBones.LeftUpperLeg, "thigh_left"), (HumanBodyBones.RightUpperLeg, "thigh_right"),
                (HumanBodyBones.LeftLowerLeg, "calf_left"), (HumanBodyBones.RightLowerLeg, "calf_right"),
                (HumanBodyBones.LeftFoot, "foot_left"), (HumanBodyBones.RightFoot, "foot_right")
            };
            foreach (var item in mapping)
            {
                var transform = animator.GetBoneTransform(item.Item1);
                if (transform != null) regions[transform] = item.Item2;
            }
            return regions;
        }

        private static string Region(Transform bone, Dictionary<Transform, string> boneRegions)
        {
            var current = bone;
            while (current != null)
            {
                if (boneRegions.TryGetValue(current, out var region)) return region;
                current = current.parent;
            }
            return "unclassified";
        }

    }
}
